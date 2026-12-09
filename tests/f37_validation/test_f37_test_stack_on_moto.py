"""F37 validation (TEST-ONLY, moto, no network): the isolated Test backend `f37_test_stack.py` runs the WHOLE chain on authentic start times and persists them.

The script is run in its own interpreter (it hardens the environment and the network at import, exactly as a real run gets it).  Its input here is the committed authentic
sample (`authentic_livestream_starts.json`: real start/end/publish instants of 60 completed livestreams) turned into the two files a real run reads: the public catalog copy
(one ranking file per creator) and the authentic-start file.  The script itself asserts, before it reports, that every authentic start is stored to the instant in Video Master AND
in the manifest, that no upload carries a start, that a retried day asks YouTube nothing and changes nothing, and that a later, different answer from YouTube changes no stored start.
This test checks the report it leaves behind, and that the developer's own local Video Master file was never touched."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).with_name("f37_test_stack.py")
FIXTURE = Path(__file__).with_name("authentic_livestream_starts.json")
LOCAL_VIDEO_MASTER = Path(__file__).resolve().parents[2] / "src" / "video_master.json"
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith(("AWS_", "YOBI_")) and k not in ("HOLODEX_SSM_PARAMETER", "HOLODEX_API_KEY", "YOUTUBE_API_KEY")}
CREATORS = ("hoshimachi_suisei", "aizawa_ema")


def _inputs(tmp_path: Path) -> tuple[Path, Path, int]:
    """Write the catalog copy and the authentic-start files for two creators from the committed sample; returns (ranking dir, authentic dir, livestream count)."""
    entries = [e for e in json.loads(FIXTURE.read_text(encoding="utf-8")) if e.get("startTimestamp") and e.get("endTimestamp") and e.get("publishDate")]
    ranking, authentic = tmp_path / "ranking", tmp_path / "authentic"
    ranking.mkdir()
    authentic.mkdir()
    for index, creator in enumerate(CREATORS):
        mine = entries[index::2]
        rows = [{"videoId": e["videoId"], "creatorId": creator, "title": f"livestream {e['videoId']}", "publishedAt": e["publishDate"], "contentType": "live", "liveStatus": "completed",
                 "currentViewCount": 1000 + i, "topic": "chatting", "discoveredAt": None, "thumbnailUrl": None} for i, e in enumerate(mine)]
        rows += [{"videoId": f"{creator}-upload-{i}", "creatorId": creator, "title": f"upload {i}", "publishedAt": f"202{i % 5}-06-0{1 + i % 8}T03:00:00+00:00", "contentType": "upload",
                  "liveStatus": None, "currentViewCount": 500 + i, "topic": "mv", "discoveredAt": None, "thumbnailUrl": None} for i in range(6)]
        (ranking / f"creator={creator}.json").write_text(json.dumps({"schemaVersion": 2, "creatorId": creator, "videos": rows}), encoding="utf-8")
        (authentic / f"{creator}.json").write_text(json.dumps([{"videoId": e["videoId"], "creatorId": creator, "startTimestamp": e["startTimestamp"], "endTimestamp": e["endTimestamp"],
                                                                  "publishDate": e["publishDate"]} for e in mine]), encoding="utf-8")
    return ranking, authentic, len(entries)


def _run_stack(tmp_path_factory, *extra: str) -> dict:
    """Run the stack once (seed, Collector, daily History Worker runs with injected conflicts, Lifecycle, one-time backfill, preservation, Reducer, verification) and return its JSON report."""
    tmp_path = tmp_path_factory.mktemp("f37-stack")
    ranking, authentic, total = _inputs(tmp_path)
    before = LOCAL_VIDEO_MASTER.stat() if LOCAL_VIDEO_MASTER.exists() else None
    report_file = tmp_path / "report.json"
    completed = subprocess.run([sys.executable, "-I", "-X", "utf8", str(SCRIPT), "--ranking-dir", str(ranking), "--authentic-dir", str(authentic), "--creator", f"{CREATORS[0]}=all",
                                "--creator", f"{CREATORS[1]}=all", "--lifecycle-creator", CREATORS[1], "--no-serve", "--report", str(report_file), *extra],
                               capture_output=True, text=True, timeout=900, env={**CLEAN_ENV, "PYTHONUTF8": "1"}, cwd=str(SCRIPT.parents[2]))
    assert completed.returncode == 0, completed.stdout[-1500:] + completed.stderr[-2500:]
    after = LOCAL_VIDEO_MASTER.stat() if LOCAL_VIDEO_MASTER.exists() else None
    assert (before.st_mtime_ns, before.st_size) == (after.st_mtime_ns, after.st_size) if before else after is None, "the developer's local Video Master file was modified"
    report = json.loads(report_file.read_text(encoding="utf-8"))
    report["_total"] = total
    return report


@pytest.fixture(scope="module")
def stack_report(tmp_path_factory):
    """The default run: a full Cold rotation of daily runs, then the backfill (which has only the unavailable livestreams left to settle)."""
    return _run_stack(tmp_path_factory)


@pytest.fixture(scope="module")
def backfill_report(tmp_path_factory):
    """Two daily runs only, so the one-time backfill has most of the catalog to recover."""
    return _run_stack(tmp_path_factory, "--days", "2")


def test_every_authentic_start_is_persisted_exactly_in_video_master_and_the_manifest(stack_report):
    """The script's own verification: all authentic livestreams stored to the instant, nothing wrong, nothing missing, no upload dated."""
    persistence = stack_report["persistence"]
    assert persistence["wrong"] == [] and persistence["notStored"] == [] and persistence["uploadsWithAStart"] == []
    assert persistence["storedExactlyInVideoMasterAndManifest"] == persistence["authenticLivestreams"] >= 40


def test_the_seeded_catalog_starts_without_any_start_and_the_collector_discovers_new_livestreams(stack_report):
    """The catalog copy is the Production-like pre-F37 state; the real Collector stores the livestreams it discovers through the conditional insert."""
    assert stack_report["seeded"]["withStart"] == 0
    assert len(stack_report["collector"]["discovered"]) == 4 and stack_report["collector"]["newVideoEvents"] == 4
    assert stack_report["collector"]["dynamodbOps"].get("dynamodb:PutItem", 0) >= 4  # the conditional insert needs PutItem


def test_a_full_cold_rotation_of_daily_runs_dates_every_livestream_despite_injected_conflicts(stack_report):
    """Fifteen daily runs, a conflict injected into every 9th guarded put: the retries must still store every start."""
    worker = stack_report["historyWorker"]
    assert len(worker["days"]) == 15 and all(day["videosObserved"] > 0 for day in worker["days"])
    assert worker["injectedConflicts"] >= 1 and worker["guardedPutsSeen"] >= worker["injectedConflicts"]


def test_a_retried_day_asks_youtube_nothing_and_a_different_later_answer_changes_no_stored_start(stack_report):
    """Idempotency and date preservation."""
    assert stack_report["historyWorker"]["retryOfSameDay"] == {"youtubeCalls": 0, "changedStarts": 0}
    assert stack_report["preservation"]["changed"] == 0 and stack_report["preservation"]["datedBefore"] == stack_report["preservation"]["datedAfter"] >= 40


def test_incomplete_or_missing_youtube_metadata_changes_no_start_and_no_format(stack_report):
    """PR #185: a dated livestream YouTube answers without liveStreamingDetails, or omits (private/deleted), keeps its stored start, content type and status; an undated one stays undated."""
    incomplete = stack_report["incompleteMetadata"]
    assert incomplete["withoutLiveStreamingDetails"] >= 1 and incomplete["omittedByYoutube"] >= 1  # the degraded observation really reached both kinds
    assert incomplete["startsChanged"] == 0 and incomplete["formatsChanged"] == 0
    assert incomplete["undatedLivestreamsStillUndated"] >= 3  # the unavailable livestreams (and any not yet reached) were never given a date
    assert stack_report["declaredWarnings"]["omittedByTheDegradedObservation"] == incomplete["omittedByYoutube"]


def test_the_lifecycle_stores_the_authentic_start_of_a_stream_that_ends(stack_report):
    """Live -> ended through the real Lifecycle: the stored start equals YouTube's."""
    life = stack_report["lifecycle"]
    assert life["confirmedCompleted"] == [life["videoId"]]
    assert life["storedStart"].replace("+00:00", "Z") == life["authenticStart"]


def test_every_authentic_start_is_listed_on_its_japan_date(stack_report):
    """The report's Japan date of each start is computed from the instant, independently of the API (the browser acceptance compares the API with it)."""
    authentic = stack_report["authentic"]
    assert len(authentic) == stack_report["persistence"]["authenticLivestreams"]
    assert all(entry["japanDate"] and entry["japanTime"] and entry["creatorId"] in CREATORS for entry in authentic.values())


def test_the_real_backfill_recovers_what_the_daily_runs_have_not_reached_and_is_resumable_and_idempotent(backfill_report):
    """Authentic starts through the real parser, writer, manifest patch, ledger and checkpoint: a first run that stops early and throttled writes are completed by re-running; nothing is guessed."""
    backfill = backfill_report["backfill"]
    assert backfill["undatedBefore"] > backfill["unavailableLeftUndated"] + 10  # most of the catalog was still undated after two daily runs
    assert len(backfill["runs"]) >= 2 and backfill["runs"][0]["status"] != "COMPLETE"  # the first run was cut short, a later one finished
    assert backfill["throttledWrites"] >= 1 and sum(run["writeFailed"] for run in backfill["runs"]) == backfill["throttledWrites"]  # every throttled write is counted as failed, none is lost
    assert backfill["idempotentRerun"] == {"startsWritten": 0, "youtubeRequests": 0}
    assert backfill["datedAfter"] >= backfill["datedBefore"] + backfill["undatedBefore"] - backfill["unavailableLeftUndated"]
    persistence = backfill_report["persistence"]
    assert persistence["wrong"] == [] and persistence["notStored"] == []  # every authentic start is stored to the instant, in Video Master and the manifest
    assert backfill_report["declaredWarnings"]["noDataForUnavailableLivestreams"] >= 1 and backfill_report["warningsAndErrors"] == []
    assert backfill_report["preservation"]["changed"] == 0  # a later, different YouTube answer changes no start, backfilled ones included


def test_the_unavailable_livestreams_are_settled_and_never_given_a_date(backfill_report):
    """Livestreams YouTube no longer returns stay undated in Video Master and the report disclosed them."""
    assert backfill_report["backfill"]["unavailableLeftUndated"] == 3

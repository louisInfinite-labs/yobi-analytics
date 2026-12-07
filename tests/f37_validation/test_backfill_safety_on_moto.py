"""F37 backfill safety on fake AWS (TEST-ONLY, moto): pacing, partial failures, manifest reconciliation, the write ledger, implausible and
duplicated input, and the rollback script. The real Video Master writer and manifest patch are used; YouTube is a scripted fake, so no
key, quota or network is involved."""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from moto import mock_aws

from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import CatalogRow, Checkpoint, Ledger, Pacer, plan_backfill, rows_from_master_items, run_backfill, scan_catalog_items
from stores import dynamodb_store
from stores.history_store import HISTORY_SHARD_COUNT
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master
from tracking.tracking_manifest import S3TrackingManifestStore
from tracking.video_master import Video

pytestmark = pytest.mark.usefixtures("no_waiting_time")  # these test what the rollback removes and checks, not its waiting time

START = "2024-03-14T16:30:00+00:00"
IDS = [f"ls-{i:03d}" for i in range(24)]


@pytest.fixture
def world(monkeypatch):
    """Fake S3 + Video Master: 24 completed livestreams without a start and one that already has its own."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        s3 = create_world()
        videos = [Video(video_id=video_id, creator_id=CREATOR, title=video_id, published_at="2024-03-15T05:00:00+00:00", activity_state="Warm",
                        content_type="live", live_status="completed", topic="chatting") for video_id in IDS]
        videos.append(Video(video_id="own", creator_id=CREATOR, title="own", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm",
                            content_type="live", live_status="completed", actual_start_at="2023-01-01T00:00:00+00:00"))
        dynamodb_store.upsert_videos(videos)
        publish_manifest_from_master(s3)
        yield s3


def _youtube(start: str = "2024-03-14T16:30:00Z", overrides: dict[str, str] | None = None):
    """get_statistics replacement answering every id with a completed livestream."""
    def get(youtube, ids):
        return [{"videoId": i, "contentType": "live", "liveStatus": "completed", "actualStartTime": (overrides or {}).get(i, start)} for i in ids], {}
    return get


def _rows():
    return rows_from_master_items(scan_catalog_items(Pacer(10_000), page_items=7))


def _run(world, tmp_path, **kwargs):
    kwargs.setdefault("get_statistics", _youtube())
    kwargs.setdefault("write_start", dynamodb_store.set_video_actual_start)
    return run_backfill(_rows(), execute=True, checkpoint=Checkpoint.load(tmp_path / "cp.json"), manifest_store=S3TrackingManifestStore(BUCKET, s3_client=world),
                        youtube_factory=lambda: object(), ledger=Ledger(tmp_path / "ledger.jsonl"), **kwargs)


def _master() -> dict[str, str | None]:
    return {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()}


def _manifest(world) -> dict[str, str | None]:
    store = S3TrackingManifestStore(BUCKET, s3_client=world)
    found: dict[str, str | None] = {}
    for shard in range(HISTORY_SHARD_COUNT):
        found.update({entry.video_id: entry.actual_start_at for entry in store.read_shard_for_patch(shard)[0]})
    return found


def test_pacer_spaces_work_to_the_limit_without_real_sleeping():
    """Ten units a second: the 25th unit starts 2.4 s after the first, and idle time is not saved up as a burst."""
    now = [100.0]
    slept: list[float] = []

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    pacer = Pacer(10, clock=lambda: now[0], sleep=sleep)
    for _ in range(25):
        pacer.wait()
    assert now[0] == pytest.approx(102.4) and sum(slept) == pytest.approx(2.4)
    now[0] += 60
    before = now[0]
    pacer.wait(5)
    pacer.wait()
    assert now[0] == pytest.approx(before + 0.5)
    with pytest.raises(ValueError):
        Pacer(0)


def test_every_write_passes_through_the_pacer(world, tmp_path):
    """One pacer unit per attempted write."""
    spent: list[float] = []

    class Counting:
        def wait(self, units=1.0):
            spent.append(units)

    summary = _run(world, tmp_path, write_pacer=Counting())
    assert summary["startsWritten"] == len(IDS) == len(spent)


def test_the_paged_scan_reads_the_whole_table_and_pays_for_each_page(world):
    """Seven items a page: every item is returned once, and each page but the last is paced by what it consumed."""
    spent: list[float] = []

    class Counting:
        def wait(self, units=1.0):
            spent.append(units)

    items = scan_catalog_items(Counting(), page_items=7)
    assert sorted(item["videoId"] for item in items) == sorted([*IDS, "own"])
    assert len(spent) >= len(items) // 7 and all(units > 0 for units in spent)


def test_failed_writes_do_not_lose_the_successful_ones_and_are_retried(world, tmp_path):
    """Every third write is throttled: the others reach Video Master AND the manifest, the failures stay eligible, and a re-run finishes."""
    failing = set(IDS[::3])

    def flaky(video_id, start, run_id):
        """Fail for the chosen videos, otherwise act normally."""
        if video_id in failing:
            raise RuntimeError("ThrottlingException")
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    first = _run(world, tmp_path, write_start=flaky)
    assert first["status"] == backfill.STATUS_PARTIAL
    assert (first["startsWritten"], first["writeFailed"]) == (len(IDS) - len(failing), len(failing))
    written = {video_id for video_id in IDS if video_id not in failing}
    assert {video_id for video_id, start in _manifest(world).items() if start == START} == written
    assert {video_id for video_id, start in _master().items() if start == START} == written

    second = _run(world, tmp_path)
    assert second["status"] == backfill.STATUS_COMPLETE and second["startsWritten"] == len(failing)
    assert _manifest(world) == _master()


def test_a_table_that_refuses_every_write_stops_the_run(world, tmp_path):
    """Consecutive batches that cannot be written abort instead of spending quota on the whole catalog."""
    def refuse(video_id, start, run_id):
        """Refuse every write."""
        raise RuntimeError("AccessDeniedException")

    summary = _run(world, tmp_path, write_start=refuse, batch_size=1)
    assert summary["abortedReason"].endswith("could not be written") and summary["youtubeRequests"] == 5 and summary["startsWritten"] == 0
    assert summary["status"] == backfill.STATUS_PARTIAL


def test_a_process_killed_after_the_writes_is_reconciled_on_the_next_run(world, tmp_path):
    """Video Master holds starts the checkpoint never recorded: the next run mirrors them to the manifest without asking YouTube again."""
    for video_id in IDS[:10]:
        assert dynamodb_store.set_video_actual_start(video_id, START, "killed-run")
    assert _manifest(world)[IDS[0]] is None
    asked: list[str] = []

    def get(youtube, ids):
        asked.extend(ids)
        return _youtube()(youtube, ids)

    summary = _run(world, tmp_path, get_statistics=get)
    assert summary["manifestReconciled"] >= 10 and not set(asked) & set(IDS[:10])
    assert _manifest(world) == _master()


def test_a_complete_catalog_rewrites_no_manifest_shard(world, tmp_path):
    """Reconciliation writes only shards with something missing, so a repeated run leaves every object's version unchanged."""
    _run(world, tmp_path)
    versions = {item["Key"]: item["ETag"] for item in world.list_objects_v2(Bucket=BUCKET)["Contents"]}
    again = _run(world, tmp_path)
    assert (again["eligible"], again["manifestReconciled"], again["manifestShardsPatched"]) == (0, 0, 0)
    assert {item["Key"]: item["ETag"] for item in world.list_objects_v2(Bucket=BUCKET)["Contents"]} == versions


@pytest.mark.parametrize("bad", ["1970-01-01T00:00:00Z", "2005-02-13T23:59:59Z", "2999-01-01T00:00:00Z"])
def test_an_impossible_start_is_never_written(world, tmp_path, bad):
    """Before YouTube existed or in the future: settled and reported, not stored."""
    summary = _run(world, tmp_path, get_statistics=_youtube(overrides={IDS[0]: bad}))
    assert summary["settledImplausibleStart"] == 1 and _master()[IDS[0]] is None and _manifest(world)[IDS[0]] is None
    assert json.loads((tmp_path / "cp.json").read_text(encoding="utf-8"))["settled"] == {IDS[0]: "implausibleStartTime"}


def test_the_plausible_window_includes_its_edges():
    """The first possible instant and a start a few minutes ahead of this machine's clock are accepted."""
    now = datetime(2026, 11, 29, tzinfo=timezone.utc)
    assert backfill.plausible_start("2005-02-14T00:00:00+00:00", now)
    assert backfill.plausible_start("2026-11-29T00:10:00+00:00", now)
    assert not backfill.plausible_start("2026-11-29T00:10:01+00:00", now)


def test_a_video_listed_twice_is_planned_once():
    """Duplicated rows never double the requests or the writes."""
    rows = [CatalogRow("a", "live", "completed", None, "2024"), CatalogRow("a", "live", "completed", None, "2024"), CatalogRow("b", "live", "completed")]
    plan = plan_backfill(rows)
    assert plan["_eligibleIds"] == ["a", "b"] and plan["eligible"] == 2 and sum(plan["eligibleByPublishedYear"].values()) == 2


def test_execute_requires_the_writer_deployment_confirmation(world, capsys):
    """--execute --yes alone is refused: older writers would erase what it stores."""
    before = _master()
    assert backfill.main(["--execute", "--yes"]) == 2
    assert "--writers-deployed" in capsys.readouterr().out and _master() == before


@pytest.mark.parametrize("option", ["--max-writes-per-second", "--max-read-units-per-second"])
def test_a_non_positive_pace_is_refused(world, option):
    """A pace of zero or less never starts."""
    assert backfill.main([option, "0"]) == 2


def test_the_ledger_records_intent_before_each_write_and_the_outcome_after(world, tmp_path):
    """Every written video has an intent and a written record; a later rejection cannot hide an earlier write."""
    seen_at_write: list[bool] = []

    def watching(video_id, start, run_id):
        """Check the ledger already announces this write, then write."""
        recorded = (tmp_path / "ledger.jsonl").read_text(encoding="utf-8")
        seen_at_write.append(f'"videoId": "{video_id}"' in recorded and f'"runId": "{run_id}"' in recorded)
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    _run(world, tmp_path, write_start=watching)
    assert all(seen_at_write) and len(seen_at_write) == len(IDS)
    states = Ledger.latest(tmp_path / "ledger.jsonl")
    assert states == {(video_id, START): "written" for video_id in IDS}
    later = Ledger(tmp_path / "ledger.jsonl")
    later.start_run("later-run", BUCKET, dynamodb_store.VIDEO_MASTER_TABLE)
    later.append([{"videoId": IDS[0], "actualStartAt": START, "state": state, "runId": "later-run"} for state in ("intent", "rejected")])
    assert Ledger.latest(tmp_path / "ledger.jsonl")[(IDS[0], START)] == "written"


def test_rollback_removes_exactly_what_was_written_and_is_idempotent(world, tmp_path, capsys):
    """After a backfill, the rollback restores Video Master and manifest to their previous values; the untouched own start survives."""
    before_master, before_manifest = _master(), _manifest(world)
    _run(world, tmp_path)
    ledger = str(tmp_path / "ledger.jsonl")

    assert rollback.main(["--ledger", ledger]) == 0  # dry run
    assert "ledgerEntries: 24" in capsys.readouterr().out and _master()[IDS[0]] == START

    assert rollback.main(["--ledger", ledger, "--execute", "--yes", "--max-writes-per-second", "1000"]) == 0
    assert _master() == before_master and _manifest(world) == before_manifest
    assert _master()["own"] == "2023-01-01T00:00:00+00:00"

    assert rollback.main(["--ledger", ledger, "--execute", "--yes", "--max-writes-per-second", "1000"]) == 0
    assert "removed: 0" in capsys.readouterr().out and _master() == before_master


@pytest.mark.parametrize("keeps_run_id", [False, True])
def test_rollback_keeps_a_value_that_changed_since(world, tmp_path, keeps_run_id):
    """Another job's later value is not removed, in Video Master or in the manifest. If it still sits beside this ledger's run id, it is also listed
    for review instead of being counted as gone."""
    _run(world, tmp_path)
    newer = "2024-03-14T17:00:00+00:00"
    video = dynamodb_store.get_video(IDS[0])
    from dataclasses import replace

    changed = replace(video, actual_start_at=newer, actual_start_backfill_run=video.actual_start_backfill_run if keeps_run_id else None)
    dynamodb_store.upsert_videos([changed])
    publish_manifest_from_master(world)
    entries = rollback.planned_entries(tmp_path / "ledger.jsonl")
    summary = rollback.run_rollback(entries, manifest_store=S3TrackingManifestStore(BUCKET, s3_client=world))
    assert (summary["removed"], summary["alreadyGone"], summary["unproven"], summary["failed"]) == (
        len(IDS) - 1, int(not keeps_run_id), int(keeps_run_id), 0)
    assert summary["status"].startswith("NEEDS REVIEW" if keeps_run_id else "COMPLETE")
    assert _master()[IDS[0]] == newer == _manifest(world)[IDS[0]]
    assert all(_master()[video_id] is None and _manifest(world)[video_id] is None for video_id in IDS[1:])


def test_rollback_that_fails_for_a_video_leaves_its_manifest_value_and_finishes_on_a_rerun(world, tmp_path):
    """A failed removal is reported as PARTIAL and repaired by running again."""
    _run(world, tmp_path)
    ledger = Ledger(tmp_path / "ledger.jsonl")
    store = S3TrackingManifestStore(BUCKET, s3_client=world)

    def flaky(video_id, value, run_id):
        """Fail for the chosen videos, otherwise act normally."""
        if video_id == IDS[5]:
            raise RuntimeError("throttled")
        return rollback.remove_actual_start(video_id, value, run_id)

    first = rollback.run_rollback(rollback.planned_entries(ledger.path), manifest_store=store, ledger=ledger, remove=flaky)
    assert first["failed"] == 1 and first["status"].startswith("PARTIAL")
    assert _master()[IDS[5]] == START == _manifest(world)[IDS[5]]
    second = rollback.run_rollback(rollback.planned_entries(ledger.path), manifest_store=store, ledger=ledger)
    assert second["status"] == "COMPLETE" and second["removed"] == 1 and second["alreadyRolledBack"] == len(IDS) - 1
    assert _manifest(world)[IDS[5]] is None and _master()[IDS[5]] is None


@pytest.mark.parametrize("argv", [["--execute"], ["--max-writes-per-second", "0"]])
def test_rollback_guards_refuse_before_anything_is_touched(world, tmp_path, argv):
    """Unsafe flags exit 2."""
    (tmp_path / "l.jsonl").write_text("", encoding="utf-8")
    assert rollback.main(["--ledger", str(tmp_path / "l.jsonl"), *argv]) == 2


def test_rollback_refuses_a_damaged_ledger_and_a_missing_bucket(world, tmp_path, monkeypatch):
    """Nothing runs from a file that is not a ledger, or without an explicit bucket."""
    (tmp_path / "bad.jsonl").write_text("not a record\n", encoding="utf-8")
    assert rollback.main(["--ledger", str(tmp_path / "bad.jsonl"), "--execute", "--yes"]) == 2
    monkeypatch.delenv("YOBI_HISTORY_BUCKET")
    assert rollback.main(["--ledger", str(tmp_path / "bad.jsonl"), "--execute", "--yes"]) == 2

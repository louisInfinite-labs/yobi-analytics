"""F37 validation (TEST-ONLY, moto only): the one-time backfill driven through the REAL Video Master writer (set_video_actual_start) and the REAL manifest
patch (patch_shard) against fake AWS, then through the reducer to the API. YouTube is a scripted fake: the real client is never built, so no key,
no quota and no network are involved. Complements tests/scripts/backfill/test_backfill_video_actual_start.py, which uses in-memory fakes only."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest
from moto import mock_aws

from analytics import ranking_reducer
from api import api_handler
from collection.youtube_client import SKIP_REASON_NO_DATA
from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill.backfill_video_actual_start import Checkpoint, rows_from_master_items, run_backfill
from stores import dynamodb_store
from stores.history_store import HistoryRow, S3HistoryStore, partition_history_rows
from tests import f37_events
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, yesterday_in_tokyo
from tracking.tracking_manifest import S3TrackingManifestStore
from tracking.video_master import Video

pytestmark = pytest.mark.usefixtures("frozen_clock", "no_waiting_time")  # the tests build videos on fixed dates: the clock stands still on the day they were written against


@pytest.fixture
def world(monkeypatch):
    """Fake S3 + Video Master, 120 completed livestreams without a start, a few ineligible rows."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        s3 = create_world()
        videos = [Video(video_id=f"ls-{i:03d}", creator_id=CREATOR, title=f"t{i}", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm",
                        content_type="live", live_status="completed", topic="chatting") for i in range(120)]
        videos += [Video(video_id="up-1", creator_id=CREATOR, title="u", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm", content_type="upload", live_status=None),
                   Video(video_id="soon", creator_id=CREATOR, title="s", published_at="2026-12-01T05:00:00+00:00", activity_state="Hot", content_type="live", live_status="upcoming"),
                   Video(video_id="done", creator_id=CREATOR, title="d", published_at="2024-03-15T05:00:00+00:00", activity_state="Warm", content_type="live", live_status="completed",
                         actual_start_at="2024-03-15T01:00:00+00:00")]
        dynamodb_store.upsert_videos(videos)
        publish_manifest_from_master(s3)
        yield s3


class _ScriptedYouTube:
    """get_statistics replacement: ids ending in 7 are 'deleted' (not returned), ids ending in 3 report no start time, the rest return a real start."""

    def __init__(self):
        self.requests: list[list[str]] = []

    def __call__(self, youtube, ids):
        self.requests.append(list(ids))
        videos, skipped = [], {}
        for video_id in ids:
            if video_id.endswith("7"):
                skipped[video_id] = SKIP_REASON_NO_DATA
                continue
            entry = {"videoId": video_id, "contentType": "live", "liveStatus": "completed", "viewCount": 1}
            if not video_id.endswith("3"):
                entry["actualStartTime"] = "2024-03-14T16:30:00Z"  # 01:30 JST on 3/15: dated by the Tokyo calendar, not by UTC
            videos.append(entry)
        return videos, skipped


def _rows():
    return rows_from_master_items(dynamodb_store.scan_video_actual_start_items())


def _run(world, checkpoint, youtube, **kwargs):
    return run_backfill(
        _rows(), execute=True, checkpoint=checkpoint, manifest_store=S3TrackingManifestStore(BUCKET, s3_client=world),
        youtube_factory=lambda: object(), get_statistics=youtube, write_start=dynamodb_store.set_video_actual_start, **kwargs,
    )


def test_a_dry_run_reads_only_and_writes_nothing(world, capsys):
    """main() with no flags: plans from the (fake) Video Master, builds no YouTube client, and leaves every item and manifest shard byte-identical."""
    before_master = {v.video_id: v for v in dynamodb_store.load_videos()}
    before_manifest = {k["Key"]: world.get_object(Bucket=BUCKET, Key=k["Key"])["Body"].read() for k in world.list_objects_v2(Bucket=BUCKET)["Contents"]}

    exit_code = backfill.main(["--creator", CREATOR, "--checkpoint", "f37_validation_unused_checkpoint.json"])  # checkpoint path is only read in execute mode
    out = capsys.readouterr().out

    assert exit_code == 0 and "DRY RUN" in out
    assert {v.video_id: v for v in dynamodb_store.load_videos()} == before_master
    assert {k["Key"]: world.get_object(Bucket=BUCKET, Key=k["Key"])["Body"].read() for k in world.list_objects_v2(Bucket=BUCKET)["Contents"]} == before_manifest


@pytest.mark.parametrize("argv,expected", [
    (["--execute"], 2),                                  # --yes missing
    (["--execute", "--ranking-dir", "x", "--yes"], 2),   # an offline sample is never a write source
    (["--probe-only"], 2),                               # probing needs --yes
    (["--probe-only", "--yes", "--execute"], 2),
    (["--batch-size", "0"], 2),
])
def test_the_guards_refuse_before_anything_is_touched(world, argv, expected, capsys):
    """Every unsafe flag combination exits 2 and leaves Video Master untouched."""
    before = {v.video_id: v for v in dynamodb_store.load_videos()}
    assert backfill.main(argv) == expected
    assert {v.video_id: v for v in dynamodb_store.load_videos()} == before


def test_execute_without_a_bucket_is_refused(world, monkeypatch, capsys):
    """--execute --yes with YOBI_HISTORY_BUCKET unset exits 2 (no fallback to a default/production bucket)."""
    monkeypatch.delenv("YOBI_HISTORY_BUCKET")
    assert backfill.main(["--execute", "--yes"]) == 2
    assert "YOBI_HISTORY_BUCKET" in capsys.readouterr().out


def test_probe_only_writes_nothing(world):
    """--probe-only asks (the fake) YouTube and reports recoverability, but never touches Video Master, the manifest or a checkpoint."""
    before = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()}
    youtube = _ScriptedYouTube()
    summary = run_backfill(_rows(), execute=True, probe_only=True, youtube_factory=lambda: object(), get_statistics=youtube, write_start=lambda *a: pytest.fail("probe-only must not write"))
    assert summary["probeRecoverable"] > 0
    assert {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()} == before


def test_execute_dates_the_back_catalog_end_to_end_and_is_idempotent(world, tmp_path, monkeypatch):
    """Execute on fake AWS: starts reach Video Master (conditionally) and the manifest, unavailable/no-start rows are settled and never guessed, a
    second run writes nothing, and after the reducer the API places the streams on the right Tokyo date."""
    checkpoint = Checkpoint.load(tmp_path / "checkpoint.json")
    youtube = _ScriptedYouTube()
    summary = _run(world, checkpoint, youtube)

    master = {v.video_id: v for v in dynamodb_store.load_videos()}
    started = [v for v in master.values() if v.video_id.startswith("ls-") and v.actual_start_at]
    ends7 = [v for v in master.values() if v.video_id.startswith("ls-") and v.video_id.endswith("7")]
    ends3 = [v for v in master.values() if v.video_id.startswith("ls-") and v.video_id.endswith("3")]
    assert summary["status"] == backfill.STATUS_COMPLETE, summary
    assert summary["startsWritten"] == len(started) and len(started) == 120 - len(ends7) - len(ends3)
    assert all(v.actual_start_at == "2024-03-14T16:30:00+00:00" for v in started)
    assert all(v.actual_start_at is None for v in ends7 + ends3)                     # never guessed from publishedAt
    assert master["done"].actual_start_at == "2024-03-15T01:00:00+00:00"            # the stored one was not even requested
    assert master["up-1"].actual_start_at is None and master["soon"].actual_start_at is None
    assert {vid for batch in youtube.requests for vid in batch}.isdisjoint({"done", "up-1", "soon"})
    assert summary["settledUnavailable"] == len(ends7) and summary["settledNoStart"] == len(ends3)

    manifest = {}
    for shard in range(16):
        manifest.update({e.video_id: e for e in S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard)})
    assert sum(1 for e in manifest.values() if e.actual_start_at) == len(started) + 1  # + the one that already had a start

    # idempotent: a second run (fresh checkpoint file from disk) requests only what was not settled and writes nothing new
    checkpoint2 = Checkpoint.load(tmp_path / "checkpoint.json")
    second = _run(world, checkpoint2, _ScriptedYouTube())
    assert second["startsWritten"] == 0 and second["eligible"] == 0 and second["status"] == backfill.STATUS_COMPLETE

    # reducer -> API: the streams now appear under 3/15 (Tokyo), the unrecoverable ones are disclosed as undated
    day = yesterday_in_tokyo()
    rows = [HistoryRow(video_id=v.video_id, creator_id=CREATOR, view_count=5, observed_at=f"{day.isoformat()}T18:00:00+09:00", availability_status="available",
                       content_type=v.content_type, live_status=v.live_status) for v in master.values()]
    for shard, shard_rows in partition_history_rows(rows).items():
        S3HistoryStore(BUCKET, s3_client=world).write_daily_shard(day, shard, shard_rows)
    ranking_reducer._build_and_persist_video_rankings(report_date=day, generated_at="2026-11-25T18:05:00+09:00")
    response = api_handler.lambda_handler(f37_events.event(CREATOR, {"month": "3", "day": "15", "excludeShorts": "false"}), None)
    body = json.loads(response["body"])
    assert response["statusCode"] == 200
    assert body["total"] == len(started) + 2         # backfilled + 'done' (3/15 JST) + the upload published on 3/15
    assert body["coverage"]["undatedLivestreams"] == len(ends7) + len(ends3)


def test_a_crash_between_the_master_write_and_the_manifest_patch_is_repaired_on_the_next_run(world, tmp_path):
    """The checkpoint's manifestPending survives a failed manifest patch: re-running mirrors the already-written starts without re-requesting YouTube."""
    path = tmp_path / "checkpoint.json"
    calls = {"n": 0}

    def flaky_patch(store, shard, apply):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("S3 outage")
        return backfill.patch_shard(store, shard, apply)

    with pytest.raises(RuntimeError):
        run_backfill(_rows(), execute=True, checkpoint=Checkpoint.load(path), manifest_store=S3TrackingManifestStore(BUCKET, s3_client=world),
                     youtube_factory=lambda: object(), get_statistics=_ScriptedYouTube(), write_start=dynamodb_store.set_video_actual_start, patch=flaky_patch)
    assert json.loads(path.read_text(encoding="utf-8"))["manifestPending"]  # starts written to Video Master, manifest not yet patched

    recovery = _ScriptedYouTube()
    summary = _run(world, Checkpoint.load(path), recovery)
    assert summary["manifestShardsPatched"] >= 1
    assert json.loads(path.read_text(encoding="utf-8"))["manifestPending"] == {}
    manifest_with_start = sum(
        1 for shard in range(16) for e in S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard) if e.actual_start_at
    )
    master_with_start = sum(1 for v in dynamodb_store.load_videos() if v.actual_start_at)
    assert manifest_with_start == master_with_start

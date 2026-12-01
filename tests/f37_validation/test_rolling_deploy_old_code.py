"""F37 validation (TEST-ONLY): rolling-deploy compatibility with the PRE-F37 code. Imports nothing from the old tree into this process: the develop
tree (exported with `git archive`, path in env F37_OLD_SRC_ROOT) runs in a subprocess against NEW-format bytes written by this branch's code."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from moto import mock_aws

from analytics import ranking_reducer
from stores import dynamodb_store
from stores.history_store import HistoryRow, S3HistoryStore, partition_history_rows, shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, yesterday_in_tokyo
from tracking.tracking_manifest import S3TrackingManifestStore, deserialize_manifest, manifest_key
from tracking.video_master import Video

OLD_ROOT = os.environ.get("F37_OLD_SRC_ROOT")
_AVAILABLE = bool(OLD_ROOT) and (Path(OLD_ROOT or ".") / "src").is_dir()
if os.environ.get("F37_REQUIRE_OLD_SRC") == "1" and not _AVAILABLE:  # CI (scripts/testing/rolling_deploy_gate.py): never skip silently
    raise RuntimeError("F37_REQUIRE_OLD_SRC is set but F37_OLD_SRC_ROOT holds no exported source")
pytestmark = pytest.mark.skipif(not _AVAILABLE, reason="F37_OLD_SRC_ROOT (an exported develop tree) is not set")

START = "2025-03-15T01:00:00+00:00"


@pytest.fixture
def new_format_data(monkeypatch, tmp_path):
    """A NEW-format manifest shard and ranking result for one started livestream, produced by this branch's real code on moto."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        s3 = create_world()
        dynamodb_store.upsert_videos([Video(video_id="ls-1", creator_id=CREATOR, title="t", published_at="2025-03-15T05:00:00+00:00", activity_state="Hot",
                                            content_type="live", live_status="completed", topic="chatting", actual_start_at=START)])
        publish_manifest_from_master(s3)
        day = yesterday_in_tokyo()
        row = HistoryRow(video_id="ls-1", creator_id=CREATOR, view_count=9, observed_at=f"{day.isoformat()}T18:00:00+09:00", availability_status="available",
                         content_type="live", live_status="completed")
        for shard, rows in partition_history_rows([row]).items():
            S3HistoryStore(BUCKET, s3_client=s3).write_daily_shard(day, shard, rows)
        ranking_reducer._build_and_persist_video_rankings(report_date=day, generated_at="2026-11-25T18:05:00+09:00")
        shard_path = tmp_path / "shard.parquet"
        shard_path.write_bytes(s3.get_object(Bucket=BUCKET, Key=manifest_key(shard_for_video("ls-1")))["Body"].read())
        ranking_key = next(o["Key"] for o in s3.list_objects_v2(Bucket=BUCKET)["Contents"] if "ranking" in o["Key"])
        result_path = tmp_path / "result.json"
        result_path.write_bytes(s3.get_object(Bucket=BUCKET, Key=ranking_key)["Body"].read())
        yield shard_path, result_path, tmp_path


def _probe(new_format_data) -> tuple[dict, bytes]:
    shard_path, result_path, tmp_path = new_format_data
    rewritten = tmp_path / "rewritten.parquet"
    probe = Path(__file__).with_name("old_code_probe.py")
    completed = subprocess.run([sys.executable, "-I", str(probe), OLD_ROOT, str(shard_path), str(rewritten), str(result_path)],
                               capture_output=True, text=True, timeout=240, env={**os.environ, "PYTHONUTF8": "1"})
    assert completed.returncode == 0, completed.stderr[-2000:]
    return json.loads(completed.stdout.strip().splitlines()[-1]), rewritten.read_bytes()


def test_old_readers_accept_the_new_manifest_and_ranking_result(new_format_data):
    """Deploy order: collector/reducer first, old API still serving. The old code reads the new manifest (the extra parquet column is ignored)
    and serves the new ranking JSON on /videos/recent without error."""
    result, _ = _probe(new_format_data)
    assert result["oldManifestHasField"] is False   # it really is the pre-F37 code
    assert result["oldReaderEntryCount"] == 1
    assert result["oldRecentOk"] is True, result
    assert result["oldRecentCount"] == 1
    assert result["oldHasOnThisDay"] is False
    assert result["oldReadsMarkedRecord"] == "ls-1"   # old code ignores the backfill's attributes instead of rejecting the record


def test_an_old_manifest_writer_drops_the_start_until_a_new_writer_runs_known_hazard(new_format_data):
    """KNOWN MIXED-VERSION HAZARD: an OLD (pre-F37) process that patches a manifest shard (patch_shard: read, replace(), write back) re-serialises
    entries through the old schema, so every actualStartAt in that shard disappears from the manifest. Video Master still has the start; the next NEW
    daily run mirrors it back (see test_the_new_daily_run_heals_an_old_schema_manifest_from_video_master). It only matters in the window where an old
    collector/history-worker Lambda still runs after the reducer is new, i.e. a partial rollout."""
    _, rewritten = _probe(new_format_data)
    assert deserialize_manifest(rewritten)[0].actual_start_at is None
    shard_path = new_format_data[0]
    assert deserialize_manifest(shard_path.read_bytes())[0].actual_start_at == START   # control: the new-format shard did carry it

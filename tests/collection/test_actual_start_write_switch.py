"""F37 writer switch (moto only, no network): storing a NEW actualStartAt happens only when the function's YOBI_ACTUAL_START_WRITES is exactly "true".

Off (the default): no start is added anywhere and a start already stored is still kept. The switch says nothing about the other writers, so a row that
another writer could give a start to takes the conditional put either way."""

from __future__ import annotations

from dataclasses import replace

import boto3
import pytest
from botocore.client import BaseClient
from moto import mock_aws

from collection.history_worker import require_conditional_write_support
from stores import dynamodb_store
from stores.history_store import shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tests.tracking.test_livestream_lifecycle import _live_then_vanish, _probe, dynamo, world  # noqa: F401  (the lifecycle harness)
from tracking.tracking_manifest import S3TrackingManifestStore, patch_shard
from tracking.video_master import ACTUAL_START_WRITES_ENV, Video, VideoMasterError, actual_start_writes_enabled

pytestmark = pytest.mark.usefixtures("frozen_clock")  # the tests build videos on fixed dates: the clock stands still on the day they were written against

START = "2026-11-24T10:00:00+00:00"
OFF_VALUES = [None, "", "false", "TRUE", "True", "1", "yes", " true", "true "]


def _set(monkeypatch, value) -> None:
    """Set the switch to `value`, or remove it for None."""
    if value is None:
        monkeypatch.delenv(ACTUAL_START_WRITES_ENV, raising=False)
    else:
        monkeypatch.setenv(ACTUAL_START_WRITES_ENV, value)


@pytest.mark.parametrize("value", OFF_VALUES)
def test_only_the_exact_value_true_switches_writes_on(monkeypatch, value):
    """Unset, or any other spelling, is off."""
    _set(monkeypatch, value)
    assert actual_start_writes_enabled() is False


def test_true_switches_writes_on(monkeypatch):
    """The one accepted value."""
    _set(monkeypatch, "true")
    assert actual_start_writes_enabled() is True


@pytest.fixture
def bucket(monkeypatch):
    """Fake S3 and Video Master."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


def _stream(video_id="ls-switch", **extra) -> Video:
    """A completed livestream without a start."""
    return Video(video_id=video_id, creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="live",
                 live_status="completed", topic="chatting", **extra)


def _daily_run(bucket, monkeypatch) -> list[str]:
    """One daily observation that reports a start; returns the Video Master write operations it made."""
    operations: list[str] = []
    real = BaseClient._make_api_call

    def record(client, operation, params):
        """Note every Video Master write operation."""
        if client.meta.service_model.service_name == "dynamodb" and operation.startswith(("Put", "Update", "BatchWrite")):
            operations.append(operation)
        return real(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    observation = {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "completed",
                   "actualStartTime": "2026-11-24T10:00:00Z"}
    run_daily_shards(bucket, monkeypatch, {"ls-switch": observation}, yesterday_in_tokyo())
    return operations


def _manifest_start() -> str | None:
    """The start the manifest holds for the test stream."""
    entries = S3TrackingManifestStore(BUCKET).read_shard(shard_for_video("ls-switch"))
    return {e.video_id: e for e in entries}["ls-switch"].actual_start_at


@pytest.mark.parametrize("value", [None, "false", "TRUE"])
def test_switched_off_the_daily_run_stores_no_start(bucket, monkeypatch, value):
    """Nothing in Video Master or the manifest; the scheduler update itself is still applied, by the conditional put for this undated livestream."""
    _set(monkeypatch, value)
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(bucket)

    operations = _daily_run(bucket, monkeypatch)

    after = dynamodb_store.get_video("ls-switch")
    assert operations == ["PutItem"]
    assert after.actual_start_at is None and after.snapshot_count == 1
    assert _manifest_start() is None


def test_switched_on_the_same_run_stores_the_start_with_a_conditional_put(bucket, monkeypatch):
    """Control."""
    _set(monkeypatch, "true")
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(bucket)

    operations = _daily_run(bucket, monkeypatch)

    assert operations == ["PutItem"]
    assert dynamodb_store.get_video("ls-switch").actual_start_at == START
    assert _manifest_start() == START


def test_switching_off_again_keeps_what_was_stored(bucket, monkeypatch):
    """A start stored while on survives later runs with the switch off, in Video Master and in the manifest."""
    _set(monkeypatch, None)
    dynamodb_store.upsert_videos([_stream(actual_start_at="2026-11-24T08:00:00+00:00")])
    publish_manifest_from_master(bucket)

    _daily_run(bucket, monkeypatch)

    assert dynamodb_store.get_video("ls-switch").actual_start_at == "2026-11-24T08:00:00+00:00"
    assert _manifest_start() == "2026-11-24T08:00:00+00:00"


class _StoreWithoutGuard:
    """Stands for a store module lacking the guarded methods."""


@pytest.mark.parametrize("value", [None, "true"])
def test_a_store_module_without_the_guarded_methods_is_refused_whatever_the_switch_says(monkeypatch, value):
    """Another writer's start must never be replaced, so the deployment check does not depend on this worker's switch."""
    import types

    from collection.history_worker import VideoMasterStoreMismatchError

    old = types.ModuleType("stores.dynamodb_store")
    with pytest.raises(VideoMasterStoreMismatchError):
        require_conditional_write_support(old)
    _set(monkeypatch, value)
    from collection.history_worker import _write_scheduler_updates

    with pytest.raises(VideoMasterStoreMismatchError):
        _write_scheduler_updates([], video_master_store=old)


@pytest.mark.parametrize("value, expected", [(None, None), ("false", None), ("true", "2026-10-15T09:05:00+00:00")])
def test_the_completion_lifecycle_stores_a_start_only_when_switched_on(world, monkeypatch, value, expected):
    """The stream is completed either way; the start is added only with the switch on."""
    _set(monkeypatch, value)
    world.probes = {"v1": _probe(actualStartTime="2026-10-15T09:05:00Z", publishedAt="2026-10-15T13:00:00Z")}

    summary = _live_then_vanish(world)

    [video] = [v for v in dynamodb_store.load_videos() if v.video_id == "v1"]
    assert summary["confirmedCompleted"] == ["v1"]
    assert video.live_status == "completed" and video.actual_start_at == expected


def test_switched_off_an_observed_start_never_reaches_the_manifest_even_without_a_master_row(bucket, monkeypatch):
    """The pre-write manifest save must see no start while off: here no Video Master write follows that could overwrite one."""
    _set(monkeypatch, None)
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(bucket)
    boto3.resource("dynamodb").Table(dynamodb_store.VIDEO_MASTER_TABLE).delete_item(Key={"videoId": "ls-switch"})

    _daily_run(bucket, monkeypatch)

    assert _manifest_start() is None


@pytest.mark.parametrize("value", [None, "true"])
def test_rows_written_before_a_failed_conditional_put_still_reach_the_manifest(bucket, monkeypatch, value):
    """A throttled guarded write fails the shard; the rows the batch already wrote are mirrored first, because a retry skips them."""
    _set(monkeypatch, value)
    plain_id = next(f"up-{n}" for n in range(10_000) if shard_for_video(f"up-{n}") == shard_for_video("ls-switch"))
    plain = Video(video_id=plain_id, creator_id=CREATOR, title="u", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="upload",
                  topic="chatting")  # an upload can never be given a start, so it goes out in the batch
    dynamodb_store.upsert_videos([_stream(), plain])
    publish_manifest_from_master(bucket)
    patch_shard(S3TrackingManifestStore(BUCKET), shard_for_video(plain_id), lambda entries: [
        replace(e, content_type=None) if e.video_id == plain_id else e for e in entries])  # so the manifest patch is visible

    def throttled(*args, **kwargs):
        """The conditional write is refused by the table."""
        raise VideoMasterError("throttled")

    monkeypatch.setattr(dynamodb_store, "put_video_if_live_state_unchanged", throttled)
    observations = {
        "ls-switch": {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "completed"},
        plain_id: {"title": "u", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": "upload", "liveStatus": None},
    }
    with pytest.raises(VideoMasterError):
        run_daily_shards(bucket, monkeypatch, observations, yesterday_in_tokyo())

    entries = {e.video_id: e for e in S3TrackingManifestStore(BUCKET).read_shard(shard_for_video(plain_id))}
    assert dynamodb_store.get_video(plain_id).content_type == "upload"
    assert entries[plain_id].content_type == "upload"

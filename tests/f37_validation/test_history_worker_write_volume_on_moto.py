"""F37 history worker, switch off: what the scheduler write-back sends to Video Master, as measurable requirements (moto only, no network).

The old comparison "write calls identical to the pre-F37 package" cannot hold by design: a livestream another writer could still give a start to (or whose status
it could still change) goes through the conditional put, one PutItem each, instead of the batched put. These tests replace it with what must hold instead:
the exact number of conditional puts and batch requests, the SAME number of write units and the SAME stored data as the old batch, bounded retries on a
conflict, and a failed shard that still reports what it wrote. The shape is that of a real daily run (about 63% livestreams, none with a start), scaled down."""

from __future__ import annotations

import math
import types
from collections import Counter
from dataclasses import replace

import boto3
import pytest
from botocore.client import BaseClient
from moto import mock_aws

import collection.history_worker as history_worker
from stores import dynamodb_store
from tracking.video_master import Video, VideoMasterError

UPLOADS, COMPLETED, UPCOMING, LIVE = 60, 100, 5, 2
LIVESTREAMS = COMPLETED + UPCOMING + LIVE
CHECKED = "2026-12-07T18:00:00+09:00"


@pytest.fixture
def table(monkeypatch):
    """Fake Video Master."""
    monkeypatch.setenv("AWS_DEFAULT_REGION", "ap-northeast-1")
    with mock_aws():
        boto3.client("dynamodb", region_name="ap-northeast-1").create_table(
            TableName=dynamodb_store.VIDEO_MASTER_TABLE,
            AttributeDefinitions=[{"AttributeName": "videoId", "AttributeType": "S"}, {"AttributeName": "creatorId", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "videoId", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {"IndexName": dynamodb_store.CREATOR_ID_INDEX, "KeySchema": [{"AttributeName": "creatorId", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield


def _video(video_id: str, content_type: str, live_status: str | None = None, **extra) -> Video:
    """One stored row."""
    return Video(video_id=video_id, creator_id="c1", title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type=content_type,
                 live_status=live_status, topic="chatting", **extra)


def _daily_rows() -> list[Video]:
    """The rows of a scaled-down daily run: uploads, completed livestreams without a start, upcoming and live streams."""
    return (
        [_video(f"up{i:04d}", "upload") for i in range(UPLOADS)]
        + [_video(f"lc{i:04d}", "live", "completed") for i in range(COMPLETED)]
        + [_video(f"lu{i:04d}", "live", "upcoming") for i in range(UPCOMING)]
        + [_video(f"ll{i:04d}", "live", "live") for i in range(LIVE)]
    )


def _baselines(rows: list[Video]) -> list[tuple[Video, Video]]:
    """(stored row, the scheduler update built from it)."""
    return [(row, replace(row, last_checked_at=CHECKED)) for row in rows]


def _count_writes(monkeypatch) -> Counter:
    """Count Video Master write requests by kind, and the items each carries (the write units: every item here is under 1 KB)."""
    counts: Counter = Counter()
    real = BaseClient._make_api_call

    def record(client, operation, params):
        """Note one write request."""
        if client.meta.service_model.service_name == "dynamodb":
            if operation == "BatchWriteItem":
                counts["BatchWriteItem"] += 1
                counts["items"] += sum(len(requests) for requests in params["RequestItems"].values())
            elif operation == "PutItem":
                counts["PutItem"] += 1
                counts["items"] += 1
            elif operation in {"UpdateItem", "DeleteItem"}:
                counts[operation] += 1
        return real(client, operation, params)

    monkeypatch.setattr(BaseClient, "_make_api_call", record)
    return counts


def _store_with_put(put) -> types.ModuleType:
    """The real Video Master store module with its guarded put replaced (the worker only accepts a module, as deployed)."""
    module = types.ModuleType("stores.dynamodb_store")
    module.__dict__.update({name: getattr(dynamodb_store, name) for name in dir(dynamodb_store) if not name.startswith("__")})
    module.put_video_if_live_state_unchanged = put
    return module


def _stored() -> dict[str, dict]:
    """Every stored item, by video id."""
    return {item["videoId"]: item for item in dynamodb_store._resource().Table(dynamodb_store.VIDEO_MASTER_TABLE).scan()["Items"]}  # noqa: SLF001


def test_every_livestream_without_a_start_takes_one_conditional_put_and_the_rest_one_batch(table, monkeypatch):
    """Requirement 1: exactly one PutItem per livestream (no start stored anywhere yet), batches of 25 for the rest, no other write kind."""
    rows = _daily_rows()
    dynamodb_store.upsert_videos(rows)
    counts = _count_writes(monkeypatch)

    applied = history_worker._write_scheduler_updates(_baselines(rows), video_master_store=dynamodb_store)  # noqa: SLF001

    assert counts["PutItem"] == LIVESTREAMS
    assert counts["BatchWriteItem"] == math.ceil(UPLOADS / 25)
    assert counts["UpdateItem"] == 0 and counts["DeleteItem"] == 0
    assert len(applied) == len(rows)


def test_the_guarded_path_costs_the_same_write_units_and_stores_the_same_data_as_the_old_batch(table, monkeypatch):
    """Requirement 2: capacity is unchanged (one item written per row either way) and the stored result equals what the pre-F37 single batch stored."""
    rows = _daily_rows()
    dynamodb_store.upsert_videos(rows)
    old_counts = _count_writes(monkeypatch)
    dynamodb_store.upsert_videos([update for _row, update in _baselines(rows)])  # what the pre-F37 worker did: everything in one batched put
    old_items, old_stored = old_counts["items"], _stored()
    old_requests = old_counts["PutItem"] + old_counts["BatchWriteItem"]
    dynamodb_store.upsert_videos(rows)  # back to the starting state
    old_counts.clear()

    history_worker._write_scheduler_updates(_baselines(rows), video_master_store=dynamodb_store)  # noqa: SLF001

    assert old_counts["items"] == old_items == len(rows)  # same write units
    assert old_requests == math.ceil(len(rows) / 25)  # the old path: one batched put
    assert old_counts["PutItem"] + old_counts["BatchWriteItem"] > old_requests  # the new path: many more requests, the measured cost of the guard
    assert _stored() == old_stored  # same data


def test_a_livestream_that_is_completed_and_has_its_start_is_back_in_the_batch(table, monkeypatch):
    """Requirement 3 (the steady state): once starts are stored the guarded set shrinks to the livestreams that can still change."""
    started = [_video(f"ls{i:03d}", "live", "completed", actual_start_at="2026-11-24T10:00:00+00:00") for i in range(30)]
    dynamodb_store.upsert_videos(started)
    counts = _count_writes(monkeypatch)

    history_worker._write_scheduler_updates(_baselines(started), video_master_store=dynamodb_store)  # noqa: SLF001

    assert counts["PutItem"] == 0 and counts["BatchWriteItem"] == math.ceil(30 / 25)


def test_a_conflict_costs_one_re_read_and_one_more_put_and_a_row_that_never_settles_stops_at_the_bound(table, monkeypatch, capsys):
    """Requirement 4: retries are bounded. Another writer changes the status of 5 rows once, and of one row on every attempt."""
    rows = [_video(f"ll{i:03d}", "live", "upcoming") for i in range(40)]
    dynamodb_store.upsert_videos(rows)
    once, never = {f"ll{i:03d}" for i in range(0, 40, 8)}, "ll001"
    attempts: Counter = Counter()
    real_put = dynamodb_store.put_video_if_live_state_unchanged

    def racing_put(video, **kwargs):
        """Another writer (the lifecycle) changes the status just before this put, the first time for `once` and every time for `never`."""
        attempts[video.video_id] += 1
        if (video.video_id in once and attempts[video.video_id] == 1) or video.video_id == never:
            dynamodb_store.set_video_live_status(video.video_id, "live" if attempts[video.video_id] % 2 else "upcoming")
        return real_put(video, **kwargs)

    module = _store_with_put(racing_put)
    counts = _count_writes(monkeypatch)

    applied = history_worker._write_scheduler_updates(_baselines(rows), video_master_store=module)  # noqa: SLF001

    assert attempts[never] == history_worker._GUARDED_PUT_MAX_ATTEMPTS  # noqa: SLF001
    assert all(attempts[video_id] == 2 for video_id in once)
    assert counts["PutItem"] == 40 + len(once) + (history_worker._GUARDED_PUT_MAX_ATTEMPTS - 1)  # noqa: SLF001
    assert never not in {video.video_id for video in applied} and len(applied) == 39  # the unsettled row is left for the next observation
    assert f"{never!r} kept changing" in capsys.readouterr().out


def test_a_write_that_fails_stops_the_shard_but_reports_what_it_already_wrote(table):
    """Requirement 5: a throttle that survives the SDK's retries surfaces as VideoMasterError; the rows written before it are still returned for the manifest."""
    rows = [_video(f"ll{i:03d}", "live", "completed") for i in range(20)]
    dynamodb_store.upsert_videos(rows)
    real_put = dynamodb_store.put_video_if_live_state_unchanged
    calls = Counter()

    def failing_put(video, **kwargs):
        """The 8th put is throttled for good."""
        calls["n"] += 1
        if calls["n"] == 8:
            raise VideoMasterError("injected: throttled after the SDK's retries")
        return real_put(video, **kwargs)

    module = _store_with_put(failing_put)
    applied: list[Video] = []

    with pytest.raises(VideoMasterError):
        history_worker._write_scheduler_updates(_baselines(rows), video_master_store=module, applied=applied)  # noqa: SLF001

    assert [video.video_id for video in applied] == [f"ll{i:03d}" for i in range(7)]
    assert sum(1 for item in _stored().values() if item.get("lastCheckedAt") == CHECKED) == 7  # exactly those 7 landed; the rest wait for the retry

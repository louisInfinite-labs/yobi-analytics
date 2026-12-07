"""Tests for stores.dynamodb_store.put_video_if_live_state_unchanged (F37 data integrity): a whole-item put of one livestream that is REJECTED when another
writer (completion lifecycle, start backfill) changed its liveStatus or filled its actualStartAt after the caller read it, plus get_video_consistent."""

from __future__ import annotations

import boto3
import pytest
from botocore.exceptions import ClientError
from moto import mock_aws

from stores import dynamodb_store
from stores.dynamodb_store import (
    CREATOR_ID_INDEX,
    VIDEO_MASTER_TABLE,
    VideoMasterError,
    get_video,
    get_video_consistent,
    put_video_if_live_state_unchanged,
    set_video_actual_start,
    set_video_live_status,
    upsert_videos,
)
from dataclasses import replace

from tracking.video_master import Video

REGION = "ap-northeast-1"
START = "2026-09-14T15:30:00+00:00"


@pytest.fixture
def table(aws_credentials):
    with mock_aws():
        boto3.client("dynamodb", region_name=REGION).create_table(
            TableName=VIDEO_MASTER_TABLE,
            AttributeDefinitions=[{"AttributeName": "videoId", "AttributeType": "S"}, {"AttributeName": "creatorId", "AttributeType": "S"}],
            KeySchema=[{"AttributeName": "videoId", "KeyType": "HASH"}],
            GlobalSecondaryIndexes=[
                {"IndexName": CREATOR_ID_INDEX, "KeySchema": [{"AttributeName": "creatorId", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}
            ],
            BillingMode="PAY_PER_REQUEST",
        )
        yield boto3.resource("dynamodb", region_name=REGION).Table(VIDEO_MASTER_TABLE)


def _stream(**fields) -> Video:
    base = dict(video_id="v1", creator_id="c1", title="title", published_at="2026-09-01T00:00:00Z", snapshot_count=7, content_type="live", live_status="live")
    return Video(**{**base, **fields})


def test_an_unchanged_item_is_replaced_exactly_like_the_unconditional_put(table):
    """Same serialization as upsert_videos: the stored item is byte-for-byte what the plain put would have written."""
    upsert_videos([_stream()])
    update = replace(_stream(), snapshot_count=8, last_view_count=99, last_avg_views_per_day=1.5, actual_start_at=START, live_status="completed")

    assert put_video_if_live_state_unchanged(update, expected_live_status="live", expected_has_actual_start=False) is True
    guarded_item = table.get_item(Key={"videoId": "v1"})["Item"]

    upsert_videos([_stream()])  # reset, then the plain put of the same value
    upsert_videos([update])
    assert table.get_item(Key={"videoId": "v1"})["Item"] == guarded_item


def test_a_status_written_by_another_writer_after_the_read_rejects_the_put(table):
    upsert_videos([_stream()])
    assert set_video_live_status("v1", "completed", START) is True  # the lifecycle lands after the worker read

    assert put_video_if_live_state_unchanged(replace(_stream(), snapshot_count=8), expected_live_status="live", expected_has_actual_start=False) is False

    stored = get_video("v1")
    assert (stored.live_status, stored.actual_start_at, stored.snapshot_count) == ("completed", START, 7)  # nothing was overwritten


def test_a_start_filled_by_another_writer_rejects_a_put_that_read_none(table):
    """The backfill fills only the start; the status is unchanged but the put must still be rejected."""
    upsert_videos([_stream(live_status="completed")])
    assert set_video_actual_start("v1", START, "run-1") is True

    assert put_video_if_live_state_unchanged(replace(_stream(live_status="completed"), snapshot_count=8), expected_live_status="completed", expected_has_actual_start=False) is False
    assert get_video("v1").actual_start_at == START


def test_a_stored_start_the_caller_already_read_does_not_block_the_put(table):
    """Once a start exists nothing can change it (first write wins everywhere), so it is not part of the guard."""
    upsert_videos([_stream(live_status="completed", actual_start_at=START)])

    assert put_video_if_live_state_unchanged(replace(_stream(live_status="completed", actual_start_at=START), snapshot_count=8), expected_live_status="completed", expected_has_actual_start=True) is True
    assert get_video("v1").snapshot_count == 8


def test_an_item_that_had_no_live_status_is_guarded_on_the_attribute_staying_absent(table):
    upsert_videos([_stream(content_type=None, live_status=None)])
    assert put_video_if_live_state_unchanged(replace(_stream(), live_status="upcoming"), expected_live_status=None, expected_has_actual_start=False) is True

    upsert_videos([_stream(content_type=None, live_status=None)])
    boto3.resource("dynamodb", region_name=REGION).Table(VIDEO_MASTER_TABLE).update_item(
        Key={"videoId": "v1"}, UpdateExpression="SET liveStatus = :s, contentType = :c", ExpressionAttributeValues={":s": "live", ":c": "live"}
    )
    assert put_video_if_live_state_unchanged(replace(_stream(), live_status="upcoming"), expected_live_status=None, expected_has_actual_start=False) is False
    assert get_video("v1").live_status == "live"


def test_a_deleted_item_is_never_recreated(table):
    assert put_video_if_live_state_unchanged(_stream(), expected_live_status="live", expected_has_actual_start=False) is False
    assert get_video("v1") is None


def test_any_other_failure_is_raised_not_reported_as_a_rejection(table, monkeypatch):
    class _Boom:
        def Table(self, name):
            return self

        def put_item(self, **kwargs):
            raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "PutItem")

    monkeypatch.setattr(dynamodb_store, "_resource", lambda: _Boom())
    with pytest.raises(VideoMasterError):
        put_video_if_live_state_unchanged(_stream(), expected_live_status="live", expected_has_actual_start=False)


def test_the_consistent_read_returns_the_same_record_as_the_plain_read(table):
    upsert_videos([_stream(actual_start_at=START)])
    assert get_video_consistent("v1") == get_video("v1")
    assert get_video_consistent("nope") is None

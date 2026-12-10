"""Shared moto world for the F37 validation tests (TEST-ONLY helper; the tests that use it are registered in pr-ci.yml): one fake S3 bucket plus the real Video Master DynamoDB table,
driven through the REAL production modules. Nothing here can reach AWS: moto intercepts every boto3 call in-process and the fake credentials never
leave the process (tests/conftest.py's autouse aws_credentials fixture also applies)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import boto3

import collection.history_worker as history_worker_module
from collection.execution_lock import EXECUTION_LOCK_TABLE
from collection.history_worker import collect_history_shard
from stores import dynamodb_store
from stores.dynamodb_store import CREATOR_ID_INDEX, VIDEO_MASTER_TABLE
from stores.history_store import HISTORY_SHARD_COUNT, S3HistoryStore, shard_for_video
from tracking.tracking_manifest import S3TrackingManifestStore, publish_tracking_manifest

BUCKET = "f37-validation-bucket"
REGION = "ap-northeast-1"
CREATOR = "aizawa_ema"  # a real roster id (read_api validates it); every video below is synthetic
TOKYO = ZoneInfo("Asia/Tokyo")


def yesterday_in_tokyo() -> date:
    """The newest report date read_api's lookback window always contains."""
    return datetime.now(timezone.utc).astimezone(TOKYO).date() - timedelta(days=1)


def create_world() -> boto3.client:
    """Create the bucket, the Video Master table and the execution-lock table inside an active mock_aws() and return the S3 client."""
    s3 = boto3.client("s3", region_name=REGION)
    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=VIDEO_MASTER_TABLE,
        AttributeDefinitions=[{"AttributeName": "videoId", "AttributeType": "S"}, {"AttributeName": "creatorId", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "videoId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{"IndexName": CREATOR_ID_INDEX, "KeySchema": [{"AttributeName": "creatorId", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}],
        BillingMode="PAY_PER_REQUEST",
    )
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=EXECUTION_LOCK_TABLE,
        AttributeDefinitions=[{"AttributeName": "reportDate", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "reportDate", "KeyType": "HASH"}],
        BillingMode="PAY_PER_REQUEST",
    )
    return s3


def run_daily_shards(
    s3, monkeypatch, observations: dict[str, dict], day: date, *, video_master_store=dynamodb_store, youtube_calls: list[list[str]] | None = None
) -> None:
    """Run the real collect_history_shard for every shard that holds a video, with YouTube answered from `observations` (videoId -> the dict
    get_video_statistics would return, without videoId). Mirrors the daily run: manifest is already published, shards then write history +
    the scheduler update to Video Master. `youtube_calls`, when given, collects the video ids of every (fake) videos.list request."""
    manifest_store = S3TrackingManifestStore(BUCKET, s3_client=s3)
    history_store = S3HistoryStore(BUCKET, s3_client=s3)

    def _fake_statistics(youtube, ids):
        if youtube_calls is not None:
            youtube_calls.append(list(ids))
        return [{**observations[i], "videoId": i} for i in ids if i in observations], {}

    monkeypatch.setattr(history_worker_module, "get_video_statistics", _fake_statistics)
    for shard in sorted({shard_for_video(video_id) for video_id in observations}):
        collect_history_shard(
            youtube=object(), manifest_store=manifest_store, history_store=history_store, video_master_store=video_master_store,
            collection_date=day, shard=shard, observed_at=f"{day.isoformat()}T18:00:00+09:00",
        )


def complete_history_day(day: date) -> None:
    """What the Step Functions Map leaves before ReduceRankings: every shard of the date has a file, empty where nothing was collected.
    Call it just before a ranking build: a later run_daily_shards of the same date would treat these shards as already collected."""
    store = S3HistoryStore(BUCKET)
    for shard in range(HISTORY_SHARD_COUNT):
        if not store.shard_exists(day, shard):
            store.write_daily_shard(day, shard, [])


def publish_manifest_from_master(s3) -> None:
    """The collector's full manifest rebuild from the authoritative Video Master listing."""
    publish_tracking_manifest(dynamodb_store.load_videos(), S3TrackingManifestStore(BUCKET, s3_client=s3), current_starts=dynamodb_store.read_current_starts)


__all__ = [name for name in dir() if not name.startswith("_")]
HISTORY_SHARD_COUNT = HISTORY_SHARD_COUNT

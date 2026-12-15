"""F37 validation (TEST-ONLY, synthetic data, moto only): the whole actualStartAt pipeline chained through the REAL production modules, from a
YouTube observation / lifecycle completion to the on-this-day API response. Each link is unit-tested elsewhere; nothing else proves they connect.

observation (collect_history_shard) + completion (set_video_live_status) -> Video Master (DynamoDB) -> manifest (S3 parquet)
-> ranking_reducer (S3 ranking result) -> api_handler.lambda_handler (GET .../videos/on-this-day and .../videos/recent)
"""

from __future__ import annotations

import io
import json
from datetime import date

import boto3
import pytest
from moto import mock_aws

from analytics import ranking_reducer
from api import api_handler
from stores import dynamodb_store
from stores.history_store import HistoryRow, S3HistoryStore, partition_history_rows, shard_for_video
from tests.f37_validation.pipeline_env import (
    BUCKET, CREATOR, REGION, complete_history_day, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo,
)
from tests import f37_events
from tracking.tracking_manifest import S3TrackingManifestStore, manifest_key
from tracking.video_master import Video

pytestmark = [pytest.mark.usefixtures("actual_start_writes_on", "frozen_clock")]  # these test what the writers store with the F37 switch on

GENERATED_AT = "2026-11-25T18:05:00+09:00"


@pytest.fixture
def world(monkeypatch):
    """Fake S3 bucket + Video Master table; YOBI_HISTORY_BUCKET points the real stores at the fake bucket (never the production one)."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


def _video(video_id: str, content_type: str, live_status: str | None, published_at: str, **extra) -> Video:
    return Video(
        video_id=video_id, creator_id=CREATOR, title=f"title {video_id}", published_at=published_at, activity_state="Hot",
        content_type=content_type, live_status=live_status, topic="chatting", **extra,
    )


def _observation(content_type: str, live_status: str | None, published_at: str, **extra) -> dict:
    return {"title": "t", "publishedAt": published_at, "viewCount": 100, "contentType": content_type, "liveStatus": live_status, **extra}


def _get(route: str, **query) -> dict:
    """Call the deployed handler exactly as API Gateway would (HTTP API v2 event shape) and parse the JSON body."""
    if route.endswith("/videos/on-this-day"):  # the public GET
        event = f37_events.event(CREATOR, query)
    else:
        event = {"routeKey": f"GET {route.replace(CREATOR, '{creatorId}')}", "pathParameters": {"creatorId": CREATOR},
                 "queryStringParameters": {k: str(v) for k, v in query.items()} or None, "headers": {}, "body": None, "isBase64Encoded": False}
    response = api_handler.lambda_handler(event, None)
    return {"status": response["statusCode"], "body": json.loads(response["body"])}


def _seed_scenario(world, monkeypatch) -> date:
    """Five synthetic videos that all happened on 2025-03-15 (Tokyo), reaching the catalog through different routes. Returns the report date."""
    dynamodb_store.upsert_videos([
        _video("ls-observed", "live", "upcoming", "2025-03-14T12:00:00+00:00"),         # start captured by the daily observation
        _video("ls-lifecycle", "live", "live", "2025-03-14T12:00:00+00:00"),            # start captured by the completion lifecycle
        _video("ls-nostart", "live", "completed", "2025-03-15T05:00:00+00:00"),         # never had a start captured
        _video("up-1", "upload", None, "2025-03-15T09:00:00+00:00"),
        _video("sh-1", "short", None, "2024-03-15T02:00:00+00:00"),
    ])
    # Completion lifecycle: started 23:50 JST on the 15th, archive published 01:10 JST on the 16th (two different Tokyo dates).
    assert dynamodb_store.set_video_live_status("ls-lifecycle", "completed", "2025-03-15T14:50:07+00:00")
    publish_manifest_from_master(world)
    report_date = yesterday_in_tokyo()
    run_daily_shards(world, monkeypatch, {
        "ls-observed": _observation("live", "completed", "2025-03-14T12:00:00Z", actualStartTime="2025-03-15T01:00:00Z"),
        "ls-lifecycle": _observation("live", "completed", "2025-03-15T16:10:00Z"),  # the daily observation carries no start: the stored one must survive
        "ls-nostart": _observation("live", "completed", "2025-03-15T05:00:00Z"),
        "up-1": _observation("upload", None, "2025-03-15T09:00:00Z"),
        "sh-1": _observation("short", None, "2024-03-15T02:00:00Z"),
    }, report_date)
    complete_history_day(report_date)
    ranking_reducer._build_and_persist_video_rankings(report_date=report_date, generated_at=GENERATED_AT)
    return report_date


def _ids(result: dict) -> dict[str, tuple[str, str]]:
    return {v["videoId"]: (v["date"], v["dateKind"]) for year in result["years"] for v in year["videos"]}


def test_observation_and_lifecycle_flow_through_every_stage_to_the_api(world, monkeypatch):
    """Every link of the chain, on one synthetic dataset, ends in the right Tokyo date and dateKind in the HTTP response."""
    _seed_scenario(world, monkeypatch)

    # Stage 1 -- Video Master holds the starts exactly once, in canonical UTC.
    master = {v.video_id: v for v in dynamodb_store.load_videos()}
    assert master["ls-observed"].actual_start_at == "2025-03-15T01:00:00+00:00"
    assert master["ls-lifecycle"].actual_start_at == "2025-03-15T14:50:07+00:00"
    assert master["ls-nostart"].actual_start_at is None and master["up-1"].actual_start_at is None and master["sh-1"].actual_start_at is None

    # Stage 2 -- the manifest mirrors them.
    entries = {}
    for shard in range(16):
        entries.update({e.video_id: e for e in S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard)})
    assert entries["ls-observed"].actual_start_at == "2025-03-15T01:00:00+00:00"
    assert entries["ls-lifecycle"].actual_start_at == "2025-03-15T14:50:07+00:00"

    # Stage 3+4 -- the persisted ranking result carries the key only where a start exists.
    persisted = json.loads(world.get_object(Bucket=BUCKET, Key=_ranking_key(world))["Body"].read())
    rows = {row["videoId"]: row for row in persisted["videos"]}
    assert rows["ls-observed"]["actualStartAt"] == "2025-03-15T01:00:00+00:00"
    assert rows["ls-lifecycle"]["actualStartAt"] == "2025-03-15T14:50:07+00:00"
    assert all("actualStartAt" not in rows[v] for v in ("ls-nostart", "up-1", "sh-1"))

    # Stage 5 -- the API response (full handler, API Gateway event shape).
    response = _get(f"/creators/{CREATOR}/videos/on-this-day", month=3, day=15, excludeShorts="false")
    assert response["status"] == 200
    body = response["body"]
    assert _ids(body) == {
        "ls-observed": ("2025-03-15", "actualStart"),
        "ls-lifecycle": ("2025-03-15", "actualStart"),   # started 23:50 JST on the 15th; archive published on the 16th does not move it
        "up-1": ("2025-03-15", "published"),
        "sh-1": ("2024-03-15", "published"),             # a Short published on 3/15 of an earlier year; included because excludeShorts=false
    }
    assert body["coverage"]["undatedLivestreams"] == 1   # ls-nostart is disclosed, never guessed from its publishedAt (2025-03-15)
    assert body["total"] == 4 and body["truncated"] is False
    assert "sh-1" not in _ids(_get(f"/creators/{CREATOR}/videos/on-this-day", month=3, day=15, excludeShorts="true")["body"])
    shorts = _get(f"/creators/{CREATOR}/videos/on-this-day", month=3, day=15, contentType="short", excludeShorts="false")["body"]
    assert _ids(shorts) == {"sh-1": ("2024-03-15", "published")}


def test_the_recent_videos_endpoint_exposes_the_start_additively(world, monkeypatch):
    """/videos/recent gains actualStartAt only on rows that have one; every pre-existing key is still present."""
    _seed_scenario(world, monkeypatch)
    response = _get(f"/creators/{CREATOR}/videos/recent")
    assert response["status"] == 200, response
    rows = {row["videoId"]: row for row in response["body"]["videos"]}
    assert rows["ls-observed"]["actualStartAt"] == "2025-03-15T01:00:00+00:00"
    assert "actualStartAt" not in rows["up-1"]
    for key in ("videoId", "title", "publishedAt", "contentType", "currentViewCount", "thumbnailUrl"):
        assert key in rows["up-1"] and key in rows["ls-observed"], key


def _ranking_key(s3) -> str:
    keys = [obj["Key"] for obj in s3.list_objects_v2(Bucket=BUCKET).get("Contents", []) if "video-ranking" in obj["Key"] or "ranking" in obj["Key"]]
    assert len(keys) == 1, keys
    return keys[0]


def _downgrade_manifest_to_the_pre_f37_schema(world) -> None:
    """Rewrite every manifest shard without the actualStartAt column, as a pre-F37 writer produced it."""
    pa_parquet = pytest.importorskip("pyarrow.parquet")
    for shard in range(16):
        key = manifest_key(shard)
        table = pa_parquet.read_table(io.BytesIO(world.get_object(Bucket=BUCKET, Key=key)["Body"].read()))
        out = io.BytesIO()
        pa_parquet.write_table(table.drop_columns(["actualStartAt"]), out, compression="snappy")
        world.put_object(Bucket=BUCKET, Key=key, Body=out.getvalue())


def _old_world(world) -> None:
    dynamodb_store.upsert_videos([_video("ls-old", "live", "completed", "2025-03-15T05:00:00+00:00", actual_start_at="2025-03-15T01:00:00+00:00"),
                                  _video("up-old", "upload", None, "2025-03-15T09:00:00+00:00")])
    publish_manifest_from_master(world)
    _downgrade_manifest_to_the_pre_f37_schema(world)


def test_new_reducer_and_api_on_an_old_manifest_without_the_actual_start_column(world):
    """Rolling deploy, order A (reducer/API deployed, the manifest still in the pre-F37 schema, no new daily run yet). Nothing raises; the
    stream is undated and counted, never dated by its publishedAt."""
    _old_world(world)
    report_date = yesterday_in_tokyo()
    history = S3HistoryStore(BUCKET, s3_client=world)
    rows = [HistoryRow(video_id=v, creator_id=CREATOR, view_count=10, observed_at=f"{report_date.isoformat()}T18:00:00+09:00", availability_status="available") for v in ("ls-old", "up-old")]
    for shard, shard_rows in partition_history_rows(rows).items():
        history.write_daily_shard(report_date, shard, shard_rows)
    complete_history_day(report_date)
    ranking_reducer._build_and_persist_video_rankings(report_date=report_date, generated_at=GENERATED_AT)

    response = _get(f"/creators/{CREATOR}/videos/on-this-day", month=3, day=15, excludeShorts="false")
    assert response["status"] == 200
    assert _ids(response["body"]) == {"up-old": ("2025-03-15", "published")}
    assert response["body"]["coverage"]["undatedLivestreams"] == 1


def test_the_new_daily_run_heals_an_old_schema_manifest_from_video_master(world, monkeypatch):
    """Rolling deploy, order B: once the new history worker runs, it mirrors the start Video Master already holds onto the old-schema manifest,
    so the next reducer run dates the stream. No operator action is needed."""
    _old_world(world)
    report_date = yesterday_in_tokyo()
    run_daily_shards(world, monkeypatch, {"ls-old": _observation("live", "completed", "2025-03-15T05:00:00Z"),
                                          "up-old": _observation("upload", None, "2025-03-15T09:00:00Z")}, report_date)
    complete_history_day(report_date)
    ranking_reducer._build_and_persist_video_rankings(report_date=report_date, generated_at=GENERATED_AT)

    response = _get(f"/creators/{CREATOR}/videos/on-this-day", month=3, day=15, excludeShorts="false")
    assert _ids(response["body"]) == {"ls-old": ("2025-03-15", "actualStart"), "up-old": ("2025-03-15", "published")}


def test_a_shard_retry_recovers_the_observed_start_without_asking_youtube_again(world, monkeypatch):
    """Retry gap, closed: if an invocation dies between write_daily_shard and the Video Master write, the shard_exists retry re-derives the update from
    the persisted history rows (which carry no start) and now reads the start the first run saved on the shard's manifest entry. The status AND the
    start are restored in the same day, and the retry makes no YouTube request. (A failure of that manifest write itself still falls back to the next due
    observation: see test_actual_start_recovery.py.)"""
    dynamodb_store.upsert_videos([_video("ls-retry", "live", "live", "2025-03-14T12:00:00+00:00")])
    publish_manifest_from_master(world)
    day = yesterday_in_tokyo()
    observation = {"ls-retry": _observation("live", "completed", "2025-03-14T12:00:00Z", actualStartTime="2025-03-15T01:00:00Z")}

    class _DiesOnWrite:
        """Video Master that serves reads but fails the write-back (the invocation is killed between the S3 history write and this write)."""
        get_video = staticmethod(dynamodb_store.get_video)
        get_videos = staticmethod(dynamodb_store.get_videos)

        @staticmethod
        def upsert_videos(videos):
            raise RuntimeError("lambda timed out")

    calls: list[list[str]] = []
    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, observation, day, video_master_store=_DiesOnWrite, youtube_calls=calls)
    assert S3HistoryStore(BUCKET, s3_client=world).shard_exists(day, shard_for_video("ls-retry"))  # the history object IS written
    assert dynamodb_store.get_video("ls-retry").live_status == "live"  # ...but Video Master is not

    run_daily_shards(world, monkeypatch, observation, day, youtube_calls=calls)  # the Step Functions retry

    video = dynamodb_store.get_video("ls-retry")
    assert video.live_status == "completed"                              # the status was recovered
    assert video.actual_start_at == "2025-03-15T01:00:00+00:00"          # ...and so was the observed start
    assert calls == [["ls-retry"]]                                       # YouTube was asked once, by the first run only

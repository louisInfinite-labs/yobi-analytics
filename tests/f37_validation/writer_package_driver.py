"""Run a BUILT writer package's own entry points on fake AWS and report every livestream start it stored (TEST-ONLY; not collected by pytest).

    python writer_package_driver.py <package tree> <repository root> <out json>

The application modules are imported from <package tree> only. The writer switch is whatever the caller's environment says (normally: nothing).
Both writers run: the daily history worker's Lambda handler for every shard (twice: the second call is its retry path), then the completion
lifecycle over one stream that ends. YouTube and Holodex are scripted fakes that DO report an actual start for every stream.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

tree, repo, out = (Path(argument).resolve() for argument in sys.argv[1:4])
sys.path[:] = [str(tree)] + [entry for entry in sys.path if entry and Path(entry).resolve() not in (repo / "src", repo)] + [str(repo)]

import boto3  # noqa: E402
from botocore.client import BaseClient  # noqa: E402
from moto import mock_aws  # noqa: E402

from tracking import video_topics  # noqa: E402

_CATALOG = json.loads((repo / "tests" / "fixtures" / "topic_catalog_global.json").read_text(encoding="utf-8"))["items"]
video_topics.set_catalog_loader(lambda: _CATALOG)

STORED = "2023-01-01T00:00:00+00:00"
REPORTED = "2026-10-15T09:05:00Z"
CHANNEL = "UC_test"
T0 = datetime(2026, 10, 15, 13, 0, tzinfo=timezone.utc)

with mock_aws():
    from tests.f37_validation.pipeline_env import BUCKET, CREATOR, REGION, create_world, publish_manifest_from_master, yesterday_in_tokyo

    os.environ["YOBI_HISTORY_BUCKET"] = BUCKET
    s3 = create_world()

    import collection.history_worker as worker
    import history_worker_handler as flat_handler  # the handler string the live function is configured with
    from api import history_worker_handler, read_api
    from stores import dynamodb_store
    from stores.history_store import HISTORY_SHARD_COUNT
    from stores.remote_config_store import REMOTE_CONFIG_TABLE
    from tracking import livestream_lifecycle as lifecycle
    from tracking.creator_master import Creator
    from tracking.tracking_manifest import S3TrackingManifestStore
    from tracking.video_master import Video

    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=REMOTE_CONFIG_TABLE, BillingMode="PAY_PER_REQUEST",
        AttributeDefinitions=[{"AttributeName": "clientId", "AttributeType": "S"}, {"AttributeName": "configKey", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "clientId", "KeyType": "HASH"}, {"AttributeName": "configKey", "KeyType": "RANGE"}],
        GlobalSecondaryIndexes=[{"IndexName": "configKey-index", "KeySchema": [{"AttributeName": "configKey", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}])

    def video(video_id, content_type="live", live_status="completed", **extra):
        """A synthetic Video Master record."""
        return Video(video_id=video_id, creator_id=CREATOR, title=video_id, published_at="2026-10-15T09:00:00Z", activity_state="Hot",
                     content_type=content_type, live_status=live_status, topic="chatting", **extra)

    daily = [video("done"), video("soon", live_status="upcoming"), video("now", live_status="live"), video("unclassified", None, None),
             video("upload", "upload", None), video("stored", actual_start_at=STORED)]
    dynamodb_store.upsert_videos(daily)
    publish_manifest_from_master(s3)

    writes: list[str] = []
    real = BaseClient._make_api_call

    def record(client, operation, params):
        """Note every Video Master write operation."""
        if client.meta.service_model.service_name == "dynamodb" and operation.startswith(("Put", "Update", "Delete", "BatchWrite", "Transact")):
            table = params.get("TableName") or ",".join(params.get("RequestItems", {}))
            if table == dynamodb_store.VIDEO_MASTER_TABLE:
                writes.append(operation)
        return real(client, operation, params)

    BaseClient._make_api_call = record

    def statistics(youtube, ids):
        """YouTube's answer: every livestream reports a start."""
        kinds = {"upload": ("upload", None), "soon": ("live", "live"), "now": ("live", "completed")}
        answers = []
        for video_id in ids:
            content_type, live_status = kinds.get(video_id, ("live", "completed"))
            answers.append({"videoId": video_id, "viewCount": 7, "contentType": content_type, "liveStatus": live_status, "title": video_id,
                            "publishedAt": "2026-10-15T09:00:00Z", **({"actualStartTime": REPORTED} if content_type == "live" else {})})
        return answers, {}

    worker.get_video_statistics = statistics
    history_worker_handler.get_api_key = lambda: "fake-key"
    history_worker_handler.build_youtube_client = lambda key: object()
    history_worker_handler.execution_lock.renew_execution_lock = lambda **kwargs: None
    report_date = yesterday_in_tokyo().isoformat()
    for shard in range(HISTORY_SHARD_COUNT):
        for _attempt in range(2):
            flat_handler.lambda_handler({"shard": shard, "reportDate": report_date, "ownerToken": "package-test"}, None)
    daily_writes, writes[:] = list(writes), []

    # The completion lifecycle: one stream is listed as live, then vanishes and YouTube says it ended. (Published after it started, as an
    # archive is: a video published before its start would be handled as a Premiere.)
    dynamodb_store.upsert_videos([video("v1", live_status="live")])
    writes.clear()
    listed = [{"id": "v1", "status": "live", "channel": {"id": CHANNEL, "name": CREATOR}, "title": "t", "start_scheduled": None, "start_actual": REPORTED}]
    state = {"items": listed, "ended": None}
    creator = Creator(creator_id=CREATOR, display_name=CREATOR, organization="vspo", youtube_channel_id=CHANNEL, active=True, branch="vspo_jp",
                      group_key=["1"], channel_type="member", lifecycle_stage="active", display_order=0)
    read_api.load_creators = lambda: [creator]
    read_api.holodex_get = lambda path, params=None: list(state["items"])
    lifecycle._holodex_backoff_seconds = lambda attempt: 0.0
    import collection.youtube_client as youtube_client
    import ops.config

    ops.config.get_api_key = lambda: "fake-key"
    youtube_client.build_youtube_client = lambda key: object()
    youtube_client.get_archive_probe = lambda youtube, ids: {i: {
        "title": "t", "channelId": CHANNEL, "publishedAt": "2026-10-15T13:00:00Z", "actualStartTime": REPORTED, "actualEndTime": state["ended"],
        "privacyStatus": "public", "uploadStatus": "processed", "embeddable": True, "viewCount": 1} for i in ids}
    lifecycle.reset_ended_cache()
    lifecycle.refresh_display_snapshot(now=T0)
    lifecycle.refresh_snapshot(now=T0)
    state.update(items=[], ended="2026-10-15T12:30:00Z")
    lifecycle.refresh_display_snapshot(now=T0 + timedelta(minutes=5))
    completion = lifecycle.refresh_snapshot(now=T0 + timedelta(minutes=5))
    BaseClient._make_api_call = real

    items = {item["videoId"]: item for item in boto3.resource("dynamodb", region_name=REGION).Table(dynamodb_store.VIDEO_MASTER_TABLE).scan()["Items"]}
    manifest = S3TrackingManifestStore(BUCKET, s3_client=s3)
    entries = {e.video_id: e for shard in range(HISTORY_SHARD_COUNT) for e in manifest.read_shard_for_patch(shard)[0]}

package_modules = [module for name, module in sys.modules.items()
                   if name.split(".")[0] in {"analytics", "api", "collection", "notifications", "ops", "search", "stores", "tracking", "history_worker_handler"}]
out.write_text(json.dumps({
    "switch": os.environ.get("YOBI_ACTUAL_START_WRITES"),
    "masterStarts": {i: item["actualStartAt"] for i, item in items.items() if "actualStartAt" in item},
    "masterMarks": sorted(i for i, item in items.items() if "actualStartBackfillRun" in item),
    "manifestStarts": {i: e.actual_start_at for i, e in entries.items() if e.actual_start_at},
    "snapshotCounts": {i: int(items[i]["snapshotCount"]) for i in (v.video_id for v in daily)},
    "dailyWrites": sorted(set(daily_writes)),
    "lifecycleWrites": sorted(set(writes)),
    "completed": completion.get("confirmedCompleted"),
    "completedStatus": items["v1"]["liveStatus"],
    "outsidePackage": sorted(str(module.__file__) for module in package_modules
                             if getattr(module, "__file__", None) and tree not in Path(module.__file__).resolve().parents),
    "modules": len(package_modules),
}, sort_keys=True), encoding="utf-8")

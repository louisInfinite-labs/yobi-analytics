"""TEST-ONLY local API harness for the F37 browser checks: the REAL `api_handler.lambda_handler` (the code the deployed Lambda runs) behind a loopback HTTP
server, reading from FAKE AWS (moto, in-process) that is seeded with SYNTHETIC data through the real manifest/reducer code.

Isolation, in the order it is enforced (all before any boto3/application import):
  1. Environment: fake credentials, no AWS profile, shared credential/config files pointed at nothing, instance-metadata lookup disabled, no endpoint
     override, no SSM/Holodex parameter, YOBI_HISTORY_BUCKET = a fake bucket name that exists only inside moto (so the production-bucket fallback in
     S3VideoRankingStore.from_environment_or_default can never be reached).
  2. Network: the shared offline guard (scripts/testing/offline_guard.py) refuses every non-loopback target, proxies included. moto itself never opens a socket.
  3. Routing: only an allowlist of read routes is served; every other path answers 404, every method but GET and OPTIONS answers 405. Nothing is written by
     any served route.
  4. The server binds 127.0.0.1 only.

On this day is the public route, GET /creators/{creatorId}/videos/on-this-day: the app's own anonymous request reaches the real handler unchanged.

Run:  .venv/Scripts/python.exe tests/f37_validation/local_f37_api_server.py --port 8795
Prints one line `READY` when seeded and listening; `--self-check` seeds, prints the isolation report and exits (used by the isolation test)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import threading
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parents[2]
BUCKET = "f37-local-harness-bucket"  # exists only inside moto
REGION = "ap-northeast-1"

# ----------------------------------------------------------------------------------------------------------------------- 1. environment and 2. network guard
sys.path.insert(0, str(ROOT))
from scripts.testing import offline_guard  # noqa: E402  (standard library only)

# Inherited AWS / application / key / proxy variables are removed, `.env` is disabled, and only this machine can be reached (child processes too).
offline_guard.activate()
_scratch = Path(tempfile.mkdtemp(prefix="f37-harness-"))
os.environ.update({
    "AWS_SECURITY_TOKEN": "testing", "AWS_SESSION_TOKEN": "testing",
    "AWS_SHARED_CREDENTIALS_FILE": str(_scratch / "no-credentials"), "AWS_CONFIG_FILE": str(_scratch / "no-config"),
    "YOBI_HISTORY_BUCKET": BUCKET,
})
BLOCKED: list[str] = offline_guard.ATTEMPTS

sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT))

import boto3  # noqa: E402
from moto import mock_aws  # noqa: E402

from tests import f37_events  # noqa: E402  (imports no application module)

TOKYO_OFFSET = timezone(timedelta(hours=9))
SERVED_ROUTES = (
    "GET /creators/{creatorId}/videos/on-this-day",
    "GET /creators/{creatorId}/videos/recent",
    "GET /creators/{creatorId}/oshi-status",
    "GET /topics",
)

SMALL_CREATOR = "aizawa_ema"        # a real roster id; every video below is synthetic
UNAVAILABLE_CREATOR = "usada_pekora"  # deliberately no persisted result: "no historical catalog"
LARGE_CREATOR = "hoshimachi_suisei"   # 1,200 rows on one Tokyo date: the 500-row cap and the big-card track


def _tokyo_today() -> date:
    return datetime.now(timezone.utc).astimezone(TOKYO_OFFSET).date()


def seed(s3) -> dict:
    """Seed the fake AWS world and return a description of what exists (printed by --self-check)."""
    from analytics import ranking_reducer
    from stores import dynamodb_store
    from stores.dynamodb_store import CREATOR_ID_INDEX, VIDEO_MASTER_TABLE
    from stores.history_store import HistoryRow, S3HistoryStore, partition_history_rows
    from tracking.tracking_manifest import S3TrackingManifestStore, publish_tracking_manifest
    from tracking.video_master import Video

    s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
    boto3.client("dynamodb", region_name=REGION).create_table(
        TableName=VIDEO_MASTER_TABLE,
        AttributeDefinitions=[{"AttributeName": "videoId", "AttributeType": "S"}, {"AttributeName": "creatorId", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "videoId", "KeyType": "HASH"}],
        GlobalSecondaryIndexes=[{"IndexName": CREATOR_ID_INDEX, "KeySchema": [{"AttributeName": "creatorId", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}],
        BillingMode="PAY_PER_REQUEST",
    )
    today = _tokyo_today()
    report_date = today - timedelta(days=1)
    this_year = today.year
    m, d = today.month, today.day

    def live(video_id, title, start_utc, topic="minecraft", published=None):
        return Video(video_id=video_id, creator_id=SMALL_CREATOR, title=title, published_at=published or start_utc, activity_state="Warm", content_type="live",
                     live_status="completed", topic=topic, actual_start_at=start_utc, thumbnail_url=f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg")

    def upload(video_id, title, published, topic="mv", content_type="upload"):
        return Video(video_id=video_id, creator_id=SMALL_CREATOR, title=title, published_at=published, activity_state="Warm", content_type=content_type,
                     live_status=None, topic=topic, thumbnail_url=f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg")

    def at_jst(year, hour, minute=0, *, month=m, day=d):
        return datetime(year, month, day, hour, minute, tzinfo=TOKYO_OFFSET).astimezone(timezone.utc).isoformat()

    videos = []
    for i in range(1, 13):  # the shelf: recent uploads and streams of this year
        stamp = (datetime.now(timezone.utc) - timedelta(days=i)).replace(microsecond=0).isoformat()
        videos.append(upload(f"shelf-{i:02d}", f"Shelf video {i}", stamp, topic="mv") if i % 2 else live(f"shelf-{i:02d}", f"Shelf stream {i}", stamp))
    videos += [
        live("mem-live-1", "Memory stream: night Minecraft", at_jst(this_year - 1, 21), "minecraft"),
        upload("mem-up-1", "Memory upload: original song MV", at_jst(this_year - 1, 18), "mv"),
        upload("mem-short-1", "Memory Short", at_jst(this_year - 1, 12), "other", content_type="short"),
        live("mem-live-2", "Memory stream: two years ago", at_jst(this_year - 2, 20), "minecraft"),
        upload("mem-up-2", "Memory upload: cover MV", at_jst(this_year - 3, 19), "mv"),
        # Started at 23:50 JST on the previous day; the archive was published at 01:10 JST on the target day: it belongs to the PREVIOUS day.
        live("mem-boundary", "Memory stream: started before midnight", at_jst(this_year - 1, 23, 50, month=(today - timedelta(days=1)).month, day=(today - timedelta(days=1)).day),
             "minecraft", published=at_jst(this_year - 1, 1, 10)),
        Video(video_id="mem-nostart", creator_id=SMALL_CREATOR, title="Stream with no recorded start", published_at=at_jst(this_year - 1, 15), activity_state="Warm",
              content_type="live", live_status="completed", topic="minecraft"),
    ]
    dynamodb_store.upsert_videos(videos)
    manifest_store = S3TrackingManifestStore(BUCKET, s3_client=s3)
    publish_tracking_manifest(dynamodb_store.load_videos(), manifest_store)
    history = S3HistoryStore(BUCKET, s3_client=s3)
    stamp = f"{report_date.isoformat()}T18:00:00+09:00"
    rows = [HistoryRow(video_id=v.video_id, creator_id=SMALL_CREATOR, view_count=1000 + i * 37, observed_at=stamp, availability_status="available",
                       content_type=v.content_type, live_status=v.live_status) for i, v in enumerate(videos)]
    for shard, shard_rows in partition_history_rows(rows).items():
        history.write_daily_shard(report_date, shard, shard_rows)
    ranking_reducer._build_and_persist_video_rankings(report_date=report_date, generated_at=f"{today.isoformat()}T03:05:00+09:00")

    # The large creator is written as a persisted result directly (the reducer path is covered by the pytest suite): 1,200 completed livestreams all
    # started on today's month/day in earlier years, so the response must be cut at 500.
    from stores.video_ranking_store import video_ranking_key

    large_rows = []
    for i in range(1200):
        year = this_year - 1 - (i % 6)
        start = datetime(year, m, d, 0, 0, tzinfo=TOKYO_OFFSET) + timedelta(minutes=i % 1400)
        large_rows.append({
            "videoId": f"big-{i:05d}", "creatorId": LARGE_CREATOR, "topic": "minecraft" if i % 2 else "mv", "contentType": "live", "liveStatus": "completed",
            "currentViewCount": 1000 + i, "title": f"Large catalog stream {i:05d} with a long enough title to wrap on a phone", "thumbnailUrl": f"https://i.ytimg.com/vi/big-{i:05d}/mqdefault.jpg",
            "publishedAt": start.astimezone(timezone.utc).isoformat(), "discoveredAt": None, "actualStartAt": start.astimezone(timezone.utc).isoformat(),
        })
    payload = {"schemaVersion": 2, "reportDate": report_date.isoformat(), "creatorId": LARGE_CREATOR, "generatedAt": f"{today.isoformat()}T03:05:00+09:00", "videos": large_rows}
    s3.put_object(Bucket=BUCKET, Key=video_ranking_key(report_date, LARGE_CREATOR), Body=json.dumps(payload).encode("utf-8"), ContentType="application/json")
    return {"reportDate": report_date.isoformat(), "today": today.isoformat(), "smallCreator": SMALL_CREATOR, "largeCreator": LARGE_CREATOR, "unavailableCreator": UNAVAILABLE_CREATOR,
            "videosSeeded": len(videos), "largeRows": len(large_rows)}


def _route_patterns(routes):
    patterns = []
    for route_key in routes:
        method, template = route_key.split(" ", 1)
        patterns.append((method, re.compile("^" + re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template) + "$"), route_key))
    return patterns


class _Server(ThreadingHTTPServer):
    """The Home page fires a burst of parallel requests; the stdlib default listen backlog (5) makes Windows refuse some of them."""

    request_queue_size = 128
    daemon_threads = True


# Every AWS operation made while a request was being answered, as "service:Operation" (seeding is not recorded).
SERVING = threading.local()
AWS_OPERATIONS: set[str] = set()


def record_aws_operations() -> None:
    """Note the operations the served requests make, so a check can show they were all reads."""
    from botocore.client import BaseClient

    real = BaseClient._make_api_call

    def recording(client, operation, params):
        if getattr(SERVING, "active", False):
            AWS_OPERATIONS.add(f"{client.meta.service_model.service_name}:{operation}")
        return real(client, operation, params)

    BaseClient._make_api_call = recording


def make_handler(api_handler_module):
    patterns = [p for p in _route_patterns(api_handler_module._ROUTES) if p[2] in SERVED_ROUTES]

    class Handler(BaseHTTPRequestHandler):
        def _send(self, status, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "content-type")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_OPTIONS(self):  # noqa: N802
            self._send(204, {})

        def do_GET(self):  # noqa: N802
            parts = urlsplit(self.path)
            if parts.path == "/__harness/report":
                return self._send(200, {"blockedAttempts": BLOCKED, "served": list(SERVED_ROUTES), "bucket": BUCKET, "awsOperations": sorted(AWS_OPERATIONS)})
            for method, pattern, route_key in patterns:
                match = pattern.match(parts.path)
                if method == "GET" and match:
                    event = {"routeKey": route_key, "queryStringParameters": dict(parse_qsl(parts.query, keep_blank_values=True)) or None,
                             "pathParameters": match.groupdict() or None, "headers": {k.lower(): v for k, v in self.headers.items()}, "body": None, "isBase64Encoded": False}
                    return self._answer(event)
            return self._send(404, {"error": f"not served by the F37 local harness: GET {parts.path}"})

        def _answer(self, event):
            SERVING.active = True
            try:
                response = api_handler_module.lambda_handler(event, None)
            finally:
                SERVING.active = False
            return self._send(response["statusCode"], json.loads(response["body"]))

        def _refuse(self):
            self._send(405, {"error": "the F37 local harness serves GET only"})

        do_POST = do_PUT = do_DELETE = do_PATCH = _refuse  # noqa: N815

        def log_message(self, format, *args):  # noqa: A002
            pass

    return Handler


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8795)
    parser.add_argument("--self-check", action="store_true", help="seed, print the isolation report as JSON and exit")
    args = parser.parse_args()
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        info = seed(s3)
        from api import api_handler

        if args.self_check:
            today = _tokyo_today()
            probe = api_handler.lambda_handler(f37_events.event(SMALL_CREATOR, {"month": today.month, "day": today.day}), None)
            names = {name: os.environ.get(name) for name in ("AWS_PROFILE", "AWS_ENDPOINT_URL", "YOBI_HISTORY_BUCKET", "AWS_EC2_METADATA_DISABLED")}
            print(json.dumps({"seed": info, "env": names, "probeStatus": probe["statusCode"], "blockedAttempts": BLOCKED}))
            return 0
        record_aws_operations()
        server = _Server(("127.0.0.1", args.port), make_handler(api_handler))
        print(f"READY http://127.0.0.1:{args.port} {json.dumps(info)}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

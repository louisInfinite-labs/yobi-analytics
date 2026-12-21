"""TEST-ONLY isolated F37 Test backend: the REAL Collector -> History Worker -> Ranking Reducer -> Livestream Lifecycle -> API code on FAKE AWS (moto, in-process), seeded
with a copy of the real public catalog and answered with AUTHENTIC livestream start times, then served over loopback HTTP for the Test site.  Not collected by pytest.

    python tests/f37_validation/f37_test_stack.py --ranking-dir <public ranking files> --authentic-dir <authentic start files> --creator hoshimachi_suisei=all --creator aizawa_ema=300 \\
        --port 8796 --report <out.json>          (prints one line `READY ...` when seeded, verified and listening; Ctrl+C stops it)

What is real: every application module (collection.main.run_discovery, api.history_worker_handler via the flat Lambda handler, analytics.ranking_reducer, tracking.livestream_lifecycle,
api.api_handler), the Video Master / manifest / history stores, the YouTube response PARSER and the conditional writers.  What is recorded: YouTube's and Holodex's answers at the HTTP
seam.  The Data API key is NOT used: each recorded `videos.list` answer carries the start/end/publish instants YouTube's public watch page states for that video (the same instants the
Data API reports as actualStartTime/actualEndTime), in the Data API's own response shape.  Nothing is mocked above that seam; no Production table, bucket, function or credential exists in
the process.  Isolation: see local_f37_api_server.py (offline guard, fake credentials, pinned `yobi-f37test-*` table names, loopback bind)."""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import os
import sys
import threading
import zlib
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from tests.f37_validation import local_f37_api_server as base  # noqa: E402  (installs the offline guard and the fake AWS environment before anything else)

# Table names: pinned to test names so that even a bypassed fake AWS could never reach a Production table by default.
_PREFIX = "yobi-f37test-"
_TABLES = {
    "YOBI_VIDEO_MASTER_TABLE": "video-master", "YOBI_EXECUTION_LOCK_TABLE": "execution-lock", "YOBI_REMOTE_CONFIG_TABLE": "remote-config",
    "YOBI_NOTIFICATION_EVENTS_TABLE": "notification-events", "YOBI_TOPIC_CATALOG_TABLE": "topic-catalog",
    "YOBI_SNAPSHOTS_TABLE": "disabled-snapshots", "YOBI_RUN_SUMMARIES_TABLE": "disabled-run-summaries", "YOBI_CLIENT_CREDENTIALS_TABLE": "disabled-client-credentials",
    "YOBI_CREATOR_MILESTONES_TABLE": "disabled-creator-milestones", "YOBI_HEARTBEAT_TABLE": "disabled-heartbeat",
    "YOBI_NOTIFICATION_DELIVERY_LOG_TABLE": "disabled-notification-delivery-log", "YOBI_NOTIFICATION_SLOTS_TABLE": "disabled-notification-slots",
}
os.environ.update({name: _PREFIX + suffix for name, suffix in _TABLES.items()})
os.environ["YOBI_ACTUAL_START_WRITES"] = "true"  # the writer switch of the Test world: ON (Production's is untouched and absent)
os.environ["PYTHON_DOTENV_DISABLED"] = "true"
os.environ["YOBI_STORAGE_BACKEND"] = "dynamodb"  # chosen when the application modules are imported: without it the Collector would write the developer's local video_master.json

import boto3  # noqa: E402
from botocore.client import BaseClient  # noqa: E402
from botocore.exceptions import ClientError  # noqa: E402
from moto import mock_aws  # noqa: E402

TOKYO = ZoneInfo("Asia/Tokyo")
CHANNEL = "UC_isolated_test_channel"
SERVED = ("GET /creators/{creatorId}/videos/on-this-day", "GET /creators/{creatorId}/videos/recent")
OWNER_TOKEN = "isolated-test-stack"
HISTORY_DAYS = 15  # one full Cold rotation: every observed video is due at least once
UNAVAILABLE_PREFIX = "Gone_000_"  # the seeded livestreams YouTube no longer returns; the real code warns about exactly these, and about nothing else


def _utc(text: str) -> datetime:
    """An authentic timestamp (any offset) as an aware UTC datetime."""
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


def _z(moment: datetime) -> str:
    """The Data API's spelling of an instant (UTC, Z)."""
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class RecordedYoutube:
    """`youtube.videos().list(part, id).execute()` answered in the Data API's own shape from the catalog copy and the authentic instants; every request is logged."""

    def __init__(self, rows: dict[str, dict], authentic: dict[str, dict]) -> None:
        """`rows`: videoId -> ranking row (title, publishedAt, view count); `authentic`: videoId -> {start, end, publish}."""
        self.rows, self.authentic = rows, authentic
        self.requests: list[list[str]] = []
        self.shift: timedelta | None = None  # when set, YouTube "reports a different start" ...
        self.shift_ids: set[str] = set()  # ... for these videos only: the ones that already carry a stored start (the preservation phase)
        self.degrade_ids: set[str] = set()  # of these (the dated livestreams), whichever are asked about: a third answered WITHOUT liveStreamingDetails (incomplete metadata,
        # the video then reads as an upload), a third omitted (private or deleted since), a third answered normally

    def degradation(self, video_id: str) -> str | None:
        """How the degraded answer treats this video: "incomplete", "omitted", or None (a stable split by id, so every run is the same)."""
        if video_id not in self.degrade_ids:
            return None
        return ("incomplete", "omitted", None)[zlib.crc32(video_id.encode()) % 3]

    def videos(self):
        """The resource itself."""
        return self

    def list(self, part: str, id: str, **_ignored):  # noqa: A002 - the client library's own parameter names
        """Remember the request and return a request-like object."""
        ids = id.split(",")
        self.requests.append(ids)
        items = []
        for video_id in ids:
            row = self.rows.get(video_id)
            kind = self.degradation(video_id)
            if row is None or kind == "omitted":
                continue
            real = self.authentic.get(video_id)
            published = real["publish"] if real and real.get("publish") else _utc(row["publishedAt"])  # videos.list reports the video's own publish time, as the watch page does
            item = {"id": video_id, "snippet": {"title": row["title"], "publishedAt": _z(published), "thumbnails": {}},
                    "statistics": {"viewCount": str(int(row.get("currentViewCount") or 0))}, "contentDetails": {"duration": "PT2H"}}
            if real and kind != "incomplete":
                start = real["start"] + (self.shift if self.shift and video_id in self.shift_ids else timedelta(0))
                item["liveStreamingDetails"] = {"actualStartTime": _z(start), "actualEndTime": _z(real["end"]), "scheduledStartTime": _z(real["start"])}
            items.append(item)
        return type("Request", (), {"execute": staticmethod(lambda: {"items": items})})()


def load_catalog(ranking_dir: Path, authentic_dir: Path, creators: list[tuple[str, str]]) -> dict:
    """The public catalog copy: every upload/Short row plus each completed livestream that has an authentic start (the rest are left out and counted)."""
    catalog: dict = {"rows": {}, "authentic": {}, "byCreator": {}, "leftOut": Counter(), "premiereLike": Counter()}
    for creator, limit in creators:
        rows = json.loads((ranking_dir / f"creator={creator}.json").read_text(encoding="utf-8"))["videos"]
        found = {e["videoId"]: e for e in json.loads((authentic_dir / f"{creator}.json").read_text(encoding="utf-8"))} if (authentic_dir / f"{creator}.json").exists() else {}
        lives = sorted((r for r in rows if r["contentType"] == "live" and r["liveStatus"] == "completed"), key=lambda r: r["publishedAt"], reverse=True)
        kept_lives = []
        for row in lives:
            entry = found.get(row["videoId"])
            if not (entry and entry.get("startTimestamp") and entry.get("endTimestamp")):
                catalog["leftOut"][creator] += 1  # no authentic start could be read (private, members only, removed, or beyond the fetched range)
                continue
            if limit != "all" and len(kept_lives) >= int(limit):
                catalog["leftOut"][creator] += 1
                continue
            from collection.youtube_client import is_completed_premiere

            start, end = _utc(entry["startTimestamp"]), _utc(entry["endTimestamp"])
            publish = _utc(entry["publishDate"]) if entry.get("publishDate") else None
            if not start < end:
                catalog["leftOut"][creator] += 1  # inconsistent instants: not authentic enough to use
                continue
            if publish is not None and is_completed_premiere(_z(publish), {"actualStartTime": _z(start), "actualEndTime": _z(end)}):
                catalog["leftOut"][creator] += 1  # the real parser files a video published at its own start as a completed Premiere (an upload), which has no stream start
                catalog["premiereLike"][creator] += 1
                continue
            kept_lives.append(row)
            catalog["authentic"][row["videoId"]] = {"start": start, "end": end, "publish": publish}
        others = [r for r in rows if not (r["contentType"] == "live" and r["liveStatus"] == "completed") and r["contentType"] in ("upload", "short")]
        catalog["byCreator"][creator] = {"lives": kept_lives, "others": others}
        for row in kept_lives + others:
            catalog["rows"][row["videoId"]] = row
    return catalog


def _video(row: dict, *, live: bool, state: str = "Cold"):
    """A Video Master record in the state the catalog is in TODAY: observed many times, settled to Cold, and (for livestreams) without a recorded start."""
    from tracking.video_master import Video

    return Video(video_id=row["videoId"], creator_id=row["creatorId"], title=row["title"], published_at=row["publishedAt"], thumbnail_url=row.get("thumbnailUrl"),
                 activity_state=state, last_checked_at="2026-11-20T18:00:00+09:00", last_view_count=int(row.get("currentViewCount") or 0), snapshot_count=12, quiet_streak=4,
                 discovered_at=row.get("discoveredAt") or row["publishedAt"], topic=row.get("topic"), content_type="live" if live else row["contentType"],
                 live_status="completed" if live else None)


class Faults:
    """Injected DynamoDB conflicts: every `every`-th guarded put on Video Master is rejected once with ConditionalCheckFailedException (as if another writer had changed the row)."""

    def __init__(self) -> None:
        """No faults until `arm` is called."""
        self.every, self.seen, self.fired, self.armed = 0, 0, 0, False
        self.lock = threading.Lock()

    def arm(self, every: int) -> None:
        """Start rejecting."""
        self.every, self.armed = every, True

    def disarm(self) -> None:
        """Stop rejecting."""
        self.armed = False


def install_recorder(faults: Faults) -> dict:
    """Count every DynamoDB/S3 operation (and inject the armed faults) at botocore's single seam."""
    ops: Counter = Counter()
    total: Counter = Counter()
    real = BaseClient._make_api_call

    def call(client, operation, params):
        """Count, maybe inject a conflict, otherwise pass through."""
        service = client.meta.service_model.service_name
        ops[f"{service}:{operation}"] += 1
        total[f"{service}:{operation}"] += 1
        if faults.armed and service == "dynamodb" and operation == "PutItem" and params.get("TableName", "").endswith("video-master") and params.get("ConditionExpression"):
            with faults.lock:
                faults.seen += 1
                hit = faults.seen % faults.every == 0
                faults.fired += int(hit)
            if hit:
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "injected conflict"}}, operation)
        return real(client, operation, params)

    BaseClient._make_api_call = call
    return {"ops": ops, "total": total, "restore": lambda: setattr(BaseClient, "_make_api_call", real)}


def build(args, catalog: dict) -> dict:
    """Create the fake world and run the whole chain; returns the report.  Must run inside mock_aws()."""
    from tracking import video_topics

    video_topics.set_catalog_loader(lambda: json.loads((ROOT / "tests" / "fixtures" / "topic_catalog_global.json").read_text(encoding="utf-8"))["items"])
    s3 = boto3.client("s3", region_name=base.REGION)
    os.environ["YOBI_HISTORY_BUCKET"] = base.BUCKET
    s3.create_bucket(Bucket=base.BUCKET, CreateBucketConfiguration={"LocationConstraint": base.REGION})
    dynamo = boto3.client("dynamodb", region_name=base.REGION)
    from collection.execution_lock import EXECUTION_LOCK_TABLE
    from stores.dynamodb_store import CREATOR_ID_INDEX, VIDEO_MASTER_TABLE
    from stores.remote_config_store import REMOTE_CONFIG_TABLE

    assert VIDEO_MASTER_TABLE == _PREFIX + "video-master", VIDEO_MASTER_TABLE  # a Production default can never be used
    dynamo.create_table(TableName=VIDEO_MASTER_TABLE, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "videoId", "KeyType": "HASH"}],
                        AttributeDefinitions=[{"AttributeName": "videoId", "AttributeType": "S"}, {"AttributeName": "creatorId", "AttributeType": "S"}],
                        GlobalSecondaryIndexes=[{"IndexName": CREATOR_ID_INDEX, "KeySchema": [{"AttributeName": "creatorId", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}])
    dynamo.create_table(TableName=EXECUTION_LOCK_TABLE, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "reportDate", "KeyType": "HASH"}],
                        AttributeDefinitions=[{"AttributeName": "reportDate", "AttributeType": "S"}])
    dynamo.create_table(TableName=REMOTE_CONFIG_TABLE, BillingMode="PAY_PER_REQUEST",
                        AttributeDefinitions=[{"AttributeName": "clientId", "AttributeType": "S"}, {"AttributeName": "configKey", "AttributeType": "S"}],
                        KeySchema=[{"AttributeName": "clientId", "KeyType": "HASH"}, {"AttributeName": "configKey", "KeyType": "RANGE"}],
                        GlobalSecondaryIndexes=[{"IndexName": "configKey-index", "KeySchema": [{"AttributeName": "configKey", "KeyType": "HASH"}], "Projection": {"ProjectionType": "ALL"}}])

    from stores.notification_events_store import NOTIFICATION_EVENTS_TABLE, list_events_for_date

    assert NOTIFICATION_EVENTS_TABLE == _PREFIX + "notification-events", NOTIFICATION_EVENTS_TABLE
    dynamo.create_table(TableName=NOTIFICATION_EVENTS_TABLE, BillingMode="PAY_PER_REQUEST", AttributeDefinitions=[{"AttributeName": "eventDate", "AttributeType": "S"}, {"AttributeName": "videoId", "AttributeType": "S"}],
                        KeySchema=[{"AttributeName": "eventDate", "KeyType": "HASH"}, {"AttributeName": "videoId", "KeyType": "RANGE"}])
    assert list_events_for_date("2026-12-08") == [], "the Test events table must exist and be empty: the API's provisional-discovery read (GET .../videos/recent) queries it on every request"

    import collection.history_worker as worker  # noqa: F401
    import history_worker_handler as flat_handler
    from analytics import ranking_reducer
    from api import history_worker_handler, read_api
    from collection import main as collector_main
    from stores import dynamodb_store
    from tracking import livestream_lifecycle as lifecycle
    from tracking.creator_master import Creator
    from tracking.tracking_manifest import S3TrackingManifestStore
    from tracking.tracking_manifest import publish_tracking_manifest

    def publish_manifest_from_master(client) -> None:
        """The collector's full manifest rebuild from the authoritative Video Master listing, into the stack's own bucket."""
        publish_tracking_manifest(dynamodb_store.load_videos(), S3TrackingManifestStore(base.BUCKET, s3_client=client), current_starts=dynamodb_store.read_current_starts)

    assert collector_main.insert_videos_if_absent.__module__ == "stores.dynamodb_store", "the Collector must write the fake DynamoDB, never a local file"
    faults = Faults()
    recorder = install_recorder(faults)
    counts: Counter = recorder["ops"]
    report: dict = {"creators": {}, "leftOutWithoutAuthenticStart": dict(catalog["leftOut"]), "leftOutAsPremiereLike": dict(catalog["premiereLike"])}
    today = datetime.now(TOKYO).date()
    yesterday = today - timedelta(days=1)

    # --- the catalog as it is in Production TODAY (a plain copy of the public rows; no livestream has a start) --------------------------------------------------------------
    youtube = RecordedYoutube(catalog["rows"], catalog["authentic"])
    discovered_later: dict[str, list[dict]] = {}
    lifecycle_candidate: dict | None = None
    seeded = []
    for creator, parts in catalog["byCreator"].items():
        lives = list(parts["lives"])
        discovered_later[creator] = [lives.pop(0), lives.pop(0)]  # the two newest livestreams reach the catalog through the real Collector instead
        if creator == args.lifecycle_creator:
            lifecycle_candidate = lives.pop(0)  # the next one is seeded as "live" and ends through the real Lifecycle
        seeded += [_video(r, live=True) for r in lives] + [_video(r, live=False) for r in parts["others"]]
        report["creators"][creator] = {"seededLivestreams": len(lives), "seededOthers": len(parts["others"]), "discoveredByCollector": 2,
                                       "leftOutWithoutAuthenticStart": catalog["leftOut"][creator]}
    if lifecycle_candidate is not None:
        seeded.append(dataclasses.replace(_video(lifecycle_candidate, live=True), live_status="live"))
    first_creator = next(iter(catalog["byCreator"]))
    unavailable_ids = [f"{UNAVAILABLE_PREFIX}{i}x" for i in range(3)]  # completed livestreams YouTube no longer returns (private or deleted): they must stay undated, never be given a guessed date
    seeded += [_video({"videoId": video_id, "creatorId": first_creator, "title": f"unavailable livestream {i}", "publishedAt": f"2023-05-0{i + 1}T10:00:00+00:00", "currentViewCount": 0,
                       "topic": "chatting", "contentType": "live", "discoveredAt": None, "thumbnailUrl": None}, live=True) for i, video_id in enumerate(unavailable_ids)]
    dynamodb_store.upsert_videos(seeded)
    publish_manifest_from_master(s3)
    before = {v.video_id for v in dynamodb_store.load_videos()}
    assert not any(v.actual_start_at for v in dynamodb_store.load_videos()), "the seeded catalog must start without any recorded start"
    report["seeded"] = {"videos": len(before), "withStart": 0}
    counts.clear()

    # --- 1. Collector discovery: the real run_discovery over recorded playlists ----------------------------------------------------------------------------------------
    creators = [Creator(creator_id=c, display_name=c, organization="hololive", youtube_channel_id=f"UC_{c}", active=True, branch="jp", group_key=["1"], channel_type="member",
                        lifecycle_stage="active", display_order=i) for i, c in enumerate(catalog["byCreator"])]
    listed = {f"UC_{c}": [{"videoId": r["videoId"], "title": r["title"], "publishedAt": r["publishedAt"]} for r in rows_] for c, rows_ in discovered_later.items()}
    events: list[str] = []
    collector_main.get_api_key = lambda: "recorded"
    collector_main.get_active_creators = lambda: creators
    collector_main.build_youtube_client = lambda key: youtube
    collector_main.get_uploads_playlist_id = lambda client, channel: channel
    collector_main.get_shorts_playlist_id = lambda channel: None
    collector_main.discover_new_videos = lambda client, playlist, known: [i for i in listed[playlist] if i["videoId"] not in known]
    collector_main._record_new_video_events = lambda videos, *a, **k: events.extend(v.video_id for v in videos)
    assert collector_main.run_discovery(None) == 0
    new_ids = {r["videoId"] for rows_ in discovered_later.values() for r in rows_}
    assert new_ids <= {v.video_id for v in dynamodb_store.load_videos()}, "the Collector did not store the discovered livestreams"
    assert not any(v.actual_start_at for v in dynamodb_store.load_videos() if v.video_id in new_ids), "a bare discovered row must not carry a start"
    report["collector"] = {"discovered": sorted(new_ids), "newVideoEvents": len(events), "dynamodbOps": {k: v for k, v in counts.items() if k.startswith("dynamodb:")}}
    counts.clear()

    # --- 2. History Worker: the real Lambda handler, one full Cold rotation of daily runs, with conflicts injected on the way --------------------------------------------------
    history_worker_handler.get_api_key = lambda: "recorded"
    history_worker_handler.build_youtube_client = lambda key: youtube
    history_worker_handler.execution_lock.renew_execution_lock = lambda **kwargs: None
    youtube.rows.update({r["videoId"]: r for r in (rr for rows_ in discovered_later.values() for rr in rows_)})
    first_day = yesterday - timedelta(days=args.days - 1)
    faults.arm(args.fault_every)
    per_day = []
    for offset in range(args.days):
        day = first_day + timedelta(days=offset)
        requests_before = sum(len(r) for r in youtube.requests)
        for shard in range(16):
            result = flat_handler.lambda_handler({"shard": shard, "reportDate": day.isoformat(), "ownerToken": OWNER_TOKEN}, None)
            assert isinstance(result, dict), result
        per_day.append({"date": day.isoformat(), "videosObserved": sum(len(r) for r in youtube.requests) - requests_before})
    faults.disarm()
    report["historyWorker"] = {"days": per_day, "injectedConflicts": faults.fired, "guardedPutsSeen": faults.seen, "dynamodbOps": {k: v for k, v in counts.items() if k.startswith("dynamodb:")}}
    counts.clear()

    # idempotent retry: the same day again must not call YouTube and must not change anything
    snapshot = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()}
    calls = sum(len(r) for r in youtube.requests)
    for shard in range(16):
        flat_handler.lambda_handler({"shard": shard, "reportDate": yesterday.isoformat(), "ownerToken": OWNER_TOKEN}, None)
    assert sum(len(r) for r in youtube.requests) == calls, "a retried shard must not ask YouTube again"
    assert {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()} == snapshot, "a retried shard changed a stored start"
    report["historyWorker"]["retryOfSameDay"] = {"youtubeCalls": 0, "changedStarts": 0}

    # --- 3. Lifecycle: one livestream goes live and ends; YouTube reports its authentic start ----------------------------------------------------------------------------------
    if lifecycle_candidate is not None:
        real = catalog["authentic"][lifecycle_candidate["videoId"]]
        creator = next(c for c in creators if c.creator_id == args.lifecycle_creator)
        lifecycle_creator = Creator(**{**creator.__dict__, "youtube_channel_id": CHANNEL})
        patched = {"load_creators": read_api.load_creators, "holodex_get": read_api.holodex_get}  # restored below: the API must serve the REAL roster afterwards
        read_api.load_creators = lambda: [lifecycle_creator]
        state = {"items": [{"id": lifecycle_candidate["videoId"], "status": "live", "channel": {"id": CHANNEL, "name": lifecycle_creator.creator_id}, "title": lifecycle_candidate["title"],
                            "start_scheduled": None, "start_actual": _z(real["start"])}], "ended": None}
        read_api.holodex_get = lambda path, params=None: list(state["items"])
        lifecycle._holodex_backoff_seconds = lambda attempt: 0.0
        import collection.youtube_client as youtube_client
        import ops.config

        ops.config.get_api_key = lambda: "recorded"
        youtube_client.build_youtube_client = lambda key: object()
        youtube_client.get_archive_probe = lambda client, ids: {i: {
            "title": lifecycle_candidate["title"], "channelId": CHANNEL, "publishedAt": _z(real["publish"] or _utc(lifecycle_candidate["publishedAt"])), "actualStartTime": _z(real["start"]),
            "actualEndTime": state["ended"], "privacyStatus": "public", "uploadStatus": "processed", "embeddable": True, "viewCount": 1} for i in ids}
        t0 = datetime.now(timezone.utc).replace(microsecond=0)
        lifecycle.reset_ended_cache()
        lifecycle.refresh_display_snapshot(now=t0)
        lifecycle.refresh_snapshot(now=t0)
        state.update(items=[], ended=_z(real["end"]))
        lifecycle.refresh_display_snapshot(now=t0 + timedelta(minutes=5))
        completion = lifecycle.refresh_snapshot(now=t0 + timedelta(minutes=5))
        read_api.load_creators, read_api.holodex_get = patched["load_creators"], patched["holodex_get"]
        stored = dynamodb_store.get_video_consistent(lifecycle_candidate["videoId"])
        assert stored.live_status == "completed" and stored.actual_start_at and _utc(stored.actual_start_at) == real["start"], (stored, completion)
        report["lifecycle"] = {"videoId": lifecycle_candidate["videoId"], "confirmedCompleted": completion.get("confirmedCompleted"), "storedStart": stored.actual_start_at,
                               "authenticStart": _z(real["start"])}

    # --- 3b. The REAL one-time backfill (scripts/backfill/backfill_video_actual_start.run_backfill) over what the daily runs have not dated yet -----------------------------------
    # Real parser (get_video_statistics) over the recorded videos.list answers, real conditional Video Master writes, real manifest patch, real ledger and checkpoint files.  A write is
    # throttled now and then, and the first run stops early (as an interrupted run would): the operator's answer is to run it again, so that is what this does until nothing is left.
    if not args.skip_backfill:
        import tempfile

        from collection.youtube_client import get_video_statistics
        from scripts.backfill.backfill_video_actual_start import Checkpoint, Ledger, rows_from_master_items, run_backfill

        workdir = Path(tempfile.mkdtemp(prefix="f37-backfill-"))
        ledger, manifest_store = Ledger(workdir / "ledger.jsonl"), S3TrackingManifestStore(base.BUCKET, s3_client=s3)
        dated_before = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos() if v.actual_start_at}
        undated_before = {v.video_id for v in dynamodb_store.load_videos() if v.content_type == "live" and v.live_status == "completed" and not v.actual_start_at}
        real_write, throttled, writes = dynamodb_store.set_video_actual_start, [], []

        def flaky_write(video_id: str, start: str, run_id: str) -> bool:
            """The real conditional write, throttled on every 11th attempt."""
            writes.append(video_id)
            if len(writes) % 11 == 0:
                throttled.append(video_id)
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "injected throttling"}}, "UpdateItem")
            return real_write(video_id, start, run_id)

        requests_before, runs = len(youtube.requests), []
        for attempt in range(1, 9):
            summary = run_backfill(rows_from_master_items(dynamodb_store.scan_video_actual_start_items()), execute=True, max_batches=3 if attempt == 1 else None,
                                   checkpoint=Checkpoint.load(workdir / "checkpoint.json"), manifest_store=manifest_store, youtube_factory=lambda: youtube,
                                   get_statistics=get_video_statistics, write_start=flaky_write, ledger=ledger)
            runs.append({k: summary.get(k) for k in ("status", "eligible", "youtubeRequests", "videosReturned", "startsWritten", "masterRejected", "writeFailed", "apiFailed", "settledUnavailable",
                                                      "settledNoStart", "manifestShardsPatched", "abortedReason")})
            if summary["eligible"] == 0 or summary.get("status") == "COMPLETE" and summary["startsWritten"] == 0:
                break
        asked = {i for batch in youtube.requests[requests_before:] for i in batch}
        assert asked <= undated_before, "the backfill asked YouTube about a video that already had a start (or was not a completed livestream)"
        assert all(len(batch) <= 50 for batch in youtube.requests[requests_before:]), "a videos.list request carried more than 50 ids"
        after_backfill = {v.video_id: v for v in dynamodb_store.load_videos()}
        assert all(after_backfill[i].actual_start_at == start for i, start in dated_before.items()), "the backfill changed a start that was already stored"
        assert all(after_backfill[i].actual_start_at is None for i in unavailable_ids), "an unavailable livestream was given a date"
        # a final run on an already recovered catalog: nothing to plan, nothing asked, nothing written
        calls = len(youtube.requests)
        final = run_backfill(rows_from_master_items(dynamodb_store.scan_video_actual_start_items()), execute=True, checkpoint=Checkpoint.load(workdir / "checkpoint.json"), manifest_store=manifest_store,
                             youtube_factory=lambda: youtube, get_statistics=get_video_statistics, write_start=flaky_write, ledger=ledger)
        assert final["startsWritten"] == 0 and len(youtube.requests) == calls, final
        report["backfill"] = {"undatedBefore": len(undated_before), "datedBefore": len(dated_before), "runs": runs, "throttledWrites": len(throttled), "videosAskedAbout": len(asked),
                              "datedAfter": sum(1 for v in after_backfill.values() if v.actual_start_at), "unavailableLeftUndated": len(unavailable_ids),
                              "idempotentRerun": {"startsWritten": final["startsWritten"], "youtubeRequests": 0}, "ledgerLines": len((workdir / "ledger.jsonl").read_text(encoding="utf-8").splitlines())}

    # --- 4. Preservation: YouTube later reports a DIFFERENT start for every livestream; no stored start may change -----------------------------------------------------------------
    stored_before = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos() if v.actual_start_at}
    youtube.shift, youtube.shift_ids = timedelta(minutes=37), set(stored_before)
    for shard in range(16):
        flat_handler.lambda_handler({"shard": shard, "reportDate": today.isoformat(), "ownerToken": OWNER_TOKEN}, None)
    youtube.shift = None
    stored_after = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos() if v.actual_start_at}
    changed = [i for i, start in stored_before.items() if stored_after.get(i) != start]
    assert not changed, f"a later observation changed a stored start: {changed[:5]}"
    report["preservation"] = {"datedBefore": len(stored_before), "datedAfter": len(stored_after), "changed": 0, "newlyDatedThatRun": len(set(stored_after) - set(stored_before))}

    # --- 4b. Incomplete metadata: YouTube answers WITHOUT liveStreamingDetails for some dated livestreams and omits others (private/deleted); nothing stored may change ------------------
    # (PR #185: before the fix the first group was rewritten as an upload, so On this day dated it by publishedAt instead of its stored start.)
    dated = set(stored_before)
    format_before = {v.video_id: (v.content_type, v.live_status) for v in dynamodb_store.load_videos()}
    undated_before = {v.video_id for v in dynamodb_store.load_videos() if v.content_type == "live" and not v.actual_start_at}
    youtube.degrade_ids = dated | set(unavailable_ids)
    requested_before = len(youtube.requests)
    # Which cold videos a day observes depends on the date (a 15-day cycle), so the test must not depend on one calendar day: it observes the following days
    # until the degraded answers have reached both an incomplete and an omitted dated livestream (at most one full cycle).
    asked, incomplete_ids, omitted_ids = set(), set(), set()
    for offset in range(1, 16):
        degraded_day = (today + timedelta(days=offset)).isoformat()
        for shard in range(16):
            flat_handler.lambda_handler({"shard": shard, "reportDate": degraded_day, "ownerToken": OWNER_TOKEN}, None)
        asked = {i for r in youtube.requests[requested_before:] for i in r}
        incomplete_ids = {i for i in asked & dated if youtube.degradation(i) == "incomplete"}
        omitted_ids = {i for i in asked & dated if youtube.degradation(i) == "omitted"}
        if incomplete_ids and omitted_ids:
            break
    youtube.degrade_ids = set()
    assert incomplete_ids and omitted_ids, f"the degraded observation reached no incomplete ({len(incomplete_ids)}) or omitted ({len(omitted_ids)}) livestream: it would prove nothing"
    after_rows = {v.video_id: v for v in dynamodb_store.load_videos()}
    stored_now = {i: v.actual_start_at for i, v in after_rows.items() if v.actual_start_at}
    assert stored_now == stored_after, f"incomplete or missing metadata changed a stored start: {[i for i in stored_after if stored_now.get(i) != stored_after[i]][:5]}"
    turned = [i for i in (incomplete_ids | omitted_ids) if (after_rows[i].content_type, after_rows[i].live_status) != format_before[i]]
    assert not turned, f"incomplete metadata changed a livestream's format: {turned[:5]}"
    assert undated_before == {i for i, v in after_rows.items() if v.content_type == "live" and not v.actual_start_at}, "a livestream without a start was given one, or lost its format"
    assert all(after_rows[i].actual_start_at is None and after_rows[i].content_type == "live" for i in unavailable_ids), "an unavailable livestream was dated or reclassified"
    report["incompleteMetadata"] = {"datedLivestreamsAskedAbout": len(asked & dated), "withoutLiveStreamingDetails": len(incomplete_ids), "omittedByYoutube": len(omitted_ids), "startsChanged": 0,
                                    "formatsChanged": 0, "undatedLivestreamsStillUndated": len(undated_before), "reportDate": degraded_day}

    # --- 5. Ranking Reducer: the persisted results the API reads ---------------------------------------------------------------------------------------------------------------
    ranking_reducer._build_and_persist_video_rankings(report_date=today, generated_at=datetime.now(TOKYO).isoformat())

    # --- 6. Persistence verification straight from the stores (no API involved) ----------------------------------------------------------------------------------------------
    videos = {v.video_id: v for v in dynamodb_store.load_videos()}
    manifest = S3TrackingManifestStore(base.BUCKET, s3_client=s3)
    entries = {e.video_id: e for shard in range(16) for e in manifest.read_shard_for_patch(shard)[0]}
    exact, wrong, missing = 0, [], []
    for video_id, real in catalog["authentic"].items():
        stored = videos.get(video_id)
        if stored is None or not stored.actual_start_at:
            missing.append(video_id)  # not observed yet: with fewer daily runs than a full rotation some livestreams are still undated, as in Production
        elif _utc(stored.actual_start_at) == real["start"] and entries.get(video_id) is not None and entries[video_id].actual_start_at and _utc(entries[video_id].actual_start_at) == real["start"]:
            exact += 1
        else:
            wrong.append(video_id)
    uploads_with_start = [v.video_id for v in videos.values() if v.content_type != "live" and v.actual_start_at]
    report["persistence"] = {"authenticLivestreams": len(catalog["authentic"]), "storedExactlyInVideoMasterAndManifest": exact, "wrong": wrong, "notStored": missing, "dailyRuns": args.days,
                             "uploadsWithAStart": uploads_with_start, "videoMasterRows": len(videos)}
    assert not wrong and not uploads_with_start, report["persistence"]
    assert (args.skip_backfill and args.days < HISTORY_DAYS) or not missing, f"livestreams are still undated after the daily runs and the backfill: {report['persistence']}"
    report["writeOperations"] = {k: v for k, v in recorder["total"].items() if k.startswith(("dynamodb:", "s3:Put"))}
    report["today"] = today.isoformat()
    report["authentic"] = {video_id: {"start": _z(v["start"]), "japanDate": v["start"].astimezone(TOKYO).date().isoformat(),
                                       "japanTime": v["start"].astimezone(TOKYO).strftime("%H:%M:%S"),
                                       "creatorId": catalog["rows"][video_id]["creatorId"], "title": catalog["rows"][video_id]["title"]}
                         for video_id, v in catalog["authentic"].items() if video_id not in set(missing)}  # only the livestreams that carry a stored start
    report["_omitted"] = sorted(omitted_ids)  # the dated livestreams YouTube was made to omit: the real code's "no data returned" warning for exactly these is expected
    report["_stores"] = {"s3": s3}
    return report


def make_handler(api_handler_module, report: dict):
    """The base harness handler (GET only, the two F37 routes) plus read-only persistence endpoints for independent verification."""
    base.SERVED_ROUTES = SERVED
    inner = base.make_handler(api_handler_module)

    class Handler(inner):
        def do_GET(self):  # noqa: N802
            parts = urlsplit(self.path)
            if parts.path == "/__harness/persisted":
                from stores import dynamodb_store

                video_id = dict(parse_qsl(parts.query)).get("videoId", "")
                video = dynamodb_store.get_video_consistent(video_id)
                return self._send(200 if video else 404, {"videoId": video_id, "found": bool(video), "actualStartAt": video.actual_start_at if video else None,
                                                          "liveStatus": video.live_status if video else None, "contentType": video.content_type if video else None,
                                                          "creatorId": video.creator_id if video else None, "table": dynamodb_store.VIDEO_MASTER_TABLE})
            if parts.path == "/__harness/summary":
                public = {k: v for k, v in report.items() if not k.startswith("_") and k != "authentic"}
                return self._send(200, {**public, "authenticCount": len(report["authentic"]), "blockedAttempts": base.BLOCKED})
            if parts.path == "/__harness/authentic":
                return self._send(200, report["authentic"])
            return super().do_GET()

    return Handler


class _Tee:
    """stdout that also remembers every line the application logged as a warning or an error."""

    def __init__(self, inner) -> None:
        """Wrap the real stdout."""
        self.inner, self.problems, self._buffer = inner, [], ""

    def write(self, text: str) -> int:
        """Pass through, and keep the Warning:/Error: lines."""
        self._buffer += text
        *lines, self._buffer = self._buffer.split(chr(10))
        self.problems += [line for line in lines if line.startswith(("Warning", "Error"))]
        return self.inner.write(text)

    def flush(self) -> None:
        """Flush the real stdout."""
        self.inner.flush()


def main() -> int:
    """Seed, run the chain, verify, report, serve."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ranking-dir", type=Path, required=True)
    parser.add_argument("--authentic-dir", type=Path, required=True)
    parser.add_argument("--creator", action="append", required=True, metavar="ID=N|all")
    parser.add_argument("--lifecycle-creator", default="aizawa_ema")
    parser.add_argument("--fault-every", type=int, default=9)
    parser.add_argument("--days", type=int, default=HISTORY_DAYS, help="daily History Worker runs; the one-time backfill dates what they have not reached (with --skip-backfill, fewer than a full rotation leaves some undated, as in Production)")
    parser.add_argument("--skip-backfill", action="store_true", help="skip the one-time backfill phase: livestreams the daily runs have not reached stay undated")
    parser.add_argument("--port", type=int, default=8796)
    parser.add_argument("--report", type=Path)
    parser.add_argument("--no-serve", action="store_true")
    args = parser.parse_args()
    creators = [tuple(item.split("=", 1)) for item in args.creator]
    catalog = load_catalog(args.ranking_dir, args.authentic_dir, creators)
    tee = _Tee(sys.stdout)
    with mock_aws():
        with contextlib.redirect_stdout(tee):
            report = build(args, catalog)
        no_data = "Warning: no data returned for video ID(s): "
        declared = [line for line in tee.problems if line.startswith(no_data) and all(i.strip().startswith(UNAVAILABLE_PREFIX) or i.strip() in report["_omitted"] for i in line[len(no_data):].split(","))]  # the one expected warning, for the unavailable (and deliberately omitted) livestreams only
        undeclared = [line for line in tee.problems if line not in declared]
        assert not undeclared, f"the real code logged warnings or errors during the run: {undeclared[:5]}"  # no undeclared warning is accepted
        report["warningsAndErrors"] = undeclared
        report["declaredWarnings"] = {"noDataForUnavailableLivestreams": len(declared), "omittedByTheDegradedObservation": len(report["_omitted"])}
        if args.report:
            args.report.write_text(json.dumps({k: v for k, v in report.items() if not k.startswith("_")}, indent=1, ensure_ascii=False), encoding="utf-8")
        print("STACK-VERIFIED " + json.dumps({"persistence": report["persistence"]["storedExactlyInVideoMasterAndManifest"], "of": report["persistence"]["authenticLivestreams"],
                                             "blockedAttempts": len(base.BLOCKED)}), flush=True)
        if args.no_serve:
            return 0
        from api import api_handler

        base.record_aws_operations()
        server = base._Server(("127.0.0.1", args.port), make_handler(api_handler, report))
        print(f"READY http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())

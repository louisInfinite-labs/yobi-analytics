"""Local collector: discover each active creator's videos and record today's snapshot."""

from __future__ import annotations

import os
import sys
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

from ops.config import MissingAPIKeyError, get_api_key
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video
from tracking.creator_master import Creator, get_active_creators
from tracking.discovery_windows import LEGACY_SOURCE, discovery_source
from googleapiclient.discovery import Resource
from stores.snapshot_store import SkippedVideo, Snapshot, SnapshotRunSummary, SnapshotStoreError
from tracking.tracking_manifest import ManifestEntry, S3TrackingManifestStore, patch_shard, publish_tracking_manifest
from tracking.tracking_schedule import select_due_video_ids
from tracking.video_discovery import (
    discover_all_videos,
    discover_new_videos,
    discover_short_video_ids,
    get_shorts_playlist_id,
    get_uploads_playlist_id,
)
from tracking.video_master import Video, VideoMasterError, load_video_ids_for_creator
from tracking.video_topics import classify_video_topic
from collection import premiere_announcements
from collection.youtube_client import QuotaExhaustedError, YouTubeAPIError, build_youtube_client, get_video_statistics

# Local/manual collection retains the existing JSON or DynamoDB adapter.
# The scheduled production history path is now history_worker_handler:
# manifest input and daily Parquet output in S3. This compatibility entry
# point still shares discovery and run-summary behavior. Due-selection
# (tracking_schedule.select_due_video_ids) reads each video's existing
# published_at/activity_state to decide eligibility, but this entry point
# still never rewrites scheduler state itself (activity_state, snapshot_count,
# etc. stay exactly as Video Master already had them after a run) --
# see test_successful_collection_does_not_rewrite_video_master_scheduler_state.
if os.environ.get("YOBI_STORAGE_BACKEND") == "dynamodb":
    from stores.dynamodb_store import insert_videos_if_absent, load_videos, save_daily_collection, save_run_summary
    from stores.dynamodb_store import get_video_consistent as _get_stored_video
    from stores.dynamodb_store import read_current_starts as _current_starts
    from stores.notification_events_store import NotificationEventsStoreError, record_new_video_events
else:
    from stores.snapshot_store import save_daily_collection, save_run_summary
    from tracking.video_master import insert_videos_if_absent, load_videos

    _current_starts = None  # no backfill writes to the local JSON catalog, so a rebuild has no stored start to re-check
    _get_stored_video = None  # likewise nothing else writes the local JSON catalog while a run is patching the manifest

    class NotificationEventsStoreError(Exception):
        """Placeholder so main.py's except clause is valid locally; never raised (see below)."""

    def record_new_video_events(videos: list[Video], *, discovery_source: str = LEGACY_SOURCE, scheduled_starts: dict[str, str] | None = None) -> int:
        """No-op locally — the Roadmap 4.6 notification dispatcher only exists once deployed to AWS."""
        return 0

# The production schedule (Roadmap.md 2.4) runs the collector at 18:00 Asia/Tokyo.
# Snapshot dates must be derived from JST, not the server's local/UTC clock.
COLLECTION_TIMEZONE = ZoneInfo("Asia/Tokyo")

# A creator with no known videos is being ingested for the first time (or has
# only ever been empty), so everything discovered is back catalog rather than a
# new upload. Only videos younger than one discovery interval still notify, so
# the first real upload of a previously empty channel is not swallowed. Known
# limitation: such an upload discovered more than this long after publication,
# while the creator still has no known videos, is seeded without a notification.
FIRST_INGESTION_NOTIFY_WINDOW = timedelta(hours=24)


def main() -> int:
    """Discover each active creator's videos, collect statistics, and save today's snapshot."""
    try:
        api_key = get_api_key()
    except MissingAPIKeyError as exc:
        print(f"Error: {exc}")
        return 1

    active_creators = get_active_creators()
    if not active_creators:
        print("No active creators.")
        return 0

    collection_time = datetime.now(COLLECTION_TIMEZONE)

    try:
        youtube = build_youtube_client(api_key)

        creator_by_id = {creator.creator_id: creator for creator in active_creators}

        # Load Video Master once for the whole run rather than once per creator,
        # and write the accumulated new videos back once at the end.
        known_videos = load_videos()
        creator_id_by_video_id = {video.video_id: video.creator_id for video in known_videos}

        tracking_universe: list[str] = []
        newly_discovered: list[Video] = []
        first_ingestion_creator_ids: set[str] = set()
        for creator in active_creators:
            known_ids = load_video_ids_for_creator(creator.creator_id, videos=known_videos)

            if not creator.discovery_enabled:
                print(
                    f"{creator.display_name} ({creator.organization}): "
                    f"discovery disabled, tracking {len(known_ids)} known video(s)"
                )
                tracking_universe.extend(known_ids)
                continue

            if not known_ids:
                first_ingestion_creator_ids.add(creator.creator_id)
            try:
                new_video_ids, new_videos = _discover_creator(
                    youtube, creator, known_ids, discovered_at=collection_time.isoformat()
                )
                print(
                    f"{creator.display_name} ({creator.organization}): "
                    f"{len(new_video_ids)} new video(s) discovered"
                )
                newly_discovered.extend(new_videos)
                creator_id_by_video_id.update({video.video_id: video.creator_id for video in new_videos})
                tracking_universe.extend(known_ids | set(new_video_ids))
            except QuotaExhaustedError as exc:
                # Roadmap 2.5: once quota is exhausted, every remaining creator's
                # discovery call would fail the same way — stop issuing new
                # requests immediately instead of burning through the rest of
                # the creator list one preventable failure at a time. Videos
                # already discovered from earlier creators this run are real,
                # paid-for results — persist them before stopping, rather
                # than losing them along with the exception. Statistics
                # collection never started this run, so there is no partial
                # day and no `due_today` list to fall back on — unlike a
                # mid-stats quota exhaustion (handled below), this must
                # return here rather than propagate into that handler.
                if newly_discovered:
                    try:
                        inserted, already_stored = _persist_discovered_videos(newly_discovered)
                    except VideoMasterError as upsert_exc:
                        print(f"Error: failed to persist discovered videos before stopping: {upsert_exc}")
                        return 1
                    _publish_manifest_if_configured([*known_videos, *inserted, *already_stored])
                    _record_new_video_events_best_effort(inserted, first_ingestion_creator_ids, collection_time)
                print(f"Error: YouTube quota exhausted during discovery: {exc}")
                return 1
            except YouTubeAPIError as exc:
                print(f"Warning: discovery failed for {creator.display_name} ({creator.organization}): {exc}")
                tracking_universe.extend(known_ids)

        inserted: list[Video] = []
        already_stored: list[Video] = []
        if newly_discovered:
            inserted, already_stored = _persist_discovered_videos(newly_discovered)
            _record_new_video_events_best_effort(inserted, first_ingestion_creator_ids, collection_time)
        _publish_manifest_if_configured([*known_videos, *inserted, *already_stored])

        # Restored tiered due-selection (Roadmap 1.5, tracking_schedule.py):
        # a video published within the last RECENT_MAX_AGE_DAYS days is
        # always due; beyond that, activity_state (Hot/Warm/Cold/Unknown)
        # governs the cadence.
        # The set prevents duplicate lookups if the catalog is malformed.
        # video_by_id covers every id tracking_universe can contain (already-
        # known videos plus this run's own newly_discovered ones); a video
        # id somehow missing a record is included unconditionally, matching
        # is_due_today's own "can't tell, so check it today" fallback.
        video_by_id = {video.video_id: video for video in known_videos}
        video_by_id.update({video.video_id: video for video in [*inserted, *already_stored]})
        tracked_ids = set(tracking_universe)
        as_of_date = collection_time.date()
        known_candidates = [
            (video_id, video_by_id[video_id].published_at, video_by_id[video_id].activity_state)
            for video_id in tracked_ids
            if video_id in video_by_id
        ]
        missing_record_ids = tracked_ids - video_by_id.keys()
        due_today = sorted(set(select_due_video_ids(known_candidates, as_of=as_of_date)) | missing_record_ids)
        print(f"Tracking universe: {len(tracked_ids)} video(s); {len(due_today)} due for a check today\n")

        videos, skip_reasons = get_video_statistics(youtube, due_today)
    except QuotaExhaustedError as exc:
        # Roadmap 2.5: statistics already fetched before quota ran out are
        # real, already-paid-for results — treat them exactly as if
        # get_video_statistics had returned normally (the rest of this
        # function already knows how to persist a partial day and record
        # why the remaining videos are missing), rather than discarding them
        # along with the exception.
        print(f"Warning: YouTube quota exhausted mid-run, saving partial results: {exc}")
        videos = exc.partial_results
        skip_reasons = {
            **exc.partial_skip_reasons,
            **{video_id: f"YouTube quota exhausted: {exc}" for video_id in exc.remaining_video_ids},
        }
    except (YouTubeAPIError, VideoMasterError) as exc:
        print(f"Error: {exc}")
        return 1

    # Roadmap 1.6 "Known Issue": due_today videos that didn't come back with
    # usable statistics (a failed batch, a member-only video, etc.) are
    # simply absent from `videos`. That's recorded in a persisted run summary
    # — including *why* each one was skipped (a YouTube API failure vs. a
    # malformed/missing item), not just a log line — so a partial or
    # fully-failed run can be checked later from stored data instead of
    # console output. Saved even when every batch failed (collected_count=0),
    # since that's the case future analytics needs the record for the most.
    collected_ids = {video["videoId"] for video in videos}
    skipped_video_ids = [video_id for video_id in due_today if video_id not in collected_ids]
    skipped = [
        SkippedVideo(video_id=video_id, reason=skip_reasons.get(video_id, "Unknown: not returned by statistics collection"))
        for video_id in skipped_video_ids
    ]
    snapshot_date = collection_time.date().isoformat()

    if not videos:
        if due_today:
            run_summary = SnapshotRunSummary(
                snapshot_date=snapshot_date,
                requested_count=len(due_today),
                collected_count=0,
                skipped=skipped,
            )
            try:
                save_run_summary(run_summary, collection_time.date())
            except (FileExistsError, SnapshotStoreError) as exc:
                print(f"Error: {exc}")
                return 1
            print(f"Error: {len(due_today)} video(s) were due for a check, but none returned usable statistics.")
            return 1
        print("No video data returned.")
        return 0

    if skipped_video_ids:
        print(f"Warning: collected {len(videos)}/{len(due_today)} due video(s); {len(skipped_video_ids)} skipped\n")

    observed_at = collection_time.isoformat()
    snapshots = [
        Snapshot(
            snapshot_date=snapshot_date,
            observed_at=observed_at,
            creator_id=creator_id_by_video_id[video["videoId"]],
            video_id=video["videoId"],
            title=video["title"],
            published_at=video["publishedAt"],
            view_count=video["viewCount"],
            organization=creator_by_id[creator_id_by_video_id[video["videoId"]]].organization,
        )
        for video in videos
    ]

    run_summary = SnapshotRunSummary(
        snapshot_date=snapshot_date,
        requested_count=len(due_today),
        collected_count=len(videos),
        skipped=skipped,
    )

    try:
        snapshot_path, summary_path = save_daily_collection(snapshots, run_summary, collection_time.date())
    except (FileExistsError, SnapshotStoreError) as exc:
        print(f"Error: {exc}")
        return 1

    print(f"Saved {len(snapshots)} snapshot(s) to {snapshot_path}")
    print(f"Saved run summary to {summary_path}\n")

    for video in videos:
        print(
            f"{video['videoId']} | {video['publishedAt']} | "
            f"{video['viewCount']:>10} views | {video['title']}"
        )

    return 0


def run_discovery(window: str | None = None) -> int:
    """Discovery-only run: find and persist new videos for every active creator, without collecting statistics.

    `window` is the centralized discovery window this run serves (tracking.discovery_windows, five JST windows a day); it is
    stamped on every event the run records as its `discoverySource`. A run without one (a manual invocation) records the legacy
    source. One run covers the whole roster once, whatever the number of subscribers.

    A separate, lighter invocation from main()'s own 18:00 run, so a new
    video's notification can be scheduled hours earlier than waiting for the
    heavier statistics-collection run to also handle discovery. Deliberately
    duplicates main()'s own discovery-loop shape (accepting the small
    repetition) rather than extracting a shared helper, so this additive
    change carries no risk of altering main()'s own already-relied-upon
    control flow.

    Discovered videos are inserted with a conditional write that never replaces a stored row: a video already in Video Master but missing from the
    manifest (a failed manifest patch) keeps its stored type, liveStatus and actualStartAt, and the manifest is patched from that stored record.
    It is also not new: it gets no new-video event (events are recorded only for videos Video Master does not hold yet), however many days the manifest stays unpatched.

    The new-video events are recorded BEFORE the videos are written to Video Master, and a failure to record them fails the run.
    Once a video is in Video Master it is "known" and is never discovered again, so an event that failed to record AFTER the
    upsert would be lost for good; recorded first, the worst case is the next window rediscovering the video and recording the
    same event again (events are first-write-wins, and the dispatcher dedupes by video).
    """
    source = discovery_source(window)  # raises UnknownDiscoveryWindowError for a stale/mistyped window
    try:
        api_key = get_api_key()
    except MissingAPIKeyError as exc:
        print(f"Error: {exc}")
        return 1

    active_creators = get_active_creators()
    if not active_creators:
        print("No active creators.")
        return 0

    run_time = datetime.now(COLLECTION_TIMEZONE)
    discovered_at = run_time.isoformat()
    newly_discovered: list[Video] = []
    first_ingestion_creator_ids: set[str] = set()
    quota_exhausted = False

    try:
        youtube = build_youtube_client(api_key)
        known_ids_by_creator = _known_ids_by_creator()

        for creator in active_creators:
            if not creator.discovery_enabled:
                continue
            known_ids = known_ids_by_creator.get(creator.creator_id, set())
            if not known_ids:
                first_ingestion_creator_ids.add(creator.creator_id)
            try:
                new_video_ids, new_videos = _discover_creator(
                    youtube, creator, known_ids, discovered_at=discovered_at
                )
                print(f"{creator.display_name} ({creator.organization}): {len(new_video_ids)} new video(s) discovered")
                newly_discovered.extend(new_videos)
            except QuotaExhaustedError as exc:
                # Matches main()'s own Roadmap 2.5 handling: stop issuing new
                # requests immediately, but persist whatever earlier creators
                # already found (below) rather than losing it.
                print(f"Error: YouTube quota exhausted during discovery: {exc}")
                quota_exhausted = True
                break
            except YouTubeAPIError as exc:
                print(f"Warning: discovery failed for {creator.display_name} ({creator.organization}): {exc}")
    except (YouTubeAPIError, VideoMasterError) as exc:
        print(f"Error: {exc}")
        return 1

    announcements_on = premiere_announcements.announcements_enabled()

    inserted: list[Video] = []
    already_stored: list[Video] = []
    if newly_discovered:
        # "Not in the manifest" is not "new": a video Video Master already holds (its manifest patch failed) is rediscovered too, and it must neither be notified
        # again nor be written over. Only videos Video Master does not hold are genuinely new. A failed check records and persists nothing, so the next
        # window rediscovers every one of them: a notification is never dropped for lack of an answer.
        try:
            preexisting = _stored_videos_among(newly_discovered)
        except VideoMasterError as exc:
            print(f"Error: failed to check which discovered videos Video Master already holds (nothing recorded or persisted, the next window rediscovers them): {exc}")
            return 1
        fresh = [video for video in newly_discovered if video.video_id not in preexisting]
        if preexisting:
            print(f"{len(preexisting)} discovered video(s) were already in Video Master (missing from the manifest); no new-video event is recorded and their stored records are kept")
        if fresh:
            # A Premiere this Collector already announced from the shared snapshot has its event; its later uploads-playlist discovery still
            # persists the video below but records no second event (the dispatcher would dedupe it by video anyway).
            to_record = (
                premiere_announcements.without_announced(fresh, _announced_premiere_ids_best_effort())
                if announcements_on
                else fresh
            )
            try:
                _record_new_video_events(to_record, first_ingestion_creator_ids, run_time, source=source)
            except NotificationEventsStoreError as exc:
                print(f"Error: failed to record new-video events (videos not persisted, the next window rediscovers them): {exc}")
                return 1
            try:
                inserted, raced = _persist_discovered_videos(fresh)
            except VideoMasterError as exc:
                print(f"Error: failed to persist discovered videos: {exc}")
                return 1
            if raced:
                print(f"{len(raced)} discovered video(s) were stored by another writer meanwhile; kept their stored records")
            already_stored = [*preexisting.values(), *raced]
        else:
            already_stored = list(preexisting.values())

    _patch_manifest_with_new_videos_if_configured(inserted, already_stored)

    # The optional Premiere announcement step runs only AFTER the ordinary discovery is fully persisted, and nothing it does can change this run's outcome.
    if announcements_on and not quota_exhausted:
        _announce_upcoming_premieres_best_effort(youtube, active_creators, known_ids_by_creator, newly_discovered, run_time, source=source)

    if quota_exhausted:
        return 1

    print(f"Discovery complete: {len(newly_discovered)} new video(s) found across {len(active_creators)} creator(s)")
    return 0


def _announce_upcoming_premieres_best_effort(
    youtube: Resource,
    creators: list[Creator],
    known_ids_by_creator: dict[str, set[str]],
    newly_discovered: list[Video],
    run_time: datetime,
    *,
    source: str,
) -> None:
    """Run the Premiere announcement step (collection.premiere_announcements).

    Strictly best-effort, quota exhaustion included: any failure is a warning, never a reason to fail or alter the uploads-playlist discovery that has
    already been persisted, and it never changes the run's exit code (a failing run would be retried and dead-lettered for a step that is optional). An id whose
    event could not be recorded simply stays undecided and the next window retries it. The videos this very run discovered through the playlist count as
    known, so they are never announced a second time.
    """
    known = {creator_id: set(ids) for creator_id, ids in known_ids_by_creator.items()}
    for video in newly_discovered:
        known.setdefault(video.creator_id, set()).add(video.video_id)
    try:
        summary = premiere_announcements.announce_upcoming_premieres(
            youtube, creators, known, run_time=run_time, source=source, record_events=record_new_video_events
        )
    except QuotaExhaustedError as exc:
        print(f"Warning: Premiere announcements skipped, YouTube quota exhausted: {exc}")
        return
    except Exception as exc:  # noqa: BLE001 -- an optional step: ordinary discovery must not depend on it
        print(f"Warning: Premiere announcements skipped ({type(exc).__name__}): {exc}")
        return
    print(
        f"Premiere announcements: {summary['candidates']} candidate(s) classified in {summary['requests']} request(s), "
        f"{summary['announced']} announced, {summary['ordinary']} not announced"
    )


def _announced_premiere_ids_best_effort() -> set[str]:
    """The ids of Premieres already announced by the Collector; empty when the record cannot be read (a duplicate event is then possible but harmless:
    the dispatcher delivers each video once)."""
    try:
        from stores.premiere_announcements_store import announced_video_ids, read_decisions

        return announced_video_ids(read_decisions())
    except Exception as exc:  # noqa: BLE001
        print(f"Warning: could not read the announced Premieres ({type(exc).__name__}): {exc}")
        return set()


def _known_ids_by_creator() -> dict[str, set[str]]:
    """Every already-known video id, grouped by creator, from whichever source
    this environment's own daily discovery actually depends on for that.

    AWS Cost Recovery (third pass): when the S3 tracking manifest is
    configured (YOBI_HISTORY_BUCKET set -- the real deployed Lambda
    environment, where YOBI_STORAGE_BACKEND=dynamodb also holds), this reads
    the manifest's own HISTORY_SHARD_COUNT shards (an O(shards) S3 read, a
    fixed 16 GetObjects regardless of catalog size) instead of load_videos()
    (an O(total catalog) DynamoDB Scan) -- the manifest already carries every
    known video_id/creator_id pair, since discovery is the only writer that
    ever adds a new one; history_worker's own scheduler-state patches
    (collection.history_worker._patch_manifest_activity_state) only ever
    change an existing entry's activity_state, never add or remove one.
    A shard that doesn't exist yet (a brand-new environment, before the very
    first video for that shard's own hash range was ever discovered) reads
    back as empty via read_shard_for_patch, not an error.

    Local/manual development (no YOBI_HISTORY_BUCKET) has no manifest to read
    from at all and falls back to load_videos() unchanged -- there, it's a
    free local-JSON-file read (or, with YOBI_STORAGE_BACKEND=dynamodb set
    without a bucket, a real but not billed-in-production Scan), not the
    recurring AWS cost this function exists to avoid.
    """
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    if not bucket_name:
        result: dict[str, set[str]] = {}
        for video in load_videos():
            result.setdefault(video.creator_id, set()).add(video.video_id)
        return result

    store = S3TrackingManifestStore(bucket_name)
    result: dict[str, set[str]] = {}
    for shard in range(HISTORY_SHARD_COUNT):
        entries, _version = store.read_shard_for_patch(shard)
        for entry in entries:
            result.setdefault(entry.creator_id, set()).add(entry.video_id)
    return result


def _stored_videos_among(videos: list[Video]) -> dict[str, Video]:
    """The Video Master records that already exist for these discovered videos, keyed by video id.

    One strongly consistent GetItem per video, so a row stored moments ago is never missed; discovery finds few videos per window. It needs dynamodb:GetItem
    on Video Master (as does the conflict re-read of insert_videos_if_absent, which also needs dynamodb:PutItem for the conditional insert, replacing the earlier
    BatchWriteItem). The collector role's effective grant of these is not verified here and must be checked before deployment. The local catalog is read whole instead.
    """
    wanted = sorted({video.video_id for video in videos})
    if _get_stored_video is None:
        stored = {video.video_id: video for video in load_videos()}
        return {video_id: stored[video_id] for video_id in wanted if video_id in stored}
    found = {}
    for video_id in wanted:
        record = _get_stored_video(video_id)
        if record is not None:
            found[video_id] = record
    return found


def _persist_discovered_videos(videos: list[Video]) -> tuple[list[Video], list[Video]]:
    """Insert discovered videos into Video Master without ever replacing a stored row.

    Returns (inserted, already_stored): the videos this call inserted, and the stored records of those that already existed (a video can be in Video Master yet
    missing from the manifest, or be written by a concurrent run between discovery and this insert). Callers use the stored record, never the bare discovered one.
    """
    already_stored = list(insert_videos_if_absent(videos) or [])
    stored_ids = {video.video_id for video in already_stored}
    return [video for video in videos if video.video_id not in stored_ids], already_stored


def _manifest_entry_from_stored(video: Video) -> ManifestEntry:
    """A manifest entry mirroring a Video Master record, including content type, live status, actual start and backfill run id."""
    return ManifestEntry(
        video_id=video.video_id,
        creator_id=video.creator_id,
        active=True,
        discovered_at=video.discovered_at,
        published_at=video.published_at,
        activity_state=video.activity_state,
        topic=video.topic,
        title=video.title,
        thumbnail_url=video.thumbnail_url,
        content_type=video.content_type,
        live_status=video.live_status,
        actual_start_at=video.actual_start_at,
        actual_start_backfill_run=video.actual_start_backfill_run,
    )


def _patch_manifest_with_new_videos_if_configured(new_videos: list[Video], already_stored: list[Video] | None = None) -> None:
    """Add exactly the newly discovered videos to the manifest, one bounded
    read-modify-write per affected shard -- never a full-catalog Scan or a
    full HISTORY_SHARD_COUNT-shard republish (AWS Cost Recovery, third pass).

    Best-effort, same reasoning as _publish_manifest_if_configured's own
    docstring: a failure here means history_worker's next run sees a
    manifest missing today's new videos until a later successful patch
    fixes it -- never a reason to fail discovery, which has already durably
    written these videos to Video Master (_persist_discovered_videos, called before this).

    Each affected shard's patch uses `dict.setdefault` (never unconditional
    overwrite) keyed by video_id when merging in the "new" entries: if a
    video_id already exists in that shard by the time this patch actually
    applies (a genuine race -- e.g. an overlapping manual rerun's own
    discovery already added it first), the *existing* entry always wins, so
    a video already tracked (with real, evolved activity_state) can never be
    regressed back to a freshly-discovered "Unknown" placeholder merely
    because two discovery runs both believed it was new.

    `already_stored` holds videos discovery found but Video Master already had (the manifest was missing them): their entries mirror the stored record,
    including content type, live status, actual start and backfill run id, so a manifest entry added here never hides a start the record already has.
    """
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    already_stored = already_stored or []
    if not bucket_name or not (new_videos or already_stored):
        return
    store = S3TrackingManifestStore(bucket_name)
    by_shard: dict[int, dict[str, ManifestEntry]] = {}
    for video in new_videos:
        by_shard.setdefault(shard_for_video(video.video_id), {})[video.video_id] = ManifestEntry(
            video_id=video.video_id,
            creator_id=video.creator_id,
            active=True,
            discovered_at=video.discovered_at,
            published_at=video.published_at,
            activity_state=video.activity_state,
            topic=video.topic,
            title=video.title,
            thumbnail_url=video.thumbnail_url,
        )
    stored_ids_by_shard: dict[int, set[str]] = {}
    for video in already_stored:
        shard = shard_for_video(video.video_id)
        by_shard.setdefault(shard, {})[video.video_id] = _manifest_entry_from_stored(video)
        stored_ids_by_shard.setdefault(shard, set()).add(video.video_id)

    for shard, new_entries_by_id in by_shard.items():
        def _apply(
            entries: list[ManifestEntry], new_entries_by_id=new_entries_by_id, stored_ids=stored_ids_by_shard.get(shard, set())
        ) -> list[ManifestEntry]:
            merged = {entry.video_id: entry for entry in entries}
            for video_id, entry in new_entries_by_id.items():
                if video_id in stored_ids and video_id not in merged and _get_stored_video is not None:
                    # Called after this attempt's shard read, so a start or run id the record gained or lost since discovery's own read is not copied stale.
                    current = _get_stored_video(video_id)
                    if current is not None:
                        entry = _manifest_entry_from_stored(current)
                merged.setdefault(video_id, entry)
            return list(merged.values())

        try:
            patch_shard(store, shard, _apply)
        except Exception as exc:
            print(f"Warning: failed to patch tracking manifest shard {shard:02d} ({type(exc).__name__}): {exc}")


def _videos_to_notify(
    newly_discovered: list[Video], first_ingestion_creator_ids: set[str], run_time: datetime
) -> list[Video]:
    """The newly discovered videos that get a notification event: everything except first-ingestion backlog."""
    to_notify = [
        video
        for video in newly_discovered
        if video.creator_id not in first_ingestion_creator_ids or _is_recent(video, run_time)
    ]
    if len(to_notify) < len(newly_discovered):
        print(f"Seeded {len(newly_discovered) - len(to_notify)} first-ingestion backlog video(s) without notifications")
    return to_notify


def _record_new_video_events(
    newly_discovered: list[Video], first_ingestion_creator_ids: set[str], run_time: datetime, *, source: str
) -> int:
    """Record a notification event for each newly discovered video, except first-ingestion backlog. Raises on failure."""
    to_notify = _videos_to_notify(newly_discovered, first_ingestion_creator_ids, run_time)
    if not to_notify:
        return 0
    return record_new_video_events(to_notify, discovery_source=source)


def _record_new_video_events_best_effort(
    newly_discovered: list[Video], first_ingestion_creator_ids: set[str], run_time: datetime
) -> None:
    """Record a Roadmap 4.6 notification event for each newly discovered video, except first-ingestion backlog.

    Best-effort: a video is already durably tracked in Video Master by the
    time this runs (the caller always calls upsert_videos first), so a
    failure here means the Roadmap 4.6 notification dispatcher misses one
    run's worth of new-video events — worth a warning, not a reason to fail
    a collection run that otherwise succeeded. Used by main()'s own collection run only; the
    scheduled discovery windows (run_discovery) record events first and fail the run instead.
    """
    to_notify = _videos_to_notify(newly_discovered, first_ingestion_creator_ids, run_time)
    if not to_notify:
        return
    try:
        record_new_video_events(to_notify)
    except NotificationEventsStoreError as exc:
        print(f"Warning: failed to record notification events for {len(to_notify)} video(s): {exc}")


def _is_recent(video: Video, run_time: datetime) -> bool:
    try:
        published_at = datetime.fromisoformat(video.published_at.replace("Z", "+00:00"))
        return run_time - FIRST_INGESTION_NOTIFY_WINDOW <= published_at <= run_time
    except (ValueError, TypeError):
        return False


def _publish_manifest_if_configured(videos: list[Video]) -> None:
    """Publish the complete catalog only in the configured S3 architecture.

    AWS Cost Recovery (third pass): only main()'s own unscheduled, manual
    heavy-collection path still calls this full-rebuild function daily-shaped
    -- but main() itself has no production schedule at all (see
    terraform/eventbridge.tf; only run_discovery's lighter path is scheduled),
    so this remains correct there without adding any real recurring AWS cost.
    The scheduled `discovery_only` path (run_discovery) now uses
    _patch_manifest_with_new_videos_if_configured instead, a bounded
    incremental patch -- see that function's own docstring.

    Best-effort, same reasoning as _record_new_video_events_best_effort's
    own docstring: a failure here means history_worker's next run sees a
    stale manifest (fixed by the next successful publish), which must never
    abort the existing YouTube statistics collection this function's caller
    is actually responsible for. Catches Exception, not just
    TrackingManifestError: pyarrow's own import (wrapped as
    TrackingManifestError by tracking_manifest._pyarrow) is not the only
    thing that can fail here -- pa.table(...)/parquet.write_table(...) and
    the S3 upload itself can each raise their own unwrapped exception types
    (a pyarrow runtime error, a botocore error, ...), none of which this
    function's caller is responsible for handling either. Deliberately
    Exception, not BaseException: this must never swallow
    KeyboardInterrupt/SystemExit.
    """
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    if not bucket_name:
        return
    # Last occurrence wins so a just-discovered record replaces an older
    # master copy if the caller supplied both.
    current = {video.video_id: video for video in videos}
    try:
        publish_tracking_manifest(
            list(current.values()),
            S3TrackingManifestStore(bucket_name),
            # F37: this listing can be minutes old; starts are re-read from Video Master as the shards are written.
            **({} if _current_starts is None else {"current_starts": _current_starts}),
        )
    except Exception as exc:
        print(f"Warning: failed to publish tracking manifest ({type(exc).__name__}): {exc}")


def _discover_creator(
    youtube: Resource, creator: Creator, known_ids: set[str], *, discovered_at: str
) -> tuple[list[str], list[Video]]:
    """Run Initial or Incremental Discovery for one creator.

    Does not touch Video Master directly — the caller collects results
    across all creators and writes them once at the end of the run.
    `discovered_at` (this run's own timestamp) is stamped onto every newly
    found video — see Video.discovered_at for why this is distinct from
    `published_at`.
    """
    playlist_id = get_uploads_playlist_id(youtube, creator.youtube_channel_id)

    if known_ids:
        discovered = discover_new_videos(youtube, playlist_id, known_ids)
    else:
        discovered = discover_all_videos(youtube, playlist_id)

    # Shorts are decided from the channel's own Shorts shelf, never from duration or a title hashtag. Only looked up when
    # something new was discovered; a lookup failure propagates so this creator's new videos are simply discovered on
    # the next run instead of being filed as ordinary uploads for good. The WHOLE shelf is read, not stopped at the first
    # known video: the shelf's order need not match the uploads playlist, so a known Short listed above a new one must not
    # hide it (a Short missed here would be filed as an ordinary upload for good). It runs only for a creator with new
    # videos, so the extra pages are a few quota units on the occasional run.
    short_ids: set[str] = set()
    shorts_playlist_id = get_shorts_playlist_id(creator.youtube_channel_id) if discovered else None
    if shorts_playlist_id:
        short_ids = discover_short_video_ids(youtube, shorts_playlist_id)

    videos = [
        Video(
            video_id=item["videoId"],
            creator_id=creator.creator_id,
            title=item["title"],
            published_at=item["publishedAt"],
            thumbnail_url=item.get("thumbnailUrl"),
            discovered_at=discovered_at,
            topic=classify_video_topic(item["title"]),
            content_type="short" if item["videoId"] in short_ids else None,
        )
        for item in discovered
    ]
    return [video.video_id for video in videos], videos


if __name__ == "__main__":
    sys.exit(main())

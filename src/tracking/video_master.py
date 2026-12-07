"""Video Master: the Tracking Universe of videos known for each creator."""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol

from stores.json_store import DATA_DIR, JsonStoreError, load_json_list, write_json_list
from tracking.video_topics import TOPIC_IDS

# DATA_DIR defaults to this package's own directory locally, but is overridden
# to /tmp on Lambda, where the deployment package itself is read-only (see
# Roadmap 2.2 "Known Constraint").
DEFAULT_VIDEO_MASTER_PATH = DATA_DIR / "video_master.json"


class VideoMasterError(JsonStoreError):
    """Raised when the Video Master JSON store is malformed or unwritable."""


VALID_ACTIVITY_STATES = {"Unknown", "Hot", "Warm", "Cold"}

# "live" = an archived livestream (YouTube liveStreamingDetails was present on
# the videos.list item that observed it -- collection.youtube_client's own
# signal, never inferred from title/topic/duration). "upload" = a plain
# video. Orthogonal to `topic` (game/genre) -- a video can be
# content_type="live", topic="chatting" at the same time.
# "short" = a YouTube Short: a video that sits on the channel's own Shorts shelf (the Shorts playlist), decided by
# that membership at discovery time, never by duration or a "#shorts" title. YouTube's Data API has no Shorts flag
# and `liveStreamingDetails` is absent for a Short exactly as for any upload, so a statistics observation can only
# ever report "upload" for one -- which is why "short" is sticky (see collection.history_worker: an "upload"
# observation never downgrades a "short"). Home's 最新影片 asks for contentType=upload, so Shorts fall out of it by
# the same strict contentType equality that already separates uploads from livestreams; Shorts are a future shelf.
CONTENT_TYPE_SHORT = "short"
VALID_CONTENT_TYPES = {"live", "upload", CONTENT_TYPE_SHORT}

# Lifecycle stage for a content_type="live" video, from the SAME
# liveStreamingDetails object content_type itself was derived from --
# actualEndTime present => "completed" (YouTube never sets this until the
# broadcast is over); actualStartTime present without actualEndTime =>
# "live"; neither present => "upcoming" (scheduled, not yet started). None
# for a content_type="upload" video, where this dimension doesn't apply.
# Never overloads `content_type` itself: "live" alone cannot tell a still-
# upcoming/currently-live video apart from a completed archive, which is
# exactly what Home's own archive-only list must exclude.
VALID_LIVE_STATUSES = {"upcoming", "live", "completed"}


def is_classification_incomplete(content_type: str | None, live_status: str | None) -> bool:
    """Whether a record still needs a YouTube observation to finish its contentType/liveStatus classification.

    - no contentType: never observed (including a stray liveStatus without one, which is not trustworthy alone);
    - contentType "live" but no liveStatus: a livestream whose lifecycle is unknown.
    A classified upload has liveStatus None BY DESIGN (liveStatus only exists for livestreams), so contentType
    "upload" with liveStatus None is COMPLETE: treating it as incomplete would re-observe every upload forever.

    The single definition shared by the history worker's catch-up selection, the one-time classification
    backfill and (as a DynamoDB condition) stores.dynamodb_store.set_video_classification.
    """
    return content_type is None or (content_type == "live" and live_status is None)


@dataclass(frozen=True)
class Video:
    """A single tracked video's discovery metadata plus its Adaptive Tracking
    Frequency scheduler state (Roadmap 1.5/2.3)."""

    video_id: str
    creator_id: str
    title: str
    published_at: str
    # The canonical thumbnail URL from the same discovery-time playlistItems.list
    # response that already provides `title`/`published_at` (part="snippet" —
    # snippet.thumbnails is already present in that same paid response, just
    # not previously parsed). None for a record written before this field
    # existed, or for the rare discovered item whose snippet carried no usable
    # thumbnail variant at all (see tracking.video_discovery._select_thumbnail_url).
    thumbnail_url: str | None = None
    # Every newly discovered video bootstraps as "Unknown" regardless of
    # age/views; see tracking_schedule.classify_after_observation for how it
    # evolves after each statistics snapshot.
    activity_state: str = "Unknown"
    last_checked_at: str | None = None
    last_view_count: int | None = None
    snapshot_count: int = 0
    quiet_streak: int = 0
    last_classification_reason: str | None = None
    # The percent-of-views-per-day and absolute-views-per-day growth measured
    # for the observation that produced last_classification_reason — the
    # velocity the Hot/Warm/Cold decision was actually made on (Roadmap 1.5),
    # so it can be audited or used to retune thresholds without recomputing
    # it from raw snapshot history. None only when last_classification_reason
    # is "bootstrap_first_snapshot" (no prior observation to measure against).
    last_percent_growth_per_day: float | None = None
    last_avg_views_per_day: float | None = None
    # When this project's own collector first discovered/started tracking
    # this video — distinct from `published_at` (when it went up on
    # YouTube), which can predate onboarding by years for a channel's back
    # catalog picked up by Initial Discovery. None for a record written
    # before this field existed; read_api.py falls back to the global
    # COLLECTION_START_DATE in that case (Roadmap 3.4's documented
    # simplification for pre-existing records).
    discovered_at: str | None = None
    # One primary topic id (video_topics.TOPICS). None for a record written
    # before this field existed; only discovery and the topic backfill set it.
    topic: str | None = None
    # "live" (archived livestream), "upload" (plain video) or "short" (a YouTube Short, see VALID_CONTENT_TYPES), from
    # YouTube liveStreamingDetails presence on the collection-time videos.list
    # observation (see collection.youtube_client.get_video_statistics). None
    # for a record whose most recent observation predates this field, or
    # that has never been observed via the statistics collection path yet
    # (e.g. freshly discovered, not yet due for its first snapshot).
    content_type: str | None = None
    # "upcoming"/"live"/"completed" for a content_type="live" video, None
    # otherwise (an "upload", or a "live" video whose lifecycle hasn't been
    # observed since this field existed). See VALID_LIVE_STATUSES above.
    live_status: str | None = None
    # F37: the livestream's real start (YouTube liveStreamingDetails.actualStartTime, ISO 8601 with offset) for a content_type="live" video
    # that has started. Written once and never overwritten (a stream starts once); None for uploads/Shorts/Premieres, for an upcoming stream
    # and for a record not observed since this field existed -- never defaulted to published_at.
    actual_start_at: str | None = None
    # F37: the id of the backfill run whose own write stored actual_start_at (None when anything else stored it). It is what lets the rollback prove
    # which values the backfill wrote, so every writer that replaces a whole item must carry it along with the start.
    actual_start_backfill_run: str | None = None


class VideoMasterStore(Protocol):
    """Authoritative Video Master boundary a collection worker needs for post-observation
    scheduler-state write-back (Roadmap 1.5).

    Deliberately narrow — just the two operations classify-and-persist needs
    (read one video's current authoritative state, then write updated rows
    back) — so any backend satisfying this shape can be passed in, the same
    way `dynamodb_store` (its `get_video`/`upsert_videos` module-level
    functions already match this exact signature) is passed directly as a
    module object by history_worker_handler.lambda_handler, with no adapter
    class needed.

    `get_videos` (AWS Cost Recovery, third pass, Scope H) is an *optional*
    extension, not part of this Protocol's required shape -- duck-typed via
    `getattr(store, "get_videos", None)` at the one call site that uses it
    (collection.history_worker._carry_forward_non_due_rows), so an existing
    caller/test double implementing only the two methods above keeps working
    unchanged. A store that does provide it (dynamodb_store.get_videos) lets
    that call site batch every video-master fallback lookup into one bounded
    BatchGetItem call instead of one GetItem per video.
    """

    def get_video(self, video_id: str) -> Video | None:
        """Return one video's current authoritative record, or None if not found."""

    def upsert_videos(self, videos: list[Video]) -> None:
        """Insert or update videos into the Video Master store."""


def load_videos(path: Path = DEFAULT_VIDEO_MASTER_PATH) -> list[Video]:
    """Load every video currently in the Tracking Universe."""
    raw_videos = load_json_list(path, store_name="Video Master", error_class=VideoMasterError)
    return [_parse_video(raw) for raw in raw_videos]


def get_videos_by_creator(creator_id: str, path: Path = DEFAULT_VIDEO_MASTER_PATH) -> list[Video]:
    """Return every video for one creator — the local-JSON counterpart to dynamodb_store's GSI-backed query."""
    return [video for video in load_videos(path) if video.creator_id == creator_id]


def load_video_ids_for_creator(
    creator_id: str, path: Path = DEFAULT_VIDEO_MASTER_PATH, *, videos: list[Video] | None = None
) -> set[str]:
    """Return the set of video IDs already known for one creator.

    Pass an already-loaded `videos` list to avoid re-reading the store from
    disk when the caller is processing many creators in one run.
    """
    if videos is None:
        videos = load_videos(path)
    return {video.video_id for video in videos if video.creator_id == creator_id}


def is_known_non_livestream(content_type: str | None) -> bool:
    """Whether a stored contentType says the video is NOT a livestream: an ordinary upload (which includes a Premiere that is
    fundamentally an uploaded video, see collection.youtube_client.is_completed_premiere) or a Short.

    THE single decision every livestream surface shares (GET /live-streams, GET /recent-streams, hence the dispatcher's stream
    schedule and Home's 最新直播): only a POSITIVE "upload"/"short" classification excludes a stream. An unclassified video
    (None) or a "live" one is kept, so a missing classification can never hide a real livestream.
    """
    return content_type in ("upload", CONTENT_TYPE_SHORT)


def get_videos(video_ids: list[str], path: Path = DEFAULT_VIDEO_MASTER_PATH) -> dict[str, Video]:
    """Return the Video Master records for exactly these ids (only the ones that exist), keyed by video_id.

    The local-JSON counterpart to stores.dynamodb_store.get_videos' BatchGetItem: the file is read once for the whole batch.
    """
    wanted = set(video_ids)
    return {video.video_id: video for video in load_videos(path) if video.video_id in wanted}


def get_video(video_id: str, path: Path = DEFAULT_VIDEO_MASTER_PATH, *, videos: list[Video] | None = None) -> Video | None:
    """Return one video by ID, or None if it isn't in the Tracking Universe.

    Pass an already-loaded `videos` list to avoid re-reading the store from
    disk when the caller already has it (mirrors load_video_ids_for_creator).
    """
    if videos is None:
        videos = load_videos(path)
    for video in videos:
        if video.video_id == video_id:
            return video
    return None


def upsert_videos(new_videos: list[Video], path: Path = DEFAULT_VIDEO_MASTER_PATH) -> None:
    """Insert or update videos into the Video Master file without creating duplicates."""
    existing = {video.video_id: video for video in load_videos(path)}
    for video in new_videos:
        existing[video.video_id] = video

    payload = [_to_raw(video) for video in existing.values()]
    write_json_list(path, payload, store_name="Video Master", error_class=VideoMasterError)


def insert_videos_if_absent(new_videos: list[Video], path: Path = DEFAULT_VIDEO_MASTER_PATH) -> list[Video]:
    """Insert only the videos not already in the Video Master file; return the stored records of those that were already there (never replaces one)."""
    existing = {video.video_id: video for video in load_videos(path)}
    already_stored = [existing[video.video_id] for video in new_videos if video.video_id in existing]
    fresh = [video for video in new_videos if video.video_id not in existing]
    if fresh:
        for video in fresh:
            existing[video.video_id] = video
        write_json_list(path, [_to_raw(video) for video in existing.values()], store_name="Video Master", error_class=VideoMasterError)
    return already_stored


def _parse_video(raw: dict) -> Video:
    """Convert a raw Video Master JSON record into a Video instance.

    activityState/lastCheckedAt/lastViewCount/snapshotCount/quietStreak/
    lastClassificationReason/lastPercentGrowthPerDay/lastAvgViewsPerDay/
    discoveredAt are all optional with bootstrap-equivalent defaults, so
    records written before Roadmap 1.5's scheduler-state fields (or before
    discoveredAt) existed still parse — as if never yet classified.
    """
    try:
        video_id = _require_str(raw, "videoId")

        activity_state = raw.get("activityState", "Unknown")
        if activity_state not in VALID_ACTIVITY_STATES:
            raise VideoMasterError(f"Video {video_id!r} has invalid 'activityState': {activity_state!r}")

        return Video(
            video_id=video_id,
            creator_id=_require_str(raw, "creatorId"),
            title=_require_str(raw, "title"),
            published_at=_require_str(raw, "publishedAt"),
            thumbnail_url=_optional_str(raw, "thumbnailUrl", video_id),
            activity_state=activity_state,
            last_checked_at=_optional_str(raw, "lastCheckedAt", video_id),
            last_view_count=_optional_int(raw, "lastViewCount", video_id),
            snapshot_count=_int_with_default(raw, "snapshotCount", 0, video_id),
            quiet_streak=_int_with_default(raw, "quietStreak", 0, video_id),
            last_classification_reason=_optional_str(raw, "lastClassificationReason", video_id),
            last_percent_growth_per_day=_optional_float(raw, "lastPercentGrowthPerDay", video_id),
            last_avg_views_per_day=_optional_float(raw, "lastAvgViewsPerDay", video_id),
            discovered_at=_optional_iso_datetime_str(raw, "discoveredAt", video_id),
            topic=_optional_topic(raw, video_id),
            content_type=_optional_content_type(raw, video_id),
            live_status=_optional_live_status(raw, video_id),
            actual_start_at=_optional_iso_datetime_str(raw, "actualStartAt", video_id),
            actual_start_backfill_run=_optional_str(raw, ACTUAL_START_BACKFILL_RUN_ATTR, video_id),
        )
    except (KeyError, TypeError) as exc:
        raise VideoMasterError(f"Malformed Video Master record, missing/invalid field: {exc}") from exc


def _require_str(raw: dict, field: str) -> str:
    """Return raw[field] as a non-empty string, or raise VideoMasterError."""
    value = raw.get(field)
    if not isinstance(value, str) or not value:
        raise VideoMasterError(f"Video Master record has invalid {field!r}: {value!r}")
    return value


def _optional_str(raw: dict, field: str, video_id: str) -> str | None:
    """Return raw[field] as a string if present and non-null, else None."""
    value = raw.get(field)
    if value is None:
        return None
    if not isinstance(value, str):
        raise VideoMasterError(f"Video {video_id!r} has non-string {field!r}: {value!r}")
    return value


def _optional_topic(raw: dict, video_id: str) -> str | None:
    """Return raw["topic"] as a known topic id, or None when absent."""
    return _validated_topic(raw.get("topic"), video_id)


def _validated_topic(value: object, video_id: str) -> str | None:
    """Return value if it is None or a known topic id; a bad id is rejected on write as well as read.

    A record with an unknown topic makes every later Video Master load raise, so it must never be persisted.
    """
    if value is None:
        return None
    if not isinstance(value, str) or value not in TOPIC_IDS:
        raise VideoMasterError(f"Video {video_id!r} has invalid 'topic': {value!r}")
    return value


def _optional_content_type(raw: dict, video_id: str) -> str | None:
    """Return raw["contentType"] as a known content-type id, or None when absent."""
    return _validated_content_type(raw.get("contentType"), video_id)


def _validated_content_type(value: object, video_id: str) -> str | None:
    """Return value if it is None or a known content-type id; a bad value is rejected on write as well as read."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_CONTENT_TYPES:
        raise VideoMasterError(f"Video {video_id!r} has invalid 'contentType': {value!r}")
    return value


def _optional_live_status(raw: dict, video_id: str) -> str | None:
    """Return raw["liveStatus"] as a known live-status id, or None when absent."""
    return _validated_live_status(raw.get("liveStatus"), video_id)


def _validated_live_status(value: object, video_id: str) -> str | None:
    """Return value if it is None or a known live-status id; a bad value is rejected on write as well as read."""
    if value is None:
        return None
    if not isinstance(value, str) or value not in VALID_LIVE_STATUSES:
        raise VideoMasterError(f"Video {video_id!r} has invalid 'liveStatus': {value!r}")
    return value


# F37 writer switch. Storing a NEW actualStartAt is off unless this variable is exactly "true" in the function's environment. Keeping an already stored
# start (reading and writing it back unchanged) is never switched off.
ACTUAL_START_WRITES_ENV = "YOBI_ACTUAL_START_WRITES"


def actual_start_writes_enabled() -> bool:
    """Whether this function may store new livestream starts (F37): only when the switch is exactly "true"; read on every call."""
    return os.environ.get(ACTUAL_START_WRITES_ENV) == "true"


# F37: the Video Master attribute naming the backfill run that stored an actualStartAt (see Video.actual_start_backfill_run).
ACTUAL_START_BACKFILL_RUN_ATTR = "actualStartBackfillRun"


def normalize_actual_start(value: object) -> str | None:
    """A YouTube actualStartTime as the one stored shape: the same instant as an ISO 8601 UTC string ("+00:00" for YouTube's "Z"), or None when absent, malformed or impossible to convert.

    The instant is kept exactly (second precision); an input carrying another offset is converted to UTC, never shifted. It is only ever converted to JST at presentation
    time. Never derived from scheduledStartTime or publishedAt, and a value without an offset is rejected (its instant would be a guess).
    """
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).isoformat() if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError):  # OverflowError: a year-1 or year-9999 value whose UTC form does not exist
        return None


def _optional_iso_datetime_str(raw: dict, field: str, video_id: str) -> str | None:
    """Return raw[field] as a string if present and non-null, requiring it
    parse as an ISO 8601 datetime, else None.

    read_api.py calls datetime.fromisoformat(video.discovered_at) directly
    (Roadmap 3.4's per-video earliest_available_date) — validating the
    format here, at load time, means a malformed persisted value surfaces
    as a clear VideoMasterError instead of crashing a later, unrelated
    growth/trending request.
    """
    value = _optional_str(raw, field, video_id)
    if value is None:
        return None
    try:
        datetime.fromisoformat(value)
    except ValueError:
        raise VideoMasterError(f"Video {video_id!r} has invalid {field!r}: {value!r}") from None
    return value


def _optional_int(raw: dict, field: str, video_id: str) -> int | None:
    """Return raw[field] as an int if present and non-null, else None."""
    value = raw.get(field)
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise VideoMasterError(f"Video {video_id!r} has non-integer {field!r}: {value!r}")
    return value


def _int_with_default(raw: dict, field: str, default: int, video_id: str) -> int:
    """Return raw[field] as an int, or `default` if the key is absent."""
    value = raw.get(field, default)
    if not isinstance(value, int) or isinstance(value, bool):
        raise VideoMasterError(f"Video {video_id!r} has non-integer {field!r}: {value!r}")
    return value


def _optional_float(raw: dict, field: str, video_id: str) -> float | None:
    """Return raw[field] as a float if present and non-null, else None.

    A whole-number measurement round-trips through JSON without a decimal
    point (e.g. 1000 rather than 1000.0), so a bare int is accepted too —
    just not a bool, which is technically an int subclass in Python. NaN/
    +-Infinity are rejected too: standard JSON has no token for them, so
    json.dump would silently emit non-conformant output (`NaN`/`Infinity`)
    when this value is later written back out via _to_raw.
    """
    value = raw.get(field)
    if value is None:
        return None
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        raise VideoMasterError(f"Video {video_id!r} has non-numeric {field!r}: {value!r}")
    if not math.isfinite(value):
        raise VideoMasterError(f"Video {video_id!r} has non-finite {field!r}: {value!r}")
    return float(value)


def _to_raw(video: Video) -> dict:
    """Convert a Video instance into its JSON-serializable form.

    `topic`/`contentType`/`liveStatus` are each omitted while unset so a
    record without one keeps its pre-existing shape (and DynamoDB never
    stores a NULL attribute for any of them).
    """
    raw = {
        "videoId": video.video_id,
        "creatorId": video.creator_id,
        "title": video.title,
        "publishedAt": video.published_at,
        "thumbnailUrl": video.thumbnail_url,
        "activityState": video.activity_state,
        "lastCheckedAt": video.last_checked_at,
        "lastViewCount": video.last_view_count,
        "snapshotCount": video.snapshot_count,
        "quietStreak": video.quiet_streak,
        "lastClassificationReason": video.last_classification_reason,
        "lastPercentGrowthPerDay": video.last_percent_growth_per_day,
        "lastAvgViewsPerDay": video.last_avg_views_per_day,
        "discoveredAt": video.discovered_at,
    }
    topic = _validated_topic(video.topic, video.video_id)
    if topic is not None:
        raw["topic"] = topic
    content_type = _validated_content_type(video.content_type, video.video_id)
    if content_type is not None:
        raw["contentType"] = content_type
    live_status = _validated_live_status(video.live_status, video.video_id)
    if live_status is not None:
        raw["liveStatus"] = live_status
    if video.actual_start_at is not None:
        raw["actualStartAt"] = video.actual_start_at
    if video.actual_start_backfill_run is not None:
        raw[ACTUAL_START_BACKFILL_RUN_ATTR] = video.actual_start_backfill_run
    return raw

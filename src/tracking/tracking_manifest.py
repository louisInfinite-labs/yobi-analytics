"""Compact, sharded tracking catalog consumed by daily collection workers."""

from __future__ import annotations

import io
import os
import uuid
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Callable, Protocol

from botocore.exceptions import ClientError

from analytics.history_ranking import UNKNOWN_DISCOVERED_DATE
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video
from tracking.video_master import VALID_ACTIVITY_STATES, VALID_CONTENT_TYPES, VALID_LIVE_STATUSES
from tracking.video_topics import accepts_stored_topic

MANIFEST_PREFIX = "catalog/current"
# Parquet schema metadata key holding a value unique to one serialization (see serialize_manifest). Readers ignore it.
_WRITE_ID_KEY = b"yobiWriteId"

# S3 refuses a conditional write that lost a race with 412 PreconditionFailed, or with 409 ConditionalRequestConflict while another request on the
# same key is still in flight. Both mean "read the object again, then decide" -- never "write the same payload again".
S3_CONDITIONAL_WRITE_CONFLICT_CODES = frozenset({"PreconditionFailed", "412", "ConditionalRequestConflict", "409"})


class TrackingManifestError(RuntimeError):
    """Raised when a tracking manifest cannot be read, written, or validated."""


class ManifestConflictError(TrackingManifestError):
    """Raised when an optimistic-concurrency shard write's precondition failed --
    another writer created or modified this shard between this call's own read
    and write. Always retryable: the caller should re-read the shard's current
    state (read_shard_for_patch) and re-apply its own patch, not treat this as
    a permanent failure. See patch_shard for the bounded-retry loop built on
    top of this."""


@dataclass(frozen=True)
class ManifestEntry:
    """The minimal catalog data a collection worker needs.

    `discovered_at` (ISO 8601, mirrors Video.discovered_at) is optional and
    nullable by design — it's read from an *older* manifest object written
    before this field existed the same way a newer one is (see
    deserialize_manifest), so its absence must never be treated as "this
    video is new"; see discovered_dates_by_video's own UNKNOWN_DISCOVERED_DATE
    fallback for the one place that distinction actually gets made.

    `published_at`/`activity_state` (Roadmap 1.5 tier scheduler inputs, mirror
    Video.published_at/Video.activity_state) follow the exact same optional/
    nullable precedent as `discovered_at` above, for the exact same reason: a
    manifest object written before this pair of fields existed still
    deserializes, with both read as None. None here means "this manifest
    object predates the field, no data available" — it must never be
    defaulted to a real business value (e.g. treating a missing
    activity_state as "Unknown", which is itself a real classification
    meaning "observed but not yet enough evidence"; or treating a missing
    published_at as `discovered_at`, a different concept entirely). Callers
    needing tier-scheduler data from an entry with either field None should
    fall back to on-demand behavior (e.g. tracking_schedule.is_due_today's
    own "can't tell, so check it today" handling for an unrecognized/
    unparsable value), not invent a guessed classification here.

    `topic` (AWS Cost Recovery second pass, mirrors Video.topic) follows the
    identical optional/nullable precedent, for the identical reason: a
    manifest object written before this field existed, or a video whose
    discovery-time classification/one-time backfill hasn't landed yet, reads
    as None. Unlike `published_at`/`activity_state`, a caller with a None (or
    otherwise unrecognized) topic here has no title available to reclassify
    from at this layer — history_worker._resolve_manifest_topics falls back
    to video_topics.OTHER_TOPIC directly, the same "nothing matched" bucket
    classify_video_topic itself returns for an unclassifiable title, never a
    fabricated guess.
    """

    video_id: str
    creator_id: str
    active: bool = True
    discovered_at: str | None = None
    published_at: str | None = None
    activity_state: str | None = None
    topic: str | None = None
    # `title`/`thumbnail_url` (video-ranking metadata propagation) mirror
    # Video.title/Video.thumbnail_url, following the identical optional/
    # nullable precedent as discovered_at/published_at/activity_state above:
    # a manifest object written before this pair of fields existed still
    # deserializes, with both read as None -- never a reason to re-derive
    # either from a separate lookup at this layer.
    title: str | None = None
    thumbnail_url: str | None = None
    # `content_type` (mirrors Video.content_type: "live"/"upload" from
    # liveStreamingDetails presence) follows the identical optional/nullable
    # precedent as `topic` above -- a manifest object written before this
    # field existed, or a video whose statistics collection hasn't yet
    # observed liveStreamingDetails, reads as None. Unlike `topic`, there is
    # no title-based reclassification fallback at any layer for this field --
    # None here only ever means "not yet known", never "upload" by default.
    content_type: str | None = None
    # `live_status` (mirrors Video.live_status: "upcoming"/"live"/"completed",
    # only meaningful when content_type=="live") follows the identical
    # optional/nullable precedent -- None means "not applicable (an upload)
    # or not yet known", never a guessed lifecycle stage.
    live_status: str | None = None
    # F37: mirrors Video.actual_start_at (a started livestream's real start). Same optional/nullable precedent: a manifest object written
    # before this field existed reads None, meaning "not known yet", never a guess from published_at.
    actual_start_at: str | None = None
    # F37: mirrors Video.actual_start_backfill_run, the proof that this copy came from that backfill run's own write. None for every other copy (an
    # observation a writer saved, or one mirrored by code that predates this field): the rollback never removes such a copy.
    actual_start_backfill_run: str | None = None


class TrackingManifestStore(Protocol):
    """Storage boundary between discovery and daily collection."""

    def write_shard(self, shard: int, entries: list[ManifestEntry]) -> str:
        """Idempotently replace one current-catalog shard."""

    def read_shard(self, shard: int) -> list[ManifestEntry]:
        """Read one current-catalog shard; a missing shard is an error."""

    def read_shard_for_patch(self, shard: int) -> tuple[list[ManifestEntry], str | None]:
        """Read one shard plus an opaque version token for write_shard_if_version,
        or ([], None) if the shard does not exist yet at all (distinct from an
        existing shard with zero entries, which returns its own real version).
        Pair with write_shard_if_version -- see patch_shard for the full
        bounded-retry read-modify-write loop built on top of both."""

    def write_shard_if_version(self, shard: int, entries: list[ManifestEntry], *, version: str | None) -> str:
        """Idempotently replace one shard, but only if it is still exactly at
        `version` (None meaning "must not exist yet"). Raises
        ManifestConflictError -- never silently overwrites -- if another writer
        already created or changed this shard since `version` was read."""

    def read_shard_version(self, shard: int) -> str | None:
        """The shard's current version token without reading its content (so a
        corrupt shard can still be replaced), or None if it does not exist."""


def manifest_key(shard: int) -> str:
    _validate_shard(shard)
    return f"{MANIFEST_PREFIX}/shard={shard:02d}.parquet"


def partition_manifest(entries: list[ManifestEntry]) -> dict[int, list[ManifestEntry]]:
    """Partition the catalog into all deterministic shards."""
    partitions = {shard: [] for shard in range(HISTORY_SHARD_COUNT)}
    for entry in entries:
        _validate_entry(entry)
        partitions[shard_for_video(entry.video_id)].append(entry)
    for shard_entries in partitions.values():
        shard_entries.sort(key=lambda entry: entry.video_id)
    return partitions


def serialize_manifest(entries: list[ManifestEntry]) -> bytes:
    """Parquet bytes for one shard, different on every call.

    The store's version token is derived from the content, so two writes of the same entries would otherwise share one version and a writer that read
    before the second could not be told apart. Every write must move the version: the F37 rollback relies on its own write rejecting every writer
    that read the shard before it, whether or not any entry changed.
    """
    pa, parquet = _pyarrow()
    for entry in entries:
        _validate_entry(entry)
    table = pa.table(
        {
            "videoId": pa.array([entry.video_id for entry in entries], type=pa.string()),
            "creatorId": pa.array([entry.creator_id for entry in entries], type=pa.string()),
            "active": pa.array([entry.active for entry in entries], type=pa.bool_()),
            "discoveredAt": pa.array([entry.discovered_at for entry in entries], type=pa.string()),
            "publishedAt": pa.array([entry.published_at for entry in entries], type=pa.string()),
            "activityState": pa.array([entry.activity_state for entry in entries], type=pa.string()),
            "topic": pa.array([entry.topic for entry in entries], type=pa.string()),
            "title": pa.array([entry.title for entry in entries], type=pa.string()),
            "thumbnailUrl": pa.array([entry.thumbnail_url for entry in entries], type=pa.string()),
            "contentType": pa.array([entry.content_type for entry in entries], type=pa.string()),
            "liveStatus": pa.array([entry.live_status for entry in entries], type=pa.string()),
            "actualStartAt": pa.array([entry.actual_start_at for entry in entries], type=pa.string()),
            "actualStartBackfillRun": pa.array([entry.actual_start_backfill_run for entry in entries], type=pa.string()),
        }
    )
    table = table.replace_schema_metadata({_WRITE_ID_KEY: uuid.uuid4().hex.encode("ascii")})
    output = io.BytesIO()
    parquet.write_table(table, output, compression="snappy")
    return output.getvalue()


def deserialize_manifest(payload: bytes) -> list[ManifestEntry]:
    """Deserialize Parquet bytes into entries, validated the same way a write would be.

    Cost/abuse containment (Roadmap 5.3): validation previously only ran at
    write time (serialize_manifest's own _validate_entry calls) — a
    corrupted or hand-edited manifest object could still round-trip back
    into an entry with an empty required field, or the same video_id
    appearing twice in one shard, silently reaching collect_history_shard's
    YouTube fetch. Both are now rejected here, at the moment untrusted
    bytes become domain objects, rather than downstream.

    Backward compatible with a manifest object written before discoveredAt
    existed: `.get("discoveredAt")` (not `["discoveredAt"]`) so a row from a
    Parquet file with no such column at all still deserializes instead of
    raising KeyError — its ManifestEntry.discovered_at is just None, the
    same "unknown, never assumed new" value discovered_dates_by_video
    already falls back to for that case. `publishedAt`/`activityState` use
    the identical `.get(...)` pattern for the identical reason: a manifest
    object written before this task extended the schema still deserializes,
    with both fields read as None rather than KeyError or a guessed value.
    """
    _, parquet = _pyarrow()
    try:
        raw_entries = parquet.read_table(io.BytesIO(payload)).to_pylist()
        entries = [
            ManifestEntry(
                video_id=entry["videoId"],
                creator_id=entry["creatorId"],
                active=entry["active"],
                discovered_at=entry.get("discoveredAt"),
                published_at=entry.get("publishedAt"),
                activity_state=entry.get("activityState"),
                topic=entry.get("topic"),
                title=entry.get("title"),
                thumbnail_url=entry.get("thumbnailUrl"),
                content_type=entry.get("contentType"),
                live_status=entry.get("liveStatus"),
                actual_start_at=entry.get("actualStartAt"),
                actual_start_backfill_run=entry.get("actualStartBackfillRun"),
            )
            for entry in raw_entries
        ]
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise TrackingManifestError(f"Invalid tracking-manifest Parquet payload: {exc}") from exc
    for entry in entries:
        _validate_entry(entry)
    _reject_duplicate_video_ids(entries)
    return entries


def discovered_dates_by_video(entries: list[ManifestEntry]) -> dict[str, date]:
    """Each entry's own discovered_at, parsed to a date, for the new-video
    ranking baseline rule (history_ranking.py's _period_value).

    Falls back to history_ranking.UNKNOWN_DISCOVERED_DATE (date.min) for any
    entry with no discovered_at (an old manifest written before this field
    existed, or a legacy record) — not COLLECTION_START_DATE, which isn't
    guaranteed to be <= every anchor date this pipeline's own first 30 days
    of operation can compute (see UNKNOWN_DISCOVERED_DATE's own comment).
    This is deliberately conservative: never read as "unknown, so treat as
    a brand-new video" — a missing anchor for such a video always keeps
    being treated as a real gap, not a fabricated new-video baseline,
    exactly matching this field's pre-existing (i.e. absent) behavior.
    """
    return {
        entry.video_id: (
            datetime.fromisoformat(entry.discovered_at).date()
            if entry.discovered_at is not None
            else UNKNOWN_DISCOVERED_DATE
        )
        for entry in entries
    }


class S3TrackingManifestStore:
    """S3-backed current catalog using the same stable shards as history."""

    def __init__(self, bucket_name: str, *, s3_client=None) -> None:
        if not bucket_name:
            raise ValueError("bucket_name must not be empty")
        if s3_client is None:
            import boto3

            s3_client = boto3.client("s3")
        self.bucket_name = bucket_name
        self.s3_client = s3_client

    @classmethod
    def from_environment(cls, *, s3_client=None) -> "S3TrackingManifestStore":
        bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
        if not bucket_name:
            raise TrackingManifestError("YOBI_HISTORY_BUCKET is not configured")
        return cls(bucket_name, s3_client=s3_client)

    def write_shard(self, shard: int, entries: list[ManifestEntry]) -> str:
        key = manifest_key(shard)
        wrong_shard = [entry.video_id for entry in entries if shard_for_video(entry.video_id) != shard]
        if wrong_shard:
            raise TrackingManifestError(
                f"Entries do not belong to shard {shard:02d}: {sorted(wrong_shard)}"
            )
        try:
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=key,
                Body=serialize_manifest(sorted(entries, key=lambda entry: entry.video_id)),
                ContentType="application/vnd.apache.parquet",
            )
        except ClientError as exc:
            raise TrackingManifestError(f"Failed to write s3://{self.bucket_name}/{key}: {exc}") from exc
        return key

    def read_shard(self, shard: int) -> list[ManifestEntry]:
        key = manifest_key(shard)
        try:
            body = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)["Body"].read()
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                raise TrackingManifestError(
                    f"Tracking manifest shard does not exist: s3://{self.bucket_name}/{key}"
                ) from exc
            raise TrackingManifestError(f"Failed to read s3://{self.bucket_name}/{key}: {exc}") from exc
        return deserialize_manifest(body)

    def read_shard_for_patch(self, shard: int) -> tuple[list[ManifestEntry], str | None]:
        key = manifest_key(shard)
        try:
            response = self.s3_client.get_object(Bucket=self.bucket_name, Key=key)
            body = response["Body"].read()
            version = response["ETag"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                return [], None
            raise TrackingManifestError(f"Failed to read s3://{self.bucket_name}/{key}: {exc}") from exc
        return deserialize_manifest(body), version

    def read_shard_version(self, shard: int) -> str | None:
        key = manifest_key(shard)
        try:
            return self.s3_client.head_object(Bucket=self.bucket_name, Key=key)["ETag"]
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
                return None
            raise TrackingManifestError(f"Failed to read s3://{self.bucket_name}/{key}: {exc}") from exc

    def write_shard_if_version(self, shard: int, entries: list[ManifestEntry], *, version: str | None) -> str:
        key = manifest_key(shard)
        wrong_shard = [entry.video_id for entry in entries if shard_for_video(entry.video_id) != shard]
        if wrong_shard:
            raise TrackingManifestError(
                f"Entries do not belong to shard {shard:02d}: {sorted(wrong_shard)}"
            )
        # S3 conditional writes (If-Match/If-None-Match), not a DynamoDB
        # conditional-claim table or a new Lambda -- AWS Cost Recovery
        # (third pass): this is what lets two independent daily writers
        # (discovery adding new videos, history_worker patching activity_state)
        # safely read-modify-write the same shard object without a lost
        # update, using an S3 feature already available (no new
        # infrastructure), rather than a full-catalog rebuild by a single
        # daily owner.
        condition = {"IfNoneMatch": "*"} if version is None else {"IfMatch": version}
        try:
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=key,
                Body=serialize_manifest(sorted(entries, key=lambda entry: entry.video_id)),
                ContentType="application/vnd.apache.parquet",
                **condition,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") in S3_CONDITIONAL_WRITE_CONFLICT_CODES:
                raise ManifestConflictError(
                    f"Shard {shard:02d} was modified concurrently (expected version {version!r})"
                ) from exc
            raise TrackingManifestError(f"Failed to write s3://{self.bucket_name}/{key}: {exc}") from exc
        return key


# Bounded the same way dynamodb_store.get_video_topics' own
# _BATCH_GET_ITEM_MAX_ATTEMPTS bounds its UnprocessedKeys retry loop -- a
# genuine conflict should resolve within a couple of attempts (the other
# writer's own put_object is not a long-running operation), so nothing here
# may retry forever against a shard two writers keep fighting over.
PATCH_SHARD_MAX_ATTEMPTS = 5


def patch_shard(
    store: TrackingManifestStore,
    shard: int,
    apply: Callable[[list[ManifestEntry]], list[ManifestEntry]],
) -> tuple[str, list[ManifestEntry]]:
    """Bounded-retry, read-modify-write patch of one manifest shard (AWS Cost
    Recovery, third pass): the safe replacement for "read the whole shard,
    unconditionally overwrite it" when more than one daily process can write
    to the same shard (discovery adding newly discovered videos, history_worker
    patching activity_state after a scheduler-state update).

    `apply(current_entries) -> new_entries` computes the patched entries from
    whatever the shard's current state actually is right now -- called fresh
    on every attempt, so it must be a pure function of the entries it's given
    and must never assume an earlier attempt's read is still valid. On a
    ManifestConflictError (another writer's put_object landed first, detected
    via S3's own If-Match/If-None-Match precondition), this re-reads the
    shard's now-current state and calls `apply` again from scratch -- so a
    losing writer's own patch is never lost, only re-applied against the
    winner's already-persisted state.

    Never raises ManifestConflictError itself once PATCH_SHARD_MAX_ATTEMPTS is
    exhausted without success: that would surface a transient contention
    outcome as a permanent one. It re-raises the *last* ManifestConflictError
    instead, so a caller sees exactly why this gave up.
    """
    last_conflict: ManifestConflictError | None = None
    for _ in range(PATCH_SHARD_MAX_ATTEMPTS):
        entries, version = store.read_shard_for_patch(shard)
        new_entries = apply(entries)
        try:
            key = store.write_shard_if_version(shard, new_entries, version=version)
            return key, new_entries
        except ManifestConflictError as exc:
            last_conflict = exc
            continue
    raise last_conflict  # noqa: RSE102 -- last_conflict is always set: the loop only exits via return or this raise


def publish_tracking_manifest(
    videos, store: TrackingManifestStore, *, current_starts: Callable[[], dict[str, tuple[str | None, str | None]]] | None = None
) -> list[str]:
    """Rebuild and replace the complete tracked-catalog manifest from a full,
    authoritative Video Master listing.

    F37: a livestream's start (and the backfill run id beside it) can be stored or removed between that listing and this publication, so it is not
    taken from the listing. `current_starts()` returns videoId -> (actualStartAt, backfill run id) as Video Master holds them now; it is called after
    every shard's version was read, and each shard is written only while that version still holds, so a write that landed meanwhile (the rollback's
    included) makes this read both again. Without `current_starts` the listing's values are written unconditionally, which is refused for a listing
    that carries any backfill run id.

    AWS Cost Recovery (third pass): no longer called by the daily
    `discovery_only` schedule -- that path now uses patch_shard for a bounded,
    incremental update (see collection.main.run_discovery), so its recurring
    cost scales with newly discovered videos, never with the whole catalog.
    This full-rebuild function still exists, deliberately, for the cases that
    genuinely need one: seeding the very first manifest for a new environment,
    manual disaster recovery if a shard becomes corrupted, and re-syncing the
    manifest once after a one-time migration bulk-edits Video Master fields
    the manifest carries (published_at/activity_state). Not used by the topic/
    title backfills (backfill_video_topics.py, backfill_manifest_titles.py):
    this is an unconditional full rebuild (resets every entry to active=True,
    drops manifest-only entries, overwrites concurrent patches), which those
    scripts avoid by patching just their own field via patch_shard. An
    occasional, deliberately-triggered full rebuild like these is the
    proportionate response to a bulk change, unlike paying its cost every day
    for no corresponding daily change.

    The caller supplies Video-like objects to avoid coupling the manifest
    abstraction to one metadata backend. All 16 keys are written, including
    empty shards, so removed/deactivated catalog entries cannot linger.

    published_at/activity_state/topic/title/thumbnail_url are read directly
    off each Video-like object (already the authoritative Video Master
    values) — no separate lookup, since the caller already loaded them to
    build `videos` in the first place.
    """
    entries = [
        ManifestEntry(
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
            actual_start_at=getattr(video, "actual_start_at", None),
            actual_start_backfill_run=getattr(video, "actual_start_backfill_run", None),
        )
        for video in videos
    ]
    partitions = partition_manifest(entries)
    if current_starts is None:
        if any(entry.actual_start_backfill_run for entry in entries):
            raise TrackingManifestError("this listing carries backfill run ids; publishing it needs current_starts to check them against Video Master")
        return [store.write_shard(shard, partitions[shard]) for shard in range(HISTORY_SHARD_COUNT)]
    return _publish_with_current_starts(partitions, store, current_starts)


def _publish_with_current_starts(
    partitions: dict[int, list[ManifestEntry]], store: TrackingManifestStore, current_starts: Callable[[], dict[str, tuple[str | None, str | None]]]
) -> list[str]:
    """Write every shard with the starts Video Master holds now, each conditional on the version read before those starts were."""
    versions = {shard: store.read_shard_version(shard) for shard in range(HISTORY_SHARD_COUNT)}  # BEFORE the starts are read
    starts = current_starts()
    keys = []
    for shard in range(HISTORY_SHARD_COUNT):
        for attempt in range(1, PATCH_SHARD_MAX_ATTEMPTS + 1):
            entries = []
            for entry in partitions[shard]:
                start, run = starts.get(entry.video_id, (None, None))
                entries.append(replace(entry, actual_start_at=start, actual_start_backfill_run=run))
            try:
                keys.append(store.write_shard_if_version(shard, entries, version=versions[shard]))
                break
            except ManifestConflictError:
                if attempt == PATCH_SHARD_MAX_ATTEMPTS:
                    raise
                versions[shard] = store.read_shard_version(shard)
                starts = current_starts()
    return keys


def _validate_shard(shard: int) -> None:
    if isinstance(shard, bool) or not isinstance(shard, int) or not 0 <= shard < HISTORY_SHARD_COUNT:
        raise ValueError(f"shard must be within [0, {HISTORY_SHARD_COUNT}), got {shard!r}")


def _validate_entry(entry: ManifestEntry) -> None:
    if not entry.video_id or not entry.creator_id or not isinstance(entry.active, bool):
        raise TrackingManifestError(f"Manifest entry has invalid required data: {entry!r}")
    # published_at/activity_state are optional (None on a manifest object that predates
    # this schema extension, or that genuinely has no data yet) -- only validated when
    # actually present, never required, and never given a guessed non-None default here.
    if entry.published_at is not None and not entry.published_at:
        raise TrackingManifestError(f"Manifest entry has invalid 'publishedAt': {entry!r}")
    if entry.activity_state is not None and entry.activity_state not in VALID_ACTIVITY_STATES:
        raise TrackingManifestError(f"Manifest entry has invalid 'activityState': {entry!r}")
    if entry.topic is not None and not accepts_stored_topic(entry.topic):
        raise TrackingManifestError(f"Manifest entry has invalid 'topic': {entry!r}")
    if entry.content_type is not None and entry.content_type not in VALID_CONTENT_TYPES:
        raise TrackingManifestError(f"Manifest entry has invalid 'contentType': {entry!r}")
    if entry.live_status is not None and entry.live_status not in VALID_LIVE_STATUSES:
        raise TrackingManifestError(f"Manifest entry has invalid 'liveStatus': {entry!r}")
    if entry.actual_start_at is not None:
        try:
            datetime.fromisoformat(entry.actual_start_at.replace("Z", "+00:00"))
        except (ValueError, AttributeError):
            raise TrackingManifestError(f"Manifest entry has invalid 'actualStartAt': {entry!r}") from None
    if entry.title is not None and not entry.title:
        raise TrackingManifestError(f"Manifest entry has invalid 'title': {entry!r}")


def _reject_duplicate_video_ids(entries: list[ManifestEntry]) -> None:
    """Fail fast on a shard listing the same video_id twice — each video belongs to
    exactly one deterministic shard, so a duplicate within one shard's own entries
    means the manifest itself is corrupt, not a legitimate catalog state."""
    seen: set[str] = set()
    duplicates: set[str] = set()
    for entry in entries:
        if entry.video_id in seen:
            duplicates.add(entry.video_id)
        seen.add(entry.video_id)
    if duplicates:
        raise TrackingManifestError(f"Manifest shard contains duplicate video_id entries: {sorted(duplicates)}")


def _pyarrow():
    try:
        import pyarrow as pa
        import pyarrow.parquet as parquet
    except ImportError as exc:
        raise TrackingManifestError(
            "Parquet support requires pyarrow; install the project requirements"
        ) from exc
    return pa, parquet

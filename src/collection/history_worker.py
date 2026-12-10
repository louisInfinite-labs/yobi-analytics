"""One independently retryable daily collection-shard worker."""

from __future__ import annotations

import types
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from stores.history_store import HISTORY_SHARD_COUNT, HistoryRow, HistoryStore, daily_history_key, shard_for_video
from tracking.tracking_manifest import ManifestEntry, TrackingManifestStore, patch_shard
from tracking.tracking_schedule import classify_after_observation, select_due_video_ids
from tracking.video_master import (
    VALID_CONTENT_TYPES,
    VALID_LIVE_STATUSES,
    Video,
    VideoMasterStore,
    actual_start_writes_enabled,
    is_classification_incomplete,
    normalize_actual_start,
)
from tracking.video_topics import OTHER_TOPIC, accepts_stored_topic
from collection.youtube_client import get_video_statistics

# Home API-data migration: ranking/Home filters (contentType, liveStatus) are only ever learned by observing a
# video on YouTube, and the normal Hot/Warm/Cold cadence can leave a Cold video unobserved for up to 15 days.
# Every active manifest entry whose classification is incomplete (no contentType, or a livestream with no
# liveStatus; see _classification_incomplete) is therefore also due, newest published
# first, up to this many per shard per day (16 shards x 50 ids per request = a bounded, one-off quota/duration
# cost that drains the existing backlog in a few daily runs and then falls to ~zero). A video YouTube never
# returns (deleted/private) stays unclassified and is simply retried inside this same bounded budget.
UNCLASSIFIED_OBSERVATION_BUDGET_PER_SHARD = 2500

# A stream last seen "upcoming"/"live" must be re-observed every day until it reaches "completed", otherwise a
# finished stream stays hidden from the "archived" Home shelves until its (possibly 15-day) cadence comes around.
_IN_PROGRESS_LIVE_STATUSES = frozenset({"upcoming", "live"})

# F37 data integrity: the Video Master store methods the scheduler write-back needs to protect a livestream's status and start from a concurrent writer.
_REQUIRED_CONDITIONAL_WRITE_METHODS = ("put_video_if_live_state_unchanged", "get_video_consistent")


class VideoMasterStoreMismatchError(RuntimeError):
    """The deployed Video Master store module lacks the conditional-write methods this worker's scheduler write-back requires (a partial deployment)."""


def require_conditional_write_support(video_master_store) -> None:
    """Fail explicitly when a deployed store MODULE lacks the guarded-write / consistent-read methods, instead of silently using the unprotected batch put.

    The production handler passes the store module itself (`stores.dynamodb_store`), so a module is the deployed shape; a hand-written test double
    (a class, an instance, a namespace) legitimately implements only get_video/upsert_videos and keeps the plain batch. A module that is missing a method
    can only be a mismatched deployment (e.g. a patch zip carrying this worker but an older dynamodb_store.py): without this check the write-back would
    quietly lose an actualStartAt or completion written between its read and its put. Nothing has been read, fetched or written when this raises.
    """
    if video_master_store is None or not isinstance(video_master_store, types.ModuleType):
        return
    missing = [name for name in _REQUIRED_CONDITIONAL_WRITE_METHODS if not callable(getattr(video_master_store, name, None))]
    if missing:
        raise VideoMasterStoreMismatchError(
            f"Video Master store {video_master_store.__name__!r} lacks {', '.join(missing)}: refusing the unprotected scheduler write-back. "
            "Deploy collection/history_worker.py, api/history_worker_handler.py and stores/dynamodb_store.py from the same build."
        )


@dataclass(frozen=True)
class ShardCollectionResult:
    """In-memory outcome for one shard; no other shard is rolled back."""

    collection_date: date
    shard: int
    requested_count: int
    collected_count: int
    skipped: dict[str, str]
    history_key: str
    rows: list[HistoryRow]
    topic_by_video: dict[str, str]
    content_type_by_video: dict[str, str | None]
    live_status_by_video: dict[str, str | None]


def collect_history_shard(
    *,
    youtube,
    collection_date: date,
    observed_at: str,
    shard: int,
    manifest_store: TrackingManifestStore,
    history_store: HistoryStore,
    video_master_store: VideoMasterStore | None = None,
) -> ShardCollectionResult:
    """Collect and persist exactly one manifest shard.

    Retrying calls this function with the failed shard only. Its deterministic
    PutObject key is replaced idempotently; no scan/delete rollback exists.

    AWS Cost Recovery: only videos `tracking_schedule.select_due_video_ids`
    considers due today ever reach YouTube or `_build_scheduler_updates`. A
    non-due active video is still carried into today's row set (so the
    daily S3 history, and the D-1/D-7/D-30 anchors it feeds, never gap) via
    `_carry_forward_non_due_rows` -- reusing yesterday's own already-persisted
    shard (one extra S3 GetObject for the whole shard, not one DynamoDB read
    per non-due video) and falling back to Video Master's own last observation
    only for the rare video missing from yesterday's shard. A carried-forward
    row keeps its real prior `observed_at` (never stamped as observed today)
    and is never passed to `_build_scheduler_updates` -- see that function's
    own docstring for why a row must have been a genuine observation this run
    to update scheduler state at all.

    Cost/abuse containment (Roadmap 5.3): `shard` is validated up front — the
    Step Functions Map's shard list is supplied as execution input
    (terraform/eventbridge.tf's `range(16)`), not baked into the state
    machine definition, so a malformed or adversarial StartExecution input
    could otherwise dispatch a shard number this pipeline never assigns to
    any video. And if `collection_date`'s shard was already written (a
    genuine retry, or the same shard number appearing twice in one Map's
    input), this never calls YouTube a second time for the same day — it
    reads the already-persisted rows back instead.

    Known limitation (not addressed here): this idempotency check is a
    plain read-then-act, not a claim/lock — two Step Functions executions
    running concurrently for the same (collection_date, shard) can both
    observe "not collected yet" and both call YouTube. See
    HistoryStore.shard_exists's own docstring for why closing that race is
    deliberately out of scope for this change.

    `video_master_store` (Roadmap 1.5, currently bootstrap-only — see
    `_build_scheduler_updates`) is optional so every existing caller/test
    that doesn't care about scheduler-state write-back is unaffected; pass
    it (history_worker_handler.lambda_handler always does, via
    `dynamodb_store` directly) to also classify each successfully-observed
    video's fresh statistics and persist the result to Video Master. AWS
    Cost Recovery (third pass): whenever this produces at least one real
    scheduler update, this shard's own manifest entries are also patched
    in-place (`_patch_manifest_activity_states`) so discovery no longer needs
    a full-catalog daily Scan to learn about it -- see that function's own
    docstring.

    Applied from `rows` — not from the freshly-fetched `videos` — on
    *both* branches above, which is what makes this retry-safe across a
    Lambda interruption between `write_daily_shard` succeeding and the
    scheduler-state write completing: a shard_exists retry re-derives the
    exact same rows (read back from S3, never refetched from YouTube) and
    reconciles them the same way a fresh run would. `_build_scheduler_updates`
    itself is what keeps this idempotent per-video (never double-classifying
    a row whose observation was already applied) — see its own docstring.
    Each shard is still reconciled at most once per invocation (video Master
    is only ever read/written here, never inside a loop that could re-derive
    `rows` mid-way), so 70-of-100 videos already updated by a prior,
    interrupted invocation are left untouched and only the remaining 30 are
    completed — never a double application, and never a lost one.
    """
    _validate_shard(shard)
    record_starts = actual_start_writes_enabled()
    require_conditional_write_support(video_master_store)  # whatever the switch says: another writer's start must never be replaced
    entries = manifest_store.read_shard(shard)
    _reject_wrong_shard_entries(entries, shard=shard)
    active_entries = [entry for entry in entries if entry.active]

    creator_by_video = {entry.video_id: entry.creator_id for entry in active_entries}
    video_ids = sorted(creator_by_video)

    if history_store.shard_exists(collection_date, shard):
        # Already written today — including the legitimate case of a shard
        # that collected zero rows (every video in it was unavailable).
        # shard_exists (existence), not "are there any rows", is what tells
        # a genuine retry/duplicate-input invocation apart from one that
        # still needs to call YouTube — read_daily_shard's own empty list
        # means the same thing for both cases and can't distinguish them.
        rows = history_store.read_daily_shard(collection_date, shard)
        skipped: dict[str, str] = {}
        history_key = daily_history_key(collection_date, shard)
        # HistoryRow.carried_forward (not this call's own `observed_at`,
        # which is freshly computed from wall-clock time on every single
        # invocation, including a retry -- never a value that can be
        # expected to match what an earlier, already-succeeded invocation
        # itself persisted) is what recovers "the rows this shard's own day
        # actually observed" out of the read-back combined set on a
        # shard_exists retry.
        fresh_rows = [row for row in rows if not row.carried_forward]
        requested_count = len(fresh_rows)
        # F37: HistoryRow carries no start, but the fresh run saved every newly observed start on this shard's manifest entry before it wrote
        # the rows (_persist_observed_starts_to_manifest), so a retry recovers it from there with no second YouTube call.
        # A copy carrying a backfill run id is not an observation: writing it back would store the backfill's value without its proof of ownership.
        actual_start_by_video = (
            {entry.video_id: entry.actual_start_at for entry in active_entries if entry.actual_start_at and entry.actual_start_backfill_run is None}
            if record_starts
            else {}
        )
        independent_starts = _independent_starts(active_entries, actual_start_by_video)
    else:
        due_ids = set(
            select_due_video_ids(
                ((entry.video_id, entry.published_at, entry.activity_state) for entry in active_entries),
                as_of=collection_date,
            )
        )
        due_ids |= _select_classification_due_ids(active_entries, already_due=due_ids)
        non_due_ids = [video_id for video_id in video_ids if video_id not in due_ids]
        carried_rows, forced_due_ids = _carry_forward_non_due_rows(
            non_due_ids,
            creator_by_video=creator_by_video,
            collection_date=collection_date,
            shard=shard,
            history_store=history_store,
            video_master_store=video_master_store,
        )
        ids_to_fetch = sorted(due_ids | forced_due_ids)
        videos, skipped = get_video_statistics(youtube, ids_to_fetch)
        fresh_rows = [
            HistoryRow(
                video_id=video["videoId"],
                creator_id=creator_by_video[video["videoId"]],
                view_count=video["viewCount"],
                observed_at=observed_at,
                availability_status="available",
                content_type=video.get("contentType"),
                live_status=video.get("liveStatus"),
            )
            for video in videos
        ]
        actual_start_by_video = _actual_starts_from_observations(videos) if record_starts else {}
        independent_starts = _independent_starts(active_entries, actual_start_by_video)
        _persist_observed_starts_to_manifest(manifest_store, shard=shard, active_entries=active_entries, videos=videos, starts=actual_start_by_video)
        rows = sorted(fresh_rows + carried_rows, key=lambda row: row.video_id)
        history_key = history_store.write_daily_shard(collection_date, shard, rows)
        requested_count = len(ids_to_fetch)

    if video_master_store is not None:
        baselines = _build_scheduler_baselines(
            fresh_rows, video_master_store=video_master_store, actual_start_by_video=actual_start_by_video, independent_starts=independent_starts
        )
        applied: list[Video] = []
        try:
            _write_scheduler_updates(baselines, video_master_store=video_master_store, applied=applied, independent_starts=independent_starts)
        except Exception:
            # A retry skips rows already written (their last_checked_at is current), so only this can mirror them. The write error stays the one raised.
            if applied:
                try:
                    _patch_manifest_activity_states(manifest_store, shard=shard, updates=applied, video_master_store=video_master_store)
                except Exception as patch_error:  # noqa: BLE001 - reported, never allowed to replace the write error
                    print(f"Warning: shard {shard:02d}: the manifest patch after a failed write also failed: {patch_error}")
            raise
        if applied:
            _patch_manifest_activity_states(manifest_store, shard=shard, updates=applied, video_master_store=video_master_store)
    return ShardCollectionResult(
        collection_date=collection_date,
        shard=shard,
        requested_count=requested_count,
        collected_count=len(rows),
        skipped=skipped,
        history_key=history_key,
        rows=rows,
        topic_by_video=_resolve_manifest_topics(active_entries),
        content_type_by_video=_resolve_manifest_content_types(active_entries),
        live_status_by_video=_resolve_manifest_live_statuses(active_entries),
    )


def _classification_incomplete(entry: ManifestEntry) -> bool:
    """Whether an observation is still needed to finish this entry's contentType/liveStatus classification.

    Delegates to tracking.video_master.is_classification_incomplete, the one definition the one-time
    classification backfill shares (an upload with liveStatus None is complete, never re-observed).
    """
    return is_classification_incomplete(entry.content_type, entry.live_status)


def _select_classification_due_ids(entries: list[ManifestEntry], *, already_due: set[str]) -> set[str]:
    """Extra video ids to observe today so contentType/liveStatus reach the manifest (see the constants above).

    - every entry last seen "upcoming"/"live" (always, however many: they are few and time-sensitive);
    - plus up to UNCLASSIFIED_OBSERVATION_BUDGET_PER_SHARD entries whose classification is incomplete (see
      _classification_incomplete), newest published first (videoId descending as a deterministic tie-break),
      skipping anything already due today.

    A fully classified entry (an upload, or a livestream with a known liveStatus) is never selected here, so its
    Hot/Warm/Cold cadence is untouched.
    """
    in_progress = {entry.video_id for entry in entries if entry.live_status in _IN_PROGRESS_LIVE_STATUSES}
    unclassified = sorted(
        (
            entry
            for entry in entries
            if _classification_incomplete(entry) and entry.video_id not in already_due and entry.video_id not in in_progress
        ),
        key=lambda entry: (entry.published_at or "", entry.video_id),
        reverse=True,
    )
    return in_progress | {entry.video_id for entry in unclassified[:UNCLASSIFIED_OBSERVATION_BUDGET_PER_SHARD]}


def _resolve_manifest_content_types(entries) -> dict[str, str | None]:
    """videoId -> content_type straight from the manifest's own persisted
    contentType -- no DynamoDB read, mirroring _resolve_manifest_topics.

    Unlike topic, an entry with no contentType (or an unrecognized one) has
    no fallback bucket: None means "not yet observed with liveStreamingDetails",
    never a fabricated "upload" default.
    """
    return {
        entry.video_id: entry.content_type if entry.content_type in VALID_CONTENT_TYPES else None
        for entry in entries
    }


def _resolve_manifest_live_statuses(entries) -> dict[str, str | None]:
    """videoId -> live_status straight from the manifest's own persisted
    liveStatus -- no DynamoDB read, mirroring _resolve_manifest_content_types.
    No fallback bucket, same reasoning: None means "not applicable or not yet
    observed", never a fabricated value."""
    return {
        entry.video_id: entry.live_status if entry.live_status in VALID_LIVE_STATUSES else None
        for entry in entries
    }


def _resolve_manifest_topics(entries) -> dict[str, str]:
    """videoId -> topic straight from the manifest's own persisted topic (AWS
    Cost Recovery second pass) -- no DynamoDB read, replacing the daily
    full-catalog dynamodb_store.get_video_topics BatchGetItem this once ran
    from history_worker_handler.lambda_handler.

    A manifest entry with no topic, or an unrecognized one (a manifest
    object predating this field, or a video whose discovery-time
    classification/one-time backfill hasn't landed yet), falls back to
    OTHER_TOPIC -- the same "nothing matched" bucket classify_video_topic
    itself returns for a genuinely unclassifiable title, never a fabricated
    guess. Unlike video_topics.resolve_video_topics (still used elsewhere,
    e.g. an ops/audit script with a title available to reclassify from),
    this never re-derives a topic from a title: the manifest doesn't carry
    one, and every video's real primary topic is classified exactly once,
    either at discovery time (collection.main._discover_creator) or by the
    one-time topic backfill (scripts/backfill/backfill_video_topics.py) --
    both write straight to Video Master, which publish_tracking_manifest
    then carries onto every subsequent manifest object unchanged.
    """
    return {entry.video_id: entry.topic if accepts_stored_topic(entry.topic) else OTHER_TOPIC for entry in entries}


def _carry_forward_non_due_rows(
    non_due_ids: list[str],
    *,
    creator_by_video: dict[str, str],
    collection_date: date,
    shard: int,
    history_store: HistoryStore,
    video_master_store: VideoMasterStore | None,
) -> tuple[list[HistoryRow], set[str]]:
    """Reuse each non-due video's last known view straight from yesterday's
    already-persisted daily shard, so it stays represented in today's ranking/
    history without YouTube ever being asked about it (AWS Cost Recovery).

    The low-cost source is yesterday's own shard object -- one extra S3
    GetObject for this whole shard, never one DynamoDB read per non-due
    video (`YobiVideoMaster` GetItem is a per-video fallback below, not the
    bulk path: with most of a shard's videos non-due on any given day, a
    mandatory GetItem per non-due video would trade one cheap daily S3 read
    for thousands of DynamoDB reads for the exact same information most days
    already have sitting in S3).

    `video_master_store` is consulted only for videos absent from yesterday's
    shard (a genuine gap day, or a video that only just became non-due and
    was collected too recently for "yesterday" to have it under the old
    whole-catalog regime already writing every video every day -- lookback:
    -1). A video with no usable prior state anywhere (missing from
    yesterday's shard, and no last_view_count/last_checked_at on Video
    Master either) is returned in the second element instead of silently
    dropped -- the caller must still collect it from YouTube this run, since
    there is nothing real to carry forward.

    AWS Cost Recovery (third pass, Scope H): every missing-from-yesterday's-
    shard video is looked up in exactly *one* batched call
    (video_master_store.get_videos, when the store provides it -- see
    VideoMasterStore's own docstring) rather than one GetItem per video. An
    ordinary day has only a handful of such gaps, so this barely matters --
    but a day where an *entire* previous shard is missing (a real S3 outage,
    quantified in the third-pass report's own worst-case analysis) would
    otherwise mean hundreds of sequential GetItem calls per shard instead of
    a couple of chunked BatchGetItem calls. Falls back to the original
    per-video get_video loop for any store that doesn't provide get_videos
    (e.g. a test double implementing only the original two-method Protocol),
    so this is a pure optimization, never a behavior change, for such a
    caller.
    """
    if not non_due_ids:
        return [], set()

    previous_rows = history_store.read_daily_shard(collection_date - timedelta(days=1), shard)
    previous_by_id = {row.video_id: row for row in previous_rows}
    missing_ids = [video_id for video_id in non_due_ids if video_id not in previous_by_id]

    fallback_videos: dict[str, Video] = {}
    if missing_ids and video_master_store is not None:
        get_videos = getattr(video_master_store, "get_videos", None)
        if get_videos is not None:
            fallback_videos = get_videos(missing_ids)
        else:
            for video_id in missing_ids:
                video = video_master_store.get_video(video_id)
                if video is not None:
                    fallback_videos[video_id] = video

    carried_rows: list[HistoryRow] = []
    forced_due_ids: set[str] = set()
    for video_id in non_due_ids:
        previous_row = previous_by_id.get(video_id)
        if previous_row is not None:
            # replace(..., carried_forward=True), not the row object as-is:
            # yesterday's own row may itself already have been a carried-
            # forward row (a Cold video can go many days between genuine
            # observations) -- today's own copy must say so regardless of
            # what it was carried in as, since from today's perspective it
            # was not observed today either way.
            carried_rows.append(replace(previous_row, carried_forward=True))
            continue

        existing = fallback_videos.get(video_id)
        if existing is not None and existing.last_view_count is not None and existing.last_checked_at is not None:
            carried_rows.append(
                HistoryRow(
                    video_id=video_id,
                    creator_id=creator_by_video[video_id],
                    view_count=existing.last_view_count,
                    observed_at=existing.last_checked_at,
                    availability_status="available",
                    carried_forward=True,
                    content_type=existing.content_type,
                    live_status=existing.live_status,
                )
            )
            continue

        forced_due_ids.add(video_id)

    return carried_rows, forced_due_ids


def _actual_starts_from_observations(videos: list[dict]) -> dict[str, str]:
    """videoId -> normalized actualStartTime for the observed videos that carried one (F37); a missing or malformed value is simply absent."""
    starts: dict[str, str] = {}
    for video in videos:
        normalized = normalize_actual_start(video.get("actualStartTime"))
        if normalized is not None:
            starts[video["videoId"]] = normalized
    return starts


def _independent_starts(entries: list[ManifestEntry], observed: dict[str, str]) -> dict[str, set[str]]:
    """videoId -> the starts this writer holds on its own authority: an unmarked copy on the manifest as read, and anything it observed now unless a
    backfill-marked copy of that very time was already there (that write demonstrably came first)."""
    independent: dict[str, set[str]] = {}
    for entry in entries:
        if entry.actual_start_at and entry.actual_start_backfill_run is None:
            independent.setdefault(entry.video_id, set()).add(entry.actual_start_at)
        seen = observed.get(entry.video_id)
        if seen and not (entry.actual_start_at == seen and entry.actual_start_backfill_run):
            independent.setdefault(entry.video_id, set()).add(seen)
    return independent


def _without_unprovable_run(video: Video, independent_starts: dict[str, set[str]]) -> Video:
    """`video` without its backfill run id when this writer also holds that start on its own authority: who wrote it can then no longer be proven, so
    both stored copies become unmarked and the rollback keeps them for a person to decide."""
    if video.actual_start_backfill_run and video.actual_start_at in independent_starts.get(video.video_id, ()):
        return replace(video, actual_start_backfill_run=None)
    return video


def _build_scheduler_updates(
    rows: list[HistoryRow],
    *,
    video_master_store: VideoMasterStore,
    actual_start_by_video: dict[str, str] | None = None,
) -> list[Video]:
    """The scheduler updates alone (see _build_scheduler_baselines, which also returns the Video Master row each one was built from)."""
    return [
        update
        for _existing, update in _build_scheduler_baselines(rows, video_master_store=video_master_store, actual_start_by_video=actual_start_by_video)
    ]


def _build_scheduler_baselines(
    rows: list[HistoryRow],
    *,
    video_master_store: VideoMasterStore,
    actual_start_by_video: dict[str, str] | None = None,
    independent_starts: dict[str, set[str]] | None = None,
) -> list[tuple[Video, Video]]:
    """(existing Video Master row, update built from it) per applied row: the pair a conditional write needs to know what the update was based on.

    Classify each successfully-observed row's statistics (Roadmap 1.5) and merge the
    result onto its authoritative existing Video Master row — idempotently, so calling
    this twice for the exact same persisted `rows` (a shard_exists retry recovering from
    an invocation that was interrupted between write_daily_shard and this write-back)
    never double-applies an observation.

    `rows` only ever contains videos that were actually, successfully observed:
    on a fresh run it's built from get_video_statistics's own successfully-
    collected results (never its skipped/failed entries); on a shard_exists
    retry it's read back from the exact same already-persisted S3 object.
    Either way, a video that failed statistics collection simply never
    appears here, so its activity_state/snapshot_count/quiet_streak/
    last_checked_at are left exactly as they were — matching the pre-reset
    collector's own rule that a missing or incomplete observation must never
    count as a quiet observation or demote a video.

    Idempotency/monotonicity rule, comparing `existing.last_checked_at` against
    `row.observed_at` (parsed via `_parse_observed_at`, this repository's existing
    `datetime.fromisoformat(value.replace("Z", "+00:00"))` convention already used for
    this exact pair of fields in tracking_schedule.py's `_growth_per_day`/`_age_in_days`
    — not a raw string/lexicographic comparison, since a "Z"-suffixed and an
    explicit-offset timestamp are not safely comparable as opaque strings):

    - `existing.last_checked_at is None` -> apply (first-ever observation).
    - parsed existing < parsed row.observed_at -> apply (a genuinely newer observation).
    - parsed existing == parsed row.observed_at -> no-op (this exact observation
      was already applied — reclassifying it would double-count it: incrementing
      snapshot_count twice, re-evaluating quiet_streak twice, for one real-world
      observation).
    - parsed existing > parsed row.observed_at -> no-op (the persisted row is
      OLDER than what Video Master already reflects — an out-of-order replay,
      e.g. an old shard reprocessed after a newer observation already landed —
      must never regress scheduler state backwards).

    Every update this function produces sets `last_checked_at` to that same
    row's own `observed_at` (never a fresh `datetime.now()`), which is what
    makes the comparison above meaningful across separate invocations. This
    reuses the two fields already recorded for every video for exactly this
    purpose — no second scheduler-state store, no new persisted field.

    Builds each update via dataclasses.replace(existing, ...), never a fresh
    Video(...), so every other Video Master field (title, published_at,
    creator_id, discovered_at, ...) is carried over unchanged — the
    pre-reset collector's equivalent block built a new Video() by hand and
    silently dropped discovered_at back to None on every single successful
    observation; reusing the authoritative row instead of reconstructing one
    is what avoids repeating that.

    A video_id with no existing Video Master row (the manifest listed it as
    active, but the store no longer has it) is skipped rather than
    fabricated: Video requires an authoritative title this function has no
    source for, and inventing one would risk overwriting a real future
    record with placeholder data.
    """
    updates: list[tuple[Video, Video]] = []
    for row in rows:
        existing = video_master_store.get_video(row.video_id)
        if existing is None:
            print(f"Warning: {row.video_id!r} has no existing Video Master row; skipping scheduler-state update")
            continue
        existing_checked_at = (
            _parse_observed_at(existing.last_checked_at)
            if existing.last_checked_at is not None
            else None
        )
        if (
            existing_checked_at is not None
            and existing_checked_at.tzinfo is not None
            and existing_checked_at >= _parse_observed_at(row.observed_at)
        ):
            # Already applied (equal), or this row is an OLDER observation than
            # what Video Master already reflects (an out-of-order/old-shard
            # replay) -- either way, never overwrite newer scheduler state
            # with an older or identical one.
            continue
        result = classify_after_observation(
            current_state=existing.activity_state,
            snapshot_count=existing.snapshot_count,
            quiet_streak=existing.quiet_streak,
            previous_view_count=existing.last_view_count,
            previous_checked_at=existing.last_checked_at,
            new_view_count=row.view_count,
            observed_at=row.observed_at,
        )
        # A statistics observation can only ever say "upload" for a Short (YouTube exposes no Shorts flag there), so an
        # existing "short" is sticky: it is decided from the Shorts shelf at discovery/backfill and never downgraded here.
        observed_content_type, observed_live_status = row.content_type, row.live_status
        if existing.content_type == "short" and row.content_type == "upload":
            observed_content_type = "short"
        elif existing.content_type == "upload" and row.content_type == "live" and row.live_status == "live":
            # A Premiere classified as an upload while it was still UPCOMING (no duration, see collection.youtube_client.is_upcoming_premiere)
            # reports as a running broadcast once it starts, and nothing verified tells a running Premiere from a running stream. The content
            # FORMAT decided before the start is sticky: broadcast status changes, the format does not. Only a running observation is held;
            # an upcoming or ended one is a fresh, definitive reading and still replaces the stored value.
            observed_content_type, observed_live_status = "upload", None
        elif existing.content_type == "live" and existing.actual_start_at is not None and row.content_type == "upload":
            # F37: a stored start proves a livestream (only a livestream is ever given one; a Premiere or upload gets none), so an "upload" reading of this
            # row is incomplete metadata from YouTube (no liveStreamingDetails). The stored format and status stay: otherwise On this day would date the
            # video by publishedAt, not by its real start, until a later observation corrects it.
            observed_content_type, observed_live_status = existing.content_type, existing.live_status
        resolved_content_type = observed_content_type if observed_content_type is not None else existing.content_type
        # F37: an observation that is already being written (this scheduler update) also carries the stream's real start. First write wins: a
        # stream starts once, so a stored value is kept as it is -- re-fetching the same time never changes the record, and no write exists
        # for this field alone.
        actual_start_at = existing.actual_start_at
        backfill_run = existing.actual_start_backfill_run
        if actual_start_at is None and resolved_content_type == "live":
            # An observed start is this worker's own value: it never carries a backfill run id.
            actual_start_at, backfill_run = (actual_start_by_video or {}).get(row.video_id), None
        update = replace(
            existing,
            actual_start_at=actual_start_at,
            actual_start_backfill_run=backfill_run,
            activity_state=result.activity_state,
            last_checked_at=row.observed_at,
            last_view_count=row.view_count,
            snapshot_count=result.snapshot_count,
            quiet_streak=result.quiet_streak,
            last_classification_reason=result.reason,
            last_percent_growth_per_day=result.percent_per_day,
            last_avg_views_per_day=result.avg_views_per_day,
            # None only for a row read back from a shard written before
            # this field existed (a shard_exists retry) -- preserve
            # whatever Video Master already has rather than clobbering a
            # real, previously-observed classification with an unknown.
            content_type=observed_content_type if observed_content_type is not None else existing.content_type,
            # live_status stays coupled to content_type: a row with a known content type owns BOTH,
            # even a None live_status (a plain upload that used to be an upcoming/live stream must
            # not keep the stale status and fall out of the "archived" scope).
            live_status=observed_live_status if observed_content_type is not None else existing.live_status,
        )
        updates.append((existing, _without_unprovable_run(update, independent_starts or {})))
    return updates


# A rejected guarded put means another writer changed the livestream's live state after this worker read it. The item is then re-read and the update
# rebuilt on top of what that writer stored; a second collision in a row is already unusual, so a handful of attempts is generous.
_GUARDED_PUT_MAX_ATTEMPTS = 3


def _live_state_can_still_change(existing: Video, update: Video) -> bool:
    """Whether another writer (completion lifecycle, start backfill) could still write this livestream's status or start.

    A livestream that is already completed AND has its start has nothing left to receive; everything else (upcoming/live, or finished without a stored
    start) can, so only those updates take the guarded put. Uploads and Shorts never do.
    """
    if existing.content_type != "live" and update.content_type != "live":
        return False
    return not (existing.live_status == "completed" and existing.actual_start_at is not None)


def _start_can_arrive(existing: Video) -> bool:
    """Whether another writer could give this row its start between this worker's read and its put, whatever this worker's own switch says.

    Only a row without a start can be given one, and only a livestream: one already classified so, or one still unclassified that can become one.
    """
    return existing.actual_start_at is None and existing.content_type in (None, "live")


def _write_scheduler_updates(
    baselines: list[tuple[Video, Video]],
    *,
    video_master_store: VideoMasterStore,
    applied: list[Video] | None = None,
    independent_starts: dict[str, set[str]] | None = None,
) -> list[Video]:
    """Write each scheduler update and return the ones that were applied (what the manifest must mirror). They are also added to `applied` as they
    land, so a caller still knows them when a later write raises.

    Updates that no other writer can touch go out in the same one batched put as always. A row another writer can still change under this one goes
    through the store's conditional put, so a write that landed between this worker's read and its put is never silently replaced (see
    _put_livestream_update). A store without that conditional put (a test double implementing only get_video and upsert_videos) keeps the plain batch
    for everything; the deployed store module is refused without it. No YouTube call is involved at any point.

    Those rows are: one that can be given a start meanwhile (_start_can_arrive: the completion lifecycle, the backfill), a livestream whose status can
    still change (_live_state_can_still_change) and one carrying a backfill run id (the lifecycle or the rollback can remove it). The writer switch
    (actual_start_writes_enabled) decides only whether this worker records starts of its own, never how it writes: it says nothing about the others.
    """
    applied = [] if applied is None else applied
    require_conditional_write_support(video_master_store)
    guarded_put = getattr(video_master_store, "put_video_if_live_state_unchanged", None)
    plain: list[Video] = []
    guarded: list[tuple[Video, Video]] = []
    for existing, update in baselines:
        marked = existing.actual_start_backfill_run is not None
        if guarded_put is not None and (marked or _start_can_arrive(existing) or _live_state_can_still_change(existing, update)):
            guarded.append((existing, update))
        else:
            plain.append(update)
    if plain:
        video_master_store.upsert_videos(plain)
        applied.extend(plain)
    for existing, update in guarded:
        reread = getattr(video_master_store, "get_video_consistent", None) or video_master_store.get_video
        written = _put_livestream_update(existing, update, put=guarded_put, reread=reread, independent_starts=independent_starts)
        if written is not None:
            applied.append(written)
    return applied


def _put_livestream_update(
    existing: Video, update: Video, *, put, reread, independent_starts: dict[str, set[str]] | None = None
) -> Video | None:
    """Conditionally put one livestream update; on a collision keep the other writer's live state and apply everything else.

    `existing` is the row the update was built from. The put only lands if that row's liveStatus (and, when it had none, its absent actualStartAt, or when
    it had one, its backfill run id) is unchanged. If not, the item is re-read (strongly consistent) and the update is rebuilt on top of the stored live
    state: the stored status wins (it is newer than this run's observation, which was made before the read) and a stored start is kept with the run id
    stored beside it (or none), while an observed start is still filled in.
    Returns the video as written, or None when it was left alone (item deleted meanwhile, or the collisions did not settle): last_checked_at then stays
    old, so the next observation applies it again.
    """
    baseline, candidate = existing, update
    for _ in range(_GUARDED_PUT_MAX_ATTEMPTS):
        if put(
            candidate,
            expected_live_status=baseline.live_status,
            expected_has_actual_start=baseline.actual_start_at is not None,
            expected_backfill_run=baseline.actual_start_backfill_run,
        ):
            return candidate
        fresh = reread(update.video_id)
        if fresh is None:
            print(f"Warning: {update.video_id!r} was removed from Video Master during the scheduler-state write; skipping")
            return None
        candidate = _without_unprovable_run(_on_top_of_stored_live_state(update, fresh), independent_starts or {})
        baseline = fresh
    print(f"Warning: {update.video_id!r} kept changing during the scheduler-state write; left for the next observation")
    return None


def _on_top_of_stored_live_state(update: Video, stored: Video) -> Video:
    """`update` with the livestream status and start another writer stored in the meantime (a stored start is never replaced).

    A start always travels with the backfill run stored beside it (or with none), so a removed run id is never written back. When no start is stored any
    more, one the update took from a backfill-marked row goes too (the rollback removed it); a start this worker holds on its own is still filled in."""
    if stored.actual_start_at:
        update = replace(update, actual_start_at=stored.actual_start_at, actual_start_backfill_run=stored.actual_start_backfill_run)
    elif update.actual_start_backfill_run is not None:
        update = replace(update, actual_start_at=None, actual_start_backfill_run=None)
    if update.content_type != "live" or stored.content_type != "live":
        return update
    return replace(update, live_status=stored.live_status)


def _persist_observed_starts_to_manifest(
    manifest_store: TrackingManifestStore,
    *,
    shard: int,
    active_entries: list[ManifestEntry],
    videos: list[dict],
    starts: dict[str, str],
) -> None:
    """Save each newly observed livestream start on its manifest entry BEFORE the history rows are written (F37 retry safety).

    History rows carry no start, so a shard_exists retry (Lambda interrupted after the rows were written, before the Video Master write) could not
    recover what YouTube reported -- and must not call YouTube again to ask. The manifest entry is the one durable place this shard already owns, and
    the retry reads the start back from it. Only entries without a start, for a video observed as a livestream, are touched; nothing is written when
    there is nothing new (so the ordinary day costs no extra S3 write). Best effort: this exists only to make a retry loss-free, so a failure here
    leaves behaviour exactly as it was before and must never block the shard's own history from being written.
    """
    entry_by_video = {entry.video_id: entry for entry in active_entries}
    live_videos = {video["videoId"] for video in videos if video.get("contentType") == "live"}
    new_starts = {
        video_id: start
        for video_id, start in starts.items()
        if video_id in live_videos and video_id in entry_by_video and entry_by_video[video_id].actual_start_at is None
    }
    if not new_starts:
        return

    def _apply(entries: list[ManifestEntry]) -> list[ManifestEntry]:
        """Fill only the missing starts, against whatever the shard holds right now."""
        return [
            replace(entry, actual_start_at=new_starts[entry.video_id], actual_start_backfill_run=None)
            if entry.video_id in new_starts and entry.actual_start_at is None
            else entry
            for entry in entries
        ]

    try:
        patch_shard(manifest_store, shard, _apply)
    except Exception as exc:  # noqa: BLE001 -- best effort by design, see the docstring
        print(f"Warning: could not save {len(new_starts)} observed livestream start(s) on manifest shard {shard:02d} ahead of the history write: {exc}")


def _manifest_start(entry: ManifestEntry, written: Video, reread) -> tuple[str | None, str | None]:
    """(actualStartAt, backfill run id) the manifest entry should take from a written update.

    As written, except in two cases where the answer is what Video Master holds now: the update carries a backfill run id (the completion lifecycle or
    the rollback can have removed it since the put), or it has no start while the entry has one (the backfill can have stored and mirrored it since this
    worker's read). If Video Master cannot be read, the entry keeps what it has: nothing is added and nothing is deleted."""
    erases = written.actual_start_at is None and entry.actual_start_at is not None
    if written.actual_start_backfill_run is None and not erases:
        return written.actual_start_at, None
    try:
        stored = reread(written.video_id)
    except Exception as exc:  # noqa: BLE001 - the rest of the patch must still land, because a retry skips rows already written
        print(f"Warning: {written.video_id!r}: its start could not be checked against Video Master ({exc}); the manifest's start is left as it was")
        return entry.actual_start_at, entry.actual_start_backfill_run
    return (None, None) if stored is None else (stored.actual_start_at, stored.actual_start_backfill_run)


def _patch_manifest_activity_states(
    manifest_store: TrackingManifestStore, *, shard: int, updates: list[Video], video_master_store: VideoMasterStore
) -> None:
    """Patch this shard's own manifest entries' activity_state (and
    content_type/live_status, when this observation set them) to match
    today's scheduler-state updates, replacing discovery's old full-catalog
    daily Scan+republish as the way the manifest ever learns about any of
    these changes (AWS Cost Recovery, third pass).

    content_type/live_status have no other write path into the manifest at
    all (unlike topic, which discovery time and the one-time topic backfill
    can both still set): liveStreamingDetails is only ever observed here,
    during statistics collection, so this is the sole route by which the
    ranking pipeline's content_type_by_video/live_status_by_video
    (ranking_reducer.py, sourced from the manifest, never Video Master
    directly) ever learn about either. `updates` already carries each
    video's fully-resolved, authoritative Video Master values for both
    (_build_scheduler_updates already preserved each rather than clobbering
    it with None on a pre-field shard retry) -- this function just mirrors
    those same values onto the manifest, exactly as it already does for
    activity_state.

    Every video in `updates` was read from -- and therefore belongs to --
    this exact shard's own manifest entries (`updates` is built from
    `fresh_rows`, itself built only from `active_entries`, which
    collect_history_shard read from `manifest_store.read_shard(shard)`
    earlier in this same call) -- so no shard-membership lookup is needed
    here, unlike _patch_manifest_with_new_videos_if_configured's own
    per-video shard_for_video grouping in collection.main.

    Uses patch_shard's bounded-retry read-modify-write (S3 If-Match/
    If-None-Match), not an unconditional overwrite of the whole shard: the
    only other writer that can ever touch this same shard is discovery,
    adding brand-new videos this shard has never seen before -- a disjoint
    set of video_ids from the ones being patched here, but still a
    concurrent writer to the same S3 object under the rare EventBridge
    retry-collision scenario (see the third-pass report's own race
    analysis), so a plain read-modify-write without this protection could
    silently lose one side's update.

    A video_id in `updates` that (impossibly, absent a bug elsewhere) isn't
    present in the shard being patched is simply left unmatched -- never
    inserted as a new entry here; only
    _patch_manifest_with_new_videos_if_configured ever adds a brand-new
    manifest entry.

    A start carrying a backfill run id is checked against Video Master again on every attempt (see _manifest_start), and the shard is written only while it
    is still the version read before that check. The rollback writes every shard it removes from, so a patch built on a read made before a removal is
    rejected and rebuilt. A completion lifecycle removing only the run id after that read can still leave the old id beside the unchanged date.
    """
    updates_by_video = {video.video_id: video for video in updates}
    reread = getattr(video_master_store, "get_video_consistent", None) or video_master_store.get_video

    def _apply(entries: list[ManifestEntry]) -> list[ManifestEntry]:
        patched: list[ManifestEntry] = []
        for entry in entries:
            written = updates_by_video.get(entry.video_id)
            if written is not None:
                start, backfill_run = _manifest_start(entry, written, reread)
                entry = replace(
                    entry,
                    activity_state=written.activity_state,
                    content_type=written.content_type,
                    live_status=written.live_status,
                    actual_start_at=start,
                    actual_start_backfill_run=backfill_run,
                )
            patched.append(entry)
        return patched

    patch_shard(manifest_store, shard, _apply)


def _parse_observed_at(value: str) -> datetime:
    """Parse an observed_at/last_checked_at timestamp for monotonic comparison, using this
    repository's existing convention for this exact pair of fields (tracking_schedule.py's
    `_growth_per_day`): `.replace("Z", "+00:00")` before `datetime.fromisoformat`, so a
    "Z"-suffixed UTC timestamp and an explicit-offset timestamp compare correctly as
    timezone-aware datetimes instead of as opaque, not-safely-orderable strings.
    """
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _validate_shard(shard: int) -> None:
    """Reject anything outside the fixed [0, HISTORY_SHARD_COUNT) shard space up front.

    `daily_history_key`/`manifest_key` already reject an out-of-range shard
    deep inside their own S3 key construction, but only after a caller has
    already done other setup work (building a YouTube client, loading
    Creator Master) — checking here (and in
    history_worker_handler.lambda_handler, before any of that) fails before
    any of it happens.
    """
    if isinstance(shard, bool) or not isinstance(shard, int) or not 0 <= shard < HISTORY_SHARD_COUNT:
        raise ValueError(f"shard must be an integer within [0, {HISTORY_SHARD_COUNT}), got {shard!r}")


def _reject_wrong_shard_entries(entries, *, shard: int) -> None:
    """Fail fast on a manifest shard that's obviously corrupt: any entry whose own
    deterministic shard doesn't match the shard object it was read from. Checked
    against every entry (not just active ones) — a misplaced inactive entry is
    still evidence the manifest itself is wrong, not just stale."""
    wrong_shard = [entry.video_id for entry in entries if shard_for_video(entry.video_id) != shard]
    if wrong_shard:
        raise ValueError(f"Manifest shard {shard:02d} contains misplaced videos: {sorted(wrong_shard)}")

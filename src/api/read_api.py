"""Read API request handling (Roadmap 3.4/4.1): validate a query, compute
growth, subscriber leaderboard, or video ranking, normalize a response.

Pure request-handling logic, wired to real storage — but with no AWS Lambda
or API Gateway dependency of its own, matching lambda_handler.py's pattern
(Roadmap 2.2): this module is the part that's fully testable locally, and an
actual Lambda entry point/API Gateway route in front of it is a deployment
step, not additional logic. `get_video_growth` mirrors a single-video growth
lookup.

R9 (org-trending retirement): `get_creator_trending`/`get_organization_
trending` (the old cross-creator/org-wide "trending" product, `GET
/creators/{creatorId}/trending`/`GET /organizations/{organization}/trending`)
and their supporting helpers (`_cached_trending`/`_cached_or_archived`,
`parse_organization`/`parse_ranking_type`, the already-dead `_compute_growth_
results`/`_load_videos_for_creators`/`_trending_response`/`_ranked_entry_to_
dict`/`_aggregate_last_updated_at`, `TrendingNotReadyError`) were removed
here once their production frontend consumer was migrated to the two
surviving ranking products (`get_subscriber_leaderboard`, `get_video_
ranking`) and the routes themselves were retired from api_handler.py/
terraform/api_gateway.tf.

`earliest_available_date` uses each video's own Video.discovered_at (Roadmap
1.5/2.3) when present, falling back to the global
view_growth_analytics.COLLECTION_START_DATE only for a Video Master record
written before that field existed. This keeps a video onboarded
significantly after project start (Roadmap 3.1's hololive EN/ID/VSPO EN
example, onboarded 2026-08-31) correctly reported `not_available` for dates
before its own onboarding, rather than the less precise `pending`.
"""

from __future__ import annotations

import json

import os
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from api.holodex_client import holodex_get
from api.holodex_normalization import normalize_holodex_live_response
from api.livestream_classification import classify_unclassified_upcoming
from api.provisional_discoveries import discovery_times_for, is_unclassified_provisional, with_provisional_discoveries
from tracking.creator_master import (
    Creator,
    is_historical_data_unavailable,
    is_live_status_polling_eligible,
    load_creators,
)
from analytics.subscriber_ranking import GROWTH_PERIODS, VALID_SUBSCRIBER_ORGANIZATIONS
from stores.subscriber_ranking_store import S3SubscriberRankingStore
from analytics.video_ranking import CONTENT_TYPE_SCOPE_ALL as VIDEO_RANKING_CONTENT_TYPE_ALL
from analytics.video_ranking import LIVE_STATUS_SCOPE_ALL, VALID_LIVE_STATUS_SCOPES, row_matches_live_status
from analytics.video_ranking import TOPIC_SCOPE_ALL as VIDEO_RANKING_TOPIC_ALL
from analytics.video_ranking import VALID_CONTENT_TYPE_SCOPES as VALID_VIDEO_RANKING_CONTENT_TYPES
from analytics.video_ranking import TOTAL_METRIC as VIDEO_RANKING_TOTAL_METRIC
from analytics.video_ranking import VALID_METRICS as VALID_VIDEO_RANKING_METRICS
from analytics.video_ranking import VALID_TOPIC_SCOPES as VALID_VIDEO_RANKING_TOPICS
from analytics.video_ranking import CONTENT_TYPE_SHORT as VIDEO_RANKING_CONTENT_TYPE_SHORT
from analytics.video_ranking import rank_video_rows
from search.video_search import VALID_SEARCH_SORTS as VALID_VIDEO_SEARCH_SORTS
from search.video_search import search_creator_video_rows
from stores import creator_milestones_store
from stores.video_ranking_store import S3VideoRankingStore
from tracking.video_master import VALID_LIVE_STATUSES, Video, normalize_actual_start
from tracking.video_master import is_known_non_livestream
from tracking.video_topics import OTHER_TOPIC, classify_video_topic
from analytics.view_growth_analytics import (
    COLLECTION_START_DATE,
    PERIOD_DAYS,
    GrowthResult,
    InvalidTimeZoneError,
    calculate_growth,
    comparison_date,
    validate_time_zone,
)

if os.environ.get("YOBI_STORAGE_BACKEND") == "dynamodb":
    from stores.dynamodb_store import get_snapshot, get_video, get_videos, set_video_classification
else:
    from stores.snapshot_store import get_snapshot
    from tracking.video_master import get_video, get_videos

    set_video_classification = None  # the local JSON store has no targeted classification write

# The scheduled collection/ranking pipeline (history_worker.py/
# ranking_reducer.py) only ever computes/persists results for this time
# zone's own day boundary -- an omitted reportDate (get_subscriber_
# leaderboard/get_video_ranking) resolves "today" against this zone.
CANONICAL_CACHE_TIME_ZONE = "Asia/Tokyo"


class ClientError(ValueError):
    """A clean, safe-to-surface 4xx error for a malformed/invalid request.

    Every query parameter is untrusted input from a public URL (Roadmap
    3.4): this is raised instead of letting a malformed value reach any
    parsing/lookup code that could otherwise raise an unhandled exception
    (crashing the Lambda) or leak an internal stack trace. Applies equally
    to a genuine typo, an automated scanner probing the endpoint, or a
    deliberate attempt to break the parser.
    """


class VideoNotFoundError(ClientError):
    """Raised when the requested videoId does not exist in Video Master."""


class ScopeNotFoundError(ClientError):
    """Raised when a requested creatorId doesn't resolve to a real, current-member
    creator -- get_recent_streams checks this against Creator Master
    (is_current_member_eligible) before ever calling Holodex, so an unknown or
    ineligible creatorId gets a clean 404 instead of an empty result
    indistinguishable from "this real creator just has no archives right now."
    """


class HistoricalDataUnavailableError(ClientError):
    """Raised when a real creator's historical catalog source is known to be unavailable
    (tracking.creator_master.HISTORICAL_DATA_UNAVAILABLE_CREATOR_IDS) and no result exists.

    A permanent data-availability fact, not a transient server state, so api_handler.py maps it to a 404 with
    "code": "HISTORICAL_DATA_UNAVAILABLE" instead of the 503 RANKING_NOT_READY a genuine "not computed yet" gets.
    """


def _raise_no_result(creator_id: str, message: str) -> None:
    """Raise the right error for a per-creator read with no persisted result for any candidate date: the 404
    data-unavailable condition for a creator whose source is known to be unavailable, otherwise RANKING_NOT_READY.
    Only ever called when no result exists -- a stored result is always served, whoever the creator is."""
    if is_historical_data_unavailable(creator_id):
        raise HistoricalDataUnavailableError(f"Historical data for creatorId={creator_id!r} is unavailable")
    raise RankingNotReadyError(message)


class RankingNotReadyError(Exception):
    """Raised by a cache-only endpoint (get_subscriber_leaderboard/get_video_
    ranking) on a genuine result miss for an otherwise valid, existing
    scope/period/reportDate.

    Deliberately not a ClientError subclass: the request is well-formed and
    the scope is real — the server just hasn't computed today's ranking for
    it yet (or this reportDate is outside the pipeline's own retention).
    Never a signal to fall back to live computation — these endpoints have
    no live fallback at all. api_handler.py maps this to a 503 with a
    machine-readable "code": "RANKING_NOT_READY".
    """


def parse_report_date(raw: Any) -> date:
    """Validate and parse a reportDate query parameter into a real calendar date.

    Python 3.11+'s date.fromisoformat() also accepts non-canonical ISO 8601
    forms this API does not — a bare "20260901" (no dashes) or an ISO
    week-date like "2026-W01-1" both parse without error. Round-tripping
    through isoformat() rejects anything that isn't exactly YYYY-MM-DD, since
    this value is untrusted public-URL input and the contract is that exact
    format, not "anything date.fromisoformat happens to accept".
    """
    if not isinstance(raw, str) or not raw:
        raise ClientError("reportDate is required and must be a string in YYYY-MM-DD format")
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        raise ClientError(f"reportDate is not a valid YYYY-MM-DD date: {raw!r}") from None
    if parsed.isoformat() != raw:
        raise ClientError(f"reportDate must be in canonical YYYY-MM-DD format: {raw!r}")
    return parsed


def parse_time_zone(raw: Any) -> str:
    """Validate a timeZone query parameter is a real IANA zone name, returning it unchanged."""
    if not isinstance(raw, str) or not raw:
        raise ClientError("timeZone is required and must be a non-empty IANA zone name string")
    try:
        validate_time_zone(raw)
    except InvalidTimeZoneError:
        raise ClientError(f"timeZone is not a valid IANA time zone: {raw!r}") from None
    return raw


def parse_period(raw: Any) -> str:
    """Validate a period query parameter is one of the supported 1d/7d/30d values."""
    if not isinstance(raw, str) or raw not in PERIOD_DAYS:
        raise ClientError(f"period must be one of {sorted(PERIOD_DAYS)}, got {raw!r}")
    return raw


# Roadmap 5.3's "abuse containment": every real videoId/creatorId/organization
# value in this project is a short human- or YouTube-assigned identifier (a
# YouTube video/channel ID is ~11-24 characters; a creator/org slug is
# shorter still) — nothing legitimate is anywhere near this long. Rejecting
# an oversized value here is cheap input hygiene against a client sending a
# multi-kilobyte garbage string as one of these identifiers, before it can
# reach a string comparison/log line/downstream lookup sized to it.
MAX_IDENTIFIER_LENGTH = 128


def parse_video_id(raw: Any) -> str:
    """Validate a videoId query parameter is a non-empty string of a plausible length."""
    if not isinstance(raw, str) or not raw:
        raise ClientError("videoId is required and must be a non-empty string")
    if len(raw) > MAX_IDENTIFIER_LENGTH:
        raise ClientError(f"videoId must be at most {MAX_IDENTIFIER_LENGTH} characters, got {len(raw)}")
    return raw


def parse_creator_id(raw: Any) -> str:
    """Validate a creatorId query parameter is a non-empty string of a plausible length.

    Actual existence is checked against Creator Master by the caller (a
    syntactically valid but unknown creatorId is a separate ClientError),
    not hardcoded here.
    """
    if not isinstance(raw, str) or not raw:
        raise ClientError("creatorId is required and must be a non-empty string")
    if len(raw) > MAX_IDENTIFIER_LENGTH:
        raise ClientError(f"creatorId must be at most {MAX_IDENTIFIER_LENGTH} characters, got {len(raw)}")
    return raw


# R5: the subscriber leaderboard's own metric enum, distinct from
# parse_period's video-ranking 1d/7d/30d (no shared validator) -- "total"
# has no video-ranking analog at all.
SUBSCRIBER_METRIC_TOTAL = "total"
_VALID_SUBSCRIBER_METRICS = (SUBSCRIBER_METRIC_TOTAL,) + GROWTH_PERIODS


def parse_subscriber_metric(raw: Any) -> str:
    """Validate a required metric query parameter for the subscriber
    leaderboard: exactly one of "total"/"1d"/"7d"/"30d" -- the literal R4
    canonical-result key, so no separate mapping/translation table is
    needed between the query value and which section of the persisted
    result to read.
    """
    if not isinstance(raw, str) or raw not in _VALID_SUBSCRIBER_METRICS:
        raise ClientError(f"metric must be one of {sorted(_VALID_SUBSCRIBER_METRICS)}, got {raw!r}")
    return raw


# "all" is not one of R2's own VALID_SUBSCRIBER_ORGANIZATIONS ("vspo"/
# "hololive" -- real, data-driven organization values) -- it is this read
# API's own filter keyword for "no organization filter", made an explicit,
# spellable value here since R5's own contract names it (ALL/VSPO/Hololive)
# as one of exactly three supported values, not "absent vs present".
SUBSCRIBER_ORGANIZATION_ALL = "all"


def parse_subscriber_organization(raw: Any) -> str:
    """Validate an optional organization filter for the subscriber
    leaderboard: "all" (default; case-insensitive) or one of R2's own
    VALID_SUBSCRIBER_ORGANIZATIONS ("vspo"/"hololive") -- never a silently
    coerced or invented third value. Case-insensitive because this is a
    closed set of exactly three spellable values, the same reasoning
    parse_period already applies to its own fixed enum.
    """
    if raw is None or raw == "":
        return SUBSCRIBER_ORGANIZATION_ALL
    if not isinstance(raw, str):
        raise ClientError(f"organization must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized == SUBSCRIBER_ORGANIZATION_ALL or normalized in VALID_SUBSCRIBER_ORGANIZATIONS:
        return normalized
    raise ClientError(
        f"organization must be one of {SUBSCRIBER_ORGANIZATION_ALL!r} or "
        f"{sorted(VALID_SUBSCRIBER_ORGANIZATIONS)}, got {raw!r}"
    )


def parse_video_ranking_metric(raw: Any) -> str:
    """Validate a required metric query parameter for the per-creator video
    ranking: exactly one of "total"/"1d"/"7d"/"30d" -- mirrors
    parse_subscriber_metric's own reasoning (the literal canonical-result
    key, no separate mapping table needed)."""
    if not isinstance(raw, str) or raw not in VALID_VIDEO_RANKING_METRICS:
        raise ClientError(f"metric must be one of {sorted(VALID_VIDEO_RANKING_METRICS)}, got {raw!r}")
    return raw


def parse_video_ranking_topic(raw: Any) -> str:
    """Validate an optional topic filter for the per-creator video ranking:
    "all" (default; case-insensitive) or one of the canonical topic ids
    (tracking.video_topics.TOPIC_IDS) -- mirrors parse_subscriber_
    organization's own closed-enum reasoning."""
    if raw is None or raw == "":
        return VIDEO_RANKING_TOPIC_ALL
    if not isinstance(raw, str):
        raise ClientError(f"topic must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in VALID_VIDEO_RANKING_TOPICS:
        return normalized
    raise ClientError(f"topic must be one of {sorted(VALID_VIDEO_RANKING_TOPICS)}, got {raw!r}")


def parse_exclude_shorts(raw: Any) -> bool:
    """Validate the optional, additive `excludeShorts` flag of the per-creator video endpoints: absent/empty/"false"
    (case-insensitive) = off, "true" = drop contentType="short" rows after every other filter. It never changes what
    contentType means: contentType=all alone still returns every row, and contentType=short with excludeShorts=true is
    simply empty."""
    if raw is None or raw == "":
        return False
    if not isinstance(raw, str):
        raise ClientError(f"excludeShorts must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in {"true", "false"}:
        return normalized == "true"
    raise ClientError(f"excludeShorts must be 'true' or 'false', got {raw!r}")


def parse_video_ranking_content_type(raw: Any) -> str:
    """Validate an optional contentType filter for the per-creator video
    ranking: "all" (default; case-insensitive) or one of the canonical
    content-type ids (tracking.video_master.VALID_CONTENT_TYPES) -- mirrors
    parse_video_ranking_topic's own closed-enum reasoning. A separate
    parameter from `topic`: delivery format (live archive vs. upload) is an
    independent dimension from game/genre, never folded into the same enum."""
    if raw is None or raw == "":
        return VIDEO_RANKING_CONTENT_TYPE_ALL
    if not isinstance(raw, str):
        raise ClientError(f"contentType must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in VALID_VIDEO_RANKING_CONTENT_TYPES:
        return normalized
    raise ClientError(f"contentType must be one of {sorted(VALID_VIDEO_RANKING_CONTENT_TYPES)}, got {raw!r}")


# No real page of trending results is ever this deep (Roadmap 5.3's
# "bounded reads only" for public routes) — a caller asking for more is
# almost certainly a mistake or a probe, not a legitimate UI need.
MAX_LIMIT = 100


def parse_limit(raw: Any) -> int | None:
    """Validate an optional limit query parameter is a positive integer at most MAX_LIMIT, or None if absent."""
    if raw is None or raw == "":
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClientError(f"limit must be a positive integer, got {raw!r}") from None
    if isinstance(raw, bool) or value <= 0:
        raise ClientError(f"limit must be a positive integer, got {raw!r}")
    if value > MAX_LIMIT:
        raise ClientError(f"limit must be at most {MAX_LIMIT}, got {value!r}")
    return value


def get_video_growth(query: dict[str, Any]) -> dict[str, Any]:
    """Validate a raw analytics query and return its normalized Roadmap 3.4 response.

    `query` is the untrusted request as a plain dict of string values (e.g.
    API Gateway's queryStringParameters) with at least `videoId`,
    `reportDate`, `timeZone`, and `period`. Raises ClientError/
    VideoNotFoundError for anything invalid; a caller maps those to an HTTP
    4xx response rather than letting them propagate as a 500.
    """
    video_id = parse_video_id(query.get("videoId"))
    report_date = parse_report_date(query.get("reportDate"))
    time_zone = parse_time_zone(query.get("timeZone"))
    period = parse_period(query.get("period"))

    video = get_video(video_id)
    if video is None:
        raise VideoNotFoundError(f"No video found for videoId {video_id!r}")

    comp_date = comparison_date(report_date, period)
    result = calculate_growth(
        video_id=video_id,
        report_date=report_date,
        period=period,
        latest_snapshot=get_snapshot(video_id, report_date),
        comparison_snapshot=get_snapshot(video_id, comp_date),
        earliest_available_date=_earliest_available_date_for(video),
    )

    return _to_response(result, video=video, creator=_find_creator(video.creator_id), time_zone=time_zone)


def _today_in_canonical_time_zone() -> date:
    """Today's date in the cache's own canonical time zone (Asia/Tokyo) —
    the same "now in Asia/Tokyo" convention execution_lock.
    canonicalize_report_date falls back to when a daily execution's own
    input carries no explicit `date`, reused here for a reportDate query
    parameter that was simply omitted."""
    return datetime.now(ZoneInfo(CANONICAL_CACHE_TIME_ZONE)).date()


def get_subscriber_leaderboard(query: dict[str, Any]) -> dict[str, Any]:
    """Read-only view over the R4 subscriber-leaderboard S3 result (R5):
    ALL/VSPO/Hololive organization filter x Total Subscribers/1d/7d/30d
    growth metric, all derived in memory from the ONE persisted canonical
    result for a report date — never a second/duplicated per-organization
    or per-metric object (R4's own explicit scope; see
    stores.subscriber_ranking_store).

    `query` needs `metric`; `organization` and `reportDate` are optional.
    Mirrors `GET /subscribers/leaderboard?metric=7d&organization=vspo`.

    An explicit reportDate is an exact-date lookup only, no fallback: if
    that one date has no persisted result, this raises RankingNotReadyError
    regardless of what any other date holds (R5's own scope — never a
    nearest-date fallback for a historical request).

    An omitted reportDate means "the latest available result", reusing
    _leaderboard_report_dates/LATEST_REPORT_LOOKBACK_DAYS exactly as-is —
    not a new mechanism (see that constant's own comment for why an omitted
    date needs a lookback at all). This was previously reasoned unnecessary
    here on the theory that R4's own ranking-result build "runs early in the
    day"; that reasoning was wrong. R3/R4's subscriber snapshot+ranking hook
    runs inside the daily_history Step Functions execution's
    AcquireExecutionLock branch, and that whole execution only ever starts
    once per day at 18:00 Asia/Tokyo (terraform/eventbridge.tf's
    aws_scheduler_schedule.daily_collection, cron(0 18 * * ? *)). So for the
    entire day before that day's execution runs, "today"'s subscriber-
    ranking object genuinely does not exist yet — the same pre-collection
    window an omitted reportDate always has to handle. The response's own
    `reportDate` below is always the actual
    persisted result's date (R4's own reportDate field), never the
    request's default/omitted date, so a caller can always tell which day's
    result it actually got.

    A missing result for every candidate date is RankingNotReadyError (503,
    code="RANKING_NOT_READY") — a well-formed request for a real, supported
    metric/organization that just hasn't been computed/persisted yet, the
    exact same shape every other cache-only endpoint in this module already
    uses for "not yet computed", never a fabricated empty leaderboard.

    expectedCreatorCount/observedCreatorCount/missingCreatorCount are
    returned exactly as R4 computed them (against the full roster) — not
    recomputed per organization filter. R4's own persisted result carries
    only one, whole-roster completeness measurement; deriving an
    organization-scoped variant would be a new calculation this endpoint
    does not have the data to perform safely (it would require re-deriving
    which roster creators belong to the filtered organization and cross-
    referencing D0's raw rows, information R4's own result does not carry)
    and is not part of R5's stated response contract.
    """
    metric = parse_subscriber_metric(query.get("metric"))
    organization = parse_subscriber_organization(query.get("organization"))
    report_dates = _leaderboard_report_dates(query.get("reportDate"))

    store = S3SubscriberRankingStore.from_environment_or_default()
    result = None
    for candidate_date in report_dates:
        result = store.read_result(candidate_date)
        if result is not None:
            break
    if result is None:
        raise RankingNotReadyError(
            f"Subscriber leaderboard for metric={metric!r} organization={organization!r} "
            f"reportDate={report_dates[0].isoformat()!r} is not yet computed"
        )

    section = result[metric]
    rows = section["rows"]
    ineligible = section["ineligible"]
    if organization != SUBSCRIBER_ORGANIZATION_ALL:
        rows = _filter_and_rerank_subscriber_rows(rows, organization)
        ineligible = _filter_subscriber_ineligible(ineligible, organization)

    return {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "organization": organization,
        "metric": metric,
        "expectedCreatorCount": result["expectedCreatorCount"],
        "observedCreatorCount": result["observedCreatorCount"],
        "missingCreatorCount": result["missingCreatorCount"],
        "rows": rows,
        "ineligible": ineligible,
    }


def _filter_and_rerank_subscriber_rows(rows: list[dict[str, Any]], organization: str) -> list[dict[str, Any]]:
    """The JSON-dict analog of analytics.subscriber_ranking.filter_by_organization,
    applied to an already-persisted R4 result's rows instead of an in-memory
    dataclass list: filtering an already-sorted-by-key sequence preserves
    that same relative order for the retained subsequence (R2's own sorted-
    subsequence proof), so this only ever re-numbers rank starting from 1 —
    never re-sorts by any other field, and never re-derives percentageGrowth
    or any other value."""
    filtered = [row for row in rows if row.get("organization") == organization]
    return [{**row, "rank": rank} for rank, row in enumerate(filtered, start=1)]


def _filter_subscriber_ineligible(ineligible: dict[str, str], organization: str) -> dict[str, str]:
    """Filter an R4 result's ineligible diagnostics to one organization, using
    the authoritative Creator Master registry (_find_creator) to look up
    each ineligible creatorId's real organization — never guessed from the
    creatorId string or its own ineligibility reason. A creatorId Creator
    Master doesn't recognize at all (e.g. one R2 itself already reported as
    creator_not_in_roster) is excluded from every organization-filtered
    view: there is no authoritative organization to attribute it to, so it
    must never leak into a VSPO/Hololive-filtered response (it still
    appears under organization="all", the unfiltered view)."""
    filtered: dict[str, str] = {}
    for creator_id, reason in ineligible.items():
        creator = _find_creator(creator_id)
        if creator is not None and creator.organization == organization:
            filtered[creator_id] = reason
    return filtered


def get_video_ranking(query: dict[str, Any]) -> dict[str, Any]:
    """Read-only view over the video-ranking Phase C per-creator S3 result:
    total (lifetime view count) or 1d/7d/30d growth, optionally filtered by
    topic (game/genre) and/or contentType (live archive vs. upload -- an
    independent dimension from topic), all derived in memory from the ONE
    persisted canonical row set for a creator/report date (Phase C storage
    correction: one row per video, never four separately ranked/duplicated
    row sets). Mirrors
    `GET /creators/{creatorId}/videos/ranking?metric=7d&topic=valorant&contentType=live`.

    Videos never rank across creators (video-ranking's own core product
    rule): this only ever reads the one S3 object already scoped to
    `creatorId` (stores.video_ranking_store keys by creator), never another
    creator's own result.

    An explicit reportDate is an exact-date lookup only, no fallback — same
    contract as get_subscriber_leaderboard. An omitted reportDate reuses
    that same function's own bounded latest-result lookback
    (_leaderboard_report_dates/LATEST_REPORT_LOOKBACK_DAYS), not a second
    mechanism.

    A missing result for every candidate date is RankingNotReadyError (503,
    code="RANKING_NOT_READY") — the same shape every other cache-only
    endpoint in this module already uses for "not yet computed".

    Reads the S3 result only: no VideoMaster Scan, no per-creator-catalog
    live query, no per-video DynamoDB enrichment, no write-on-request. Query params:
    metric (total|1d|7d|30d), topic, contentType and liveStatus (same values as
    GET /creators/{creatorId}/videos/recent), limit (max 100). Always ONE creator's own
    videos, filtered (topic -> contentType -> liveStatus) BEFORE ranking and limit. Topic
    filtering, metric selection, and ranking/sorting are all performed here,
    at read time, over the one persisted canonical row set — see
    analytics.video_ranking.rank_video_rows.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    metric = parse_video_ranking_metric(query.get("metric"))
    topic = parse_video_ranking_topic(query.get("topic"))
    content_type = parse_video_ranking_content_type(query.get("contentType"))
    live_status = parse_recent_creator_videos_live_status(query.get("liveStatus"))
    exclude_shorts = parse_exclude_shorts(query.get("excludeShorts"))
    limit = parse_limit(query.get("limit")) or MAX_LIMIT
    report_dates = _leaderboard_report_dates(query.get("reportDate"))

    creator = _find_creator(creator_id)
    if creator is None:
        raise ClientError(f"No creator found for creatorId {creator_id!r}")

    store = S3VideoRankingStore.from_environment_or_default()
    result = None
    for candidate_date in report_dates:
        result = store.read_result(candidate_date, creator_id)
        if result is not None:
            break
    if result is None:
        _raise_no_result(
            creator_id,
            f"Video ranking for creatorId={creator_id!r} metric={metric!r} topic={topic!r} "
            f"contentType={content_type!r} liveStatus={live_status!r} "
            f"reportDate={report_dates[0].isoformat()!r} is not yet computed",
        )

    # creator -> topic -> contentType -> liveStatus -> rank -> limit (rank_video_rows filters first, then ranks).
    creator_rows = [row for row in result["videos"] if row.get("creatorId") == creator_id]
    rows = rank_video_rows(
        creator_rows, metric=metric, topic=topic, content_type=content_type, live_status=live_status, exclude_shorts=exclude_shorts
    )[:limit]

    return {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "creatorId": creator_id,
        "metric": metric,
        "topic": topic,
        "contentType": content_type,
        "liveStatus": live_status,
        "rows": rows,
    }


# GET /creators/{creatorId}/videos/recent's own limit -- deliberately its own
# constant, not parse_limit/MAX_LIMIT (that pair backs /videos/ranking's page
# sizing, up to 100 rows of a metric-ranked list) and not RECENT_STREAMS_
# DEFAULT_LIMIT/RECENT_STREAMS_MAX_LIMIT (that pair is GET /recent-streams'
# own Holodex-sourced constant, an unrelated data source). Same product need
# as /recent-streams though (Home's "Latest Live" archive row never needs
# more than ~5 slots), so the same small bound.
RECENT_CREATOR_VIDEOS_DEFAULT_LIMIT = 4
RECENT_CREATOR_VIDEOS_MAX_LIMIT = 20


def parse_recent_creator_videos_limit(raw: Any) -> int:
    """Validate an optional limit query parameter for GET /creators/{creatorId}/videos/recent:
    a positive integer at most RECENT_CREATOR_VIDEOS_MAX_LIMIT, defaulting to
    RECENT_CREATOR_VIDEOS_DEFAULT_LIMIT when absent -- mirrors parse_recent_streams_limit's
    own reasoning for the equivalent Holodex-sourced endpoint."""
    if raw is None or raw == "":
        return RECENT_CREATOR_VIDEOS_DEFAULT_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClientError(f"limit must be a positive integer, got {raw!r}") from None
    if isinstance(raw, bool) or value <= 0:
        raise ClientError(f"limit must be a positive integer, got {raw!r}")
    if value > RECENT_CREATOR_VIDEOS_MAX_LIMIT:
        raise ClientError(f"limit must be at most {RECENT_CREATOR_VIDEOS_MAX_LIMIT}, got {value!r}")
    return value


# Same "all" + closed-enum shape as contentType/topic, but a further
# breakdown WITHIN contentType="live" only -- see tracking.video_master.
# VALID_LIVE_STATUSES. Deliberately its own filter, independent of
# contentType and composable with it (contentType=live&liveStatus=completed
# is exactly Home's own "archives only, never the active/upcoming stream"
# need) -- never folded into VALID_VIDEO_RANKING_CONTENT_TYPES.
VALID_RECENT_CREATOR_VIDEOS_LIVE_STATUSES = VALID_LIVE_STATUS_SCOPES  # shared with get_video_ranking

# GET /creators/{creatorId}/videos/recent's own sort order (Home Oshi Videos 最新上架 / 最舊上架).
RECENT_CREATOR_VIDEOS_SORT_NEWEST = "newest"
RECENT_CREATOR_VIDEOS_SORT_OLDEST = "oldest"
VALID_RECENT_CREATOR_VIDEOS_SORTS = frozenset({RECENT_CREATOR_VIDEOS_SORT_NEWEST, RECENT_CREATOR_VIDEOS_SORT_OLDEST})


def parse_recent_creator_videos_sort(raw: Any) -> str:
    """Validate the optional sort parameter: "newest" (default) or "oldest", case-insensitive."""
    if raw is None or raw == "":
        return RECENT_CREATOR_VIDEOS_SORT_NEWEST
    if not isinstance(raw, str):
        raise ClientError(f"sort must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in VALID_RECENT_CREATOR_VIDEOS_SORTS:
        return normalized
    raise ClientError(f"sort must be one of {sorted(VALID_RECENT_CREATOR_VIDEOS_SORTS)}, got {raw!r}")


def parse_recent_creator_videos_live_status(raw: Any) -> str:
    """Validate an optional liveStatus filter for GET /creators/{creatorId}/videos/recent:
    "all" (default; case-insensitive) or one of "upcoming"/"live"/"completed"
    (tracking.video_master.VALID_LIVE_STATUSES) -- mirrors parse_video_ranking_
    content_type's own closed-enum reasoning."""
    if raw is None or raw == "":
        return LIVE_STATUS_SCOPE_ALL
    if not isinstance(raw, str):
        raise ClientError(f"liveStatus must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in VALID_RECENT_CREATOR_VIDEOS_LIVE_STATUSES:
        return normalized
    raise ClientError(
        f"liveStatus must be one of {sorted(VALID_RECENT_CREATOR_VIDEOS_LIVE_STATUSES)}, got {raw!r}"
    )


_NEW_CONTENT_GROUP_BY_CONTENT_TYPE = {"upload": "videos", "live": "livestreams"}


def parse_recent_creator_videos_new_since(raw: Any) -> datetime | None:
    """Validate the optional newSince parameter: the client's exact first-visit instant (ISO 8601 with a UTC offset), else None when absent."""
    if raw is None or raw == "":
        return None
    since = _parse_utc_timestamp(raw)
    if since is None:
        raise ClientError("newSince must be an ISO 8601 timestamp with a UTC offset, e.g. 2026-09-30T12:00:00Z")
    return since


def _recent_creator_videos_new_content(ordered: list[dict[str, Any]], since: datetime, now: datetime) -> dict[str, Any]:
    """The NEW-eligible part of the FULL filtered+ordered set, exact and uncapped, as counts plus compact id lists.

    Eligible = AWS first discovered (the row's `discoveredAt`, never `publishedAt`) in [since, now], so a long-published video discovered
    after the user's first visit is NEW, and one discovered before it is not. A row with no usable `discoveredAt` is not eligible: that
    time is never invented. A completed YouTube Premiere is the one exception: it is announced (and so discovered) long before its replay can be
    watched, so its row carries `archiveAvailableAt` (when the lifecycle verified the archive available) and THAT time decides eligibility instead.
    A visitor whose first visit fell between the announcement and the archive therefore still gets the replay as NEW. Each videoId is counted once. `contentType` is only read, never changed: upload -> videos, live -> livestreams,
    anything else (no contentType yet) -> unclassified.

    Work is in memory over rows this request already loaded -- no extra S3 or DynamoDB read, no per-user write. The ids go out as one
    comma-joined string per group (about 12 bytes each, bounded by the catalog size that was already read) instead of video objects: the
    browser's own seen set decides which of them are still unwatched, so the unwatched count stays exact with no cap.
    """
    groups: dict[str, list[str]] = {"videos": [], "livestreams": [], "unclassified": []}
    seen: set[str] = set()
    for row in ordered:
        video_id = row["videoId"]
        discovered = _parse_utc_timestamp(row.get("archiveAvailableAt")) or _parse_utc_timestamp(row.get("discoveredAt"))
        # An announced Premiere (a provisional row with a scheduled start, no contentType and no confirmed archive yet) is not a watchable video yet: it joins the NEW
        # eligibility only once its archive is confirmed (archiveAvailableAt), never from its announcement.
        announced = bool(row.get("provisional") and row.get("scheduledStart") and not row.get("contentType") and not row.get("archiveAvailableAt"))
        if announced or video_id in seen or "," in video_id or discovered is None or discovered < since or discovered > now:
            continue
        seen.add(video_id)
        groups[_NEW_CONTENT_GROUP_BY_CONTENT_TYPE.get(row.get("contentType"), "unclassified")].append(video_id)
    return {
        "since": since.isoformat(),
        "counts": {name: len(ids) for name, ids in groups.items()},
        "videoIds": ",".join(groups["videos"]),
        "livestreamIds": ",".join(groups["livestreams"]),
        "unclassifiedIds": ",".join(groups["unclassified"]),
    }


def get_recent_creator_videos(query: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """`GET /creators/{creatorId}/videos/recent`: one creator's own videos,
    newest-published first (or oldest first with `sort=oldest`), optionally filtered by
    `topic`, contentType and liveStatus -- the Home Oshi Videos archive source. Query
    params: topic (all|apex|chatting|minecraft|other|sf6|singing|valorant), contentType
    (all|live|upload), liveStatus (all|archived|upcoming|live|completed; "archived" drops
    only still-upcoming/live-now streams), sort (newest|oldest), limit, offset. Filter
    order is creator -> topic -> contentType -> liveStatus -> sort -> offset/limit over the
    creator's whole persisted catalog, and "oldest" is a true ascending sort of that
    filtered set, never a reversed newest page. The
    counterpart to get_video_ranking (metric-ranked) over the exact same
    persisted S3 video-ranking result, for a caller that wants recency
    order instead of a ranking (Home's "Latest Live" archive row: contentType=
    live, newest first -- get_video_ranking has no sort mode for this at all,
    only metric-based ranking, and mixing a non-ranked "latest" mode into
    that endpoint would blur what a "rank" on a response row even means).

    Reads the S3 result only: no VideoMaster Scan, no per-creator-catalog
    live query, no per-video DynamoDB enrichment, no Holodex/YouTube call --
    identical read path and cost profile to get_video_ranking, since both
    read the exact same one-object-per-creator-per-report-date S3 result
    (stores.video_ranking_store keys by creator+date, never further
    partitioned by contentType/topic). This means one full GetObject of the
    creator's whole current catalog for that date either way -- filtering
    and pagination both happen in memory afterward, the same bounded-to-one-
    creator, single-request cost get_video_ranking already has today, not a
    new or more expensive pattern.

    contentType defaults to "all" (VIDEO_RANKING_CONTENT_TYPE_ALL), the same
    closed enum and parser get_video_ranking uses -- a specific filter (e.g.
    "live") excludes "upload" and a row with no persisted contentType at all
    (legacy/unclassified), never treating "unknown" as a match.

    liveStatus (also defaults to "all") is a SEPARATE, independent filter --
    contentType="live" alone includes upcoming/live/completed all together
    (it only reflects liveStreamingDetails presence, not lifecycle stage),
    so Home's own archive-only need (never duplicating the creator's current
    active/upcoming stream, which the Holodex-backed live path already owns)
    must additionally pass liveStatus="completed". Composable with
    contentType, never a replacement for it: contentType=live&liveStatus=
    completed together are what an archive-only caller sends.

    Ordering: publishedAt descending (ISO 8601 strings sort correctly as
    plain strings), videoId ascending as a deterministic tie-break for equal
    timestamps -- achieved by sorting twice and relying on Python's stable
    sort (ascending by videoId first, then descending by publishedAt), the
    same "assign order deterministically, never leave ties to insertion
    order" spirit as get_video_ranking's own (-metric, videoId) sort keys. A
    row with no publishedAt at all (should not happen for a real video, but
    never trusted blindly) sorts last, never fabricated as newest.

    hasMore is computed from the actual filtered+sorted set, not from the
    returned page's own length (get_recent_streams' own hasMore works
    differently because Holodex itself paginates upstream; here the whole
    per-creator result is already in memory, so hasMore = there is at least
    one more row after this page, computed directly rather than guessed from
    len(page) >= limit, which would be wrong whenever limit doesn't evenly
    divide the true remaining count).

    Optional `newSince` (the client's exact first-visit instant, ISO 8601 with a UTC offset) adds `newContent` to the response: exact
    counts and compact ids of ALL rows of the same filtered+ordered set first discovered between newSince and now (see
    _recent_creator_videos_new_content), so a client can count unwatched items beyond the page it loaded without another request.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    content_type = parse_video_ranking_content_type(query.get("contentType"))
    live_status = parse_recent_creator_videos_live_status(query.get("liveStatus"))
    exclude_shorts = parse_exclude_shorts(query.get("excludeShorts"))
    topic = parse_video_ranking_topic(query.get("topic"))
    sort = parse_recent_creator_videos_sort(query.get("sort"))
    limit = parse_recent_creator_videos_limit(query.get("limit"))
    offset = parse_offset(query.get("offset"))
    new_since = parse_recent_creator_videos_new_since(query.get("newSince"))
    report_dates = _leaderboard_report_dates(query.get("reportDate"))

    creator = _find_creator(creator_id)
    if creator is None:
        raise ClientError(f"No creator found for creatorId {creator_id!r}")

    store = S3VideoRankingStore.from_environment_or_default()
    result = None
    for candidate_date in report_dates:
        result = store.read_result(candidate_date, creator_id)
        if result is not None:
            break
    if result is None:
        _raise_no_result(
            creator_id,
            f"Recent videos for creatorId={creator_id!r} topic={topic!r} contentType={content_type!r} "
            f"liveStatus={live_status!r} reportDate={report_dates[0].isoformat()!r} is not yet computed",
        )

    # Filter order is creator -> topic -> contentType -> liveStatus -> sort -> offset/limit, all over the
    # creator's WHOLE persisted catalog, so a matching video is never lost to an earlier truncation.
    rows = [row for row in result["videos"] if row.get("creatorId") == creator_id]
    if not query.get("reportDate"):
        # Only the latest report is topped up with just-completed streams; an explicitly requested reportDate is a historical view and stays exactly as persisted.
        rows = _with_verified_completed_streams(rows, creator_id)
        rows = _with_provisional_discoveries(rows, creator_id, result.get("generatedAt"))
        # After the provisional rows are added, so an announced Premiere whose archive was confirmed long ago (its lifecycle record pruned) still gets its durable time.
        rows = _with_durable_premiere_archive_times(rows)
    if topic != VIDEO_RANKING_TOPIC_ALL:
        # A provisional row with no contentType yet belongs in ALL only: never in a topic tag (including 其他).
        rows = [row for row in rows if row.get("topic") == topic and not is_unclassified_provisional(row)]
    if content_type != VIDEO_RANKING_CONTENT_TYPE_ALL:
        rows = [row for row in rows if row.get("contentType") == content_type]
    if exclude_shorts:
        rows = [row for row in rows if row.get("contentType") != VIDEO_RANKING_CONTENT_TYPE_SHORT]
    if live_status != LIVE_STATUS_SCOPE_ALL:
        rows = [row for row in rows if row_matches_live_status(row, live_status)]
    by_video_id = sorted(rows, key=lambda row: row["videoId"])
    dated = [row for row in by_video_id if row.get("publishedAt")]
    undated = [row for row in by_video_id if not row.get("publishedAt")]
    # Two stable sorts (videoId ascending first) so equal timestamps order deterministically. "oldest"
    # is a true ascending sort of the full filtered set -- never a reversed newest page. A row with no
    # publishedAt sorts last in BOTH directions, never as the "oldest".
    if sort == RECENT_CREATOR_VIDEOS_SORT_OLDEST:
        ordered = sorted(dated, key=lambda row: row["publishedAt"]) + undated
    else:
        ordered = sorted(dated, key=lambda row: row["publishedAt"], reverse=True) + undated

    page = ordered[offset : offset + limit]
    videos = [
        {
            "videoId": row["videoId"],
            "creatorId": row["creatorId"],
            "topic": row["topic"],
            "contentType": row.get("contentType"),
            "liveStatus": row.get("liveStatus"),
            "currentViewCount": row["currentViewCount"],
            "title": row.get("title"),
            "thumbnailUrl": row.get("thumbnailUrl"),
            "publishedAt": row.get("publishedAt"),
            "discoveredAt": row.get("discoveredAt"),
            **({"archiveAvailableAt": row["archiveAvailableAt"]} if row.get("archiveAvailableAt") else {}),
            **({"provisional": True} if row.get("provisional") else {}),
            **({"scheduledStart": row["scheduledStart"]} if row.get("scheduledStart") else {}),
            **({"actualStartAt": row["actualStartAt"]} if row.get("actualStartAt") else {}),
        }
        for row in page
    ]

    response = {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "creatorId": creator_id,
        "topic": topic,
        "contentType": content_type,
        "liveStatus": live_status,
        "sort": sort,
        "videos": videos,
        "hasMore": offset + limit < len(ordered),
    }
    if new_since is not None:
        response["newContent"] = _recent_creator_videos_new_content(ordered, new_since, now or datetime.now(timezone.utc))
    return response


# F37 "On this day": the creator's videos whose LOCAL calendar date (in the requested zone) is the given month/day in an earlier year.
ON_THIS_DAY_MAX_ROWS = 500
# 2024 is a leap year, so "2/29" is a valid input; it simply matches no row in a non-leap year (the date does not exist there).
_ON_THIS_DAY_CALENDAR_YEAR = 2024


def parse_on_this_day_month_day(raw_month: Any, raw_day: Any) -> tuple[int, int]:
    """Validate the required month/day pair of GET .../videos/on-this-day (February 29 is accepted)."""
    if isinstance(raw_month, bool) or isinstance(raw_day, bool):
        raise ClientError("month and day must be integers")
    try:
        month, day = int(raw_month), int(raw_day)
        date(_ON_THIS_DAY_CALENDAR_YEAR, month, day)
    except (TypeError, ValueError, OverflowError):  # OverflowError: an int beyond the C int range (date() raises it, not ValueError)
        raise ClientError(f"month and day must form a real calendar date, got month={raw_month!r} day={raw_day!r}") from None
    return month, day


def _on_this_day_instant(row: dict[str, Any]) -> tuple[datetime | None, str | None]:
    """The (instant, dateKind) a catalog row is remembered by, or (None, reason) when it has no trustworthy date.

    A completed livestream is dated by its verified actual start (`actualStartAt`); without one it is undated, never given
    publishedAt (which is not its start). An upload/Short/Premiere keeps publishedAt (a Premiere is published at its start). An
    unclassified row cannot be told apart from a livestream, so it is undated too. So is a stored time without a UTC offset: it names no
    instant, and assuming a zone could put the video on the wrong day (the year bounds keep every zone conversion possible).
    """
    content_type = row.get("contentType")
    if content_type == "live":
        raw = row.get("actualStartAt")
        kind, missing = "actualStart", "undatedLivestream"
    elif content_type in ("upload", VIDEO_RANKING_CONTENT_TYPE_SHORT):
        raw = row.get("publishedAt")
        kind, missing = "published", "undatedUpload"
    else:
        return None, "unclassified"
    if not isinstance(raw, str):
        return None, missing
    try:
        instant = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None, missing
    if instant.utcoffset() is None or not 1 < instant.year < 9999:
        return None, missing
    return instant, kind


def get_creator_videos_on_this_day(query: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """`GET /creators/{creatorId}/videos/on-this-day?month=M&day=D[&timeZone=][&topic=][&contentType=][&excludeShorts=]` (F37).

    One creator's videos whose local date (default Asia/Tokyo, the cache's canonical zone) is month/day in an EARLIER CALENDAR YEAR
    than the current one in that zone (this year's dates never count, even past ones), grouped by year, newest year first, from the
    same persisted per-creator catalog every Home endpoint reads (one S3 read, all years in one response -- no paging). Upcoming and
    currently live streams are never returned. Filters mean what they mean on /videos/recent. Rows that cannot be dated honestly are
    counted in `coverage`, never placed by a guessed date.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    month, day = parse_on_this_day_month_day(query.get("month"), query.get("day"))
    time_zone = parse_time_zone(query["timeZone"]) if query.get("timeZone") else CANONICAL_CACHE_TIME_ZONE
    zone = ZoneInfo(time_zone)
    topic = parse_video_ranking_topic(query.get("topic"))
    content_type = parse_video_ranking_content_type(query.get("contentType"))
    exclude_shorts = parse_exclude_shorts(query.get("excludeShorts"))
    moment = now or datetime.now(timezone.utc)
    current_year = moment.astimezone(zone).year

    if _find_creator(creator_id) is None:
        raise ClientError(f"No creator found for creatorId {creator_id!r}")
    store = S3VideoRankingStore.from_environment_or_default()
    result = None
    for candidate_date in _leaderboard_report_dates(None):
        result = store.read_result(candidate_date, creator_id)
        if result is not None:
            break
    if result is None:
        _raise_no_result(creator_id, f"On-this-day videos for creatorId={creator_id!r} are not yet computed")

    # Upcoming / currently live streams are not memories (a stream has no completed date yet).
    rows = [row for row in result["videos"] if row.get("creatorId") == creator_id and row.get("liveStatus") not in ("upcoming", "live")]
    # What the catalog covers belongs to the creator's catalog, not to the current view: read it before the filters narrow the rows.
    instants = (instant for instant, _ in map(_on_this_day_instant, rows) if instant is not None)
    catalog_start = min((instant.astimezone(zone).date() for instant in instants), default=None)
    if topic != VIDEO_RANKING_TOPIC_ALL:
        rows = [row for row in rows if row.get("topic") == topic]
    if content_type != VIDEO_RANKING_CONTENT_TYPE_ALL:
        rows = [row for row in rows if row.get("contentType") == content_type]
    if exclude_shorts:
        rows = [row for row in rows if row.get("contentType") != VIDEO_RANKING_CONTENT_TYPE_SHORT]

    undated = {"undatedLivestream": 0, "undatedUpload": 0, "unclassified": 0}
    seen: set[str] = set()
    matches: list[tuple[datetime, str, dict[str, Any]]] = []
    for row in sorted(rows, key=lambda r: r["videoId"]):
        if row["videoId"] in seen:
            continue
        seen.add(row["videoId"])
        instant, kind = _on_this_day_instant(row)
        if instant is None:
            undated[kind] += 1
            continue
        local = instant.astimezone(zone).date()
        if (local.month, local.day) == (month, day) and local.year < current_year:
            matches.append((instant, kind, row))
    matches.sort(key=lambda item: (item[0], item[2]["videoId"]), reverse=True)
    truncated = len(matches) > ON_THIS_DAY_MAX_ROWS
    matches = matches[:ON_THIS_DAY_MAX_ROWS]

    years: list[dict[str, Any]] = []
    for instant, kind, row in matches:
        local = instant.astimezone(zone).date()
        if not years or years[-1]["year"] != local.year:
            years.append({"year": local.year, "videos": []})
        years[-1]["videos"].append(
            {
                "videoId": row["videoId"],
                "title": row.get("title"),
                "thumbnailUrl": row.get("thumbnailUrl"),
                "topic": row.get("topic"),
                "contentType": row.get("contentType"),
                "liveStatus": row.get("liveStatus"),
                "currentViewCount": row.get("currentViewCount"),
                "publishedAt": row.get("publishedAt"),
                "date": local.isoformat(),
                "eventAt": instant.isoformat(),
                "dateKind": kind,
            }
        )
    return {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "creatorId": creator_id,
        "month": month,
        "day": day,
        "timeZone": time_zone,
        "topic": topic,
        "contentType": content_type,
        "years": years,
        "total": len(matches),
        "truncated": truncated,
        "coverage": {
            "catalogStart": catalog_start.isoformat() if catalog_start else None,
            "catalogRows": len(rows),
            "undatedLivestreams": undated["undatedLivestream"],
            "undatedUploads": undated["undatedUpload"],
            "unclassified": undated["unclassified"],
        },
    }


def parse_search_query(raw: Any) -> str:
    """The raw search query string, exactly as the client typed it (before normalization) -- required.
    An empty/whitespace string is valid (search.video_search normalizes it to "" and matches nothing,
    the same "nothing to search for" case a cleared Search box represents), but the parameter itself
    must be present and be a string."""
    if raw is None:
        raise ClientError("q is required")
    if not isinstance(raw, str):
        raise ClientError(f"q must be a string, got {raw!r}")
    return raw


VIDEO_SEARCH_SORT_NEWEST = "newest"


def parse_video_search_sort(raw: Any) -> str:
    """Validate the optional sort parameter for Video Search: "newest" (default), "oldest", or
    "mostViews" -- unlike GET /creators/{creatorId}/videos/recent's own sort (which never includes
    mostViews, that lives on the separate GET .../videos/ranking endpoint instead), Search is one new
    endpoint free to unify all three the same way the frontend's own single VideoSortOption concept
    already does, rather than forcing the frontend to call two different endpoints depending on sort."""
    if raw is None or raw == "":
        return VIDEO_SEARCH_SORT_NEWEST
    if not isinstance(raw, str):
        raise ClientError(f"sort must be a string, got {raw!r}")
    # Case-SENSITIVE, unlike the other closed-enum parsers in this file: "mostViews" has a meaningful
    # capital V (it mirrors the frontend's own VideoSortOption literal exactly), so lowercasing before
    # comparing would reject the one real value a client actually sends for it.
    normalized = raw.strip()
    if normalized in VALID_VIDEO_SEARCH_SORTS:
        return normalized
    raise ClientError(f"sort must be one of {sorted(VALID_VIDEO_SEARCH_SORTS)}, got {raw!r}")


def parse_video_search_exclude_shorts(raw: Any) -> bool:
    """Validate the optional excludeShorts flag for Video Search: defaults to TRUE, unlike
    parse_exclude_shorts' own universal default of False for the other per-creator video endpoints.
    Search's baseline mirrors the existing Oshi Videos "ALL" tag's own definition (model/
    oshiVideosQuery.ts's buildShelfQuery "all" case already sends excludeShorts=true) -- Short is its
    own separate content-format filter everywhere else in this product, and Search searching "every
    topic" is the same kind of "everything" scope as the ALL tag, not a reason to suddenly surface
    Shorts by default where nothing else does."""
    if raw is None or raw == "":
        return True
    if not isinstance(raw, str):
        raise ClientError(f"excludeShorts must be a string, got {raw!r}")
    normalized = raw.strip().lower()
    if normalized in {"true", "false"}:
        return normalized == "true"
    raise ClientError(f"excludeShorts must be 'true' or 'false', got {raw!r}")


def parse_video_search_metric(raw: Any) -> str:
    """Validate the optional metric parameter for Video Search: one of "total"/"1d"/"7d"/"30d"
    (default "total") -- only meaningful when sort=mostViews, mirroring parse_video_ranking_metric's own
    closed-enum reasoning but optional here (Search's default sort is "newest", not ranking)."""
    if raw is None or raw == "":
        return VIDEO_RANKING_TOTAL_METRIC
    if not isinstance(raw, str) or raw not in VALID_VIDEO_RANKING_METRICS:
        raise ClientError(f"metric must be one of {sorted(VALID_VIDEO_RANKING_METRICS)}, got {raw!r}")
    return raw


# Bounds on the SearchView's expanded title terms (the frontend sends the literal labels/aliases of the topic concepts the query
# resolved to). Generous for any real catalog entry (the largest alias list today is ~25) but small enough to keep one request cheap.
VIDEO_SEARCH_MAX_TERMS = 100
VIDEO_SEARCH_MAX_TERM_LENGTH = 100


def parse_video_search_terms(raw: Any) -> tuple[str, ...]:
    """The optional `terms` parameter for Video Search: a JSON array of strings -- the literal, already-expanded title-search terms
    (Topic Catalog labels and search aliases of the concepts the typed query resolved to, resolved on the FRONTEND). A JSON array rather
    than a comma-separated list because an alias may itself contain a comma. Absent or empty means no expansion, never "match
    everything": the raw `q` still searches titles on its own. Terms are only ever compared to video TITLES; they carry no topic id.
    The older `topicIds` parameter is ignored (SearchView no longer matches on persisted topics), so an old client still gets a valid
    title-only answer."""
    if raw is None or raw == "":
        return ()
    if not isinstance(raw, str):
        raise ClientError(f"terms must be a JSON array of strings, got {raw!r}")
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise ClientError(f"terms must be a JSON array of strings: {exc}") from exc
    if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
        raise ClientError("terms must be a JSON array of strings")
    if len(parsed) > VIDEO_SEARCH_MAX_TERMS:
        raise ClientError(f"terms may hold at most {VIDEO_SEARCH_MAX_TERMS} entries, got {len(parsed)}")
    if any(len(item) > VIDEO_SEARCH_MAX_TERM_LENGTH for item in parsed):
        raise ClientError(f"each term may be at most {VIDEO_SEARCH_MAX_TERM_LENGTH} characters")
    return tuple(parsed)


def get_creator_video_search(query: dict[str, Any]) -> dict[str, Any]:
    """`GET /creators/{creatorId}/videos/search?q=...&terms=[...]`: Video Search (the Home SearchView). One creator's COMPLETE video
    catalog (never just a recent/paginated subset -- the same whole, already-in-memory per-creator-per-report-date S3 result
    get_recent_creator_videos/get_video_ranking already read, see S3VideoRankingStore), searched by VIDEO TITLE ONLY: a row matches when
    its normalized title contains the normalized `q` OR any normalized, de-duplicated entry of `terms`.

    SearchView and Topic Filter are separate operations. This endpoint never reads a video's persisted `topic` to decide a match -- a
    video with a null/incorrect/unrelated topic is found when its title matches, and a video is never returned merely because its topic
    matches. The old `topicIds` parameter is accepted-and-ignored. See search.video_search's module docstring.

    `terms` is the vocabulary the FRONTEND expanded from the typed query: it resolves the query against the downloaded GET /topics
    catalog (prefix match on id / localized labels / searchAliases) and sends the matching concepts' LITERAL labels and aliases (a JSON
    array of strings, see parse_video_search_terms). The backend applies no topic regex and does no multilingual resolution of its own.
    `q` is ALWAYS required and ALWAYS applied, whether or not anything resolved.

    Returns EVERY matching video in ONE response -- deliberately no `limit`/`offset`/`hasMore` at all
    (Search-session cache follow-up, product correction): one Creator's catalog is itself bounded, and a
    valid Search query (activation-threshold gated on the frontend) normally narrows it much further, so
    there is no pagination contract to design around here. A representative ~1500-row worst-case
    response (every persisted video for one creator matching) serializes to well under 1 MB -- far below
    both API Gateway's and Lambda's own hard response-size limits -- so returning the complete result set
    in one response is safe at the product's current scale; this is a deliberate choice, not an
    oversight, and should be revisited (not silently re-paginated) if a creator's catalog ever grows
    enough to threaten that margin.

    An empty (or whitespace-only) `q` is explicitly defended against returning the creator's whole catalog:
    search.video_search.video_matches_query returns False unconditionally for an empty normalized query -- even if `terms` were somehow
    non-empty alongside it -- so this always answers with `videos: []`, never "no filter = everything".

    Each returned video still carries its own persisted `topic` (an existing display field; it plays no part in matching) -- the
    frontend's Search-session cache uses each result's `title` and the term set it fetched with to decide, for a LATER, longer query that
    is a true extension of this one, whether this already-returned result would still match, entirely locally (see
    frontend/dashboard/src/features/video-search/model/searchSessionCache.ts). Because every successful response here is always the
    query's complete result set, EVERY such response is a safe local-narrowing base.

    Deliberately has NO Video Tag/Topic SELECTION parameter: that is a separate, UI-only concept a valid Search always ignores (product
    rule) -- `terms` is query-DERIVED vocabulary, a completely different thing from the user's separately-remembered browsing Tag.

    contentType/liveStatus/excludeShorts/sort/metric are the SAME existing Filter/Sort dimensions
    get_recent_creator_videos/get_video_ranking already expose, and keep applying to the combined
    (title-matched) result exactly as they do during normal browsing (product rule: "existing
    Filter/Sort remains active during Search") -- this endpoint introduces no Search-specific relevance
    ranking of its own.

    Same one-GetObject-per-creator cost profile as every other per-creator video endpoint: no DynamoDB
    Scan, no per-keystroke collection call, no YouTube/Holodex call. A request for a reportDate with no
    persisted result yet behaves exactly like get_recent_creator_videos' own miss handling.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    raw_query = parse_search_query(query.get("q"))
    terms = parse_video_search_terms(query.get("terms"))
    content_type = parse_video_ranking_content_type(query.get("contentType"))
    live_status = parse_recent_creator_videos_live_status(query.get("liveStatus"))
    exclude_shorts = parse_video_search_exclude_shorts(query.get("excludeShorts"))
    sort = parse_video_search_sort(query.get("sort"))
    metric = parse_video_search_metric(query.get("metric"))
    report_dates = _leaderboard_report_dates(query.get("reportDate"))

    creator = _find_creator(creator_id)
    if creator is None:
        raise ClientError(f"No creator found for creatorId {creator_id!r}")

    store = S3VideoRankingStore.from_environment_or_default()
    result = None
    for candidate_date in report_dates:
        result = store.read_result(candidate_date, creator_id)
        if result is not None:
            break
    if result is None:
        _raise_no_result(
            creator_id,
            f"Video search for creatorId={creator_id!r} reportDate={report_dates[0].isoformat()!r} is not yet computed",
        )

    # The creator's WHOLE persisted catalog, not a page of it -- search.video_search.search_creator_video_rows
    # itself never truncates, so completeness here is what makes Search genuinely complete-dataset.
    rows = [row for row in result["videos"] if row.get("creatorId") == creator_id]
    ordered = search_creator_video_rows(
        rows,
        raw_query=raw_query,
        terms=terms,
        content_type=content_type,
        live_status=live_status,
        exclude_shorts=exclude_shorts,
        sort=sort,
        metric=metric,
    )
    videos = [
        {
            "videoId": row["videoId"],
            "creatorId": row["creatorId"],
            "topic": row["topic"],
            "contentType": row.get("contentType"),
            "liveStatus": row.get("liveStatus"),
            "currentViewCount": row["currentViewCount"],
            "title": row.get("title"),
            "thumbnailUrl": row.get("thumbnailUrl"),
            "publishedAt": row.get("publishedAt"),
            "discoveredAt": row.get("discoveredAt"),
        }
        for row in ordered
    ]

    return {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "creatorId": creator_id,
        "query": raw_query,
        "contentType": content_type,
        "liveStatus": live_status,
        "sort": sort,
        "videos": videos,
    }


# GET /creators/{creatorId}/oshi-status -- Home's Oshi Status panel read model.
# One bounded response built from the SAME per-creator S3 video-ranking result
# get_video_ranking/get_recent_creator_videos already read (one GetObject, no
# Scan, no Holodex/YouTube call, nothing persisted per request). It supplies
# what no existing endpoint does: channel-level VIEW GROWTH (derived from the
# persisted anchor view counts, never the raw anchors), plus the latest upload,
# the newest uploads/completed streams and exact since-last-visit counts in the
# same read, plus the creator's current subscriber count from the existing daily
# subscriber-leaderboard result. The current live/upcoming stream stays
# GET /live-streams' job.
OSHI_STATUS_RECENT_DEFAULT_LIMIT = 6
OSHI_STATUS_RECENT_MAX_LIMIT = 10
OSHI_STATUS_MAX_LOOKBACK_DAYS = 30
_OSHI_STATUS_MAX_TIMESTAMP_LENGTH = 40
_OSHI_STATUS_KIND_UPLOAD = "upload"
_OSHI_STATUS_KIND_LIVESTREAM = "livestream"


def parse_oshi_status_recent_limit(raw: Any) -> int:
    """Validate the optional recentLimit parameter: a positive integer at most OSHI_STATUS_RECENT_MAX_LIMIT (default 6)."""
    if raw is None or raw == "":
        return OSHI_STATUS_RECENT_DEFAULT_LIMIT
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClientError(f"recentLimit must be a positive integer, got {raw!r}") from None
    if isinstance(raw, bool) or value <= 0:
        raise ClientError(f"recentLimit must be a positive integer, got {raw!r}")
    if value > OSHI_STATUS_RECENT_MAX_LIMIT:
        raise ClientError(f"recentLimit must be at most {OSHI_STATUS_RECENT_MAX_LIMIT}, got {value!r}")
    return value


def _parse_utc_timestamp(raw: Any) -> datetime | None:
    """An ISO 8601 timestamp WITH a UTC offset (or Z) as an aware UTC datetime, else None.

    A naive timestamp is rejected: "since" and every publishedAt compared against
    it must mean one absolute instant, never a guessed time zone.
    """
    if not isinstance(raw, str) or not raw or len(raw) > _OSHI_STATUS_MAX_TIMESTAMP_LENGTH:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def parse_oshi_status_since(raw: Any, *, now: datetime) -> tuple[datetime, bool] | None:
    """Validate the optional `since` (the client's own last-visit time) and bound it.

    Returns None when absent, else (effective_since, clamped): older than
    OSHI_STATUS_MAX_LOOKBACK_DAYS is clamped to that bound (clamped=True), and a
    time after `now` (client clock skew) is treated as `now` so it yields zero
    new items instead of an error. Malformed or offset-less input is a ClientError.
    """
    if raw is None or raw == "":
        return None
    since = _parse_utc_timestamp(raw)
    if since is None:
        raise ClientError("since must be an ISO 8601 timestamp with a UTC offset, e.g. 2026-09-30T12:00:00Z")
    earliest = now - timedelta(days=OSHI_STATUS_MAX_LOOKBACK_DAYS)
    if since < earliest:
        return earliest, True
    return min(since, now), False


def _oshi_status_kind(row: dict[str, Any]) -> str | None:
    """An upload, or a COMPLETED livestream archive; anything else (upcoming/live/unclassified) is not a timeline item."""
    if row.get("contentType") == "upload":
        return _OSHI_STATUS_KIND_UPLOAD
    if row.get("contentType") == "live" and row.get("liveStatus") == "completed":
        return _OSHI_STATUS_KIND_LIVESTREAM
    return None


def _view_growth(row: dict[str, Any], period: str) -> int | None:
    """Views gained over `period` (1d/7d/30d) from the persisted anchor, floored at 0; None when that anchor is a genuine gap.

    The floor matches the history worker's own rule that a rare downward view-count
    correction from YouTube is not growth.
    """
    anchor = row.get(f"anchor{period}ViewCount")
    current = row.get("currentViewCount")
    if anchor is None or not isinstance(current, int) or not isinstance(anchor, int):
        return None
    return max(current - anchor, 0)


def _creator_subscriber_count(creator_id: str, report_dates: list[date]) -> int | None:
    """One creator's CURRENT subscriber count from the persisted whole-roster subscriber-ranking result, else None.

    Reuses the daily subscriber-leaderboard S3 object (stores.subscriber_ranking_store:
    one small JSON per report date, already produced by the daily pipeline), so this
    costs no collection, no YouTube call and no DynamoDB read -- only that one
    GetObject, and only the `total` section's current count is read (no growth rows,
    no history). The newest available result decides: a creator absent from its
    `total.rows` (hidden count, collection gap, or not in the roster) is None, never an
    older day's number or a fabricated 0. Any read problem is also None -- the count is
    an optional header detail and must not take down the rest of the Oshi Status read.
    """
    store = S3SubscriberRankingStore.from_environment_or_default()
    for candidate_date in report_dates:
        try:
            result = store.read_result(candidate_date)
        except Exception as exc:  # noqa: BLE001 - optional field: degrade to null, log only the type
            print(f"Warning: subscriber result unreadable for Oshi Status ({type(exc).__name__}); subscriberCount=null")
            return None
        if result is None:
            continue
        rows = (result.get("total") or {}).get("rows") or []
        for row in rows:
            if row.get("creatorId") == creator_id:
                count = row.get("subscriberCount")
                return count if isinstance(count, int) and not isinstance(count, bool) else None
        return None
    return None


def get_creator_milestones(query: dict[str, Any]) -> dict[str, Any]:
    """`GET /creators/{creatorId}/milestones`: one creator's birthday and ORIGINAL debut date, exactly as stored.

    {creatorId, birthday "MM-DD" (no year), debutDate "YYYY-MM-DD"} from one GetItem on the Creator Milestones table (no Scan, no other
    store, no write). Any Creator Master creator is eligible -- graduated ones included, with their original debut date -- and a
    creatorId Creator Master does not know is a 404, as is a known creator with no stored record. No countdown, anniversary number or
    time zone is computed here: the dates are fixed facts and the frontend derives everything from them.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    if _find_creator(creator_id) is None:
        raise ScopeNotFoundError(f"No creator found for creatorId {creator_id!r}")
    record = creator_milestones_store.get_creator_milestones(creator_id)
    if record is None:
        raise ScopeNotFoundError(f"No milestones are recorded for creatorId {creator_id!r}")
    return record


def list_creator_milestones(query: dict[str, Any]) -> dict[str, Any]:
    """`GET /milestones`: every creator's birthday and ORIGINAL debut date, for the Live Status list.

    {"milestones": [{creatorId, birthday "MM-DD", debutDate "YYYY-MM-DD"}, ...]} sorted by creatorId -- the whole roster in one response, so the frontend
    never reads per creator. Served from creator_milestones_store.get_all_creator_milestones: a paginated Scan cached in the warm Lambda environment for an
    hour (see that function for the cache and its per-environment limitation). No input, no write, nothing computed here; the frontend derives every
    "today" status in JST from these fixed dates.
    """
    return {"milestones": creator_milestones_store.get_all_creator_milestones()}


def get_oshi_status(query: dict[str, Any], *, now: datetime | None = None) -> dict[str, Any]:
    """`GET /creators/{creatorId}/oshi-status`: Home's Oshi Status panel read model for one creator.

    Reads the per-creator S3 video-ranking result only (same read path and cost as
    get_recent_creator_videos: one GetObject, filtering in memory, no Scan, no
    Holodex/YouTube call, no write; plus one small GetObject of the existing daily
    subscriber-leaderboard result for the subscriber count). Returns only bounded,
    UI-required data:

    - subscriberCount: the creator's current subscriber count (integer), or null when
      it is unavailable -- hidden, missing from the newest subscriber result, no
      subscriber result yet, or unreadable. Never fabricated, never a history series.
      See _creator_subscriber_count.
    - latestVideo: the newest UPLOAD (contentType="upload") with its videoId, title,
      thumbnailUrl, publishedAt and currentViewCount, or null when the creator has
      none classified yet.
    - growth: channel-level view growth over 1d/7d/30d -- the sum of each tracked
      video's growth (see _view_growth) with how many videos contributed. This is
      the "all of a creator's tracked videos" delta, derived from the persisted
      anchors; the anchors themselves and any daily history are never returned.
    - recent: the newest uploads and completed livestream archives, newest first
      (videoId ascending tie-break), at most recentLimit (default 6, max 10), each
      tagged kind="upload"|"livestream".
    - thisWeek: always -- newUploads/newStreams published in the 7 days up to now
      (the panel's fixed "This week" window; exclusive lower bound, like `since`).
    - sinceLastVisit: only when `since` is given -- exact newUploads/newStreams
      counts of items published after `since` (exclusive) up to now (inclusive).
      `since` is the client's own stored last-visit time: nothing is stored
      server-side per user. It is bounded to OSHI_STATUS_MAX_LOOKBACK_DAYS
      (clamped=True when it had to be).

    Accuracy caveats (inherent to the collection cost architecture, not bugs here):
    channel growth is approximate -- a non-due video's view count is carried forward
    from its last real observation (up to ~15 days for a Cold video), so its growth
    appears in a lump when it is next observed; and a livestream's publishedAt is YouTube's
    snippet.publishedAt (when the broadcast was created/scheduled), not when it
    ended, so a stream scheduled before the client's `since` but finished after it
    is not counted in newStreams.

    Not included: the current live/upcoming stream (GET /live-streams). Per-video
    growth and milestone events are out of V1 scope. Videos not yet
    classified (contentType missing) are not counted anywhere until a collection
    run classifies them. Future-dated rows and rows with an unparseable
    publishedAt are skipped; duplicate videoIds are counted once.

    A missing S3 result for every candidate reportDate is RankingNotReadyError
    (503, "RANKING_NOT_READY"), the same "not yet computed, no live fallback"
    contract as the sibling endpoints.
    """
    creator_id = parse_creator_id(query.get("creatorId"))
    recent_limit = parse_oshi_status_recent_limit(query.get("recentLimit"))
    now = now or datetime.now(timezone.utc)
    since = parse_oshi_status_since(query.get("since"), now=now)
    report_dates = _leaderboard_report_dates(query.get("reportDate"))

    if _find_creator(creator_id) is None:
        raise ClientError(f"No creator found for creatorId {creator_id!r}")

    store = S3VideoRankingStore.from_environment_or_default()
    result = None
    for candidate_date in report_dates:
        result = store.read_result(candidate_date, creator_id)
        if result is not None:
            break
    if result is None:
        _raise_no_result(
            creator_id,
            f"Oshi status for creatorId={creator_id!r} reportDate={report_dates[0].isoformat()!r} is not yet computed",
        )

    periods = ("1d", "7d", "30d")
    growth_totals = {period: [0, 0] for period in periods}
    timeline: list[tuple[datetime, str, str, dict[str, Any]]] = []
    seen: set[str] = set()
    for row in result["videos"]:
        video_id = row.get("videoId")
        if row.get("creatorId") != creator_id or not isinstance(video_id, str) or video_id in seen:
            continue
        seen.add(video_id)
        for period in periods:
            gained = _view_growth(row, period)
            if gained is not None:
                growth_totals[period][0] += gained
                growth_totals[period][1] += 1
        kind = _oshi_status_kind(row)
        published = _parse_utc_timestamp(row.get("publishedAt"))
        if kind is None or published is None or published > now:
            continue
        timeline.append((published, video_id, kind, row))

    # Two stable sorts: videoId ascending first, then publishedAt descending, so equal timestamps
    # always come out in the same order.
    timeline.sort(key=lambda entry: entry[1])
    timeline.sort(key=lambda entry: entry[0], reverse=True)

    latest = next((entry for entry in timeline if entry[2] == _OSHI_STATUS_KIND_UPLOAD), None)
    latest_video = None
    if latest is not None:
        _published, video_id, _kind, row = latest
        latest_video = {
            "videoId": video_id,
            "title": row.get("title"),
            "thumbnailUrl": row.get("thumbnailUrl"),
            "publishedAt": row.get("publishedAt"),
            "currentViewCount": row.get("currentViewCount"),
        }

    since_last_visit = None
    if since is not None:
        effective_since, clamped = since
        since_last_visit = {
            "since": effective_since.isoformat(),
            "clamped": clamped,
            "newUploads": sum(1 for p, _v, k, _r in timeline if k == _OSHI_STATUS_KIND_UPLOAD and p > effective_since),
            "newStreams": sum(1 for p, _v, k, _r in timeline if k == _OSHI_STATUS_KIND_LIVESTREAM and p > effective_since),
        }

    week_start = now - timedelta(days=7)
    return {
        "reportDate": result["reportDate"],
        "generatedAt": result["generatedAt"],
        "creatorId": creator_id,
        "subscriberCount": _creator_subscriber_count(creator_id, report_dates),
        "latestVideo": latest_video,
        "thisWeek": {
            "newUploads": sum(1 for p, _v, k, _r in timeline if k == _OSHI_STATUS_KIND_UPLOAD and p > week_start),
            "newStreams": sum(1 for p, _v, k, _r in timeline if k == _OSHI_STATUS_KIND_LIVESTREAM and p > week_start),
        },
        "growth": {
            period: {"absoluteGrowth": growth_totals[period][0], "videoCount": growth_totals[period][1]}
            for period in periods
        },
        "recent": [
            {
                "videoId": video_id,
                "kind": kind,
                "title": row.get("title"),
                "thumbnailUrl": row.get("thumbnailUrl"),
                "publishedAt": row.get("publishedAt"),
                "currentViewCount": row.get("currentViewCount"),
            }
            for _published, video_id, kind, row in timeline[:recent_limit]
        ],
        "sinceLastVisit": since_last_visit,
    }


# Yobi's own approved Holodex Live/Upcoming lookahead window: 7 days, not
# Holodex's own 48-hour /live default (docs.holodex.net) -- a product
# decision made ahead of this integration, confirmed with the user.
#
# Enforced locally (see _is_within_lookahead below), not sent to Holodex as a
# request parameter: /users/live -- the endpoint this function actually
# calls, see its docstring -- does not document max_upcoming_hours, and a
# live probe against the real API (2026-09-29, using the already-configured
# Secrets Manager key) confirmed it has no effect there: an identical request
# with and without max_upcoming_hours=168 returned byte-identical results,
# including upcoming entries scheduled over 700 days out. /users/live simply
# returns everything upcoming for the requested channels with no time-window
# truncation of its own, which is exactly what makes local enforcement safe
# here -- nothing within the 7-day window is ever missing from the response.
_HOLODEX_MAX_UPCOMING_HOURS = 24 * 7

# The shared snapshot is refreshed only every tracking.livestream_lifecycle.DISPLAY_REFRESH_INTERVAL_SECONDS (10 minutes) and may be served up
# to MAX_SNAPSHOT_AGE_SECONDS (30 minutes) old, so the lookahead cannot be cut at FETCH time alone. The Schedule's last calendar day ends at
# the viewer's local midnight + 7 days, which a viewer whose local day rolled over AFTER the fetch reaches past `fetch time + 7 days`: the
# final minutes of that day would silently be missing. So the snapshot keeps upcoming streams this much further out than the window, and
# get_live_streams cuts the lookahead at REQUEST time -- the window every client sees is always exactly now + 7 days, however old the
# snapshot is. Must stay at least MAX_SNAPSHOT_AGE_SECONDS (a test pins it).
_LOOKAHEAD_STORAGE_BUFFER = timedelta(hours=1)


def _live_stream_topic(title: str | None) -> str | None:
    """The stream's canonical topic id (tracking.video_topics), or None when the title matches no topic.

    The same classifier the notification dispatcher uses to resolve a creator + topic
    reminder, so what the Dashboard shows for a stream matches what is actually sent.
    """
    topic = classify_video_topic(title or "")
    return None if topic == OTHER_TOPIC else topic


def _is_within_lookahead(scheduled_start: str | None, *, now: datetime, extra: timedelta = timedelta(0)) -> bool:
    """Whether an "upcoming" stream's scheduled_start falls within Yobi's lookahead window (widened by `extra`, which only the snapshot's
    own storage cut uses -- see _LOOKAHEAD_STORAGE_BUFFER).

    scheduled_start is already an absolute, offset-aware UTC ISO-8601 string
    when present (holodex_normalization._parse_utc_timestamp's contract) --
    re-parsing it here can only fail if that contract is somehow violated,
    which is treated the same as a missing timestamp: excluded rather than
    raised, matching normalize_holodex_stream's own "degrade the item, never
    take down the batch" posture for anything Holodex-sourced. An "upcoming"
    item this project cannot confirm is due within the window must not be
    shown as if it were -- silently guessing a default would misrepresent it.
    """
    if scheduled_start is None:
        return False
    try:
        scheduled_at = datetime.fromisoformat(scheduled_start)
    except ValueError:
        return False
    return scheduled_at <= now + timedelta(hours=_HOLODEX_MAX_UPCOMING_HOURS) + extra


def _persist_inferred_classification(video_id: str, classification: tuple[str, str | None]) -> None:
    """Write a request-time classification into Video Master -- only while the stored record is still unclassified (the store's own
    condition), so the canonical stored value is never overwritten and every consumer then agrees. Best effort: never fails a request."""
    if set_video_classification is None:
        return
    try:
        set_video_classification(video_id, classification[0], classification[1])
    except Exception as exc:  # noqa: BLE001 -- a failed write only means the next collector pass classifies it instead
        print(f"Warning: could not store the classification of {video_id!r} ({type(exc).__name__}): {exc}")


def _without_known_non_livestreams(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Drop every stream that is a known, already-published non-livestream (an ordinary upload or a Short), and relabel rather than
    drop a still-upcoming stream the YouTube Data API has just confirmed is a Premiere.

    Holodex lists a YouTube Premiere as an ordinary stream (it carries no field that tells the two apart), so the canonical
    content classification -- the one stored in Video Master by the collector (collection.youtube_client) and shared with the
    video shelves -- is joined on videoId here, with ONE batch read for the whole list and no per-stream request.
    tracking.video_master.is_known_non_livestream is the single rule for a STORED classification, and a stream whose stored
    contentType it flags (an already-published upload or a Short) is always dropped here -- unchanged, and the only drop path a
    Short ever takes (Holodex never lists one as upcoming in the first place).

    Only for an UPCOMING stream with no stored classification is the same collector classifier asked through
    api.livestream_classification (and its definitive answer stored for every other consumer). Unlike an already-published
    upload, a Premiere that is STILL upcoming has a real, public waiting page -- the same thing Holodex itself cannot tell apart
    from a real stream -- so it is kept rather than dropped, with its returned `status` changed to "premiere" (a value Holodex
    itself never reports) so every /live-streams consumer can tell it apart from a real live/upcoming stream without guessing
    from contentType alone. classify_unclassified_upcoming only ever returns a definitive ("upload", None) or ("live", "upcoming")
    for such a candidate (livestream_classification._is_definitive), so an "upload" answer here can only mean this one Premiere
    shape; it is never reached for an already-stored upload (that always has stored_type != None and is dropped above instead).
    A stream whose classification is missing, "live" or unreadable is kept as an ordinary stream, a failed lookup keeps every
    stream rather than failing the endpoint (availability first; the next call retries), and nothing is ever decided from the
    title.
    """
    if not streams:
        return streams
    try:
        stored = get_videos([stream["videoId"] for stream in streams])
    except Exception as exc:  # noqa: BLE001 -- any store failure must not take /live-streams down
        print(f"Warning: Video Master classification lookup failed ({type(exc).__name__}): {exc}; returning streams unfiltered")
        return streams

    def stored_type(video_id: str) -> str | None:
        return stored[video_id].content_type if video_id in stored else None

    unclassified_upcoming = [stream["videoId"] for stream in streams if stream.get("status") == "upcoming" and stored_type(stream["videoId"]) is None]
    inferred = classify_unclassified_upcoming(unclassified_upcoming)
    for video_id, classification in inferred.items():
        if video_id in stored:  # a record exists to classify (a not-yet-discovered video has none and is answered per request only)
            _persist_inferred_classification(video_id, classification)

    def is_inferred_premiere(video_id: str) -> bool:
        """Only a still-upcoming, never-before-stored stream the classifier just confirmed is a Premiere -- never a stored
        upload/Short (those are handled, and always dropped, above)."""
        if stored_type(video_id) is not None:
            return False
        classification = inferred.get(video_id)
        return classification is not None and classification[0] == "upload"

    kept: list[dict[str, Any]] = []
    for stream in streams:
        video_id = stream["videoId"]
        if stored_type(video_id) is not None and is_known_non_livestream(stored_type(video_id)):
            continue
        if is_inferred_premiere(video_id):
            kept.append({**stream, "status": "premiere"})
            continue
        kept.append(stream)
    return kept


def get_live_streams(_query: dict[str, Any] | None = None) -> dict[str, Any]:
    """`GET /live-streams`: current live/upcoming streams for Yobi's supported creators, sourced from Holodex.

    Snapshot-first (DynamoDB backend only): tracking.livestream_lifecycle refreshes ONE shared snapshot
    (stores.remote_config_store) every 10 minutes -- the display refresh, independent of its 5-minute completion cycle --
    and every visitor of Home, Schedule and Live Status reads that same snapshot, so a page view never costs a Holodex request
    and this endpoint's latency/availability do not depend on a synchronous Holodex round-trip. A stream that just went LIVE, or a
    schedule change Holodex reported, is therefore visible within one display interval. The snapshot is served only while
    bounded-fresh (see tracking.livestream_lifecycle.read_serving_snapshot): beyond that it raises
    LiveSnapshotStaleError, a HolodexAPIError, so api_handler.py answers 503 instead of an arbitrarily old list.
    _read_shared_live_snapshot returns None -- and this function falls back to fetch_live_streams_from_holodex below,
    the original direct-fetch behavior, completely unchanged -- only when no snapshot has genuinely ever been
    persisted yet: a non-DynamoDB environment (local dev, every existing test) or a fresh deploy before the periodic
    job's first run. A snapshot-READ FAILURE (the store itself erroring) is deliberately NOT folded into that same None/fallback path -- see
    _read_shared_live_snapshot's own docstring for why -- so it propagates out of this function instead, caught by
    api_handler.py's generic catch-all (500) the same as any other unexpected error. Raises
    HolodexAPIError/HolodexNormalizationError/MissingHolodexApiKeyError on a direct-fetch failure rather than
    returning a fabricated empty result -- api_handler.py's dispatch maps these to 503, the same "external
    dependency temporarily unavailable" treatment as TrendingNotReadyError.
    """
    streams = _read_shared_live_snapshot()
    if streams is None:
        streams = fetch_live_streams_from_holodex()
    recently_ended = _read_recently_ended()
    # The window every client sees is cut here, at request time, from the snapshot's slightly wider storage window (see
    # _LOOKAHEAD_STORAGE_BUFFER); a live stream is always kept by it. A stream YouTube has CONFIRMED ended is no longer listed as live even
    # though a snapshot up to one display interval old (and Holodex's own lag) may still say so: the record and the list must agree, and the
    # Schedule only releases an overnight hold once the stream is gone from this list as well as present in recentlyEnded.
    now = datetime.now(timezone.utc)
    streams = [stream for stream in streams if stream.get("status") != "upcoming" or _is_within_lookahead(stream.get("scheduledStart"), now=now)]
    streams = _without_confirmed_ended_live_streams(streams, recently_ended)
    # AFTER the known-non-livestream filter on purpose: a stream relabelled "upcoming" here must not feed the unclassified-upcoming classifier above
    # (a YouTube lookup) -- its classification is exactly what it was when Holodex listed it "live".
    body: dict[str, Any] = {"streams": _with_unstarted_streams_as_upcoming(_without_known_non_livestreams(streams))}
    if recently_ended is not None:
        body["recentlyEnded"] = recently_ended
    never_started = _read_never_started(body["streams"])
    if never_started:
        body["neverStarted"] = never_started
    return body


def _read_never_started(served: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The streams Holodex no longer lists that the lifecycle has CONFIRMED against YouTube never started (tracking.livestream_lifecycle UNSTARTED WATCH,
    "dropped" evidence), as [{videoId, confirmedAt}] -- so a browser that remembered one as "live overnight" can stop waiting for an end that never comes. A
    stream that never started is not "ended": this is a separate list, it changes no stream's status and writes nothing. A stream the listing carries
    as live WITH an actualStart is never included (Holodex's own start evidence always wins). Additive and best effort: the field is simply omitted when
    there is no evidence, on a non-DynamoDB backend, or on a read failure -- every client reads an absent field as "nothing to release"."""
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return []
    try:
        from tracking.livestream_lifecycle import read_never_started

        confirmed = read_never_started()
    except Exception as exc:  # noqa: BLE001 -- the live list must never fail because of this
        print(f"Warning: could not read the never-started evidence ({type(exc).__name__}): {exc}")
        return []
    running = {stream.get("videoId") for stream in served if stream.get("status") == "live" and stream.get("actualStart")}
    return [entry for entry in confirmed if entry["videoId"] not in running]


def _with_unstarted_streams_as_upcoming(streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Serve a stream Holodex lists "live" as "upcoming" when the lifecycle has CONFIRMED against YouTube that it never started (a waiting room
    still shown as "upcoming" by YouTube across several separate checks, tracking.livestream_lifecycle UNSTARTED WATCH).

    Only a "live" listing WITHOUT an actualStart is ever relabelled: Holodex's own start evidence always wins, so a stream that really starts --
    even hours late -- is live again as soon as the snapshot carries its actualStart (or the next lifecycle cycle sees YouTube's actualStartTime and
    drops the evidence). Nothing else about the stream changes, it is never dropped and never reported ended. Best effort by design: no evidence, a
    non-DynamoDB backend or a read failure leaves the listing exactly as Holodex reported it."""
    if not streams or os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return streams
    try:
        from tracking.livestream_lifecycle import read_unstarted_video_ids

        unstarted = read_unstarted_video_ids()
    except Exception as exc:  # noqa: BLE001 -- the live list must never fail because of this
        print(f"Warning: could not read the unstarted-stream evidence ({type(exc).__name__}): {exc}")
        return streams
    if not unstarted:
        return streams
    return [
        {**stream, "status": "upcoming"}
        if stream.get("status") == "live" and not stream.get("actualStart") and stream.get("videoId") in unstarted
        else stream
        for stream in streams
    ]


def _without_confirmed_ended_live_streams(streams: list[dict[str, Any]], recently_ended: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    """Drop every stream listed as live whose end the lifecycle has CONFIRMED against YouTube (endState "ended", i.e. YouTube returned an
    actualEndTime). Only "ended" counts -- an "unavailable" record (YouTube never returned the video) is not proof the broadcast is over -- and
    only a LIVE listing is dropped: a confirmed end can never make a stream upcoming. No end signal (None) or nothing ended changes nothing."""
    if not recently_ended:
        return streams
    confirmed = {entry["videoId"] for entry in recently_ended if entry.get("endState") == "ended" and entry.get("videoId")}
    if not confirmed:
        return streams
    return [stream for stream in streams if not (stream.get("status") == "live" and stream.get("videoId") in confirmed)]


def _read_recently_ended() -> list[dict[str, Any]] | None:
    """The streams the 5-minute lifecycle has confirmed ended (tracking.livestream_lifecycle.read_recently_ended), or None -- field omitted --
    when that is not available: a non-DynamoDB backend, the feature not having run yet, or a read failure.

    Best effort by design: the live/upcoming list is the endpoint's job and never depends on this. A read failure is logged and the field simply
    omitted, which a client reads as "no end signal available" rather than as "nothing has ended"."""
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return None
    try:
        from tracking.livestream_lifecycle import read_recently_ended

        return read_recently_ended()
    except Exception as exc:  # noqa: BLE001 -- the live list above must never fail because of this
        print(f"Warning: could not read the recently-ended streams ({type(exc).__name__}): {exc}")
        return None


def _read_available_archives(creator_id: str) -> list[dict[str, Any]]:
    """The creator's ended streams whose archive the lifecycle has VERIFIED available (tracking.livestream_lifecycle.read_available_archives),
    or [] when there are none or they cannot be read. Best effort: Home's list is served from the S3 result either way."""
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return []
    try:
        from tracking.livestream_lifecycle import read_available_archives

        return read_available_archives(creator_id)
    except Exception as exc:  # noqa: BLE001 -- never a reason to fail the Home list
        print(f"Warning: could not read the verified completed streams ({type(exc).__name__}): {exc}")
        return []


_PREMIERE_TIMES_CACHE_SECONDS = 300.0
_premiere_times_cache: dict[str, Any] = {"at": None, "value": {}}


def clear_premiere_archive_times_cache() -> None:
    """Forget the cached durable Premiere availability times (tests)."""
    _premiere_times_cache.update({"at": None, "value": {}})


def _premiere_archive_times() -> dict[str, str]:
    """The durable videoId -> archive-availability times of completed Premieres (stores.premiere_archive_times_store), cached per warm Lambda for
    _PREMIERE_TIMES_CACHE_SECONDS so a page costs no read in the usual case. Best effort: {} when there is none or it cannot be read (Home is served either way)."""
    fetched_at = _premiere_times_cache["at"]
    if fetched_at is not None and time.monotonic() - fetched_at < _PREMIERE_TIMES_CACHE_SECONDS:
        return _premiere_times_cache["value"]
    try:
        from stores.premiere_archive_times_store import read_premiere_archive_times

        value = read_premiere_archive_times()
    except Exception as exc:  # noqa: BLE001 -- never a reason to fail the Home list
        print(f"Warning: could not read the Premiere archive-availability times ({type(exc).__name__}): {exc}")
        value = {}
    _premiere_times_cache.update({"at": time.monotonic(), "value": value})
    return value


def _with_durable_premiere_archive_times(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Give every row of a completed Premiere its archive-availability time from the durable record, so a replay stays NEW-eligible after the lifecycle's own
    36-hour ended record has been pruned. Matched by the exact canonical videoId; a row that already carries the time (from the lifecycle overlay) keeps it,
    nothing else about a row changes, and no row is added. Only the DynamoDB-backed deployment has the record."""
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return rows
    times = _premiere_archive_times()
    if not times:
        return rows
    return [{**row, "archiveAvailableAt": times[row["videoId"]]} if row.get("videoId") in times and not row.get("archiveAvailableAt") else row for row in rows]


def _with_provisional_discoveries(rows: list[dict[str, Any]], creator_id: str, generated_at: Any) -> list[dict[str, Any]]:
    """Overlay the videos discovery found after the persisted ranking was generated, so Home lists them before the next 18:00 JST run
    (see api.provisional_discoveries). Only the DynamoDB-backed deployment records discovery events; everywhere else the list is untouched."""
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return rows
    return with_provisional_discoveries(rows, creator_id, generated_at)


def _with_verified_completed_streams(rows: list[dict[str, Any]], creator_id: str) -> list[dict[str, Any]]:
    """Overlay the lifecycle's VERIFIED completed livestreams on one creator's persisted catalog, so a stream that ended after the last daily
    ranking run is listed by Home's 最新直播 without waiting for the next 18:00 JST run.

    Matched by EXACT videoId only. A verified-available stream the catalog already has as live/upcoming (stale since the last daily run) is
    shown as completed -- every other field stays the catalog's; one the catalog lacks is added from the lifecycle's facts (title, publishedAt,
    viewCount when YouTube shows it, else 0). A catalog row that is already completed, or is classified upload/short, is left alone. Either
    kind of overlaid row carries `provisional: true` until the daily run replaces it. Nothing is overlaid for an archive that was not verified
    (private, still processing, not embeddable, the creator not archiving) -- see tracking.livestream_lifecycle._evaluate_archive.

    A verified archive whose own facts (actualStartTime/actualEndTime/publishedAt, carried by the same lifecycle record -- no extra request)
    show a completed Premiere (collection.youtube_client.is_completed_premiere) is overlaid as contentType="upload" with no liveStatus
    instead -- a Premiere is a video, never a livestream, so it must never be forced to contentType="live" here even when the catalog has no
    classification for it yet or (a stale ranking row) still shows it as "live". Ambiguous evidence is never guessed into either shape: the
    ordinary livestream overlay stays the default.

    The result goes through the endpoint's normal topic -> contentType -> liveStatus -> sort -> offset/limit pipeline, so filters, ordering and
    pagination treat these rows exactly like any other.
    """
    from collection.youtube_client import is_completed_premiere

    verified = _read_available_archives(creator_id)
    if not verified:
        return rows
    by_video_id = {row["videoId"]: index for index, row in enumerate(rows)}
    overlaid = list(rows)
    for archive in verified:
        video_id = archive["videoId"]
        index = by_video_id.get(video_id)
        is_premiere = is_completed_premiere(archive.get("publishedAt"), archive)
        content_type = "upload" if is_premiere else "live"
        # F37: a livestream archive's verified real start (YouTube's actualStartTime from the same lifecycle probe); a Premiere keeps publishedAt.
        overlay_start = None if is_premiere else normalize_actual_start(archive.get("actualStartTime"))
        # Only a completed Premiere carries its archive-availability time (the lifecycle's own `availableAt`, persisted with the archive record, never a
        # request-time guess); an ordinary livestream archive keeps counting from its discovery time exactly as before.
        available_at = archive.get("availableAt") if is_premiere and _parse_utc_timestamp(archive.get("availableAt")) is not None else None
        if index is not None:
            existing = overlaid[index]
            if existing.get("liveStatus") == "completed" or existing.get("contentType") not in (None, "live"):
                if available_at and not existing.get("archiveAvailableAt"):
                    # Already a settled catalog row (for example classified "upload" by the daily run): only the availability time is added.
                    overlaid[index] = {**existing, "archiveAvailableAt": available_at}
                continue
            patched = {**existing, "contentType": content_type, "provisional": True, **({"archiveAvailableAt": available_at} if available_at else {})}
            if is_premiere:
                patched.pop("liveStatus", None)
            else:
                patched["liveStatus"] = "completed"
                if overlay_start and not existing.get("actualStartAt"):
                    patched["actualStartAt"] = overlay_start
            overlaid[index] = patched
            continue
        title = archive.get("title") or ""
        new_row = {
            "videoId": video_id,
            "creatorId": creator_id,
            "topic": classify_video_topic(title),
            "contentType": content_type,
            "currentViewCount": archive.get("viewCount") or 0,
            "title": title,
            "thumbnailUrl": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "publishedAt": archive.get("publishedAt"),
            "discoveredAt": None,
            "provisional": True,
        }
        if available_at:
            new_row["archiveAvailableAt"] = available_at
        if not is_premiere:
            new_row["liveStatus"] = "completed"
            if overlay_start:
                new_row["actualStartAt"] = overlay_start
        overlaid.append(new_row)
    # An added row has no catalog entry, so its ORIGINAL AWS first-discovery time comes from its Video Master record (when discovery has recorded
    # one). Without it the stream could never count as NEW; with none on file it stays unknown (None) -- publishedAt is never substituted.
    added = [row for row in overlaid[len(rows) :] if row.get("discoveredAt") is None]
    discovered = discovery_times_for([row["videoId"] for row in added])
    for row in added:
        row["discoveredAt"] = discovered.get(row["videoId"])
    return overlaid


def _read_shared_live_snapshot() -> list[dict[str, Any]] | None:
    """tracking.livestream_lifecycle's freshness-bounded serving snapshot, or None only when nothing has been persisted yet (a
    non-DynamoDB backend, or a fresh deploy before the periodic job's first run) -- the caller then falls back to
    fetch_live_streams_from_holodex, bounded to this one request, no worse than this endpoint's behavior before
    this feature existed.

    A genuine read FAILURE (stores.remote_config_store.RemoteConfigStoreError) is NOT caught here and NOT treated
    as None: folding it into the same fallback would mean every concurrent frontend request -- up to this Lambda's
    own reserved concurrency -- independently calls Holodex the moment the shared store has a problem, an
    amplification this feature must not introduce. It propagates instead, so api_handler.py's existing exception
    handling (its generic catch-all, since this isn't one of the small set of errors it maps individually) turns it
    into one bounded error response per request, exactly as a direct Holodex failure already would have before this
    feature existed -- never a fan-out of fresh Holodex calls.

    tracking.livestream_lifecycle is imported locally, not at module load, since that module calls back into
    fetch_live_streams_from_holodex below -- a local import on (at least) one side of that pair avoids turning it
    into a circular import.
    """
    if os.environ.get("YOBI_STORAGE_BACKEND") != "dynamodb":
        return None
    from tracking.livestream_lifecycle import read_serving_snapshot

    return read_serving_snapshot()


def fetch_live_streams_from_holodex() -> list[dict[str, Any]]:
    """The live/upcoming streams Holodex reports right now for every live-roster-eligible creator -- get_live_streams'
    own fallback path above, and also tracking.livestream_lifecycle's periodic refresh job, which persists this same
    result as the shared snapshot that fallback exists for. The single source of truth for "what does Holodex say is
    live/upcoming right now", so neither caller duplicates this logic.

    One aggregate Holodex `/users/live` request for every live-roster-eligible
    creator's channel at once (`channels=<comma-separated ids>`) — never one
    request per creator. `/users/live`, not `/live`: Holodex only documents
    the `channels` (plural, comma-separated) filter for `/users/live` --
    `/live` documents just `channel_id` (singular). A live probe against the
    real API (2026-09-29) confirmed this isn't pedantic: the same `channels=`
    request against `/live` returned 806 distinct channels across 1,272 items
    (i.e. `/live` silently ignores an undocumented `channels` filter and
    returns platform-wide results), while `/users/live` returned exactly this
    project's own 97 requested channels (79 with current activity). `/live`'s
    result staying correct at all currently depends entirely on this
    function's own defensive channel_index filter below rather than on
    Holodex actually scoping the request -- and that same local filter cannot
    recover an eligible stream that never made it into `/live`'s response in
    the first place if its (undocumented, platform-wide) result was ever
    truncated. `/users/live` is genuinely channel-scoped instead, so no such
    risk applies.

    Which channels are asked about is Creator Master's own
    is_live_status_polling_eligible (tracking/creator_master.py): displayed,
    current (active or pre_debut) channels of ANY type -- members, and group/
    staff channels such as vspo_official -- with a well-formed YouTube channel
    id. Graduated creators are never requested (they stay visible in Live
    Status through the frontend roster and fall back to OFFLINE), so showing
    them costs no Holodex quota. A normalized stream whose channel isn't in
    that polled set (Holodex returning something unrequested, e.g. a collab
    guest) is dropped defensively, the same "never guess" posture
    normalize_holodex_stream itself already takes per-field.

    An "upcoming" stream is additionally kept only when _is_within_lookahead
    says its scheduled_start is within _HOLODEX_MAX_UPCOMING_HOURS (plus
    _LOOKAHEAD_STORAGE_BUFFER, which get_live_streams removes again at
    request time) from now -- see that function's own docstring for why this
    must be enforced locally rather than requested from Holodex. A "live"
    stream is always kept regardless of scheduled_start; it's already
    happening.

    Raises HolodexAPIError/HolodexNormalizationError/MissingHolodexApiKeyError on any Holodex failure rather than
    returning a fabricated empty result -- the caller decides what that means for its own availability.
    """
    eligible_creators = [creator for creator in load_creators() if is_live_status_polling_eligible(creator)]
    channel_index = {creator.youtube_channel_id: creator for creator in eligible_creators}
    if not channel_index:
        return []

    raw_payload = holodex_get("/users/live", {"channels": ",".join(channel_index)})
    normalized_streams = normalize_holodex_live_response(raw_payload)

    now = datetime.now(timezone.utc)
    streams = []
    for stream in normalized_streams:
        creator = channel_index.get(stream.youtube_channel_id)
        if creator is None:
            continue
        if stream.status == "upcoming" and not _is_within_lookahead(stream.scheduled_start, now=now, extra=_LOOKAHEAD_STORAGE_BUFFER):
            continue
        streams.append(
            {
                "videoId": stream.video_id,
                "creatorId": creator.creator_id,
                "channelName": stream.channel_name or creator.display_name,
                "title": stream.title,
                "status": stream.status,
                "scheduledStart": stream.scheduled_start,
                "actualStart": stream.actual_start,
                "thumbnailUrl": stream.thumbnail_url,
                "topic": _live_stream_topic(stream.title),
            }
        )
    return streams


def parse_offset(raw: Any) -> int:
    """Validate an optional offset query parameter: a non-negative integer, defaulting to 0."""
    if raw is None or raw == "":
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise ClientError(f"offset must be a non-negative integer, got {raw!r}") from None
    if isinstance(raw, bool) or value < 0:
        raise ClientError(f"offset must be a non-negative integer, got {raw!r}")
    return value


# The daily pipeline finishes around 18:00 JST, so an omitted reportDate would
# otherwise miss until then; it serves the newest report found in this window.
LATEST_REPORT_LOOKBACK_DAYS = 3


def _leaderboard_report_dates(raw_report_date: Any) -> list[date]:
    if raw_report_date:
        return [parse_report_date(raw_report_date)]
    today = _today_in_canonical_time_zone()
    return [today - timedelta(days=offset) for offset in range(LATEST_REPORT_LOOKBACK_DAYS)]


def _earliest_available_date_for(video: Video) -> date:
    """The earliest report date this video can have real snapshot data for.

    Uses the video's own discovered_at (when this project started tracking
    it) so a video onboarded after COLLECTION_START_DATE correctly reports
    `not_available` rather than `pending` for dates before its own
    onboarding. Falls back to COLLECTION_START_DATE for a Video Master
    record written before discovered_at existed.
    """
    if video.discovered_at is None:
        return COLLECTION_START_DATE
    return datetime.fromisoformat(video.discovered_at).date()


def _find_creator(creator_id: str) -> Creator | None:
    """Return the Creator Master record for creator_id, or None if not found."""
    for creator in load_creators():
        if creator.creator_id == creator_id:
            return creator
    return None


def _to_response(result: GrowthResult, *, video: Video, creator: Creator | None, time_zone: str) -> dict[str, Any]:
    """Build the normalized Roadmap 3.4 response dict from a GrowthResult and its owning video/creator."""
    return {
        "timeZone": time_zone,
        "reportDate": result.report_date,
        "comparisonDate": result.comparison_date,
        "period": result.period,
        "status": result.status,
        "lastUpdatedAt": result.last_updated_at,
        "videoId": result.video_id,
        "title": video.title,
        "creatorId": video.creator_id,
        "channelName": creator.display_name if creator else None,
        "organization": creator.organization if creator else None,
        "branch": creator.branch if creator else None,
        "groupKey": creator.group_key if creator else None,
        "channelType": creator.channel_type if creator else None,
        "lifecycleStage": creator.lifecycle_stage if creator else None,
        "themeColor": creator.theme_color if creator else None,
        "latestViewCount": result.latest.view_count,
        "comparisonViewCount": result.comparison.view_count,
        "growth": result.growth,
        "growthPercent": result.growth_percent,
    }

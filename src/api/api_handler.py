"""AWS Lambda entry point for the Phase 4 HTTP API (Roadmap 4.1/4.4/4.5).

Routes an API Gateway HTTP API (payload format 2.0) proxy event to the
already-implemented, storage-agnostic request handlers in read_api.py,
heartbeat_api.py, and remote_config_api.py, and to the new DynamoDB storage
layers in heartbeat_store.py/remote_config_store.py that actually persist a
write. This module is the "deployment step, not additional logic" every one
of those modules' docstrings describes as still missing — it adds no new
business logic of its own, only proxy-event parsing, routing by `routeKey`,
and mapping each module's own ClientError family to an HTTP status code.

Routing is keyed on `event["routeKey"]` (e.g. "GET /videos/{videoId}/growth")
rather than a hand-rolled path matcher, because API Gateway HTTP API already
does path-template matching and hands back the exact route string configured
for that route — duplicating that logic here would be redundant and could
drift out of sync with the actual configured routes.

POST /remote-config authors state on behalf of an arbitrary clientId rather
than a client reporting its own — Roadmap 4.5 says "the Dashboard is the
sole author", so this route (and the admin stats route below) requires a
shared admin API key (YOBI_ADMIN_API_KEY) in an X-Admin-Key request header.

Every other write route is self-service: a client only ever acts on the
clientId named in its own path/body, the same trust level as POST
/heartbeat (a client reporting its own liveness). This includes the
push-subscription and notification-preference routes — Roadmap 4.6's own
example ("clientId A turns one creator's notifications off") is one client
managing its own preference, not an admin managing someone else's — so
these do not require the shared admin key, matching Roadmap 4.4's "Google
login is not required" and 4.3's fully anonymous clientId design.

Client-scoped routes (PR #18 CodeRabbit hardening): a bare clientId is an
identifier, not proof of ownership — it's a browser-generated UUID with no
cryptographic binding to whoever holds it, so trusting it alone would let
anyone who learned or guessed one read or overwrite that client's stored
data. GET /remote-config and the push-subscription/notification-preference
PUT/DELETE routes below now also require an X-Client-Secret header matching
the secret issued once via POST /clients/{clientId}/credential (see
client_credential_api.py/client_credential_store.py) — self-service in the
sense that no shared admin secret is needed, but no longer "anyone who
knows the clientId." POST /heartbeat and GET /heartbeat/{clientId}/status
are unaffected: a heartbeat is low-sensitivity liveness reporting, not
authored state, and requiring a credential to obtain a credential doesn't
make sense for the registration route itself.
"""

from __future__ import annotations

import base64
import hmac
import json
from datetime import datetime, timezone
from typing import Any, Callable

from api import about_content_api
from api import client_credential_api
from stores import client_credential_store
from stores.creator_milestones_store import CreatorMilestonesStoreError
from ops import config
from ops.config import MissingHolodexApiKeyError
from api import dashboard_catalog_api
from api import heartbeat_api
from stores import heartbeat_store
from api.holodex_client import HolodexAPIError
from api.holodex_normalization import HolodexNormalizationError
from notifications import notification_dispatch
from notifications import live_reminder
from notifications import premiere_reminder
from notifications import push_sender
from notifications import simultaneous_live
from api import read_api
from api import remote_config_api
from stores import notification_slot_store
from stores import remote_config_store

# Roadmap 4.5: only a route that authors config for an arbitrary clientId
# (or reveals aggregate data across every client) needs this — a route
# where a client only ever acts on its own clientId does not, by design
# (see module docstring).
_ADMIN_PROTECTED_ROUTES = frozenset({"POST /remote-config", "GET /admin/heartbeat-stats"})
_ADMIN_KEY_HEADER = "x-admin-key"

# PR #18 CodeRabbit hardening (see module docstring): every client-scoped
# read/write requires the caller to prove it holds the secret issued to
# this specific clientId, not just know/guess the clientId itself.
_CLIENT_SECRET_HEADER = "x-client-secret"

_PUSH_SUBSCRIPTION_KEY = "pushSubscription"
_NOTIFICATION_PREFERENCE_KEY = "notificationPreference"

# Every module's own ClientError-family exception independently (each
# mirrors read_api.py's original rather than sharing a base class) — every
# one means the same thing: a clean, safe-to-surface 4xx for malformed or
# invalid input.
_CLIENT_ERROR_TYPES = (
    read_api.ClientError,
    heartbeat_api.ClientError,
    remote_config_api.ClientError,
    notification_dispatch.ClientError,
    live_reminder.ClientError,
    push_sender.InvalidSubscriptionError,
)


class MalformedRequestError(read_api.ClientError):
    """A clean 4xx for a request this module itself cannot parse (e.g. non-JSON body).

    Subclasses read_api.ClientError purely so it's covered by the same
    _CLIENT_ERROR_TYPES tuple without needing a fourth entry.
    """


class _ForbiddenError(Exception):
    """Raised when a client-scoped route's X-Client-Secret header is missing or doesn't match the target clientId."""


class _ConflictError(Exception):
    """Raised when a request is well formed but conflicts with the stored state (HTTP 409): here, re-registering the very subscription its push service reported gone."""


def lambda_handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """Route one API Gateway HTTP API proxy event to its handler and return an HTTP API v2 response.

    Never raises — every error path (unknown route, malformed input, an
    unexpected exception from a handler) becomes a JSON error response with
    an appropriate status code, since letting an exception escape here would
    surface as an opaque API Gateway 500 with no diagnosable body.
    """
    route_key = event.get("routeKey")
    handler = _ROUTES.get(route_key)
    if handler is None:
        if route_key in _RETIRED_ROUTES:
            return _retired_route_response(route_key)
        return _json_response(404, {"error": f"No such route: {route_key!r}"})

    try:
        if route_key in _ADMIN_PROTECTED_ROUTES:
            auth_error = _check_admin_key(event)
            if auth_error is not None:
                return auth_error

        result = handler(event)
    except read_api.VideoNotFoundError as exc:
        return _json_response(404, {"error": str(exc)})
    except read_api.ScopeNotFoundError as exc:
        return _json_response(404, {"error": str(exc)})
    except read_api.HistoricalDataUnavailableError as exc:
        return _json_response(404, {"error": str(exc), "code": "HISTORICAL_DATA_UNAVAILABLE"})
    except read_api.RankingNotReadyError as exc:
        return _json_response(503, {"error": str(exc), "code": "RANKING_NOT_READY"})
    except CreatorMilestonesStoreError as exc:
        # Logged server-side only: the message carries the table name and AWS error text, neither of which a public caller needs.
        print(f"Warning: creator milestones read failed for route {route_key!r}: {exc}")
        return _json_response(503, {"error": "Creator milestones are temporarily unavailable", "code": "MILESTONES_UNAVAILABLE"})
    except about_content_api.AboutContentUnavailableError as exc:
        return _json_response(503, {"error": str(exc), "code": "ABOUT_CONTENT_UNAVAILABLE"})
    except (HolodexAPIError, HolodexNormalizationError, MissingHolodexApiKeyError) as exc:
        # Holodex is a supplementary, best-effort external dependency with
        # no uptime guarantee (Roadmap 3.9/9) -- a request failure, an
        # unrecognized response shape, or a missing/unreadable API key are
        # all "the data isn't available right now", the same 503 treatment
        # as TrendingNotReadyError above, never a fabricated empty result.
        # str(exc) is logged server-side only, never returned to the client --
        # HolodexAPIError can carry Holodex's own raw response text and
        # MissingHolodexApiKeyError can carry Secrets Manager failure
        # details, neither of which is safe to hand to a public caller (same
        # posture as _check_admin_key's MissingAdminApiKeyError handling
        # below).
        print(f"Warning: Holodex request failed for route {route_key!r} ({type(exc).__name__}): {exc}")
        return _json_response(503, {"error": "Live stream data is temporarily unavailable", "code": "HOLODEX_UNAVAILABLE"})
    except _ForbiddenError as exc:
        return _json_response(403, {"error": str(exc)})
    except _ConflictError as exc:
        return _json_response(409, {"error": str(exc), "code": "SUBSCRIPTION_INACTIVE"})
    except _CLIENT_ERROR_TYPES as exc:
        return _json_response(400, {"error": str(exc)})
    except Exception as exc:  # noqa: BLE001 - deliberate catch-all, see docstring
        print(f"Unhandled error in api_handler for route {route_key!r}: {exc!r}")
        return _json_response(500, {"error": "Internal server error"})

    return _json_response(200, result, _CACHEABLE_ROUTES.get(route_key))


def _handle_get_video_growth(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_video_growth(_merged_params(event))


def _handle_get_chart_catalog(event: dict[str, Any]) -> dict[str, Any]:
    return dashboard_catalog_api.get_chart_catalog(_merged_params(event))


def _handle_get_topics(event: dict[str, Any]) -> dict[str, Any]:
    return dashboard_catalog_api.get_topics(_merged_params(event))


def _handle_get_about_content(event: dict[str, Any]) -> dict[str, Any]:
    return about_content_api.get_about_content(_merged_params(event))


def _handle_get_subscriber_leaderboard(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_subscriber_leaderboard(_merged_params(event))


def _handle_get_video_ranking(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_video_ranking(_merged_params(event))


def _handle_get_recent_creator_videos(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_recent_creator_videos(_merged_params(event))


def _handle_get_creator_video_search(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_creator_video_search(_merged_params(event))


def _handle_get_creator_videos_on_this_day(event: dict[str, Any]) -> dict[str, Any]:
    """F37 "On this day": a public read like the other creator video routes (no sign-in; it reads one stored ranking result and writes nothing)."""
    return read_api.get_creator_videos_on_this_day(_merged_params(event))


def _handle_get_oshi_status(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_oshi_status(_merged_params(event))


def _handle_get_creator_milestones(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_creator_milestones(_merged_params(event))


def _handle_list_creator_milestones(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.list_creator_milestones(_merged_params(event))


def _handle_get_live_streams(event: dict[str, Any]) -> dict[str, Any]:
    return read_api.get_live_streams(_merged_params(event))


def _handle_post_heartbeat(event: dict[str, Any]) -> dict[str, Any]:
    """Validate and record one heartbeat, returning the record actually stored."""
    record = heartbeat_api.record_heartbeat(_json_body(event))
    heartbeat_store.put_heartbeat(record)
    return record


def _handle_get_heartbeat_status(event: dict[str, Any]) -> dict[str, Any]:
    """Return one client's online/offline status, using its own clientId path parameter."""
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    stored = heartbeat_store.get_heartbeat(client_id)
    if stored is None:
        raise heartbeat_api.ClientError(f"No heartbeat recorded for clientId {client_id!r}")
    return {
        "clientId": client_id,
        "status": heartbeat_api.online_status(stored["lastSeenAt"]),
        "lastSeenAt": stored["lastSeenAt"],
        "appVersion": stored.get("appVersion"),
    }


def _handle_post_remote_config(event: dict[str, Any]) -> dict[str, Any]:
    """Validate and write one remote-config (clientId, key) -> value entry.

    Admin-protected (see `_ADMIN_PROTECTED_ROUTES`): this route authors
    config on behalf of an arbitrary clientId, so `lambda_handler` requires
    a valid X-Admin-Key header before it reaches this handler.
    """
    record = remote_config_api.write_remote_config(_json_body(event))
    remote_config_store.put_remote_config(record)
    return record


def _handle_get_remote_config(event: dict[str, Any]) -> dict[str, Any]:
    """Return one client's stored config: one key's record, or every stored key when `key` is absent.

    A generic (no explicit `key`) read excludes `_PUSH_SUBSCRIPTION_KEY` —
    its value carries the Web Push subscription's own endpoint/encryption
    material (Roadmap 4.6), which has no reason to round-trip through a
    "list everything for this clientId" read that this route (like every
    other self-service route) lets anyone call for any known clientId. An
    explicit `?key=pushSubscription` read is unaffected.
    """
    client_id, key = remote_config_api.parse_read_query(_merged_params(event))
    _require_client_secret(event, client_id)
    if key is not None:
        record = remote_config_store.get_remote_config(client_id, key)
        return {"clientId": client_id, "configs": [record] if record is not None else []}
    configs = [
        record for record in remote_config_store.list_remote_config(client_id) if record["key"] != _PUSH_SUBSCRIPTION_KEY
    ]
    return {"clientId": client_id, "configs": configs}


def _handle_put_push_subscription(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client stores its own Web Push subscription (Roadmap 4.6), keyed by its own clientId path parameter."""
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    _require_client_secret(event, client_id)
    subscription = push_sender.parse_subscription(_json_body(event))
    # An inactive marker (its push service answered 404/410) may only be replaced by a DIFFERENT subscription: writing the same endpoint again would clear the marker and make a
    # dead subscription look healthy. A new endpoint is a new registration (new keys) and is presumed usable until a push proves otherwise (the dispatcher marks it again).
    existing = remote_config_store.get_remote_config(client_id, _PUSH_SUBSCRIPTION_KEY)
    if remote_config_store.is_inactive(existing) and (existing.get("value") or {}).get("endpoint") == subscription["endpoint"]:
        raise _ConflictError("This push subscription was reported expired by its push service; subscribe again to get a new one")
    record = remote_config_api.write_remote_config(
        {"clientId": client_id, "key": _PUSH_SUBSCRIPTION_KEY, "value": subscription}
    )
    remote_config_store.put_remote_config(record)
    return record


def _handle_delete_push_subscription(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client retracts its own stored Web Push subscription (e.g. on unsubscribe)."""
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    _require_client_secret(event, client_id)
    remote_config_store.delete_remote_config(client_id, _PUSH_SUBSCRIPTION_KEY)
    return {"clientId": client_id, "key": _PUSH_SUBSCRIPTION_KEY, "deleted": True}


def _handle_put_notification_preference(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client sets its own notification preference (Roadmap 4.6), keyed by its own clientId path parameter.

    Validated strictly (1-4 half-hour delivery slots, read as wall-clock times in the preference's own IANA
    `notificationTimeZone`, which the backend validates -- the client never sends a converted time). The slot-recipient index is updated BEFORE the preference is stored: if the
    second write fails the index may hold slots the stored preference does not list, which the dispatcher ignores (it re-checks
    the stored preference), and a retry of this same PUT repairs it. The reverse order could store a preference nobody delivers to.
    Turning notifications OFF removes the client from the index first for the same reason, in the safe direction: if the preference
    write then fails the client receives nothing until a retry, never a push after it asked to stop.
    """
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    _require_client_secret(event, client_id)
    raw_preference = _json_body(event)
    # Strict first (1-4 half-hour local slots, a valid IANA zone): a malformed body is a 400 before anything is read or written.
    preference = notification_dispatch.parse_notification_preference(raw_preference, strict_delivery_slots=True)
    # The per-creator new-video activation instants are the BACKEND's: derived from what this client had stored before (so an unrelated edit
    # never moves them, and turning notifications or a creator back ON starts a fresh instant), never taken from the request body.
    previous = remote_config_store.get_remote_config(client_id, _NOTIFICATION_PREFERENCE_KEY)
    now = datetime.now(timezone.utc)
    stamped_preference = notification_dispatch.stamp_new_video_activation(
        raw_preference,
        previous_value=previous["value"] if previous is not None else None,
        previous_updated_at=previous.get("updatedAt") if previous is not None else None,
        now=now,
    )
    record = remote_config_api.write_remote_config(
        {"clientId": client_id, "key": _NOTIFICATION_PREFERENCE_KEY, "value": stamped_preference}, now=now
    )
    if preference.enabled:
        notification_slot_store.sync_client_slots(
            client_id, zone=preference.time_zone, slots=preference.delivery_slots, now_iso=record["updatedAt"]
        )
    else:
        notification_slot_store.remove_client(client_id)
    remote_config_store.put_remote_config(record)
    return record


def _handle_put_creator_reminder(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client sets one reminder -- creator-level 全部 (scope "all") or one creator + topic.

    Writes exactly ONE remote-config item (live_reminder.creator_reminder_key):
    nothing is read, merged or rewritten, so it cannot overwrite the creator's
    other scopes, other creators, or unrelated preferences, and two devices
    changing different reminders never clobber each other. Setting 全部 does
    not touch the topic items it shadows (the resolver does the shadowing).
    """
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = live_reminder.creator_reminder_key(params.get("creatorId"), params.get("scope"))
    _require_client_secret(event, client_id)
    raw_setting = _json_body(event)
    live_reminder.parse_live_reminder_setting(raw_setting)
    record = remote_config_api.write_remote_config({"clientId": client_id, "key": key, "value": raw_setting})
    remote_config_store.put_remote_config(record)
    return {"clientId": client_id, "key": key, "value": raw_setting}


def _handle_delete_creator_reminder(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: unset one reminder (creator-level 全部 or one creator + topic) by deleting only its own item."""
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = live_reminder.creator_reminder_key(params.get("creatorId"), params.get("scope"))
    _require_client_secret(event, client_id)
    remote_config_store.delete_remote_config(client_id, key)
    return {"clientId": client_id, "key": key, "deleted": True}


def _handle_put_stream_notification_override(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client sets its own override for one exact stream (from Schedule/Timeline).

    One remote-config item per stream (live_reminder.stream_override_key), written
    on its own: it never reads or changes the creator 全部 / topic reminders it
    outranks, nor any other stream's override.
    """
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = live_reminder.stream_override_key(params.get("videoId"))
    _require_client_secret(event, client_id)
    raw_override = _json_body(event)
    live_reminder.parse_stream_override(raw_override)
    record = remote_config_api.write_remote_config({"clientId": client_id, "key": key, "value": raw_override})
    remote_config_store.put_remote_config(record)
    return {"clientId": client_id, "key": key, "value": raw_override}


def _handle_delete_stream_notification_override(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: remove this client's override for one exact stream, so that stream falls back to the creator 全部 / topic reminders.

    Deletes only that stream's own item; it never reads or touches any other setting. Deleting an override that does not exist is a
    successful no-op (idempotent), like DELETE creator-reminder.
    """
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = live_reminder.stream_override_key(params.get("videoId"))
    _require_client_secret(event, client_id)
    remote_config_store.delete_remote_config(client_id, key)
    return {"clientId": client_id, "key": key, "deleted": True}


def _handle_put_premiere_reminder(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client sets (or changes) its ONE one-time reminder for one exact Premiere, from the Schedule's Premiere details.

    One remote-config item per Premiere (premiere_reminder.premiere_reminder_key), written on its own and replacing the previous choice for that
    Premiere: it never reads or changes any livestream reminder, override or notification preference. The body is {creatorId, reminder} with exactly
    one of the four Premiere reminder choices (the retired 1-minute choice is refused); the Premiere's start time is never stored here (the dispatcher uses the schedule's current one).
    """
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = premiere_reminder.premiere_reminder_key(params.get("videoId"))
    _require_client_secret(event, client_id)
    raw_reminder = _json_body(event)
    premiere_reminder.parse_premiere_reminder(raw_reminder)
    record = remote_config_api.write_remote_config({"clientId": client_id, "key": key, "value": raw_reminder})
    remote_config_store.put_remote_config(record)
    return {"clientId": client_id, "key": key, "value": raw_reminder}


def _handle_delete_premiere_reminder(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: cancel this client's one-time reminder for one exact Premiere by deleting only its own item (idempotent: cancelling a reminder
    that does not exist -- for instance one already delivered and consumed -- is a successful no-op)."""
    params = _merged_params(event)
    client_id = heartbeat_api.parse_client_id(params.get("clientId"))
    key = premiere_reminder.premiere_reminder_key(params.get("videoId"))
    _require_client_secret(event, client_id)
    remote_config_store.delete_remote_config(client_id, key)
    return {"clientId": client_id, "key": key, "deleted": True}


def _handle_put_simultaneous_live_notice(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client opts IN to 同時開播預告 (a notice when several creators it follows are scheduled to start at the same time).

    Writes exactly ONE tiny remote-config item (simultaneous_live.OPT_IN_KEY) -- not a field of the notification preference, whose PUT replaces the
    whole item and would let any stale writer switch this off by omission. The item is the sparse opt-in index the dispatcher lists. The body is
    ignored: the route itself is the choice, and DELETE is the opposite.
    """
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    _require_client_secret(event, client_id)
    record = remote_config_api.write_remote_config({"clientId": client_id, "key": simultaneous_live.OPT_IN_KEY, "value": {"enabled": True}})
    remote_config_store.put_remote_config(record)
    return {"clientId": client_id, "key": simultaneous_live.OPT_IN_KEY, "value": {"enabled": True}}


def _handle_delete_simultaneous_live_notice(event: dict[str, Any]) -> dict[str, Any]:
    """Self-service: a client opts OUT of 同時開播預告 by deleting its opt-in item (idempotent). The dispatcher re-reads the item right before every
    send, so a notice that is still pending for this client is dropped, not delivered."""
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    _require_client_secret(event, client_id)
    remote_config_store.delete_remote_config(client_id, simultaneous_live.OPT_IN_KEY)
    return {"clientId": client_id, "key": simultaneous_live.OPT_IN_KEY, "deleted": True}


def _handle_post_client_credential(event: dict[str, Any]) -> dict[str, Any]:
    """Issue a new client secret for a clientId that doesn't have one yet (PR #18 CodeRabbit hardening).

    The raw secret is returned in this response only — only its hash is
    ever persisted (client_credential_store.py), the same way a password
    would be handled. A clientId that already has a credential gets a clean
    4xx instead of a second raw secret: this route establishes trust for a
    clientId once, it doesn't re-issue it. A client that lost its cached
    secret has no recovery flow at this scale — client_id.ts already mints
    a fresh clientId whenever its own localStorage entry is missing, so the
    common "lost local state" case naturally pairs a new clientId with a
    new credential rather than needing one.

    First-claimant trust model, deliberate: this route has no enrollment
    authenticator or device-attestation check before issuing a credential
    — whichever caller registers a given clientId first *is* that
    clientId's owner from then on, with nothing stronger backing that
    claim. This is intentional, not a gap to close later: Roadmap 4.3's
    clientId is itself anonymous and unauthenticated by design (no
    accounts, no Google login), so no enrollment check here could verify
    "real" ownership beyond what the clientId already doesn't prove.
    Registering first is not a meaningfully weaker guarantee than the
    clientId scheme it hardens, because a clientId is a 122-bit random
    UUID generated client-side and never transmitted anywhere until its
    own browser calls this endpoint — an attacker registering it first
    requires already having learned or guessed that specific unregistered
    UUID, the same precondition every client-scoped route this hardening
    protects already treats as sufficiently unlikely (see this module's
    own docstring). A stronger model (per-account enrollment, device
    attestation) would require Roadmap 4.3's whole no-accounts premise to
    change first.
    """
    client_id = heartbeat_api.parse_client_id(_merged_params(event).get("clientId"))
    secret = client_credential_api.generate_secret()
    created = client_credential_store.create_secret(client_id, client_credential_api.hash_secret(secret))
    if not created:
        raise read_api.ClientError(f"clientId {client_id!r} already has a credential")
    return {"clientId": client_id, "clientSecret": secret}


def _handle_get_admin_heartbeat_stats(event: dict[str, Any]) -> dict[str, Any]:
    """Admin-only aggregate: how many distinct clients have ever sent a heartbeat, and how many are online now."""
    records = heartbeat_store.list_all()
    online_count = sum(1 for record in records if heartbeat_api.online_status(record["lastSeenAt"]) == "online")
    return {"totalClients": len(records), "onlineNow": online_count}


# Routes retired by the ranking simplification (R7/R8B/R9) -- and GET /recent-streams, see its entry: their data (YobiTrendingCache) is no longer produced, so
# there is nothing left to serve. Their API Gateway routes are deliberately KEPT (terraform/api_gateway.tf), so a client
# that still calls one gets a deterministic, machine-readable answer from this Lambda instead of API Gateway's own bare
# 404 (which carries no CORS headers, so a browser reports it only as "Failed to fetch") or the generic "No such route"
# 404 below. 410 Gone (not 404/503): the endpoint is permanently retired, so caches and retry loops should stop, and the
# `code`/`replacement` fields tell a client what to migrate to. Maps the route to its closest replacement, or None.
_RETIRED_ROUTES: dict[str, str | None] = {
    "GET /creators/{creatorId}/trending": "GET /creators/{creatorId}/videos/ranking",
    "GET /organizations/{organization}/trending": None,
    "GET /leaderboard": None,
    "GET /organizations/{organization}/leaderboard": None,
    "GET /topics/{topic}/leaderboard": None,
    # A public per-request proxy of Holodex /videos: it bypassed the 10-minute shared live snapshot (every call was an upstream request) and nothing in
    # the app calls it any more (Home's latest-live row reads GET /creators/{creatorId}/videos/recent, live/upcoming data comes from GET /live-streams).
    "GET /recent-streams": "GET /creators/{creatorId}/videos/recent",
}


def _retired_route_response(route_key: str) -> dict[str, Any]:
    """The fixed 410 body for a retired route. Never reads any store, never echoes request input."""
    return _json_response(
        410,
        {
            "error": f"{route_key} was retired and no longer returns data",
            "code": "ENDPOINT_RETIRED",
            "replacement": _RETIRED_ROUTES[route_key],
        },
    )


_ROUTES: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "GET /videos/{videoId}/growth": _handle_get_video_growth,
    "GET /dashboard/chart-catalog": _handle_get_chart_catalog,
    "GET /topics": _handle_get_topics,
    "GET /about-content": _handle_get_about_content,
    "GET /subscribers/leaderboard": _handle_get_subscriber_leaderboard,
    "GET /creators/{creatorId}/videos/ranking": _handle_get_video_ranking,
    "GET /creators/{creatorId}/videos/recent": _handle_get_recent_creator_videos,
    "GET /creators/{creatorId}/videos/search": _handle_get_creator_video_search,
    "GET /creators/{creatorId}/videos/on-this-day": _handle_get_creator_videos_on_this_day,
    "GET /creators/{creatorId}/oshi-status": _handle_get_oshi_status,
    "GET /creators/{creatorId}/milestones": _handle_get_creator_milestones,
    "GET /milestones": _handle_list_creator_milestones,
    "GET /live-streams": _handle_get_live_streams,
    "POST /heartbeat": _handle_post_heartbeat,
    "GET /heartbeat/{clientId}/status": _handle_get_heartbeat_status,
    "POST /clients/{clientId}/credential": _handle_post_client_credential,
    "POST /remote-config": _handle_post_remote_config,
    "GET /remote-config": _handle_get_remote_config,
    "PUT /clients/{clientId}/push-subscription": _handle_put_push_subscription,
    "DELETE /clients/{clientId}/push-subscription": _handle_delete_push_subscription,
    "PUT /clients/{clientId}/notification-preference": _handle_put_notification_preference,
    "PUT /clients/{clientId}/creator-reminder/{creatorId}/{scope}": _handle_put_creator_reminder,
    "DELETE /clients/{clientId}/creator-reminder/{creatorId}/{scope}": _handle_delete_creator_reminder,
    "PUT /clients/{clientId}/stream-notification-override/{videoId}": _handle_put_stream_notification_override,
    "DELETE /clients/{clientId}/stream-notification-override/{videoId}": _handle_delete_stream_notification_override,
    "PUT /clients/{clientId}/premiere-reminder/{videoId}": _handle_put_premiere_reminder,
    "DELETE /clients/{clientId}/premiere-reminder/{videoId}": _handle_delete_premiere_reminder,
    "PUT /clients/{clientId}/simultaneous-live-notice": _handle_put_simultaneous_live_notice,
    "DELETE /clients/{clientId}/simultaneous-live-notice": _handle_delete_simultaneous_live_notice,
    "GET /admin/heartbeat-stats": _handle_get_admin_heartbeat_stats,
}


def _check_admin_key(event: dict[str, Any]) -> dict[str, Any] | None:
    """Return an error response if this request's admin key is missing/wrong, else None.

    Fails closed if the admin key itself isn't configured/readable (503, not
    a silently-open route) — an admin-protected route with no key configured
    is a deployment mistake, not "anyone may write". Uses a constant-time
    comparison so response timing can't be used to guess the key
    character-by-character.
    """
    try:
        expected = config.get_admin_api_key()
    except config.MissingAdminApiKeyError as exc:
        print(f"Warning: admin API key is not configured/readable ({exc}); refusing this admin-protected route")
        return _json_response(503, {"error": "Admin write endpoint is not configured"})

    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    provided = headers.get(_ADMIN_KEY_HEADER)
    # Encoded to bytes so a non-ASCII header value can't raise TypeError out
    # of compare_digest (it only accepts ASCII-only str) — this now runs
    # inside lambda_handler's own try block as a second layer, but staying
    # byte-safe here keeps this function correct on its own too.
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return _json_response(403, {"error": "Missing or invalid admin API key"})
    return None


def _require_client_secret(event: dict[str, Any], client_id: str) -> None:
    """Raise _ForbiddenError unless X-Client-Secret matches the credential issued to client_id.

    PR #18 CodeRabbit hardening (see module docstring): a clientId alone
    isn't proof of ownership. A client_id with no registered credential at
    all (never called POST /clients/{clientId}/credential) is refused the
    same as a wrong secret — there is no "credential not required yet"
    fallback once a route is protected. Byte-encoded before
    hmac.compare_digest for the same non-ASCII-safety reason
    _check_admin_key already documents.
    """
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    provided = headers.get(_CLIENT_SECRET_HEADER)
    stored_hash = client_credential_store.get_secret_hash(client_id)
    if not provided or stored_hash is None:
        raise _ForbiddenError("Missing or invalid client secret")
    provided_hash = client_credential_api.hash_secret(provided)
    if not hmac.compare_digest(provided_hash.encode("utf-8"), stored_hash.encode("utf-8")):
        raise _ForbiddenError("Missing or invalid client secret")


def _merged_params(event: dict[str, Any]) -> dict[str, Any]:
    """Combine query-string and path parameters into one dict for a parse_* function.

    Path parameters are applied last (they win on a name collision) since a
    path template's own variable (e.g. `{clientId}`) is the authoritative
    source for that value on a route that has one — a same-named query
    parameter would only be a client's mistake, not an override.
    """
    params: dict[str, Any] = {}
    params.update(event.get("queryStringParameters") or {})
    params.update(event.get("pathParameters") or {})
    return params


def _reject_json_constant(constant: str) -> None:
    """Reject `json.loads`'s non-standard NaN/Infinity/-Infinity tokens.

    Python's json module accepts these as a JavaScript-compatible extension,
    but they aren't valid JSON and would otherwise slip a non-finite float
    into an opaque remote-config `value` (Roadmap 4.5) — one DynamoDB's own
    Decimal conversion cannot represent, turning a clean 400 here into an
    unhandled 500 later at write time instead.
    """
    raise ValueError(f"{constant} is not a valid JSON value")


def _json_body(event: dict[str, Any]) -> dict[str, Any]:
    """Parse the request body as a JSON object, raising a clean 4xx for anything else."""
    raw_body = event.get("body") or "{}"
    try:
        # Base64 decoding moved inside this try: malformed base64
        # (binascii.Error, a ValueError subclass) or non-UTF-8 decoded
        # bytes (UnicodeDecodeError, also a ValueError subclass) used to
        # raise before this block, escaping as an unhandled exception —
        # an opaque 500 instead of this function's own clean 4xx.
        if event.get("isBase64Encoded"):
            raw_body = base64.b64decode(raw_body).decode("utf-8")
        body = json.loads(raw_body, parse_constant=_reject_json_constant)
    except (ValueError, TypeError) as exc:
        raise MalformedRequestError(f"Request body is not valid JSON: {exc}") from None
    if not isinstance(body, dict):
        raise MalformedRequestError("Request body must be a JSON object")
    return body


# Fixed-fact reads a browser may keep: route key -> Cache-Control max-age seconds. GET /milestones is the roster birthday and debut dates (they never
# change at runtime); a browser that already holds it for an hour does not call the API at all, on top of the Lambda-side cache.
_CACHEABLE_ROUTES: dict[str, str] = {"GET /milestones": "public, max-age=3600"}


def _json_response(status_code: int, payload: dict[str, Any], cache_control: str | None = None) -> dict[str, Any]:
    """Build an API Gateway HTTP API v2 proxy response (with a Cache-Control header only when the route is cacheable and the call succeeded)."""
    headers = {"Content-Type": "application/json"}
    if cache_control:
        headers["Cache-Control"] = cache_control
    return {
        "statusCode": status_code,
        "headers": headers,
        "body": json.dumps(payload),
    }

"""TEST ONLY: the HTTP API v2 event the shared API delivers for F37's public route (no credential of any kind)."""

from __future__ import annotations

ROUTE = "GET /creators/{creatorId}/videos/on-this-day"


def event(creator: str | None, query: dict | None = None, *, headers: dict | None = None) -> dict:
    """An anonymous GET for one creator and month/day, as a visitor's browser sends it."""
    return {"version": "2.0", "routeKey": ROUTE, "rawPath": f"/creators/{creator}/videos/on-this-day",
            "pathParameters": {"creatorId": creator} if creator is not None else None,
            "queryStringParameters": {name: str(value) for name, value in query.items()} if query else None,
            "headers": headers or {}}

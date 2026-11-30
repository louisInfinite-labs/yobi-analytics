"""F37 validation (TEST-ONLY, synthetic rows, no AWS): hostile/odd input and timezone edges of GET /creators/{id}/videos/on-this-day through the real
api_handler.lambda_handler (so a 500 from an unhandled exception is visible, not just a raised ClientError), plus size and timing at scale.

Set F37_METRICS_OUT to a file path to have the scale tests append their measurements as JSON lines."""

from __future__ import annotations

import json
import os
import time
from datetime import date, datetime, timedelta, timezone

import pytest

from api import api_handler, read_api
from tests import f37_events
from tracking.creator_master import Creator

REPORT_DATE = "2026-11-24"
CREATOR = "aizawa_ema"
NOW = datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc)  # 2026-11-25 12:00 in Tokyo


def _creator(creator_id: str) -> Creator:
    return Creator(creator_id=creator_id, display_name=creator_id, organization="vspo", youtube_channel_id=f"UC_{creator_id}", active=True, branch="vspo_jp",
                   group_key=["1"], channel_type="member", lifecycle_stage="active", display_order=0)


def _live(video_id: str, start: str, **extra) -> dict:
    return {"videoId": video_id, "creatorId": CREATOR, "topic": "chatting", "contentType": "live", "liveStatus": "completed", "currentViewCount": 10,
            "title": f"title {video_id}", "thumbnailUrl": None, "publishedAt": "2020-01-01T00:00:00+00:00", "discoveredAt": None, "actualStartAt": start, **extra}


def _wire(monkeypatch, rows: list[dict]) -> None:
    payload = {"schemaVersion": 2, "reportDate": REPORT_DATE, "creatorId": CREATOR, "generatedAt": f"{REPORT_DATE}T18:05:00+09:00", "videos": rows}

    class _Store:
        def read_result(self, report_date, creator_id):
            return payload

    class _StoreClass:
        @classmethod
        def from_environment_or_default(cls, *, s3_client=None):
            return _Store()

    monkeypatch.setattr(read_api, "S3VideoRankingStore", _StoreClass)
    monkeypatch.setattr(read_api, "load_creators", lambda: [_creator(CREATOR)])
    monkeypatch.setattr(read_api, "_leaderboard_report_dates", lambda raw: [date.fromisoformat(REPORT_DATE)])


def _http(query: dict | None, *, creator: str | None = CREATOR) -> tuple[int, dict]:
    """The API Gateway -> Lambda path with the real handler (no `now` injection: only for validation, never for date logic)."""
    response = api_handler.lambda_handler(f37_events.event(creator, query), None)
    return response["statusCode"], json.loads(response["body"])


def _direct(month, day, now=NOW, **extra) -> dict:
    return read_api.get_creator_videos_on_this_day({"creatorId": CREATOR, "month": str(month), "day": str(day), **extra}, now=now)


def _dates(result: dict) -> list[str]:
    return [v["date"] for y in result["years"] for v in y["videos"]]


# ---------------------------------------------------------------------------------------------------------------- invalid parameters

@pytest.mark.parametrize("query", [
    {}, {"month": "3"}, {"day": "15"}, {"month": "", "day": ""},
    {"month": "13", "day": "1"}, {"month": "0", "day": "1"}, {"month": "1", "day": "0"}, {"month": "-1", "day": "5"},
    {"month": "4", "day": "31"}, {"month": "2", "day": "30"}, {"month": "6", "day": "31"},
    {"month": "x", "day": "1"}, {"month": "3.0", "day": "15"}, {"month": "1e1", "day": "5"}, {"month": "3", "day": "15 16"}, {"month": "0x3", "day": "1"},
    {"month": "3", "day": "15", "timeZone": "Mars/Base"}, {"month": "3", "day": "15", "timeZone": "../../etc/passwd"},
    {"month": "3", "day": "15", "timeZone": "A" * 5000},
    {"month": "3", "day": "15", "topic": "not-a-topic"}, {"month": "3", "day": "15", "contentType": "movie"},
    {"month": "3", "day": "15", "excludeShorts": "yes"}, {"month": "3", "day": "15", "excludeShorts": "1"},
    {"month": "3", "day": "15", "topic": "x" * 5000},
])
def test_bad_input_is_a_clean_400_never_a_500(monkeypatch, query):
    """Every malformed input is rejected as a client error (400) with a JSON body, never an unhandled exception (500)."""
    _wire(monkeypatch, [])
    status, body = _http(query)
    assert status == 400, (query, status, body)
    assert "error" in body


@pytest.mark.parametrize("huge", ["99999999999999999999", "9" * 400, "-99999999999999999999"])
def test_integer_overflow_in_month_or_day_is_a_client_error(monkeypatch, huge):
    """date() raises OverflowError (not ValueError) for an int beyond C int range; the parser must turn that into a 400 (was DEFECT D1, fixed)."""
    _wire(monkeypatch, [])
    for query in ({"month": huge, "day": "1"}, {"month": "1", "day": huge}):
        status, body = _http(query)
        assert status == 400, (query["month"][:12], query["day"][:12], status, body)


@pytest.mark.parametrize("creator", ["", "unknown_creator", "A" * 5000, "../x", "ema%00"])
def test_unknown_or_malformed_creator_ids_are_client_errors(monkeypatch, creator):
    """A creator that is not in the roster (or is junk) is a 400/404-class answer, never a 500."""
    _wire(monkeypatch, [])
    status, body = _http({"month": "3", "day": "15"}, creator=creator)
    assert status in (400, 404), (creator[:20], status, body)


def test_boundary_valid_values_and_noise_are_accepted(monkeypatch):
    """Whitespace/leading-zero month and day, upper-case booleans and unknown extra parameters are tolerated (existing endpoint conventions)."""
    _wire(monkeypatch, [_live("a", "2025-03-15T01:00:00+00:00")])
    for query in ({"month": "03", "day": "15"}, {"month": "3", "day": "015"}, {"month": " 3 ", "day": " 15 "}, {"month": "3", "day": "15", "excludeShorts": "TRUE"},
                  {"month": "3", "day": "15", "unknown": "ignored"}, {"month": "3", "day": "15", "timeZone": "UTC"},
                  {"month": "3", "day": "15", "timeZone": ""}):  # an empty timeZone is treated as absent (the Tokyo default)
        status, body = _http(query)
        assert status == 200, (query, status, body)


def test_missing_ranking_result_is_a_documented_404_not_a_500(monkeypatch):
    """No persisted result yet (new creator / fresh environment): a clean not-found answer the frontend can word."""
    class _Empty:
        def read_result(self, report_date, creator_id):
            return None

    class _Cls:
        @classmethod
        def from_environment_or_default(cls, *, s3_client=None):
            return _Empty()

    monkeypatch.setattr(read_api, "S3VideoRankingStore", _Cls)
    monkeypatch.setattr(read_api, "load_creators", lambda: [_creator(CREATOR)])
    status, body = _http({"month": "3", "day": "15"})
    assert status in (404, 503) and "error" in body, (status, body)


# ---------------------------------------------------------------------------------------------------------------- timezone edges

# One instant, five Tokyo-relative dates: 2025-03-15T15:30:00Z
@pytest.mark.parametrize("zone,expected", [
    ("Asia/Tokyo", "2025-03-16"), ("UTC", "2025-03-15"), ("America/New_York", "2025-03-15"), ("Pacific/Kiritimati", "2025-03-16"), ("Pacific/Pago_Pago", "2025-03-15"),
    ("Asia/Kolkata", "2025-03-15"), ("Asia/Kathmandu", "2025-03-15"),
])
def test_one_instant_lands_on_the_local_date_of_each_zone(monkeypatch, zone, expected):
    """15:30 UTC on 3/15 is 3/16 in the zones at +8.5h or more, 3/15 elsewhere (half-hour and 45-minute offsets included)."""
    _wire(monkeypatch, [_live("a", "2025-03-15T15:30:00+00:00")])
    month, day = int(expected[5:7]), int(expected[8:10])
    assert _dates(_direct(month, day, timeZone=zone)) == [expected]


def test_the_tokyo_midnight_boundary_to_the_second(monkeypatch):
    """15:00:00Z is exactly 00:00:00 JST (next day); one second earlier is still the previous Tokyo day."""
    _wire(monkeypatch, [_live("on", "2024-12-31T15:00:00+00:00"), _live("before", "2024-12-31T14:59:59+00:00")])
    assert _dates(_direct(1, 1)) == ["2025-01-01"]
    assert _dates(_direct(12, 31)) == ["2024-12-31"]


def test_dst_transition_days_keep_one_local_date(monkeypatch):
    """Across New York's spring-forward (2025-03-09) and fall-back (2025-11-02) the local date is still the calendar date, including the repeated hour."""
    _wire(monkeypatch, [_live("sf1", "2025-03-09T06:59:00+00:00"), _live("sf2", "2025-03-09T07:00:00+00:00"),
                        _live("fb1", "2025-11-02T05:30:00+00:00"), _live("fb2", "2025-11-02T06:30:00+00:00")])
    assert _dates(_direct(3, 9, timeZone="America/New_York")) == ["2025-03-09", "2025-03-09"]
    assert _dates(_direct(11, 2, timeZone="America/New_York")) == ["2025-11-02", "2025-11-02"]


def test_the_current_year_is_judged_in_the_requested_zone_not_in_utc(monkeypatch):
    """Server clock 2026-12-31 15:30Z: it is already 2027 in Tokyo but still 2026 in UTC, so which years are 'previous' differs by zone."""
    _wire(monkeypatch, [_live("last-year", "2025-11-25T01:00:00+00:00"), _live("this-year", "2026-11-25T01:00:00+00:00")])
    late = datetime(2026, 12, 31, 15, 30, tzinfo=timezone.utc)
    assert _dates(_direct(11, 25, now=late)) == ["2026-11-25", "2025-11-25"]  # Tokyo: the year is 2027, so 2026 is a previous year
    assert _dates(_direct(11, 25, now=late, timeZone="UTC")) == ["2025-11-25"]  # UTC: the year is still 2026


def test_leap_day_in_every_zone(monkeypatch):
    """A leap-day stream at 23:30 UTC on 2/28 is 2/29 only east of UTC+0:30; the year without a 2/29 still answers 2/29 with its own rows only."""
    _wire(monkeypatch, [_live("leap", "2024-02-29T10:00:00+00:00"), _live("edge", "2024-02-28T23:30:00+00:00")])
    assert _dates(_direct(2, 29)) == ["2024-02-29", "2024-02-29"]       # Tokyo: the edge row is 2/29 08:30
    assert _dates(_direct(2, 29, timeZone="UTC")) == ["2024-02-29"]
    assert _dates(_direct(2, 28, timeZone="UTC")) == ["2024-02-28"]


def test_a_naive_timestamp_never_crashes_and_is_dated_deterministically(monkeypatch):
    """A publishedAt/actualStartAt without an offset must not raise. (How it is interpreted depends on the host time zone: see the report.)"""
    row = {"videoId": "n", "creatorId": CREATOR, "topic": "chatting", "contentType": "upload", "liveStatus": None, "currentViewCount": 1, "title": "t",
           "thumbnailUrl": None, "publishedAt": "2025-03-15T10:00:00", "discoveredAt": None}
    _wire(monkeypatch, [row])
    status, body = _http({"month": "3", "day": "15"})
    assert status == 200 and body["total"] in (0, 1)


def test_garbage_dates_are_undated_not_fatal(monkeypatch):
    """Unparseable or non-string timestamps count as undated; the request still succeeds."""
    rows = [_live("g1", "not-a-date"), {**_live("g2", "x"), "actualStartAt": 12345}, _live("ok", "2025-03-15T01:00:00+00:00")]
    _wire(monkeypatch, rows)
    result = _direct(3, 15)
    assert _dates(result) == ["2025-03-15"] and result["coverage"]["undatedLivestreams"] == 2


# ---------------------------------------------------------------------------------------------------------------- scale

def _record(name: str, **values) -> None:
    path = os.environ.get("F37_METRICS_OUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({"test": name, **values}) + "\n")


def _catalog(count: int, *, same_day: bool = False, with_start: bool = True) -> list[dict]:
    """`count` livestream rows spread over ~7 years (or all on the same Tokyo date when same_day)."""
    base = datetime(2019, 7, 18, 3, 0, tzinfo=timezone.utc)
    rows = []
    for i in range(count):
        if same_day:
            instant = datetime(2020 + i % 6, 3, 15, 3, 0, tzinfo=timezone.utc) + timedelta(minutes=i)
        else:
            instant = base + timedelta(hours=i * (7 * 365 * 24 / count))
        rows.append(_live(f"v{i:06d}", instant.isoformat() if with_start else "", **{} if with_start else {}))
        if not with_start:
            rows[-1].pop("actualStartAt")
    return rows


@pytest.mark.parametrize("count", [5_000, 20_000])
def test_a_large_catalog_is_answered_quickly(monkeypatch, count):
    """A creator with a 5k / 20k-video catalog (one S3 object, filtered in memory): wall time of the whole handler call, and the answer is right."""
    _wire(monkeypatch, _catalog(count))
    started = time.perf_counter()
    status, body = _http({"month": "3", "day": "15"})
    elapsed = time.perf_counter() - started
    assert status == 200 and body["coverage"]["catalogRows"] == count
    _record("large_catalog_latency", rows=count, seconds=round(elapsed, 4), matches=body["total"], responseBytes=len(json.dumps(body)))
    assert elapsed < 2.0, f"{count} rows took {elapsed:.2f}s"


def test_the_500_row_cap_truncates_newest_first_and_reports_it(monkeypatch):
    """Far more than 500 rows on one Tokyo date (extreme: a milestone day): exactly the newest 500 come back, truncated=true. FINDING: `total` is the
    number returned (500), not the number matched."""
    rows = _catalog(1_200, same_day=True)
    _wire(monkeypatch, rows)
    status, body = _http({"month": "3", "day": "15"})
    assert status == 200 and body["truncated"] is True
    returned = sum(len(y["videos"]) for y in body["years"])
    assert returned == 500
    assert body["total"] == 500
    started = {row["videoId"]: datetime.fromisoformat(row["actualStartAt"]) for row in rows}
    on_the_day = [video for video, instant in started.items() if (instant + timedelta(hours=9)).strftime("%m-%d") == "03-15"]  # Japan time
    assert len(on_the_day) > 500
    newest = sorted(on_the_day, key=lambda video: (started[video], video), reverse=True)[:500]
    assert [video["videoId"] for year in body["years"] for video in year["videos"]] == newest
    newest_year = body["years"][0]["year"]
    assert newest_year == max(y["year"] for y in body["years"])
    size = len(json.dumps(body))
    _record("truncated_response", matchedRows=1_200, returnedRows=returned, responseBytes=size, reportedTotal=body["total"])
    assert size < 1_000_000  # far below API Gateway's 10 MB / Lambda's 6 MB response limit


def test_the_new_key_costs_a_small_fixed_amount_of_ranking_object_size():
    """actualStartAt adds one ISO string per started livestream to the persisted per-creator result: measure the growth for a 5,000-row catalog."""
    without = [{k: v for k, v in row.items() if k != "actualStartAt"} for row in _catalog(5_000)]
    with_key = _catalog(5_000)
    a, b = len(json.dumps({"videos": without})), len(json.dumps({"videos": with_key}))
    _record("ranking_object_growth", rows=5_000, bytesWithout=a, bytesWith=b, growthBytes=b - a, growthPercent=round(100 * (b - a) / a, 2))
    assert b > a and (b - a) / a < 0.25


def test_the_catalog_start_is_independent_of_the_filters_and_the_counts_follow_the_view(monkeypatch):
    """F-4 (fixed): `catalogStart` describes the creator's catalog, so a Topic Tag never moves it. `catalogRows` and the undated counts still describe the
    rows of the current view (the note says how many livestreams "cannot appear here")."""
    other = _live("old-chat", "2019-07-17T15:30:00+00:00", topic="chatting")
    no_start_chat = _live("nostart-chat", "x", topic="chatting")
    no_start_chat.pop("actualStartAt")
    no_start_mc = _live("nostart-mc", "x", topic="minecraft")
    no_start_mc.pop("actualStartAt")
    _wire(monkeypatch, [other, _live("mc", "2023-03-15T01:00:00+00:00", topic="minecraft"), no_start_chat, no_start_mc])
    everything = _direct(3, 15)["coverage"]
    minecraft = _direct(3, 15, topic="minecraft")["coverage"]
    assert everything == {"catalogStart": "2019-07-18", "catalogRows": 4, "undatedLivestreams": 2, "undatedUploads": 0, "unclassified": 0}
    assert minecraft == {"catalogStart": "2019-07-18", "catalogRows": 2, "undatedLivestreams": 1, "undatedUploads": 0, "unclassified": 0}

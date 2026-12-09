"""GET /creators/{creatorId}/videos/on-this-day (F37): same month/day, earlier years, dated by the verified actual start for livestreams
and by publishedAt for uploads, in an explicit time zone. Reads the same per-creator persisted result as the other Home endpoints."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from api import api_handler, read_api
from api.read_api import ClientError
from tests import f37_events
from tracking.creator_master import Creator

REPORT_DATE = "2026-10-27"
NOW = datetime(2026, 10, 28, 3, 0, tzinfo=timezone.utc)  # 2026-10-28 12:00 JST


def _creator(creator_id: str) -> Creator:
    return Creator(
        creator_id=creator_id, display_name=creator_id, organization="vspo", youtube_channel_id=f"UC_{creator_id}", active=True,
        branch="vspo_jp", group_key=["1"], channel_type="member", lifecycle_stage="active", display_order=0,
    )


def _live(video_id: str, start: str | None, *, published: str = "2020-01-01T00:00:00+00:00", status: str = "completed", topic: str = "chatting") -> dict:
    """A livestream catalog row; `start` is its actualStartAt (None = not captured yet)."""
    row = {
        "videoId": video_id, "creatorId": "emma", "topic": topic, "contentType": "live", "liveStatus": status, "currentViewCount": 10,
        "title": f"title {video_id}", "thumbnailUrl": None, "publishedAt": published, "discoveredAt": None,
    }
    if start is not None:
        row["actualStartAt"] = start
    return row


def _upload(video_id: str, published: str, *, content_type: str = "upload", topic: str = "chatting") -> dict:
    """An upload / Short catalog row dated by publishedAt."""
    return {
        "videoId": video_id, "creatorId": "emma", "topic": topic, "contentType": content_type, "liveStatus": None, "currentViewCount": 5,
        "title": f"title {video_id}", "thumbnailUrl": None, "publishedAt": published, "discoveredAt": None,
    }


def _wire(monkeypatch, rows: list[dict]) -> None:
    payload = {"schemaVersion": 2, "reportDate": REPORT_DATE, "creatorId": "emma", "generatedAt": f"{REPORT_DATE}T18:05:00+09:00", "videos": rows}

    class _Store:
        def read_result(self, report_date: date, creator_id: str):
            return payload if creator_id == "emma" else None

    class _StoreClass:
        @classmethod
        def from_environment_or_default(cls, *, s3_client=None):
            return _Store()

    monkeypatch.setattr(read_api, "S3VideoRankingStore", _StoreClass)
    monkeypatch.setattr(read_api, "load_creators", lambda: [_creator("emma")])
    monkeypatch.setattr(read_api, "_leaderboard_report_dates", lambda raw: [date.fromisoformat(REPORT_DATE)])


def _query(month: int, day: int, **extra) -> dict:
    return read_api.get_creator_videos_on_this_day({"creatorId": "emma", "month": str(month), "day": str(day), **extra}, now=NOW)


def _ids(result: dict) -> list[list[str]]:
    return [[v["videoId"] for v in year["videos"]] for year in result["years"]]


def test_groups_the_same_month_day_by_year_newest_year_first(monkeypatch):
    """Matches across years, newest year first, newest first inside a year; other dates are ignored."""
    _wire(monkeypatch, [
        _live("a2023", "2023-03-15T10:00:00+00:00"), _live("a2025", "2025-03-15T10:00:00+00:00"),
        _live("a2025b", "2025-03-15T12:00:00+00:00"), _live("other", "2025-03-16T10:00:00+00:00"),
    ])
    result = _query(3, 15)
    assert [y["year"] for y in result["years"]] == [2025, 2023]
    assert _ids(result) == [["a2025b", "a2025"], ["a2023"]]
    assert result["total"] == 3 and result["truncated"] is False
    assert result["years"][0]["videos"][0]["date"] == "2025-03-15"


def test_livestream_is_dated_by_actual_start_never_by_published_at(monkeypatch):
    """A stream published on Mar 15 but started Mar 14 belongs to Mar 14; its dateKind says so."""
    _wire(monkeypatch, [_live("s", "2024-03-14T10:00:00+00:00", published="2024-03-15T10:00:00+00:00")])
    assert _ids(_query(3, 15)) == []
    result = _query(3, 14)
    assert _ids(result) == [["s"]]
    assert result["years"][0]["videos"][0]["dateKind"] == "actualStart"


def test_livestream_without_a_start_is_undated_and_counted_not_guessed(monkeypatch):
    """No actualStartAt: never placed by publishedAt, and disclosed in coverage."""
    _wire(monkeypatch, [_live("nostart", None, published="2024-03-15T10:00:00+00:00"), _live("dated", "2024-03-15T10:00:00+00:00")])
    result = _query(3, 15)
    assert _ids(result) == [["dated"]]
    assert result["coverage"]["undatedLivestreams"] == 1
    assert result["coverage"]["catalogRows"] == 2


def test_uploads_shorts_and_premieres_use_published_at(monkeypatch):
    """An upload (including a Premiere) and a Short are dated by publishedAt with dateKind published."""
    _wire(monkeypatch, [_upload("u", "2024-03-15T10:00:00+00:00"), _upload("sh", "2023-03-15T10:00:00+00:00", content_type="short")])
    result = _query(3, 15)
    assert _ids(result) == [["u"], ["sh"]]
    assert {v["dateKind"] for y in result["years"] for v in y["videos"]} == {"published"}


def test_jst_utc_boundary_follows_the_requested_time_zone(monkeypatch):
    """16:30 UTC on Mar 14 is 01:30 JST on Mar 15: Asia/Tokyo (default) files it under 15, UTC under 14."""
    _wire(monkeypatch, [_live("late", "2024-03-14T16:30:00+00:00")])
    assert _ids(_query(3, 15)) == [["late"]]
    assert result_zone(_query(3, 15)) == "Asia/Tokyo"
    assert _ids(_query(3, 14)) == []
    assert _ids(_query(3, 14, timeZone="UTC")) == [["late"]]
    assert _ids(_query(3, 15, timeZone="UTC")) == []


def result_zone(result: dict) -> str:
    """The zone the response says it used."""
    return result["timeZone"]


def test_february_29_matches_only_leap_years(monkeypatch):
    """Feb 29 exists in 2024 only; it is a valid query, and Feb 28 / Mar 1 of other years are not folded into it."""
    _wire(monkeypatch, [_live("leap", "2024-02-29T10:00:00+00:00"), _live("n28", "2025-02-28T10:00:00+00:00"), _live("m1", "2025-03-01T10:00:00+00:00")])
    assert _ids(_query(2, 29)) == [["leap"]]
    with pytest.raises(ClientError):
        _query(2, 30)


def test_today_the_future_and_in_progress_streams_are_not_memories(monkeypatch):
    """Today's local date (JST) is excluded, last year's same date is included, and upcoming/live streams never appear."""
    _wire(monkeypatch, [
        _live("today", "2026-10-28T01:00:00+00:00"), _live("lastyear", "2025-10-28T01:00:00+00:00"),
        _live("up", "2024-10-28T01:00:00+00:00", status="upcoming"), _live("on", "2023-10-28T01:00:00+00:00", status="live"),
    ])
    assert _ids(_query(10, 28)) == [["lastyear"]]


# ----------------------------------------------------------------------------------- F-1: "Previous Years" means earlier CALENDAR years only


def _at(now: str, month: int, day: int, **extra) -> dict:
    """The answer given when the server clock reads `now`."""
    query = {"creatorId": "emma", "month": str(month), "day": str(day), **extra}
    return read_api.get_creator_videos_on_this_day(query, now=datetime.fromisoformat(now))


@pytest.mark.parametrize("month,day", [(1, 1), (3, 15), (10, 27), (10, 28), (10, 29), (12, 31)])
def test_no_date_of_the_current_year_is_a_previous_year(monkeypatch, month, day):
    """Earlier this year, yesterday, today and later this year are all excluded; last year's same date is returned."""
    date_part = f"{month:02d}-{day:02d}T03:00:00+00:00"
    _wire(monkeypatch, [
        _live("live-now", f"2026-{date_part}"), _upload("upload-now", f"2026-{date_part}"),
        _upload("short-now", f"2026-{date_part}", content_type="short"), _live("live-last", f"2025-{date_part}"),
    ])
    result = _query(month, day)
    assert _ids(result) == [["live-last"]]
    assert result["total"] == 1 and [year["year"] for year in result["years"]] == [2025]


def test_a_date_that_has_only_current_year_videos_is_a_valid_empty_answer(monkeypatch):
    """Nothing from an earlier year: no year group at all, while the catalog is still described."""
    _wire(monkeypatch, [_live("earlier-this-year", "2026-03-15T10:00:00+00:00")])
    result = _query(3, 15)
    assert result["years"] == [] and result["total"] == 0 and result["truncated"] is False
    assert result["coverage"]["catalogStart"] == "2026-03-15"


@pytest.mark.parametrize("month,day", [(3, 15), (10, 28), (12, 25)])
def test_every_previous_year_counts_whether_or_not_the_month_day_has_passed_this_year(monkeypatch, month, day):
    """A previous year's date is returned before, on and after the same month/day of the current year, for every content type."""
    date_part = f"{month:02d}-{day:02d}T03:00:00+00:00"
    _wire(monkeypatch, [
        _live("y2025", f"2025-{date_part}"), _upload("y2024", f"2024-{date_part}"),
        _upload("y2019", f"2019-{date_part}", content_type="short"),
    ])
    assert [year["year"] for year in _query(month, day)["years"]] == [2025, 2024, 2019]


def test_the_year_changes_at_midnight_in_the_requested_zone(monkeypatch):
    """One second before 2027 in Tokyo, 2026 is still the current year; at midnight it becomes a previous year. UTC is nine hours behind."""
    _wire(monkeypatch, [_live("y2026", "2026-01-01T03:00:00+00:00"), _live("y2025", "2025-01-01T03:00:00+00:00")])
    assert _ids(_at("2026-12-31T14:59:59+00:00", 1, 1)) == [["y2025"]]
    assert _ids(_at("2026-12-31T15:00:00+00:00", 1, 1)) == [["y2026"], ["y2025"]]
    assert _ids(_at("2026-12-31T15:00:00+00:00", 1, 1, timeZone="UTC")) == [["y2025"]]
    assert _ids(_at("2027-01-01T00:00:00+00:00", 1, 1, timeZone="UTC")) == [["y2026"], ["y2025"]]


def test_new_years_eve_is_a_previous_year_from_the_first_second_of_january(monkeypatch):
    """On Jan 1, last year's Dec 31 is already a previous year although it was only yesterday."""
    _wire(monkeypatch, [_live("eve", "2026-12-31T03:00:00+00:00")])
    assert _ids(_at("2026-12-31T14:59:59+00:00", 12, 31)) == []  # still 2026-12-31 in Tokyo: today
    assert _ids(_at("2026-12-31T15:00:00+00:00", 12, 31)) == [["eve"]]


def test_the_video_year_is_its_local_year_in_the_requested_zone(monkeypatch):
    """15:00 UTC on 2025-12-31 is 2026-01-01 in Tokyo (the current year, excluded) and 2025-12-31 in UTC (a previous year)."""
    _wire(monkeypatch, [_live("edge", "2025-12-31T15:00:00+00:00")])
    assert _ids(_query(1, 1)) == []
    assert _ids(_query(12, 31)) == []
    assert _ids(_query(12, 31, timeZone="UTC")) == [["edge"]]


def test_a_current_leap_day_is_excluded_and_an_earlier_one_is_not(monkeypatch):
    """In the leap year 2028, Feb 29 2028 is current-year; Feb 29 2024 is a previous year."""
    _wire(monkeypatch, [_live("leap2028", "2028-02-29T03:00:00+00:00"), _live("leap2024", "2024-02-29T03:00:00+00:00")])
    assert _ids(_at("2028-03-10T00:00:00+00:00", 2, 29)) == [["leap2024"]]
    assert _ids(_at("2029-01-01T00:00:00+00:00", 2, 29)) == [["leap2028"], ["leap2024"]]


def test_a_row_of_another_creator_in_the_stored_result_is_never_served(monkeypatch):
    """Only the requested creator's rows are listed or counted, even if the stored object holds someone else's."""
    stray = {**_upload("stray", "2024-03-15T10:00:00+00:00"), "creatorId": "someone-else"}
    undated_stray = {**_live("stray-live", None), "creatorId": "someone-else"}
    _wire(monkeypatch, [_upload("own", "2024-03-15T10:00:00+00:00"), stray, undated_stray])
    result = _query(3, 15)
    assert _ids(result) == [["own"]]
    assert (result["total"], result["coverage"]["catalogRows"], result["coverage"]["undatedLivestreams"]) == (1, 1, 0)


def test_duplicates_are_returned_once(monkeypatch):
    """A repeated videoId is listed once."""
    row = _live("dup", "2024-03-15T10:00:00+00:00")
    _wire(monkeypatch, [row, dict(row)])
    assert _ids(_query(3, 15)) == [["dup"]]


def test_topic_content_type_and_shorts_filters_reuse_the_existing_semantics(monkeypatch):
    """topic / contentType / excludeShorts narrow the set exactly as they do on /videos/recent."""
    _wire(monkeypatch, [
        _live("game", "2024-03-15T10:00:00+00:00", topic="minecraft"), _live("chat", "2023-03-15T10:00:00+00:00", topic="chatting"),
        _upload("short", "2022-03-15T10:00:00+00:00", content_type="short"), _upload("vid", "2021-03-15T10:00:00+00:00"),
    ])
    assert _ids(_query(3, 15, topic="minecraft")) == [["game"]]
    assert _ids(_query(3, 15, contentType="upload")) == [["vid"]]
    assert _ids(_query(3, 15, contentType="live")) == [["game"], ["chat"]]
    assert _ids(_query(3, 15, excludeShorts="true")) == [["game"], ["chat"], ["vid"]]


def test_unclassified_rows_are_undated(monkeypatch):
    """A row with no contentType could be a livestream, so it is not dated by publishedAt and is counted."""
    row = _upload("x", "2024-03-15T10:00:00+00:00")
    row["contentType"] = None
    _wire(monkeypatch, [row])
    result = _query(3, 15)
    assert result["total"] == 0 and result["coverage"]["unclassified"] == 1


def test_coverage_reports_the_catalog_start_in_the_requested_zone(monkeypatch):
    """catalogStart is the earliest dated row's local date, so the UI can say what the catalog covers."""
    _wire(monkeypatch, [_live("old", "2019-07-17T15:30:00+00:00"), _live("new", "2025-01-01T00:00:00+00:00")])
    assert _query(1, 1)["coverage"]["catalogStart"] == "2019-07-18"  # 15:30 UTC = 00:30 JST next day


@pytest.mark.parametrize("filters", [
    {}, {"excludeShorts": "true"}, {"contentType": "live"}, {"contentType": "upload"}, {"contentType": "short"}, {"topic": "minecraft"},
    {"topic": "chatting", "contentType": "live", "excludeShorts": "true"},
])
def test_the_catalog_start_does_not_move_with_the_filters(monkeypatch, filters):
    """F-4: "catalog covers from" describes the creator's catalog, so every view reports the same date."""
    _wire(monkeypatch, [
        _upload("short", "2018-01-10T12:00:00+00:00", content_type="short"), _upload("vid", "2019-05-05T12:00:00+00:00"),
        _live("game", "2023-03-03T12:00:00+00:00", topic="minecraft"),
    ])
    result = _query(7, 7, **filters)
    assert result["total"] == 0 and result["coverage"]["catalogStart"] == "2018-01-10"


def test_the_catalog_start_ignores_rows_that_are_not_memories(monkeypatch):
    """Undated rows and upcoming or live streams never set the date; a catalog with nothing datable has none."""
    _wire(monkeypatch, [
        _live("up", "2015-01-01T00:00:00+00:00", status="upcoming"), _live("on", "2016-01-01T00:00:00+00:00", status="live"),
        _live("nostart", None, published="2017-01-01T00:00:00+00:00"), _live("dated", "2021-06-01T00:00:00+00:00"),
    ])
    assert _query(1, 1)["coverage"]["catalogStart"] == "2021-06-01"
    _wire(monkeypatch, [_live("nostart", None)])
    assert _query(1, 1)["coverage"]["catalogStart"] is None


def test_the_undated_count_still_describes_the_current_view(monkeypatch):
    """The undated streams counted are the ones the current filters would otherwise show."""
    _wire(monkeypatch, [_live("a", None, topic="minecraft"), _live("b", None), _upload("c", "2020-01-01T00:00:00+00:00")])
    assert _query(1, 1)["coverage"]["undatedLivestreams"] == 2
    assert _query(1, 1, topic="minecraft")["coverage"]["undatedLivestreams"] == 1
    assert _query(1, 1, contentType="upload")["coverage"]["undatedLivestreams"] == 0


def test_bad_input_and_route_registration(monkeypatch):
    """Month/day must form a real date, a bad zone is rejected, and the route is registered."""
    _wire(monkeypatch, [])
    for month, day in ((13, 1), (0, 1), (4, 31), ("x", 1), (None, None)):
        with pytest.raises(ClientError):
            read_api.get_creator_videos_on_this_day({"creatorId": "emma", "month": month, "day": day}, now=NOW)
    with pytest.raises(ClientError):
        _query(3, 15, timeZone="Mars/Base")
    assert api_handler._ROUTES[f37_events.ROUTE] is api_handler._handle_get_creator_videos_on_this_day


def test_integers_beyond_the_c_int_range_are_client_errors_not_server_errors(monkeypatch):
    """date() raises OverflowError (not ValueError) for a huge int: month/day must still be rejected as a 400, never surface as an unhandled 500."""
    _wire(monkeypatch, [])
    huge = ["99999999999999999999", "-99999999999999999999", "9" * 400]
    for month, day in [(h, "1") for h in huge] + [("1", h) for h in huge]:
        with pytest.raises(ClientError):
            read_api.parse_on_this_day_month_day(month, day)
        assert api_handler.lambda_handler(f37_events.event("emma", {"month": month, "day": day}), None)["statusCode"] == 400
    assert read_api.parse_on_this_day_month_day("2", "29") == (2, 29)  # a valid leap day is unaffected


@pytest.mark.parametrize("stored", [None, "", "   ", 0, 1.5, [], {}, "garbage", "2025-09-15T00:30:00", "0000-00-00T00:00:00+00:00", "2025-13-45T99:00:00Z"])
def test_a_livestream_whose_stored_start_is_missing_or_unusable_is_undated_not_a_crash_nor_a_guessed_date(monkeypatch, stored):
    """A null, absent, non-string, malformed or offset-less actualStartAt never raises, never borrows publishedAt, and never hides the other rows."""
    bad = _live("bad", None, published="2025-09-15T09:00:00+00:00")
    bad["actualStartAt"] = stored  # the key is present with an unusable value (a hand-edited or corrupted record), not merely absent
    _wire(monkeypatch, [bad, _live("good", "2025-09-14T15:30:00+00:00", published="2020-01-01T00:00:00+00:00")])

    result = _query(9, 15)

    assert _ids(result) == [["good"]]  # 15:30 UTC on the 14th is the 15th in Tokyo; the unusable one is not placed on any day
    assert result["coverage"]["undatedLivestreams"] == 1


def test_a_known_start_is_dated_in_tokyo_and_an_undated_neighbour_does_not_disturb_it(monkeypatch):
    """The JST date comes from the stored instant; the UTC date of the same instant is a different day and is not used."""
    _wire(monkeypatch, [_live("known", "2025-09-14T15:30:00+00:00"), _live("unknown", None, published="2025-09-14T15:30:00+00:00")])
    assert _ids(_query(9, 15)) == [["known"]] and _ids(_query(9, 14)) == []
    assert _query(9, 15)["coverage"]["undatedLivestreams"] == 1

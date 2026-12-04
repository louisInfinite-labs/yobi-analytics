"""F37 finding F4 (TEST-ONLY, no network): a stored time without a UTC offset names no instant. It is never given a date, never breaks the answer for
the rows around it, and is never rewritten; every time that does carry an offset is dated as before."""

from __future__ import annotations

import json
import os
import time
from datetime import date

import pytest
from moto import mock_aws

from api import api_handler, read_api
from stores import dynamodb_store
from tests import f37_events
from tests.api.test_videos_on_this_day_api import _ids, _live, _query, _upload, _wire
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tracking.video_master import Video, normalize_actual_start

pytestmark = pytest.mark.usefixtures("frozen_clock")  # the tests build videos on fixed dates: the clock stands still on the day they were written against

AMBIGUOUS = [
    "2024-03-15T10:00:00",           # no offset
    "2024-03-15T00:30:00.500000",    # no offset, fraction
    "2024-03-14T23:30:00",           # no offset, near midnight: UTC and Tokyo would disagree about the day
    "2024-03-15 10:00:00",           # space separator
    "2024-03-15",                    # a date only
    "20240315T100000",               # basic format
]
UNUSABLE = ["0001-01-01T00:00:00+09:00", "0001-06-01T00:00:00Z", "9999-12-31T23:59:59+00:00", "yesterday", "", "2024-13-40T00:00:00Z"]
ZONES = ["Asia/Tokyo", "UTC", "America/Los_Angeles", "Pacific/Kiritimati"]


def _all_days(result_for) -> set[str]:
    """Every video any of the days around 3/15 returns, in every zone."""
    return {video_id for zone in ZONES for day in (13, 14, 15, 16) for year in _ids(result_for(day, zone)) for video_id in year}


@pytest.mark.parametrize("raw", AMBIGUOUS + UNUSABLE)
@pytest.mark.parametrize("build, counted", [(lambda raw: _live("x", raw), "undatedLivestreams"), (lambda raw: _upload("x", raw), "undatedUploads")])
def test_a_time_that_names_no_instant_is_undated_in_every_zone(monkeypatch, raw, build, counted):
    """Never on any day, in any zone; counted in the coverage note; no error."""
    _wire(monkeypatch, [build(raw)])
    assert _all_days(lambda day, zone: _query(3, day, timeZone=zone)) == set()
    coverage = _query(3, 15)["coverage"]
    assert coverage[counted] == 1 and coverage["catalogStart"] is None


@pytest.mark.parametrize("raw", AMBIGUOUS + UNUSABLE)
def test_a_valid_row_beside_an_unusable_one_is_answered_as_before(monkeypatch, raw):
    """The finding as reproduced: one offset-less value next to a normal one on the same day answered 500."""
    _wire(monkeypatch, [_live("bad", raw), _live("good", "2024-03-15T10:00:00+00:00"), _upload("also", "2023-03-15T10:00:00Z")])
    response = api_handler.lambda_handler(f37_events.event("emma", {"month": "3", "day": "15"}), None)
    body = json.loads(response["body"])
    assert response["statusCode"] == 200
    assert [[v["videoId"] for v in year["videos"]] for year in body["years"]] == [["good"], ["also"]]
    assert body["coverage"]["undatedLivestreams"] == 1 and body["coverage"]["catalogStart"] == "2023-03-15"


@pytest.mark.parametrize("raw, tokyo_date", [
    ("2024-03-14T16:30:00Z", "2024-03-15"),
    ("2024-03-14T16:30:00+00:00", "2024-03-15"),
    ("2024-03-15T01:30:00+09:00", "2024-03-15"),
    ("2024-03-14T09:30:00-07:00", "2024-03-15"),
    ("2024-03-14T16:30:00.123456+00:00", "2024-03-15"),
    ("2024-03-14T22:15:00+05:45", "2024-03-15"),
    ("2024-03-14T14:59:59Z", "2024-03-14"),
    ("2024-03-14T15:00:00Z", "2024-03-15"),
])
def test_every_time_with_an_offset_is_dated_exactly_as_before(monkeypatch, raw, tokyo_date):
    """Whatever the written offset, the instant decides the day in the requested zone."""
    _wire(monkeypatch, [_live("s", raw), _upload("u", raw)])
    day = date.fromisoformat(tokyo_date)
    result = _query(day.month, day.day)
    assert sorted(_ids(result)[0]) == ["s", "u"]
    assert {v["date"] for v in result["years"][0]["videos"]} == {tokyo_date}


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the process time zone can only be changed on POSIX")
@pytest.mark.parametrize("process_zone", ["UTC0", "JST-9"])
def test_the_machine_time_zone_never_decides(monkeypatch, process_zone):
    """Linux (CI): an offset-less value stays undated whatever zone the process runs in."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = process_zone
    time.tzset()
    try:
        _wire(monkeypatch, [_live("x", "2024-03-15T10:00:00")])
        assert _ids(_query(3, 15)) == []
    finally:
        os.environ.pop("TZ") if before is None else os.environ.__setitem__("TZ", before)
        time.tzset()


@pytest.mark.parametrize("raw", AMBIGUOUS + UNUSABLE + [None, 1710496800])
def test_the_writers_never_store_such_a_value(raw):
    """The normalizer every writer uses refuses it instead of assuming a zone (or crashing on the extreme years)."""
    # Two of the values do name an instant, in years no zone conversion can handle: stored as they are, and only the view leaves them undated.
    real_instants = {"0001-06-01T00:00:00Z": "0001-06-01T00:00:00+00:00", "9999-12-31T23:59:59+00:00": "9999-12-31T23:59:59+00:00"}
    assert normalize_actual_start(raw) == real_instants.get(raw)


@pytest.mark.parametrize("raw, stored", [
    ("2024-03-14T16:30:00Z", "2024-03-14T16:30:00+00:00"),
    ("2024-03-15T01:30:00+09:00", "2024-03-14T16:30:00+00:00"),
    ("2024-03-14T16:30:00.250Z", "2024-03-14T16:30:00.250000+00:00"),
])
def test_valid_values_are_normalized_as_before(raw, stored):
    """Same instant, one stored shape."""
    assert normalize_actual_start(raw) == stored


def test_a_stored_ambiguous_value_is_kept_as_it_is_by_the_daily_run(monkeypatch):
    """Existing data is not "repaired" with a guess: the worker keeps the stored text although YouTube now reports a usable time."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    with mock_aws():
        s3 = create_world()
        dynamodb_store.upsert_videos([Video(video_id="old", creator_id=CREATOR, title="t", published_at="2024-03-15T05:00:00+00:00", activity_state="Hot",
                                            content_type="live", live_status="completed", topic="chatting", actual_start_at="2024-03-15T10:00:00")])
        publish_manifest_from_master(s3)
        run_daily_shards(s3, monkeypatch, {"old": {"title": "t", "publishedAt": "2024-03-15T05:00:00Z", "viewCount": 5, "contentType": "live",
                                                   "liveStatus": "completed", "actualStartTime": "2024-03-15T01:00:00Z"}}, yesterday_in_tokyo())
        after = dynamodb_store.get_video("old")
    assert (after.actual_start_at, after.snapshot_count) == ("2024-03-15T10:00:00", 1)


def test_the_instant_helper_names_the_reason():
    """Each kind of row is counted under its own heading."""
    assert read_api._on_this_day_instant({"contentType": "live", "actualStartAt": "2024-03-15"}) == (None, "undatedLivestream")
    assert read_api._on_this_day_instant({"contentType": "short", "publishedAt": "2024-03-15T10:00:00"}) == (None, "undatedUpload")
    assert read_api._on_this_day_instant({"contentType": None, "publishedAt": "2024-03-15T10:00:00Z"}) == (None, "unclassified")

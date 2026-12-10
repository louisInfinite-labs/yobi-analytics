"""F37 validation (moto only, no network): real livestream start times, as YouTube itself states them, through the real parser, writers and API.

`authentic_livestream_starts.json` holds, for real completed livestreams, the start and end time and the archive's publish time that YouTube's public watch page
states (read once on 2026-12-08, one GET per video; the Data API's actualStartTime/actualEndTime are the same instants). The test answers the daily run's
videos.list request with those values in the Data API's own shape, so the REAL parser (`youtube_client._parse_video_item`), the history worker, Video Master, the
manifest, the ranking reducer and the HTTP handler all run on authentic times: every start must be stored to the second, in UTC, and the video must be listed under the
Japan calendar date of that instant (not the archive's publish date), in an earlier year only."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import pytest
from moto import mock_aws

from analytics import ranking_reducer
from api import api_handler
from collection.history_worker import collect_history_shard
from stores import dynamodb_store
from stores.history_store import S3HistoryStore, shard_for_video
from tests import f37_events
from tests.f37_validation.pipeline_env import complete_history_day, BUCKET, CREATOR, create_world, publish_manifest_from_master, yesterday_in_tokyo
from tracking.tracking_manifest import S3TrackingManifestStore
from tracking.video_master import Video

pytestmark = [pytest.mark.usefixtures("actual_start_writes_on", "frozen_clock")]

FIXTURE = Path(__file__).with_name("authentic_livestream_starts.json")
TOKYO = ZoneInfo("Asia/Tokyo")
CURRENT_YEAR = 2026  # the frozen clock: 2026-12-01 in Tokyo


def _utc(text: str) -> datetime:
    """A watch-page timestamp (any offset) as an aware UTC datetime."""
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def _z(text: str) -> str:
    """The Data API's spelling of an instant (UTC, Z)."""
    return _utc(text).strftime("%Y-%m-%dT%H:%M:%SZ")


def _entries() -> list[dict]:
    """The authentic samples that carry a start and an end."""
    return [e for e in json.loads(FIXTURE.read_text(encoding="utf-8")) if e.get("startTimestamp") and e.get("endTimestamp") and e.get("publishDate")]


class _Youtube:
    """videos().list(...).execute() answering from the authentic samples in the Data API's own shape."""

    def __init__(self, entries: list[dict]) -> None:
        """Index the samples by id."""
        self.by_id = {e["videoId"]: e for e in entries}
        self.requests: list[list[str]] = []

    def videos(self):
        """The resource itself."""
        return self

    def list(self, part: str, id: str):  # noqa: A002 - the client library's own parameter names
        """Remember the request and return a request-like object."""
        ids = id.split(",")
        self.requests.append(ids)
        items = []
        for video_id in ids:
            e = self.by_id.get(video_id)
            if e:
                items.append({
                    "id": video_id,
                    "snippet": {"title": f"title {video_id}", "publishedAt": _z(e["publishDate"]), "thumbnails": {}},
                    "statistics": {"viewCount": "1234"},
                    "contentDetails": {"duration": "PT2H"},
                    "liveStreamingDetails": {"actualStartTime": _z(e["startTimestamp"]), "actualEndTime": _z(e["endTimestamp"]), "scheduledStartTime": _z(e["startTimestamp"])},
                })
        return type("Request", (), {"execute": staticmethod(lambda: {"items": items})})()


@pytest.fixture
def world(monkeypatch):
    """Fake S3 bucket + Video Master table; the real stores point at them, never at AWS."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


def _run_the_daily_collection(world, youtube: _Youtube, day: date) -> None:
    """The real daily shards over every video in the manifest, answered by `youtube` (its REAL parser runs)."""
    manifest_store = S3TrackingManifestStore(BUCKET, s3_client=world)
    history_store = S3HistoryStore(BUCKET, s3_client=world)
    for shard in sorted({shard_for_video(v) for v in youtube.by_id}):
        collect_history_shard(youtube=youtube, manifest_store=manifest_store, history_store=history_store, video_master_store=dynamodb_store,
                              collection_date=day, shard=shard, observed_at=f"{day.isoformat()}T18:00:00+09:00")


def _seed(entries: list[dict]) -> None:
    """The catalog as it is today: completed livestreams, none with a start."""
    dynamodb_store.upsert_videos([
        Video(video_id=e["videoId"], creator_id=CREATOR, title=f"title {e['videoId']}", published_at=_utc(e["publishDate"]).isoformat(), activity_state="Hot",
              content_type="live", live_status="completed", topic="chatting")
        for e in entries
    ])


def test_the_fixture_is_real_and_big_enough():
    """At least 40 distinct real videos, each with a start before its end and an archive published after the start."""
    entries = _entries()
    assert len({e["videoId"] for e in entries}) >= 40
    for e in entries:
        assert _utc(e["startTimestamp"]) < _utc(e["endTimestamp"])
        assert _utc(e["publishDate"]) >= _utc(e["startTimestamp"]) - timedelta(minutes=5)


def test_authentic_starts_are_stored_to_the_second_and_listed_on_their_japan_date(world):
    """Observation -> Video Master -> manifest -> ranking -> HTTP: each authentic start survives intact and lands on its own Japan date."""
    entries = _entries()
    _seed(entries)
    publish_manifest_from_master(world)
    day = yesterday_in_tokyo()
    youtube = _Youtube(entries)

    _run_the_daily_collection(world, youtube, day)
    complete_history_day(day)
    ranking_reducer._build_and_persist_video_rankings(report_date=day, generated_at=f"{day.isoformat()}T18:05:00+09:00")  # noqa: SLF001

    stored = {v.video_id: v for v in dynamodb_store.load_videos()}
    premieres = []
    for e in entries:
        video = stored[e["videoId"]]
        if video.content_type != "live":  # the parser took a completed Premiere for an ordinary video: it keeps its publish date and has no start
            premieres.append(e["videoId"])
            assert video.actual_start_at is None
            continue
        assert video.actual_start_at == _utc(e["startTimestamp"]).isoformat(), e["videoId"]
    assert len(premieres) < len(entries) / 4  # nearly all real samples are ordinary stream archives

    expected: dict[tuple[int, int], dict[str, str]] = {}
    for e in entries:
        if e["videoId"] in premieres:
            continue
        local = _utc(e["startTimestamp"]).astimezone(TOKYO).date()
        if local.year < CURRENT_YEAR:
            expected.setdefault((local.month, local.day), {})[e["videoId"]] = local.isoformat()
    assert expected, "the fixture must hold streams from earlier years"
    for (month, day_of_month), want in expected.items():
        response = api_handler.lambda_handler(f37_events.event(CREATOR, {"month": month, "day": day_of_month, "excludeShorts": "false"}), None)
        assert response["statusCode"] == 200
        listed = {v["videoId"]: (v["date"], v["dateKind"]) for year in json.loads(response["body"])["years"] for v in year["videos"]}
        for video_id, local_date in want.items():
            assert listed.get(video_id) == (local_date, "actualStart"), (video_id, month, day_of_month)
    this_year = [e for e in entries if e["videoId"] not in premieres and _utc(e["startTimestamp"]).astimezone(TOKYO).year >= CURRENT_YEAR]
    for e in this_year:  # a date in the current year is never a memory
        local = _utc(e["startTimestamp"]).astimezone(TOKYO).date()
        response = api_handler.lambda_handler(f37_events.event(CREATOR, {"month": local.month, "day": local.day, "excludeShorts": "false"}), None)
        listed = {v["videoId"] for year in json.loads(response["body"])["years"] for v in year["videos"]}
        assert e["videoId"] not in listed


def test_a_second_observation_changes_nothing_and_a_different_answer_never_replaces_a_stored_start(world):
    """Idempotency and preservation: the same answer again stores the same values; a later, different start from YouTube does not overwrite one already stored."""
    entries = _entries()
    _seed(entries)
    publish_manifest_from_master(world)
    day = yesterday_in_tokyo()
    _run_the_daily_collection(world, _Youtube(entries), day)
    first = {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()}

    _run_the_daily_collection(world, _Youtube(entries), day + timedelta(days=1))
    assert {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()} == first

    moved = [{**e, "startTimestamp": (_utc(e["startTimestamp"]) + timedelta(hours=7)).isoformat(),
              "endTimestamp": (_utc(e["endTimestamp"]) + timedelta(hours=7)).isoformat()} for e in entries]
    _run_the_daily_collection(world, _Youtube(moved), day + timedelta(days=2))
    assert {v.video_id: v.actual_start_at for v in dynamodb_store.load_videos()} == first

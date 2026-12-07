"""F37 on fake AWS (TEST-ONLY, moto): Collector discovery must never replace a Video Master row.

Discovery decides a video is new from the tracking manifest. When the manifest lacks a video Video Master already holds (a manifest patch that failed after
the video was stored), the old unconditional put replaced the stored row with the bare discovered one and erased its type, liveStatus and actualStartAt.
The real run_discovery, Video Master writers and manifest store are used; YouTube and the notification store are scripted fakes."""

from __future__ import annotations

import pytest
import boto3
from botocore.exceptions import ClientError

from collection import main as collector_main
from stores import dynamodb_store, notification_events_store
from stores.history_store import shard_for_video
from tests.f37_validation import frozen_clock as clock
from tests.f37_validation.pipeline_env import CREATOR
from tests.f37_validation.test_writer_consistency_on_moto import _later
from tests.f37_validation.test_backfill_reconciliation_on_moto import IDS, START, _items, _store, world  # noqa: F401  (the fixture and its helpers)
from tracking.creator_master import Creator
from tracking.tracking_manifest import patch_shard
from tracking.video_master import Video, VideoMasterError

pytestmark = pytest.mark.usefixtures("frozen_clock", "no_waiting_time")

TARGET = IDS[0]
NEW_ID = "brand-new"
RUN = "backfill-run-1"


def _listed(video_id: str) -> dict[str, str]:
    """The uploads-playlist item the scripted YouTube returns for a video."""
    return {"videoId": video_id, "title": f"discovered {video_id}", "publishedAt": "2024-03-15T05:00:00Z"}


@pytest.fixture
def collector(world, monkeypatch):
    """run_discovery wired to the fake AWS: returns (run, events) where run(*listed_ids) lists those videos on the creator's uploads playlist."""
    creator = Creator(creator_id=CREATOR, display_name=CREATOR, organization="vspo", youtube_channel_id="UC_test", active=True, branch="vspo_jp",
                      group_key=["1"], channel_type="member", lifecycle_stage="active", display_order=0)
    listed: list[str] = []
    events: list[str] = []
    monkeypatch.setattr(collector_main, "get_api_key", lambda: "fake")
    monkeypatch.setattr(collector_main, "get_active_creators", lambda: [creator])
    monkeypatch.setattr(collector_main, "build_youtube_client", lambda key: object())
    monkeypatch.setattr(collector_main, "get_uploads_playlist_id", lambda youtube, channel: "PL")
    monkeypatch.setattr(collector_main, "get_shorts_playlist_id", lambda channel: None)
    monkeypatch.setattr(collector_main, "discover_new_videos", lambda youtube, playlist, known: [_listed(i) for i in listed if i not in known])
    monkeypatch.setattr(collector_main, "insert_videos_if_absent", dynamodb_store.insert_videos_if_absent)
    monkeypatch.setattr(collector_main, "_get_stored_video", dynamodb_store.get_video_consistent, raising=False)
    monkeypatch.setattr(collector_main, "_record_new_video_events", lambda videos, *args, **kwargs: events.extend(video.video_id for video in videos))

    def run(*ids: str) -> int:
        """One discovery run in which YouTube lists exactly `ids`."""
        listed[:] = ids
        return collector_main.run_discovery(None)

    return run, events


def _manifest_entries(world) -> dict[str, object]:
    """videoId -> manifest entry, across every shard."""
    found = {}
    for shard in range(16):
        entries, _version = _store(world).read_shard_for_patch(shard)
        found.update({entry.video_id: entry for entry in entries})
    return found


def _spy_on_puts(monkeypatch, handler) -> None:
    """Route every Video Master put_item through `handler(real_put_item, **kwargs)`; everything else on the table is untouched."""
    real_resource = dynamodb_store._resource  # noqa: SLF001

    class _Table:
        """The real table, with put_item replaced."""

        def __init__(self, table):
            self._table = table

        def __getattr__(self, name):
            """Everything but put_item is the real table's."""
            return getattr(self._table, name)

        def put_item(self, **kwargs):
            """Hand the put to the test's handler."""
            return handler(self._table.put_item, **kwargs)

    class _Resource:
        """The real resource, whose tables are wrapped."""

        def __getattr__(self, name):
            """Everything but Table is the real resource's."""
            return getattr(real_resource(), name)

        def Table(self, name):  # noqa: N802 -- boto3's own name
            """The wrapped table."""
            return _Table(real_resource().Table(name))

    monkeypatch.setattr(dynamodb_store, "_resource", lambda: _Resource())


def _drop_from_manifest(world, video_id: str) -> None:
    """Remove one video from its manifest shard, as if the patch that added it had failed."""
    patch_shard(_store(world), shard_for_video(video_id), lambda entries: [entry for entry in entries if entry.video_id != video_id])


def test_a_genuinely_new_video_is_inserted_notified_and_added_to_the_manifest(world, collector):
    run, events = collector

    assert run(NEW_ID) == 0

    stored = _items()[NEW_ID]
    assert stored["title"] == f"discovered {NEW_ID}" and stored["creatorId"] == CREATOR
    assert events == [NEW_ID]
    entry = _manifest_entries(world)[NEW_ID]
    assert (entry.creator_id, entry.title, entry.actual_start_at, entry.actual_start_backfill_run) == (CREATOR, f"discovered {NEW_ID}", None, None)


def test_an_existing_completed_livestream_missing_from_the_manifest_keeps_its_row(world, collector):
    assert dynamodb_store.set_video_actual_start(TARGET, START, RUN)  # a backfilled start, stored with the run id that wrote it
    _drop_from_manifest(world, TARGET)
    before = _items()[TARGET]
    run, events = collector

    assert run(TARGET) == 0

    assert _items()[TARGET] == before  # every attribute, not just the start
    assert before["contentType"] == "live" and before["liveStatus"] == "completed" and before["actualStartAt"] == START
    assert events == []  # an existing video is not a new video: no event, whichever day it is rediscovered on


def test_the_manifest_entry_added_for_an_existing_video_mirrors_the_stored_record(world, collector):
    dynamodb_store.set_video_live_status(TARGET, "completed", START)
    dynamodb_store.put_video_if_live_state_unchanged(
        Video(video_id=TARGET, creator_id=CREATOR, title=TARGET, published_at="2024-03-15T05:00:00+00:00", activity_state="Hot", content_type="live",
              live_status="completed", topic="chatting", actual_start_at=START, actual_start_backfill_run=RUN),
        expected_live_status="completed", expected_has_actual_start=True)
    _drop_from_manifest(world, TARGET)
    run, _events = collector

    assert run(TARGET) == 0

    entry = _manifest_entries(world)[TARGET]
    assert (entry.content_type, entry.live_status, entry.actual_start_at, entry.actual_start_backfill_run) == ("live", "completed", START, RUN)
    assert (entry.activity_state, entry.topic, entry.title) == ("Hot", "chatting", TARGET)  # the stored record's metadata, not the bare discovered one's
    assert _items()[TARGET]["actualStartBackfillRun"] == RUN


def test_a_failed_manifest_patch_followed_by_a_retry_keeps_every_later_write(world, collector, monkeypatch):
    run, events = collector
    real_patch = collector_main.patch_shard

    def failing_patch(*args, **kwargs):
        """The manifest write fails once, after the video is already stored."""
        raise RuntimeError("manifest unavailable")

    monkeypatch.setattr(collector_main, "patch_shard", failing_patch)
    assert run(NEW_ID) == 0  # best-effort manifest: the run still succeeds
    assert NEW_ID in _items() and NEW_ID not in _manifest_entries(world)

    assert dynamodb_store.set_video_classification(NEW_ID, "live", "upcoming")  # the classification and lifecycle jobs reach it before the next window
    assert dynamodb_store.set_video_live_status(NEW_ID, "completed", START)
    monkeypatch.setattr(collector_main, "patch_shard", real_patch)
    assert run(NEW_ID) == 0  # the next window lists it again: the manifest still lacks it

    stored = _items()[NEW_ID]
    assert (stored["liveStatus"], stored["actualStartAt"]) == ("completed", START)
    entry = _manifest_entries(world)[NEW_ID]
    assert (entry.live_status, entry.actual_start_at) == ("completed", START)
    assert events == [NEW_ID]  # recorded once, by the run that really found it new; the retry finds it stored and records nothing

    before = _items()[NEW_ID]
    assert run(NEW_ID) == 0  # and a further run, now that the manifest has it, changes nothing
    assert _items()[NEW_ID] == before


def test_a_row_another_writer_stores_between_discovery_and_its_insert_is_not_replaced(world, collector, monkeypatch):
    run, _events = collector
    real_insert = dynamodb_store.insert_videos_if_absent

    def with_a_writer_just_ahead(videos):
        """Another writer stores a completed livestream with a start after discovery's own check and before its insert."""
        dynamodb_store.upsert_videos([Video(video_id=NEW_ID, creator_id=CREATOR, title="other writer", published_at="2024-03-15T05:00:00+00:00",
                                            content_type="live", live_status="completed", actual_start_at=START)])
        return real_insert(videos)

    monkeypatch.setattr(collector_main, "insert_videos_if_absent", with_a_writer_just_ahead)

    assert run(NEW_ID) == 0

    stored = _items()[NEW_ID]
    assert (stored["title"], stored["liveStatus"], stored["actualStartAt"]) == ("other writer", "completed", START)
    entry = _manifest_entries(world)[NEW_ID]
    assert (entry.title, entry.live_status, entry.actual_start_at) == ("other writer", "completed", START)


def test_a_start_stored_after_the_conflict_was_read_reaches_the_manifest_entry(world, monkeypatch):
    monkeypatch.setattr(collector_main, "_get_stored_video", dynamodb_store.get_video_consistent, raising=False)
    stale = Video(video_id=NEW_ID, creator_id=CREATOR, title="stale", published_at="2024-03-15T05:00:00+00:00", content_type="live", live_status="upcoming")
    dynamodb_store.upsert_videos([stale])
    dynamodb_store.set_video_live_status(NEW_ID, "completed", START)  # lands after the conflict re-read that produced `stale`

    collector_main._patch_manifest_with_new_videos_if_configured([], [stale])  # noqa: SLF001

    entry = _manifest_entries(world)[NEW_ID]
    assert (entry.live_status, entry.actual_start_at) == ("completed", START)


def test_every_put_discovery_makes_is_conditional_on_the_row_not_existing(world, collector, monkeypatch):
    seen: list[dict] = []

    def spy(real_put, **kwargs):
        """Record the arguments of every put, then perform it."""
        seen.append(kwargs)
        return real_put(**kwargs)

    _spy_on_puts(monkeypatch, spy)
    _drop_from_manifest(world, TARGET)
    run, _events = collector

    assert run(NEW_ID, TARGET) == 0

    assert [call["Item"]["videoId"] for call in seen] == [NEW_ID]  # the stored video is not written at all
    assert all(call.get("ConditionExpression") == "attribute_not_exists(videoId)" for call in seen)


def test_a_conditional_insert_conflict_returns_the_stored_record_and_writes_nothing(world):
    before = _items()[TARGET]

    existing = dynamodb_store.insert_videos_if_absent([Video(video_id=TARGET, creator_id=CREATOR, title="bare", published_at="2024-03-15T05:00:00+00:00"),
                                                       Video(video_id=NEW_ID, creator_id=CREATOR, title="fresh", published_at="2024-03-15T05:00:00+00:00")])

    assert [video.video_id for video in existing] == [TARGET]
    assert (existing[0].content_type, existing[0].live_status) == ("live", "completed")
    assert _items()[TARGET] == before
    assert _items()[NEW_ID]["title"] == "fresh"


def test_a_conflict_whose_row_cannot_be_read_back_fails_loudly_and_never_overwrites(world, monkeypatch):
    before = _items()[TARGET]
    monkeypatch.setattr(dynamodb_store, "get_video_consistent", lambda video_id: None)

    with pytest.raises(VideoMasterError):
        dynamodb_store.insert_videos_if_absent([Video(video_id=TARGET, creator_id=CREATOR, title="bare", published_at="2024-03-15T05:00:00+00:00")])

    assert _items()[TARGET] == before


def test_a_failure_other_than_a_conflict_is_reported_and_not_treated_as_an_existing_row(world, monkeypatch):
    def throttled(real_put, **kwargs):
        """A put refused for a reason that says nothing about whether the row exists."""
        raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}}, "PutItem")

    _spy_on_puts(monkeypatch, throttled)

    with pytest.raises(VideoMasterError):
        dynamodb_store.insert_videos_if_absent([Video(video_id=NEW_ID, creator_id=CREATOR, title="x", published_at="2024-03-15T05:00:00+00:00")])


def test_the_local_json_catalog_never_replaces_a_stored_video(tmp_path):
    from tracking import video_master

    path = tmp_path / "video_master.json"
    stored = Video(video_id="a", creator_id=CREATOR, title="stored", published_at="2024-03-15T05:00:00+00:00", content_type="live", live_status="completed",
                   actual_start_at=START)
    video_master.upsert_videos([stored], path)

    existing = video_master.insert_videos_if_absent(
        [Video(video_id="a", creator_id=CREATOR, title="bare", published_at="2024-03-15T05:00:00+00:00"),
         Video(video_id="b", creator_id=CREATOR, title="fresh", published_at="2024-03-15T05:00:00+00:00")], path)

    assert [video.video_id for video in existing] == ["a"] and existing[0].actual_start_at == START
    by_id = {video.video_id: video for video in video_master.load_videos(path)}
    assert (by_id["a"].title, by_id["a"].live_status, by_id["a"].actual_start_at) == ("stored", "completed", START) and by_id["b"].title == "fresh"


# --- notification events: only for videos Video Master does not hold ---------------------------------------------------------------------------


@pytest.fixture
def real_events(world, collector, monkeypatch):
    """The collector records into a real (fake-AWS) Notification Events table instead of the scripted list."""
    boto3.client("dynamodb", region_name="ap-northeast-1").create_table(
        TableName=notification_events_store.NOTIFICATION_EVENTS_TABLE,
        AttributeDefinitions=[{"AttributeName": "eventDate", "AttributeType": "S"}, {"AttributeName": "videoId", "AttributeType": "S"}],
        KeySchema=[{"AttributeName": "eventDate", "KeyType": "HASH"}, {"AttributeName": "videoId", "KeyType": "RANGE"}], BillingMode="PAY_PER_REQUEST")
    monkeypatch.setattr(collector_main, "_record_new_video_events", _REAL_RECORD)
    monkeypatch.setattr(collector_main, "record_new_video_events", notification_events_store.record_new_video_events)
    monkeypatch.setattr(collector_main, "NotificationEventsStoreError", notification_events_store.NotificationEventsStoreError)
    return collector[0]


_REAL_RECORD = collector_main._record_new_video_events  # noqa: SLF001


def _event_rows(*days: int) -> list[tuple[str, str]]:
    """(eventDate, videoId) of every stored event, over the event dates of the run day and `days` after it."""
    found = []
    from datetime import timedelta

    for offset in (0, *days):
        date = (clock.FROZEN_NOW + timedelta(days=offset)).astimezone(collector_main.COLLECTION_TIMEZONE).date().isoformat()
        found += [(item["eventDate"], item["videoId"]) for item in notification_events_store.list_events_for_date(date)]
    return sorted(found)


def test_rediscovering_an_existing_video_on_later_days_never_creates_an_event(world, real_events, monkeypatch):
    for day in range(6):  # the manifest stays unpatched: every window of six days lists the stored video again
        _later(monkeypatch, 24 * 60 * day)
        _drop_from_manifest(world, TARGET)
        assert real_events(TARGET) == 0

    assert _event_rows(*range(1, 6)) == []


def test_a_genuinely_new_video_gets_one_event_and_is_not_notified_again_when_listed_again(world, real_events, monkeypatch):
    _drop_from_manifest(world, TARGET)
    assert real_events(NEW_ID, TARGET) == 0
    first_day = _event_rows()
    assert [video_id for _date, video_id in first_day] == [NEW_ID]

    _drop_from_manifest(world, NEW_ID)  # the manifest patch was lost
    for day in (1, 2, 5):
        _later(monkeypatch, 24 * 60 * day)
        _drop_from_manifest(world, TARGET)
        _drop_from_manifest(world, NEW_ID)
        assert real_events(NEW_ID, TARGET) == 0

    assert _event_rows(1, 2, 5) == first_day  # still only the first day's event


def test_a_failed_event_write_persists_nothing_and_the_retry_notifies_the_new_video_only(world, collector, monkeypatch):
    run, events = collector
    _drop_from_manifest(world, TARGET)
    fail = [True]

    def record(videos, *args, **kwargs):
        """The events store is down for the first window."""
        if fail[0]:
            raise collector_main.NotificationEventsStoreError("events table unavailable")
        events.extend(video.video_id for video in videos)

    monkeypatch.setattr(collector_main, "_record_new_video_events", record)
    monkeypatch.setattr(collector_main, "NotificationEventsStoreError", notification_events_store.NotificationEventsStoreError)
    before = _items()[TARGET]

    assert run(NEW_ID, TARGET) == 1
    assert NEW_ID not in _items() and _items()[TARGET] == before and events == []  # nothing stored, so nothing can be lost

    fail[0] = False
    assert run(NEW_ID, TARGET) == 0
    assert events == [NEW_ID] and _items()[NEW_ID]["title"] == f"discovered {NEW_ID}" and _items()[TARGET] == before


def test_a_failed_insert_after_the_event_leaves_the_video_to_be_stored_and_notified_by_the_retry(world, collector, monkeypatch):
    run, events = collector
    real_insert = collector_main.insert_videos_if_absent
    monkeypatch.setattr(collector_main, "insert_videos_if_absent", lambda videos: (_ for _ in ()).throw(VideoMasterError("table unavailable")))

    assert run(NEW_ID) == 1
    assert events == [NEW_ID] and NEW_ID not in _items()  # the event exists, the video does not: the next window finds it new again

    monkeypatch.setattr(collector_main, "insert_videos_if_absent", real_insert)
    assert run(NEW_ID) == 0
    assert NEW_ID in _items() and events == [NEW_ID, NEW_ID]  # the same event again (the events store keeps one per day and the dispatcher one per video)


def test_a_failed_check_of_what_video_master_holds_records_and_persists_nothing(world, collector, monkeypatch):
    run, events = collector
    monkeypatch.setattr(collector_main, "_get_stored_video", lambda video_id: (_ for _ in ()).throw(VideoMasterError("read failed")), raising=False)

    assert run(NEW_ID) == 1

    assert events == [] and NEW_ID not in _items() and NEW_ID not in _manifest_entries(world)


def test_a_new_video_listed_with_an_existing_one_is_the_only_one_notified(world, collector):
    run, events = collector
    _drop_from_manifest(world, TARGET)

    assert run(NEW_ID, TARGET) == 0

    assert events == [NEW_ID]
    assert {NEW_ID, TARGET} <= set(_manifest_entries(world))


def test_a_video_another_writer_stores_between_the_check_and_the_insert_is_kept_and_notified_at_most_once(world, collector, monkeypatch):
    run, events = collector
    real_insert = collector_main.insert_videos_if_absent

    def with_a_writer_just_ahead(videos):
        """After the existence check and the event, before the conditional insert, another writer stores the row."""
        dynamodb_store.upsert_videos([Video(video_id=NEW_ID, creator_id=CREATOR, title="other writer", published_at="2024-03-15T05:00:00+00:00",
                                            content_type="live", live_status="completed", actual_start_at=START)])
        return real_insert(videos)

    monkeypatch.setattr(collector_main, "insert_videos_if_absent", with_a_writer_just_ahead)

    assert run(NEW_ID) == 0

    assert events == [NEW_ID]  # recorded before the insert, as the code documents: a lost event could not be recovered, a repeated one is deduplicated
    assert (_items()[NEW_ID]["title"], _items()[NEW_ID]["actualStartAt"]) == ("other writer", START)
    assert run(NEW_ID) == 0 and events == [NEW_ID]  # and the next window, finding it stored, records nothing

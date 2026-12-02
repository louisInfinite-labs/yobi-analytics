"""F37 data integrity (moto only): the actualStartAt / liveStatus overwrite race between the history worker and the other Video Master writers.

collect_history_shard reads each video's Video Master row (get_video) while it builds the scheduler updates and writes the whole updated items back
afterwards. The completion lifecycle writes liveStatus + actualStartAt with a targeted UpdateItem; the start backfill writes actualStartAt alone. When one
of them lands BETWEEN the worker's read and its write, an unconditional put silently erases it.

The fix under test: a livestream whose status/start can still be written goes through the store's conditional put (put_video_if_live_state_unchanged). A
rejected put re-reads the item and rebuilds the update on top of what the other writer stored. These tests force each interleaving deterministically.
"""

from __future__ import annotations

import pytest
from moto import mock_aws

from stores import dynamodb_store
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tracking.video_master import Video

pytestmark = [pytest.mark.usefixtures("actual_start_writes_on", "frozen_clock")]  # these test what the writers store with the F37 switch on

START = "2026-11-24T10:00:00+00:00"


@pytest.fixture
def world(monkeypatch):
    """Fake S3 + Video Master."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


class _LegacyMaster:
    """A store with only the two original methods (what every pre-F37 test double implements). `between` runs once, right after the worker read `video_id`
    and before it writes anything: the moment another writer can slip in."""

    def __init__(self, video_id: str, between):
        self._video_id, self._between, self._fired = video_id, between, False
        self.upsert_calls: list[list[str]] = []

    def get_video(self, video_id):
        video = dynamodb_store.get_video(video_id)
        if video_id == self._video_id and not self._fired:
            self._fired = True
            self._between()
        return video

    def get_videos(self, ids):
        return dynamodb_store.get_videos(ids)

    def upsert_videos(self, videos):
        self.upsert_calls.append([video.video_id for video in videos])
        dynamodb_store.upsert_videos(videos)


class _GuardedMaster(_LegacyMaster):
    """The real store's full surface. `on_put(attempt)` runs just before each conditional put (attempt counts from 1): further writers can land there."""

    def __init__(self, video_id: str, between, on_put=None):
        super().__init__(video_id, between)
        self._on_put, self.guarded_puts, self.rereads = on_put, 0, 0

    def put_video_if_live_state_unchanged(self, video, *, expected_live_status, expected_has_actual_start):
        self.guarded_puts += 1
        if self._on_put:
            self._on_put(self.guarded_puts)
        return dynamodb_store.put_video_if_live_state_unchanged(video, expected_live_status=expected_live_status, expected_has_actual_start=expected_has_actual_start)

    def get_video_consistent(self, video_id):
        self.rereads += 1
        return dynamodb_store.get_video_consistent(video_id)


def _stream(video_id="ls-race", live_status="live", **extra) -> Video:
    return Video(video_id=video_id, creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot",
                 content_type="live", live_status=live_status, topic="chatting", **extra)


def _observe(world, monkeypatch, master, *, live_status="live", start=None, video_id="ls-race", content_type="live"):
    """One daily observation. No actualStartTime unless `start` is given (the stream had not started when YouTube was asked)."""
    observation = {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": content_type, "liveStatus": live_status}
    if start:
        observation["actualStartTime"] = start
    run_daily_shards(world, monkeypatch, {video_id: observation}, yesterday_in_tokyo(), video_master_store=master)


def _lifecycle_completes(video_id="ls-race"):
    return lambda: dynamodb_store.set_video_live_status(video_id, "completed", START)


def test_a_lifecycle_completion_landing_inside_the_read_to_write_window_is_kept(world, monkeypatch):
    """The worst case that used to lose both the start and the status: the observation predates the start AND the completion lands in the window.
    The put is rejected, the item re-read, and the update rebuilt on top of the lifecycle's status and start."""
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", _lifecycle_completes())

    _observe(world, monkeypatch, master)

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("completed", START)
    assert after.snapshot_count == 1 and after.last_checked_at is not None  # ...and the scheduler update itself was still applied
    assert (master.guarded_puts, master.rereads, master.upsert_calls) == (2, 1, [])  # one rejection, one re-read, then it landed


def test_the_manifest_mirrors_what_was_really_written_not_the_stale_observation(world, monkeypatch):
    """The post-write manifest patch carries the merged status and start, so the ranking pipeline never reads the pre-race values."""
    from stores.history_store import shard_for_video
    from tracking.tracking_manifest import S3TrackingManifestStore

    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    _observe(world, monkeypatch, _GuardedMaster("ls-race", _lifecycle_completes()))

    entry = {e.video_id: e for e in S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard_for_video("ls-race"))}["ls-race"]
    assert (entry.live_status, entry.actual_start_at) == ("completed", START)


def test_a_store_without_the_conditional_put_keeps_the_old_behaviour(world, monkeypatch):
    """Compatibility: a double implementing only get_video/upsert_videos is written with the plain batch exactly as before (and so can still lose the race)."""
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _LegacyMaster("ls-race", _lifecycle_completes())

    _observe(world, monkeypatch, master)

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("live", None)
    assert master.upsert_calls == [["ls-race"]]


def test_without_the_interleaving_it_is_one_put_with_no_re_read(world, monkeypatch):
    """Control / cost: the normal order costs the one write it always did and no extra read."""
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: None)

    _observe(world, monkeypatch, master)
    assert dynamodb_store.set_video_live_status("ls-race", "completed", START)

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("completed", START)
    assert (master.guarded_puts, master.rereads) == (1, 0)


def test_a_start_already_in_the_workers_read_is_carried_forward(world, monkeypatch):
    """A start stored BEFORE the read is part of the baseline and survives; it is not a collision case."""
    dynamodb_store.upsert_videos([_stream(actual_start_at=START)])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: None)
    _observe(world, monkeypatch, master)
    assert dynamodb_store.get_video("ls-race").actual_start_at == START
    assert (master.guarded_puts, master.rereads) == (1, 0)


def test_the_observed_start_is_filled_in_when_the_other_writer_stored_only_a_status(world, monkeypatch):
    """The lifecycle can complete a stream without a start (Holodex had none); YouTube's own observation still supplies it."""
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: dynamodb_store.set_video_live_status("ls-race", "completed"))

    _observe(world, monkeypatch, master, start="2026-11-24T10:00:00Z")

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("completed", START)


def test_a_start_stored_by_the_other_writer_is_never_replaced_by_the_observed_one(world, monkeypatch):
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", _lifecycle_completes())  # stores START

    _observe(world, monkeypatch, master, start="2026-11-24T10:05:00Z")

    assert dynamodb_store.get_video("ls-race").actual_start_at == START


def test_the_start_backfill_landing_in_the_window_is_kept(world, monkeypatch):
    """The operator backfill (set_video_actual_start) writes only the start: the status is unchanged, the put must still be rejected and merged."""
    dynamodb_store.upsert_videos([_stream(live_status="completed")])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: dynamodb_store.set_video_actual_start("ls-race", START, "run-1"))

    _observe(world, monkeypatch, master, live_status="completed")

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("completed", START)
    assert after.actual_start_backfill_run == "run-1"  # the merged put keeps the proof of who wrote it


def test_a_second_collision_inside_the_retry_is_also_handled(world, monkeypatch):
    """Two writers in a row: the first put and the first re-put are both rejected; the third attempt lands with both values."""
    dynamodb_store.upsert_videos([_stream(live_status="upcoming")])
    publish_manifest_from_master(world)

    def _more_writers(attempt):
        if attempt == 1:
            dynamodb_store.set_video_live_status("ls-race", "live")
        if attempt == 2:
            dynamodb_store.set_video_live_status("ls-race", "completed", START)

    master = _GuardedMaster("ls-race", lambda: None, on_put=_more_writers)
    _observe(world, monkeypatch, master, live_status="upcoming")

    after = dynamodb_store.get_video("ls-race")
    assert (after.live_status, after.actual_start_at) == ("completed", START)
    assert (master.guarded_puts, master.rereads) == (3, 2)


def test_collisions_that_never_settle_leave_the_item_alone_for_the_next_observation(world, monkeypatch, capsys):
    """Bounded: after 3 rejected attempts the item is NOT overwritten; last_checked_at stays old so the next observation applies it again."""
    dynamodb_store.upsert_videos([_stream(live_status="upcoming")])
    publish_manifest_from_master(world)
    statuses = iter(["live", "upcoming", "live", "upcoming"])
    master = _GuardedMaster("ls-race", lambda: None, on_put=lambda attempt: dynamodb_store.set_video_live_status("ls-race", next(statuses)))

    _observe(world, monkeypatch, master, live_status="upcoming")

    after = dynamodb_store.get_video("ls-race")
    assert after.last_checked_at is None and after.snapshot_count == 0     # untouched: not applied, not clobbered
    assert (master.guarded_puts, master.rereads) == (3, 3)
    assert "kept changing" in capsys.readouterr().out
    # ...and the very next day's observation applies it normally.
    _observe(world, monkeypatch, _GuardedMaster("ls-race", lambda: None), live_status="live")
    assert dynamodb_store.get_video("ls-race").snapshot_count == 1


def test_an_item_deleted_in_the_window_is_not_resurrected(world, monkeypatch):
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: dynamodb_store.get_video("ls-race") and dynamodb_store._resource().Table(dynamodb_store.VIDEO_MASTER_TABLE).delete_item(Key={"videoId": "ls-race"}))

    _observe(world, monkeypatch, master)

    assert dynamodb_store.get_video("ls-race") is None


def test_a_finished_and_started_stream_and_every_non_stream_keep_the_single_batched_put(world, monkeypatch):
    """Nothing can write a completed+started stream any more, and uploads never have a livestream writer: both stay on the ordinary batch (no extra
    request, no extra read)."""
    dynamodb_store.upsert_videos([_stream(live_status="completed", actual_start_at=START)])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", lambda: None)
    _observe(world, monkeypatch, master, live_status="completed")
    assert (master.guarded_puts, master.upsert_calls) == (0, [["ls-race"]])

    upload = Video(video_id="up-1", creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="upload", topic="chatting")
    dynamodb_store.upsert_videos([upload])
    publish_manifest_from_master(world)
    master = _GuardedMaster("up-1", lambda: None)
    _observe(world, monkeypatch, master, video_id="up-1", content_type="upload", live_status=None)
    assert (master.guarded_puts, master.upsert_calls) == (0, [["up-1"]])


def test_a_batch_mixes_the_two_write_paths_without_losing_either(world, monkeypatch):
    """One shard run holding an in-progress stream and an upload: the upload goes in the batch, the stream through the guard, both land."""
    upload = Video(video_id="up-2", creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="upload", topic="chatting")
    dynamodb_store.upsert_videos([_stream(), upload])
    publish_manifest_from_master(world)
    master = _GuardedMaster("ls-race", _lifecycle_completes())
    observations = {
        "ls-race": {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "live"},
        "up-2": {"title": "t", "publishedAt": "2026-11-24T09:00:00Z", "viewCount": 9, "contentType": "upload", "liveStatus": None},
    }
    run_daily_shards(world, monkeypatch, observations, yesterday_in_tokyo(), video_master_store=master)

    assert (dynamodb_store.get_video("ls-race").live_status, dynamodb_store.get_video("ls-race").actual_start_at) == ("completed", START)
    assert dynamodb_store.get_video("up-2").snapshot_count == 1

"""F37 data integrity (moto only): the shard_exists RETRY no longer loses an observed actualStartAt, and what is left of the old loss window still heals.

History rows carry no start, so a retry (Lambda interrupted after the day's rows were written, before the Video Master write) used to re-derive an empty
start map and could only recover it from the video's next due observation (daily for a recent/Hot/in-progress video, up to the 15-day Cold rotation).
Now the fresh run saves each newly observed start on the shard's manifest entry BEFORE writing the rows, and the retry reads it back: same-day recovery with no second
YouTube call. The remaining fallbacks (a store without the conditional put, a failed best-effort manifest write) still heal through the next observation, as before.

Cadence under test (tracking.tracking_schedule): a video younger than 7 days or in the Hot state is observed every day; an in-progress stream (manifest
liveStatus live/upcoming) is always observed; Unknown every 2 days, Warm every 3, Cold every 15 (a fixed per-video rotation slot)."""

from __future__ import annotations

from datetime import date, timedelta

import pytest
from moto import mock_aws

import collection.history_worker as history_worker_module
from stores import dynamodb_store
from stores.history_store import shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, CREATOR, create_world, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tests.f37_validation.test_actual_start_race import START, _LegacyMaster, _stream
from tracking.tracking_manifest import S3TrackingManifestStore
from tracking.video_master import Video

pytestmark = [pytest.mark.usefixtures("actual_start_writes_on", "frozen_clock")]  # these test what the writers store with the F37 switch on

OBSERVED = {"title": "t", "viewCount": 5, "contentType": "live", "liveStatus": "completed", "actualStartTime": "2026-11-24T10:00:00Z"}


@pytest.fixture
def world(monkeypatch):
    """Fake S3 + Video Master."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", BUCKET)
    with mock_aws():
        yield create_world()


def _youtube_reports_the_finished_stream(video_id: str, published: str) -> dict:
    """What videos.list says about a finished stream, on every day it is asked."""
    return {video_id: {**OBSERVED, "publishedAt": published}}


class _DiesOnWrite:
    """The real store (conditional put included) whose Video Master write-back dies: a Lambda timeout after the history rows were written."""
    get_video = staticmethod(dynamodb_store.get_video)
    get_videos = staticmethod(dynamodb_store.get_videos)

    @staticmethod
    def upsert_videos(videos):
        raise RuntimeError("lambda timed out")

    @staticmethod
    def put_video_if_live_state_unchanged(video, **kwargs):
        raise RuntimeError("lambda timed out")


def _entry(world, video_id):
    return {e.video_id: e for e in S3TrackingManifestStore(BUCKET, s3_client=world).read_shard(shard_for_video(video_id))}[video_id]


def _retry_video(video_id="ls-retry") -> Video:
    return Video(video_id=video_id, creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="live", live_status="live", topic="chatting")


def _first_run_dies_then_retry(world, monkeypatch, video: Video, day: date) -> list[list[str]]:
    """Run the shard once with a Video Master write that dies, then retry it. Returns the YouTube requests of BOTH runs."""
    observation = _youtube_reports_the_finished_stream(video.video_id, video.published_at)
    calls: list[list[str]] = []
    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, observation, day, video_master_store=_DiesOnWrite, youtube_calls=calls)
    run_daily_shards(world, monkeypatch, observation, day, youtube_calls=calls)
    return calls


def test_a_start_observed_before_a_failed_write_is_restored_by_the_retry_itself(world, monkeypatch):
    """The retry gap, closed: same day, no waiting for the next observation, and no second YouTube request."""
    video = _retry_video()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)

    calls = _first_run_dies_then_retry(world, monkeypatch, video, yesterday_in_tokyo())

    restored = dynamodb_store.get_video("ls-retry")
    assert (restored.live_status, restored.actual_start_at) == ("completed", "2026-11-24T10:00:00+00:00")
    assert calls == [["ls-retry"]]  # the first run asked YouTube once; the retry read the rows and the manifest back, asking nothing


def test_the_start_is_on_the_manifest_before_the_video_master_write_is_attempted(world, monkeypatch):
    """Why the retry can recover it: the durable copy exists even though the whole write-back died."""
    video = _retry_video()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)

    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, _youtube_reports_the_finished_stream("ls-retry", video.published_at), yesterday_in_tokyo(), video_master_store=_DiesOnWrite)

    assert _entry(world, "ls-retry").actual_start_at == "2026-11-24T10:00:00+00:00"
    assert dynamodb_store.get_video("ls-retry").actual_start_at is None  # Video Master was never written


def test_a_retry_never_overrides_a_start_video_master_already_has(world, monkeypatch):
    """First write wins: the manifest's copy only fills a missing start."""
    video = Video(**{**_retry_video().__dict__, "actual_start_at": "2026-11-24T09:30:00+00:00"})
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)

    _first_run_dies_then_retry(world, monkeypatch, video, yesterday_in_tokyo())

    assert dynamodb_store.get_video("ls-retry").actual_start_at == "2026-11-24T09:30:00+00:00"


def test_failing_to_save_the_start_on_the_manifest_never_blocks_the_history_write(world, monkeypatch, capsys):
    """Best effort: if the manifest patch fails, the rows are still written and the run behaves exactly as before this change."""
    video = _retry_video()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    real_patch = history_worker_module.patch_shard
    calls: list[int] = []

    def _first_patch_fails(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:  # the best-effort write ahead of the history rows; the usual post-write patch (2nd call) still works
            raise RuntimeError("manifest unavailable")
        return real_patch(*args, **kwargs)

    monkeypatch.setattr(history_worker_module, "patch_shard", _first_patch_fails)
    day = yesterday_in_tokyo()
    observation = _youtube_reports_the_finished_stream("ls-retry", video.published_at)
    run_daily_shards(world, monkeypatch, observation, day)  # no exception: the normal run still writes everything
    assert dynamodb_store.get_video("ls-retry").actual_start_at == "2026-11-24T10:00:00+00:00"
    assert "could not save 1 observed livestream start" in capsys.readouterr().out


def test_with_the_manifest_write_failing_the_retry_falls_back_to_the_next_observation(world, monkeypatch):
    """The residual window, now two failures wide (manifest write AND Video Master write in the same run): the start is lost for the retry and
    comes back with the video's next due observation, exactly as before."""
    video = _retry_video()
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    real_patch = history_worker_module.patch_shard
    monkeypatch.setattr(history_worker_module, "patch_shard", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("manifest unavailable")))
    day = yesterday_in_tokyo()
    observation = _youtube_reports_the_finished_stream("ls-retry", video.published_at)
    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, observation, day, video_master_store=_DiesOnWrite)
    monkeypatch.setattr(history_worker_module, "patch_shard", real_patch)
    run_daily_shards(world, monkeypatch, observation, day)
    assert dynamodb_store.get_video("ls-retry").actual_start_at is None

    run_daily_shards(world, monkeypatch, observation, day + timedelta(days=1))
    assert dynamodb_store.get_video("ls-retry").actual_start_at == "2026-11-24T10:00:00+00:00"


def test_a_legacy_store_clobbered_by_the_race_is_still_restored_by_the_next_daily_run(world, monkeypatch):
    """Fallback for a store without the conditional put: the lifecycle's completion is overwritten (item back to liveStatus=live, no start). The manifest
    still says live, so the video is observed on the very next daily run, which restores BOTH the status and the start."""
    dynamodb_store.upsert_videos([_stream()])
    publish_manifest_from_master(world)
    day = yesterday_in_tokyo()
    master = _LegacyMaster("ls-race", lambda: dynamodb_store.set_video_live_status("ls-race", "completed", START))
    run_daily_shards(world, monkeypatch, {"ls-race": {**OBSERVED, "liveStatus": "live", "actualStartTime": None, "publishedAt": "2026-11-24T09:00:00Z"}}, day, video_master_store=master)
    clobbered = dynamodb_store.get_video("ls-race")
    assert (clobbered.live_status, clobbered.actual_start_at) == ("live", None)

    run_daily_shards(world, monkeypatch, _youtube_reports_the_finished_stream("ls-race", "2026-11-24T09:00:00Z"), day + timedelta(days=1))

    healed = dynamodb_store.get_video("ls-race")
    assert (healed.live_status, healed.actual_start_at) == ("completed", "2026-11-24T10:00:00+00:00")


def test_the_worst_case_gap_for_an_old_cold_video_is_one_rotation_cycle_of_15_days(world, monkeypatch):
    """What the next-observation fallback costs for an old Cold video: observed once per 15-day rotation, so never later than that."""
    video = Video(video_id="old-cold", creator_id=CREATOR, title="t", published_at="2025-01-01T00:00:00+00:00", activity_state="Cold", content_type="live", live_status="completed", topic="chatting")
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    first_day = yesterday_in_tokyo()
    observation = _youtube_reports_the_finished_stream("old-cold", video.published_at)
    recovered_on = None
    for offset in range(0, 16):  # one run per day; the worker itself asks YouTube only about the videos due that day
        run_daily_shards(world, monkeypatch, observation, first_day + timedelta(days=offset))
        if dynamodb_store.get_video("old-cold").actual_start_at:
            recovered_on = offset
            break
    assert recovered_on is not None and recovered_on <= 14, "an old Cold video's start is restored within one 15-day cycle"


# --- cost: the retry protection must not add S3 writes to an ordinary day -------------------------------------------------------------------


def _count_manifest_writes(monkeypatch) -> list[int]:
    writes: list[int] = []
    real = S3TrackingManifestStore.write_shard_if_version

    def _counting(self, shard, entries, *, version):
        writes.append(shard)
        return real(self, shard, entries, version=version)

    monkeypatch.setattr(S3TrackingManifestStore, "write_shard_if_version", _counting)
    return writes


def test_a_day_with_no_new_start_adds_no_manifest_write(world, monkeypatch):
    """An ordinary observation (nothing new to save) still costs exactly the one manifest patch it always did."""
    video = Video(video_id="ls-plain", creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="live", live_status="live", topic="chatting")
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    writes = _count_manifest_writes(monkeypatch)

    run_daily_shards(world, monkeypatch, {"ls-plain": {"title": "t", "publishedAt": video.published_at, "viewCount": 5, "contentType": "live", "liveStatus": "live"}}, yesterday_in_tokyo())

    assert len(writes) == 1


def test_a_newly_observed_start_costs_one_extra_manifest_write_once_per_shard_and_stream(world, monkeypatch):
    """The only cost of the protection: one more conditional S3 PUT on the day a stream's start is first seen; the day after, none."""
    video = Video(video_id="ls-new", creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="live", live_status="live", topic="chatting")
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    writes = _count_manifest_writes(monkeypatch)
    observation = _youtube_reports_the_finished_stream("ls-new", video.published_at)
    day = yesterday_in_tokyo()

    run_daily_shards(world, monkeypatch, observation, day)
    first_day_writes = len(writes)
    run_daily_shards(world, monkeypatch, observation, day + timedelta(days=1))

    assert first_day_writes == 2          # pre-write of the start + the usual post-write patch
    assert len(writes) - first_day_writes == 1  # next day: only the usual patch


def test_an_observed_upload_never_touches_the_manifest_start(world, monkeypatch):
    video = Video(video_id="up-3", creator_id=CREATOR, title="t", published_at="2026-11-24T09:00:00+00:00", activity_state="Hot", content_type="upload", topic="chatting")
    dynamodb_store.upsert_videos([video])
    publish_manifest_from_master(world)
    writes = _count_manifest_writes(monkeypatch)

    run_daily_shards(world, monkeypatch, {"up-3": {"title": "t", "publishedAt": video.published_at, "viewCount": 5, "contentType": "upload", "liveStatus": None, "actualStartTime": "2026-11-24T10:00:00Z"}}, yesterday_in_tokyo())

    assert len(writes) == 1 and _entry(world, "up-3").actual_start_at is None

"""F37: a stream that becomes private, deleted or returns incomplete metadata never loses, replaces or nulls a stored actualStartAt, and a never-known
start stays absent (never filled from publishedAt, scheduledStartTime, zero or the epoch). Real S3 manifest via moto; the history worker's own merge."""

from datetime import date

import pytest

from collection.youtube_client import SKIP_REASON_NO_DATA
from tests.collection.test_history_worker_actual_start import _COMPLETED, SHARD, VIDEO_ID, _observe, _setup, s3  # noqa: F401

pytestmark = pytest.mark.usefixtures("actual_start_writes_on")

START = "2026-09-14T15:30:00+00:00"
STORED = {"content_type": "live", "live_status": "completed", "actual_start_at": START}


def _observe_unavailable(monkeypatch, stores, day, reason=SKIP_REASON_NO_DATA):
    """A daily observation in which YouTube returns nothing for the video (private or deleted)."""
    import collection.history_worker as worker

    manifest_store, history_store, master = stores
    monkeypatch.setattr(worker, "get_video_statistics", lambda youtube, ids: ([], {i: reason for i in ids}))
    worker.collect_history_shard(youtube=object(), manifest_store=manifest_store, history_store=history_store, video_master_store=master,
                                 collection_date=day, shard=SHARD, observed_at=f"{day.isoformat()}T18:00:00+09:00")


def _manifest_start(stores):
    """The start the tracking manifest holds for the video."""
    return {e.video_id: e for e in stores[0].read_shard(SHARD)}[VIDEO_ID].actual_start_at


def test_public_to_private_or_deleted_keeps_the_stored_start_in_the_master_and_the_manifest(s3, monkeypatch):  # noqa: F811
    """An observation with no data for the video (private or deleted) neither raises nor changes the stored start."""
    stores = _setup(s3, **STORED)
    _observe_unavailable(monkeypatch, stores, date(2026, 9, 15))
    assert stores[2].get_video(VIDEO_ID).actual_start_at == START and _manifest_start(stores) == START


def test_a_stored_start_survives_private_then_public_again_unchanged(s3, monkeypatch):  # noqa: F811
    """Private on one day, public the next with the same time: the start stays exactly as stored."""
    stores = _setup(s3, **STORED)
    _observe_unavailable(monkeypatch, stores, date(2026, 9, 15))
    _observe(monkeypatch, stores, {**_COMPLETED, "actualStartTime": "2026-09-14T15:30:00Z"}, date(2026, 9, 16))
    assert stores[2].get_video(VIDEO_ID).actual_start_at == START and _manifest_start(stores) == START


def test_a_never_known_start_is_recorded_when_a_private_stream_becomes_public(s3, monkeypatch):  # noqa: F811
    """No start while private (nothing is invented), the real one once YouTube reports it."""
    stores = _setup(s3, content_type="live", live_status="completed")
    _observe_unavailable(monkeypatch, stores, date(2026, 9, 15))
    assert stores[2].get_video(VIDEO_ID).actual_start_at is None and _manifest_start(stores) is None
    _observe(monkeypatch, stores, {**_COMPLETED, "actualStartTime": "2026-09-14T15:30:00Z"}, date(2026, 9, 16))
    assert stores[2].get_video(VIDEO_ID).actual_start_at == START and _manifest_start(stores) == START


def test_a_missing_actual_start_time_keeps_the_stored_start_and_a_never_known_one_stays_absent(s3, monkeypatch):  # noqa: F811
    """Completed livestream details without actualStartTime: stored start kept; none stored when none was known (never publishedAt)."""
    known = _setup(s3, **STORED)
    _observe(monkeypatch, known, _COMPLETED, date(2026, 9, 15))
    assert known[2].get_video(VIDEO_ID).actual_start_at == START and _manifest_start(known) == START


def test_incomplete_metadata_without_livestream_details_keeps_the_start_and_the_livestream_classification(s3, monkeypatch):  # noqa: F811
    """YouTube answers without liveStreamingDetails (parsed as an upload): the stored start stays and the row stays a completed livestream."""
    stores = _setup(s3, **STORED)
    _observe(monkeypatch, stores, {**_COMPLETED, "contentType": "upload", "liveStatus": None}, date(2026, 9, 15))
    row = stores[2].get_video(VIDEO_ID)
    assert row.actual_start_at == START and _manifest_start(stores) == START
    assert (row.content_type, row.live_status) == ("live", "completed")  # otherwise On this day would date it by publishedAt


def test_an_unreadable_item_missing_view_count_keeps_the_stored_start(s3, monkeypatch):  # noqa: F811
    """The production parser skips a hidden-count item: the row is not rewritten, so its start is untouched."""
    stores = _setup(s3, **STORED)
    _observe_unavailable(monkeypatch, stores, date(2026, 9, 15), reason="Malformed video item, missing field: 'viewCount'")
    assert stores[2].get_video(VIDEO_ID).actual_start_at == START and _manifest_start(stores) == START

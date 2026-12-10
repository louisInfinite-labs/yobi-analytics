"""F37 on fake AWS (TEST-ONLY, moto): the two writer consistency defects.

1. A history worker with its writer switch off must not erase a start another writer stored between its read and its write.
2. A rollback must not report success while a writer older than the guarded put can still store what it read before a removal, and nothing users are
served, at any report date, may keep a removed date once it does report success.

The real Video Master writers, history worker, backfill, rollback, ranking reducer and public API are used; YouTube is a scripted fake."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from analytics import ranking_reducer
from api import api_handler
from scripts.backfill import rollback_video_actual_start as rollback
from stores import dynamodb_store
from stores.video_ranking_store import S3VideoRankingStore
from tests.f37_validation import frozen_clock as clock
from tests.f37_validation.pipeline_env import complete_history_day, BUCKET, CREATOR, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tests.f37_validation.test_backfill_reconciliation_on_moto import (  # noqa: F401  (the fixture and its helpers)
    IDS, START, _backfill, _items, _manifest, _store, _youtube, world,
)
from tests.f37_validation.test_manifest_consistency_on_moto import _build_rankings, _public_ids, _ranking_starts
from tests.f37_validation.test_rollback_ownership_on_moto import NO_START, TARGET, _entries, _run, _set_manifest
from tracking.video_master import Video

pytestmark = pytest.mark.usefixtures("frozen_clock")  # the tests build videos on fixed dates: the clock stands still on the day they were written against


def _recent(**query) -> dict[str, str | None]:
    """videoId -> actualStartAt as a visitor receives it from GET /creators/{creatorId}/videos/recent."""
    event = {"version": "2.0", "routeKey": "GET /creators/{creatorId}/videos/recent", "rawPath": f"/creators/{CREATOR}/videos/recent",
             "pathParameters": {"creatorId": CREATOR}, "queryStringParameters": {"limit": "20", **query}, "headers": {}}
    response = api_handler.lambda_handler(event, None)
    assert response["statusCode"] == 200, response["body"]
    return {video["videoId"]: video.get("actualStartAt") for video in json.loads(response["body"])["videos"]}


def _before_the_worker_s_write(monkeypatch, action) -> list:
    """Fire `action` once, just before the history worker's first Video Master write containing TARGET, whichever way it writes."""
    pending = [action]
    real_batch, real_put = dynamodb_store.upsert_videos, dynamodb_store.put_video_if_live_state_unchanged

    def batch(videos):
        """The real batched put, with the other writer just ahead of it."""
        if pending and any(video.video_id == TARGET for video in videos):
            pending.pop()()
        return real_batch(videos)

    def put(video, **expected):
        """The real conditional put, with the other writer just ahead of it."""
        if pending and video.video_id == TARGET:
            pending.pop()()
        return real_put(video, **expected)

    monkeypatch.setattr(dynamodb_store, "upsert_videos", batch)
    monkeypatch.setattr(dynamodb_store, "put_video_if_live_state_unchanged", put)
    return pending


def _switch(monkeypatch, value: str | None) -> None:
    """Set or remove the history worker's writer switch."""
    if value is None:
        monkeypatch.delenv("YOBI_ACTUAL_START_WRITES", raising=False)
    else:
        monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", value)


def _stored_target() -> tuple[str | None, str | None, str | None]:
    """(liveStatus, actualStartAt, backfill run id) Video Master holds for TARGET."""
    item = _items()[TARGET]
    return item.get("liveStatus"), item.get("actualStartAt"), item.get("actualStartBackfillRun")


def _assert_target_is_served_with_its_start(world) -> None:
    """The manifest holds the start, and once rankings are built both public reads show it."""
    assert _entries(world).actual_start_at == START
    _build_rankings()
    assert _ranking_starts(world)[TARGET] == START
    assert TARGET in _public_ids()
    assert _recent()[TARGET] == START


# --- 1: a writer with its switch off and a start stored beside it -----------------------------------------------------------------------------


@pytest.mark.parametrize("switch", [None, "false"])
def test_a_switched_off_worker_keeps_a_backfill_start_stored_between_its_read_and_its_write(world, tmp_path, monkeypatch, switch):
    """The whole backfill (Video Master and manifest) lands inside the worker's read-to-write window."""
    _switch(monkeypatch, switch)
    pending = _before_the_worker_s_write(monkeypatch, lambda: _backfill(world, tmp_path))

    run_daily_shards(world, monkeypatch, {TARGET: NO_START}, yesterday_in_tokyo())

    assert not pending
    status, start, run = _stored_target()
    assert (status, start) == ("completed", START) and run
    assert _entries(world).actual_start_backfill_run == run
    _assert_target_is_served_with_its_start(world)


def test_a_switched_off_worker_keeps_the_completion_and_start_the_lifecycle_confirmed_during_its_run(world, tmp_path, monkeypatch):
    """The worker read an unfinished livestream; the lifecycle (switch on) completes it with its start before the worker writes."""
    assert dynamodb_store.set_video_live_status(TARGET, "live")
    publish_manifest_from_master(world)
    _switch(monkeypatch, None)
    pending = _before_the_worker_s_write(monkeypatch, lambda: dynamodb_store.set_video_live_status(TARGET, "completed", START))

    run_daily_shards(world, monkeypatch, {TARGET: {**NO_START, "liveStatus": "live"}}, yesterday_in_tokyo())

    assert not pending
    assert _stored_target() == ("completed", START, None)
    _assert_target_is_served_with_its_start(world)


def test_a_switched_off_worker_keeps_the_completion_of_a_livestream_that_already_has_its_start(world, tmp_path, monkeypatch):
    """The start was there at the read; the lifecycle completes the stream before the write. The older status must not come back (it would hide the
    stream from On this day, which never lists one still live)."""
    assert dynamodb_store.set_video_live_status(TARGET, "live", START)
    publish_manifest_from_master(world)
    _switch(monkeypatch, None)
    pending = _before_the_worker_s_write(monkeypatch, lambda: dynamodb_store.set_video_live_status(TARGET, "completed", START))

    run_daily_shards(world, monkeypatch, {TARGET: {**NO_START, "liveStatus": "live"}}, yesterday_in_tokyo())

    assert not pending
    assert _stored_target() == ("completed", START, None)
    _assert_target_is_served_with_its_start(world)


def test_a_switched_off_worker_keeps_a_start_stored_on_a_video_that_was_unclassified_when_it_read_it(world, tmp_path, monkeypatch):
    """No contentType at the read: the API classifies it as a livestream and the backfill stores its start before the worker writes."""
    dynamodb_store.upsert_videos([Video(video_id=TARGET, creator_id=CREATOR, title=TARGET, published_at="2024-03-15T05:00:00+00:00", activity_state="Hot",
                                        topic="chatting")])
    publish_manifest_from_master(world)
    _switch(monkeypatch, None)

    def classify_and_store():
        """Another writer turns the row into a livestream and gives it its start."""
        assert dynamodb_store.set_video_classification(TARGET, "live", "completed")
        assert dynamodb_store.set_video_actual_start(TARGET, START, "run-x")

    pending = _before_the_worker_s_write(monkeypatch, classify_and_store)

    run_daily_shards(world, monkeypatch, {TARGET: NO_START}, yesterday_in_tokyo())

    assert not pending
    assert _stored_target() == ("completed", START, "run-x")
    _assert_target_is_served_with_its_start(world)


def test_a_switched_off_worker_still_writes_what_cannot_receive_a_start_in_one_batch(world, monkeypatch):
    """Uploads and livestreams that already hold an unmarked start cannot be given one meanwhile: they keep the batched put."""
    _switch(monkeypatch, None)
    guarded = []
    real_put = dynamodb_store.put_video_if_live_state_unchanged
    monkeypatch.setattr(dynamodb_store, "put_video_if_live_state_unchanged", lambda video, **expected: guarded.append(video.video_id) or real_put(video, **expected))
    upload = {"title": "t", "publishedAt": "2024-03-15T05:00:00Z", "viewCount": 5, "contentType": "upload", "liveStatus": None}
    before = _items()["own"]["actualStartAt"]

    run_daily_shards(world, monkeypatch, {"upload": upload, "own": NO_START, TARGET: NO_START}, yesterday_in_tokyo())

    assert guarded == [TARGET]
    assert _items()["own"]["actualStartAt"] == before and "actualStartAt" not in _items()[TARGET]


def test_a_switched_off_worker_refuses_a_store_module_without_the_guarded_put(world, monkeypatch):
    """A package carrying this worker with an older store module fails before anything is read or written, whatever the switch says."""
    import types

    from collection.history_worker import VideoMasterStoreMismatchError

    older = types.ModuleType("older_dynamodb_store")
    older.get_video, older.upsert_videos = dynamodb_store.get_video, dynamodb_store.upsert_videos
    _switch(monkeypatch, None)
    before = _items()

    with pytest.raises(VideoMasterStoreMismatchError):
        run_daily_shards(world, monkeypatch, {TARGET: NO_START}, yesterday_in_tokyo(), video_master_store=older)

    assert _items() == before


# --- 2: a writer older than the guarded put, still holding what it read before the removal ----------------------------------------------------


def _later(monkeypatch, minutes: float) -> None:
    """Move the frozen clock this long past its start."""
    clock.freeze(monkeypatch, clock.FROZEN_NOW + timedelta(minutes=minutes))


def _older_writer(world):
    """A writer without the guarded put reads TARGET's whole item and manifest copy now, and returns the step that later stores them back and
    publishes rankings from them."""
    item = dynamodb_store.get_video(TARGET)
    copy = _entries(world)
    assert item.actual_start_at == START

    def store_it_back():
        """The late whole-item put, manifest copy and ranking build."""
        dynamodb_store.upsert_videos([item])
        _set_manifest(world, TARGET, copy.actual_start_at, copy.actual_start_backfill_run)
        _build_rankings()

    return store_it_back


def test_a_rollback_is_not_reported_as_successful_while_an_older_writer_can_still_write(world, tmp_path, monkeypatch, capsys):
    """The older writer read before the removal and writes after the rollback's final check. Neither --execute nor --verify may have reported success."""
    _backfill(world, tmp_path)
    run_daily_shards(world, monkeypatch, {video_id: NO_START for video_id in IDS}, yesterday_in_tokyo())  # the history the rankings are built from
    store_it_back = _older_writer(world)

    assert _run(tmp_path, "--execute", "--yes") == 1
    assert _run(tmp_path, "--verify") == 1
    assert "RESULT: VERIFIED" not in capsys.readouterr().out
    _later(monkeypatch, 14)  # the longest a writer function can still be running
    store_it_back()
    assert TARGET in _public_ids()  # what the late write does to users until the rollback is finished

    _later(monkeypatch, 31)
    assert _run(tmp_path, "--verify") == 1  # the restored copy is found
    assert _run(tmp_path, "--execute", "--yes") == 1  # removed again: a new waiting time starts
    assert TARGET not in _public_ids() and _recent()[TARGET] is None
    assert _run(tmp_path, "--verify") == 1
    _later(monkeypatch, 62)
    assert _run(tmp_path, "--verify") == 0 and _run(tmp_path, "--execute", "--yes") == 0
    assert "actualStartAt" not in _items()[TARGET] and _manifest(world)[TARGET] is None
    assert TARGET not in _public_ids() and _recent()[TARGET] is None


def test_a_rollback_is_reported_as_successful_only_after_the_waiting_time(world, tmp_path, monkeypatch, capsys):
    """With nothing restored, the same two commands succeed once two longest function runs have passed since the removal, and not a minute before."""
    _backfill(world, tmp_path)
    assert _run(tmp_path, "--execute", "--yes") == 1
    out = capsys.readouterr().out
    assert f"RESULT: {rollback.STATUS_SETTLING}" in out and "2026-12-01T03:30:00+00:00" in out
    before = _items()

    _later(monkeypatch, 29)
    assert _run(tmp_path, "--execute", "--yes") == 1  # running it again neither finishes early nor starts the waiting time over
    assert _run(tmp_path, "--verify") == 1
    assert "2026-12-01T03:30:00+00:00" in capsys.readouterr().out

    _later(monkeypatch, 30)
    assert _run(tmp_path, "--verify") == 0 and _run(tmp_path, "--execute", "--yes") == 0
    assert _items() == before


def test_a_recorded_rollback_without_a_time_is_not_taken_as_waited_out(world, tmp_path, monkeypatch):
    """A ledger line without the time of the removal cannot show the waiting time passed: --execute records one and the waiting time starts then."""
    _backfill(world, tmp_path)
    assert _run(tmp_path, "--execute", "--yes") == 1
    path = tmp_path / "ledger.jsonl"
    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    for line in lines:
        line.pop("recordedAt", None)
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    _later(monkeypatch, 600)

    assert _run(tmp_path, "--verify") == 1
    assert _run(tmp_path, "--execute", "--yes") == 1
    _later(monkeypatch, 631)
    assert _run(tmp_path, "--verify") == 0


def test_a_successful_rollback_leaves_no_removed_date_at_any_report_date(world, tmp_path, monkeypatch):
    """A result published weeks ago, outside the public fallback window, is still served when asked for by date: it is corrected too."""
    older = yesterday_in_tokyo() - timedelta(days=20)
    _backfill(world, tmp_path)
    run_daily_shards(world, monkeypatch, {video_id: NO_START for video_id in IDS}, older)
    run_daily_shards(world, monkeypatch, {video_id: NO_START for video_id in IDS}, yesterday_in_tokyo())
    complete_history_day(older)
    ranking_reducer._build_and_persist_video_rankings(report_date=older, generated_at="2026-11-05T18:05:00+09:00")  # noqa: SLF001
    _build_rankings()
    assert _recent(reportDate=older.isoformat())[TARGET] == START and _recent()[TARGET] == START

    assert _run(tmp_path, "--execute", "--yes") == 1
    _later(monkeypatch, 31)
    assert _run(tmp_path, "--verify") == 0

    for query in ({"reportDate": older.isoformat()}, {"reportDate": yesterday_in_tokyo().isoformat()}, {}):
        assert {video_id: start for video_id, start in _recent(**query).items() if video_id in IDS and start} == {}, query
    published = S3VideoRankingStore(BUCKET, s3_client=world).read_result(older, CREATOR)
    assert not [row for row in published["videos"] if row["videoId"] in IDS and row.get("actualStartAt")]


def test_verify_reports_an_older_report_date_that_still_shows_a_removed_date(world, tmp_path, monkeypatch, capsys):
    """A removed date written back into an old published result after the rollback keeps --verify from succeeding."""
    older = yesterday_in_tokyo() - timedelta(days=20)
    _backfill(world, tmp_path)
    run_daily_shards(world, monkeypatch, {video_id: NO_START for video_id in IDS}, older)
    assert _run(tmp_path, "--execute", "--yes") == 1
    item = dynamodb_store.get_video(TARGET)
    _set_manifest(world, TARGET, START, None)  # a copy nothing stands behind in Video Master, only long enough to publish it
    complete_history_day(older)
    ranking_reducer._build_and_persist_video_rankings(report_date=older, generated_at="2026-12-01T12:05:00+09:00")  # noqa: SLF001
    _set_manifest(world, TARGET, None, None)
    assert item.actual_start_at is None and _recent(reportDate=older.isoformat())[TARGET] == START
    _later(monkeypatch, 31)

    assert _run(tmp_path, "--verify") == 1
    assert "published with a removed start" in capsys.readouterr().out

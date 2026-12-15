"""F37 on fake AWS (TEST-ONLY, moto): a rollback that reports success leaves no rolled-back date behind, on the manifest or in what users are served.

Video Master and the manifest cannot be written together. Each case here puts a second writer (history worker, resumed backfill, full manifest
rebuild, completion lifecycle, ranking reducer) into the window between one writer's read and its write, with the real production modules."""

from __future__ import annotations

import json
from types import SimpleNamespace
from urllib.parse import unquote
from datetime import datetime, timezone

import boto3
import pytest

from analytics import ranking_reducer
from api import api_handler
from collection import execution_lock
from collection import main as collector_main
from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import Checkpoint, Ledger, rows_from_master_items, run_backfill
from stores import dynamodb_store
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video
from stores.video_ranking_store import S3VideoRankingStore
from tests import f37_events
from tests.f37_validation.pipeline_env import complete_history_day, BUCKET, CREATOR, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tests.f37_validation.test_backfill_reconciliation_on_moto import (  # noqa: F401  (the fixture and its helpers)
    IDS, START, _backfill, _items, _manifest, _rollback, _store, _youtube, world,
)
from tests.f37_validation.test_rollback_ownership_on_moto import (
    NO_START, TARGET, _accept, _confirm, _copy, _run, _set_manifest, _worker_run,
)
from tracking.tracking_manifest import PATCH_SHARD_MAX_ATTEMPTS, manifest_key, patch_shard
from tracking.video_master import Video

pytestmark = pytest.mark.usefixtures("frozen_clock", "no_waiting_time")  # the tests build videos on fixed dates: the clock stands still on the day they were written against

GONE = (None, None)


def _no_start_anywhere(world, video_id: str = TARGET) -> None:
    """Neither Video Master nor the manifest holds a start or a run id for the video."""
    item = _items()[video_id]
    assert "actualStartAt" not in item and "actualStartBackfillRun" not in item
    entry = {e.video_id: e for e in _store(world).read_shard(shard_for_video(video_id))}[video_id]
    assert (entry.actual_start_at, entry.actual_start_backfill_run) == GONE


def _observe_all(world, monkeypatch) -> None:
    """One daily history run over every livestream, observing no start of its own."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    run_daily_shards(world, monkeypatch, {video_id: NO_START for video_id in IDS}, yesterday_in_tokyo())


def _build_rankings() -> None:
    """The ranking reducer's build for the newest public report date, from whatever the manifest holds now."""
    complete_history_day(yesterday_in_tokyo())
    ranking_reducer._build_and_persist_video_rankings(report_date=yesterday_in_tokyo(), generated_at="2026-11-25T18:05:00+09:00")  # noqa: SLF001


def _on_this_day(**query) -> dict:
    """The public GET for the day the backfilled start falls on in Tokyo."""
    response = api_handler.lambda_handler(f37_events.event(CREATOR, {"month": "3", "day": "15", **query}), None)
    assert response["statusCode"] == 200, response["body"]
    return json.loads(response["body"])


def _public_ids(**query) -> set[str]:
    """The video ids a visitor sees for that day under these filters."""
    return {video["videoId"] for year in _on_this_day(**query)["years"] for video in year["videos"]}


def _ranking_starts(world) -> dict[str, str | None]:
    """videoId -> actualStartAt as stored in the newest published ranking result."""
    result = S3VideoRankingStore(BUCKET, s3_client=world).read_result(yesterday_in_tokyo(), CREATOR)
    return {row["videoId"]: row.get("actualStartAt") for row in result["videos"]}


def _etags(world) -> dict[str, str]:
    """Every stored object's version."""
    return {item["Key"]: item["ETag"] for item in world.list_objects_v2(Bucket=BUCKET)["Contents"]}


def _hold_pipeline_lock() -> None:
    """The daily pipeline is running for the newest public report date."""
    execution_lock.acquire_execution_lock(report_date=yesterday_in_tokyo(), owner_token="pipeline", now=datetime.now(timezone.utc))


def _release_pipeline_lock() -> None:
    """That pipeline run finishes."""
    execution_lock.mark_execution_complete(report_date=yesterday_in_tokyo(), owner_token="pipeline", now=datetime.now(timezone.utc))


# --- the confirmed race: the history worker writes a copy it read before the rollback removed it ----------------------------------------------


@pytest.mark.parametrize("switch", ["true", None])
@pytest.mark.parametrize("copy_on_manifest", [True, False])
@pytest.mark.parametrize("moment", ["after_final_read", "during_manifest_write"])
def test_a_rollback_inside_the_history_worker_s_manifest_write_leaves_nothing_behind(world, tmp_path, monkeypatch, switch, copy_on_manifest, moment):
    """The whole rollback runs after the worker's last read of Video Master (or just ahead of its shard write), whether or not the manifest held the
    copy. The rollback reports success, the worker's write is rejected and rebuilt, and no stored or public copy remains."""
    _backfill(world, tmp_path)
    if not copy_on_manifest:
        for video_id in IDS:
            if shard_for_video(video_id) == shard_for_video(TARGET):
                _set_manifest(world, video_id, None, None)
    codes = []

    _worker_run(world, monkeypatch, switch, moment, lambda: codes.append(_run(tmp_path, "--execute", "--yes")))

    assert codes == [0]
    _no_start_anywhere(world)
    assert _run(tmp_path, "--verify") == 0
    _build_rankings()
    assert _ranking_starts(world)[TARGET] is None and TARGET not in _public_ids()


def test_every_manifest_write_makes_a_new_version_even_when_nothing_in_it_changed(world):
    """The rollback's fencing write must reject a writer that read before it, also when the entries are the same: the object version always moves."""
    shard = shard_for_video(TARGET)
    store = _store(world)
    entries, before = store.read_shard_for_patch(shard)

    patch_shard(store, shard, lambda current: current)

    after_entries, after = store.read_shard_for_patch(shard)
    assert after_entries == entries and after != before


def test_a_repeated_rollback_writes_nothing(world, tmp_path, monkeypatch):
    """Once everything is rolled back, running again leaves every object (manifest, rankings, history) at the same version."""
    _backfill(world, tmp_path)
    _observe_all(world, monkeypatch)
    _build_rankings()
    assert _run(tmp_path, "--execute", "--yes") == 0
    before, items = _etags(world), _items()

    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0

    assert _etags(world) == before and _items() == items


# --- other writers that can put a removed date back ---------------------------------------------------------------------------------------------


def _backfill_dies_before_the_mirror(world, tmp_path) -> set[str]:
    """A backfill that stored Video Master and was stopped before its first manifest patch; returns the videos whose starts wait in its checkpoint."""
    def dies(*_args):
        """Stop here."""
        raise RuntimeError("stopped")

    with pytest.raises(RuntimeError):
        _backfill(world, tmp_path, patch=dies)
    pending = set(Checkpoint.load(tmp_path / "ledger.jsonl.checkpoint").manifest_pending)
    assert pending and all(_items()[video_id].get("actualStartBackfillRun") and _manifest(world)[video_id] is None for video_id in pending)
    return pending


def _resume(world, tmp_path, rows=None, **kwargs) -> dict:
    """Run the backfill again with the same files and no YouTube request: only its manifest repair happens."""
    rows = rows_from_master_items(dynamodb_store.scan_video_actual_start_items()) if rows is None else rows
    return run_backfill(rows, execute=True, max_batches=0, checkpoint=Checkpoint.load(tmp_path / "ledger.jsonl.checkpoint"),
                        manifest_store=_store(world), youtube_factory=lambda: object(), get_statistics=_youtube,
                        write_start=dynamodb_store.set_video_actual_start, ledger=Ledger(tmp_path / "ledger.jsonl"), **kwargs)


def test_a_backfill_resumed_after_a_rollback_does_not_mirror_the_removed_starts(world, tmp_path):
    """The checkpoint still lists the starts the stopped run never mirrored; the rollback removed them meanwhile."""
    _backfill_dies_before_the_mirror(world, tmp_path)
    assert _run(tmp_path, "--execute", "--yes") == 0

    _resume(world, tmp_path)

    assert all(_manifest(world)[video_id] is None for video_id in IDS)
    assert not Checkpoint.load(tmp_path / "ledger.jsonl.checkpoint").manifest_pending
    assert _run(tmp_path, "--verify") == 0


def test_a_backfill_that_planned_before_a_rollback_does_not_reconcile_the_removed_starts(world, tmp_path):
    """Its scan still shows starts the manifest lacks; Video Master no longer holds them when it comes to mirroring."""
    _backfill(world, tmp_path)
    for video_id in IDS:
        _set_manifest(world, video_id, None, None)
    stale_rows = rows_from_master_items(dynamodb_store.scan_video_actual_start_items())
    assert _run(tmp_path, "--execute", "--yes") == 0

    _resume(world, tmp_path, rows=stale_rows)

    assert all(_manifest(world)[video_id] is None for video_id in IDS) and _run(tmp_path, "--verify") == 0


def test_a_resumed_backfill_mirrors_a_date_the_lifecycle_confirmed_without_the_run_id(world, tmp_path):
    """The pending start was confirmed by another writer meanwhile: the date reaches the manifest and the backfill claims nothing."""
    confirmed = min(_backfill_dies_before_the_mirror(world, tmp_path))
    assert dynamodb_store.set_video_live_status(confirmed, "completed", START)

    _resume(world, tmp_path)

    entry = {e.video_id: e for e in _store(world).read_shard(shard_for_video(confirmed))}[confirmed]
    assert (entry.actual_start_at, entry.actual_start_backfill_run) == (START, None)


def test_a_resumed_backfill_that_cannot_read_video_master_mirrors_nothing_and_keeps_the_work(world, tmp_path):
    """Without Video Master's answer a pending start is neither written nor forgotten, and the run is not reported complete."""
    pending = _backfill_dies_before_the_mirror(world, tmp_path)

    def unreadable(video_id):
        """Video Master does not answer."""
        raise RuntimeError("throttled")

    summary = _resume(world, tmp_path, read_start_now=unreadable)

    assert summary["status"].startswith("PARTIAL") and all(_manifest(world)[video_id] is None for video_id in IDS)
    assert set(Checkpoint.load(tmp_path / "ledger.jsonl.checkpoint").manifest_pending) == pending
    _resume(world, tmp_path)
    assert all(_manifest(world)[video_id] == START for video_id in pending)


def _rebuild(monkeypatch, snapshot) -> None:
    """The collector's own full manifest rebuild (main() without a mode), from a listing read earlier."""
    monkeypatch.setattr(collector_main, "_current_starts", getattr(dynamodb_store, "read_current_starts", None), raising=False)
    collector_main._publish_manifest_if_configured(snapshot)  # noqa: SLF001


def test_a_full_rebuild_from_a_listing_read_before_a_rollback_does_not_bring_the_starts_back(world, tmp_path, monkeypatch):
    """main() lists the catalog first and publishes much later."""
    _backfill(world, tmp_path)
    snapshot = dynamodb_store.load_videos()
    assert _run(tmp_path, "--execute", "--yes") == 0

    _rebuild(monkeypatch, snapshot)

    assert all(_manifest(world)[video_id] is None for video_id in IDS) and _manifest(world)["own"]
    assert _run(tmp_path, "--verify") == 0


def test_a_rollback_during_a_full_rebuild_rejects_the_rebuild_s_stale_shards(world, tmp_path, monkeypatch):
    """The rollback runs after the rebuild read the current starts and before it wrote the shards."""
    _backfill(world, tmp_path)
    snapshot = dynamodb_store.load_videos()
    codes = []

    def read_then_roll_back():
        """The real read, with the whole rollback straight after the first one."""
        starts = dynamodb_store.read_current_starts()
        if not codes:
            codes.append(_run(tmp_path, "--execute", "--yes"))
        return starts

    monkeypatch.setattr(collector_main, "_current_starts", read_then_roll_back, raising=False)
    collector_main._publish_manifest_if_configured(snapshot)  # noqa: SLF001

    assert codes == [0] and all(_manifest(world)[video_id] is None for video_id in IDS) and _run(tmp_path, "--verify") == 0


def test_a_full_rebuild_keeps_a_date_confirmed_after_its_listing_was_read(world, tmp_path, monkeypatch):
    """Video Master decides every start at publication time, so a date stored since the listing is not erased."""
    snapshot = dynamodb_store.load_videos()  # no starts yet
    _confirm()

    _rebuild(monkeypatch, snapshot)

    assert _copy(world) == (START, None)


def test_a_full_rebuild_that_cannot_check_backfill_starts_changes_nothing(world, tmp_path, monkeypatch, capsys):
    """No way to read the current starts: a listing that carries backfill run ids is not published."""
    _backfill(world, tmp_path)
    snapshot = dynamodb_store.load_videos()
    before = _etags(world)
    monkeypatch.setattr(collector_main, "_current_starts", None, raising=False)

    collector_main._publish_manifest_if_configured(snapshot)  # noqa: SLF001

    assert _etags(world) == before and "failed to publish tracking manifest" in capsys.readouterr().out


# --- dates that must not be lost ---------------------------------------------------------------------------------------------------------------


def test_a_history_worker_row_without_a_start_does_not_erase_a_date_mirrored_after_its_write(world, tmp_path, monkeypatch):
    """The backfill stores and mirrors the start between the worker's Video Master write and its manifest patch."""
    _worker_run(world, monkeypatch, "true", "after_worker_write", lambda: _backfill(world, tmp_path))

    run = _items()[TARGET]["actualStartBackfillRun"]
    assert _items()[TARGET]["actualStartAt"] == START and _copy(world) == (START, run)


def test_a_rollback_that_dies_before_putting_back_a_confirmed_date_restores_it_on_the_next_run(world, tmp_path):
    """The lifecycle confirms between the rollback's look and its shard write; the write that puts the date back fails."""
    _backfill(world, tmp_path)
    calls = []

    def patch(store, shard, apply):
        """Confirm while the first patch of TARGET's shard is being made; refuse the one after it."""
        if shard != shard_for_video(TARGET):
            return patch_shard(store, shard, apply)
        calls.append(1)
        if len(calls) > 1:
            raise RuntimeError("process died")

        def confirm_after_the_look(entries):
            """Decide, then let the lifecycle write."""
            result = apply(entries)
            _confirm()
            return result

        return patch_shard(store, shard, confirm_after_the_look)

    first = _rollback(world, tmp_path, patch=patch)
    assert first["status"].startswith("PARTIAL") and _copy(world) == GONE

    second = _rollback(world, tmp_path)

    assert second["status"] == rollback.STATUS_NEEDS_REVIEW and _copy(world) == (START, None)


# --- fail closed -------------------------------------------------------------------------------------------------------------------------------


def test_a_rollback_whose_fencing_write_fails_is_not_recorded_as_done(world, tmp_path):
    """Without the shard write a stale writer is not excluded: PARTIAL, and the next run finishes it."""
    _backfill(world, tmp_path)
    for video_id in IDS:
        _set_manifest(world, video_id, None, None)  # nothing to clear, only the fence is left to write

    def patch(store, shard, apply):
        """The shard cannot be written."""
        raise RuntimeError("throttled")

    first = _rollback(world, tmp_path, patch=patch)

    assert first["status"].startswith("PARTIAL") and first["manifestFailed"] == len(IDS)
    assert {entry.state for entry in rollback.planned_entries(tmp_path / "ledger.jsonl")} == {"removing"}
    assert _rollback(world, tmp_path)["status"] == rollback.STATUS_COMPLETE


def test_a_missing_manifest_shard_stops_that_shard_before_anything_is_removed(world, tmp_path):
    """An absent shard cannot be fenced, so its videos are left for a run after the manifest is repaired."""
    _backfill(world, tmp_path)
    world.delete_object(Bucket=BUCKET, Key=manifest_key(shard_for_video(TARGET)))

    result = _rollback(world, tmp_path)

    assert result["status"].startswith("PARTIAL") and _items()[TARGET]["actualStartAt"] == START
    assert "Contents" not in world.list_objects_v2(Bucket=BUCKET, Prefix=manifest_key(shard_for_video(TARGET)))


# --- what users are served ---------------------------------------------------------------------------------------------------------------------


def test_a_successful_rollback_removes_the_dates_from_what_users_are_served(world, tmp_path, monkeypatch):
    """Rankings already published with backfill dates are corrected before the rollback reports success; a lifecycle-confirmed date stays; the Live,
    MV and Shorts filters agree, and the MV and Short of that day are untouched."""
    published = "2024-03-15T05:00:00+00:00"
    dynamodb_store.upsert_videos([
        Video(video_id="mv-1", creator_id=CREATOR, title="mv", published_at=published, activity_state="Hot", content_type="upload", topic="mv"),
        Video(video_id="short-1", creator_id=CREATOR, title="short", published_at=published, activity_state="Hot", content_type="short", topic="chatting"),
    ])
    publish_manifest_from_master(world)
    _backfill(world, tmp_path)
    assert dynamodb_store.set_video_live_status(IDS[1], "completed", START)  # confirmed independently
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    upload = {"title": "t", "publishedAt": published, "viewCount": 5, "contentType": "upload", "liveStatus": None}
    run_daily_shards(world, monkeypatch, {**{video_id: NO_START for video_id in IDS}, "mv-1": upload, "short-1": upload}, yesterday_in_tokyo())
    _build_rankings()
    others = {"mv-1", "short-1"}
    assert _public_ids() == set(IDS) | others and _public_ids(contentType="live") == set(IDS)

    assert _run(tmp_path, "--execute", "--yes") == 1  # IDS[1] is kept and needs a person's review

    assert _public_ids() == {IDS[1]} | others
    assert _public_ids(contentType="live") == {IDS[1]}
    assert _public_ids(topic="mv") == {"mv-1"} == _public_ids(contentType="upload")
    assert _public_ids(contentType="short") == {"short-1"} and _public_ids(excludeShorts="true") == {IDS[1], "mv-1"}
    assert _on_this_day(contentType="live")["coverage"]["undatedLivestreams"] == len(IDS) - 1
    assert {v for v, start in _ranking_starts(world).items() if start} == {IDS[1]}
    assert _accept(tmp_path, IDS[1]) == 0 and _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _public_ids() == {IDS[1]} | others


@pytest.mark.parametrize("finishes", ["while_the_rollback_runs", "before_it_checks"])
def test_a_rollback_beside_a_ranking_build_that_read_the_old_manifest_is_not_reported_as_done(world, tmp_path, monkeypatch, finishes):
    """The reducer read the manifest before the rollback and writes after the rollback corrected the published result."""
    _backfill(world, tmp_path)
    _observe_all(world, monkeypatch)
    held = []
    real_write = S3VideoRankingStore.write_result
    with monkeypatch.context() as patched:
        patched.setattr(S3VideoRankingStore, "write_result", lambda self, *args: held.append((self, args)))
        _build_rankings()  # reads the manifest now, writes later
    _hold_pipeline_lock()

    def late_write():
        """The reducer finishes."""
        while held:
            store, args = held.pop()
            real_write(store, *args)
        _release_pipeline_lock()

    if finishes == "before_it_checks":
        real_check = rollback.running_pipeline_dates

        def check(*args, **kwargs):
            """The reducer lands between the rollback's correction and its check of the pipeline."""
            if held:
                late_write()
            return real_check(*args, **kwargs)

        monkeypatch.setattr(rollback, "running_pipeline_dates", check)

    assert _run(tmp_path, "--execute", "--yes") == 1
    if held:
        late_write()
    assert TARGET in _public_ids() if finishes == "while_the_rollback_runs" else True
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _public_ids() == set()


def test_a_rollback_that_cannot_check_the_pipeline_is_not_reported_as_done(world, tmp_path, monkeypatch):
    """No answer from the execution lock: whether a ranking build is running is unknown."""
    _backfill(world, tmp_path)

    def unreadable(*_args, **_kwargs):
        """The lock table does not answer."""
        raise RuntimeError("denied")

    with monkeypatch.context() as patched:
        patched.setattr(rollback, "running_pipeline_dates", unreadable)
        assert _run(tmp_path, "--execute", "--yes") == 1 and _run(tmp_path, "--verify") == 1
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0


def test_a_rollback_that_cannot_correct_a_published_result_is_not_reported_as_done(world, tmp_path, monkeypatch):
    """The stored rankings cannot be rewritten: users still see the dates, so neither --execute nor --verify succeeds."""
    _backfill(world, tmp_path)
    _observe_all(world, monkeypatch)
    _build_rankings()

    def refused(*_args, **_kwargs):
        """Writing is refused."""
        raise RuntimeError("denied")

    with monkeypatch.context() as patched:
        patched.setattr(rollback, "_replace_published_result", refused)
        assert _run(tmp_path, "--execute", "--yes") == 1 and _run(tmp_path, "--verify") == 1
    assert _public_ids() == set(IDS)
    assert _run(tmp_path, "--execute", "--yes") == 0 and _public_ids() == set()


def test_published_results_cover_every_manifest_shard():
    """Guard for the helpers above: the synthetic ids span more than one shard, so the fence is exercised across shards."""
    assert 1 < len({shard_for_video(video_id) for video_id in IDS}) <= HISTORY_SHARD_COUNT


def _refuse_conditional_puts(monkeypatch, world, *, code: str, status: int, times: int | None, meanwhile=None) -> list[str]:
    """Make S3 answer the rollback's conditional writes of published results with this error; returns the keys it was refused for.

    `meanwhile(key)` runs right after a refusal, as a concurrent writer that got there first. `times=None` refuses every write."""
    refused: list[str] = []
    store_client = boto3.client("s3")  # the rollback's store builds its own client: give it one that carries the injection

    def handler(params, **_kwargs):
        """before-call: answer a conditional PutObject with the error instead of sending it."""
        if "If-Match" not in params["headers"] or (times is not None and len(refused) >= times):
            return None
        key = unquote(params["url_path"]).split(f"{BUCKET}/", 1)[-1].lstrip("/")
        refused.append(key)
        if meanwhile is not None:
            meanwhile(key)
        error = {"Error": {"Code": code, "Message": "injected"}, "ResponseMetadata": {"HTTPStatusCode": status}}
        return SimpleNamespace(status_code=status, headers={}, content=b""), error

    store_client.meta.events.register("before-call.s3.PutObject", handler)
    monkeypatch.setattr("stores.video_ranking_store.S3VideoRankingStore", lambda bucket, **kw: S3VideoRankingStore(bucket, s3_client=store_client, **kw))
    return refused


@pytest.mark.parametrize(("code", "status"), [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409)])
def test_a_refused_conditional_write_of_a_published_result_is_retried_from_the_current_object(world, tmp_path, monkeypatch, code, status):
    """S3 answers 412, or 409 while another write to the key is in flight: the rollback reads the object again and corrects that, never sends its old copy."""
    _backfill(world, tmp_path)
    _observe_all(world, monkeypatch)
    _build_rankings()

    def concurrent_writer(key: str) -> None:
        """Another writer changes the same published object before the rollback's retry."""
        payload = json.loads(world.get_object(Bucket=BUCKET, Key=key)["Body"].read())
        payload["concurrentMarker"] = key
        world.put_object(Bucket=BUCKET, Key=key, Body=json.dumps(payload).encode("utf-8"), ContentType="application/json")

    refused = _refuse_conditional_puts(monkeypatch, world, code=code, status=status, times=1, meanwhile=concurrent_writer)
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert len(refused) == 1
    assert _public_ids() == set()
    survivor = json.loads(world.get_object(Bucket=BUCKET, Key=refused[0])["Body"].read())
    assert survivor["concurrentMarker"] == refused[0]  # the other writer's change was kept: the retry rebuilt from the current object


@pytest.mark.parametrize(("code", "status"), [("PreconditionFailed", 412), ("ConditionalRequestConflict", 409)])
def test_a_published_result_that_keeps_refusing_the_conditional_write_is_not_reported_as_done(world, tmp_path, monkeypatch, code, status):
    """Every attempt is refused: the retries are bounded, nothing is overwritten, --execute and --verify fail, and a later run with S3 answering normally succeeds."""
    _backfill(world, tmp_path)
    _observe_all(world, monkeypatch)
    _build_rankings()
    keys = [item["Key"] for item in world.list_objects_v2(Bucket=BUCKET, Prefix="video-ranking/").get("Contents", ())]
    before = {key: world.get_object(Bucket=BUCKET, Key=key)["Body"].read() for key in keys}

    with monkeypatch.context() as patched:
        refused = _refuse_conditional_puts(patched, world, code=code, status=status, times=None)
        assert _run(tmp_path, "--execute", "--yes") == 1 and _run(tmp_path, "--verify") == 1
    assert refused and len(refused) <= PATCH_SHARD_MAX_ATTEMPTS * len(keys)  # bounded: no object is tried more often than that
    assert {key: world.get_object(Bucket=BUCKET, Key=key)["Body"].read() for key in keys} == before  # nothing was rewritten
    assert _public_ids() == set(IDS)
    assert _run(tmp_path, "--execute", "--yes") == 0 and _public_ids() == set()

"""F37 finding F-A on fake AWS (TEST-ONLY, moto): who wrote a stored start. The same time can be stored by the backfill, the history worker or the
completion lifecycle, so only the run id beside a copy proves it is the backfill's. The rollback removes proven copies only, keeps everything else, and
needs a person to resolve what cannot be attributed."""

from __future__ import annotations

import json
import types
from dataclasses import replace
from datetime import timedelta

import pytest
from botocore.exceptions import ReadTimeoutError

from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import Checkpoint, Ledger, rows_from_master_items, run_backfill
from stores import dynamodb_store
from stores.history_store import shard_for_video
from tests.f37_validation.pipeline_env import BUCKET, publish_manifest_from_master, run_daily_shards, yesterday_in_tokyo
from tests.f37_validation.test_backfill_reconciliation_on_moto import (  # noqa: F401  (the fixture and its helpers)
    IDS, RAW_START, START, _backfill, _everything, _items, _manifest, _rollback, _store, _youtube, world,
)
from tracking.tracking_manifest import ManifestEntry, S3TrackingManifestStore, deserialize_manifest, patch_shard, publish_tracking_manifest, serialize_manifest
from tracking.tracking_schedule import is_due_today

pytestmark = pytest.mark.usefixtures("frozen_clock")  # the tests build videos on fixed dates: the clock stands still on the day they were written against

TARGET = IDS[0]
OBSERVED = {"title": "t", "publishedAt": "2024-03-15T05:00:00Z", "viewCount": 5, "contentType": "live", "liveStatus": "completed",
            "actualStartTime": RAW_START}


def _args(tmp_path, ledger: str = "ledger.jsonl") -> list[str]:
    """The command line for one ledger, with test pacing."""
    return ["--ledger", str(tmp_path / ledger), "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]


def _run(tmp_path, *mode: str, ledger: str = "ledger.jsonl") -> int:
    """Exit code of one rollback command."""
    return rollback.main([*_args(tmp_path, ledger), *mode])


def _entries(world, video_id: str = TARGET) -> ManifestEntry:
    """The manifest entry of one video."""
    return {e.video_id: e for e in _store(world).read_shard(shard_for_video(video_id))}[video_id]


def _set_manifest(world, video_id: str, start: str | None, run: str | None) -> None:
    """Overwrite one manifest copy, as another writer would."""
    patch_shard(_store(world), shard_for_video(video_id), lambda entries: [
        replace(e, actual_start_at=start, actual_start_backfill_run=run) if e.video_id == video_id else e for e in entries])


def _unmarked(video_id: str = TARGET) -> bool:
    """Whether Video Master holds the start without any run id."""
    item = _items()[video_id]
    return item.get("actualStartAt") == START and "actualStartBackfillRun" not in item


def _accept(tmp_path, *video_ids: str, ledger: str = "ledger.jsonl") -> int:
    """Run --accept-kept for these videos."""
    path = tmp_path / "accept.json"
    path.write_text(json.dumps([{"videoId": v, "actualStartAt": START} for v in video_ids]), encoding="utf-8")
    return _run(tmp_path, "--accept-kept", str(path), "--yes", ledger=ledger)


# --- identical timestamps and overlapping writes ----------------------------------------------------------------------------------------------


def test_an_identical_start_stored_first_by_the_history_worker_stays_and_verification_passes(world, tmp_path, monkeypatch):
    """Switch on: the real worker stores the same YouTube start between the backfill's planning scan and its write. The refusal proves the value is
    the worker's: both copies stay, nothing needs review, and the rollback verifies."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    rows = rows_from_master_items(dynamodb_store.scan_video_actual_start_items())  # planned before the worker ran
    run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, yesterday_in_tokyo())
    assert _unmarked()
    summary = run_backfill(rows, execute=True, checkpoint=Checkpoint.load(tmp_path / "cp"), manifest_store=_store(world),
                           youtube_factory=lambda: object(), get_statistics=_youtube, write_start=dynamodb_store.set_video_actual_start,
                           ledger=Ledger(tmp_path / "ledger.jsonl"))
    assert summary["masterRejected"] == 1

    assert _run(tmp_path, "--execute", "--yes") == 0
    for _ in range(2):
        assert _run(tmp_path, "--verify") == 0

    assert _unmarked() and (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, None)
    assert all(_items()[v].get("actualStartAt") is None for v in IDS[1:])


def test_a_writer_storing_the_same_start_between_the_read_and_the_removal_wins(world, tmp_path):
    """The item changes from the backfill's copy to an unmarked identical one inside the rollback: the conditional removal refuses."""
    _backfill(world, tmp_path)

    def read(video_id):
        """Read, then let another writer replace the item."""
        stored = rollback.read_start(video_id)
        if video_id == TARGET:
            dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(video_id), actual_start_backfill_run=None)])
        return stored

    result = _rollback(world, tmp_path, read=read)

    assert result["status"].startswith("PARTIAL") and result["failed"] == 1 and _unmarked()
    again = _rollback(world, tmp_path)
    assert again["status"] == rollback.STATUS_NEEDS_REVIEW and again["unprovenVideos"][0]["videoId"] == TARGET and _unmarked()


def test_a_manifest_copy_replaced_between_the_read_and_the_patch_is_not_cleared(world, tmp_path):
    """The manifest patch checks ownership again on the entry it replaces."""
    _backfill(world, tmp_path)

    def patch(store, shard, apply):
        """Another writer saves an unmarked identical copy just before the patch."""
        if shard == shard_for_video(TARGET):
            _set_manifest(world, TARGET, START, None)
        return patch_shard(store, shard, apply)

    result = _rollback(world, tmp_path, patch=patch)

    assert result["status"].startswith("PARTIAL") and result["failed"] == 1
    assert (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, None)
    assert _run(tmp_path, "--verify") == 1


# --- delayed writes ---------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("place", ["videoMaster", "manifest"])
def test_an_unmarked_copy_written_after_the_rollback_is_kept_and_blocks_verification_until_accepted(world, tmp_path, capsys, place):
    """Identical time, no proof: neither --execute nor --verify touches it; --accept-kept records the decision and then the rollback verifies."""
    _backfill(world, tmp_path)
    assert _run(tmp_path, "--execute", "--yes") == 0
    if place == "videoMaster":
        dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=START)])
    else:
        _set_manifest(world, TARGET, START, None)
    before = _everything(world)

    assert _run(tmp_path, "--verify") == 1
    assert "cannot be attributed" in capsys.readouterr().out
    assert _run(tmp_path, "--execute", "--yes") == 1 and _everything(world) == before
    assert _accept(tmp_path, TARGET) == 0 and _everything(world) == before
    assert _run(tmp_path, "--verify") == 0
    ledger = (tmp_path / "ledger.jsonl").read_bytes()
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _everything(world) == before and (tmp_path / "ledger.jsonl").read_bytes() == ledger  # repeating changes nothing


def test_a_delayed_marked_copy_is_removed_even_after_the_video_was_accepted(world, tmp_path):
    """An acceptance covers unmarked copies only: a copy carrying this ledger's run id is still the backfill's."""
    _backfill(world, tmp_path)
    stale = dynamodb_store.get_video(TARGET)
    assert _run(tmp_path, "--execute", "--yes") == 0
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=START)])
    assert _accept(tmp_path, TARGET) == 0

    dynamodb_store.upsert_videos([stale])

    assert _run(tmp_path, "--verify") == 1
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _items()[TARGET].get("actualStartAt") is None


def test_a_history_worker_retry_never_turns_a_backfill_copy_into_an_unmarked_value(world, tmp_path, monkeypatch):
    """The retry recovers starts from the manifest. A copy carrying a run id is the backfill's, not an observation: writing it would lose the proof."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    day = yesterday_in_tokyo()
    no_start = {k: v for k, v in OBSERVED.items() if k != "actualStartTime"}

    class _DiesBeforeVideoMaster:
        """The shard's history is written; the process disappears before Video Master."""

        get_video = staticmethod(dynamodb_store.get_video)
        get_videos = staticmethod(dynamodb_store.get_videos)

        def upsert_videos(self, videos):
            """Disappear."""
            raise RuntimeError("process died")

    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, {TARGET: no_start}, day, video_master_store=_DiesBeforeVideoMaster())
    _backfill(world, tmp_path)

    def dies(store, shard, apply):
        """The rollback stops after Video Master, before this video's manifest shard."""
        if shard == shard_for_video(TARGET):
            raise KeyboardInterrupt
        return patch_shard(store, shard, apply)

    with pytest.raises(KeyboardInterrupt):
        _rollback(world, tmp_path, patch=dies)
    assert _items()[TARGET].get("actualStartAt") is None and _entries(world).actual_start_backfill_run

    run_daily_shards(world, monkeypatch, {TARGET: no_start}, day)  # the retry

    assert _items()[TARGET].get("actualStartAt") is None
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0


# --- lost confirmations beside another writer -------------------------------------------------------------------------------------------------


def test_a_lost_write_beside_an_identical_value_of_another_writer_is_ambiguous_and_preserved(world, tmp_path):
    """No answer, and an unmarked identical value is stored: the refusal was never recorded, so a person has to look. Nothing is removed."""

    def lost(video_id, start, run_id):
        """The other writer gets there first and the backfill's write is never answered."""
        if video_id == TARGET:
            dynamodb_store.set_video_live_status(video_id, "completed", start)
            raise ReadTimeoutError(endpoint_url="http://dynamodb.invalid")
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    _backfill(world, tmp_path, write_start=lost)

    assert _run(tmp_path, "--execute", "--yes") == 1 and _unmarked()
    assert _run(tmp_path, "--verify") == 1 and _unmarked()
    assert _accept(tmp_path, TARGET) == 0 and _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0 and _unmarked()


def test_a_value_whose_run_id_an_older_writer_dropped_is_preserved(world, tmp_path):
    """A confirmed write now without its id may be the backfill's, but it cannot be proven: preserved and reported."""
    _backfill(world, tmp_path)
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_backfill_run=None)])
    _set_manifest(world, TARGET, START, None)

    result = _rollback(world, tmp_path)

    assert result["status"] == rollback.STATUS_NEEDS_REVIEW and result["removed"] == len(IDS) - 1
    assert _unmarked() and _entries(world).actual_start_at == START


def test_one_refused_run_does_not_make_a_value_independent_when_another_run_never_answered(world, tmp_path):
    """Independence needs every attempt refused: an earlier unanswered attempt leaves the question open."""
    rows = rows_from_master_items(dynamodb_store.scan_video_actual_start_items())

    def unanswered(video_id, start, run_id):
        """Nothing is written and nothing is learned."""
        raise ReadTimeoutError(endpoint_url="http://dynamodb.invalid")

    _backfill(world, tmp_path, write_start=unanswered, max_batches=1)
    attempted = sorted(entry.video_id for entry in rollback.planned_entries(tmp_path / "ledger.jsonl"))[0]
    dynamodb_store.set_video_live_status(attempted, "completed", START)
    run_backfill(rows, execute=True, checkpoint=Checkpoint.load(tmp_path / "cp2"), manifest_store=_store(world), youtube_factory=lambda: object(),
                 get_statistics=_youtube, write_start=dynamodb_store.set_video_actual_start, ledger=Ledger(tmp_path / "ledger.jsonl"))
    entry = {e.video_id: e for e in rollback.planned_entries(tmp_path / "ledger.jsonl")}[attempted]
    assert len(entry.run_ids) == 2 and not entry.never_written

    result = _rollback(world, tmp_path)

    assert attempted in {item["videoId"] for item in result["unprovenVideos"]} and _unmarked(attempted)


# --- accepting ambiguous values ---------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("content", [
    "", "{}", "[]", "[1]", json.dumps([{"videoId": TARGET}]), json.dumps({"unprovenVideos": [{"videoId": TARGET, "actualStartAt": START}]}),
    json.dumps([{"videoId": "unknown", "actualStartAt": START}]), json.dumps([{"videoId": IDS[1], "actualStartAt": START}]),
    json.dumps([{"videoId": TARGET, "actualStartAt": START}, {"videoId": IDS[1], "actualStartAt": START}]),
])
def test_only_values_that_are_ambiguous_now_can_be_accepted(world, tmp_path, content):
    """All or nothing: an empty, malformed or unrelated list, or one naming a value that is not ambiguous, records nothing."""
    _backfill(world, tmp_path)
    _rollback(world, tmp_path)
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=START)])  # only TARGET is ambiguous
    (tmp_path / "accept.json").write_text(content, encoding="utf-8")
    ledger, data = (tmp_path / "ledger.jsonl").read_bytes(), _everything(world)

    assert _run(tmp_path, "--accept-kept", str(tmp_path / "accept.json"), "--yes") == 2

    assert (tmp_path / "ledger.jsonl").read_bytes() == ledger and _everything(world) == data


def test_a_new_backfill_attempt_ends_an_earlier_acceptance(world, tmp_path):
    """An acceptance answers a question about the copies seen then; writing again opens a new one."""
    _backfill(world, tmp_path)
    _rollback(world, tmp_path)
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=START)])
    assert _accept(tmp_path, TARGET) == 0
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=None)])
    publish_manifest_from_master(world)

    _backfill(world, tmp_path, retry_unavailable=True)

    entry = {e.video_id: e for e in rollback.planned_entries(tmp_path / "ledger.jsonl")}[TARGET]
    assert not entry.kept


# --- the run id travels with the start into the manifest --------------------------------------------------------------------------------------


def test_every_manifest_writer_carries_the_run_id_with_the_start(world, tmp_path, monkeypatch):
    """The backfill's mirror, its reconciliation of lost writes, a full publish and the history worker's patch all keep the proof."""
    _backfill(world, tmp_path, write_start=lambda v, s, r: (dynamodb_store.set_video_actual_start(v, s, r), (_ for _ in ()).throw(RuntimeError("lost")))[1]
              if v == TARGET else dynamodb_store.set_video_actual_start(v, s, r), max_batches=100)
    run = _items()[TARGET]["actualStartBackfillRun"]
    _backfill(world, tmp_path)  # reconciles the value whose answer was lost into the manifest
    assert (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, run)

    publish_manifest_from_master(world)
    assert _entries(world).actual_start_backfill_run == run
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, yesterday_in_tokyo())
    assert _entries(world).actual_start_backfill_run == run
    assert (_entries(world, "own").actual_start_backfill_run, _entries(world, IDS[1]).actual_start_backfill_run is not None) == (None, True)


@pytest.mark.parametrize("switch", ["true", None])
def test_the_history_worker_patch_mirrors_the_proof_in_both_directions(world, tmp_path, monkeypatch, switch):
    """The daily patch copies Video Master's run id with its start: it adds a missing one, and removes a stale one so another writer's value is
    never claimed."""
    _backfill(world, tmp_path)
    _set_manifest(world, TARGET, None, None)  # the proof is missing from the manifest
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(IDS[1]), actual_start_backfill_run=None)])  # now another writer's value ...
    assert _entries(world, IDS[1]).actual_start_backfill_run  # ... beside a stale proof
    if switch:
        monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", switch)

    no_start = {k: v for k, v in OBSERVED.items() if k != "actualStartTime"}
    run_daily_shards(world, monkeypatch, {TARGET: no_start, IDS[1]: OBSERVED}, yesterday_in_tokyo())

    run = _items()[TARGET]["actualStartBackfillRun"]
    assert (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, run)
    assert (_entries(world, IDS[1]).actual_start_at, _entries(world, IDS[1]).actual_start_backfill_run) == (START, None)


def test_an_observed_start_never_inherits_a_leftover_run_id(world, monkeypatch):
    """A run id left without its start (no current writer produces one) must not turn the worker's own observation into the backfill's: the run
    stops here before Video Master, so the manifest shows what the pre-write save stored; the next run stores it unmarked in Video Master too."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_backfill_run="leftover")])
    _set_manifest(world, TARGET, None, "leftover")
    day = yesterday_in_tokyo()

    class _DiesBeforeVideoMaster:
        """The pre-write manifest save and the history happen; Video Master does not."""

        get_video = staticmethod(dynamodb_store.get_video)
        get_videos = staticmethod(dynamodb_store.get_videos)

        def upsert_videos(self, videos):
            """Disappear."""
            raise RuntimeError("process died")

    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, day, video_master_store=_DiesBeforeVideoMaster())
    assert (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, None)

    run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, day)

    assert _unmarked() and _entries(world).actual_start_backfill_run is None


def test_an_older_manifest_without_the_column_reads_every_copy_as_unattributed(world):
    """A manifest written before this column existed deserializes; nothing in it can be claimed."""
    import io

    import pyarrow.parquet as parquet

    entry = ManifestEntry(video_id="v", creator_id="c", actual_start_at=START, actual_start_backfill_run="r")
    payload = serialize_manifest([entry])
    assert deserialize_manifest(payload) == [entry]
    table = parquet.read_table(io.BytesIO(payload)).drop_columns(["actualStartBackfillRun"])
    old = io.BytesIO()
    parquet.write_table(table, old)
    assert deserialize_manifest(old.getvalue()) == [replace(entry, actual_start_backfill_run=None)]


def test_a_full_publish_of_an_unmarked_value_stays_unmarked_and_is_never_cleared(world, tmp_path):
    """A value another writer owns reaches the manifest without an id, and no rollback run removes either copy."""

    def beaten(video_id, start, run_id):
        """The lifecycle stores the same start first."""
        if video_id == TARGET:
            dynamodb_store.set_video_live_status(video_id, "completed", start)
        return dynamodb_store.set_video_actual_start(video_id, start, run_id)

    _backfill(world, tmp_path, write_start=beaten)
    publish_tracking_manifest(dynamodb_store.load_videos(), _store(world))
    assert _entries(world).actual_start_backfill_run is None

    for _ in range(2):
        assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0

    assert _unmarked() and _entries(world).actual_start_at == START


# --- a history writer that holds the identical time on its own authority ----------------------------------------------------------------------


def _store_that_runs_first(method: str, action):
    """The real Video Master store (so the guarded put is used) that runs `action` once, just before the named call."""
    store = types.SimpleNamespace(**{name: getattr(dynamodb_store, name) for name in dir(dynamodb_store) if not name.startswith("__")})
    pending = [action]

    def hooked(*args, **kwargs):
        """Run the other writer once, then the real call."""
        if pending:
            pending.pop()()
        return getattr(dynamodb_store, method)(*args, **kwargs)

    setattr(store, method, hooked)
    return store


def _assert_preserved_and_ambiguous(world, tmp_path) -> None:
    """Both copies hold the time without a run id; the rollback keeps them, reports them and verifies only after a person accepted them."""
    assert _unmarked() and (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, None)
    assert _run(tmp_path, "--execute", "--yes") == 1 and _run(tmp_path, "--verify") == 1
    assert _unmarked() and _entries(world).actual_start_at == START
    assert _accept(tmp_path, TARGET) == 0 and _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _unmarked() and _entries(world).actual_start_at == START


@pytest.mark.parametrize("moment", ["get_video", "put_video_if_live_state_unchanged"])
def test_a_start_the_history_worker_observed_before_the_backfill_wrote_it_is_preserved(world, tmp_path, monkeypatch, moment):
    """The worker observes the time and saves it on the manifest; the backfill's write lands before the worker's read, or between its read and its
    guarded put. Two writers now hold the time, so the worker stores it without a run id and nothing is removed."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    seen = []

    def backfill_now():
        """The backfill, after the worker's observation is already on the manifest."""
        seen.append((_entries(world).actual_start_at, _entries(world).actual_start_backfill_run))
        _backfill(world, tmp_path)

    run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, yesterday_in_tokyo(),
                     video_master_store=_store_that_runs_first(moment, backfill_now))

    assert seen == [(START, None)]
    _assert_preserved_and_ambiguous(world, tmp_path)


class _DiesAtVideoMaster:
    """The shard's observation and history are written; the process disappears before Video Master."""

    get_video = staticmethod(dynamodb_store.get_video)
    get_videos = staticmethod(dynamodb_store.get_videos)

    def upsert_videos(self, videos):
        """Disappear."""
        raise RuntimeError("process died")


@pytest.mark.parametrize("retry_switch", ["true", None])
def test_a_retry_keeps_the_start_the_first_attempt_observed_even_after_the_backfill_wrote_it(world, tmp_path, monkeypatch, retry_switch):
    """The first attempt saved its observation and died; the backfill then wrote Video Master (its mirror leaves the existing manifest copy). The
    retry, with the switch on or off, never puts the backfill's run id on the worker's copy."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    day = yesterday_in_tokyo()
    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, day, video_master_store=_DiesAtVideoMaster())
    _backfill(world, tmp_path)
    assert _items()[TARGET]["actualStartBackfillRun"] and _entries(world).actual_start_backfill_run is None
    if retry_switch is None:
        monkeypatch.delenv("YOBI_ACTUAL_START_WRITES")

    run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, day)

    _assert_preserved_and_ambiguous(world, tmp_path)


def test_a_rollback_before_the_worker_runs_again_keeps_the_worker_s_manifest_copy(world, tmp_path, monkeypatch):
    """Same start of events, rollback first: Video Master's copy is provably the backfill's write and goes; the worker's copy stays for review."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    with pytest.raises(RuntimeError):
        run_daily_shards(world, monkeypatch, {TARGET: OBSERVED}, yesterday_in_tokyo(), video_master_store=_DiesAtVideoMaster())
    _backfill(world, tmp_path)

    assert _run(tmp_path, "--execute", "--yes") == 1

    assert _items()[TARGET].get("actualStartAt") is None
    assert (_entries(world).actual_start_at, _entries(world).actual_start_backfill_run) == (START, None)


@pytest.mark.parametrize("observed", [RAW_START, "2024-03-14T17:00:00Z"])
def test_an_observation_that_proves_nothing_new_leaves_the_backfill_value_removable(world, tmp_path, monkeypatch, observed):
    """The backfill's copy was visible before the worker observed the same time (that write came first), or the worker observed another time: the
    stored value keeps its proof and the rollback removes it. A wrong backfill value therefore stays removable."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    _backfill(world, tmp_path)

    run_daily_shards(world, monkeypatch, {TARGET: {**OBSERVED, "actualStartTime": observed}}, yesterday_in_tokyo())

    assert _items()[TARGET]["actualStartBackfillRun"] == _entries(world).actual_start_backfill_run is not None
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _items()[TARGET].get("actualStartAt") is None and _entries(world).actual_start_at is None


def test_a_different_observed_time_leaves_a_value_the_manifest_lacked_removable(world, tmp_path, monkeypatch):
    """The manifest held nothing and the worker observed another time than the one stored: only the backfill holds the stored time."""
    monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", "true")
    _backfill(world, tmp_path)
    _set_manifest(world, TARGET, None, None)

    run_daily_shards(world, monkeypatch, {TARGET: {**OBSERVED, "actualStartTime": "2024-03-14T17:00:00Z"}}, yesterday_in_tokyo())

    assert _items()[TARGET]["actualStartBackfillRun"]
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _items()[TARGET].get("actualStartAt") is None


def test_a_completion_observing_the_same_start_preserves_it(world, tmp_path):
    """The completion lifecycle reports the time the backfill already stored: Video Master loses the run id and the value stays."""
    _backfill(world, tmp_path)

    assert dynamodb_store.set_video_live_status(TARGET, "completed", START)

    assert _unmarked()
    assert _run(tmp_path, "--execute", "--yes") == 1 and _run(tmp_path, "--verify") == 1
    assert _unmarked()
    assert _accept(tmp_path, TARGET) == 0 and _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0


def test_a_value_changed_beside_this_ledger_s_run_id_is_preserved_and_blocks_verification(world, tmp_path, capsys):
    """Another time under the backfill's run id: not what the ledger records, so not removed, and not reported as done either."""
    _backfill(world, tmp_path)
    run = _items()[TARGET]["actualStartBackfillRun"]
    changed = "2024-03-14T17:00:00+00:00"
    dynamodb_store.upsert_videos([replace(dynamodb_store.get_video(TARGET), actual_start_at=changed)])

    assert _run(tmp_path, "--execute", "--yes") == 1
    assert f"stored value {changed}" in capsys.readouterr().out
    assert _run(tmp_path, "--verify") == 1
    assert (_items()[TARGET]["actualStartAt"], _items()[TARGET]["actualStartBackfillRun"]) == (changed, run)
    assert _entries(world).actual_start_at is None  # the manifest still held the recorded value with the run id: that one was the backfill's

    assert _accept(tmp_path, TARGET) == 0 and _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _items()[TARGET]["actualStartAt"] == changed


# --- the manifest's run id is only as good as what Video Master holds now ----------------------------------------------------------------------

NO_START = {k: v for k, v in OBSERVED.items() if k != "actualStartTime"}  # the worker observes nothing of its own about the start


def _copy(world) -> tuple[str | None, str | None]:
    """The manifest's (start, backfill run id) for TARGET."""
    return _entries(world).actual_start_at, _entries(world).actual_start_backfill_run


def _confirm() -> None:
    """The completion lifecycle independently reports the start the backfill stored."""
    assert dynamodb_store.set_video_live_status(TARGET, "completed", START)


def _worker_run(world, monkeypatch, switch, moment: str, action) -> None:
    """One real history worker run with `action` fired once at `moment` of TARGET's write: just before or just after its Video Master put, straight after
    the read of Video Master made for the manifest patch, or inside the manifest write that follows."""
    if switch:
        monkeypatch.setenv("YOBI_ACTUAL_START_WRITES", switch)
    else:
        monkeypatch.delenv("YOBI_ACTUAL_START_WRITES", raising=False)
    pending = [action]
    store = types.SimpleNamespace(**{name: getattr(dynamodb_store, name) for name in dir(dynamodb_store) if not name.startswith("__")})

    def put(video, **expected):
        """The real conditional put, with the other writer beside it."""
        if video.video_id == TARGET and moment == "before_worker_write" and pending:
            pending.pop()()
        landed = dynamodb_store.put_video_if_live_state_unchanged(video, **expected)
        if video.video_id == TARGET and moment == "after_worker_write" and landed and pending:
            pending.pop()()
        return landed

    store.put_video_if_live_state_unchanged = put

    def final_read(video_id):
        """The real strongly consistent read, with the other writer straight after it. Without a rejected put, TARGET's only one is the manifest patch's."""
        stored = dynamodb_store.get_video_consistent(video_id)
        if video_id == TARGET and moment == "after_final_read" and pending:
            pending.pop()()
        return stored

    store.get_video_consistent = final_read
    real_write = S3TrackingManifestStore.write_shard_if_version

    def write(self, shard, entries, *, version):
        """The real conditional shard write, with the other writer just ahead of it."""
        if shard == shard_for_video(TARGET) and moment == "during_manifest_write" and pending:
            pending.pop()()
        return real_write(self, shard, entries, version=version)

    with monkeypatch.context() as patched:
        patched.setattr(S3TrackingManifestStore, "write_shard_if_version", write)
        run_daily_shards(world, patched, {TARGET: NO_START}, yesterday_in_tokyo(), video_master_store=store)
    assert not pending, "the other writer never ran"


@pytest.mark.parametrize("switch", ["true", None])
@pytest.mark.parametrize("moment", ["before_worker_write", "after_worker_write", "during_manifest_write"])
def test_a_date_the_lifecycle_confirmed_around_the_worker_s_writes_survives_the_rollback(world, tmp_path, monkeypatch, switch, moment):
    """Up to its last look at Video Master the worker mirrors the removal itself. A removal after that leaves a stale id on the manifest, which the
    rollback must read as stale: it keeps the date, drops the id and lists the video for review."""
    _backfill(world, tmp_path)
    run = _items()[TARGET]["actualStartBackfillRun"]

    _worker_run(world, monkeypatch, switch, moment, _confirm)

    assert _unmarked()
    assert _copy(world) == (START, run if moment == "during_manifest_write" else None)
    if moment == "during_manifest_write":  # the id is stale on the manifest only: the rollback drops it, keeps the date and asks for a review
        assert _run(tmp_path, "--execute", "--yes") == 1
        assert _unmarked() and _copy(world) == (START, None)
    _assert_preserved_and_ambiguous(world, tmp_path)
    assert all(_items()[v].get("actualStartAt") is None and _entries(world, v).actual_start_at is None for v in IDS[1:])


@pytest.mark.parametrize("switch", ["true", None])
@pytest.mark.parametrize("moment", ["before_worker_write", "after_worker_write", "during_manifest_write"])
def test_a_rollback_around_the_worker_s_writes_is_not_undone_by_the_worker(world, tmp_path, monkeypatch, switch, moment):
    """No lifecycle confirmation: the backfill's value goes, and the worker's own writes never bring it or its run id back."""
    _backfill(world, tmp_path)
    codes: list[int] = []

    _worker_run(world, monkeypatch, switch, moment, lambda: codes.append(_run(tmp_path, "--execute", "--yes")))

    assert codes == [0]
    assert all(_items()[v].get("actualStartAt") is None and "actualStartBackfillRun" not in _items()[v] for v in IDS)
    assert all(_entries(world, v).actual_start_at is None and _entries(world, v).actual_start_backfill_run is None for v in IDS)
    assert _run(tmp_path, "--verify") == 0


@pytest.mark.parametrize("switch", ["true", None])
def test_an_unconfirmed_backfill_value_the_worker_has_rewritten_is_still_rolled_back(world, tmp_path, monkeypatch, switch):
    """Control: no other writer. The proof survives the worker's writes and both copies are removed."""
    _backfill(world, tmp_path)

    _worker_run(world, monkeypatch, switch, "after_worker_write", lambda: None)

    assert _copy(world) == (START, _items()[TARGET]["actualStartBackfillRun"])
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _items()[TARGET].get("actualStartAt") is None and _copy(world) == (None, None)


def test_a_confirmed_date_keeps_its_manifest_copy_and_loses_only_the_stale_run_id(world, tmp_path, capsys):
    """The manifest still carries the backfill's id for a date Video Master now holds on the lifecycle's authority. --reconcile writes nothing;
    --execute keeps the date."""
    _backfill(world, tmp_path)
    run = _items()[TARGET]["actualStartBackfillRun"]
    _confirm()
    before = _everything(world)

    assert _run(tmp_path, "--reconcile") == 1 and _everything(world) == before and _copy(world) == (START, run)
    capsys.readouterr()
    assert _run(tmp_path, "--execute", "--yes") == 1
    assert "manifestRunIdsDropped: 1" in capsys.readouterr().out
    assert _unmarked() and _copy(world) == (START, None)
    _assert_preserved_and_ambiguous(world, tmp_path)


@pytest.mark.parametrize("moment", ["after_read", "after_removal", "during_manifest_write"])
def test_a_confirmation_landing_inside_the_rollback_stops_it_for_that_video_and_keeps_the_date(world, tmp_path, capsys, moment):
    """The lifecycle confirms while the rollback is between its read, its removal and its manifest write: the date stays in both places, the conflict is
    reported, and the next run settles the stale metadata without removing anything."""
    _backfill(world, tmp_path)
    pending = [_confirm]

    def read(video_id):
        """Read, then the confirmation."""
        stored = rollback.read_start(video_id)
        if video_id == TARGET and moment == "after_read" and pending:
            pending.pop()()
        return stored

    def remove(video_id, value, run_id):
        """Remove, then the confirmation."""
        removed = rollback.remove_actual_start(video_id, value, run_id)
        if video_id == TARGET and moment == "after_removal" and pending:
            pending.pop()()
        return removed

    def patch(store, shard, apply):
        """The confirmation lands after the entries were decided and before the shard is written."""

        def late(entries):
            """Decide, then the confirmation."""
            result = apply(entries)
            if shard == shard_for_video(TARGET) and moment == "during_manifest_write" and pending:
                pending.pop()()
            return result

        return patch_shard(store, shard, late)

    first = _rollback(world, tmp_path, read=read, remove=remove, patch=patch)

    assert not pending
    assert first["status"] == rollback.STATUS_PARTIAL and first["failed"] == 1
    assert TARGET in capsys.readouterr().err
    assert _unmarked() and _entries(world).actual_start_at == START
    assert _run(tmp_path, "--execute", "--yes") == 1
    assert _unmarked() and _copy(world) == (START, None)
    assert all(_items()[v].get("actualStartAt") is None and _entries(world, v).actual_start_at is None for v in IDS[1:])
    _assert_preserved_and_ambiguous(world, tmp_path)


def test_an_unreadable_video_master_at_the_manifest_write_clears_nothing(world, tmp_path):
    """Without a current look at Video Master no manifest copy of that shard is touched; the next run finishes the rollback."""
    _backfill(world, tmp_path)
    reads: list[str] = []

    def read(video_id):
        """Answer the deciding read, fail the one made at the manifest write."""
        reads.append(video_id)
        if video_id == TARGET and reads.count(TARGET) > 1:
            raise RuntimeError("throttled")
        return rollback.read_start(video_id)

    first = _rollback(world, tmp_path, read=read)

    assert first["status"] == rollback.STATUS_PARTIAL and first["manifestFailed"] >= 1
    assert _entries(world).actual_start_at == START
    assert _run(tmp_path, "--execute", "--yes") == 0 and _run(tmp_path, "--verify") == 0
    assert _entries(world).actual_start_at is None


@pytest.mark.parametrize("switch", ["true", None])
@pytest.mark.parametrize("afterwards", ["rollback_again", "lifecycle_confirms", "next_observation"])
def test_a_stale_copy_the_worker_writes_after_a_rollback_is_caught_by_verify_and_never_taken_as_a_start(
    world, tmp_path, monkeypatch, capsys, switch, afterwards
):
    """The rollback removes the value after the worker's last read of Video Master, and the manifest lacked the copy: the rollback has no reason to write
    that shard, so nothing rejects the worker's write. The stale date and run id land after a rollback run that ended clean. Video Master stays empty,
    --verify refuses, and neither the rollback, nor a later confirmation, nor the next observation is misled by the copy."""
    _backfill(world, tmp_path)
    run = _items()[TARGET]["actualStartBackfillRun"]
    for video_id in IDS:
        if shard_for_video(video_id) == shard_for_video(TARGET):
            _set_manifest(world, video_id, None, None)  # the backfill's mirror never reached this shard
    codes: list[int] = []

    def roll_back():
        """The whole rollback, between the worker's last read and its manifest write."""
        assert _items()[TARGET]["actualStartBackfillRun"] == run and _copy(world) == (None, None)
        codes.append(_run(tmp_path, "--execute", "--yes"))
        assert "actualStartAt" not in _items()[TARGET]

    _worker_run(world, monkeypatch, switch, "after_final_read", roll_back)

    assert codes == [0]  # that run cannot see a write that has not happened yet
    assert "actualStartAt" not in _items()[TARGET] and "actualStartBackfillRun" not in _items()[TARGET]
    assert _copy(world) == (START, run)  # the stale copy did land
    capsys.readouterr()
    before = _everything(world)
    assert _run(tmp_path, "--verify") == 1 and "NOT VERIFIED" in capsys.readouterr().out
    assert _everything(world) == before

    if afterwards == "lifecycle_confirms":  # an independent confirmation now stands behind the date: only the stale id goes
        _confirm()
        assert _run(tmp_path, "--execute", "--yes") == 1
        assert _unmarked() and _copy(world) == (START, None)
        _assert_preserved_and_ambiguous(world, tmp_path)
        return
    if afterwards == "next_observation":  # Video Master is what the next write starts from: the copy is replaced, never read back as a start
        stored = dynamodb_store.get_video(TARGET)
        due = next(day for day in (yesterday_in_tokyo() + timedelta(days=n) for n in range(1, 40))
                   if is_due_today(TARGET, stored.published_at, stored.activity_state, day))
        run_daily_shards(world, monkeypatch, {TARGET: NO_START}, due)
        assert dynamodb_store.get_video(TARGET).last_checked_at.startswith(due.isoformat())  # it really was observed
    else:
        assert _run(tmp_path, "--execute", "--yes") == 0
    assert "actualStartAt" not in _items()[TARGET] and "actualStartBackfillRun" not in _items()[TARGET]
    assert _copy(world) == (None, None) and _run(tmp_path, "--verify") == 0
    assert all(_items()[v].get("actualStartAt") is None and _entries(world, v).actual_start_at is None for v in IDS[1:])

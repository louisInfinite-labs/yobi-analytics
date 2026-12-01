"""F37 finding F-B on fake AWS (TEST-ONLY, moto): the rollback accepts only a valid ledger of the same data, and --verify never succeeds while
evidence is missing."""

from __future__ import annotations

import json

import pytest

from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import Ledger, LedgerError
from stores import dynamodb_store
from tests.f37_validation.pipeline_env import BUCKET
from tests.f37_validation.test_backfill_reconciliation_on_moto import (  # noqa: F401  (the fixture and its helpers)
    IDS, START, _backfill, _everything, _items, _rollback, world,
)

MODES = ([], ["--reconcile"], ["--verify"], ["--execute", "--yes"])
TABLE = dynamodb_store.VIDEO_MASTER_TABLE
RUN = {"record": "run", "ledger": "f37-actual-start", "schema": 1, "runId": "r1", "historyBucket": BUCKET, "videoMasterTable": TABLE}
INTENT = {"videoId": "ls-000", "actualStartAt": START, "state": "intent", "runId": "r1"}


def _lines(*records) -> str:
    """JSON lines."""
    return "".join(json.dumps(record) + "\n" for record in records)


def _args(path) -> list[str]:
    """The command line for one file, with test pacing."""
    return ["--ledger", str(path), "--max-writes-per-second", "1000", "--max-reads-per-second", "1000"]


NOT_A_LEDGER = {
    "empty": "",
    "blank lines": "\n\n",
    "checkpoint": json.dumps({"manifestPending": {}, "manifestPendingRuns": {}, "settled": {}}),
    "checkpoint with a newline": json.dumps({"manifestPending": {}, "settled": {}}) + "\n",
    "report": json.dumps({"mode": "EXECUTE (writes)", "startsWritten": 3, "status": "COMPLETE"}, indent=2),
    "rollback report": json.dumps({"status": "COMPLETE", "unprovenVideos": []}, indent=2),
    "accept list": json.dumps([{"videoId": "ls-000", "actualStartAt": START}]),
    "unrelated json lines": _lines({"a": 1}, {"b": 2}),
    "plain text": "this is not a ledger\n",
    "records without a run record": _lines(INTENT),
    "run record cut off": json.dumps(RUN)[:40],
    "only a run record": _lines(RUN),
    "wrong ledger type": _lines({**RUN, "ledger": "something-else"}, INTENT),
    "unknown schema": _lines({**RUN, "schema": 2}, INTENT),
    "run record without a bucket": _lines({k: v for k, v in RUN.items() if k != "historyBucket"}, INTENT),
    "run record with an empty table": _lines({**RUN, "videoMasterTable": ""}, INTENT),
    "write without a run id": _lines(RUN, {k: v for k, v in INTENT.items() if k != "runId"}),
    "write of an unannounced run": _lines(RUN, {**INTENT, "runId": "r2"}),
    "outcome without its intent": _lines(RUN, {**INTENT, "state": "written"}),
    "rollback of a write never announced": _lines(RUN, INTENT, {"videoId": "ls-001", "actualStartAt": START, "state": "rolledBack"}),
    "unknown state": _lines(RUN, INTENT, {**INTENT, "state": "done"}),
    "start without an offset": _lines(RUN, {**INTENT, "actualStartAt": "2024-03-14T16:30:00"}),
    "start that is not a time": _lines(RUN, {**INTENT, "actualStartAt": "yesterday"}),
    "empty video id": _lines(RUN, {**INTENT, "videoId": ""}),
    "missing field": _lines(RUN, {"videoId": "ls-000", "state": "intent", "runId": "r1"}),
    "damaged middle line": _lines(RUN) + "{broken\n" + _lines(INTENT),
    "runs against different data": _lines(RUN, INTENT, {**RUN, "runId": "r2", "historyBucket": "another-bucket"}),
    "run announced twice differently": _lines(RUN, INTENT, {**RUN, "videoMasterTable": "OtherTable"}),
}


@pytest.mark.parametrize("name", sorted(NOT_A_LEDGER))
def test_a_file_that_is_not_a_usable_ledger_is_refused_in_every_mode(world, tmp_path, capsys, name):
    """Exit 2 with the reason, nothing read from or written to the data, the file untouched, and never the word VERIFIED."""
    path = tmp_path / "input.jsonl"
    path.write_text(NOT_A_LEDGER[name], encoding="utf-8", newline="")
    before = _everything(world)
    for mode in MODES:
        assert rollback.main([*_args(path), *mode]) == 2, mode
    output = capsys.readouterr().out
    assert "cannot be used" in output and "VERIFIED" not in output
    assert path.read_text(encoding="utf-8") == NOT_A_LEDGER[name] and _everything(world) == before


@pytest.mark.parametrize("kind", ["missing", "directory", "binary"])
def test_a_missing_file_a_directory_or_binary_data_is_refused(world, tmp_path, kind):
    """Nothing that is not a readable text ledger is evidence."""
    path = tmp_path / "input"
    if kind == "directory":
        path.mkdir()
    elif kind == "binary":
        path.write_bytes(b"PAR1\x00\xff\xfe" * 20)
    for mode in MODES:
        assert rollback.main([*_args(path), *mode]) == 2


def test_the_real_checkpoint_and_report_of_a_run_are_refused(world, tmp_path, capsys):
    """The files that sit next to the ledger, as the finding reproduced it: every backfilled value is still stored and nothing says VERIFIED."""
    _backfill(world, tmp_path)
    report = tmp_path / "report.json"
    assert rollback.main([*_args(tmp_path / "ledger.jsonl"), "--reconcile", "--report-file", str(report)]) == 0
    capsys.readouterr()
    for path in (tmp_path / "ledger.jsonl.checkpoint", report):
        assert path.exists() and rollback.main([*_args(path), "--verify"]) == 2
    assert "VERIFIED" not in capsys.readouterr().out
    assert all(_items()[v]["actualStartAt"] == START for v in IDS)


@pytest.mark.parametrize("change", [{"historyBucket": "another-bucket"}, {"videoMasterTable": "OtherTable"}])
def test_a_ledger_of_other_data_proves_nothing_here(world, tmp_path, capsys, change):
    """A ledger of another bucket or table finds none of its values here: that must never read as a finished rollback."""
    path = tmp_path / "other.jsonl"
    path.write_text(_lines({**RUN, **change}, INTENT, {**INTENT, "state": "written"}, {"videoId": "ls-000", "actualStartAt": START, "state": "rolledBack"}),
                    encoding="utf-8")
    before = _everything(world)
    for mode in (["--reconcile"], ["--verify"], ["--execute", "--yes"]):
        assert rollback.main([*_args(path), *mode]) == 2
    assert "another history bucket or Video Master table" in capsys.readouterr().out and _everything(world) == before


def test_verification_needs_a_recorded_rollback_even_when_nothing_is_stored(world, tmp_path, capsys):
    """Nothing landed, so nothing is stored; without a recorded --execute there is still no evidence of a rollback."""

    def throttled(video_id, start, run_id):
        """Refuse before anything is written."""
        raise RuntimeError("ThrottlingException")

    _backfill(world, tmp_path, write_start=throttled, max_batches=1)
    args = _args(tmp_path / "ledger.jsonl")
    assert rollback.main([*args, "--verify"]) == 1
    assert "no recorded rollback" in capsys.readouterr().out
    assert rollback.main([*args, "--execute", "--yes"]) == 0 and rollback.main([*args, "--verify"]) == 0


def test_verification_refuses_when_a_value_cannot_be_read(world, tmp_path, monkeypatch):
    """A failed read is missing evidence."""
    _backfill(world, tmp_path)
    args = _args(tmp_path / "ledger.jsonl")
    assert rollback.main([*args, "--execute", "--yes"]) == 0 and rollback.main([*args, "--verify"]) == 0

    def unreadable(video_id, **kwargs):
        """The table cannot be read."""
        raise RuntimeError("AccessDeniedException")

    monkeypatch.setattr(rollback, "read_start", unreadable)
    real = rollback.run_rollback
    monkeypatch.setattr(rollback, "run_rollback", lambda entries, **kwargs: real(entries, read=unreadable, **kwargs))
    assert rollback.main([*args, "--verify"]) == 1


def test_an_unfinished_last_line_blocks_verification_until_execute_repairs_it(world, tmp_path, capsys):
    """A cut-off line is missing evidence; --execute repairs it even when there is nothing else to do."""
    _backfill(world, tmp_path)
    path = tmp_path / "ledger.jsonl"
    args = _args(path)
    assert rollback.main([*args, "--execute", "--yes"]) == 0
    with path.open("a", encoding="utf-8") as handle:
        handle.write('{"videoId": "ls-0')
    capsys.readouterr()

    assert rollback.main([*args, "--verify"]) == 1
    assert "last line is unfinished" in capsys.readouterr().out
    assert rollback.main([*args, "--execute", "--yes"]) == 0 and rollback.main([*args, "--verify"]) == 0


@pytest.mark.parametrize("name", ["checkpoint", "plain text", "records without a run record", "runs against different data"])
def test_the_backfill_refuses_to_write_into_a_file_that_is_not_its_ledger(world, tmp_path, monkeypatch, name):
    """The wrong --ledger stops the backfill before it asks YouTube or writes anything."""
    path = tmp_path / "wrong.jsonl"
    path.write_text(NOT_A_LEDGER[name], encoding="utf-8", newline="")
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: pytest.fail("YouTube must not be reached"))
    before = _everything(world)

    code = backfill.main(["--execute", "--yes", "--writers-deployed", "--ledger", str(path), "--checkpoint", str(tmp_path / "cp.json")])

    assert code == 2 and _everything(world) == before and path.read_text(encoding="utf-8") == NOT_A_LEDGER[name]


def test_a_run_may_not_append_to_the_ledger_of_other_data(world, tmp_path):
    """One ledger, one target."""
    path = tmp_path / "ledger.jsonl"
    path.write_text(_lines({**RUN, "historyBucket": "another-bucket"}, INTENT), encoding="utf-8")
    with pytest.raises(LedgerError):
        _backfill(world, tmp_path)
    assert all(_items()[v].get("actualStartAt") is None for v in IDS)


def test_each_run_announces_itself_and_its_data_before_it_writes(world, tmp_path):
    """The identity and target evidence the rollback requires is written by the backfill itself, one record per run, ahead of the first intent."""
    _backfill(world, tmp_path, max_batches=1, batch_size=1)
    _backfill(world, tmp_path, max_batches=1, batch_size=1)
    records = [json.loads(line) for line in (tmp_path / "ledger.jsonl").read_text(encoding="utf-8").splitlines()]
    runs = [r for r in records if r.get("record") == "run"]
    assert len(runs) == 2 and records[0] == runs[0] and len({r["runId"] for r in runs}) == 2
    assert {(r["historyBucket"], r["videoMasterTable"], r["ledger"], r["schema"]) for r in runs} == {(BUCKET, TABLE, "f37-actual-start", 1)}
    assert Ledger.load(tmp_path / "ledger.jsonl").targets == {(BUCKET, TABLE)}

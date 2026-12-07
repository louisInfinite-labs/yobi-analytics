"""F37 file safety of the backfill and rollback tools on fake AWS (TEST-ONLY, moto): no output may replace evidence or progress, two runs may not use
one run's files at once, a killed run leaves nothing behind, and a file that is not a checkpoint is refused before any data is read."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path

import pytest

from scripts.backfill import backfill_video_actual_start as backfill
from scripts.backfill import rollback_video_actual_start as rollback
from scripts.backfill.backfill_video_actual_start import Checkpoint, CheckpointError, FileInUseError, Ledger, exclusive_use, overwrite_refusal
from stores import dynamodb_store
from stores.history_store import shard_for_video
from tests.f37_validation.test_backfill_reconciliation_on_moto import (  # noqa: F401  (the fixture and its helpers)
    IDS, START, _backfill, _everything, _items, _manifest, _rollback, _store, world,
)
from tests.f37_validation.test_rollback_evidence_on_moto import INTENT, RUN, _args, _lines
from tracking.tracking_manifest import patch_shard

pytestmark = pytest.mark.usefixtures("no_waiting_time")  # these test what the rollback removes and checks, not its waiting time

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKPOINT = {"settled": {"ls-001": "unavailable"}, "manifestPending": {}, "manifestPendingRuns": {}}
REPORT = {"status": "COMPLETE", "startsWritten": 3}
BACKFILL_FLAGS = ["--execute", "--yes", "--writers-deployed"]


def _files(folder) -> dict[str, bytes]:
    """Every file of the folder, by name."""
    return {path.name: path.read_bytes() for path in folder.iterdir() if path.is_file()}


# --- a report replaces only an earlier report --------------------------------------------------------------------------------------------------

NOT_REPLACEABLE = {
    "checkpoint": json.dumps(CHECKPOINT),
    "checkpoint that also has a status": json.dumps({**CHECKPOINT, "status": "COMPLETE"}),
    "older checkpoint": json.dumps({"settled": {}, "manifestPending": {}}),
    "list of reviewed values": json.dumps([{"videoId": "ls-000", "actualStartAt": START}]),
    "json without a status": json.dumps({"a": 1}),
    "status that is not text": json.dumps({"status": 3}),
    "plain text": "notes I wrote by hand\n",
    "source code": "def main():\n    pass\n",
    "binary data": "\u0000\u0001",
}
REPLACEABLE = {"an earlier report": json.dumps(REPORT), "an empty file": "", "blank lines": "\n\n"}


@pytest.mark.parametrize("name", sorted(NOT_REPLACEABLE))
def test_a_report_never_replaces_a_file_that_is_not_a_report(tmp_path, name):
    """Checkpoints, review lists and unrelated files are refused with a reason, and left as they were."""
    target = tmp_path / "x.json"
    target.write_text(NOT_REPLACEABLE[name], encoding="utf-8")
    reason = overwrite_refusal(tmp_path / "ledger.jsonl", {}, report=target)
    assert reason and reason.startswith("--report-file ") and target.read_text(encoding="utf-8") == NOT_REPLACEABLE[name]
    assert ("checkpoint" in reason) == ("checkpoint" in name)  # a checkpoint is named as one, whatever else the file holds


@pytest.mark.parametrize("name", sorted(REPLACEABLE))
def test_a_report_may_replace_an_earlier_report_or_an_empty_file(tmp_path, name):
    """Control: the usual reuse of one report name stays possible, as does a file made beforehand."""
    target = tmp_path / "x.json"
    target.write_text(REPLACEABLE[name], encoding="utf-8")
    assert overwrite_refusal(tmp_path / "ledger.jsonl", {}, report=target) is None
    assert overwrite_refusal(tmp_path / "ledger.jsonl", {}, report=tmp_path / "absent.json") is None


def test_a_report_may_not_be_a_file_the_run_reads_or_locks(tmp_path):
    """Even a file that would pass as an earlier report (or as an empty file) is refused when the run itself reads or locks it."""
    ledger, kept = tmp_path / "ledger.jsonl", tmp_path / "kept.json"
    kept.write_text(json.dumps(REPORT), encoding="utf-8")
    assert "same file" in overwrite_refusal(ledger, {}, report=kept, reserved={"--accept-kept": kept})
    for lock in (backfill.lock_file_for(ledger), backfill.lock_file_for(tmp_path / "cp.json")):
        lock.write_bytes(b"")
        assert "same file" in overwrite_refusal(ledger, {"--checkpoint": tmp_path / "cp.json"}, report=lock)
    assert overwrite_refusal(ledger, {"--checkpoint": tmp_path / "cp.json"}, report=tmp_path / "report.json") is None  # control


def test_a_report_cannot_be_a_directory(tmp_path):
    """A folder is not a file to replace."""
    assert "not a file" in overwrite_refusal(tmp_path / "ledger.jsonl", {}, report=tmp_path)


@pytest.mark.parametrize("target", ["checkpoint.json", "kept.json", "ledger.jsonl.lock", "other.txt"])
@pytest.mark.parametrize("mode", [[], ["--reconcile"], ["--verify"], ["--execute", "--yes"], ["--accept-kept", "KEPT", "--yes"]])
def test_the_rollback_refuses_a_report_over_any_file_that_is_not_a_report(world, tmp_path, mode, target):
    """No rollback mode may write its report over a checkpoint, the review list it reads, its own lock file or an unrelated file."""
    _backfill(world, tmp_path)
    (tmp_path / "checkpoint.json").write_text(json.dumps(CHECKPOINT), encoding="utf-8")
    (tmp_path / "kept.json").write_text(json.dumps([{"videoId": IDS[0], "actualStartAt": START}]), encoding="utf-8")
    (tmp_path / "other.txt").write_text("keep me", encoding="utf-8")
    if target == "ledger.jsonl.lock":
        (tmp_path / target).write_text("x", encoding="utf-8")
    mode = [str(tmp_path / "kept.json") if part == "KEPT" else part for part in mode]
    before, files = _everything(world), _files(tmp_path)

    code = rollback.main([*_args(tmp_path / "ledger.jsonl"), *mode, "--report-file", str(tmp_path / target)])

    assert code == 2 and _everything(world) == before and _files(tmp_path) == files


@pytest.mark.parametrize("flags", [[], ["--probe-only", "--yes"], BACKFILL_FLAGS])
def test_a_backfill_never_writes_its_report_over_its_checkpoint(world, tmp_path, monkeypatch, flags):
    """A dry run reads the checkpoint, a probe ignores it and an executing run saves it: in every mode the report may not be that file."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: pytest.fail("YouTube must not be reached"))
    (tmp_path / "cp.json").write_text(json.dumps(CHECKPOINT), encoding="utf-8")
    files = _files(tmp_path)
    code = backfill.main([*flags, "--ledger", str(tmp_path / "ledger.jsonl"), "--checkpoint", str(tmp_path / "cp.json"),
                          "--report-file", str(tmp_path / "cp.json")])
    assert code == 2 and _files(tmp_path) == files


def test_a_backfill_report_may_not_be_a_file_that_is_not_a_report(world, tmp_path, monkeypatch):
    """Not only the checkpoint: any unrelated existing file is refused too."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: pytest.fail("YouTube must not be reached"))
    (tmp_path / "notes.txt").write_text("keep me", encoding="utf-8")
    assert backfill.main(["--ledger", str(tmp_path / "l.jsonl"), "--report-file", str(tmp_path / "notes.txt")]) == 2
    assert (tmp_path / "notes.txt").read_text(encoding="utf-8") == "keep me"


# --- a file that is not a checkpoint is refused before any data is read -------------------------------------------------------------------------

MALFORMED = {
    "empty": "",
    "not json": "{broken",
    "a list": json.dumps([1, 2]),
    "a number": "3",
    "a ledger": _lines(RUN, INTENT),
    "a report": json.dumps(REPORT),
    "a rollback report": json.dumps({"status": "COMPLETE", "unprovenVideos": []}),
    "missing the settled ids": json.dumps({"manifestPending": {}}),
    "missing the pending starts": json.dumps({"settled": {}}),
    "an unknown key": json.dumps({**CHECKPOINT, "extra": {}}),
    "settled is a list": json.dumps({**CHECKPOINT, "settled": ["a"]}),
    "settled holds a number": json.dumps({**CHECKPOINT, "settled": {"a": 1}}),
    "pending runs is text": json.dumps({**CHECKPOINT, "manifestPendingRuns": "r1"}),
    "null": "null",
}


@pytest.mark.parametrize("name", sorted(MALFORMED))
def test_a_malformed_checkpoint_is_refused_by_the_loader(tmp_path, name):
    """The loader raises a named error, never a traceback or a silent fresh start."""
    path = tmp_path / "cp.json"
    path.write_text(MALFORMED[name], encoding="utf-8")
    with pytest.raises(CheckpointError):
        Checkpoint.load(path)


def test_a_binary_file_or_a_directory_is_not_a_checkpoint(tmp_path):
    """Undecodable bytes and a folder give the same error."""
    (tmp_path / "bin").write_bytes(b"\xff\xfe\x00\x80")
    for path in (tmp_path / "bin", tmp_path):
        with pytest.raises(CheckpointError):
            Checkpoint.load(path)


@pytest.mark.parametrize("flags", [[], BACKFILL_FLAGS])
@pytest.mark.parametrize("name", ["empty", "a ledger", "a report", "an unknown key", "not json"])
def test_the_backfill_refuses_a_malformed_checkpoint_before_reading_any_data(world, tmp_path, monkeypatch, name, flags):
    """No Video Master scan, no YouTube client, no write: the run stops at the file."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: pytest.fail("YouTube must not be reached"))
    monkeypatch.setattr(backfill, "scan_catalog_items", lambda *a, **k: pytest.fail("Video Master must not be read"))
    (tmp_path / "cp.json").write_text(MALFORMED[name], encoding="utf-8")
    before, files = _everything(world), _files(tmp_path)

    code = backfill.main([*flags, "--ledger", str(tmp_path / "other.jsonl"), "--checkpoint", str(tmp_path / "cp.json")])

    after = _files(tmp_path)
    assert code == 2 and _everything(world) == before
    assert {name: data for name, data in after.items() if name in files} == files and all(name.endswith(".lock") for name in after.keys() - files.keys())


def test_an_older_checkpoint_without_the_run_map_still_loads_and_resumes(world, tmp_path):
    """A file of an earlier version has the two original maps only: it is read, honoured and saved again with the new map."""
    path = tmp_path / "ledger.jsonl.checkpoint"
    path.write_text(json.dumps({"settled": {IDS[1]: "unavailable"}, "manifestPending": {}}), encoding="utf-8")
    assert Checkpoint.load(path).manifest_pending_runs == {}

    summary = _backfill(world, tmp_path)

    assert summary["status"].startswith("COMPLETE") and _items()[IDS[1]].get("actualStartAt") is None  # the settled id was not requested
    assert all(_items()[video_id].get("actualStartAt") == START for video_id in IDS if video_id != IDS[1])
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"settled", "manifestPending", "manifestPendingRuns"}


def test_a_value_mirrored_from_an_older_checkpoint_takes_its_proof_from_video_master(world, tmp_path):
    """An older file cannot say which run wrote a pending start, but Video Master can: the manifest copy mirrors what is stored there, run id
    included, so a rollback removes both copies and none is left behind."""
    _backfill(world, tmp_path)
    for shard in {shard_for_video(video_id) for video_id in IDS}:  # the manifest forgets the copies, as if the run had stopped before mirroring them
        patch_shard(_store(world), shard, lambda entries: [replace(e, actual_start_at=None, actual_start_backfill_run=None) if e.video_id in IDS else e for e in entries])
    older = {"settled": {}, "manifestPending": {video_id: START for video_id in IDS}}
    (tmp_path / "ledger.jsonl.checkpoint").write_text(json.dumps(older), encoding="utf-8")

    _backfill(world, tmp_path)  # flushes the pending starts
    assert all(_manifest(world)[video_id] == START for video_id in IDS)

    result = _rollback(world, tmp_path)

    assert result["status"] == rollback.STATUS_COMPLETE and not result["unprovenVideos"]
    assert all(_items()[video_id].get("actualStartAt") is None for video_id in IDS)
    assert all(_manifest(world)[video_id] is None for video_id in IDS)


def test_a_save_that_fails_leaves_the_earlier_checkpoint_whole(tmp_path, monkeypatch):
    """The file is replaced in one step: an interrupted save leaves the old content, never half of the new."""
    path = tmp_path / "cp.json"
    first = Checkpoint(settled={"a": "unavailable"}, path=path)
    first.save()
    old = path.read_bytes()
    first.settled["b"] = "unavailable"
    monkeypatch.setattr(backfill.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        first.save()
    assert path.read_bytes() == old and Checkpoint.load(path).settled == {"a": "unavailable"}


def test_a_leftover_temporary_file_of_a_killed_save_is_replaced_by_the_next_save(tmp_path):
    """Half-written temporary content never reaches the checkpoint."""
    path = tmp_path / "cp.json"
    path.with_suffix(".json.tmp").write_text("{half", encoding="utf-8")
    Checkpoint(settled={"a": "unavailable"}, path=path).save()
    assert Checkpoint.load(path).settled == {"a": "unavailable"}


# --- two runs may not use one run's files at once ----------------------------------------------------------------------------------------------


def _holder(path: Path) -> subprocess.Popen:
    """A separate process that holds the lock of `path` until it is told to stop or is killed."""
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from scripts.backfill.backfill_video_actual_start import exclusive_use\n"
        "with exclusive_use({'--ledger': Path(sys.argv[1])}):\n"
        "    print('held', flush=True)\n"
        "    sys.stdin.readline()\n"
    )
    process = subprocess.Popen([sys.executable, "-c", code, str(path)], cwd=REPO_ROOT, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert process.stdout.readline().strip() == "held"
    return process


@pytest.mark.parametrize("mode", [["--execute", "--yes"], ["--verify"], ["--accept-kept", "KEPT", "--yes"]])
def test_a_rollback_refuses_a_ledger_that_another_process_is_using(world, tmp_path, capsys, mode):
    """Executing, verifying and accepting all need the ledger to themselves; nothing is read or written."""
    _backfill(world, tmp_path)
    (tmp_path / "kept.json").write_text("[]", encoding="utf-8")
    mode = [str(tmp_path / "kept.json") if part == "KEPT" else part for part in mode]
    ledger = tmp_path / "ledger.jsonl"
    before, data = _everything(world), ledger.read_bytes()

    with exclusive_use({"--ledger": ledger}):
        assert rollback.main([*_args(ledger), *mode]) == 2
    assert "in use by another" in capsys.readouterr().out
    assert _everything(world) == before and ledger.read_bytes() == data
    assert rollback.main([*_args(ledger), "--verify"]) == 1  # free again: it runs (and finds the values still stored)


@pytest.mark.parametrize("mode", [[], ["--reconcile"]])
def test_a_read_only_look_does_not_need_the_ledger_to_itself(world, tmp_path, capsys, mode):
    """The dry run and the reconciliation change nothing, so a running backfill does not block them."""
    _backfill(world, tmp_path)
    ledger = tmp_path / "ledger.jsonl"
    with exclusive_use({"--ledger": ledger}):
        assert rollback.main([*_args(ledger), *mode]) in (0, 1)
    assert "in use" not in capsys.readouterr().out


def test_the_ledger_is_held_whatever_its_spelling(world, tmp_path, capsys):
    """Another path, case or link of the same file is the same lock."""
    _backfill(world, tmp_path)
    (tmp_path / "sub").mkdir()
    with exclusive_use({"--ledger": tmp_path / "ledger.jsonl"}):
        assert rollback.main([*_args(tmp_path / "sub" / ".." / "ledger.jsonl"), "--execute", "--yes"]) == 2
    assert "in use by another" in capsys.readouterr().out


def test_the_ledger_is_held_through_a_link_or_another_case(world, tmp_path, capsys):
    """A symbolic link, or the other case on a file system that ignores case, names the same ledger and so the same lock."""
    _backfill(world, tmp_path)
    ledger, aliases = tmp_path / "ledger.jsonl", []
    try:
        (tmp_path / "link.jsonl").symlink_to(ledger)
        aliases.append(tmp_path / "link.jsonl")
    except (OSError, NotImplementedError):
        pass
    if (tmp_path / "LEDGER.JSONL").exists():
        aliases.append(tmp_path / "LEDGER.JSONL")
    if not aliases:
        pytest.skip("this system has neither symbolic links for us nor a case-insensitive file system")
    for alias in aliases:
        with exclusive_use({"--ledger": ledger}):
            assert rollback.main([*_args(alias), "--execute", "--yes"]) == 2
        assert "in use by another" in capsys.readouterr().out


def test_a_backfill_refuses_a_ledger_or_a_checkpoint_that_another_process_is_using(world, tmp_path, monkeypatch, capsys):
    """Either file: two runs with one ledger, or two with one checkpoint, would interleave their records and progress."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: pytest.fail("YouTube must not be reached"))
    monkeypatch.setattr(backfill, "scan_catalog_items", lambda *a, **k: pytest.fail("Video Master must not be read"))
    held = {"the ledger": tmp_path / "l.jsonl", "the checkpoint": tmp_path / "cp.json"}
    for what, path in held.items():
        with exclusive_use({what: path}):
            code = backfill.main([*BACKFILL_FLAGS, "--ledger", str(tmp_path / "l.jsonl"), "--checkpoint", str(tmp_path / "cp.json")])
        assert code == 2 and "in use by another" in capsys.readouterr().out
    assert not (tmp_path / "l.jsonl").exists() and not (tmp_path / "cp.json").exists()


def test_two_backfills_started_together_run_one_and_refuse_the_other(world, tmp_path, monkeypatch, capsys):
    """The second process is turned away while the first is running, and the first finishes undisturbed."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: object())
    started, release, results = threading.Event(), threading.Event(), {}

    def slow_run(rows, **kwargs):
        """A run that stays inside the lock until released."""
        started.set()
        assert release.wait(30)
        return {"status": "COMPLETE", "masterWritesPlannedMax": 0}

    monkeypatch.setattr(backfill, "run_backfill", slow_run)
    argv = [*BACKFILL_FLAGS, "--ledger", str(tmp_path / "l.jsonl"), "--checkpoint", str(tmp_path / "cp.json")]
    first = threading.Thread(target=lambda: results.update(first=backfill.main(argv)))
    first.start()
    assert started.wait(30)
    try:
        assert backfill.main(argv) == 2
        assert backfill.main([*argv[:-1], str(tmp_path / "another.json")]) == 2  # the same ledger with another checkpoint
        assert backfill.main([*argv[:3], "--ledger", str(tmp_path / "another.jsonl"), "--checkpoint", str(tmp_path / "cp.json")]) == 2  # and the reverse
    finally:
        release.set()
        first.join(30)
    assert results == {"first": 0} and capsys.readouterr().out.count("in use by another") == 3
    assert backfill.main(argv) == 0  # the lock was let go


def test_a_killed_process_leaves_no_lock_behind(tmp_path):
    """The lock belongs to the process: when it is killed the next run starts at once, with the old lock file still lying there."""
    ledger = tmp_path / "ledger.jsonl"
    process = _holder(ledger)
    try:
        with pytest.raises(FileInUseError):
            with exclusive_use({"--ledger": ledger}):
                pass
    finally:
        process.kill()
        process.wait(30)
    assert backfill.lock_file_for(ledger).exists()
    for _ in range(100):  # Windows lets go of a killed process's lock a few milliseconds after the process is reported gone
        try:
            with exclusive_use({"--ledger": ledger}):
                return
        except FileInUseError:
            time.sleep(0.05)
    pytest.fail("the lock of a killed process was still held after five seconds")


def test_a_lock_that_cannot_be_made_is_a_refusal_not_a_traceback(tmp_path):
    """A folder that does not exist: the run is refused with the same error."""
    with pytest.raises(FileInUseError):
        with exclusive_use({"--ledger": tmp_path / "missing" / "ledger.jsonl"}):
            pass


def test_the_lock_is_released_when_the_run_fails(tmp_path):
    """An exception inside the block does not keep the file."""
    ledger = tmp_path / "ledger.jsonl"
    with pytest.raises(RuntimeError):
        with exclusive_use({"--ledger": ledger}):
            raise RuntimeError("boom")
    with exclusive_use({"--ledger": ledger}):
        pass


# --- a duplicate run ---------------------------------------------------------------------------------------------------------------------------


def test_a_duplicate_run_one_after_the_other_adds_no_write_and_keeps_every_ledger_line(world, tmp_path):
    """The same plan run twice writes each video once; the second run only adds its own run record."""
    _backfill(world, tmp_path)
    ledger = tmp_path / "ledger.jsonl"
    first_lines = ledger.read_text(encoding="utf-8").splitlines()
    before = _everything(world)

    second = _backfill(world, tmp_path)

    assert second["startsWritten"] == 0 and _everything(world) == before
    lines = ledger.read_text(encoding="utf-8").splitlines()
    assert lines[: len(first_lines)] == first_lines and len(lines) == len(first_lines) + 1 and json.loads(lines[-1])["record"] == "run"
    assert len(Ledger.load(ledger).run_ids) == 2


# --- writers during the rollback ---------------------------------------------------------------------------------------------------------------


def _argv(tmp_path, *mode):
    """The rollback command line for the run's ledger."""
    return [*_args(tmp_path / "ledger.jsonl"), *mode]


def _with_removal(monkeypatch, hook):
    """Run the rollback's removals through `hook(video_id, value, run_id)`; returns a function that puts the real ones back."""
    real_run = rollback.run_rollback
    monkeypatch.setattr(rollback, "run_rollback", lambda *args, **kwargs: real_run(*args, **{**kwargs, "remove": hook}))
    return lambda: monkeypatch.setattr(rollback, "run_rollback", real_run)


def test_a_stale_writer_that_restores_a_value_during_the_rollback_is_caught_not_prevented(world, tmp_path, monkeypatch, capsys):
    """The lock stops other runs of these tools, not a writer function: a whole-item write that lands just after a removal is found by the rollback's
    last look at Video Master, so the run does not report success, and --verify refuses too."""
    _backfill(world, tmp_path)
    stale, done = dynamodb_store.get_video(IDS[0]), []

    def remove_then_restore(video_id, *args):
        """The removal, then the late write of an item read before it."""
        removed = rollback.remove_actual_start(video_id, *args)
        if video_id == IDS[0] and not done:
            done.append(1)
            dynamodb_store.upsert_videos([stale])
        return removed

    restore = _with_removal(monkeypatch, remove_then_restore)
    assert rollback.main(_argv(tmp_path, "--execute", "--yes")) == 1
    assert _items()[IDS[0]].get("actualStartAt") == START  # restored behind the rollback's back
    assert "the removed value was stored again" in capsys.readouterr().err

    assert rollback.main(_argv(tmp_path, "--verify")) == 1 and "NOT VERIFIED" in capsys.readouterr().out
    restore()
    assert rollback.main(_argv(tmp_path, "--execute", "--yes")) == 0 and rollback.main(_argv(tmp_path, "--verify")) == 0
    assert all(_items()[video_id].get("actualStartAt") is None for video_id in IDS)


def test_a_history_writer_that_takes_over_the_value_during_the_rollback_keeps_it(world, tmp_path, monkeypatch, capsys):
    """The writer stores the identical time on its own authority (the run id goes) between the read and the removal: the value stays and is reported."""
    _backfill(world, tmp_path)
    done = []

    def writer_first(video_id, *args):
        """The writer's update, then the rollback's conditional removal."""
        if video_id == IDS[0] and not done:
            done.append(1)
            rollback._video_master_table().update_item(Key={"videoId": video_id}, UpdateExpression="REMOVE actualStartBackfillRun")  # noqa: SLF001
        return rollback.remove_actual_start(video_id, *args)

    restore = _with_removal(monkeypatch, writer_first)
    rollback.main(_argv(tmp_path, "--execute", "--yes"))
    capsys.readouterr()
    restore()

    assert _items()[IDS[0]].get("actualStartAt") == START  # kept
    assert rollback.main(_argv(tmp_path, "--execute", "--yes")) == 1 and rollback.main(_argv(tmp_path, "--verify")) == 1
    assert "NEEDS REVIEW" in capsys.readouterr().out and _items()[IDS[0]].get("actualStartAt") == START
    assert all(_items()[video_id].get("actualStartAt") is None for video_id in IDS[1:])


# --- findings of the independent review --------------------------------------------------------------------------------------------------------


def test_a_report_is_written_only_if_the_path_may_still_be_replaced(world, tmp_path, monkeypatch, capsys):
    """The check is repeated just before the write: a file that became a checkpoint during the run is left alone, and the run says so."""
    monkeypatch.setattr(backfill, "_real_youtube_factory", lambda: object())
    report = tmp_path / "report.json"

    def becomes_a_checkpoint(rows, **kwargs):
        """Another process puts a checkpoint where the report is to go, while the run is working."""
        report.write_text(json.dumps(CHECKPOINT), encoding="utf-8")
        return {"status": "COMPLETE", "masterWritesPlannedMax": 0}

    monkeypatch.setattr(backfill, "run_backfill", becomes_a_checkpoint)
    code = backfill.main([*BACKFILL_FLAGS, "--ledger", str(tmp_path / "l.jsonl"), "--checkpoint", str(tmp_path / "cp.json"), "--report-file", str(report)])
    out = capsys.readouterr().out
    assert code == 1 and "RESULT: COMPLETE" in out and "report (report.json) was not written, although the run itself finished" in out  # the run is not called refused
    assert json.loads(report.read_text(encoding="utf-8")) == CHECKPOINT
    assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]


def test_a_report_that_cannot_be_put_in_place_is_reported_and_leaves_nothing_behind(tmp_path, monkeypatch, capsys):
    """A report path that stays in use: no traceback, no temporary file, the earlier report intact, and the caller is told."""
    path = tmp_path / "report.json"
    path.write_text(json.dumps(REPORT), encoding="utf-8")
    monkeypatch.setattr(backfill.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("in use")))
    assert backfill.write_report(path, {"status": "NEW"}, tmp_path / "ledger.jsonl") is False
    assert "was not written, although the run itself finished" in capsys.readouterr().out
    assert json.loads(path.read_text(encoding="utf-8")) == REPORT and [p.name for p in tmp_path.iterdir()] == ["report.json"]


def test_a_lock_file_this_account_may_only_read_still_locks(tmp_path):
    """A lock file with restricted permissions is locked through a read handle: a run can neither slip past it nor be refused for it."""
    ledger = tmp_path / "ledger.jsonl"
    with exclusive_use({"--ledger": ledger}):
        backfill.lock_file_for(ledger).chmod(0o444)
        for optional in (False, True):
            with pytest.raises(FileInUseError):
                with exclusive_use({"--ledger": ledger}, optional=optional):
                    pass
    for optional in (False, True):  # nobody holds it now: it can be taken
        with exclusive_use({"--ledger": ledger}, optional=optional):
            pass
    backfill.lock_file_for(ledger).chmod(0o644)


def test_a_report_replaces_an_earlier_report_whole_and_leaves_no_temporary_file(tmp_path):
    """The report appears in one step."""
    path = tmp_path / "report.json"
    path.write_text(json.dumps(REPORT), encoding="utf-8")
    assert backfill.write_report(path, {"status": "PARTIAL", "n": 1}, tmp_path / "ledger.jsonl")
    assert json.loads(path.read_text(encoding="utf-8")) == {"status": "PARTIAL", "n": 1} and [p.name for p in tmp_path.iterdir()] == ["report.json"]


@pytest.mark.parametrize("encoding, replaceable", [("utf-8-sig", True), ("utf-16", False)])
def test_a_report_saved_by_powershell_is_still_a_report(tmp_path, encoding, replaceable):
    """A byte order mark is accepted; an encoding the tools never write is not."""
    target = tmp_path / "x.json"
    target.write_text(json.dumps(REPORT), encoding=encoding)
    assert (overwrite_refusal(tmp_path / "ledger.jsonl", {}, report=target) is None) is replaceable


def test_a_ledger_cannot_be_the_lock_file_of_the_checkpoint(tmp_path):
    """A ledger named like the checkpoint's lock file would be locked out from under its own writer."""
    checkpoint = tmp_path / "state"
    assert "lock file" in overwrite_refusal(tmp_path / "state.lock", {"--checkpoint": checkpoint})


def test_a_save_survives_a_reader_holding_the_file_for_a_moment(tmp_path, monkeypatch):
    """Windows refuses to replace a file another process has open; the save tries again."""
    path = tmp_path / "cp.json"
    real, calls = backfill.os.replace, []

    def busy_twice(source, target):
        """Refuse twice, then work."""
        calls.append(1)
        if len(calls) <= 2:
            raise PermissionError("in use")
        return real(source, target)

    monkeypatch.setattr(backfill.os, "replace", busy_twice)
    Checkpoint(settled={"a": "unavailable"}, path=path).save()
    assert len(calls) == 3 and Checkpoint.load(path).settled == {"a": "unavailable"}


def test_a_save_that_keeps_being_refused_is_reported(tmp_path, monkeypatch):
    """After five tries the error is raised, not swallowed."""
    monkeypatch.setattr(backfill.os, "replace", lambda *a: (_ for _ in ()).throw(PermissionError("in use")))
    with pytest.raises(PermissionError):
        Checkpoint(settled={}, path=tmp_path / "cp.json").save()


def test_a_folder_that_cannot_hold_a_lock_file_is_said_so_not_called_in_use(world, tmp_path, monkeypatch, capsys):
    """Executing and accepting are refused with the real reason; a read-only --verify says it runs without a lock."""
    _backfill(world, tmp_path)
    ledger = tmp_path / "ledger.jsonl"
    monkeypatch.setattr(backfill, "lock_file_for", lambda path: tmp_path / "missing" / "x.lock")
    before = _everything(world)

    assert rollback.main([*_args(ledger), "--execute", "--yes"]) == 2
    out = capsys.readouterr().out
    assert "lock file cannot be made" in out and "in use" not in out and _everything(world) == before

    assert rollback.main([*_args(ledger), "--verify"]) == 1  # the values are still stored: NOT VERIFIED, not refused for the lock
    captured = capsys.readouterr()
    assert "continuing without one" in captured.err and "NOT VERIFIED" in captured.out


def test_a_mistyped_ledger_path_leaves_no_lock_file(world, tmp_path, capsys):
    """Nothing is created next to a ledger that does not exist."""
    assert rollback.main([*_args(tmp_path / "typo.jsonl"), "--verify"]) == 2
    assert "cannot be used" in capsys.readouterr().out and _files(tmp_path) == {}

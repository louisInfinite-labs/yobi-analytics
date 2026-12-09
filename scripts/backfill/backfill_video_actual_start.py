"""One-time F37 backfill of `actualStartAt` for COMPLETED livestream archives that have none yet.

Why: "On this day" must date a livestream by when it really started, but the catalog only ever stored `publishedAt`. New
observations now capture `actualStartTime` for free (collection.history_worker); the daily Hot/Warm/Cold rotation re-observes
every tracked video within 15 days, so history would fill itself eventually. This script is the optional accelerator for the
back catalog. It is NOT scheduled, and a second copy of it never needs to exist.

Eligible: Video Master records with contentType "live", liveStatus "completed" and no actualStartAt. Premieres/uploads/Shorts
keep publishedAt (a Premiere is published at its start); upcoming/live streams are captured by the daily run once they start.

What it does per run (--execute only), bounded by --max-batches:
0. Manifest reconciliation: a completed livestream whose Video Master item has a start that the tracking manifest lacks (an
   earlier run stopped before recording or mirroring it) is mirrored first. Video Master is the source of truth.
1. YouTube videos.list through collection.youtube_client.get_video_statistics (the production parser): 50 ids per request,
   1 quota unit per request, shard by shard. A completed livestream whose channel hides its view count is read once more without the count
   (get_backfill_statistics; one extra unit, only for a batch that has one).
2. For each video YouTube returns as a completed livestream WITH a plausible actualStartTime: ONE conditional UpdateItem on Video
   Master (stores.dynamodb_store.set_video_actual_start): it only sets actualStartAt (and this run's id, actualStartBackfillRun), only
   on a livestream that has no start. A stored start is never overwritten and an unchanged value is never written. A failed write is
   counted, leaves that video eligible and does not lose the writes that succeeded.
3. The tracking manifest shard is patched once per shard (S3 conditional read-modify-write) so the ranking reducer sees the
   value; a crash between 2 and 3 is repaired from the checkpoint's `manifestPending`, and by step 0, on the next run.

Capacity: Video Master is capped at 100 write / 200 read request units per second and is shared with the production jobs, so
writes are paced (--max-writes-per-second, default 20; each write also costs one unit on the creatorId index) and the planning
scan is paced (--max-read-units-per-second, default 50).

Rollback: every write is first recorded in the ledger file (--ledger), with this run's id, and then marked written / rejected /
failed. The rollback does not trust that mark: a write whose answer was lost is recorded "failed" although it landed.
scripts/backfill/rollback_video_actual_start.py removes exactly the values stored with a run id recorded in the ledger. The ledger starts with a record
naming each run and the history bucket and table it writes to; an existing file that is not a ledger of the same data is refused.

Videos YouTube does not return (deleted/private), returns without a usable start, or no longer reports as a completed livestream
are NEVER given a guessed date: they are recorded in the checkpoint's `settled` map and reported, and are not requested again
unless --retry-unavailable is given. A stored start without a UTC offset is left as it is (not eligible, never rewritten), shown as
undated, and counted in `completedWithUnusableStart`.

Scope: --organization / --creator limit planning and writes to those creators and read Video Master through the creatorId index (a few thousand items, never a
full-table scan); without a scope the whole table is scanned once. --probe-only asks YouTube (spends quota) but writes nothing, to measure recoverability first.

Safety: dry run by default (no YouTube client, no API key, no AWS write; with --ranking-dir it does not even read AWS);
--execute needs --yes, --writers-deployed (the operator confirms the start-preserving writer functions are live: older ones erase
stored starts), YOBI_HISTORY_BUCKET and the aws source; idempotent (a re-run plans only what still lacks a start);
resumable (checkpoint file); quota exhaustion or too many consecutive failures stop the run after persisting what was fetched.
Files: a report may replace only an earlier report, never a ledger, a checkpoint or any other file; a checkpoint must be one (else exit 2 before any
data is read); an executing run holds a lock on its ledger and checkpoint, so a second process using either is turned away.
No recurring scheduler.

Exit codes: 0 clean dry run or COMPLETE; 1 PARTIAL/FAILED; 2 a guard refused to start (nothing was written).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import os
import sys
import tempfile
import threading
import time
import uuid
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator

sys.path.insert(0, str(Path(__file__).parent.parent.parent / "src"))

from collection.history_worker import normalize_actual_start  # noqa: E402
from collection.quota_ledger import QUOTA_LIMIT_UNITS  # noqa: E402
from collection.youtube_client import (  # noqa: E402
    MAX_IDS_PER_REQUEST,
    SKIP_REASON_API_ERROR_PREFIX,
    SKIP_REASON_NO_DATA,
    QuotaExhaustedError,
    YouTubeAPIError,
    get_archive_probe,
    get_video_statistics,
    is_completed_premiere,
)
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video  # noqa: E402
from tracking.tracking_manifest import ManifestEntry, patch_shard  # noqa: E402
from tracking.video_master import ACTUAL_START_BACKFILL_RUN_ATTR  # noqa: E402

# videos.list costs 1 quota unit per request however many ids (<= MAX_IDS_PER_REQUEST) it carries.
VIDEOS_LIST_QUOTA_UNITS = 1
DEFAULT_MAX_BATCHES = 200
WRITE_WORKERS = 8
_MAX_CONSECUTIVE_BATCH_FAILURES = 5
# PAY_PER_REQUEST: an UpdateItem on a Video Master item (well under 1 KB) bills 1 write request unit on the table, and 1 more on
# the creatorId index (it projects every attribute). Assumed from DynamoDB's billing rules, not measured.
WRITE_UNITS_PER_UPDATE = 1
INDEX_WRITE_UNITS_PER_UPDATE = 1
# The table's own limit is 100 write / 200 read units per second, shared with the collector, history worker and lifecycle jobs.
DEFAULT_MAX_WRITES_PER_SECOND = 20.0
DEFAULT_MAX_READ_UNITS_PER_SECOND = 50.0
SCAN_PAGE_ITEMS = 200
# A start outside these bounds is a broken answer, not history: nothing was streamed on YouTube before it existed or in the future.
EARLIEST_PLAUSIBLE_START = datetime(2005, 2, 14, tzinfo=timezone.utc)
FUTURE_TOLERANCE = timedelta(minutes=10)

SETTLED_UNAVAILABLE = "unavailable"
SETTLED_NO_START = "noStartTime"
SETTLED_NOT_COMPLETED_LIVE = "notCompletedLivestream"
SETTLED_IMPLAUSIBLE_START = "implausibleStartTime"

STATUS_COMPLETE = "COMPLETE"
STATUS_PARTIAL = "PARTIAL (recoverable: fix the cause, then re-run --execute)"
STATUS_FAILED = "FAILED"
STATUS_DRY_RUN = "DRY RUN"


@dataclass(frozen=True)
class CatalogRow:
    """The few Video Master / ranking-result fields the backfill plans from."""

    video_id: str
    content_type: str | None
    live_status: str | None
    actual_start_at: str | None = None
    year: str | None = None
    creator_id: str | None = None
    backfill_run: str | None = None


_REPLACE_ATTEMPTS = 5
CHECKPOINT_KEYS = frozenset({"settled", "manifestPending", "manifestPendingRuns"})


class CheckpointError(ValueError):
    """The file is not a usable checkpoint."""


def _is_text_map(value: Any) -> bool:
    """Whether the value is a JSON object whose keys and values are all text."""
    return isinstance(value, dict) and all(isinstance(key, str) and isinstance(item, str) for key, item in value.items())


@dataclass
class Checkpoint:
    """Resumable state, saved after every batch: ids settled without a start, and written starts not yet mirrored to the manifest."""

    settled: dict[str, str] = field(default_factory=dict)
    manifest_pending: dict[str, str] = field(default_factory=dict)
    path: Path | None = None
    manifest_pending_runs: dict[str, str] = field(default_factory=dict)  # videoId -> the run that wrote its pending start

    @classmethod
    def load(cls, path: Path | None) -> "Checkpoint":
        """Read the checkpoint file (an absent path is a fresh checkpoint); raises CheckpointError for a file that is not one."""
        if path is None or not path.exists():
            return cls(path=path)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raise CheckpointError("not a readable JSON file") from None
        known = isinstance(raw, dict) and set(raw) <= CHECKPOINT_KEYS and {"settled", "manifestPending"} <= set(raw)
        if not known or not all(_is_text_map(value) for value in raw.values()):
            raise CheckpointError("not a checkpoint of this tool (a ledger, a report or another file?)")
        return cls(settled=dict(raw["settled"]), manifest_pending=dict(raw["manifestPending"]), path=path,
                   manifest_pending_runs=dict(raw.get("manifestPendingRuns", {})))  # a file of an older version has no run map

    def save(self) -> None:
        """Atomically persist the checkpoint (no-op without a path)."""
        if self.path is None:
            return
        tmp = _checkpoint_files(self.path)["the checkpoint's temporary file"]
        state = {"settled": self.settled, "manifestPending": self.manifest_pending, "manifestPendingRuns": self.manifest_pending_runs}
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp, self.path)
                return
            except PermissionError:  # Windows refuses while a dry run or probe has the file open for a moment
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(0.05)


class Pacer:
    """Spaces units of work out to at most `per_second`, across threads. `clock` and `sleep` are injectable for tests."""

    def __init__(self, per_second: float, *, clock: Callable[[], float] = time.monotonic, sleep: Callable[[float], None] = time.sleep) -> None:
        if per_second <= 0:
            raise ValueError("per_second must be positive")
        self.per_second, self._clock, self._sleep = per_second, clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self, units: float = 1.0) -> None:
        """Block until `units` more may be spent."""
        with self._lock:
            now = self._clock()
            start = max(now, self._next)
            self._next = start + units / self.per_second
        if start > now:
            self._sleep(start - now)


LEDGER_TYPE = "f37-actual-start"
LEDGER_SCHEMA = 1
BACKFILL_STATES = ("intent", "written", "rejected", "failed")
ROLLBACK_STATES = ("removing", "rolledBack", "keptByOperator")
_RUN_RECORD_FIELDS = ("runId", "historyBucket", "videoMasterTable")


class LedgerError(ValueError):
    """The file is not a usable backfill ledger."""


@dataclass(frozen=True)
class LedgerEntry:
    """What a ledger knows about one (videoId, value).

    `run_ids`: every backfill run that tried to write it. `never_written`: each of those runs recorded that its conditional write was refused, so none
    of them stored it. `kept`: an operator reviewed the unmarked copies of it and recorded that they stay. `recorded_at`: when the rollback recorded its
    newest "removing" or "rolledBack" line for it (UTC), None when there is none or that line does not say."""

    video_id: str
    actual_start_at: str
    state: str
    run_ids: frozenset[str] = frozenset()
    never_written: bool = False
    kept: bool = False
    recorded_at: str | None = None


@dataclass(frozen=True)
class LoadedLedger:
    """A validated ledger: its entries, the (history bucket, Video Master table) its runs wrote to, and whether its last line is unfinished."""

    entries: dict[tuple[str, str], LedgerEntry]
    targets: frozenset[tuple[str, str]]
    unfinished_line: bool = False
    run_ids: frozenset[str] = frozenset()  # every run the ledger announces


class Ledger:
    """Append-only record of what this tool tried to write (JSON lines), so exactly its own values can be removed again.

    The first line, and the start of every later run, is a run record naming the run and the data it writes to. Each write is announced by an "intent"
    before it is made and followed by its outcome; the rollback appends its own progress."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def append(self, records: Iterable[dict[str, str]]) -> None:
        """Add records and force them to disk before returning."""
        lines = "".join(json.dumps(record, sort_keys=True) + "\n" for record in records)
        if not lines:
            return
        self._drop_torn_line()
        with self.path.open("a", encoding="utf-8") as handle:
            handle.write(lines)
            handle.flush()
            os.fsync(handle.fileno())

    def start_run(self, run_id: str, history_bucket: str, video_master_table: str) -> None:
        """Record a new run before it writes anything. Raises LedgerError for an existing file that is not a ledger of the same data."""
        if self.path.exists() and self.path.stat().st_size:
            self.check_appendable(self.path, history_bucket, video_master_table)
        self.append([{"record": "run", "ledger": LEDGER_TYPE, "schema": LEDGER_SCHEMA, "runId": run_id, "historyBucket": history_bucket,
                      "videoMasterTable": video_master_table}])

    @staticmethod
    def check_appendable(path: Path, history_bucket: str, video_master_table: str) -> None:
        """Raise LedgerError unless `path` is a ledger whose runs all wrote to this bucket and table."""
        loaded = Ledger.load(path, require_entries=False)
        if loaded.targets != {(history_bucket, video_master_table)}:
            raise LedgerError("the ledger belongs to another history bucket or Video Master table: use a new ledger file")

    def _drop_torn_line(self) -> None:
        """Repair a last line a stopped process left unfinished, so the next record is not glued to it.

        A complete record that only lacks its newline is kept; a partial one is cut off. Nothing is lost: an append is on disk before the writes it
        announces begin, so an unfinished "intent" announced no write yet, and an unfinished outcome still has its intent."""
        if not self.path.exists():
            return
        data = self.path.read_bytes()
        if not data or data.endswith(b"\n"):
            return
        start = data.rfind(b"\n") + 1
        with self.path.open("r+b") as handle:
            if _ledger_record(data[start:].decode("utf-8", errors="replace")) is None:
                handle.truncate(start)
            else:
                handle.seek(0, os.SEEK_END)
                handle.write(b"\n")
            handle.flush()
            os.fsync(handle.fileno())

    @staticmethod
    def load(path: Path, *, require_entries: bool = True) -> LoadedLedger:
        """Read and validate a ledger; raises LedgerError for anything that is not one.

        Checked: the first line is a run record; every record has its required fields and a known state; an actual start has a UTC offset and is written
        exactly as the backfill writes it; a backfill record names a run announced above it, and an outcome follows its own intent; a rollback record
        refers to a write recorded above it; every run wrote to the same data. A last line without its newline that is not a complete record is reported (`unfinished_line`), never read."""
        if not path.is_file():
            raise LedgerError("no such ledger file")
        try:
            lines = path.read_bytes().decode("utf-8").split("\n")
        except UnicodeDecodeError:
            raise LedgerError("not a text file, so not a ledger") from None
        runs: dict[str, tuple[str, str]] = {}
        found: dict[tuple[str, str], LedgerEntry] = {}
        outcomes: dict[tuple[str, str], dict[str, str]] = {}
        unfinished = False
        for number, line in enumerate(lines, start=1):
            if not line.strip():
                continue
            record = _ledger_record(line)
            if record is None:
                if number == len(lines) and runs:  # no newline after it: a stopped process, not damage
                    print(f"ledger: ignoring the unfinished last line {number}", file=sys.stderr)
                    unfinished = True
                    continue
                raise LedgerError(f"line {number} is not a ledger record" + ("" if runs else " (a checkpoint or report file is not a ledger)"))
            if "record" in record:
                if record["ledger"] != LEDGER_TYPE or record["schema"] != LEDGER_SCHEMA:
                    raise LedgerError(f"line {number}: unknown ledger type or version")
                target = (record["historyBucket"], record["videoMasterTable"])
                if runs.setdefault(record["runId"], target) != target:
                    raise LedgerError(f"line {number}: run {record['runId']} is announced twice with different data")
                continue
            if not runs:
                raise LedgerError("the file does not start with a run record, so it is not a backfill ledger")
            key = (record["videoId"], record["actualStartAt"])
            state, run_id = record["state"], record.get("runId")
            if not key[0] or normalize_actual_start(key[1]) is None:
                raise LedgerError(f"line {number}: no video id, or a start time without a UTC offset")
            if normalize_actual_start(key[1]) != key[1]:  # stored values are compared as text
                raise LedgerError(f"line {number}: a start time not written as the backfill writes it, so the file was changed")
            previous = found.get(key)
            if state in BACKFILL_STATES:
                if run_id not in runs:
                    raise LedgerError(f"line {number}: a write without a run that is announced above it")
                if state != "intent" and run_id not in outcomes.get(key, {}):
                    raise LedgerError(f"line {number}: an outcome without the intent of the same run")
                outcomes.setdefault(key, {})[run_id] = state
            elif state in ROLLBACK_STATES:
                if previous is None:
                    raise LedgerError(f"line {number}: a rollback record for a write this ledger never announced")
            else:
                raise LedgerError(f"line {number}: unknown state {state!r}")
            run_ids = previous.run_ids if previous else frozenset()
            kept = previous.kept if previous else False
            recorded_at = previous.recorded_at if previous else None
            if state in ("removing", "rolledBack"):
                recorded_at = normalize_actual_start(record.get("recordedAt"))  # the same strict shape: ISO 8601 with an offset, in UTC
            if state == "keptByOperator":
                kept, state = True, previous.state
            elif state in BACKFILL_STATES:
                run_ids = run_ids | {run_id}
                kept = False if state == "intent" else kept  # a new attempt: an earlier review no longer covers it
                # A later run's "rejected" or "failed" must not hide that this exact value was written (or that its removal had begun).
                if previous and previous.state in ("written", "removing") and state in ("intent", "rejected", "failed"):
                    state = previous.state
            found[key] = LedgerEntry(key[0], key[1], state, run_ids, False, kept, recorded_at)
        if not runs:
            raise LedgerError("the file is empty: not a ledger")
        if require_entries and not found:
            raise LedgerError("the ledger records no write, so there is nothing it can prove")
        targets = frozenset(runs.values())
        if len(targets) > 1:
            raise LedgerError("the ledger mixes runs against different data")
        return LoadedLedger(
            {key: replace(entry, never_written=set(outcomes[key].values()) == {"rejected"}) for key, entry in found.items()}, targets, unfinished,
            frozenset(runs),
        )

    @staticmethod
    def entries(path: Path) -> dict[tuple[str, str], LedgerEntry]:
        """(videoId, actualStartAt) -> its LedgerEntry (see load). States: "intent", "written", "rejected" and "failed" from the backfill, "removing"
        and "rolledBack" from the rollback."""
        return Ledger.load(path).entries

    @staticmethod
    def latest(path: Path) -> dict[tuple[str, str], str]:
        """(videoId, actualStartAt) -> its newest recorded state (see entries)."""
        return {key: entry.state for key, entry in Ledger.entries(path).items()}


def _ledger_record(line: str) -> dict[str, Any] | None:
    """The record on one ledger line (a run record or a write record), or None when the line is not a complete record."""
    try:
        record = json.loads(line)
        if "record" in record:
            complete = record["record"] == "run" and all(isinstance(record[name], str) and record[name] for name in ("ledger", *_RUN_RECORD_FIELDS))
            return record if complete and isinstance(record["schema"], int) else None
        values = [record["videoId"], record["actualStartAt"], record["state"], record.get("runId", "")]
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return record if all(isinstance(value, str) for value in values) else None


def _same_file(one: Path, other: Path) -> bool:
    """Whether two paths name one file, existing or not (another spelling, case or link included)."""
    if one.exists() and other.exists():
        return os.path.samefile(one, other)
    return os.path.normcase(one.resolve()) == os.path.normcase(other.resolve())


def _starts_like_a_ledger(path: Path) -> bool:
    """Whether the file's first line is a ledger's run record, whatever follows (a damaged ledger is still evidence)."""
    try:
        if not path.is_file():
            return False
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            first = next((line for line in handle if line.strip()), "")
    except OSError:  # unreadable here (in use, or no right to it): never a file this run can have meant to replace
        return False
    record = _ledger_record(first)
    return record is not None and record.get("ledger") == LEDGER_TYPE


def _not_a_report(path: Path) -> str | None:
    """Why an existing file may not be replaced by a report, or None when it may (absent, empty, or the JSON object an earlier report was)."""
    if not path.exists():
        return None
    if not path.is_file():
        return "is not a file"
    try:
        text = path.read_text(encoding="utf-8-sig")  # a report saved with a byte order mark (PowerShell) is still a report
        raw = json.loads(text) if text.strip() else {"status": ""}
    except (OSError, ValueError):
        return "is an existing file that is not a report (not readable JSON)"
    if not isinstance(raw, dict):
        return "is an existing file that is not a report (a JSON list, such as a list of reviewed values)"
    if CHECKPOINT_KEYS & set(raw):
        return "is an existing checkpoint, which it would overwrite"
    return None if isinstance(raw.get("status"), str) else "is an existing file that is not a report (it has no status)"


def overwrite_refusal(ledger: Path, outputs: dict[str, Path], *, report: Path | None = None, reserved: dict[str, Path] | None = None) -> str | None:
    """Why writing these files could destroy evidence or progress, or None.

    `outputs` are files the run saves (checkpoint and its temporary and lock files), `report` the optional report, `reserved` files it only reads. None
    may be this run's ledger, one another, or an existing ledger; a report may replace only an earlier report. Without a ledger no tool here can
    remove what was written."""
    if any(_same_file(ledger, lock_file_for(path)) for path in outputs.values()):
        return "--ledger names the lock file of another file of this run"
    reading = {"--ledger": ledger, **(reserved or {})}
    taken = {**reading, **{f"the lock file of {name}": lock_file_for(path) for name, path in [*reading.items(), *outputs.items()]}}
    for name, path in [*outputs.items(), *([("--report-file", report)] if report else [])]:
        clash = next((other for other, used in taken.items() if _same_file(path, used)), None)
        if clash:
            return f"{name} and {clash} name the same file"
        if _starts_like_a_ledger(path):
            return f"{name} names an existing ledger, which it would overwrite"
        why = _not_a_report(path) if report is not None and path is report else None
        if why:
            return f"{name} {why}"
        taken[name] = path
    return None


def _checkpoint_files(path: Path) -> dict[str, Path]:
    """The checkpoint and the temporary file each save writes before renaming it."""
    return {"--checkpoint": path, "the checkpoint's temporary file": path.with_suffix(path.suffix + ".tmp")}


class FileInUseError(RuntimeError):
    """Another backfill or rollback process holds the file."""


class LockFileError(FileInUseError):
    """The lock file beside the file cannot be made (for example a folder that is not writable), so nothing can be said to be locked."""


def lock_file_for(path: Path) -> Path:
    """The companion file whose operating-system lock stands for `path` (the same for every spelling or link of it)."""
    real = Path(os.path.normcase(os.path.realpath(path)))
    return real.with_name(real.name + ".lock")


def _open_lock_file(lock: Path) -> Any:
    """Open (making it if needed) the lock file for locking; an existing one this account may only read is locked through a read handle."""
    try:
        return open(lock, "ab")  # noqa: SIM115 - closed by exclusive_use
    except OSError:
        if not lock.is_file():
            raise
        return open(lock, "rb")  # noqa: SIM115 - the lock does not need a write right


def _lock_now(handle: Any) -> None:
    """Take an exclusive lock on the open file without waiting; raises OSError when another process holds it."""
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)  # type: ignore[attr-defined]
    else:
        import fcntl

        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


@contextlib.contextmanager
def exclusive_use(files: dict[str, Path], *, optional: bool = False) -> Iterator[None]:
    """Hold an exclusive lock on every named file for the whole block, or raise FileInUseError without waiting.

    A lock file that cannot be made raises LockFileError, or with `optional` (a read-only look) is reported and skipped.

    The lock lives on a companion file next to each one and is released by the operating system when the process ends, however it ends, so a
    killed run never leaves a lock behind. It stops other runs of these two tools only; it does not stop a writer function or a person."""
    handles: list[Any] = []
    try:
        for name, path in files.items():
            try:
                handle = _open_lock_file(lock_file_for(path))
            except OSError:
                if optional:
                    print(f"warning: no lock file could be made for {name} ({path.name}); continuing without one (this run only reads)", file=sys.stderr)
                    continue
                raise LockFileError(f"{name} ({path.name}) cannot be locked: its lock file cannot be made in that folder") from None
            handles.append(handle)
            try:
                _lock_now(handle)
            except OSError:
                raise FileInUseError(f"{name} ({path.name}) is in use by another backfill or rollback process") from None
        yield
    finally:
        for handle in reversed(handles):
            handle.close()


def write_report(path: Path, summary: dict[str, Any], ledger: Path) -> bool:
    """Write the report through a temporary file, after checking once more that `path` may still be replaced.

    Returns False, with the reason printed and no temporary file left, when it may not or cannot be written. The run's own work is already done then:
    the caller reports its result and exits 1."""
    refusal = overwrite_refusal(ledger, {}, report=path)
    if refusal:
        print(f"The report ({path.name}) was not written, although the run itself finished: {refusal}.")
        return False
    temporary = None
    try:
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent, prefix=path.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = handle.name
            handle.write(json.dumps(summary, indent=2, sort_keys=True))
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(temporary, path)
                return True
            except PermissionError:  # Windows refuses while a reader has the report open for a moment
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(0.05)
    except OSError as exc:
        print(f"The report ({path.name}) was not written, although the run itself finished: {type(exc).__name__}: {exc}.")
    finally:
        if temporary is not None and Path(temporary).exists():
            Path(temporary).unlink(missing_ok=True)
    return False


def scan_catalog_items(
    pacer: Pacer, *, page_items: int = SCAN_PAGE_ITEMS, table: Any = None, consistent: bool = False
) -> list[dict[str, Any]]:
    """The scan of Video Master (only the planning attributes), paged and paced by the read units each page consumed. `consistent` asks for strongly
    consistent pages (the rollback's verification, at twice the read units)."""
    if table is None:
        from stores import dynamodb_store

        table = dynamodb_store._resource().Table(dynamodb_store.VIDEO_MASTER_TABLE)  # noqa: SLF001 - this repository's own resource cache
    names = ("videoId", "creatorId", "contentType", "liveStatus", "actualStartAt", ACTUAL_START_BACKFILL_RUN_ATTR)
    kwargs: dict[str, Any] = {
        "ProjectionExpression": ", ".join(f"#{name}" for name in names),
        "ExpressionAttributeNames": {f"#{name}": name for name in names},
        "Limit": page_items,
        "ReturnConsumedCapacity": "TOTAL",
    }
    if consistent:
        kwargs["ConsistentRead"] = True
    items: list[dict[str, Any]] = []
    while True:
        response = table.scan(**kwargs)
        items.extend(response.get("Items", []))
        consumed = float((response.get("ConsumedCapacity") or {}).get("CapacityUnits") or page_items / 8)
        if "LastEvaluatedKey" not in response:
            return items
        pacer.wait(consumed)
        kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]


def plausible_start(normalized: str, now: datetime) -> bool:
    """Whether a normalized start can be a real broadcast start as of `now`."""
    return EARLIEST_PLAUSIBLE_START <= datetime.fromisoformat(normalized) <= now + FUTURE_TOLERANCE


def rows_from_master_items(items: Iterable[dict[str, Any]]) -> list[CatalogRow]:
    """CatalogRows from a Video Master scan (videoId/contentType/liveStatus/actualStartAt and its backfill run id)."""
    return [
        CatalogRow(item["videoId"], item.get("contentType"), item.get("liveStatus"), item.get("actualStartAt"), None, item.get("creatorId"),
                   item.get(ACTUAL_START_BACKFILL_RUN_ATTR))
        for item in items
        if isinstance(item.get("videoId"), str)
    ]


def rows_from_ranking_dir(directory: Path) -> list[CatalogRow]:
    """CatalogRows from downloaded per-creator video-ranking result files (offline dry run); `year` is the publishedAt year."""
    rows: list[CatalogRow] = []
    for path in sorted(directory.glob("*.json")):
        payload = json.loads(path.read_text(encoding="utf-8"))
        for video in payload.get("videos", []):
            published = video.get("publishedAt") or ""
            rows.append(
                CatalogRow(video["videoId"], video.get("contentType"), video.get("liveStatus"), video.get("actualStartAt"), published[:4] or None, payload.get("creatorId"))
            )
    return rows


def is_eligible(row: CatalogRow) -> bool:
    """A completed livestream archive that has no stored actual start."""
    return row.content_type == "live" and row.live_status == "completed" and not row.actual_start_at


def plan_backfill(rows: list[CatalogRow], *, settled: dict[str, str] | None = None, batch_size: int = MAX_IDS_PER_REQUEST) -> dict[str, Any]:
    """Counts, the eligible ids and the request/quota/write estimates for a catalog; nothing is called or written."""
    settled = settled or {}
    batch_size = max(1, min(batch_size, MAX_IDS_PER_REQUEST))
    kinds: Counter[str] = Counter()
    live_by_status: Counter[str] = Counter()
    eligible: list[str] = []
    listed: set[str] = set()
    eligible_by_year: Counter[str] = Counter()
    already = 0
    unusable = 0
    for row in rows:
        kinds[row.content_type or "unclassified"] += 1
        if row.content_type == "live":
            live_by_status[row.live_status or "none"] += 1
            if row.live_status == "completed" and row.actual_start_at:
                already += 1
                unusable += normalize_actual_start(row.actual_start_at) is None  # no offset, or not a time: kept, shown as undated
        if is_eligible(row):
            if row.video_id in settled or row.video_id in listed:
                continue
            listed.add(row.video_id)  # a video listed twice (two sample files, a repeated row) is requested and written once
            eligible.append(row.video_id)
            eligible_by_year[row.year or "unknown"] += 1
    eligible.sort()
    requests = math.ceil(len(eligible) / batch_size)
    return {
        "rowsExamined": len(rows),
        "byContentType": dict(sorted(kinds.items())),
        "liveByStatus": dict(sorted(live_by_status.items())),
        "completedLivestreams": live_by_status.get("completed", 0),
        "completedWithActualStart": already,
        "completedWithUnusableStart": unusable,
        "completedMissingActualStart": live_by_status.get("completed", 0) - already,
        "settledExcluded": sum(1 for row in rows if is_eligible(row) and row.video_id in settled),
        "eligible": len(eligible),
        "eligibleByPublishedYear": dict(sorted(eligible_by_year.items())),
        "youtubeBatchSize": batch_size,
        "youtubeRequestsPlanned": requests,
        "youtubeQuotaUnitsPlanned": requests * VIDEOS_LIST_QUOTA_UNITS,
        "youtubeQuotaPercentOfDailyLimit": round(100 * requests * VIDEOS_LIST_QUOTA_UNITS / QUOTA_LIMIT_UNITS, 2),
        "masterWritesPlannedMax": len(eligible),
        "dynamoWriteUnitsPlannedMax": len(eligible) * WRITE_UNITS_PER_UPDATE,
        "creatorIdIndexWriteUnitsPlannedMax": len(eligible) * INDEX_WRITE_UNITS_PER_UPDATE,
        "manifestShardWritesPlannedMax": min(HISTORY_SHARD_COUNT, len({shard_for_video(v) for v in eligible})),
        "_eligibleIds": eligible,
    }


# The production parser's skip reason for an item whose channel hides its view count (statistics without viewCount). The daily collection needs the
# count; the backfill does not, so get_backfill_statistics reads such a video's broadcast times instead of leaving it undated.
HIDDEN_VIEW_COUNT_REASON = "Malformed video item, missing field: 'viewCount'"


def get_backfill_statistics(youtube: Any, video_ids: list[str]) -> tuple[list[dict], dict[str, str]]:
    """get_video_statistics, plus the completed livestreams it skips only because YouTube hides their view count (one more request, only then).

    Such a video is read again with get_archive_probe (which does not need the count) and returned as a completed livestream only when YouTube
    reports both its start and its end and is_completed_premiere (the production rule) does not make it a Premiere; anything else keeps its skip
    reason. The start is YouTube's own actualStartTime, never publishedAt. A failure of the extra request keeps the original skips (quota exhaustion
    is raised like the first request's).
    """
    videos, skipped = get_video_statistics(youtube, video_ids)
    hidden = [video_id for video_id, reason in skipped.items() if reason == HIDDEN_VIEW_COUNT_REASON]
    if not hidden:
        return videos, skipped
    try:
        probes = get_archive_probe(youtube, hidden)
    except QuotaExhaustedError:
        raise  # the run stops as for any exhausted quota; this batch's videos stay eligible
    except YouTubeAPIError as exc:
        print(f"Warning: could not re-read {len(hidden)} video(s) with a hidden view count: {exc}")
        return videos, skipped
    for video_id in hidden:
        probe = probes.get(video_id)
        if not probe or not probe.get("publishedAt") or not probe.get("actualStartTime") or not probe.get("actualEndTime"):
            continue
        times = {key: probe[key] for key in ("actualStartTime", "actualEndTime", "scheduledStartTime") if probe.get(key)}
        if is_completed_premiere(probe["publishedAt"], times):
            continue
        videos.append({"videoId": video_id, "title": probe.get("title"), "publishedAt": probe["publishedAt"], "viewCount": None,
                       "contentType": "live", "liveStatus": "completed", "actualStartTime": probe["actualStartTime"]})
        del skipped[video_id]
    return videos, skipped


def _skip_bucket(reason: str) -> str:
    """Map a get_video_statistics skip reason to unavailable / apiFailed / unparseable."""
    if reason == SKIP_REASON_NO_DATA:
        return "unavailable"
    if reason.startswith(SKIP_REASON_API_ERROR_PREFIX):
        return "apiFailed"
    return "unparseable"


def _paced(read: Callable[[str], tuple[str | None, str | None]], pacer: "Pacer") -> Callable[[str], tuple[str | None, str | None]]:
    """`read`, held to the pacer's rate."""

    def _read(video_id: str) -> tuple[str | None, str | None]:
        """Wait for a slot, then read."""
        pacer.wait()
        return read(video_id)

    return _read


def read_current_start(video_id: str) -> tuple[str | None, str | None]:
    """(actualStartAt, backfill run id) Video Master holds for the video now, strongly consistent; both None when it holds none."""
    from stores import dynamodb_store

    video = dynamodb_store.get_video_consistent(video_id)
    return (None, None) if video is None else (video.actual_start_at, video.actual_start_backfill_run)


def _mirror_to_manifest(
    manifest_store: Any, shard: int, wanted: Any, patch: Callable[..., Any], read_start_now: Callable[[str], tuple[str | None, str | None]]
) -> tuple[set[str], set[str]]:
    """Give this shard's entries that lack a start the one Video Master holds, with the run id stored beside it (never overwriting a manifest start), for
    the videos in `wanted`.

    What the checkpoint or the planning scan remembers can be out of date (a rollback or the completion lifecycle can have changed it), so each value is
    read from Video Master while the patch is applied: after the shard's version was read, so a rollback that removes it afterwards also moves that
    version and this write is rejected and rebuilt. Returns (videoIds filled, videoIds Video Master could not be read for)."""
    filled: set[str] = set()
    unread: set[str] = set()

    def _apply(entries: list[ManifestEntry]) -> list[ManifestEntry]:
        """The shard's entries with the missing starts filled in from Video Master as it is now."""
        filled.clear()
        unread.clear()
        result = []
        for entry in entries:
            if entry.video_id in wanted and entry.actual_start_at is None:
                try:
                    start, run = read_start_now(entry.video_id)
                except Exception as exc:  # noqa: BLE001 - nothing is written for a value that cannot be confirmed
                    print(f"{entry.video_id}: Video Master could not be read ({type(exc).__name__}); its start was not mirrored", file=sys.stderr)
                    unread.add(entry.video_id)
                else:
                    if start is not None:
                        entry = replace(entry, actual_start_at=start, actual_start_backfill_run=run)
                        filled.add(entry.video_id)
            result.append(entry)
        return result

    patch(manifest_store, shard, _apply)
    return filled, unread


def _reconcile_manifest(
    manifest_store: Any, rows: list[CatalogRow], patch: Callable[..., Any], summary: dict[str, Any],
    read_start_now: Callable[[str], tuple[str | None, str | None]],
) -> None:
    """Mirror every start Video Master already holds that its manifest entry lacks; a shard with nothing missing is not rewritten.
    Skipped for a store that cannot be read (the in-memory test fakes)."""
    read = getattr(manifest_store, "read_shard_for_patch", None)
    if read is None:
        return
    by_shard: dict[int, set[str]] = {}
    for row in rows:
        if row.content_type == "live" and row.actual_start_at:
            by_shard.setdefault(shard_for_video(row.video_id), set()).add(row.video_id)
    for shard, stored in sorted(by_shard.items()):
        entries, _ = read(shard)
        missing = {entry.video_id for entry in entries if entry.video_id in stored and entry.actual_start_at is None}
        if missing:
            filled, unread = _mirror_to_manifest(manifest_store, shard, missing, patch, read_start_now)
            summary["manifestReconciled"] += len(filled)
            summary["manifestUnverified"] += len(unread)
            summary["manifestShardsPatched"] += 1


def _flush_pending(
    manifest_store: Any, checkpoint: Checkpoint, patch: Callable[..., Any], summary: dict[str, Any],
    read_start_now: Callable[[str], tuple[str | None, str | None]],
) -> None:
    """Mirror every checkpointed-but-unmirrored start to its manifest shard, clearing each shard's entries once patched. A start Video Master could not be
    read for stays pending."""
    by_shard: dict[int, set[str]] = {}
    for video_id in checkpoint.manifest_pending:
        by_shard.setdefault(shard_for_video(video_id), set()).add(video_id)
    for shard, pending in sorted(by_shard.items()):
        _filled, unread = _mirror_to_manifest(manifest_store, shard, pending, patch, read_start_now)
        for video_id in pending - unread:
            checkpoint.manifest_pending.pop(video_id, None)
            checkpoint.manifest_pending_runs.pop(video_id, None)
        checkpoint.save()
        summary["manifestShardsPatched"] += 1


def run_backfill(
    rows: list[CatalogRow],
    *,
    execute: bool,
    batch_size: int = MAX_IDS_PER_REQUEST,
    max_batches: int | None = DEFAULT_MAX_BATCHES,
    checkpoint: Checkpoint | None = None,
    retry_unavailable: bool = False,
    manifest_store: Any = None,
    youtube_factory: Callable[[], Any] | None = None,
    get_statistics: Callable[[Any, list[str]], tuple[list[dict], dict[str, str]]] = get_backfill_statistics,
    write_start: Callable[[str, str, str], bool] | None = None,
    patch: Callable[..., Any] = patch_shard,
    creator_ids: set[str] | None = None,
    probe_only: bool = False,
    write_pacer: Pacer | None = None,
    ledger: Ledger | None = None,
    now: datetime | None = None,
    run_id: str | None = None,
    read_start_now: Callable[[str], tuple[str | None, str | None]] = read_current_start,
) -> dict[str, Any]:
    """Plan, and (execute=True) run, the backfill. A dry run touches nothing external; every collaborator is injected for tests.

    `creator_ids` limits the scope (for example the VSPO roster). `probe_only` (with execute=True) spends YouTube quota but writes NOTHING -- no Video
    Master update, no manifest patch, no checkpoint -- and reports how many of the planned videos YouTube can answer with a start time.
    `write_start(video_id, start, run_id)` must store the run id together with the start; `run_id` is new for every run unless given.
    """
    rows_in_catalog = len(rows)
    if creator_ids is not None:
        rows = [row for row in rows if row.creator_id in creator_ids]
    if probe_only:
        checkpoint = Checkpoint()
    checkpoint = checkpoint or Checkpoint()
    settled = {} if retry_unavailable else dict(checkpoint.settled)
    plan = plan_backfill(rows, settled=settled, batch_size=batch_size)
    eligible_ids: list[str] = plan.pop("_eligibleIds")
    mode = "PROBE ONLY (YouTube requests, no writes)" if (execute and probe_only) else "EXECUTE (writes)" if execute else "DRY RUN (no writes)"
    summary: dict[str, Any] = {"mode": mode, "rowsInCatalog": rows_in_catalog, "scopeCreators": None if creator_ids is None else len(creator_ids), **plan}
    if not execute:
        summary["status"] = STATUS_DRY_RUN
        return summary

    batch_size = plan["youtubeBatchSize"]
    summary.update(
        youtubeRequests=0, videosReturned=0, startsWritten=0, masterRejected=0, settledUnavailable=0, settledNoStart=0,
        settledNotCompletedLivestream=0, apiFailed=0, unparseable=0, manifestShardsPatched=0, batchesDeferred=0, abortedReason=None,
        settledImplausibleStart=0, writeFailed=0, manifestReconciled=0, manifestUnverified=0,
    )
    run_id = run_id or uuid.uuid4().hex
    if probe_only:
        summary["probeRecoverable"] = 0
    else:
        summary["runId"] = run_id
        if ledger is not None:  # before any write: a file that is not this data's ledger stops the run here
            ledger.start_run(run_id, *_ledger_target(manifest_store))
        _flush_pending(manifest_store, checkpoint, patch, summary, read_start_now)
        _reconcile_manifest(manifest_store, rows, patch, summary, read_start_now)
    moment = now or datetime.now(timezone.utc)

    def write_one(item: tuple[str, str]) -> str:
        """One paced conditional write: "written", "rejected" or "failed" (a failure never hides the other writes' results)."""
        if write_pacer is not None:
            write_pacer.wait()
        try:
            return "written" if write_start(item[0], item[1], run_id) else "rejected"
        except Exception as exc:  # throttling, a network fault: the video stays eligible for the next run
            print(f"write failed for {item[0]}: {type(exc).__name__}", file=sys.stderr)
            return "failed"

    by_shard: dict[int, list[str]] = {}
    for video_id in eligible_ids:
        by_shard.setdefault(shard_for_video(video_id), []).append(video_id)
    youtube: Any = None
    batches_run = 0
    consecutive_failures = 0
    failed_write_batches = 0
    stop = False
    for shard in sorted(by_shard):
        ids = by_shard[shard]
        for start in range(0, len(ids), batch_size):
            batch = ids[start : start + batch_size]
            if max_batches is not None and batches_run >= max_batches:
                summary["batchesDeferred"] += math.ceil((len(ids) - start) / batch_size)
                stop = True
                break
            if youtube is None:
                youtube = youtube_factory()
            batches_run += 1
            summary["youtubeRequests"] += 1
            try:
                videos, skipped = get_statistics(youtube, batch)
                consecutive_failures = 0
            except QuotaExhaustedError:
                summary["abortedReason"] = "YouTube quota exhausted"
                stop = True
                break
            except Exception as exc:  # a whole-request failure: counted, the ids stay eligible for the next run
                consecutive_failures += 1
                summary["apiFailed"] += len(batch)
                if consecutive_failures >= _MAX_CONSECUTIVE_BATCH_FAILURES:
                    summary["abortedReason"] = f"{consecutive_failures} consecutive batch failures ({type(exc).__name__})"
                    stop = True
                    break
                continue
            summary["videosReturned"] += len(videos)
            returned = {video["videoId"]: video for video in videos}
            to_write: dict[str, str] = {}
            for video_id in batch:
                video = returned.get(video_id)
                if video is None:
                    bucket = _skip_bucket(skipped.get(video_id, SKIP_REASON_NO_DATA))
                    if bucket == "unavailable":
                        checkpoint.settled[video_id] = SETTLED_UNAVAILABLE
                        summary["settledUnavailable"] += 1
                    else:
                        summary["apiFailed" if bucket == "apiFailed" else "unparseable"] += 1
                    continue
                if video.get("contentType") != "live" or video.get("liveStatus") != "completed":
                    checkpoint.settled[video_id] = SETTLED_NOT_COMPLETED_LIVE
                    summary["settledNotCompletedLivestream"] += 1
                    continue
                normalized = normalize_actual_start(video.get("actualStartTime"))
                if normalized is None:
                    checkpoint.settled[video_id] = SETTLED_NO_START
                    summary["settledNoStart"] += 1
                    continue
                if not plausible_start(normalized, moment):
                    checkpoint.settled[video_id] = SETTLED_IMPLAUSIBLE_START
                    summary["settledImplausibleStart"] += 1
                    continue
                to_write[video_id] = normalized
            if probe_only:
                summary["probeRecoverable"] += len(to_write)
                continue
            if ledger is not None:  # recorded BEFORE the writes: a killed process leaves no write unaccounted for
                ledger.append({"videoId": v, "actualStartAt": s, "state": "intent", "runId": run_id} for v, s in to_write.items())
            with ThreadPoolExecutor(max_workers=WRITE_WORKERS) as pool:
                outcomes = dict(zip(to_write, pool.map(write_one, to_write.items())))
            if ledger is not None:
                ledger.append({"videoId": v, "actualStartAt": to_write[v], "state": outcome, "runId": run_id} for v, outcome in outcomes.items())
            for video_id, outcome in outcomes.items():
                if outcome == "written":
                    summary["startsWritten"] += 1
                    checkpoint.manifest_pending[video_id] = to_write[video_id]
                    checkpoint.manifest_pending_runs[video_id] = run_id
                else:
                    summary["masterRejected" if outcome == "rejected" else "writeFailed"] += 1
            checkpoint.save()
            all_failed = bool(outcomes) and all(outcome == "failed" for outcome in outcomes.values())
            failed_write_batches = failed_write_batches + 1 if all_failed else 0
            if failed_write_batches >= _MAX_CONSECUTIVE_BATCH_FAILURES:
                summary["abortedReason"] = f"{failed_write_batches} consecutive batches could not be written"
                stop = True
                break
        if stop:
            break
        # One manifest patch per shard, after all of its batches.
        if not probe_only:
            _flush_pending(manifest_store, checkpoint, patch, summary, read_start_now)
    if not probe_only:
        _flush_pending(manifest_store, checkpoint, patch, summary, read_start_now)
    if not probe_only:
        summary["manifestUnverified"] += len(checkpoint.manifest_pending)
    summary["status"] = _final_status(summary)
    return summary


def _ledger_target(manifest_store: Any) -> tuple[str, str]:
    """(history bucket, Video Master table) this run writes to, as the ledger records it."""
    from stores.dynamodb_store import VIDEO_MASTER_TABLE

    bucket = getattr(manifest_store, "bucket_name", None) or os.environ.get("YOBI_HISTORY_BUCKET") or "unconfigured"
    return bucket, VIDEO_MASTER_TABLE


def _final_status(summary: dict[str, Any]) -> str:
    """COMPLETE only when nothing was deferred, failed or aborted."""
    if summary.get("abortedReason") and summary.get("youtubeRequests", 0) == 0:
        return STATUS_FAILED
    clean = not any(summary.get(key) for key in ("abortedReason", "batchesDeferred", "apiFailed", "unparseable", "writeFailed", "manifestUnverified"))
    return STATUS_COMPLETE if clean else STATUS_PARTIAL


def _real_youtube_factory() -> Any:
    """Build the production YouTube client from the collector's own key source (never printed)."""
    from collection.youtube_client import build_youtube_client
    from ops.config import get_api_key

    return build_youtube_client(get_api_key())


def _print_summary(summary: dict[str, Any]) -> None:
    """Print every counter, one per line."""
    for key, value in summary.items():
        print(f"{key}: {value}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dry run by default; --execute --yes writes Video Master and the manifest."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--execute", action="store_true", help="Fetch from YouTube and write. Without it: dry run (no external call, no write).")
    parser.add_argument("--yes", action="store_true", help="Required with --execute: confirm production writes.")
    parser.add_argument("--ranking-dir", help="Offline dry run over downloaded per-creator video-ranking JSON files (reads no AWS).")
    parser.add_argument("--organization", help="Limit the scope to one organization of the Creator Master roster (for example vspo).")
    parser.add_argument("--creator", action="append", default=[], help="Limit the scope to this creatorId (repeatable).")
    parser.add_argument("--probe-only", action="store_true", help="With --yes: request YouTube (spends quota) but write nothing; reports how many videos can be recovered.")
    parser.add_argument("--batch-size", type=int, default=MAX_IDS_PER_REQUEST, help=f"Ids per YouTube request, at most {MAX_IDS_PER_REQUEST}.")
    parser.add_argument("--max-batches", type=int, default=DEFAULT_MAX_BATCHES, help="YouTube requests per run (bounds quota and duration).")
    parser.add_argument("--checkpoint", default="backfill_video_actual_start.checkpoint.json", help="Resumable checkpoint file.")
    parser.add_argument("--retry-unavailable", action="store_true", help="Request ids a previous run settled as unavailable/no start again.")
    parser.add_argument("--report-file", help="Write the final summary as JSON to this file.")
    parser.add_argument("--writers-deployed", action="store_true", help="Required with --execute: the start-preserving writer functions are live and the history worker's writer switch is on.")
    parser.add_argument("--max-writes-per-second", type=float, default=DEFAULT_MAX_WRITES_PER_SECOND, help="Video Master write pace (the table's cap is 100/s, shared).")
    parser.add_argument("--max-read-units-per-second", type=float, default=DEFAULT_MAX_READ_UNITS_PER_SECOND, help="Pace of the whole-table planning scan (cap 200/s, shared).")
    parser.add_argument("--ledger", default="backfill_video_actual_start.ledger.jsonl", help="Append-only record of the writes, used by the rollback script.")
    args = parser.parse_args(argv)

    if args.batch_size < 1 or args.max_batches < 1 or args.max_writes_per_second <= 0 or args.max_read_units_per_second <= 0:
        print("--batch-size, --max-batches and the pacing limits must be positive.")
        return 2
    if args.execute and args.ranking_dir:
        print("--execute cannot be combined with --ranking-dir (an offline sample is never a write source); nothing was written.")
        return 2
    if args.probe_only and (args.ranking_dir or args.execute or not args.yes):
        print("--probe-only needs --yes (it spends YouTube quota), cannot be combined with --execute or --ranking-dir; nothing was written.")
        return 2
    if args.execute and not args.yes:
        print("Refusing to write without --yes (nothing was written).")
        return 2
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    if args.execute and not bucket_name:
        print("YOBI_HISTORY_BUCKET is not configured; refusing to write.")
        return 2
    if args.execute and not args.writers_deployed:
        print("Refusing to write without --writers-deployed: older writer functions erase stored starts (nothing was written).")
        return 2
    checkpoint_path, ledger_path = Path(args.checkpoint), Path(args.ledger)
    outputs = _checkpoint_files(checkpoint_path) if args.execute else {"--checkpoint": checkpoint_path}  # a dry run reads it; only a run that executes saves it
    refusal = overwrite_refusal(ledger_path, outputs, report=Path(args.report_file) if args.report_file else None)
    if refusal:
        print(f"{refusal}; nothing was written.")
        return 2
    try:
        with exclusive_use({"--ledger": ledger_path, "--checkpoint": checkpoint_path} if args.execute else {}):
            return _run(args, bucket_name)
    except FileInUseError as exc:
        print(f"{exc}; nothing was written.")
        return 2


def _run(args: argparse.Namespace, bucket_name: str | None) -> int:
    """The rest of main, with the files it writes held (see exclusive_use)."""
    try:
        checkpoint = Checkpoint.load(Path(args.checkpoint))
    except CheckpointError as exc:
        print(f"--checkpoint cannot be used ({exc}); nothing was written.")
        return 2
    if args.execute and Path(args.ledger).exists() and Path(args.ledger).stat().st_size:
        from stores.dynamodb_store import VIDEO_MASTER_TABLE

        try:
            Ledger.check_appendable(Path(args.ledger), bucket_name, VIDEO_MASTER_TABLE)
        except (OSError, LedgerError) as exc:
            print(f"--ledger cannot be used ({exc}); nothing was written.")
            return 2

    creator_ids: set[str] | None = None
    if args.organization or args.creator:
        from tracking.creator_master import load_creators

        creator_ids = {c.creator_id for c in load_creators() if args.organization and c.organization == args.organization} | set(args.creator)
        if not creator_ids:
            print("The organization/creator filter matched no creator; nothing was done.")
            return 2
    manifest_store = None
    write_start = None
    if args.ranking_dir:
        rows = rows_from_ranking_dir(Path(args.ranking_dir))
    else:
        from stores import dynamodb_store

        write_start = dynamodb_store.set_video_actual_start
        if creator_ids is not None:
            # A scoped run reads only those creators' items through the creatorId index (bounded), never the whole table.
            rows = [
                CatalogRow(v.video_id, v.content_type, v.live_status, v.actual_start_at, None, v.creator_id, v.actual_start_backfill_run)
                for creator_id in sorted(creator_ids)
                for v in dynamodb_store.get_videos_by_creator(creator_id)
            ]
        else:
            rows = rows_from_master_items(scan_catalog_items(Pacer(args.max_read_units_per_second)))
        if args.execute:
            from tracking.tracking_manifest import S3TrackingManifestStore

            manifest_store = S3TrackingManifestStore(bucket_name)
    print(f"=== F37 actual-start backfill -- {'PROBE ONLY (YouTube requests, no writes)' if args.probe_only else 'EXECUTE (writes)' if args.execute else 'DRY RUN (no external call, no write)'} ===")
    summary = run_backfill(
        rows,
        execute=args.execute or args.probe_only,
        probe_only=args.probe_only,
        creator_ids=creator_ids,
        batch_size=args.batch_size,
        max_batches=args.max_batches,
        checkpoint=checkpoint,
        retry_unavailable=args.retry_unavailable,
        manifest_store=manifest_store,
        youtube_factory=_real_youtube_factory,
        write_start=write_start,
        write_pacer=Pacer(args.max_writes_per_second),
        ledger=Ledger(Path(args.ledger)) if args.execute else None,
        read_start_now=_paced(read_current_start, Pacer(args.max_read_units_per_second)),
    )
    summary["minutesOfWritingAtThisPace"] = round(summary["masterWritesPlannedMax"] / args.max_writes_per_second / 60, 1)
    _print_summary(summary)
    report_written = write_report(Path(args.report_file), summary, Path(args.ledger)) if args.report_file else True
    print(f"\nRESULT: {summary['status']}")
    return 0 if summary["status"] in (STATUS_DRY_RUN, STATUS_COMPLETE) and report_written else 1  # the run is over; a lost report makes it exit 1


if __name__ == "__main__":
    sys.exit(main())

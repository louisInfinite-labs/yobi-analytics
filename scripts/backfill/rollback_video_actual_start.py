"""Undo the F37 actual-start backfill: remove exactly the `actualStartAt` values the backfill's own writes stored, and nothing else.

Proof of ownership. Every backfill write stores, in the same UpdateItem, the start and `actualStartBackfillRun` (that run's id), and the ledger records
the id BEFORE the write. Writers carry the id along with the start, into the tracking manifest too; a history writer that also holds the identical time
on its own authority (its own observation, or an unmarked copy) drops the id. A stored copy belongs to the backfill only when it carries a run id of
this ledger AND holds the time the ledger records. The time alone proves nothing: the history worker or the completion lifecycle can store the identical
time. A copy without that proof is NEVER removed or overwritten, and there is no option that does.

Each (videoId, value) is looked at in two places, Video Master (strongly consistent read) and the tracking manifest:

| The copy | Result |
|---|---|
| the value with a run id of this ledger | removed (value and id, conditional on both), whatever the ledger recorded: written, failed, rejected or nothing |
| another value with a run id of this ledger | ambiguous: left, listed for review (someone changed the value or the file) |
| the value with another run's id | left: that run's ledger owns it (`otherRun`) |
| the value without an id, and every run of this ledger recorded that its write was refused | left, not this ledger's (`independent`) |
| the value without an id, in any other case | ambiguous: left, listed for review (`unproven`; `reobserved` after an earlier rollback) |
| an ambiguous copy that an operator accepted with --accept-kept | left (`kept`) |
| absent, or another value without this ledger's id | nothing to do |

Video Master decides about the manifest. Where the manifest holds the value with a run id of this ledger but Video Master holds that value without any id,
someone else stands behind the date now: the manifest keeps it and only the stale id is dropped. Video Master is read again as each manifest copy is
written, and once more after a copy is cleared. Where such a confirmation appeared (or disappeared) meanwhile, the copy is left (or put back) with its
date, counted as failed, and decided afresh by the next run.

Ambiguous copies are resolved by a person: check them, then list the ones that stay in a file and record that with --accept-kept. Nothing is deleted by
that; a copy with the recorded value and this ledger's run id is still removed by --execute whatever was accepted.

Progress is recorded in the same ledger ("removing" before a change, "rolledBack" after it), so a stopped or failed run is finished by running it again,
and running it again changes nothing more.

--verify (read only) is the only thing that finishes a rollback. It succeeds only if the file is a valid ledger of this bucket and table with an
unbroken last line, every entry has a recorded rollback or acceptance, nothing of this ledger is still stored and nothing is ambiguous. It also scans
all of Video Master and every manifest shard for values carrying any backfill run id: one of this ledger's runs on a video the ledger does not list
means lines are missing; a run the ledger does not know means this file is not all the evidence (roll back and verify that run's ledger, or, if its values
are meant to stay, name it with --other-run). An --execute run is never final by itself: a history worker that read an item before its removal can store
the value and id again, so run --verify after the next daily pipeline, and repeat --execute and --verify until it reports VERIFIED. A ledger covers only
its own runs: verify every ledger used. Not detectable: a value that has lost its run id AND whose ledger lines are gone.

What it does not undo: ranking results already built (the next daily reducer run rebuilds them), and starts a switched-on writer function observes
itself (switch the writers off first if the field must stay absent). Run it while no backfill is running and outside the daily pipeline. Last resort for
data loss: DynamoDB point-in-time recovery into a new table.

Safety: dry run by default (reads only the ledger); --reconcile and --verify also read Video Master and the manifest and write nothing; --execute needs
--yes and --accept-kept needs --yes (it writes only the ledger); all but the dry run need YOBI_HISTORY_BUCKET, and the ledger must name that bucket and
this Video Master table; reads and writes are paced; one rollback or backfill at a time per ledger (--execute, --accept-kept and --verify hold a lock on it
and a second process is turned away); --report-file may replace only an earlier report, never a ledger, a checkpoint, the --accept-kept file or any other file.

Exit codes: 0 dry run, or nothing failed and nothing ambiguous (--verify: VERIFIED); 1 PARTIAL (something failed: re-run), NEEDS REVIEW (ambiguous
copies were left) or NOT VERIFIED; 2 a guard refused to start, including a file that is not a usable ledger.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterable

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from botocore.exceptions import ClientError  # noqa: E402

from scripts.backfill.backfill_video_actual_start import (  # noqa: E402
    DEFAULT_MAX_READ_UNITS_PER_SECOND,
    DEFAULT_MAX_WRITES_PER_SECOND,
    FileInUseError,
    Ledger,
    LedgerEntry,
    LedgerError,
    Pacer,
    exclusive_use,
    overwrite_refusal,
    write_report,
    scan_catalog_items,
)
from stores.history_store import HISTORY_SHARD_COUNT, shard_for_video  # noqa: E402
from tracking.tracking_manifest import ManifestEntry, patch_shard  # noqa: E402
from tracking.video_master import ACTUAL_START_BACKFILL_RUN_ATTR  # noqa: E402

STATE_REMOVING = "removing"
STATE_ROLLED_BACK = "rolledBack"
STATE_KEPT = "keptByOperator"

STATUS_COMPLETE = "COMPLETE"
STATUS_RECONCILED = "RECONCILED (nothing was written)"
STATUS_PARTIAL = "PARTIAL (re-run --execute)"
STATUS_NEEDS_REVIEW = "NEEDS REVIEW (ambiguous values were left in place)"
STATUS_VERIFIED = "VERIFIED (nothing of this ledger is left to remove)"
STATUS_NOT_VERIFIED = "NOT VERIFIED"
NOT_FINAL_NOTE = ("Not final yet: a history-writer run that read an item before its removal can store it again. After the next daily pipeline run "
                  "--verify.")

_OUTCOMES = ("removed", "otherRun", "independent", "kept", "reobserved", "alreadyRolledBack", "alreadyGone", "notLanded")


@dataclass(frozen=True)
class StoredStart:
    """One stored copy of a start: Video Master's or the manifest's value and the backfill run id beside it (both None when absent)."""

    value: str | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class Decision:
    """What one ledger entry calls for: the outcome's name, which copies to remove, which are ambiguous, and whether to record it as rolled back."""

    outcome: str
    remove_master: bool = False
    clear_manifest: bool = False
    settled: bool = False  # record "rolledBack" once the changes are made
    ambiguous: tuple[str, ...] = ()  # "videoMaster" / "manifest": copies of the value whose writer cannot be established
    drop_manifest_run: bool = False  # the manifest keeps the date and loses only a stale run id

    @property
    def changes_stored_data(self) -> bool:
        """Whether --execute would write anything for this entry."""
        return self.remove_master or self.clear_manifest or self.drop_manifest_run


def planned_entries(ledger_path: Path) -> list[LedgerEntry]:
    """Every (videoId, value) the ledger knows, in a stable order. Raises LedgerError for a file that is not a usable ledger."""
    return [entry for _key, entry in sorted(Ledger.entries(ledger_path).items())]


def _video_master_table() -> Any:
    """The Video Master table, through this repository's own cached resource."""
    from stores import dynamodb_store

    return dynamodb_store._resource().Table(dynamodb_store.VIDEO_MASTER_TABLE)  # noqa: SLF001 - this repository's own resource cache


def read_start(video_id: str, *, table: Any = None) -> StoredStart:
    """One strongly consistent read of the item's start and the backfill run that stored it (both None when absent)."""
    table = table or _video_master_table()
    item = table.get_item(
        Key={"videoId": video_id},
        ConsistentRead=True,
        ProjectionExpression="#actualStartAt, #run",
        ExpressionAttributeNames={"#actualStartAt": "actualStartAt", "#run": ACTUAL_START_BACKFILL_RUN_ATTR},
    ).get("Item") or {}
    return StoredStart(item.get("actualStartAt"), item.get(ACTUAL_START_BACKFILL_RUN_ATTR))


def remove_actual_start(video_id: str, value: str, run_id: str, *, table: Any = None) -> bool:
    """Remove the start and its run id only while both are still exactly as read. False when they are not. A run id is required: a value without one
    is never removed."""
    if not run_id:
        raise ValueError("a start without a backfill run id is never removed")
    table = table or _video_master_table()
    try:
        table.update_item(
            Key={"videoId": video_id},
            UpdateExpression="REMOVE #actualStartAt, #run",
            ConditionExpression="#actualStartAt = :value AND #run = :run",
            ExpressionAttributeNames={"#actualStartAt": "actualStartAt", "#run": ACTUAL_START_BACKFILL_RUN_ATTR},
            ExpressionAttributeValues={":value": value, ":run": run_id},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _ownership(entry: LedgerEntry, copy: StoredStart) -> str:
    """Whose this stored copy is, as far as it can be established: "absent", "owned", "other", "unmarked" or "changed" (this ledger's run id beside
    another value)."""
    if copy.value is None:
        return "absent"
    if copy.value != entry.actual_start_at:
        return "changed" if copy.run_id in entry.run_ids else "absent"
    if copy.run_id is None:
        return "unmarked"
    return "owned" if copy.run_id in entry.run_ids else "other"


def _manifest_change(value: str, master: StoredStart) -> str:
    """What may happen to a manifest copy holding `value` with a run id of this ledger, given what Video Master holds: "dropRunId" when it holds that very
    value without a run id (the date stays, only the stale id goes), otherwise "clear". That includes this ledger's own copy stored again by a late
    whole-item write: nobody else stands behind it, and --verify finds the Video Master copy."""
    return "dropRunId" if master.value == value and master.run_id is None else "clear"


def decide(entry: LedgerEntry, master: StoredStart, manifest: StoredStart) -> Decision:
    """The table in this module's docstring, as one pure function."""
    kinds = {"videoMaster": _ownership(entry, master), "manifest": _ownership(entry, manifest)}
    remove_master = kinds["videoMaster"] == "owned"
    drop_run = kinds["manifest"] == "owned" and kinds["videoMaster"] == "unmarked"
    clear_manifest = kinds["manifest"] == "owned" and not drop_run
    unmarked = tuple(place for place, kind in kinds.items() if kind == "unmarked")
    changed = tuple(place for place, kind in kinds.items() if kind == "changed")
    ambiguous = () if entry.kept else changed + (() if entry.never_written else unmarked)
    changes = remove_master or clear_manifest
    rolled_back = entry.state == STATE_ROLLED_BACK
    if changes:
        outcome = "removed" if remove_master else "alreadyRolledBack" if rolled_back else "alreadyGone"
    elif ambiguous:
        outcome = "reobserved" if rolled_back else "unproven"
    elif unmarked or changed:
        outcome = "independent" if entry.never_written and not changed else "kept"
    elif "other" in kinds.values():
        outcome = "otherRun"
    elif rolled_back:
        outcome = "alreadyRolledBack"
    else:
        outcome = "alreadyGone" if entry.state in ("written", STATE_REMOVING) else "notLanded"
    settled = not ambiguous and (changes or drop_run or not rolled_back)
    return Decision(outcome, remove_master, clear_manifest, settled, ambiguous, drop_run)


def _patch_manifest_copies(
    manifest_store: Any, shard: int, planned: dict[str, list[tuple[str, frozenset[str], str]]], *, read: Callable[[str], StoredStart],
    patch: Callable[..., Any], read_pacer: Pacer | None,
) -> tuple[dict[str, str], set[str]]:
    """Make one shard's planned manifest changes, each only if Video Master still calls for it as the copy is replaced.

    Returns (videoId -> the change made, videoIds whose cleared date had to be put back). A video missing from the first was left alone. Raises when the
    shard or Video Master cannot be read or written."""
    applied: dict[str, str] = {}
    cleared: dict[str, str] = {}  # videoId -> the date removed from the manifest

    def look(video_id: str) -> StoredStart:
        """Video Master's copy now, paced."""
        if read_pacer is not None:
            read_pacer.wait()
        return read(video_id)

    def apply(current: list[ManifestEntry]) -> list[ManifestEntry]:
        """The shard's entries with the changes made; both ownership and Video Master are checked again on the entries being replaced."""
        applied.clear()
        cleared.clear()
        result = []
        for item in current:
            for value, run_ids, change in planned.get(item.video_id, ()):
                if item.actual_start_at != value or item.actual_start_backfill_run not in run_ids:
                    continue
                if _manifest_change(value, look(item.video_id)) != change:
                    continue  # Video Master changed after the decision: this copy is left as it is
                applied[item.video_id] = change
                if change == "clear":
                    cleared[item.video_id] = value
                item = replace(item, actual_start_at=value if change == "dropRunId" else None, actual_start_backfill_run=None)
            result.append(item)
        return result

    patch(manifest_store, shard, apply)
    # Video Master and the manifest cannot be written together: a writer can confirm a date between the look above and the shard write landing.
    confirmed = {video_id: value for video_id, value in cleared.items() if _manifest_change(value, look(video_id)) == "dropRunId"}
    if confirmed:
        patch(manifest_store, shard, lambda current: [
            replace(item, actual_start_at=confirmed[item.video_id]) if item.video_id in confirmed and item.actual_start_at is None else item
            for item in current])
    return applied, set(confirmed)


def run_rollback(
    entries: Iterable[LedgerEntry],
    *,
    manifest_store: Any,
    ledger: Ledger | None = None,
    execute: bool = True,
    read: Callable[[str], StoredStart] = read_start,
    remove: Callable[[str, str, str], bool] = remove_actual_start,
    patch: Callable[..., Any] = patch_shard,
    read_pacer: Pacer | None = None,
    write_pacer: Pacer | None = None,
) -> dict[str, Any]:
    """Reconcile the ledger entries with what is stored and, with execute=True, remove this ledger's own copies.

    Works one manifest shard at a time: read, decide, record "removing", remove from Video Master, patch the manifest once, record "rolledBack". Anything
    that fails is counted, leaves its entry unsettled and is finished by the next run. Without execute nothing at all is written.
    """
    by_shard: dict[int, list[LedgerEntry]] = {}
    for entry in entries:
        by_shard.setdefault(shard_for_video(entry.video_id), []).append(entry)
    outcomes: Counter[str] = Counter()
    unproven: list[dict[str, str]] = []
    summary: dict[str, Any] = {"planned": sum(map(len, by_shard.values())), "failed": 0, "manifestFailed": 0,
                               "manifestShardsPatched": 0, "manifestEntriesCleared": 0, "manifestRunIdsDropped": 0, "pendingChanges": 0}

    def failed(video_id: str, what: str, exc: Exception | None = None) -> None:
        """Report one video's failed step and count it."""
        print(f"{what} failed for {video_id}: {type(exc).__name__ if exc else 'the item changed after it was read'}", file=sys.stderr)
        summary["failed"] += 1

    for shard, group in sorted(by_shard.items()):
        try:
            manifest = {item.video_id: StoredStart(item.actual_start_at, item.actual_start_backfill_run)
                        for item in manifest_store.read_shard_for_patch(shard)[0]}
        except Exception as exc:  # nothing is changed for a shard whose manifest cannot be read
            for entry in group:
                failed(entry.video_id, "manifest read", exc)
            continue
        decided: list[tuple[LedgerEntry, StoredStart, Decision]] = []
        for entry in group:
            if read_pacer is not None:
                read_pacer.wait()
            try:
                stored = read(entry.video_id)
            except Exception as exc:
                failed(entry.video_id, "read", exc)
                continue
            copy = manifest.get(entry.video_id, StoredStart())
            decision = decide(entry, stored, copy)
            decided.append((entry, stored, decision))
            if decision.ambiguous:
                in_master = "videoMaster" in decision.ambiguous
                unproven.append({"videoId": entry.video_id, "actualStartAt": entry.actual_start_at, "ledgerState": entry.state,
                                 "storedValue": (stored if in_master else copy).value, "storedIn": "videoMaster" if in_master else "manifestOnly"})
        if not execute:
            outcomes.update(decision.outcome for _entry, _stored, decision in decided)
            summary["pendingChanges"] += sum(d.changes_stored_data for _entry, _stored, d in decided)
            continue
        if ledger is not None:  # recorded BEFORE the changes: a stopped run still knows these are its own to finish
            ledger.append({"videoId": e.video_id, "actualStartAt": e.actual_start_at, "state": STATE_REMOVING}
                          for e, _stored, d in decided if d.remove_master or d.clear_manifest)
        planned: dict[str, list[tuple[str, frozenset[str], str]]] = {}  # videoId -> (value, this ledger's run ids, change)
        done: list[LedgerEntry] = []
        for entry, stored, decision in decided:
            if decision.remove_master:
                if write_pacer is not None:
                    write_pacer.wait()
                try:
                    if not remove(entry.video_id, entry.actual_start_at, stored.run_id):
                        failed(entry.video_id, "removal")  # the next run reads it again and decides afresh
                        continue
                except Exception as exc:
                    failed(entry.video_id, "removal", exc)
                    continue
            outcomes[decision.outcome] += 1
            if decision.clear_manifest or decision.drop_manifest_run:
                planned.setdefault(entry.video_id, []).append((entry.actual_start_at, entry.run_ids, "clear" if decision.clear_manifest else "dropRunId"))
            if decision.settled:
                done.append(entry)
        if planned:
            try:
                applied, put_back = _patch_manifest_copies(manifest_store, shard, planned, read=read, patch=patch, read_pacer=read_pacer)
                summary["manifestShardsPatched"] += 1
                summary["manifestEntriesCleared"] += sum(change == "clear" for video_id, change in applied.items() if video_id not in put_back)
                summary["manifestRunIdsDropped"] += sum(change == "dropRunId" for change in applied.values())
                conflicts = (set(planned) - set(applied)) | put_back
                for video_id in sorted(conflicts):
                    failed(video_id, "manifest change")
                done = [entry for entry in done if entry.video_id not in conflicts]
            except Exception as exc:  # Video Master is done; the entries stay unsettled so the next run finishes the manifest
                print(f"manifest patch failed for shard {shard:02d}: {type(exc).__name__}", file=sys.stderr)
                summary["manifestFailed"] += len(planned)
                done = [entry for entry in done if entry.video_id not in planned]
        if ledger is not None:
            ledger.append({"videoId": e.video_id, "actualStartAt": e.actual_start_at, "state": STATE_ROLLED_BACK} for e in done)

    for name in _OUTCOMES:
        summary[name] = outcomes[name]
    summary["unproven"] = len(unproven)
    summary["unprovenVideos"] = unproven
    if summary["failed"] or summary["manifestFailed"]:
        summary["status"] = STATUS_PARTIAL
    else:
        summary["status"] = STATUS_NEEDS_REVIEW if unproven else STATUS_COMPLETE
    return summary


def verification_gaps(summary: dict[str, Any], entries: Iterable[LedgerEntry], *, unfinished_line: bool) -> list[str]:
    """Why this ledger's rollback cannot be called finished; empty when it can. `summary` is a run_rollback(execute=False) result."""
    reasons = []
    if summary["failed"] or summary["manifestFailed"]:
        reasons.append(f"{summary['failed'] + summary['manifestFailed']} read(s) failed: run --verify again")
    if summary["pendingChanges"]:
        reasons.append(f"{summary['pendingChanges']} entr(ies) still have a copy this ledger wrote: run --execute")
    if summary["unproven"]:
        reasons.append(f"{summary['unproven']} value(s) cannot be attributed and were preserved: review them, then record those that stay with --accept-kept")
    unrecorded = sum(1 for entry in entries if entry.state != STATE_ROLLED_BACK and not entry.kept)
    if unrecorded:
        reasons.append(f"{unrecorded} entr(ies) have no recorded rollback: run --execute")
    if unfinished_line:
        reasons.append("the ledger's last line is unfinished: run --execute, which repairs it")
    return reasons


def stored_marked_copies(manifest_store: Any, *, read_pacer: Pacer, table: Any = None) -> list[tuple[str, str, str]]:
    """(videoId, run id, where) for every stored start that carries a backfill run id, from the whole of Video Master (strongly consistent) and every
    manifest shard. Read only; raises when any part cannot be read, so an incomplete answer is never returned."""
    found = [(item["videoId"], item[ACTUAL_START_BACKFILL_RUN_ATTR], "videoMaster")
             for item in scan_catalog_items(read_pacer, table=table, consistent=True)
             if item.get("actualStartAt") and item.get(ACTUAL_START_BACKFILL_RUN_ATTR)]
    for shard in range(HISTORY_SHARD_COUNT):
        found += [(entry.video_id, entry.actual_start_backfill_run, "manifest")
                  for entry in manifest_store.read_shard_for_patch(shard)[0]
                  if entry.actual_start_at and entry.actual_start_backfill_run]
    return found


def uncovered_copies(
    copies: Iterable[tuple[str, str, str]], entries: Iterable[LedgerEntry], ledger_runs: frozenset[str], other_runs: frozenset[str] = frozenset()
) -> list[str]:
    """Why the stored marked values show that this ledger is not all the evidence; empty when they do not. `other_runs`: runs of other ledgers whose
    values the operator says stay."""
    listed = {(entry.video_id, run_id) for entry in entries for run_id in entry.run_ids}
    unlisted: set[str] = set()
    unknown: dict[str, set[str]] = {}
    for video_id, run_id, _where in copies:
        if run_id in ledger_runs:
            if (video_id, run_id) not in listed:
                unlisted.add(video_id)
        elif run_id not in other_runs:
            unknown.setdefault(run_id, set()).add(video_id)
    reasons = []
    if unlisted:
        reasons.append(f"{len(unlisted)} video(s) carry a run id of this ledger but are not listed for it, so lines are missing from this file (an "
                       f"older copy, or a cut-off end): find the complete ledger. For example: {sorted(unlisted)[:5]}")
    for run_id, videos in sorted(unknown.items()):
        reasons.append(f"{len(videos)} video(s) carry run {run_id}, which this ledger does not know: roll back and verify that run's ledger, or, if "
                       f"those values are meant to stay, add --other-run {run_id}")
    return reasons


def accept_kept(
    entries: list[LedgerEntry], accepted: Any, *, manifest_store: Any, ledger: Ledger, read: Callable[[str], StoredStart] = read_start,
    read_pacer: Pacer | None = None,
) -> int:
    """Record that an operator reviewed these ambiguous copies and they stay. All or nothing: raises ValueError unless `accepted` is a non-empty list
    of {videoId, actualStartAt} and every one of them is ambiguous right now. Writes only the ledger."""
    if not isinstance(accepted, list) or not accepted or not all(
            isinstance(item, dict) and isinstance(item.get("videoId"), str) and isinstance(item.get("actualStartAt"), str) for item in accepted):
        raise ValueError("expected a non-empty JSON list of objects with videoId and actualStartAt")
    wanted = {(item["videoId"], item["actualStartAt"]) for item in accepted}
    known = {(entry.video_id, entry.actual_start_at): entry for entry in entries}
    unknown = sorted(wanted - set(known))
    if unknown:
        raise ValueError(f"not in this ledger: {unknown[:5]}")
    summary = run_rollback([known[key] for key in sorted(wanted)], manifest_store=manifest_store, execute=False, read=read, read_pacer=read_pacer)
    ambiguous = {(item["videoId"], item["actualStartAt"]) for item in summary["unprovenVideos"]}
    if summary["failed"] or wanted - ambiguous:
        raise ValueError(f"not ambiguous at the moment (or unreadable): {sorted(wanted - ambiguous)[:5]}")
    ledger.append({"videoId": video_id, "actualStartAt": value, "state": STATE_KEPT} for video_id, value in sorted(wanted))
    return len(wanted)


def _print_summary(summary: dict[str, Any], *, listed: int = 20) -> None:
    """Every counter, then the first ambiguous videos."""
    for key, value in summary.items():
        if key not in ("unprovenVideos", "notVerifiedReasons"):
            print(f"{key}: {value}")
    for item in summary["unprovenVideos"][:listed]:
        differs = f", stored value {item['storedValue']}" if item["storedValue"] != item["actualStartAt"] else ""
        print(f"  unproven {item['videoId']} {item['actualStartAt']} (ledger: {item['ledgerState']}, in {item['storedIn']}{differs})")
    if len(summary["unprovenVideos"]) > listed:
        print(f"  ... {len(summary['unprovenVideos']) - listed} more (see --report-file)")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dry run by default."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--ledger", required=True, help="The ledger the backfill wrote (this tool records its progress in it).")
    parser.add_argument("--reconcile", action="store_true", help="Read Video Master and the manifest and report what --execute would do. Writes nothing.")
    parser.add_argument("--execute", action="store_true", help="Remove this ledger's own copies. Without it no data is written.")
    parser.add_argument("--verify", action="store_true", help="Read only. Succeed only when this ledger's rollback is complete and nothing is ambiguous.")
    parser.add_argument("--accept-kept", metavar="FILE",
                        help="JSON list of {videoId, actualStartAt} you reviewed: record that these ambiguous values stay. Writes only the ledger.")
    parser.add_argument("--other-run", action="append", default=[], metavar="RUN_ID",
                        help="With --verify: a run of another ledger whose stored values are meant to stay. Repeat for each.")
    parser.add_argument("--yes", action="store_true", help="Required with --execute and --accept-kept.")
    parser.add_argument("--report-file", help="Write the summary, with every ambiguous video, as JSON to this file.")
    parser.add_argument("--max-writes-per-second", type=float, default=DEFAULT_MAX_WRITES_PER_SECOND, help="Video Master write pace.")
    parser.add_argument("--max-reads-per-second", type=float, default=DEFAULT_MAX_READ_UNITS_PER_SECOND, help="Video Master read pace.")
    args = parser.parse_args(argv)

    if args.max_writes_per_second <= 0 or args.max_reads_per_second <= 0:
        print("--max-writes-per-second and --max-reads-per-second must be positive.")
        return 2
    accepting = args.accept_kept is not None
    if args.execute + args.reconcile + args.verify + accepting > 1:
        print("Choose one of --reconcile, --execute, --verify or --accept-kept (nothing was written).")
        return 2
    if (args.execute or accepting) and not args.yes:
        print("Refusing to write without --yes (nothing was written).")
        return 2
    if args.other_run and not args.verify:
        print("--other-run is only used with --verify (nothing was written).")
        return 2
    reads = args.reconcile or args.verify or accepting
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    if (args.execute or reads) and not bucket_name:
        print("YOBI_HISTORY_BUCKET is not configured; refusing to run.")
        return 2
    ledger_path = Path(args.ledger)
    refusal = overwrite_refusal(ledger_path, {}, report=Path(args.report_file) if args.report_file else None,
                                reserved={"--accept-kept": Path(args.accept_kept)} if accepting else None)
    if refusal:
        print(f"{refusal}; nothing was written.")
        return 2
    try:
        held = {"--ledger": ledger_path} if (args.execute or args.verify or accepting) and ledger_path.is_file() else {}  # a missing file is refused by the load
        with exclusive_use(held, optional=args.verify):  # a read-only look needs no lock when none can be made
            return _run(args, ledger_path, bucket_name or "", accepting=accepting, reads=reads)
    except FileInUseError as exc:
        print(f"{exc}; nothing was read or written.")
        return 2


def _run(args: argparse.Namespace, ledger_path: Path, bucket_name: str, *, accepting: bool, reads: bool) -> int:
    """The rest of main, with the ledger held when this run writes it or declares the rollback finished."""
    try:
        loaded = Ledger.load(ledger_path)
    except (OSError, LedgerError) as exc:
        print(f"The ledger cannot be used ({exc}); nothing was written.")
        return 2
    entries = [entry for _key, entry in sorted(loaded.entries.items())]
    own = sorted(set(args.other_run) & loaded.run_ids)
    if own:
        print(f"--other-run names a run of this ledger ({', '.join(own)}); nothing was read or written.")
        return 2
    if args.execute or reads:
        from stores.dynamodb_store import VIDEO_MASTER_TABLE

        if loaded.targets != {(bucket_name, VIDEO_MASTER_TABLE)}:
            print("This ledger records writes to another history bucket or Video Master table, so it proves nothing here; nothing was written.")
            return 2

    mode = ("EXECUTE (writes)" if args.execute else "VERIFY (reads, no write)" if args.verify else "ACCEPT KEPT (writes the ledger only)" if accepting
            else "RECONCILE (reads, no write)" if reads else "DRY RUN (ledger only)")
    print(f"=== F37 actual-start rollback -- {mode} ===")
    if args.reconcile or args.verify:
        print("(read only: counts such as removed say what --execute would do; nothing is changed)")
    print(f"ledgerEntries: {len(entries)}")
    for state, count in sorted(Counter(entry.state for entry in entries).items()):
        print(f"  recorded {state}: {count}")
    if not (args.execute or reads):
        print("\nRESULT: DRY RUN")
        return 0
    from tracking.tracking_manifest import S3TrackingManifestStore

    manifest_store = S3TrackingManifestStore(bucket_name)
    if accepting:
        try:
            accepted = json.loads(Path(args.accept_kept).read_text(encoding="utf-8"))
            Ledger(ledger_path)._drop_torn_line()  # noqa: SLF001 - the same repair every append makes
            count = accept_kept(entries, accepted, manifest_store=manifest_store, ledger=Ledger(ledger_path), read_pacer=Pacer(args.max_reads_per_second))
        except (OSError, ValueError) as exc:
            print(f"Nothing was accepted: {exc}")
            return 2
        print(f"\nRESULT: {count} value(s) recorded as staying (no data was changed). Run --execute, then --verify.")
        return 0
    if args.execute:
        Ledger(ledger_path)._drop_torn_line()  # noqa: SLF001 - repaired even when this run has nothing to record
    summary = run_rollback(
        entries,
        manifest_store=manifest_store,
        ledger=Ledger(ledger_path) if args.execute else None,
        execute=args.execute,
        read_pacer=Pacer(args.max_reads_per_second),
        write_pacer=Pacer(args.max_writes_per_second),
    )
    clean = summary["status"] == STATUS_COMPLETE
    if args.verify:
        reasons = verification_gaps(summary, entries, unfinished_line=loaded.unfinished_line)
        try:
            copies = stored_marked_copies(manifest_store, read_pacer=Pacer(args.max_reads_per_second))
            reasons += uncovered_copies(copies, entries, loaded.run_ids, frozenset(args.other_run))
        except Exception as exc:  # without the whole picture nothing is verified
            reasons.append(f"the stored values could not all be scanned ({type(exc).__name__}): run --verify again")
        summary["otherRunsAccepted"] = sorted(set(args.other_run))
        clean = not reasons
        summary["status"] = STATUS_VERIFIED if clean else STATUS_NOT_VERIFIED
        summary["notVerifiedReasons"] = reasons
    elif clean and not args.execute:
        summary["status"] = STATUS_RECONCILED
    _print_summary(summary)
    report_written = write_report(Path(args.report_file), summary, ledger_path) if args.report_file else True
    print(f"\nRESULT: {summary['status']}")
    for reason in summary.get("notVerifiedReasons", ()):
        print(f"  - {reason}")
    if args.execute and (summary["removed"] or summary["manifestEntriesCleared"] or summary["manifestRunIdsDropped"]):
        print(NOT_FINAL_NOTE)
    return 0 if clean and report_written else 1  # the run is over; a lost report makes it exit 1


if __name__ == "__main__":
    sys.exit(main())

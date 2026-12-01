"""Undo the F37 actual-start backfill: remove exactly the `actualStartAt` values the backfill's own writes stored.

Proof of ownership. Every backfill write stores, in the same UpdateItem, the start and `actualStartBackfillRun` (that run's id), and the ledger records
the id BEFORE the write. So whether a write landed never depends on its answer arriving, or on what the ledger says happened: it is read back. A start
carries the id of the run that stored it, or it was stored by something else.

For each (videoId, value) in the ledger, Video Master is read (strongly consistent) and the tracking manifest shard checked:

| Stored now | Result |
|---|---|
| the value with a run id of this ledger | removed (start and id, conditional on both), whatever the ledger recorded: written, failed, rejected or nothing |
| the value with another run's id | left: that run's ledger owns it (`otherRun`) |
| the value with no id, or only the manifest still has it for a write never confirmed | `unproven`: left and listed for review; `--remove-unproven` removes it |
| no value, another value or no item | nothing to remove; a manifest copy of a confirmed write is cleared |
| (entry already rolled back) the value with no id | left: stored again by something else since (`reobserved`) |

The manifest is changed only for a value this run removed, or a confirmed write (or earlier removal) that Video Master no longer holds. Progress is recorded in the same ledger
("removing" before a change, "rolledBack" after it), so a stopped or failed run is finished by running it again, and running it again changes nothing more.

What it does not undo: ranking results already built (the next daily reducer run rebuilds them), and a start a switched-on writer function observes again
afterwards (it carries no run id, so it is left; switch the writers off first if the field must stay absent). Run it while no backfill is running and
outside the daily pipeline: a history worker that read an item before its removal can store the old value and id again, which another run of this script
removes. So an --execute run is never final by itself: after the next daily pipeline run --verify, and repeat --execute and --verify until it reports
VERIFIED. Last resort for data loss: DynamoDB point-in-time recovery into a new table.

Safety: dry run by default (reads only the ledger); --reconcile and --verify also read Video Master and the manifest and write nothing; --execute needs
--yes; all three need YOBI_HISTORY_BUCKET; reads and writes are paced; one rollback or backfill at a time per ledger.

Exit codes: 0 dry run, or nothing failed and nothing unproven (--verify: and nothing left to remove); 1 PARTIAL (something failed: re-run), NEEDS REVIEW
(unproven values left) or NOT VERIFIED; 2 a guard refused to start.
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
    Ledger,
    LedgerEntry,
    Pacer,
)
from stores.history_store import shard_for_video  # noqa: E402
from tracking.tracking_manifest import ManifestEntry, patch_shard  # noqa: E402
from tracking.video_master import ACTUAL_START_BACKFILL_RUN_ATTR  # noqa: E402

STATE_REMOVING = "removing"
STATE_ROLLED_BACK = "rolledBack"
# The backfill (or an earlier rollback that proved ownership) knows this value was stored by it.
_CONFIRMED_STATES = ("written", STATE_REMOVING)

STATUS_COMPLETE = "COMPLETE"
STATUS_RECONCILED = "RECONCILED (nothing was written)"
STATUS_PARTIAL = "PARTIAL (re-run --execute)"
STATUS_NEEDS_REVIEW = "NEEDS REVIEW (unproven values were left in place)"
STATUS_VERIFIED = "VERIFIED (nothing of this ledger is left to remove)"
STATUS_NOT_VERIFIED = "NOT VERIFIED (run --execute, then --verify again)"
NOT_FINAL_NOTE = ("Not final yet: a history-writer run that read an item before its removal can store it again. After the next daily pipeline run "
                  "--verify.")


@dataclass(frozen=True)
class StoredStart:
    """What Video Master holds for one video right now."""

    value: str | None = None
    run_id: str | None = None


@dataclass(frozen=True)
class Decision:
    """What one ledger entry calls for: the outcome's name and which places to change."""

    outcome: str
    remove_master: bool = False
    clear_manifest: bool = False
    settled: bool = False  # record "rolledBack" once the changes are made


def planned_entries(ledger_path: Path) -> list[LedgerEntry]:
    """Every (videoId, value) the ledger knows, in a stable order. Raises ValueError for a damaged ledger."""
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


def remove_actual_start(video_id: str, value: str, run_id: str | None, *, table: Any = None) -> bool:
    """Remove the start and its run id only while both are still exactly as read (`run_id` None: still no id). False when they are not."""
    table = table or _video_master_table()
    values = {":value": value}
    if run_id is None:
        condition = "#actualStartAt = :value AND attribute_not_exists(#run)"
    else:
        condition = "#actualStartAt = :value AND #run = :run"
        values[":run"] = run_id
    try:
        table.update_item(
            Key={"videoId": video_id},
            UpdateExpression="REMOVE #actualStartAt, #run",
            ConditionExpression=condition,
            ExpressionAttributeNames={"#actualStartAt": "actualStartAt", "#run": ACTUAL_START_BACKFILL_RUN_ATTR},
            ExpressionAttributeValues=values,
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def decide(entry: LedgerEntry, stored: StoredStart, manifest_value: str | None, *, remove_unproven: bool = False) -> Decision:
    """The table in this module's docstring, as one pure function."""
    value = entry.actual_start_at
    in_manifest = manifest_value == value
    if stored.value == value:
        if stored.run_id in entry.run_ids:
            return Decision("removed", remove_master=True, clear_manifest=in_manifest, settled=True)
        if stored.run_id is not None:
            return Decision("otherRun")
        if entry.state == STATE_ROLLED_BACK:
            return Decision("reobserved")
        if remove_unproven:
            return Decision("removedUnproven", remove_master=True, clear_manifest=in_manifest, settled=True)
        return Decision("unproven")
    if entry.state == STATE_ROLLED_BACK:
        # A late manifest write (the daily collector or history worker) can bring the copy back after Video Master was cleaned. It is ours to clear only
        # if this value was confirmed as this tool's; an entry settled because its write never landed may see another writer's start there.
        late_copy = in_manifest and entry.confirmed
        return Decision("alreadyRolledBack", clear_manifest=late_copy, settled=late_copy)
    if entry.state in _CONFIRMED_STATES:
        return Decision("alreadyGone", clear_manifest=in_manifest, settled=True)
    if in_manifest:
        # The manifest has it, Video Master does not, and no answer ever confirmed this tool wrote it: the daily worker saves a start there first.
        return Decision("removedUnproven", clear_manifest=True, settled=True) if remove_unproven else Decision("unproven")
    return Decision("notLanded", settled=True)


def run_rollback(
    entries: Iterable[LedgerEntry],
    *,
    manifest_store: Any,
    ledger: Ledger | None = None,
    execute: bool = True,
    remove_unproven: bool = False,
    read: Callable[[str], StoredStart] = read_start,
    remove: Callable[[str, str, str | None], bool] = remove_actual_start,
    patch: Callable[..., Any] = patch_shard,
    read_pacer: Pacer | None = None,
    write_pacer: Pacer | None = None,
) -> dict[str, Any]:
    """Reconcile the ledger entries with what is stored and, with execute=True, remove this ledger's own values.

    Works one manifest shard at a time: read, decide, record "removing", remove from Video Master, patch the manifest once, record "rolledBack". Anything
    that fails is counted, leaves its entry unsettled and is finished by the next run. Without execute nothing at all is written.
    """
    by_shard: dict[int, list[LedgerEntry]] = {}
    for entry in entries:
        by_shard.setdefault(shard_for_video(entry.video_id), []).append(entry)
    outcomes: Counter[str] = Counter()
    unproven: list[dict[str, str]] = []
    summary: dict[str, Any] = {"planned": sum(map(len, by_shard.values())), "failed": 0, "manifestFailed": 0,
                               "manifestShardsPatched": 0, "manifestEntriesCleared": 0, "pendingChanges": 0}

    def failed(video_id: str, what: str, exc: Exception | None = None) -> None:
        """Report one video's failed step and count it."""
        print(f"{what} failed for {video_id}: {type(exc).__name__ if exc else 'the item changed after it was read'}", file=sys.stderr)
        summary["failed"] += 1

    for shard, group in sorted(by_shard.items()):
        try:
            manifest = {item.video_id: item.actual_start_at for item in manifest_store.read_shard_for_patch(shard)[0]}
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
            decision = decide(entry, stored, manifest.get(entry.video_id), remove_unproven=remove_unproven)
            decided.append((entry, stored, decision))
            if decision.outcome == "unproven":
                unproven.append({"videoId": entry.video_id, "actualStartAt": entry.actual_start_at, "ledgerState": entry.state,
                                 "storedIn": "videoMaster" if stored.value == entry.actual_start_at else "manifestOnly"})
        if not execute:
            outcomes.update(decision.outcome for _entry, _stored, decision in decided)
            summary["pendingChanges"] += sum(d.remove_master or d.clear_manifest for _entry, _stored, d in decided)
            continue
        if ledger is not None:  # recorded BEFORE the changes: a stopped run still knows these are its own to finish
            ledger.append({"videoId": e.video_id, "actualStartAt": e.actual_start_at, "state": STATE_REMOVING}
                          for e, _stored, d in decided if d.remove_master or d.clear_manifest)
        clear: dict[str, set[str]] = {}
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
            if decision.clear_manifest:
                clear.setdefault(entry.video_id, set()).add(entry.actual_start_at)
            if decision.settled:
                done.append(entry)
        if clear:

            def apply(current: list[ManifestEntry], clear: dict[str, set[str]] = clear) -> list[ManifestEntry]:
                """The shard's entries without the values being rolled back (any other value is kept)."""
                return [replace(item, actual_start_at=None) if item.actual_start_at in clear.get(item.video_id, ()) else item for item in current]

            try:
                patch(manifest_store, shard, apply)
                summary["manifestShardsPatched"] += 1
                summary["manifestEntriesCleared"] += len(clear)
            except Exception as exc:  # Video Master is done; the entries stay "removing" so the next run clears the manifest
                print(f"manifest patch failed for shard {shard:02d}: {type(exc).__name__}", file=sys.stderr)
                summary["manifestFailed"] += len(clear)
                done = [entry for entry in done if entry.video_id not in clear]
        if ledger is not None:
            ledger.append({"videoId": e.video_id, "actualStartAt": e.actual_start_at, "state": STATE_ROLLED_BACK} for e in done)

    for name in ("removed", "removedUnproven", "otherRun", "reobserved", "alreadyRolledBack", "alreadyGone", "notLanded"):
        summary[name] = outcomes[name]
    summary["unproven"] = len(unproven)
    summary["unprovenVideos"] = unproven
    if summary["failed"] or summary["manifestFailed"]:
        summary["status"] = STATUS_PARTIAL
    else:
        summary["status"] = STATUS_NEEDS_REVIEW if unproven else STATUS_COMPLETE
    return summary


def _print_summary(summary: dict[str, Any], *, listed: int = 20) -> None:
    """Every counter, then the first unproven videos."""
    for key, value in summary.items():
        if key != "unprovenVideos":
            print(f"{key}: {value}")
    for item in summary["unprovenVideos"][:listed]:
        print(f"  unproven {item['videoId']} {item['actualStartAt']} (ledger: {item['ledgerState']}, in {item['storedIn']})")
    if len(summary["unprovenVideos"]) > listed:
        print(f"  ... {len(summary['unprovenVideos']) - listed} more (see --report-file)")


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dry run by default."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--ledger", required=True, help="The ledger the backfill wrote (this tool records its progress in it).")
    parser.add_argument("--reconcile", action="store_true", help="Read Video Master and the manifest and report what --execute would do. Writes nothing.")
    parser.add_argument("--execute", action="store_true", help="Remove this ledger's values. Without it nothing is written.")
    parser.add_argument("--verify", action="store_true",
                        help="Read only, like --reconcile, but succeed only when nothing of this ledger is left to remove. Finishes a rollback.")
    parser.add_argument("--yes", action="store_true", help="Required with --execute: confirm production writes.")
    parser.add_argument("--remove-unproven", action="store_true",
                        help="Also remove recorded values that carry no run id. Check the listed videos first: another writer may have stored them.")
    parser.add_argument("--report-file", help="Write the summary, with every unproven video, as JSON to this file.")
    parser.add_argument("--max-writes-per-second", type=float, default=DEFAULT_MAX_WRITES_PER_SECOND, help="Video Master write pace.")
    parser.add_argument("--max-reads-per-second", type=float, default=DEFAULT_MAX_READ_UNITS_PER_SECOND, help="Video Master read pace.")
    args = parser.parse_args(argv)

    if args.max_writes_per_second <= 0 or args.max_reads_per_second <= 0:
        print("--max-writes-per-second and --max-reads-per-second must be positive.")
        return 2
    if args.execute + args.reconcile + args.verify > 1:
        print("Choose one of --reconcile, --execute or --verify (nothing was written).")
        return 2
    if args.execute and not args.yes:
        print("Refusing to write without --yes (nothing was written).")
        return 2
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    reads = args.reconcile or args.verify
    if (args.execute or reads) and not bucket_name:
        print("YOBI_HISTORY_BUCKET is not configured; refusing to run.")
        return 2
    try:
        entries = planned_entries(Path(args.ledger))
    except (OSError, ValueError) as exc:
        print(f"The ledger cannot be used ({exc}); nothing was written.")
        return 2

    mode = "EXECUTE (writes)" if args.execute else "VERIFY (reads, no write)" if args.verify else "RECONCILE (reads, no write)" if reads else "DRY RUN (ledger only)"
    print(f"=== F37 actual-start rollback -- {mode} ===")
    print(f"ledgerEntries: {len(entries)}")
    for state, count in sorted(Counter(entry.state for entry in entries).items()):
        print(f"  recorded {state}: {count}")
    if not (args.execute or reads):
        print("\nRESULT: DRY RUN")
        return 0
    from tracking.tracking_manifest import S3TrackingManifestStore

    summary = run_rollback(
        entries,
        manifest_store=S3TrackingManifestStore(bucket_name),
        ledger=Ledger(Path(args.ledger)) if args.execute else None,
        execute=args.execute,
        remove_unproven=args.remove_unproven,
        read_pacer=Pacer(args.max_reads_per_second),
        write_pacer=Pacer(args.max_writes_per_second),
    )
    clean = summary["status"] == STATUS_COMPLETE
    if args.verify:
        clean = clean and summary["pendingChanges"] == 0
        summary["status"] = STATUS_VERIFIED if clean else STATUS_NOT_VERIFIED
    elif clean and not args.execute:
        summary["status"] = STATUS_RECONCILED
    _print_summary(summary)
    if args.report_file:
        Path(args.report_file).write_text(json.dumps(summary, indent=2, sort_keys=True), encoding="utf-8")
    print(f"\nRESULT: {summary['status']}")
    if args.execute and (summary["removed"] or summary["removedUnproven"] or summary["manifestEntriesCleared"]):
        print(NOT_FINAL_NOTE)
    return 0 if clean else 1


if __name__ == "__main__":
    sys.exit(main())

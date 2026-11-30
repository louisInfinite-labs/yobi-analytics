"""Undo the F37 actual-start backfill: remove exactly the `actualStartAt` values its ledger says it wrote.

For each recorded (videoId, value):
1. Video Master: one conditional UpdateItem that removes actualStartAt only while it still equals the recorded value. A different value
   (written since by another job) or a missing item is left alone.
2. Tracking manifest: the same value is cleared from the video's entry, one conditional patch per shard.

Only entries recorded as "written" are removed. An "intent" with no outcome (the process stopped in between) is reported and left
unless --include-unconfirmed is given; "rejected" and "failed" entries are never touched.

What it does not undo: ranking results already built (the next daily reducer run rebuilds them), and a start that a deployed writer
function observes again afterwards (it is re-collected; stop that first if the field itself must stay absent). Last resort for data
loss: DynamoDB point-in-time recovery into a new table.

Safety: dry run by default (reads only the ledger); --execute needs --yes and YOBI_HISTORY_BUCKET; writes are paced like the
backfill's; re-running is harmless.

Exit codes: 0 dry run or COMPLETE; 1 PARTIAL (some removals failed: re-run); 2 a guard refused to start.
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))
sys.path.insert(0, str(REPO_ROOT))

from botocore.exceptions import ClientError  # noqa: E402

from scripts.backfill.backfill_video_actual_start import DEFAULT_MAX_WRITES_PER_SECOND, Ledger, Pacer  # noqa: E402
from stores.history_store import shard_for_video  # noqa: E402
from tracking.tracking_manifest import ManifestEntry, patch_shard  # noqa: E402


def planned_removals(ledger_path: Path, *, include_unconfirmed: bool = False) -> tuple[list[tuple[str, str]], int]:
    """((videoId, value) pairs to remove, number of unconfirmed entries left out)."""
    states = Ledger.latest(ledger_path)
    wanted = {"written", "intent"} if include_unconfirmed else {"written"}
    removals = sorted(key for key, state in states.items() if state in wanted)
    unconfirmed = 0 if include_unconfirmed else sum(1 for state in states.values() if state == "intent")
    return removals, unconfirmed


def remove_actual_start(video_id: str, value: str, *, table: Any = None) -> bool:
    """Remove actualStartAt from one item only while it equals `value`; False when the condition rejects it."""
    if table is None:
        from stores import dynamodb_store

        table = dynamodb_store._resource().Table(dynamodb_store.VIDEO_MASTER_TABLE)  # noqa: SLF001 - this repository's own resource cache
    try:
        table.update_item(
            Key={"videoId": video_id},
            UpdateExpression="REMOVE #actualStartAt",
            ConditionExpression="#actualStartAt = :value",
            ExpressionAttributeNames={"#actualStartAt": "actualStartAt"},
            ExpressionAttributeValues={":value": value},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def run_rollback(
    removals: list[tuple[str, str]],
    *,
    manifest_store: Any,
    remove: Callable[[str, str], bool] = remove_actual_start,
    patch: Callable[..., Any] = patch_shard,
    pacer: Pacer | None = None,
) -> dict[str, Any]:
    """Remove the values from Video Master, then clear them from the manifest. A video whose removal FAILED keeps its manifest value."""
    summary: dict[str, Any] = {"planned": len(removals), "removed": 0, "leftUnchanged": 0, "failed": 0, "manifestShardsPatched": 0, "manifestEntriesCleared": 0}
    clear: dict[int, dict[str, set[str]]] = {}
    for video_id, value in removals:
        if pacer is not None:
            pacer.wait()
        try:
            removed = remove(video_id, value)
        except Exception as exc:  # counted; the video stays recorded and a re-run retries it
            print(f"removal failed for {video_id}: {type(exc).__name__}", file=sys.stderr)
            summary["failed"] += 1
            continue
        summary["removed" if removed else "leftUnchanged"] += 1
        # Also when the item was left alone: an earlier run may have removed it and stopped before the manifest.
        clear.setdefault(shard_for_video(video_id), {}).setdefault(video_id, set()).add(value)
    for shard, values in sorted(clear.items()):
        entries, _ = manifest_store.read_shard_for_patch(shard)
        matching = [entry for entry in entries if entry.actual_start_at is not None and entry.actual_start_at in values.get(entry.video_id, ())]
        if not matching:
            continue

        def apply(current: list[ManifestEntry], values: dict[str, set[str]] = values) -> list[ManifestEntry]:
            """The shard's entries without the recorded values (any other value is kept)."""
            return [
                replace(entry, actual_start_at=None) if entry.actual_start_at is not None and entry.actual_start_at in values.get(entry.video_id, ()) else entry
                for entry in current
            ]

        patch(manifest_store, shard, apply)
        summary["manifestShardsPatched"] += 1
        summary["manifestEntriesCleared"] += len(matching)
    summary["status"] = "PARTIAL (re-run --execute)" if summary["failed"] else "COMPLETE"
    return summary


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: dry run by default."""
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False)
    parser.add_argument("--ledger", required=True, help="The ledger the backfill wrote.")
    parser.add_argument("--execute", action="store_true", help="Remove the values. Without it: dry run.")
    parser.add_argument("--yes", action="store_true", help="Required with --execute: confirm production writes.")
    parser.add_argument("--include-unconfirmed", action="store_true", help="Also remove entries recorded as intended but with no recorded outcome.")
    parser.add_argument("--max-writes-per-second", type=float, default=DEFAULT_MAX_WRITES_PER_SECOND, help="Video Master write pace.")
    args = parser.parse_args(argv)

    if args.max_writes_per_second <= 0:
        print("--max-writes-per-second must be positive.")
        return 2
    if args.execute and not args.yes:
        print("Refusing to write without --yes (nothing was written).")
        return 2
    bucket_name = os.environ.get("YOBI_HISTORY_BUCKET")
    if args.execute and not bucket_name:
        print("YOBI_HISTORY_BUCKET is not configured; refusing to write.")
        return 2
    try:
        removals, unconfirmed = planned_removals(Path(args.ledger), include_unconfirmed=args.include_unconfirmed)
    except (OSError, ValueError) as exc:
        print(f"The ledger cannot be used ({exc}); nothing was written.")
        return 2

    print(f"=== F37 actual-start rollback -- {'EXECUTE (writes)' if args.execute else 'DRY RUN (no write)'} ===")
    print(f"plannedRemovals: {len(removals)}\nunconfirmedLeftAlone: {unconfirmed}")
    if not args.execute:
        print("\nRESULT: DRY RUN")
        return 0
    from tracking.tracking_manifest import S3TrackingManifestStore

    summary = run_rollback(removals, manifest_store=S3TrackingManifestStore(bucket_name), pacer=Pacer(args.max_writes_per_second))
    for key, value in summary.items():
        print(f"{key}: {value}")
    print(f"\nRESULT: {summary['status']}")
    return 0 if summary["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    sys.exit(main())

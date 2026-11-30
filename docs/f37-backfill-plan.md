# F37 historical start-time backfill plan (proposal; never run)

Nothing here has been run against AWS or YouTube. Running any step that touches Production needs separate approval. Validated only against simulated AWS
(`tests/f37_validation/test_backfill_on_moto.py`, `test_backfill_safety_on_moto.py`) and in-memory fakes
(`tests/scripts/backfill/test_backfill_video_actual_start.py`).

## What it fills, and what it never does

On this day dates a livestream only by its real start (`actualStartAt`). The backfill reads it from YouTube for completed livestreams that have none.

| Case | Behaviour |
|---|---|
| Timestamp | YouTube `actualStartTime`, stored as UTC ISO 8601. A value without an offset, before 2005-02-14 or more than 10 minutes ahead is not stored |
| Date shown | Converted to the requested zone (Asia/Tokyo) only when read |
| Substitutes | Never `publishedAt` or the scheduled start |
| Deleted or private video, no start, no longer a completed livestream, impossible start | Recorded in the checkpoint with its reason; stays undated and is counted in the view's note. `--retry-unavailable` asks again |
| Premiere, upload, Short | Not eligible: dated by `publishedAt` |
| Duplicate rows | Planned, requested and written once |
| Existing start | Never overwritten: the update is conditional on there being none |

## Gates before the first write

1. **The start-preserving writer functions are live** (release plan stage B: B0 to B3). Older packages erase stored starts. `--execute` refuses without
   `--writers-deployed`; the flag is your confirmation, the script cannot check it. Once starts exist, never return the collector or history worker to the
   packages that are live today.
2. **Permissions** of the identity that runs it (not verified, and the command-line user cannot read IAM): on `YobiVideoMaster` `Scan`, `Query` (and its
   `creatorId-index`), `UpdateItem`; read and write of the tracking manifest objects in the history bucket; read of the YouTube key parameter. Add nothing
   without approval.
3. **YouTube quota** for the day: one unit per request of up to 50 videos. The script does not read the collector's quota ledger, so bound each run with
   `--max-batches` and check the day's remaining quota first.
4. **Recovery points:** point-in-time recovery was ON for `YobiVideoMaster` (35 days) and versioning ON for the history bucket when read on 2026-11-29.
   Re-check, and note the start time of the first write.

## Load on shared capacity

| Item | Fact (read 2026-11-29 unless marked) |
|---|---|
| `YobiVideoMaster` | on-demand, capped at **100 write / 200 read units per second**, shared with every production job; 136,956 items, about 62 MB |
| `creatorId-index` | projects every attribute, so each update also costs an index write |
| Default pace | `--max-writes-per-second 20`; whole-table planning scan `--max-read-units-per-second 50` |
| VSPO estimate | 31,193 eligible streams, 624 requests (reported 2026-10-28, not re-measured): about 26 minutes of writing at 20 per second |
| Do not run during | 17:30 to 18:30 JST (daily pipeline) or a discovery window. The lifecycle job runs every 5 minutes: watch its errors and table throttles |

## Procedure

Run from the repository root in PowerShell 7, with the checkpoint, ledger and report in a durable folder outside the repository. Start with one
organization (`--organization vspo`) or one creator; a scoped run reads through the index instead of scanning the table.

```powershell
$Run = "$HOME\Documents\oshiyobi-f37-backfill"; New-Item -ItemType Directory -Force $Run | Out-Null
$Files = @('--checkpoint', "$Run\checkpoint.json", '--ledger', "$Run\ledger.jsonl", '--report-file', "$Run\report.json")
```

| Step | Command | Writes | Pass when |
|---|---|---|---|
| 1. Dry run | `python scripts\backfill\backfill_video_actual_start.py --organization vspo @Files` | none (reads Video Master) | counts are plausible |
| 2. Probe | add `--probe-only --yes --max-batches 5` | none; spends 5 quota units | `probeRecoverable` is a large share of the 250 asked; otherwise stop and review |
| 3. Pilot | set `$env:YOBI_HISTORY_BUCKET`, then `--creator <one id> --execute --yes --writers-deployed --max-batches 2` | up to 100 items | `writeFailed` 0, ledger lines match `startsWritten`, no throttles, no new job errors |
| 4. Pilot check | wait for the next 18:00 JST pipeline, then read On this day for a date the pilot filled | none | streams appear on their start date; other views unchanged |
| 5. Batches | `--organization vspo --execute --yes --writers-deployed --max-batches 200`, repeat until `eligible` is 0 | paced | each run `COMPLETE` or `PARTIAL` for a known, fixed reason |

A rerun is safe: it first mirrors any stored start the manifest lacks, then plans only what still has none. A failed write is counted, keeps its video
eligible and does not lose the others. Five consecutive batches that cannot be written stop the run.

## Rollback

```powershell
python scripts\backfill\rollback_video_actual_start.py --ledger "$Run\ledger.jsonl"
```

That is a dry run. Add `--execute --yes` (with `YOBI_HISTORY_BUCKET` set) to remove the values.

- Removes a value only while it still equals what the ledger says was written; a newer value and every start the tool did not write stay.
- Clears the same values from the tracking manifest. Ranking results change at the next daily reducer run.
- Entries with an intent but no recorded outcome (the process stopped mid-batch) are listed and left; check them, then use `--include-unconfirmed`.
- A deployed writer may observe a removed start again. If the field must stay absent, roll the writers back first, only to their `b0` packages.
- Last resort: point-in-time recovery of `YobiVideoMaster` into a new table, and the versioned manifest objects.
- Keep the ledger until the backfill is accepted: without it the tool's writes cannot be told from the writers'.

## Not verified

Whether YouTube still returns start times for old streams; real write cost and throttling behaviour; the running identity's permissions; the current
eligible count; both tools against real AWS.

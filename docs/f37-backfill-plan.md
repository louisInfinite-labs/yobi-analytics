# F37 historical start-time backfill plan (proposal; never run)

> Historical: the backfill has since run. Do not run it again. See [f37-production-deployment-safety.md](f37-production-deployment-safety.md).

Nothing here has been run against AWS or YouTube. Running any step that touches Production needs separate approval. Validated only against simulated AWS
(`tests/f37_validation/test_backfill_on_moto.py`, `test_backfill_safety_on_moto.py`, `test_backfill_reconciliation_on_moto.py`) and in-memory fakes
(`tests/scripts/backfill/test_backfill_video_actual_start.py`).

## What it fills, and what it never does

On this day dates a livestream only by its real start (`actualStartAt`). The backfill reads it from YouTube for completed livestreams that have none.

| Case | Behaviour |
|---|---|
| Timestamp | YouTube `actualStartTime`, stored as UTC ISO 8601. A value without an offset, before 2005-02-14 or more than 10 minutes ahead is not stored |
| Date shown | Converted to the requested zone (Asia/Tokyo) only when read |
| Substitutes | Never `publishedAt` or the scheduled start |
| Deleted or private video, no start, no longer a completed livestream, impossible start | Recorded in the checkpoint with its reason; stays undated and is counted in the view's note. `--retry-unavailable` asks again |
| Channel hides the view count | The production parser skips such an item (the daily collection needs the count); the backfill reads it once more without the count (`get_backfill_statistics`, one extra request for that batch) and dates it by `actualStartTime` when YouTube reports it started and ended and it is not a Premiere. Measured 2026-12-09: 47 of 113,187, all recovered |
| Premiere, upload, Short | Not eligible: dated by `publishedAt` |
| Duplicate rows | Planned, requested and written once |
| Existing start | Never overwritten: the update is conditional on there being none (the only exception: the same run's same write arriving twice) |
| Stored start without a UTC offset | Left as it is, not eligible, shown as undated; counted as `completedWithUnusableStart` |
| Proof of who wrote | The same update stores `actualStartBackfillRun`, the run's id; the ledger records it before the write; the manifest copy carries it too |

## Gates before the first write

1. **The start-preserving writer functions are live** (release plan stage B: B0 to B3). Older packages erase stored starts. `--execute` refuses without
   `--writers-deployed`; the flag is your confirmation, the script cannot check it. The packages must be built from code that keeps
   `actualStartBackfillRun` in Video Master **and in the tracking manifest**, or the rollback cannot prove which values are the backfill's and leaves them. Once starts exist, never return the collector or history worker to the
   packages that are live today. The history worker package must hold the guarded write for every row that can be given a start (any build from this code;
   it then keeps a backfill start whether or not its [writer switch](f37-writer-switch.md) is on).
2. **Permissions** of the identity that runs it (not verified): on `YobiVideoMaster` `Scan` (also needed by the rollback's `--verify`), `Query` (and its
   `creatorId-index`), `UpdateItem`, and `GetItem` (the backfill reads each start again as it mirrors it; the rollback reads before and after); read and
   write of the tracking manifest objects in the history bucket; read of the YouTube key parameter. The rollback also needs, on the history bucket,
   `ListBucket`, and read and write of `video-ranking/*`, and `GetItem` on `YobiHistoryExecutionLock`; without them it ends `PARTIAL`. Add nothing
   without approval.
3. **YouTube quota** for the day: one unit per request of up to 50 videos. The script does not read the collector's quota ledger, so bound each run with
   `--max-batches` and check the day's remaining quota first.
4. **Recovery points:** confirm that point-in-time recovery of `YobiVideoMaster` and versioning of the history bucket are on, and note the start time of
   the first write.

## Load on shared capacity

| Item | Fact (read 2026-11-29 unless marked) |
|---|---|
| `YobiVideoMaster` | on-demand, capped at **100 write / 200 read units per second**, shared with every production job; 136,956 items, about 62 MB |
| `creatorId-index` | projects every attribute, so each update also costs an index write |
| Default pace | `--max-writes-per-second 20`; whole-table planning scan `--max-read-units-per-second 50` |
| VSPO estimate | 31,193 eligible streams, 624 requests (reported 2026-10-28, not re-measured): about 26 minutes of writing at 20 per second |
| Do not run during | 17:30 to 18:30 JST (daily pipeline) or a discovery window. The lifecycle job runs every 5 minutes: watch its errors and table throttles |

## Procedure

Run from the repository root in PowerShell 7, with the checkpoint, ledger and report in a durable folder outside the repository (set `F37_WORK` to it first). Start with one
organization (`--organization vspo`) or one creator; a scoped run reads through the index instead of scanning the table.

```powershell
$Run = "$env:F37_WORK\backfill"; New-Item -ItemType Directory -Force $Run | Out-Null
$Files = @('--checkpoint', "$Run\checkpoint.json", '--ledger', "$Run\ledger.jsonl", '--report-file', "$Run\report.json")
```

| Step | Command | Writes | Pass when |
|---|---|---|---|
| 1. Dry run | `python scripts\backfill\backfill_video_actual_start.py --organization vspo @Files` | none (reads Video Master) | counts are plausible |
| 2. Probe | add `--probe-only --yes --max-batches 5` | none; spends 5 quota units | `probeRecoverable` is a large share of the 250 asked; otherwise stop and review |
| 3. Pilot | set `$env:YOBI_HISTORY_BUCKET`, then `--creator <one id> --execute --yes --writers-deployed --max-batches 2` | up to 100 items | `writeFailed` 0, ledger lines match `startsWritten`, no throttles, no new job errors |
| 4. Pilot check | wait for the next 18:00 JST pipeline, then read On this day for a date the pilot filled | none | streams appear on their start date; other views unchanged |
| 5. Batches | `--organization vspo --execute --yes --writers-deployed --max-batches 200`, repeat until `eligible` is 0 | paced | each run `COMPLETE` or `PARTIAL` for a known, fixed reason |

A rerun is safe: it first mirrors any stored start the manifest lacks, taking each value from Video Master as it is at that moment (so a start removed
meanwhile is not mirrored; one that cannot be read stays pending, `manifestUnverified`, and the run is `PARTIAL`), then plans only what still has none. A failed write is counted, keeps its video
eligible and does not lose the others. Five consecutive batches that cannot be written stop the run.

## Rollback

**Who wrote a value.** The backfill, the history worker and the completion lifecycle can all store the identical time. The only proof that a stored copy
is the backfill's is a run id of its ledger beside it (in Video Master, and in the tracking manifest, where writers carry the id along with the start) on
the very time the ledger records. **The rollback removes only copies with that proof. It never removes or overwrites any other copy, and no option makes
it.**

**When the proof ends.** A history writer that holds the identical time on its own authority removes the run id, so the value is kept:

- the history worker, when it observed the time itself and the backfill's copy of it was not yet on the manifest it read at the start of that run, or when
  that manifest held the time without a run id (an observation saved by an earlier attempt). The manifest case also applies with its writer switch off,
  when the worker records no observation of its own;
- the completion lifecycle, when the start it reports is the one stored.

An observation made after the backfill's copy was visible, or of another time, changes nothing: the value stays removable, so a wrong backfill value does.
A completion that reports the stored start does end the proof, even long after the backfill. Expect ambiguous values where the backfill ran beside a
switched-on writer.

Look first, from the ledger only, then against the stored data (`--reconcile` reads Video Master and the manifest and writes nothing):

```powershell
python scripts\backfill\rollback_video_actual_start.py --ledger "$Run\ledger.jsonl"
```

```powershell
$env:YOBI_HISTORY_BUCKET = '<history bucket>'; python scripts\backfill\rollback_video_actual_start.py --ledger "$Run\ledger.jsonl" --reconcile --report-file "$Run\reconcile.json"
```

Then add `--execute --yes` instead of `--reconcile`. Run it while no backfill is running and outside the daily pipeline.

| A stored copy (Video Master or manifest) | Rollback does |
|---|---|
| the value with this ledger's run id | removes start and id, conditional on both, whatever the ledger recorded (review finding F2: a write whose answer was lost is recorded `failed`) |
| another value with this ledger's run id | **ambiguous**: leaves it, lists it with the stored value (the value or the file was changed) |
| the value with another run's id | leaves it (`otherRun`): run that ledger |
| the value with no id, where **every** run of this ledger recorded that its write was refused | leaves it (`independent`): another writer stored it first |
| the value with no id, in any other case | **ambiguous**: leaves it, lists it, ends `NEEDS REVIEW` (exit 1); `reobserved` when it appeared after an earlier rollback |
| an ambiguous copy that you accepted | leaves it (`kept`) |
| absent, or another value without this ledger's id | nothing to do |

Video Master decides about the manifest. A manifest copy with this ledger's run id, where Video Master holds the same value **without** an id (for example the
completion lifecycle confirmed it), keeps its date and loses only the stale id (`manifestRunIdsDropped`). Video Master is read again as each manifest copy is
written; if such a confirmation appears (or disappears) during the run, the copy keeps its date, the run ends `PARTIAL`, and the next run decides afresh. A
run stopped before it could put a confirmed date back restores it when run again (`manifestDatesRestored`).

**Concurrent writers.** Every shard the rollback removes from is written after the removals, even when none of its entries changes, and every shard write
gets a new version. The history worker, the backfill's mirror and the collector's full rebuild read the shard version, then Video Master, and write only
while that version holds, so a copy read before a removal is either judged by the rollback's write or rejected and rebuilt. Video Master is then read once
more. An entry is recorded as rolled back only when all of this succeeded; a missing manifest shard stops its videos before anything is removed. This holds
only for writer packages built from this code: older ones write the manifest without these checks.

**What users are served.** On this day reads the published ranking results of the last three report dates; `/videos/recent` also serves any older report
date that is asked for. `--execute` removes the rolled-back dates from the results of **every** report date (`publishedRowsCorrected`), then requires that
no daily pipeline run holds the execution lock for the last three dates, then reads all results again. If a run is in progress or any of this cannot be read
or written, it ends `PARTIAL`: run it again after the pipeline finishes. `--verify` makes the same checks without writing. Both read every published result,
so they take longer as results accumulate (not measured on real AWS).

**Resolving ambiguous values.** Check each listed video. For those that stay, write a JSON list of `{"videoId", "actualStartAt"}` (the entries of
`unprovenVideos` in the report that you reviewed) and record it. This writes only the ledger; it deletes nothing. It is refused unless every listed value is
ambiguous at that moment. A later copy of the recorded value carrying this ledger's run id is still removed.

```powershell
python scripts\backfill\rollback_video_actual_start.py --ledger "$Run\ledger.jsonl" --accept-kept "$Run\kept.json" --yes
```

If an ambiguous value must not stay, this tool will not remove it: that is a separate, manual decision.

**The waiting time.** The current writers cannot put a removed value back, but a writer function older than the guarded put still can, with a whole item
it read before the removal, and it may do so after every check has passed. So no command reports success until **30 minutes** (twice the 15 minutes AWS lets
a function run) after the newest removal the ledger records: until then `--execute` ends `NOT FINAL` and `--verify` `NOT VERIFIED` (both exit 1), naming the
time from which success is possible. A value stored back in the meantime is found by the later run; removing it again starts the waiting time again. There is
no option that skips it, and a ledger line without a recorded time counts as not waited out (`--execute` records one).

Required: after that time, and again after the next daily pipeline, run the command with `--verify` (read only). Only `VERIFIED` (exit 0) finishes the
rollback, and it is given only when the file is a valid ledger of this bucket and table, its last line is complete, every entry has a recorded rollback or
acceptance, the waiting time is over, nothing of the ledger is still stored or published, nothing is ambiguous and the scan below finds nothing the file does
not account for. On `NOT VERIFIED` it prints why. Verify **every ledger** that was used (the pilot's and each batch run's): one `--verify` covers one ledger.

**Required operator protection.** The waiting time covers writer functions only. No check can bound or detect a process outside them that has not written
yet. From the start of a rollback, do not run, and stop if running: a backfill from an older checkout or with a checkpoint saved before the rollback; any
migration, seed or maintenance script that writes whole Video Master items or manifest shards from data read or saved before the rollback.

**The verification scan.** `--verify` reads all of Video Master (a strongly consistent scan, paced by `--max-reads-per-second`; at the default and the table
size below about five minutes) and all 16 manifest shards, looking for starts that carry a backfill run id:

- an id of this ledger on a video it does not list for that run: lines are missing from the file (an older copy, a lost end). Find the complete ledger;
- an id this ledger does not know: other evidence exists. Roll back and verify that ledger; when roll-backs of several ledgers are planned, run every
  `--execute` first and verify afterwards. Only if that run's values are meant to stay, add `--other-run <run id>` (repeat for each run);
- any part that cannot be read: not verified.

- **The ledger is the evidence.** It starts with a record naming the run and the history bucket and table, and every run adds one. A file that is not such a
  ledger (an empty file, the checkpoint, a report), a damaged one, or a ledger of other data is refused with exit 2, by the rollback and by the backfill.
  A start not written exactly as the backfill writes it is refused too. Missing lines are found only
  through the run ids still stored: **a value that has also lost its run id, and whose ledger lines are gone, cannot be detected.** Keep every ledger
  unchanged, in a durable place, until the backfill is accepted. Without it no tool here removes the values. The ledger names the bucket and table, not
  the account or region: run it only where it was written.
- **Files a run writes are protected, and refused with exit 2 before any data is read or written.**
  - *Reports.* `--report-file` may name only a path that does not exist, an empty file, or an earlier report (a JSON object with a text `status`). It may
    never name the run's ledger or any other ledger (a damaged one included), a checkpoint, the review list given to `--accept-kept`, a lock file, a
    folder or any other file (a report saved by PowerShell with a byte order mark counts as a report; UTF-16 does not). This holds in every mode of
    both tools, dry runs and probes included. The check is made at the start and again just before the report is written, through a temporary file
    that replaces the old report in one step. If the path changed meanwhile, or the report cannot be put in place, the report is not written (nothing is left
    behind), the run's result is still printed and the run exits 1 although its work is done: read the printed result, not the exit code alone (a `--verify` that prints `VERIFIED` but could not write its report exits 1).
  - *Checkpoint.* An executing backfill also refuses a `--checkpoint` that is a ledger, the report or another output of the same run. Whatever the mode, a
    checkpoint file must be one: a JSON object holding the maps `settled` and `manifestPending` (and the newer `manifestPendingRuns`) and nothing else. An
    empty, damaged, unknown or wrongly typed file stops the run before Video Master is scanned or YouTube is asked. A checkpoint of an earlier version, without
    the run map, is read and saved again with it; the starts it still lists reach the manifest **without a run id**, so the rollback leaves those manifest
    copies for review and removes nothing it cannot prove. Saves replace the file in one step, so a killed run leaves the earlier checkpoint whole.
  - *Two runs at once.* An executing backfill holds an operating-system lock on its ledger and on its checkpoint; the rollback holds one on its ledger for
    `--execute`, `--accept-kept` and `--verify`. A second process that needs a locked file is turned away at once ("in use by another backfill or rollback
    process", exit 2): the same ledger with another checkpoint, the same checkpoint with another ledger, and a verification during a rollback are all refused.
    The dry runs, probes and `--reconcile` change nothing and are not blocked (on Windows a dry run reading the checkpoint at the very moment a save
    replaces it can delay the save; the save retries a few times). The lock belongs to a companion file `<name>.lock` beside the file and is
    released by the system when the process ends, killed or not, so an old `.lock` file left behind blocks nothing and may be deleted, but never delete one
    while a run is active (on Linux that lets a second run in). On Windows the lock of a killed process can take a few milliseconds to be released, so a
    rerun in that instant may be refused: run it again. A folder that cannot hold the lock file refuses `--execute`, `--accept-kept` and the backfill with
    that reason; a read-only `--verify` there prints a warning and runs without a lock. A lock file that exists but that this account may only read
    is locked through a read handle. It is not a protection
    against a writer function, a person editing the file, or another computer working on a copy; use one ledger per run folder and keep it there.
    Two names of one file (a link, another spelling) share the lock; two hard links to one file do not, and neither do two spellings that differ only
    in case on a case-insensitive file system other than Windows.
- `PARTIAL` (exit 1): a read, removal, manifest write or published-result step failed, or the daily pipeline was running. Run the same command again; progress is recorded in the ledger (`removing`, `rolledBack`, each with its time), so a
  stopped run is finished and a repeated one changes nothing.
- `NOT FINAL` (exit 1): everything checked is clean, the waiting time is not over. Nothing needs to be done before the named time.
- A line cut off by a stopped process is ignored and repaired by `--execute`; until then `--verify` refuses. Any other damaged line stops the tool before it
  reads or writes data.
- A switched-on writer may observe a removed start again: switch the writers off first if the field must
  stay absent (such a value is ambiguous and stays).
- Last resort: point-in-time recovery of `YobiVideoMaster` into a new table, and the versioned manifest objects.

## Review notes (2026-11-30)

- A scoped run (`--organization`, `--creator`) reads whole items through `creatorId-index` **without pacing**; only the whole-table scan is paced. No
  request path in `src/` uses that index.
- A dry run without `--ranking-dir` reads Production.
- Rollback was exercised only on simulated AWS.

## Not verified

Whether YouTube still returns start times for old streams; real write cost and throttling behaviour; the running identity's permissions; the current
eligible count; both tools against real AWS.

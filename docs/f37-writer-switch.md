# F37 writer switch (on the F37 branch since 2026-12-01; nothing deployed)

## Why

The F37 data-writing code had no switch (review finding F1): deploying it started the writes. The switch makes deploying and activating two separate,
separately approved steps, and makes "stop writing" a setting instead of a redeployment.

It protects only packages built from this code. Commits up to `292ad69` do **not** contain it: never deploy writers built from them.

## Design

| Item | Decision |
|---|---|
| Name | environment variable `YOBI_ACTUAL_START_WRITES` on each writer function |
| On | only the exact value `true`. Unset, empty, `TRUE`, `1`, ` true` and anything else are **off** |
| Read | on every call (`tracking.video_master.actual_start_writes_enabled`) |
| Fails | closed: a missing variable, or one removed by a later configuration change, means off |

| Function | Off | On |
|---|---|---|
| history worker | stores no new start, not in Video Master and not in the manifest; one batched write as today, except a row carrying a backfill run id, which still takes the conditional put (`dynamodb:PutItem`; no such row exists before a backfill); the guarded-write deployment check does not run | F37 behaviour: starts stored, conditional put for unfinished or undated livestreams |
| completion lifecycle | completes the stream exactly as today | adds the start in the same update |
| collector, ranking reducer | no switch: they only keep and pass on stored starts | same |
| API | no switch: Stage A has no writer | same |
| backfill script | not packaged and not gated by the variable: guarded by `--execute --yes --writers-deployed` | same |

**Never switched off:** reading a stored start (and the backfill run id beside it, in Video Master and the manifest) and writing both back. That is what
protects collected data when the switch is off. The start is never changed; the one exception for the id: when the manifest holds the same start without
it, the history worker writes both copies without it, so the rollback keeps the value ([backfill plan](f37-backfill-plan.md), "Rollback").

**Order matters.** On: history worker first, then lifecycle, then any backfill. Off: backfill finished or stopped, lifecycle, then history worker. The
history worker's batched write (switch off) can replace a start that another writer stores between its read and its write.

## Changed files

| File | Change |
|---|---|
| `src/tracking/video_master.py` | the switch function |
| `src/collection/history_worker.py` | gates observation, retry recovery, deployment check and the guarded write |
| `src/api/history_worker_handler.py` | deployment check only when on |
| `src/tracking/livestream_lifecycle.py` | passes a start only when on |
| `scripts/backfill/backfill_video_actual_start.py` | help text of `--writers-deployed` |
| `tests/collection/test_actual_start_write_switch.py` | switch behaviour on the source (new) |
| `tests/f37_validation/test_writer_package_switch_off.py`, `writer_package_driver.py` | the same on a **built package** (new) |
| other F37 writer tests, `tests/conftest.py`, `.github/workflows/pr-ci.yml` | ask for the switch explicitly; new files added to CI |

## What proves a deployment cannot switch writing on (local, simulated AWS)

| Check | Result |
|---|---|
| Package test: first-party files copied by the packager's own step; both writer entry points run in a separate process that imports nothing from the checkout; YouTube and Holodex fakes report a start for every stream | unset, empty, `false`, `TRUE`, `1`: no start added to Video Master or the manifest, no run id, the previously stored start kept, daily writes are one batched write, the lifecycle makes one update and still completes the stream. Control with `true`: starts appear |
| Same test file | nothing packaged calls the backfill's writer; only the lifecycle passes a start to the status update |
| Candidates rebuilt on the saved live packages, switch unset, against **today's live packages** (history worker, reducer, collector, lifecycle) | same outside requests, write calls, read answers and stored data (apart from the two new, empty manifest columns); no start stored |
| Same candidates, switch `true` | starts stored; nothing else differs from live. `history-worker-b0` stores none (checked 2026-12-04) |
| Data holding starts, then each candidate with the switch unset | 58 of 58 starts kept. Backfill run ids, over two daily runs of both history-worker candidates: all kept where Video Master and the manifest carry them; where only Video Master does, both drop them (the value is then kept by a rollback; checked on the 2026-12-04 builds). Control: today's live history worker erases all 58, today's live collector erases them from the manifest |
| Deliberately broken code (switch ignored in the worker or lifecycle, guarded write forced, default turned on) | each is caught by a test |

Nothing ran against real AWS.

## Using it in Production (each step needs approval)

1. Rebuild the writer packages from the merged code on top of the then-live packages and record new hashes (the 2026-12-04 local builds are in
   [the release plan](f37-release-plan.md), Stage B). The `b0` packages are then needed only as fallbacks that keep stored starts. `history-worker-b0`
   holds the F37 history worker but keeps the live YouTube client, so it records no new start even with the variable `true` (it then only makes more
   conditional puts).
2. Deploy with the variable **absent**. Confirm after one cycle that no `actualStartAt` appears and the Stage B gates hold.
3. Turn on one function at a time with `Set-StartWrites.ps1`, a local tool kept outside the repository (`F37_TOOLS` is its folder). It reads the function's environment,
   sets only this entry, writes it back with the revision id, never prints other values and refuses other functions. Rehearsed with a fake `aws` only.

```powershell
. "$env:F37_TOOLS\Set-StartWrites.ps1"; Set-StartWrites -Function yobi-analytics-history-worker -Value true
```

4. Outside 17:30 to 18:30 JST for the history worker; wait for the next daily pipeline. Then the lifecycle (`yobi-analytics-livestream-lifecycle`) and watch
   two 5-minute cycles.
5. To stop: the same command with `false`, lifecycle first. Stored starts stay. Do not return the collector or history worker to the packages live today
   once starts exist.

Terraform does not declare this variable: a later `terraform apply` that updates a writer function's environment would remove it, which switches writing off.
If it did so for the history worker alone, the lifecycle would stay on while the worker writes unguarded, which can lose a completion and its start. **Switch
the lifecycle off before any Terraform apply that touches a writer function**, and check both switches afterwards.
The identity that toggles needs `lambda:GetFunctionConfiguration` and `lambda:UpdateFunctionConfiguration` (not verified).

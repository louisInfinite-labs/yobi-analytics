# F37 writer switch (designed 2026-12-01, before release)

> Since released: the switch is on in Production for both writer functions. The rollout steps below are the original plan. See
> [deployment safety](f37-production-deployment-safety.md).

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
| history worker | stores no new start, not in Video Master and not in the manifest; **writes exactly as when on** (below) | F37 behaviour: starts stored |
| history worker, how it writes (switch on or off) | conditional put (`dynamodb:PutItem`, one write unit per row) for a livestream without a start or still unfinished, a video not yet classified, and a row carrying a backfill run id; everything else in the batched write. The guarded-write deployment check always runs | same |
| completion lifecycle | completes the stream exactly as today | adds the start in the same update |
| collector, ranking reducer | no switch: they only keep and pass on stored starts | same |
| API | no switch: Stage A has no writer | same |
| backfill script | not packaged and not gated by the variable: guarded by `--execute --yes --writers-deployed` | same |

**Never switched off:** reading a stored start (and the backfill run id beside it, in Video Master and the manifest) and writing both back. That is what
protects collected data when the switch is off. The start is never changed; the one exception for the id: when the manifest holds the same start without
it, the history worker writes both copies without it, so the rollback keeps the value ([backfill plan](f37-backfill-plan.md), "Rollback").

**What the switch does not do.** It decides only whether a function records starts of its own. It says nothing about the other writers, so the history
worker's protection against them does not depend on it: a start or completion that the lifecycle or a backfill stores between the worker's read and its
write is kept with the switch off too. The history worker **live today** has no such protection and drops the field altogether: no lifecycle switch and no
backfill before B0-2 or B2 is deployed.

**Order.** On: history worker first, then lifecycle, then any backfill. Off: backfill finished or stopped, lifecycle, then history worker.

## Changed files

| File | Change |
|---|---|
| `src/tracking/video_master.py` | the switch function |
| `src/collection/history_worker.py` | gates observation, retry recovery, deployment check and the guarded write |
| `src/api/history_worker_handler.py` | deployment check on every shard run |
| `src/tracking/livestream_lifecycle.py` | passes a start only when on |
| `scripts/backfill/backfill_video_actual_start.py` | help text of `--writers-deployed` |
| `tests/collection/test_actual_start_write_switch.py` | switch behaviour on the source (new) |
| `tests/f37_validation/test_writer_package_switch_off.py`, `writer_package_driver.py` | the same on a **built package** (new) |
| other F37 writer tests, `tests/conftest.py`, `.github/workflows/pr-ci.yml` | ask for the switch explicitly; new files added to CI |

## What proves a deployment cannot switch writing on (local, simulated AWS)

| Check | Result |
|---|---|
| Package test: first-party files copied by the packager's own step; both writer entry points run in a separate process that imports nothing from the checkout; YouTube and Holodex fakes report a start for every stream | unset, empty, `false`, `TRUE`, `1`: no start added to Video Master or the manifest, no run id, the previously stored start kept, daily writes are the batched put and the conditional put, the lifecycle makes one update and still completes the stream. Control with `true`: starts appear |
| Same test file | nothing packaged calls the backfill's writer; only the lifecycle passes a start to the status update |
| Candidates rebuilt on the saved live packages (2026-12-04), switch unset, against **today's live packages** (history worker, reducer, collector, lifecycle) | same outside requests, read answers and stored data (apart from the two new, empty manifest columns); no start stored. Write calls are the same for the reducer, collector and lifecycle. The history worker sends the rows listed above as single conditional puts (test data: 154 single puts and 44 batch requests; live: 3 and 47) |
| Same candidates, switch `true` | starts stored; no other stored data differs from live. `history-worker-b0` stores none (checked 2026-12-04) |
| Built history-worker candidates, switch unset and `true`: a backfill stores a start between the worker's read and its put | the start is kept in Video Master and the manifest; the previous `history-worker-b0` build loses it with the switch unset |
| Data holding starts, then each candidate with the switch unset | 58 of 58 starts kept. Backfill run ids, over two daily runs of both history-worker candidates: all kept where Video Master and the manifest carry them; where only Video Master does, both drop them (the value is then kept by a rollback; checked on the 2026-12-04 builds). Control: today's live history worker erases all 58, today's live collector erases them from the manifest |
| Deliberately broken code (switch ignored in the worker or lifecycle, guarded write forced, default turned on) | each is caught by a test |

Nothing ran against real AWS.

## Using it in Production (each step needs approval)

1. Rebuild the writer packages from the merged code on top of the then-live packages and record new hashes (the 2026-12-04 local builds are in
   [the release plan](f37-release-plan.md), Stage B). The `b0` packages are then needed only as fallbacks that keep stored starts. `history-worker-b0`
   holds the F37 history worker but keeps the live YouTube client, so it records no new start even with the variable `true` (and writes as
   with the variable unset).
2. Deploy with the variable **absent**. Confirm after one cycle that no `actualStartAt` appears and the Stage B gates hold.
3. Turn on one function at a time with `Set-StartWrites.ps1`, a local tool kept outside the repository (`F37_TOOLS` is its folder). It reads the function's environment,
   sets only this entry, writes it back with the revision id, never prints other values and refuses other functions. Rehearsed with a fake `aws` only.

```powershell
. "$env:F37_TOOLS\Set-StartWrites.ps1"; Set-StartWrites -Function yobi-analytics-history-worker -Value true
```

4. Outside 17:30 to 18:30 JST for the history worker; wait for the next daily pipeline. Then the lifecycle (`yobi-analytics-livestream-lifecycle`) and watch
   two 5-minute cycles.
5. To stop: the same command with `false`, lifecycle first. Stored starts stay. Do not return the collector or history worker to a package from before F37
   once starts exist. Then set the same value in `terraform/lambda.tf` and in the expected environments in
   `tests/test_terraform_lambda_env_structure.py`, so that a later apply does not undo it.

Terraform declares this variable as `"true"` on both writer functions (`terraform/lambda.tf`), so an apply keeps it. It also means that after a manual
`false`, **an apply that updates that function switches writing on again**: when stopping writes, change `lambda.tf` as well, and check both switches after
any apply that touches a writer function. A newly created environment would start with writing on. This does not make `terraform apply` safe or approved:
other drift remains ([deployment safety](f37-production-deployment-safety.md#terraform)).
The identity that toggles needs `lambda:GetFunctionConfiguration` and `lambda:UpdateFunctionConfiguration` (not verified).

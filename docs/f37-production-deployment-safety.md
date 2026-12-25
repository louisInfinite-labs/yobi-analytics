# F37 Production deployment safety

State read on 2026-12-25 (read-only). Re-check the live state before acting on it: any later deployment makes this out of date.

Read this before deploying a Lambda, running Terraform, running a maintenance script or using a rollback tool.
Where it differs from the older F37 plans (which were written before release), this document describes the later state.

## Rules

1. Do not deploy current `develop` to Production as it is. Live functions are mixed builds (below), so a plain rebuild releases code that was never accepted.
2. Do not return the collector or history worker to a package from before F37. It can erase stored `actualStartAt` values.
3. Do not run maintenance or backfill scripts that write the tracking manifest from `main`, or from any checkout older than F37.
4. A merged pull request is not approval to deploy. Each Production deployment needs its own approval.
5. Do not run `terraform apply` until a plan has been reviewed and the apply approved (see [Terraform](#terraform)).
6. Never publish to the emergency-stop SNS topic (see [Emergency stop](#emergency-stop-sns-topic)).

## Lambda inventory

"F37 code" means the parts F37 changed that the function actually uses. How it was established for the seven functions other than `emergency-stop` (read separately): a locally built package whose SHA-256 equals
the deployed `CodeSha256` was compared, file by file and function by function, with `develop` (`4321249`) and with the pre-F37 baseline (`ac889f0`).

| Function (`yobi-analytics-` prefix) | Live package | F37 code | Writer switch |
|---|---|---|---|
| `history-worker` | mixed | live, records starts | `YOBI_ACTUAL_START_WRITES=true` |
| `livestream-lifecycle` | mixed | live, records starts | `YOBI_ACTUAL_START_WRITES=true` |
| `collector` | mixed | live, protects stored starts | not set |
| `ranking-reducer` | mixed | live, carries starts into ranking files | not set |
| `api-public-read` | mixed | live, serves On this day; files it does not use are older | not set |
| `api` | mixed | **not live**: older read path and data layer | not set |
| `notification-dispatcher` | mixed | **not live**: older data layer | not set |
| `emergency-stop` | not part of F37 | none | not set |

Seven of these also carry the later topic-catalog fix (#187). The ranking reducer also carries #188. `emergency-stop` carries neither.

### Merged but not deployed

- `actualStartAt` on `GET /creators/{creatorId}/videos/recent` rows. That route is served by `api`, which runs the older function.
- The F37 data-layer changes (conditional writes) in `api` and `notification-dispatcher`. A source search found no video-record write in them.

### Not established

- Many packages also hold older copies of files their handler does not currently use. What happens if such a function starts using one was not assessed.
- Effective IAM permissions of the shared Lambda role (they could not be read).
- Whether every video record agrees with the manifest (the video table was not scanned).

## Packages that are unsafe to restore

- Measured offline on the packages live before F37: the history worker erased all 58 stored starts in the video table and manifest; the collector
  erased them in the manifest shards it patched. See "Keeping collected starts" in [f37-release-plan.md](f37-release-plan.md).
- **Never restore** `collector-live.zip` or `history-worker-live.zip` from `rollback-f37-stage-b-2026-12-09/` in the artifacts bucket. Despite the
  folder's date and name, they are the pre-F37 packages.
- Treat every other history-worker or collector package from before 2026-12-09, including published version 1, the same way. This is an
  inference, not a measurement.
- Release records name the safer predecessors of today's packages under `v1-deploy/rollback-ranking-187-188/` in the artifacts bucket. This was not re-tested.
- Do not deploy anything under `v1-deploy/ranking-187-188/never-deploy-alone/`.

## Terraform

`terraform/lambda.tf` declares `YOBI_ACTUAL_START_WRITES = "true"` on both writer functions, matching live, so an apply is no longer expected to remove the
switches (checked from source only). After a writer is switched off by hand, an apply would switch it on again unless the file is changed too.

The configuration describes **Production only**: fixed resource names, no environment or workspace selector, no remote backend and no staging stack. It does not
pin an AWS account or region, so nothing technically stops it being applied elsewhere, where writing would start on.

Other drift remains, and **`terraform apply` is still not approved**. The configuration does not match what is live. **No `terraform plan` or `apply` was run to establish the effects below; they are inferred from the files,
the local state's resource names and read-only AWS calls.**

| Drift | Likely effect of an apply |
|---|---|
| `api-public-read`, its role and its integration are not in the applied configuration or local state. They were created by hand; [the proposal](../terraform/proposals/api_public_read.tf) is not read by Terraform | Terraform cannot manage or restore them |
| `api_gateway.tf` lists `GET /creators/{creatorId}/videos/on-this-day` among the `api` routes, while live it points to `api-public-read` | Creating it fails because the route exists, or it gets pointed at a function that cannot serve it |
| The live stage limits that route to 5 requests per second (burst 10); `api_gateway.tf` declares only the stage default | The per-route limit is removed |

An apply would also put the `api` reserved concurrency back to 50, which would reopen the API after an emergency stop (inferred).

Before any future apply: align the configuration (or import the resources), produce a plan, and have it reviewed. The plan must not remove the writer
switches or change their intended values, change the On this day integration or remove its limit.

After any approved infrastructure change, check that both writer functions have the intended switch value and that newly completed livestreams get a start.

## Recovery

- The one-time backfill (run on 2026-12-12 and 12-14) kept a ledger of what it wrote: 95,976 values. **Do not run the backfill again.**
- The undo tool (`scripts/backfill/rollback_video_actual_start.py`) needs that ledger. It covers only backfilled values, not starts stored by the live writers.
- It writes Production data: running it needs separate approval. Do not run it while a history-worker or collector package from before F37 is live.
- It has been tested on simulated AWS only, **never on Production**. See [f37-backfill-plan.md](f37-backfill-plan.md) before any use.
- A local backup of the ledger exists with the release owner. It is on the same drive as the original, so it is not disaster recovery.
- **Never give the backup copy to the undo tool** (`--ledger`): the tool appends to the file it is given. If the original is lost, copy the backup into a new run folder first.
- The ledger and its backup are not committed and must not be.
- Point-in-time recovery of the video table keeps 35 days and restores into a new table. The pre-backfill state stops being restorable around 2027-01-16.

## Emergency-stop SNS topic

`yobi-analytics-emergency-stop-topic` is a **stop control, not a monitoring or notification topic**.

- Any message on it, including a test message, makes `emergency-stop` set the reserved concurrency of `yobi-analytics-api` to 0. The main API stops.
- Do not subscribe alarms or other notifications to it, and do not send them to it. Use a separate topic.
- It does not stop `api-public-read` or any writer.
- Restore only after the cause of the stop has been found and fixed, with the owner's approval. Set the reserved concurrency back to the normal
  value, **50** (do not remove the setting), then check it with `aws lambda get-function-concurrency`:

```powershell
aws lambda put-function-concurrency --function-name yobi-analytics-api --reserved-concurrent-executions 50 --region ap-northeast-1
```

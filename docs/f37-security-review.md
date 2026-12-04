# F37 code and security review (2026-11-30, fixes of 2026-12-01, IAM evidence of 2026-12-02)

Scope: PR #176, head `292ad69`, against `develop` `3526165` (99 files), plus the fixes of 2026-12-01, committed to the same branch after that head. Nothing
was merged or deployed.

**Limits of this review.** The review and the fixes were made by the same assistant that wrote much of the code, so none of this is **independent**; PR #176
has no reviewer. It rests on source reading, local runs on simulated AWS (moto) behind the offline guard (a process-level guard, not an operating-system
sandbox), and the read-only AWS configuration reads of 2026-11-30. Nothing here ran against the real API Gateway, real IAM evaluation or real data.

## Result

No way was found to write, to read other data or to bypass an existing check through the new public route. The review confirmed **four defects** (none critical
or high). All four are now **fixed and verified locally** (CI results are on the pull request); nothing is merged or deployed. Several risks can only be
settled against the real service. **This does not make F37 ready for Production.**

## Findings

| # | Severity | Finding (as confirmed on `292ad69`) | Resolution | State |
|---|---|---|---|---|
| F1 | Medium (release safety) | The data-writing code had no on/off switch: deploying it started storing starts, changed how livestream rows are written and needed `dynamodb:PutItem` | [Writer switch](f37-writer-switch.md), off unless exactly `true`; proven on a built package and on candidates built on the live packages | fixed, not deployed |
| F2 | Low | Backfill rollback skipped a write that succeeded but whose answer was lost (`failed`; a resent one could be `rejected`) | Each backfill write stores its run id with the start, and the manifest copy carries it; the rollback reads every copy back and removes only those with its own run ids, whatever the ledger recorded. A resent identical write now succeeds. Details: [backfill plan](f37-backfill-plan.md), "Rollback" | fixed, not deployed |
| F3 | Low (documentation) | The Stage A rollback left the new route's throttle setting on the stage | [Checklist](f37-stage-a-checklist.md) "Rollback" removes it | fixed (rehearsed 2026-11-30 against a fake `aws`) |
| F4 | Low (was informational) | A stored time without a UTC offset was **read as the server's local time**, which could put a video on a day nobody recorded; beside a normal time on the same day it also made the creator's On this day answer 500 | Such a time, a date without a time and years 1 and 9999 are undated and counted in the coverage note. Stored values are never rewritten; the writers already refused them; the backfill dry run counts them (`completedWithUnusableStart`) | fixed, not deployed |

F4 severity was raised after the closer look: the wrong date needed only one such row, not two.

## What the F2 fix does not do (accepted limits, for the reviewer)

- A copy that carries no run id is **never** removed, even when the ledger says `written`: the history worker or lifecycle may have stored the same time.
  Unless every write of it was refused, it is ambiguous: listed (`NEEDS REVIEW`), blocking `--verify` until a person records that it stays. No option
  removes it.
- A history writer that holds the identical time on its own authority removes the run id, so such values are kept, not removed. The history worker
  decides "on its own authority" from what the manifest held when its run started; a completion reporting the stored start always counts. The more the
  backfill overlaps switched-on writers, the more values need a person.
- A copy with this ledger's run id but another time is kept and listed.
- Ownership survives only if every writer that replaces a whole item or manifest entry keeps `actualStartBackfillRun`. The writer candidates built from
  this code keep it. A package built from older code would drop it (its values then stay), and today's live packages drop the start too.
- The ledger is the evidence: a file that is not a ledger of this bucket and table is refused. `--verify` scans every stored start for run ids the file
  does not account for, which exposes missing lines and other runs. Not detectable: a value that lost its run id and whose lines are gone. The account and
  region are not recorded, and `--other-run` and an acceptance rest on the operator's judgement.
- A history worker that read an item before its removal can write the value and id back, although the run that removed it reported `COMPLETE`. Nothing
  prevents the window: a rollback is finished only when `--verify`, run after the next daily pipeline, passes.
- File safety (backfill plan, "Files a run writes are protected"): a report replaces only an earlier report, never a ledger, checkpoint, review list or
  other file; a checkpoint must be one; and a run that writes the ledger or checkpoint holds an operating-system lock on it, released when the process ends.
  The lock stops other runs of these two tools only. Not covered: a writer function, a person, a copy of the ledger on another computer, and two hard links
  to one file.
- The tools were exercised only on simulated AWS. The rollback needs `dynamodb:GetItem` in addition to `UpdateItem`, and `Scan` for `--verify` (not
  verified).

## Needs validation against the real service

| # | Risk | Why it is open | How to settle it |
|---|---|---|---|
| N1 | The route is public, uncached, and shares the API function's concurrency and the account limit with every route. Each call reads stored ranking objects | Whether the stage throttle is one pool or per route is not confirmed; real object sizes and latency are unknown | Set the route limit (checklist 5a), then watch `Count`, `4xx`, `5xx`, `Latency`, `Throttles`, `ConcurrentExecutions` |
| N2 | The shared role can write, so the route is read-only **only because of its code**. **Confirmed by the owner's policy inspection of 2026-12-02** (below); effective permissions are still unverified | Policy statements are not effective permissions | Isolate the route in its own read-only function ([plan](f37-stage-a-readonly-function.md)) |
| N3 | With the switch on, unfinished or undated livestream rows are put one at a time with a condition instead of through the batch writer. Under the table's 100 write units per second cap this may exhaust retries; a failed shard fails the daily execution, which then builds **no rankings** that day | Simulated AWS has no capacity limit | After switching on, watch the first daily run for throttles and duration; switch off on any failure |
| N4 | A throttled (429) or gateway error answer may lack CORS headers; the app then shows its network message and does not retry | API Gateway behaviour not observed | Acceptance check R6 |
| N5 | The new conditional writes (`PutItem` by the history worker, the marked `UpdateItem` and the rollback's conditional removal) have never run live | Needs the permissions and a real run | Stage B and backfill pilot gates |

## Reviewed without a finding

| Area | What was checked |
|---|---|
| Input validation | 1,051 requests per data set against the exact API release package (repeated 2026-12-01 with the new package): every app selection plus malformed and hostile values. Answers were only 200, 400, 404 and 503; no 500. Creator ids are checked against the roster before any storage key is built; topic, content type and flags are closed lists |
| Request path | Only `s3:GetObject` and `dynamodb:Query` calls were made. The role also needs `s3:ListBucket` so that a day not yet written reads as missing rather than denied |
| Error answers | `{error[, code]}` only; no bucket, ARN, table name or trace. A rejected value is echoed inside the JSON message |
| Authentication and write protection | The route needs none by design and has no writing method. Other client and admin routes keep their own checks; tests cover cross-visitor and admin refusal |
| App | No HTML injection sinks added; requests are anonymous `GET`s without headers; at most one per 300 ms (about one a second while a date step is held down); the feature is off unless the build sets `VITE_ON_THIS_DAY_ENABLED=true` |
| Backfill guards | Dry run by default; writes need `--execute --yes --writers-deployed` and a bucket name; conditional, never overwrites; paced; ledger written before each write |
| Packaging | The API builder refuses any base but the pinned live package, changes two files by insertion only, adds none. Neither changed file writes anything |
| New attribute | `actualStartBackfillRun` (Video Master attribute and tracking manifest column) appears in no API answer or ranking result; the pre-F37 code reads data that carries it |
| CI | `pull_request` to `develop` only, `contents: read`, no secrets, credentials not persisted, no deploy step |
| Public repository hygiene | No key, account id, e-mail address or local path found in added lines by pattern search |
| Dependencies | No change to Python or npm dependency files |

## AWS configuration

Read only on 2026-11-30, not re-read since: no On this day route existed, and the API settings F37 depends on were as the [Stage A checklist](f37-stage-a-checklist.md)
expects. Function code hashes and settings were **not** re-read then; checklist step 0 re-reads them before any deployment. IAM role policies were **not**
read. Detailed readings are kept outside this public repository.

## IAM evidence and the isolation decision (2026-12-02)

**Inspected** (by the account owner, at statement level; this review did not read these policies itself and does not repeat the inspection):

| Policy | What the owner found | Consequence for F37 |
|---|---|---|
| the history-storage policy | S3 actions on the history bucket (the full action list was not passed on) and S3 and DynamoDB **write** permissions | the shared role can overwrite ranking results and manifests |
| the topic-catalog policy | DynamoDB read operations (and others) on the topic catalog table | the topic filter's `Query` is allowed |
| the Video Master policy | DynamoDB operations on the Video Master table | together with the history-storage policy, `GetItem`, `PutItem` and `UpdateItem` on Video Master are present in the statements: the writers' needs (not Stage A) are covered |
| a multi-table DynamoDB policy | broad read, write and delete on several application tables | a defect in any code running as this role could change or delete application data |
| the role as a whole | **not read-only** | confirmed |

**Not established:** effective permissions (organization policies, boundaries, conditions, explicit denies were not part of the inspection); whether `s3:ListBucket` is among
the S3 actions (live behaviour suggests it: on 2026-12-02 before the daily run `/videos/recent` fell back to the previous day instead of failing); that the public API is
isolated. The repository's templates (`terraform/manual-iam`, **not** inspected live) also describe a read of the four runtime secrets, the admin key and the push private key
among them, by the shared role; whether the live role has it is unverified, and it is why isolation matters more than the write statements alone.

**Is the shared role acceptable for F37?** Not as the target. It is tolerable only as an interim, because the existing function already serves 35 public routes (write routes
included) with the same role, so one more read-only handler does not widen what a public caller can reach through that function, and a test fails on any AWS call that is not
a read of a ranking object or the catalog. But that is a code guard, not a boundary: one defect in the new, anonymous, uncached handler would run with write and secret-read
power, and a burst on it would use the 50 executions every other route shares.

**Safer alternative, recommended:** [a separate function with its own read-only role](f37-stage-a-readonly-function.md) (`policy-api-public-read.json`: `s3:GetObject` on
`video-ranking/*`, `s3:ListBucket`, `dynamodb:Query` on the catalog, own logs). Nothing existing is changed or removed: the shared role, the live API function and its
code stay as they are. It needs one administrator action (create the role and allow the deployer to pass it). **Verified locally** (simulated AWS, `test_readonly_role_on_moto.py`,
31 tests, also run once against a build of the release candidate's own code): the route answers 200 with those permissions alone; every call it makes is allowed by an independent
evaluator of the policy text; writes, other S3 prefixes, other tables, scans and the secret store are refused with enforced IAM (S3) and by the evaluator (every ARN); the
application's own write functions fail; importing the handler and refusing a bad request make no AWS call; and deliberately altered versions of the policy are caught (by the
author, and 15 by the AI reviewer; the `s3:ListBucket` statement only by the text and evaluator tests, because the emulator cannot show "not found" versus "denied").
**Not verified:** real IAM, real API Gateway behaviour, `s3:ListBucket` and the topic-catalog `Query` in effect (a denied query still answers 200), the new invoke permission's source
pattern, how a route limit replaces existing stage settings, and what a throttled function looks like to the app. The plan covers these with a direct invoke before the daily run and a
log check.

## Remaining administrator actions

Add no permission without the owner's approval; nothing here repeats the policy inspection.

1. Create the read-only role and let the deployer pass it ([the plan](f37-stage-a-readonly-function.md), step 0). Without it only the shared-function Stage A remains.
2. Confirm the deploying user's write permissions listed there (they cannot be read by the CLI user, and a simulation was denied).
3. Before the writers: `dynamodb:UpdateItem` and `GetItem` on `YobiVideoMaster` for the writers and the backfill operator (statements found; effective permission unverified).
4. Check for organization or account controls that a policy simulation does not cover.

Earlier checklist, for the shared role (kept for the record):

1. Run the `simulate-principal-policy` commands in [the release plan](f37-release-plan.md) (P1). Expected: `allowed` for every row.
2. Run `list-role-policies`, `list-attached-role-policies` and `get-role-policy` for each name. Record every `Allow` on `dynamodb:*`, `s3:*`, `lambda:*`,
   `iam:*` or `Resource: "*"`: the public route runs with all of it.
3. Compare the live policies with `terraform/manual-iam/` and record every difference.
4. For the person who deploys: confirm `lambda:UpdateFunctionCode`, `lambda:PublishVersion`, `lambda:GetFunctionConfiguration` and
   `lambda:UpdateFunctionConfiguration` (writer switch), `lambda:InvokeFunction` (optional check), `s3:PutObject` on the artifacts bucket, and `apigateway`
   `POST`, `PATCH` and `DELETE` on this API's routes and stage.
5. For the person who backfills or rolls back: `dynamodb:Scan`, `Query` (table and `creatorId-index`), `GetItem`, `UpdateItem` on `YobiVideoMaster`; manifest
   object read and write in the history bucket; read of the YouTube key parameter.
6. Check for organization or account controls that a policy simulation does not cover.

## Existing conditions, not introduced by F37 (follow-ups)

Infrastructure follow-ups unrelated to F37 are recorded outside this repository.

- Two known test failures outside CI's lists: `creatorDisplayOrderParity.test.ts`, and the existing-site browser suite on `develop`.

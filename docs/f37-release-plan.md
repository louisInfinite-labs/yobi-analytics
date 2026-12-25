# F37 release plan (proposal; nothing here is deployed; last updated 2026-12-07)

> Historical: F37 has since been released. Before any deployment, read [f37-production-deployment-safety.md](f37-production-deployment-safety.md).

Each stage needs separate approval. The rule above all others: existing Production features must not regress. **F37 is not ready for Production**: the
security and real-data checks below are open. Review results: [f37-security-review.md](f37-security-review.md). PR #176 is merged into `develop`
(2026-12-07, merge commit `026e7ba`); **merging deployed nothing**.
Durable copies of the live packages, candidates and evidence are kept outside the repository, with a hash manifest.

## State on 2026-12-07

| Item | State |
|---|---|
| `develop` | merge commit `026e7bae64bc268f7c3ace721561729377894364` (PR #176). Its `src` equals the reviewed head `896dae3`; the merge adds only the root `AGENTS.md`. CI of the head was green |
| Review | an independent **AI** review of `896dae3` was supplied by the owner and its findings are resolved; no human review is recorded |
| Production website | Hosting `da73b2a92d814483` (read 2026-11-30). F37 absent |
| Test site | Hosting `ba349e0d76aa88a1` for the 2026-12-01 build; later Test results are in the readiness report. **Synthetic data** |
| Production API and functions | nothing of F37 deployed except the public read route (see the 2026-12-03 record); writers not deployed, switch absent |
| IAM role policies | statements **inspected by the owner on 2026-12-02**; effective permissions **not verified** (every read of IAM from the CLI user is denied); the shared role is **not read-only** |
| Stage B packages | rebuilt from the merged source, hashes below; **not uploaded** |

Outcomes of the 2026-12-07/08 testing of the five Stage B packages. **Simulated AWS, synthetic data and read-only reads of the real API, CloudWatch and S3: they do not verify IAM,
real throttling or real writes.** Evidence and scripts are kept outside the repository.

| Area | Result |
|---|---|
| F37 backend test list of the CI (966 tests) | passed (2 skipped on Windows: no `time.tzset`, no symbolic links; they run in CI) |
| Stage B packages together (collector-b0, history-worker-b0/-full, ranking-reducer-full, livestream-lifecycle-full), switch unset and `true`, preservation of stored starts over later runs | 54 checks passed, 0 failed (`verify_packages_v2`); manifest write protocol, writer consistency and Collector discovery probes 0 failures; a denied `PutItem` keeps the stored date in both copies and fails the shard |
| History worker write counts against the live package | **differ by design** (one conditional `PutItem` per livestream row that another writer could still change; a batch cannot carry the condition). The old "write calls identical" check was replaced by measurable requirements, run in CI by `test_history_worker_write_volume_on_moto.py`: one put per such row and 25-row batches for the rest, identical write units and stored data, bounded retries on a conflict, a failing write stops the shard but reports what it wrote |
| Real livestream start times through the real parser, writers, manifest, reducer and HTTP handler | passed: 60 real completed streams (start and end as YouTube's public watch pages state them, read 2026-12-08) are stored to the second in UTC and listed on their Japan date, never on the archive's publish date and never in the current year (`test_authentic_youtube_starts_on_moto.py`, with a negative control). The Data API itself was not called |
| Browser: On this day in English, Traditional Chinese and Japanese, desktop, tablet, phone, keyboard, empty and error states | 66 + 66 browser tests passed (synthetic data; the second set runs against the real handler on fake AWS) |
| Test site (real shared API, read only), build of `develop` `97a99ab` (file for file the build live since 2026-12-03) | 29 passed, 2 failed: the two livestream-dating checks, which cannot pass while 113,045 completed livestreams have no stored start; synthetic mode 14 of 14 |
| Full-chain isolated test (2026-12-08), build of `develop` `1f1750e`: NOT an end-to-end test of the permanent Test site | 33 of 33 acceptance checks and 18 of 18 extra checks (English, Traditional Chinese, Japanese x desktop, tablet, phone) passed against the isolated loopback backend, in a browser on the developer's PC (the local copy of the build, and a Hosting preview channel opened from that PC with Edge's Local/Private Network Access checks switched off: with default flags the preview page cannot reach the loopback backend); the two livestream-dating checks pass because the persisted isolated data carries authentic starts (below). **Permanent Test site, real shared API, re-run 2026-12-08: still 29 passed, 2 failed** ("REQUIRED F37 BEHAVIOUR - past livestreams are listed on the day they started": 735 of 735 livestreams have no recorded start); that cannot pass until the existing Production writers populate `actualStartAt` |
| Real API R1, R3, R5, R6 (3 creators, 9 date queries), R2 | passed: every query without problems, 404 `HISTORICAL_DATA_UNAVAILABLE` for the creator without history; 20 of 20 sampled dates equal the YouTube page's Japan date |
| Functions live | the six Stage B/API hashes equal the table below; `api-public-read` is the 2026-12-03 read route |

### Isolated Test backend (2026-12-08)

`tests/f37_validation/f37_test_stack.py` runs the REAL Collector discovery, History Worker Lambda handler, Ranking Reducer, Livestream Lifecycle and API handler on fake AWS (moto, in the
process; table names pinned to `yobi-f37test-*`, fake credentials, offline guard, loopback bind), seeded with a copy of the public catalog (the per-creator ranking results: uploads, Shorts and completed
livestreams WITHOUT a start, as Production is today) and answered, at the YouTube HTTP seam only, with authentic instants. It then serves the two F37 routes on loopback for a Test build
(`--isolated-api`: those two routes go to the loopback backend, every other public read still goes to the shared API, read only; nothing is ever written to a Production resource).
What a run does, and asserts before it reports: the Collector stores newly discovered livestreams through the conditional insert; a number of daily History Worker runs (default 15 = one full Cold rotation;
`--days 9` leaves about a third undated, as in Production mid-rollout) with a conflict injected into every 9th conditional put; a retried day asks YouTube nothing and changes nothing; the Lifecycle stores the
start of a stream that ends; a later, different answer from YouTube changes no stored start; the Reducer builds the results the API reads; every authentic start is stored to the instant in Video Master AND in the
manifest, no upload carries a start, and the real code logged no warning or error. `test_f37_test_stack_on_moto.py` runs it in CI on the 60 authentic samples already committed.

**What this is and is not.** The stack is a local simulation: nothing in it is deployed, the permanent Test site never calls it, and no public Firebase Test backend exists or is planned (no new infrastructure was created). It proves that the writer, persistence, API and frontend code produce the right dates from authentic starts; it does not replace permanent-site acceptance, which needs real `actualStartAt` values in Production.

Result of the first run (nine daily runs, before the backfill phase existed; the backfill run below supersedes it for the dating counts): 1,035 real completed livestreams (all 735 of one creator, the newest 300 of another), 699 dated after nine daily runs and 336 still undated (the note "N livestreams have no
recorded start date yet" is shown and checked); 0 starts wrong; 79 injected conflicts retried; 0 starts changed by a later different answer; 0 attempts to leave the machine.
**The start instants are the ones YouTube's public watch pages state (`liveBroadcastDetails.startTimestamp`, read 2026-12-08, one paced GET per video), not a `videos.list` call: no Data API key was used, so
`liveStreamingDetails.actualStartTime` itself has not been read for these videos.** The Data API's `actualStartTime` is expected to be the same instant, but that is NOT verified: comparing the two needs the key, which the session may not read
(`/yobi-analytics/youtube-api-key`, SSM) without the owner's permission.

### The one-time backfill on the isolated stack (2026-12-08)

The stack also runs the REAL backfill (`scripts/backfill/backfill_video_actual_start.run_backfill`: real `get_video_statistics` parser over recorded `videos.list` answers, real conditional `set_video_actual_start`, real manifest patch, real ledger and
checkpoint files) over whatever the daily runs have not dated (`--skip-backfill` turns it off). It is deliberately run badly: the first run is stopped after 3 requests, every 11th write is throttled, and three seeded livestreams are ones YouTube no
longer returns. The operator's answer, re-running, is what the stack does until nothing is eligible. Measured with 2 daily runs (`--days 2`): Video Master held **1,038 completed livestreams = 1,035 authentic + 3 unavailable**. Before the backfill 134 of them were dated (all authentic: set by the two daily runs, the Lifecycle and the Collector) and **904 were undated = 901 authentic + 3 unavailable**; 134 + 901 = 1,035, so the sets do not overlap and the 3 unavailable ones are inside the 904, not on top of it.
The backfill ran 6 times (the sixth found nothing eligible; 52 `videos.list` requests, batches of at most 50) and asked about exactly those 904 videos, none that already had a start: **901 starts written** (after 90 throttled write attempts were counted as `writeFailed` and retried by re-running, so 991 attempts), 3 settled as unavailable and left undated. Result: **1,035 of 1,038 livestreams have `actualStartAt`**, stored to the second in Video Master and the manifest, and the 3 unavailable ones do not (1,627 Video Master rows in all; no upload or Short carries a start).
Also: every start stored before the backfill is unchanged, a final re-run asked YouTube nothing and wrote nothing, and a later different YouTube answer changed no start (backfilled ones included). Through the Reducer, the API and the browser
acceptance on this data: **33 of 33 acceptance checks and 18 of 18 extra checks pass, including both "REQUIRED F37 BEHAVIOUR" checks (735 dated; 9 authentic listed on 1/7)**. This is the isolated stack, not the permanent Test site.
The count of what the real backfill would plan in Production was recomputed on 2026-12-08 from the newest published ranking results (still the 2026-12-07 ones): 113,045 completed livestreams, all without a start, 0 unusable, 2,261 requests (22.6% of the daily quota).
The Data API's `actualStartTime` itself has still not been read for these videos (no key available to this work); the stack answers the Data API's shape with the instants YouTube's public watch pages state.

### Capacity of the history worker's conditional puts (reconciled 2026-12-08)

- `YobiVideoMaster` is on-demand (`PAY_PER_REQUEST`) with a maximum of **100 write request units per second** (200 read). The daily run writes about 14,943 rows (about 9,403
  livestream rows take the conditional put, 5,540 uploads the batch), about 1 write unit each: the total is the same as the old batch (15,103 units on 2026-12-07).
- CloudWatch (1-minute data exists for the last 15 days): on each of those days the daily run consumed **14,111 to 15,094 write units in a single minute** (about 235 to 252 a second,
  2.4 times the configured maximum) with **0 throttled requests** (`WriteThrottleEvents` 0 over 30 days, `ThrottledRequests` 0 for `BatchWriteItem`, `PutItem` and `UpdateItem` over 7 days).
  The setting is therefore not enforced as a strict per-second limit at today's load; the mechanism and the per-second peak are not observable here. Nothing in this proves how the
  single-request pattern behaves on the real table: **real throttling of the switched-on history worker is still unmeasured.**
- Simulation of the code's behaviour (16 shards, the day's 14,943 rows, whole-request `ThrottlingException` injected under a strict token bucket, botocore's default 10 attempts):

| Sustained cap | Today's batch path | Conditional-put path |
|---|---|---|
| 100 units/s | 9 of 16 shards fail | 12 of 16 shards fail |
| 250 units/s | 2 of 16 shards fail | 0 fail |
| 500 and 1000 units/s | 0 fail | 0 fail |

  A strictly enforced 100 units/s would break today's live package too, so the new path is no more throttle-sensitive than the one running now in these runs. A failed shard raises
  `VideoMasterError`: the execution fails and that day's rankings are not built (the next day's run repeats it). The gate for B0-2 is therefore: 0 throttles and no failed execution on the first pipeline.

### R8: how many starts exist, and how fast daily observation can add them (read only, 2026-12-08)

- The public route's coverage fields, summed over all 116 creators that have history (3 have none): **113,045 completed livestreams have no stored start** (of 137,295 catalog rows). The
  earlier 735 and 1,492 are the figures of two single creators.
- The daily run freshly observes about 9,300 completed livestreams (the rest of its 137,000 rows are carried forward and fetch nothing). From 30 days of history files, the share of today's
  113,045 observed at least once: 8.3% after 1 day, 48.0% after 7, **93.4% after 14, 99.8% after 21**; 147 (0.13%) were not freshly observed in 30 days; the usual gap between two observations
  of one video is 15 days. An observation only records a start if YouTube returns `actualStartTime`: 60 of 60 sampled real archives state a start and none is read as a Premiere, but the
  Data API's own answer was not read (no key was used). **Daily observation therefore covers about 99.8% after three weeks, not every record**; the rest needs the backfill.
- Backfill size if it were run for all of them: 113,045 videos at 50 per `videos.list` call is 2,261 quota units. Recording from the daily run costs no extra quota (the same request).

### What cannot be tested before the writers are deployed

| Gate | Needs | Why it cannot be done earlier |
|---|---|---|
| `dynamodb:PutItem` (and `GetItem`, `UpdateItem`, `BatchWriteItem`) on `YobiVideoMaster`, `s3:PutObject` on the history bucket for `yobi-analytics-lambda-role` | an account administrator (the CLI user cannot read role policies: `GetRole` works, `ListRolePolicies`, `ListAttachedRolePolicies` and `SimulatePrincipalPolicy` are denied) | effective permissions are visible only through IAM or a real write by that role |
| Throttling of about 9,400 conditional puts a day on the real table | the first B0-2 pipeline (gate: 0 throttles, execution succeeded) | CloudWatch shows today's batches only; the setting is not enforced as a strict limit, the mechanism is unknown |
| R8: real livestreams dated on the real site | writers switched on and at least one daily pipeline (about 9,300 completed livestreams a day; 14 days for 93%, 21 for 99.8%), then the backfill for the rest | no start is stored today |
| R9 on a physical iPhone with Safari | the owner's device | all automated English, Chinese and Japanese checks pass; touch and Safari behaviour need the device |
| Production website with `VITE_ON_THIS_DAY_ENABLED=true` | Production Hosting approval, after R8 and R9 | by design |

## Safe sequence from here

Local results of 2026-12-01 are in [the readiness report](f37-readiness-report.md). They use simulated AWS and synthetic data: **they do not verify IAM, the
real API or real data, and do not support a Production deployment.**

Nothing here is authorized by this document. Do one step at a time; a failed pass condition stops the sequence.

| # | Step | Who / approval | Pass | Stop or undo |
|---|---|---|---|---|
| 1 | Commit and push the 2026-12-01 fixes to PR #176; CI | **done** | CI green on the head, with the new test files in its list | fix on the branch, CI again |
| 2 | Independent review of that head ([writer switch](f37-writer-switch.md), rollback, public route) | a reviewer who did not write it | findings resolved. The review must name the commit it covers | fix on the branch, CI again |
| 3 | Merge PR #176 | **done 2026-12-07** (`026e7ba`) | merged tree equals the CI-tested tree | revert on `develop`. Merging deploys nothing. From here **do not run `terraform apply` or package `src` for a deployment** without reading step 9 |
| 4 | IAM verification (P1), including the writers', toggle and backfill operator permissions | account administrator | every row `allowed`; any broad grant accepted by the owner | stop; add no permission without approval |
| 5 | Stage A, gate A. **Recommended: a separate read-only function** ([plan](f37-stage-a-readonly-function.md), needs one administrator action); fallback: API code only on the shared function | Production API approval | the plan's steps 1 to 3, or [checklist](f37-stage-a-checklist.md) steps 0 to 4 | that document's "Rollback" |
| 6 | Add the route and its limit (public at once), gates B and C | Production API approval for the route | the plan's steps 4 to 6, or checklist steps 5 to 7 | that document's "Rollback" |
| 7 | Production API validation, automated | approval to read the real API | "Automated check" below: no problems | delete the route |
| 8 | Real-data acceptance, uploads (R1 to R7) | owner | every row passes | delete the route |
| 9 | Writer functions rebuilt from the merged head and deployed **with the switch off** | Production function approval, after step 4 | Stage B gates; no `actualStartAt` appears | that function's previous package |
| 10 | Switch on: history worker, watch one daily pipeline; then lifecycle | Production function approval | gates; no throttles, no "kept changing" warnings | switch off: lifecycle first, then history worker |
| 11 | Backfill (optional): dry run, probe, pilot, batches | data write and YouTube quota approval | [backfill plan](f37-backfill-plan.md) | `rollback_video_actual_start.py` (`--reconcile` first; removes only values it can prove, from storage and from the published results; run outside the daily pipeline; no success until 30 minutes after the last removal; finished only when `--verify` also passes after the next daily pipeline) |
| 12 | Real-data acceptance, livestreams (R1 to R9) | owner | every row passes | as step 10 or 11 |
| 13 | Production website with `VITE_ON_THIS_DAY_ENABLED=true` | Production Hosting approval; parity re-check first | site checks pass | Hosting rollback, or rebuild without the variable |

### Automated check (steps 7, 8 and 12)

`real_data_check.py` (a local tool kept outside the repository). It sends paced `GET` requests (two per
second) to the new route and `/videos/recent` only, stops at the first throttle or server error, and refuses a non-local address without
`--allow-remote`. It checks fields and dates, that years are earlier than the current one, that uploads and Shorts match `/videos/recent` for the same
date (R3), time and size (R5), and that a bad date is refused; it lists sample videos for R2 and R8, which stay manual. A creator with thousands of
uploads takes a few hundred requests. Verified only against the local synthetic server and planted errors. Choose dates the creator really has uploads on.
Set `F37_TOOLS` and `F37_WORK` to folders outside the repository first.

```powershell
python "$env:F37_TOOLS\real_data_check.py" --base <API base URL> --creator aizawa_ema --creator <another creator> --creator <a creator without history> --date <M-D> --date <another M-D> --out "$env:F37_WORK\real-report.json" --allow-remote
```

## Live baseline (read 2026-11-26)

| Function | Live CodeSha256 | First-party files differing from `develop` |
|---|---|---|
| api | `pL09eMM8LKAeCR8FQplB6EGBHt9RGX5KV55VK+lNsIA=` | 6 older |
| livestream-lifecycle | `fTmhFeRZUqrdBHCAW2nVunJ8ZG9BsYiiHBJr0JsG69c=` | 12 older |
| notification-dispatcher | `ga+JFFr8UZ/DTEb+WY+5ZNCZsyjdtbMXOI3f2CT8JBo=` | 7 older |
| history-worker | `6yHbzNYLo54IirtftBmWTwuNhl9+365V1RL6oz3Ic+U=` | 17 older |
| ranking-reducer | `pCm2ZUVDu49B2BTQEMSvwAyOFUAqtEQgPDvJ5QlIjpU=` | 18 older |
| collector | `zs1wKRD3xUiuI24uObC+KMeAWJ6VolRDQvAouyVW6Jw=` | 17 older |

- No live package contains first-party code that is absent from git history. All six carry `certifi 2026.10.23` (same `cacert.pem`); third-party files are
  identical except Windows launcher scripts under `bin/` in collector and history-worker. Every candidate keeps the live package's third-party files byte for byte.
- Existing HTTP API: 35 routes and one Lambda integration; CORS, throttle and reserved concurrency as in the Terraform files.
- No function had published versions or aliases.

## Live configuration re-read (2026-11-29, read-only)

Re-read on 2026-11-30, read only: the API settings F37 depends on were unchanged. Function code hashes and settings, tables and buckets were **not**
re-read on 2026-11-30.

- All six function hashes in the table above were unchanged on 2026-11-29, as was `emergency-stop`; the API package builder's pinned base was still the
  live package.
- The routes, CORS, stage and API function settings were as the [Stage A checklist](f37-stage-a-checklist.md) expects. The API function has no
  history-bucket variable and uses the code's default bucket. The F37 artifact prefixes were empty.
- **IAM permissions are not verified.** Whether the documented stage throttle is one pool for all routes or a limit per route is not confirmed by AWS's
  documentation either; the function's concurrency is shared by every route.
- Detailed readings are kept outside this public repository.

## Production release order (nothing is authorized; each step needs its own approval)

| Step | Action | Needs | Passes when | Undo |
|---|---|---|---|---|
| P0 | Git: review and merge PR #176 ([git plan](f37-git-release-plan.md)) | review, then Git approval | CI green on the merged head | revert on `develop` |
| P1 | IAM verification, read only | an account administrator | every row below is `allowed` | nothing changes |
| P2 | Stage A: a separate read-only function, then the route with its rate limit ([plan](f37-stage-a-readonly-function.md)); fallback: [checklist](f37-stage-a-checklist.md), steps 0 to 7 and 5a | Production API approval (and the one administrator action for the role) | gates A, B and C | the document's "Rollback" |
| P3 | Real-data acceptance, part 1 (uploads) | approval to read the real API | R1 to R7 below | delete the route |
| P4 | Stage B: writers B0 to B3 | Production function approval, after P1 | the Stage B gates | the Stage B rollback targets |
| P5 | Backfill ([plan](f37-backfill-plan.md)); optional, only after P4 | data write and YouTube quota approval | each step's pass column | `rollback_video_actual_start.py` |
| P6 | Real-data acceptance, part 2 (livestreams) | at least one daily pipeline after P4 or P5 | R1 to R9 | as P4 / P5 |
| P7 | Production frontend with `VITE_ON_THIS_DAY_ENABLED=true` | Production Hosting approval | P6 accepted and the parity check below | Hosting rollback, or rebuild without the variable |

The API goes first: a frontend with the switch on against today's API shows an error. P2 and P4 do not depend on each other; P5 depends on P4.

Compatibility checked locally on 2026-11-29: on identical simulated AWS, the saved live API code and the candidate of that day gave identical answers to 80
requests across the 35 existing routes (not repeated for the 2026-12-01 candidate, which differs only inside the new On this day function). On 2026-12-01 the
new API candidate answered 1,051 On this day requests per data set exactly as the branch code does, with no server error and only read calls.

## P1: IAM verification

**Policy statements were inspected by the account owner on 2026-12-02; effective permissions are still unverified.** All six functions use `yobi-analytics-lambda-role`.

| Policy (owner's inspection) | Found | Meaning |
|---|---|---|
| the history-storage policy | S3 actions on the history bucket and S3 and DynamoDB write permissions | the role can write; the exact action list was not passed on |
| the topic-catalog policy | DynamoDB read operations on the topic catalog table | the topic filter works |
| the Video Master policy, with the above | `GetItem`, `PutItem`, `UpdateItem` on Video Master present in the statements | the writers' needs are covered (not for Stage A) |
| a multi-table DynamoDB policy | broad read, write and delete on several tables | not least privilege |
| the role | not read-only | the public route is read-only only because of its code |

Decision (2026-12-02): give the route its own role and function ([security review](f37-security-review.md), [plan](f37-stage-a-readonly-function.md)); the shared role and every
permission current features use stay as they are. The table below is what the **shared** role needed for the shared-function alternative.

| Used by | Action | Resource | Declared in `terraform/manual-iam` | Evidence from live behaviour |
|---|---|---|---|---|
| API (Stage A) | `s3:GetObject` | history bucket, `video-ranking/*` | yes (`policy-lambda-history-access.json`) | `/videos/recent` reads the same objects |
| API (Stage A) | `s3:ListBucket` | history bucket | yes (`policy-lambda-history-access.json`) | without it a not-yet-written day reads as denied and the request answers 500 instead of using an earlier day |
| API (Stage A) | `dynamodb:Query` | `YobiTopicCatalog` | yes (`policy-lambda-topic-catalog-access.json`) | `/topics` reads it. **A missing grant causes no server error**: the code logs a warning and uses its smaller built-in topic list, so a topic that is only in the catalog answers 400 |
| history worker (B2, only once switched on) | `dynamodb:GetItem`, `dynamodb:PutItem` | `YobiVideoMaster` | yes | the new conditional `PutItem` has never run live |
| lifecycle (B3) | `dynamodb:UpdateItem` | `YobiVideoMaster` | not found | the live function already updates items |
| existing writers | `dynamodb:BatchWriteItem` | `YobiVideoMaster` | not found | existing behaviour |

Effective permissions can be checked with these (read only; the policy inspection itself is done, so they are needed only for the final proof):

```powershell
$Account = aws sts get-caller-identity --query Account --output text
```

```powershell
$Role = "arn:aws:iam::${Account}:role/yobi-analytics-lambda-role"; $Table = "arn:aws:dynamodb:ap-northeast-1:${Account}:table"
```

```powershell
aws iam simulate-principal-policy --policy-source-arn $Role --action-names dynamodb:GetItem dynamodb:PutItem dynamodb:UpdateItem dynamodb:BatchWriteItem --resource-arns "$Table/YobiVideoMaster" --query "EvaluationResults[].[EvalActionName,EvalDecision]" --output table
```

```powershell
aws iam simulate-principal-policy --policy-source-arn $Role --action-names dynamodb:Query --resource-arns "$Table/YobiTopicCatalog" --query "EvaluationResults[].[EvalActionName,EvalDecision]" --output table
```

```powershell
aws iam simulate-principal-policy --policy-source-arn $Role --action-names s3:GetObject --resource-arns "arn:aws:s3:::yobi-analytics-history/video-ranking/check.json" --query "EvaluationResults[].[EvalActionName,EvalDecision]" --output table
```

```powershell
aws iam simulate-principal-policy --policy-source-arn $Role --action-names s3:ListBucket --resource-arns "arn:aws:s3:::yobi-analytics-history" --query "EvaluationResults[].[EvalActionName,EvalDecision]" --output table
```

(Done by the owner at statement level on 2026-12-02: the role can write, so the route is read-only only because of its code.) To read the policies again:

```powershell
aws iam list-role-policies --role-name yobi-analytics-lambda-role
```

```powershell
aws iam list-attached-role-policies --role-name yobi-analytics-lambda-role
```

Then, for each policy name the first of those lists:

```powershell
aws iam get-role-policy --role-name yobi-analytics-lambda-role --policy-name <name>
```

Two other identities need their own check before use: the deployer (list in the checklist) and the backfill operator (backfill plan, gate 2). A policy
simulation does not cover every control (organization policies, for example): the first real call in each gate is the final proof. Add no permission without
approval.

## Rate limiting

| Layer | Today | For F37 |
|---|---|---|
| HTTP API stage | rate 10 per second, burst 20; whether one pool or per route is unconfirmed | unchanged |
| The new route | does not exist | recommended: rate 5, burst 10 (checklist step 5a), so date browsing cannot take the whole allowance |
| API function | reserved concurrency 50, shared by every route | unchanged |
| The app | | at most one On this day request per 300 ms per visitor, and about one a second while a date step is held down; a 429 is retried twice, then the view says the service is busy |
| Cache | none | none: each request reads the ranking object (and the catalog for a topic filter) |

With the separate function the route has its own 20 executions. **Assumption, not measured:** at 1 to 2 seconds per request (the existing API averaged about 0.6 s per hour; a cold
start of the large package is slower) that serves roughly 10 to 20 requests per second, so the recommended route limit (5 per second, burst 10, global for all visitors) should make the
stage answer 429 (retried by the app) before the function is exhausted. A function that runs out of concurrency probably reaches the client as a 5xx, which the app does not retry
(unverified for HTTP APIs). The reservation comes out of the account's unreserved pool (949 on 2026-12-02; Lambda keeps at least 100 free): the plan stops if fewer than 120 remain.

A client that ignores the app's pacing is limited only by the stage and route settings. After P2, watch the API's `Count`, `4xx`, `5xx` and `Latency` metrics
and the function's `Throttles` and `ConcurrentExecutions`.

## Real-data acceptance (P3 and P6)

Synthetic-data results do not count here. Read real data without writing: run the app locally with the switch on and `VITE_API_BASE_URL` set to the real
API, in a browser opened through `e2e/helpers/automationGuard.mjs` (it blocks analytics and every writing request). Also abort `GET /live-streams` there,
because that read can write a video classification. Showing real data on the Test site instead needs a separate change and approval, because the deployed
app can write client records.

| # | Check | Pass |
|---|---|---|
| R1 | Contract: at least 3 creators (Hololive, VSPO, one without history) | 200 with the fields the app reads; the creator without history shows "not available", never "no videos" |
| R2 | Dates: 20 or more returned videos against their YouTube pages, late-night Japan time ones included | month and day match in Japan time; every year is before the current year |
| R3 | Completeness: one creator and date against the `/videos/recent` pages | no eligible upload of that date is missing; no upcoming or live stream appears |
| R4 | Coverage line | the undated count is plausible (nearly all livestreams in P3, falling after P4 and P5) |
| R5 | Busiest date and largest creator | under 2 s once warm, cold start recorded, response well under 6 MB, "newest 500" note when cut |
| R6 | Errors seen from another origin: a bad request, the writing method, throttling | readable status with CORS headers or the app's error state; never "no videos" |
| R7 | Existing site | checklist gate C holds after 30 minutes and again after the next daily pipeline |
| R8 | Livestreams (P6) | 20 streams dated by their actual start, matching YouTube; none dated by publish time |
| R9 | English, Chinese and Japanese on desktop and a physical phone, Safari included | layout and wording accepted by you |

## Frontend release (P7) and parity

Build from a `develop` that contains both merged pull requests, with `VITE_ON_THIS_DAY_ENABLED=true`, and follow the existing Production Hosting recipe,
keeping the previous release's assets. Parity was verified on 2026-11-30 for `develop` `3526165` (21 of 21 built files identical to Production) and for
the F37 head without the switch (same apart from asset names). **Check it again at release time:** compare a build without the switch against live
Production; any unexplained difference stops the release.

## Before any stage: offline test isolation (fixed 2026-11-26; part of the F37 branch, not yet on `develop`)

Local tests could reach real services. `scripts/testing/offline_guard.py` (Python tests, their child processes and the browser fixture server) and
`frontend/dashboard/e2e/helpers/offline.mjs` (browser, dev server, test runner, unit tests) now refuse everything outside the machine; self tests:
`tests/test_offline_guard.py`, `e2e/guard/offline.spec.ts`, `src/test/offlineGuard.test.ts`. A simulated outside world lies under the guard in test
sessions (`outside_simulation.py`, `offlineSimulation.cjs`), so testing the guard switched off sends nothing
([incident record](incidents/2026-11-26-test-guard-git-push.md)). Until PR #176 is merged, a checkout without them
(including `develop`) is **not** offline: do not run its smoke or backend suites without an outbound block. Native code, programs not started through
`subprocess`, and a local port someone forwards outward are not covered.

## Scope decisions (2026-11-29)

- **Previous Years means earlier calendar years only.** A video counts when its local year (Asia/Tokyo by default) is before the current year in that zone;
  this year's dates never count, whether past, today or still to come.
- **Historical Discoveries is not part of F37.** It will be a separate feature.
- Acceptance runs on the Test site with synthetic data only. It does not establish compatibility with the real Production API.

## Stage A: one public read route on the existing API (decided 2026-11-28; not deployed)

On this day is available to every visitor, signed in or not, and is read-only. This replaces the 2026-11-27 sign-in-gated `POST` and the earlier standalone
Lambda plan. Create no IAM role or permission, Lambda function or API. Commands, gates, backup and rollback:
[f37-stage-a-checklist.md](f37-stage-a-checklist.md).

| Item | Setting |
|---|---|
| Lambda `yobi-analytics-api` | Code only, patched onto its LIVE package: `api_handler.py` and `read_api.py` edited by insertion only; no file added |
| HTTP API `yobi-analytics-http-api` | One added route `GET /creators/{creatorId}/videos/on-this-day` on the existing integration; CORS, throttle and the 35 routes unchanged |
| Access | Public. No writing method exists on the path; every existing writing route keeps its own check |
| Role, environment | Unchanged. The role can write, so read-only is enforced by the code, not by IAM |
| Not in this package | The branch's `actualStartAt` changes to `/videos/recent` and to the completed-stream overlay (they change existing responses) |

Package only with `scripts/deploy/build_f37_api_candidate.py`: the branch's `src` also adds `actualStartAt` to `/videos/recent` and to the completed-stream
overlay, so a package built from the tree would change existing responses.

Frontend: the view is hidden unless the build sets `VITE_ON_THIS_DAY_ENABLED=true`. Leave it unset for Production until the release is approved.

What Stage A alone can show: the live ranking reducer does not emit `actualStartAt`, so until Stage B (B1 and B2) livestreams are reported as undated; only
uploads, Shorts and Premieres are dated (by `publishedAt`).

## Stage B: writers (accepted in principle, NOT authorized)

Writers are deployed with the [writer switch](f37-writer-switch.md) off and switched on separately (step 10). Candidates are the live packages with only the
listed files replaced; `video_ranking.py` (reducer), `youtube_client.py` and `dynamodb_store.py` (history worker) are applied onto older live files.

| Order | Function | Candidate | Files replaced | Behaviour as deployed (switch absent) | Rollback target |
|---|---|---|---|---|---|
| B0-1 | collector | `collector-b0` | video_master, tracking_manifest, main, dynamodb_store | as today; stored starts survive discovery; a manual full rebuild re-reads starts and writes a shard only while it is unchanged | live package **only while no start exists** |
| B0-2 | history-worker | `history-worker-b0` | video_master, tracking_manifest, history_worker, dynamodb_store | records no new start; stored starts survive the daily run, also one another writer stores during it (conditional put for livestreams without a start or unfinished, unclassified videos and rows with a backfill run id) | live package **only while no start exists** |
| B1 | ranking-reducer | `ranking-reducer-full` | video_master, tracking_manifest, ranking_reducer, video_ranking, video_ranking_result | ranking rows include a start when one exists | live package (safe: reads only) |
| B2 | history-worker | `history-worker-full` | + history_worker_handler, youtube_client | as `history-worker-b0` until switched on | `history-worker-b0` |
| B3 | livestream-lifecycle | `livestream-lifecycle-full` | video_master, tracking_manifest, dynamodb_store, livestream_lifecycle | as today until switched on | live package (safe: targeted updates only) |

Not deployed: api, notification-dispatcher, emergency-stop, schedules, backfill. No new YouTube or Holodex request. The only environment change is the switch.
Once it is on, normal observations add `actualStartAt` to existing records gradually: about 93% within 14 days and 99.8% within 21 days of today's completed livestreams are re-observed (see R8 above); the remainder needs the backfill.

Preconditions: `dynamodb:PutItem` on `YobiVideoMaster` confirmed for `yobi-analytics-lambda-role` **before either history worker candidate is deployed**
(both use it on every daily run, whatever the switch says; without it the shard fails and that day has no rankings). The conditional puts are one request per
row against the table's 100 write units per second: duration and throttling have not been measured on real AWS. Each live hash re-read and equal to the table above (otherwise
rebuild the candidate); a version published for each function before its update; the zips uploaded to the artifacts bucket under a new rollback prefix.

Windows: history-worker and ranking-reducer outside 17:30-18:30 JST; collector between discovery windows; lifecycle any time, then watch two 5-minute cycles.
One function per window.

CodeSha256 of the local builds of 2026-12-07 from the merged source (`develop` merge commit `026e7ba`; `src` equals the reviewed head `896dae3`: the manifest write
protocol, the switch-independent guarded write, the Collector discovery fixes and the S3 409 conflict handling included) on the saved 2026-11-26 live packages.
**Rebuild from the then-current head before any upload** and compare. Every earlier build is outdated: never upload one (`nMmy...`, `wSvI...`, `KFhK...`,
`Q5DU...`, `SKgJ...` are the 2026-12-04 builds: they lack the Collector discovery fixes and the S3 409 handling; `9QHW...`, `tFBT...`, `/asu...`,
`FyjC...`, `i2WX...` have no writer switch; `DYrs...`, `TF2i...`, `/WVL...`, `7p+6...`, `mXpB...`, `ocZI...` drop the run id from the manifest; `om6s...`, `e02b...` keep a run id on a time the history writer also holds; `xRaF...`, `NdJC...`, `YgKS...`, `B4yt...`, `pYIn...` lack the manifest write protocol; `3wBy...`, `7Szy...` let a history worker with the switch off replace
a start stored during its run).

| Candidate | CodeSha256 |
|---|---|
| collector-b0 | `r+HlinBzW0cPL1lK+D9y9i2HK7ATCwHK39+2ud0bR+I=` |
| history-worker-b0 | `aW/7wCdE1dLoxYKQvXv8c6uCMvH/9HlAws3ddboOTuY=` |
| ranking-reducer-full | `JItzrbNgxP/q6qH8lbJnR25IuZOnKWCLc+UhHRTORkg=` |
| history-worker-full | `h8K1QOdGXhPyrarF7hZfNspEmwpOvdxwh+jeUzyMQBg=` |
| livestream-lifecycle-full | `S8dIU8fHJj+fFH4KeS88875R7zqCq7lr574P6wKTQr4=` |

These hashes are reproducible: building from `896dae3` and from `026e7ba` gave identical packages. The 2026-12-07 change that follows `026e7ba` (the write-volume test and
documents only) touches no `src` file, so it does not change them; rebuild and compare anyway before an upload.

The Stage B builder script is kept outside the repository.

Gate after each step (stop and roll back that function on any failure):

| Function | Wait for | Must hold |
|---|---|---|
| collector | next discovery run, then the next 15-minute new-video dispatch | no errors; discovery summary covers the same creator count as before; new-video events recorded and dispatched as before; no new warning kinds |
| history-worker | next 18:00 JST pipeline | execution SUCCEEDED, duration comparable, 16 history objects of comparable size, 0 errors, 0 DynamoDB throttles; after B2 no "kept changing" warnings |
| ranking-reducer | same pipeline | one ranking object per creator for the date; no "ranking build/persist failed" line (it does not raise); `/videos/recent` unchanged in shape |
| lifecycle | two cycles | 0 errors; Live Status and Schedule normal on the site; no new warning kinds |
| all | immediately | public baseline requests unchanged |

### Rollback procedure (any Stage B function)

1. Before the first update, upload every live zip and its rollback target from the durable folder to a new rollback prefix in the artifacts bucket, and compare
   hashes. The zips are about 77 MB, above Lambda's direct-upload limit, so both deploy and rollback go through S3.
2. **Before returning the history worker to an earlier package, switch the lifecycle off** (and finish or stop any backfill): a history worker without
   this protection can overwrite a completion and start that another writer stores during its run.
   Restore code only: `aws lambda update-function-code --function-name <name> --s3-bucket <bucket> --s3-key <prefix>/<rollback zip>`, then
   `aws lambda wait function-updated --function-name <name>`.
3. Confirm `CodeSha256` equals the rollback target's hash (live table above, or `history-worker-b0` / `collector-b0` after B2). Nothing else changes in a
   deploy, so environment, role, timeout, memory, concurrency and schedules need no restore. A published version is a record only: without aliases, `$LATEST`
   is restored by uploading the zip again.
4. Repeat the gate for that function.

### Keeping collected starts

- Once any start exists (writers switched on, or a backfill), **never** return history-worker or collector to the current live packages: measured offline on the live code, the history worker erased 58/58 stored
  starts from Video Master and the manifest. A collector discovery erases the starts in every manifest shard it patches (58/58 when every shard received a new
  video; 5/58 in a run of the real entry point that added 4 videos). Their B0 packages erased 0 (repeated on 2026-12-04 with the builds above, which also
  keep the backfill's run id where Video Master and the manifest both carry it).
- The reducer and the lifecycle never rewrite stored records, so their live packages remain safe rollback targets (measured: 0 erased).
- A backfill rollback excludes concurrent writers only if every live history-worker and collector package holds the manifest write protocol
  ([backfill plan](f37-backfill-plan.md), "Concurrent writers"): for the collector `main`, `dynamodb_store` and `tracking_manifest`, for the history
  worker `history_worker`, `dynamodb_store` and `tracking_manifest`. The candidates above hold it; the packages live today and every earlier build do
  not: run no backfill rollback while one of those is live.
- Do not run a manifest-writing maintenance script (topic, title or classification backfills) from a checkout older than this branch once starts exist.
- Any later patch release must start from the then-current live package.
- Data recovery of last resort: point-in-time recovery of `YobiVideoMaster` (to a new table); versioned history bucket.

## Public access: what protects the route

- Input is validated (month and day, time zone, topic, content type, creator id length); bad input is a 400 and unexpected failures are a plain 500.
- Only `GET` exists. The request path reads one ranking object and, for a topic filter, the topic catalog; tests fail on any other AWS call.
- No sign-in and no cache. The function's concurrency (50) is shared with the whole API, and so is any account limit; the new route has no throttle of
  its own unless step 5a of the checklist sets one. The app starts at most about three On this day requests a second per visitor (about one while a date step
  is held down).
- Writes are prevented by the code path only: the existing role has write permissions.
- Never exercised against a real API Gateway or real data yet.

## Stage C: Test site

All acceptance testing, F37 included, uses the permanent Test site https://oshiyobi-prod-test.web.app (project `oshiyobi`, deployed only
from the separate Test checkout). It serves synthetic data. Real data there needs the Stage A route and a change to the Test build so that it may read it:
a separate approval. Production Hosting is never touched by a Test deployment.

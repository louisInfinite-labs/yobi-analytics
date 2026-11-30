# F37 release plan (proposal; nothing here is deployed; last updated 2026-11-30)

Each stage needs separate approval. The rule above all others: existing Production features must not regress.
Durable copies of the live packages, candidates and evidence, kept outside the repository: `Documents\oshiyobi-f37-preflight-2026-11-26\` (`MANIFEST_SHA256.txt`).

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
- Existing HTTP API: 35 routes, no authorizers, CORS `*`, stage throttle rate 10 / burst 20, one Lambda integration.
- Concurrency: account 1000, unreserved 949; reserved: api 50, livestream-lifecycle 1. No function has published versions or aliases.
- `YobiVideoMaster`: on-demand, capped at 100 write / 200 read units, deletion protection, point-in-time recovery 35 days. History bucket: versioned.

## Live configuration re-read (2026-11-29, read-only)

- All six function hashes in the table above are unchanged, as is `emergency-stop`; the API package builder's pinned base is still the live package.
- 35 routes, equal to `terraform/api_gateway.tf` without On this day; every route has authorization `NONE` (writes are protected in the Lambda code);
  no authorizer, custom domain, access log or per-route setting; CORS origins `*`, methods GET / POST / PUT / DELETE; stage `$default`, auto-deploy,
  throttle rate 10 / burst 20; one `AWS_PROXY` integration, 30 s timeout. The invoke permission covers `/*/*`.
- API function: Python 3.12, 1024 MB, 60 s, reserved concurrency 50, role `yobi-analytics-lambda-role`. It has no history-bucket variable and uses the
  code's default bucket. Artifacts bucket versioned; `f37-api/` and `rollback-f37-api/` empty. No published version.
- `YobiTopicCatalog` has neither deletion protection nor point-in-time recovery (F37 only reads it).
- **Not readable:** IAM. The command-line user has no IAM access, so the role's policies are unconfirmed. Whether the documented stage throttle is one
  pool for all routes or a limit per route is not confirmed by AWS's documentation either; the function's concurrency is shared by every route.

## Production release order (nothing is authorized; each step needs its own approval)

| Step | Action | Needs | Passes when | Undo |
|---|---|---|---|---|
| P0 | Git: both pull requests, CI, review ([git plan](f37-git-release-plan.md)) | Git approval | CI green on the merged head | revert on `develop` |
| P1 | IAM verification, read only | an account administrator | every row below is `allowed` | nothing changes |
| P2 | Stage A: API code, then the route, with its rate limit ([checklist](f37-stage-a-checklist.md), steps 0 to 7 and 5a) | Production API approval | gates A, B and C | checklist "Rollback" |
| P3 | Real-data acceptance, part 1 (uploads) | approval to read the real API | R1 to R7 below | delete the route |
| P4 | Stage B: writers B0 to B3 | Production function approval, after P1 | the Stage B gates | the Stage B rollback targets |
| P5 | Backfill ([plan](f37-backfill-plan.md)); optional, only after P4 | data write and YouTube quota approval | each step's pass column | `rollback_video_actual_start.py` |
| P6 | Real-data acceptance, part 2 (livestreams) | at least one daily pipeline after P4 or P5 | R1 to R9 | as P4 / P5 |
| P7 | Production frontend with `VITE_ON_THIS_DAY_ENABLED=true` | Production Hosting approval | P6 accepted and the parity check below | Hosting rollback, or rebuild without the variable |

The API goes first: a frontend with the switch on against today's API shows an error. P2 and P4 do not depend on each other; P5 depends on P4.

Compatibility checked locally on 2026-11-29: on identical simulated AWS, the saved live API code and the candidate gave identical answers to 80 requests
across the 35 existing routes; on data shaped as today's writers produce it, the candidate lists uploads and reports livestreams as undated. Packages checked
locally on 2026-11-30: rebuilding the API candidate from the saved live package gives `WlnxCvmM...` again, and the five writer candidates still carry the
current code (the two merged files change the live file by exactly F37's change).

## P1: IAM verification

The command-line user cannot read IAM, so no permission is confirmed. All six functions use `yobi-analytics-lambda-role`.

| Used by | Action | Resource | Declared in `terraform/manual-iam` | Evidence from live behaviour |
|---|---|---|---|---|
| API (Stage A) | `s3:GetObject` | history bucket, `video-ranking/*` | yes (`policy-lambda-history-access.json`) | `/videos/recent` reads the same objects |
| API (Stage A) | `dynamodb:Query` | `YobiTopicCatalog` | yes (`policy-lambda-topic-catalog-access.json`) | `/topics` reads it |
| history worker (B2) | `dynamodb:GetItem`, `dynamodb:PutItem` | `YobiVideoMaster` | yes | the new conditional `PutItem` has never run live |
| lifecycle (B3) | `dynamodb:UpdateItem` | `YobiVideoMaster` | not found | the live function already updates items |
| existing writers | `dynamodb:BatchWriteItem` | `YobiVideoMaster` | not found | existing behaviour |

An account administrator runs these (read only):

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

Also read the policies themselves, to see whether anything grants more than expected (the role can write, so the route is read-only only because of its code):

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
| The app | | at most one On this day request per 300 ms per visitor; a 429 is retried twice, then the view says the service is busy |
| Cache | none | none: each request reads the ranking object (and the catalog for a topic filter) |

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
keeping the previous release's assets. **Not verified:** that `develop` contains everything the live site serves today. First compare a `develop` build
without the switch against live Production; any unexplained difference stops the release.

## Before any stage: offline test isolation (fixed 2026-11-26; part of the F37 branch)

Local tests could reach real services. `scripts/testing/offline_guard.py` (Python tests, their child processes and the browser fixture server) and
`frontend/dashboard/e2e/helpers/offline.mjs` (browser, dev server, test runner, unit tests) now refuse everything outside the machine; self tests:
`tests/test_offline_guard.py`, `e2e/guard/offline.spec.ts`, `src/test/offlineGuard.test.ts`. A simulated outside world lies under the guard in test
sessions (`outside_simulation.py`, `offlineSimulation.cjs`), so testing the guard switched off sends nothing
([incident record](incidents/2026-11-26-test-guard-git-push.md)). Until these files are merged, a checkout without them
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

Candidates are the live packages with only the listed files replaced. `video_ranking.py` (reducer) and `youtube_client.py` (history worker) are three-way merges onto
older live files; the history worker's `dynamodb_store.py` takes the branch file because the live one only lacks a function `develop` added later.

| Order | Function | Candidate | Files replaced | Behaviour | Rollback target |
|---|---|---|---|---|---|
| B0-1 | collector | `collector-b0` | video_master, tracking_manifest | none; stored starts survive discovery | live package **only until B2** |
| B0-2 | history-worker | `history-worker-b0` | video_master, tracking_manifest | none; stored starts survive the daily run | live package **only until B2** |
| B1 | ranking-reducer | `ranking-reducer-full` | video_master, tracking_manifest, ranking_reducer, video_ranking, video_ranking_result | ranking rows include a start when one exists | live package (safe: reads only) |
| B2 | history-worker | `history-worker-full` | + history_worker, history_worker_handler, youtube_client, dynamodb_store | **starts begin to be stored** | **history-worker-b0, never the live package** |
| B3 | livestream-lifecycle | `livestream-lifecycle-full` | video_master, tracking_manifest, dynamodb_store, livestream_lifecycle | completion also stores the start | live package (safe: targeted updates only) |

Not deployed: api, notification-dispatcher, emergency-stop, schedules, environment variables, backfill. No new YouTube or Holodex request. Normal observations add
`actualStartAt` to existing records gradually (most within the 15-day rotation).

Preconditions: `dynamodb:PutItem` on `YobiVideoMaster` confirmed for `yobi-analytics-lambda-role`; each live hash re-read and equal to the table above (otherwise
rebuild the candidate); a version published for each function before its update; the zips uploaded to the artifacts bucket under a new rollback prefix.

Windows: history-worker and ranking-reducer outside 17:30-18:30 JST; collector between discovery windows; lifecycle any time, then watch two 5-minute cycles.
One function per window.

Candidate CodeSha256 (check the file before upload and the function after update):

| Candidate | CodeSha256 |
|---|---|
| collector-b0 | `9QHW/Mav/lry2DPExEooaulbXMuSVZU77JGftuleeWQ=` |
| history-worker-b0 | `tFBTod1n0MHxgpvmlexK4+ledBykdwMCNy1lBQFf6Yg=` |
| ranking-reducer-full | `/asuDyv+fdGO5sp522VF0kiZc+38miKZrUXl4pnzB5o=` |
| history-worker-full | `FyjCQ/UvNOLjOZbUAX/lbTtbApXy+AHVxyRG/BPEZak=` |
| livestream-lifecycle-full | `i2WX8ZchVsUQG0YJR5K+iR3JgeW1NYm2sJKXiUzjkD8=` |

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
2. Restore code only: `aws lambda update-function-code --function-name <name> --s3-bucket <bucket> --s3-key <prefix>/<rollback zip>`, then
   `aws lambda wait function-updated --function-name <name>`.
3. Confirm `CodeSha256` equals the rollback target's hash (live table above, or `history-worker-b0` / `collector-b0` after B2). Nothing else changes in a
   deploy, so environment, role, timeout, memory, concurrency and schedules need no restore. A published version is a record only: without aliases, `$LATEST`
   is restored by uploading the zip again.
4. Repeat the gate for that function.

### Keeping collected starts

- After B2, **never** return history-worker or collector to the current live packages: measured offline on the live code, the history worker erased 58/58 stored
  starts from Video Master and the manifest. A collector discovery erases the starts in every manifest shard it patches (58/58 when every shard received a new
  video; 5/58 in a run of the real entry point that added 4 videos). Their B0 packages erased 0.
- The reducer and the lifecycle never rewrite stored records, so their live packages remain safe rollback targets (measured: 0 erased).
- Do not run a manifest-writing maintenance script (topic, title or classification backfills) from a checkout older than this branch once starts exist.
- Any later patch release must start from the then-current live package.
- Data recovery of last resort: point-in-time recovery of `YobiVideoMaster` (to a new table); versioned history bucket.

## Public access: what protects the route

- Input is validated (month and day, time zone, topic, content type, creator id length); bad input is a 400 and unexpected failures are a plain 500.
- Only `GET` exists. The request path reads one ranking object and, for a topic filter, the topic catalog; tests fail on any other AWS call.
- No sign-in and no cache. The function's concurrency (50) is shared with the whole API, and so is any account limit; the new route has no throttle of
  its own unless step 5a of the checklist sets one. The app starts at most about three On this day requests a second per visitor.
- Writes are prevented by the code path only: the existing role has write permissions.
- Never exercised against a real API Gateway or real data yet.

## Stage C: Test site

All acceptance testing, F37 included, uses the permanent Test site https://oshiyobi-prod-test.web.app (project `oshiyobi`, deployed from
`Documents\oshiyobi-prod-test`). It serves synthetic data. Real data there needs the Stage A route and a change to the Test build so that it may read it:
a separate approval. Production Hosting is never touched by a Test deployment.

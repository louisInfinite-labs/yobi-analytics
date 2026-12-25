# F37 Stage A on the EXISTING API: deployment and rollback checklist

> Historical: this release is done. The statements below that `api_gateway.tf` has no per-route limit and lists the On this day route are out of date.
> Do not run `terraform apply`: see [deployment safety](f37-production-deployment-safety.md#terraform).

> **2026-12-02:** the recommended Stage A is [a separate read-only function](f37-stage-a-readonly-function.md), which leaves this function and its role untouched. This checklist is the
> fallback that replaces the shared function's code and keeps its shared, **not read-only** role (see [the security review](f37-security-review.md)).

Public read route (decided 2026-11-28: every visitor, signed in or not). It replaces the 2026-11-27 sign-in-gated `POST` and the earlier standalone-API plan.
The code is on the F37 branch, not deployed. Nothing here has been run against AWS, and each step needs approval. No new IAM role, policy, Lambda function, API,
authorizer or integration. Run from the repository root in PowerShell 7. Stop at the first unexpected result and use **Rollback**.

> **The route is read-only because of its code, not because of IAM.** It runs with the existing `yobi-analytics-lambda-role`, which can write to DynamoDB and
> S3. The request path only reads the ranking object (`s3:GetObject`) and the topic catalog (`dynamodb:Query`), and
> `tests/api/test_on_this_day_public_access.py` fails on any other AWS call. IAM would not stop a write added to this code later: run that test before every
> API release.

## What changes

| Existing resource | Change |
|---|---|
| Lambda `yobi-analytics-api` | Code only. Two files edited by insertion only (`api/api_handler.py`, `api/read_api.py`), none added; all other 6,072 package entries identical to live. A published version is added as a record |
| HTTP API `yobi-analytics-http-api` | One added route, `GET /creators/{creatorId}/videos/on-this-day`, on the existing integration |
| Artifacts bucket | Two added objects (candidate and rollback copy) |

Unchanged: role, environment, timeout, memory, concurrency, schedules, CORS, the stage's default throttle, the 35 routes, the other six functions, tables,
history bucket, Hosting.

**Why this cannot start data writing:**

| Guard | Detail |
|---|---|
| The package holds no F37 writer code | It is the live API package with `api_handler.py` and `read_api.py` changed by insertion only; the history worker, lifecycle, store and manifest files in it are the live ones. The inserted code reads one stored result |
| Only one function is named | Every changing command below targets `yobi-analytics-api`; `Save-State` records all seven functions and gate C fails if another one changed |
| No Terraform, no other packager | Do **not** run `terraform apply` (its route list already holds this route, among unapplied drift), `scripts/deploy/package_lambda.py` or a fleet deployment: a package built from the repository's `src` contains the writer code |
| Proof before upload | Step 2 stops unless the candidate was built from the pinned live package; its summary must show exactly the two edited files and `added: []` |

The live CORS rule, read 2026-11-26: origins `*`; methods `GET`, `POST`, `PUT`, `DELETE`; headers `content-type`, `x-admin-key`, `x-client-secret` (the same as
`terraform/api_gateway.tf`). A browser's cross-origin `GET` is allowed by it as it stands. If step 0 finds anything different, stop: do not change CORS.

**The route is public as soon as it exists**, whether or not any frontend shows the feature: anyone can call it. It returns the same kind of public video data as
`/videos/recent`, shares the API's concurrency (50) with every route, falls under the stage throttle (10 requests per second, burst 20; whether that is one
pool or a per-route limit is unconfirmed), makes one ranking-object read per call (plus a topic catalog query when a topic filter is used) and returns at most
500 rows.

## Variables

```powershell
$ErrorActionPreference = 'Stop'; $PSNativeCommandUseErrorActionPreference = $true
$env:AWS_DEFAULT_REGION = 'ap-northeast-1'
$Account = aws sts get-caller-identity --query Account --output text
$Fn = 'yobi-analytics-api'; $ApiName = 'yobi-analytics-http-api'; $Route = 'GET /creators/{creatorId}/videos/on-this-day'
$LiveSha = 'pL09eMM8LKAeCR8FQplB6EGBHt9RGX5KV55VK+lNsIA='
if (-not $env:F37_WORK) { throw 'Set $env:F37_WORK to a folder outside the repository.' }
$Work = "$env:F37_WORK\api-release"; New-Item -ItemType Directory -Force $Work, "$Work\rollback" | Out-Null
$Bucket = "yobi-analytics-lambda-artifacts-$Account"; $CandidateKey = 'f37-api/api-f37-candidate.zip'; $RollbackKey = 'rollback-f37-api/api.zip'
function Get-Sha([string]$Path) { [Convert]::ToBase64String([Security.Cryptography.SHA256]::HashData([IO.File]::ReadAllBytes($Path))) }
$Api = aws apigatewayv2 get-apis --query "Items[?Name=='$ApiName'].ApiId | [0]" --output text
$Base = aws apigatewayv2 get-api --api-id $Api --query ApiEndpoint --output text
```

First complete the role check in [the release plan](f37-release-plan.md) (P1).
Permissions the deploying identity needs (not verified): the read calls below, `lambda:UpdateFunctionCode`, `lambda:PublishVersion`, `s3:PutObject` on the
artifacts bucket, `apigateway:POST` and `apigateway:DELETE` on this API's routes; `lambda:InvokeFunction` for the optional direct check. If one is missing, stop
and report it; add no permission.

## Capture (before step 1, after step 6, and 30 minutes later)

Read-only. It never calls `GET /live-streams`, which can write a video classification. It saves environment variable names, never values.

```powershell
function Save-State([string]$Label) {
  $out = "$Work\$Label"; New-Item -ItemType Directory -Force $out | Out-Null
  $functions = 'api','collector','history-worker','ranking-reducer','notification-dispatcher','livestream-lifecycle','emergency-stop' | ForEach-Object { "yobi-analytics-$_" }
  foreach ($name in $functions) {
    aws lambda get-function-configuration --function-name $name --query "{sha:CodeSha256,modified:LastModified,handler:Handler,runtime:Runtime,role:Role,memory:MemorySize,timeout:Timeout,vpc:VpcConfig.VpcId,envKeys:sort(keys(Environment.Variables || ``{}``))}" > "$out\$name.json"
    aws lambda get-function-concurrency --function-name $name > "$out\$name.concurrency.json"
  }
  aws lambda get-policy --function-name $Fn --query Policy --output text > "$out\api.policy.json"
  aws lambda get-account-settings --query AccountLimit > "$out\account.json"
  aws apigatewayv2 get-api --api-id $Api --query "{cors:CorsConfiguration,endpoint:ApiEndpoint}" > "$out\api.json"
  aws apigatewayv2 get-routes --api-id $Api --query "sort_by(Items,&RouteKey)[].[RouteKey,Target,AuthorizationType]" > "$out\routes.json"
  aws apigatewayv2 get-stages --api-id $Api --query "Items[].[StageName,AutoDeploy,DefaultRouteSettings,RouteSettings]" > "$out\stages.json"
  aws apigatewayv2 get-integrations --api-id $Api --query "Items[].[IntegrationId,IntegrationUri]" > "$out\integrations.json"
  aws apigatewayv2 get-authorizers --api-id $Api > "$out\authorizers.json"
  aws scheduler list-schedules --name-prefix yobi-analytics --query "sort_by(Schedules,&Name)[].[Name,State]" > "$out\schedules.json"
  $since = (Get-Date).ToUniversalTime().AddHours(-24).ToString('s') + 'Z'; $until = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
  foreach ($name in $functions) { foreach ($metric in 'Invocations','Errors','Throttles') {
    aws cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name $metric --dimensions "Name=FunctionName,Value=$name" --start-time $since --end-time $until --period 86400 --statistics Sum --query "Datapoints[0].Sum" > "$out\$name.$metric.txt" } }
  $day = (Get-Date).Month, (Get-Date).Day
  $paths = '/topics', '/about-content', '/milestones', '/creators/aizawa_ema/milestones', '/creators/aizawa_ema/videos/recent?limit=5',
    '/creators/aizawa_ema/videos/ranking?metric=total&limit=5', '/creators/aizawa_ema/oshi-status', '/dashboard/chart-catalog',
    "/creators/aizawa_ema/videos/on-this-day?month=$($day[0])&day=$($day[1])"
  $requests = @($paths | ForEach-Object { "$Base$_" }) + 'https://oshiyobi.web.app/', 'https://oshiyobi.web.app/schedule', 'https://oshiyobi.web.app/about', 'https://oshiyobi.web.app/sw.js'
  $requests | ForEach-Object { $r = Invoke-WebRequest $_ -SkipHttpErrorCheck; $report = if ("$($r.Content)" -match '"reportDate":\s*"([^"]+)"') { $Matches[1] }
    "{0}  {1}  reportDate={2}  {3}" -f $r.StatusCode, ($_ -replace [regex]::Escape($Base), '<api>'), $report, $(if ($_ -like '*oshiyobi.web.app*') { [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes("$($r.Content)"))).Substring(0,16) }) } > "$out\public.txt"
}
Save-State before
```

## 0. Stop conditions (from `before`; any failure is a blocker to report, not something to fix by adding a resource)

| File | Must show |
|---|---|
| `yobi-analytics-api.json` | `sha` equals `$LiveSha`; role `yobi-analytics-lambda-role`; handler `api.api_handler.lambda_handler` or `api_handler.lambda_handler` |
| `api.json` | origins `*`; methods include `GET` |
| `routes.json` | 35 routes, none containing `on-this-day`, no `$default` route |
| `stages.json` | `$default`, auto-deploy on, throttle 10 / 20 |
| `api.policy.json` | an invoke statement for this API whose source ARN ends `/*/*` (it then covers the new route with no new permission) |

```powershell
(Get-Content "$Work\before\yobi-analytics-api.json" -Raw | ConvertFrom-Json).sha -eq $LiveSha                  # True
aws apigatewayv2 get-routes --api-id $Api --query "Items[?contains(RouteKey,'on-this-day')].RouteKey"         # []
```

## 1. Backup

```powershell
$Location = aws lambda get-function --function-name $Fn --query Code.Location --output text     # a signed download link: do not print or share it
Invoke-WebRequest $Location -OutFile "$Work\rollback\api.zip"
(Get-Sha "$Work\rollback\api.zip") -eq $LiveSha                                                # True
aws s3api put-object --bucket $Bucket --key $RollbackKey --body "$Work\rollback\api.zip" --checksum-algorithm SHA256 --query ChecksumSHA256 --output text   # equals $LiveSha
aws lambda publish-version --function-name $Fn --code-sha256 $LiveSha --description "before F37 On this day" --query Version --output text
```

## 2. Build and check the candidate (local)

```powershell
python scripts\deploy\build_f37_api_candidate.py "$Work\rollback\api.zip" "$Work\build"
$CandidateSha = (Get-Content "$Work\build\summary.json" -Raw | ConvertFrom-Json).candidate.sha256
(Get-Sha "$Work\build\api-f37-candidate.zip") -eq $CandidateSha                                # True
```

The builder refuses a base other than `$LiveSha`, any changed line of a live file and any other changed entry; it reports that the certificate bundles are
identical to live. Built locally on 2026-12-01 from the saved 2026-11-26 live package, with the offset-less timestamp fix (review finding F4): candidate
`3obHNcm1UYkcPO8ji36ndPUT5Ab3sasWqGi6csI99EE=`. It replaces every earlier build (`WlnxCvmM...` of 2026-11-29 and the 2026-11-28 one): never upload those. A
rebuild differs if any On this day code changes afterwards, so build from the merged head. Never package the repository's `src` directly: it also changes existing `/videos/recent` responses.

## 3. Upload and update the code (the route does not exist yet)

```powershell
aws s3api put-object --bucket $Bucket --key $CandidateKey --body "$Work\build\api-f37-candidate.zip" --checksum-algorithm SHA256 --query ChecksumSHA256 --output text   # equals $CandidateSha
$Revision = aws lambda get-function-configuration --function-name $Fn --query RevisionId --output text
aws lambda update-function-code --function-name $Fn --s3-bucket $Bucket --s3-key $CandidateKey --revision-id $Revision --query LastUpdateStatus --output text
aws lambda wait function-updated --function-name $Fn
(aws lambda get-function-configuration --function-name $Fn --query CodeSha256 --output text) -eq $CandidateSha   # True
```

## 4. Gate A: existing routes unchanged, new route still unreachable

Run `Save-State code-only`; `public.txt` must equal `before\public.txt`. Watch Errors and the log for 10 minutes; any import error or new 5xx means rollback.
Optional direct check of the new code before the route exists: expect `200`, or `503` (`RANKING_NOT_READY`).

```powershell
'{"routeKey":"GET /creators/{creatorId}/videos/on-this-day","pathParameters":{"creatorId":"aizawa_ema"},"queryStringParameters":{"month":"3","day":"15"}}' | Set-Content "$Work\direct.json"
aws lambda invoke --function-name $Fn --cli-binary-format raw-in-base64-out --payload "file://$Work\direct.json" "$Work\direct.out.json"
(Get-Content "$Work\direct.out.json" -Raw | ConvertFrom-Json).statusCode
```

## 5. Add the route (live immediately: the stage deploys automatically)

```powershell
$Target = aws apigatewayv2 get-routes --api-id $Api --query "Items[?RouteKey=='GET /creators/{creatorId}/videos/ranking'].Target | [0]" --output text
$RouteId = aws apigatewayv2 create-route --api-id $Api --route-key $Route --target $Target --query RouteId --output text
```

## 5a. Recommended: limit the new route (needs your approval with step 5)

Not part of the 2026-11-29 verified state, and never run. It changes one stage setting for one route; the values are a proposal.

```powershell
$Limits = @{ $Route = @{ ThrottlingRateLimit = 5; ThrottlingBurstLimit = 10 } } | ConvertTo-Json -Compress
aws apigatewayv2 update-stage --api-id $Api --stage-name '$default' --route-settings $Limits
```

Undo with `aws apigatewayv2 delete-route-settings --api-id $Api --stage-name '$default' --route-key $Route`. Gate C then also shows this one stage change.

`terraform/api_gateway.tf` declares no route settings on this stage, so a later Terraform apply of the stage would **remove this limit**. Before any such apply,
add the setting to the stage resource; afterwards check it is still there.

## 6. Gate B: the new route

Expected: `200` (or `503` `RANKING_NOT_READY`), then `400`, then `404` for the writing method, then `*`.

```powershell
$Url = "$Base/creators/aizawa_ema/videos/on-this-day?month=$((Get-Date).Month)&day=$((Get-Date).Day)"
(Invoke-WebRequest $Url -SkipHttpErrorCheck).StatusCode
(Invoke-WebRequest "$Base/creators/aizawa_ema/videos/on-this-day?month=13&day=1" -SkipHttpErrorCheck).StatusCode
(Invoke-WebRequest $Url -Method Post -ContentType 'application/json' -Body '{}' -SkipHttpErrorCheck).StatusCode
(Invoke-WebRequest $Url -Headers @{ Origin = 'https://oshiyobi-prod-test.web.app' } -SkipHttpErrorCheck).Headers['Access-Control-Allow-Origin']
```

## 7. Gate C: nothing else changed

`Save-State after`, wait 30 minutes, `Save-State after-30m`:

```powershell
Get-ChildItem "$Work\before" | Where-Object { (Get-FileHash $_.FullName).Hash -ne (Get-FileHash "$Work\after\$($_.Name)").Hash } | ForEach-Object Name
```

Allowed differences: `yobi-analytics-api.json` (`sha`, `modified`), `routes.json` (exactly the one added route), `public.txt` (only the On this day line, 404 to 200 or 503), and the metric files (judge: Errors and
Throttles not above before). Anything else fails the gate.

| Feature | Evidence that must hold |
|---|---|
| LIVE Status | `livestream-lifecycle` hash unchanged; its schedules enabled; no new `api` errors; you view `/` in your own browser |
| Schedule | `GET /live-streams` route and target unchanged; you view `/schedule` |
| Video | `videos/recent` `200` with a `reportDate` not older than before; `collector` and `history-worker` hashes unchanged |
| Ranking | `videos/ranking` `200`; `ranking-reducer` hash unchanged; after the next 18:00 JST run the report date advances |
| Notifications | `notification-dispatcher` hash unchanged; dispatch schedules enabled; no new errors; turn a reminder off and on in your own app. No test push is sent |

## Rollback

First remove the route (F37 is then unreachable and the path answers 404 again). **Never set this function's concurrency to 0: that stops the whole API.**
If step 5a ran, its route setting is removed first; a failure there is reported and does not stop the route removal.

```powershell
try { aws apigatewayv2 delete-route-settings --api-id $Api --stage-name '$default' --route-key $Route } catch { "no route setting removed: $_" }
$RouteId = aws apigatewayv2 get-routes --api-id $Api --query "Items[?RouteKey=='$Route'].RouteId | [0]" --output text
aws apigatewayv2 delete-route --api-id $Api --route-id $RouteId
```

Then restore the code:

```powershell
aws lambda update-function-code --function-name $Fn --s3-bucket $Bucket --s3-key $RollbackKey --query LastUpdateStatus --output text
aws lambda wait function-updated --function-name $Fn
(aws lambda get-function-configuration --function-name $Fn --query CodeSha256 --output text) -eq $LiveSha   # True
```

`Save-State rolled-back` and compare with `before`: `stages.json` and `routes.json` must be identical (if `stages.json` still shows the route setting,
report it). Environment and role are never changed, so there is nothing else to restore. The two uploaded objects remain. If the artifacts bucket upload is
unavailable, the downloaded zip is too large for a direct upload: keep the S3 copy until the release is accepted.

Rehearsed on 2026-11-30 against a fake `aws` and fake web requests (nothing was sent): the commands of steps 0 to 7 and the rollback ran in order, only the
API function, the two artifact objects, the one route and its stage setting were changed, and the final code hash equalled the live one. The AWS CLI accepted
the arguments of the changing commands against a closed local port. **Real AWS behaviour has never been exercised.**

## After a successful release

- Terraform: `terraform/api_gateway.tf` already lists the `GET` route; import the created route into state yourself. Do not run an untargeted
  `terraform apply`.
- Every later API release must start from the then-live package. A build from `develop` before F37 is merged would drop the route's code (it then answers 404).

## Frontend

The On this day view is hidden unless a build sets `VITE_ON_THIS_DAY_ENABLED=true`. Ordinary builds, Production included, leave it unset. Turning it off again
is a Hosting rollback or a rebuild without the variable; the API route can stay or be removed independently.

The permanent Test site (https://oshiyobi-prod-test.web.app) serves synthetic data and calls no real API. Showing real data there needs this route deployed and
a change to the Test build so that it may read it: a separate approval.

## Re-read on 2026-11-29

Step 0's conditions all held again, the live hash included (see [the release plan](f37-release-plan.md)). IAM permissions were not verified.

## Verified read-only on 2026-11-27 (repeat before deploying)

Step 0's conditions all held, the live package `$LiveSha` included, and so did the backup prerequisites. Detailed readings are kept outside this public
repository. Not verified: the deploying identity's write permissions.

## Limits that remain

- The existing role can write; **IAM does not make this route read-only**. Only the code does (see the box at the top).
- No per-route throttle or cache: heavy use of this route consumes the whole API's shared capacity.
- Until the writer functions are updated (separate approval), livestreams appear only as undated.
- The unused files of the replaced sign-in and standalone-API designs were removed from the tree on 2026-11-30.

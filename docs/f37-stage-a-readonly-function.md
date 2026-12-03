# F37 Stage A on a SEPARATE read-only function: deployment and rollback plan (proposal, 2026-12-02)

Recommended alternative to [the Stage A checklist](f37-stage-a-checklist.md), which updates the **existing** API function and keeps its shared role. Nothing here has been run
against AWS. Every step needs approval. Run from the repository root in PowerShell 7. Stop at the first unexpected result. Before the route exists, use **Pre-route cleanup**;
once it exists, use **Rollback**. Both need their own approval.

## Why a separate function

The shared role `yobi-analytics-lambda-role` is not read-only: the owner's policy inspection (2026-12-02, see [the security review](f37-security-review.md)) found write
permissions on the history bucket and on DynamoDB, and the repository's templates add a read of the four runtime secrets (including the admin key and the push private
key). The public On this day route is read-only only because of its code. This plan gives the route its own function, role and concurrency:

| | Shared function (checklist) | Separate function (this plan) |
|---|---|---|
| What can a defect in the route reach? | everything the shared role can write and read, secrets included | the ranking objects (read) and the topic catalog (query) only |
| Live API function changed? | yes: its code is replaced | **no**: not touched, same hash, same configuration |
| Capacity | shares the 50 reserved executions of every route | its own 20; the other routes keep their 50 |
| New resources | none | one function, one role (by an administrator), one integration, one permission |
| Rollback | restore the old code, remove the route | remove the route, the integration, the function |
| Needs an administrator | no (for this step) | **yes**, once (step 0) |

**What this does not change, and what it does:** the existing function, its role, its policies and the 35 routes are not touched. It does add a live public route at once, one
role, and a reservation of 20 executions that comes out of the account's unreserved pool (the other functions without a reservation share what remains: today far more than the
100 Lambda keeps free).

The least-privilege policy is `terraform/manual-iam/policy-api-public-read.json`: `s3:GetObject` on `video-ranking/*`, `s3:ListBucket` on the history bucket,
`dynamodb:Query` on `YobiTopicCatalog`, and writes to its own log group. These are exactly the calls the route makes (the route needs no environment variable at all).
`tests/f37_validation/test_readonly_role_on_moto.py` shows on emulated AWS that the route works with those permissions alone, that every call it makes is allowed by an independent
evaluator of the policy text, and that every write, other prefix, other table and the secret store are refused (enforced IAM for S3; the evaluator for DynamoDB ARNs).

**What the local tests do not prove:**
- **Real IAM evaluation** (organization controls, boundaries, conditions), the real API Gateway and real latency. The first real call is the proof.
- **`s3:ListBucket`.** No behaviour test can show it: the emulator does not distinguish "not found" from "denied". It has no prefix condition on purpose: S3 answers "not found"
  for a missing key only if the caller may list the bucket, and a condition on `s3:prefix` is not met by a `GetObject`, which would turn "not ready" into "denied". This is the
  expected S3 behaviour, not something observed here. The cost: the role can list key names bucket-wide (contents stay limited to `video-ranking/*`).
- **`dynamodb:Query` on the catalog.** A denied query is invisible: the code logs a warning and uses a smaller built-in topic list, so the route still answers 200 and only a topic
  that exists in the catalog alone fails. Only a request with a `topic` parameter (even `topic=all`) reads the catalog; Gate A and B below include one and check the log.

## Step 0: administrator, once (the only blocker; nothing else here needs one)

The CLI user has no IAM write access (and cannot read role policies). An administrator, with the account id filled into the policy file:

1. `aws iam create-role --role-name yobi-analytics-api-public-read-role --assume-role-policy-document file://terraform/manual-iam/trust-api-public-read.json`
2. `aws iam put-role-policy --role-name yobi-analytics-api-public-read-role --policy-name YobiApiPublicRead --policy-document file://<policy-api-public-read.json with <ACCOUNT_ID> replaced>`
3. Add that role's ARN to the deploying user's `iam:PassRole` statement (as `policy-yobi-cli-passrole.json` does for the existing roles).
4. Confirm the deploying user may `lambda:CreateFunction`, `lambda:AddPermission`, `lambda:PutFunctionConcurrency`, `lambda:GetFunction*`, `lambda:InvokeFunction` (optional check),
   `s3:PutObject` on the artifacts bucket, and `apigateway:POST` / `DELETE` / `PATCH` on this API, and `logs:FilterLogEvents` (optional, for the log check). A missing one is reported, not added.
5. Return the output of `aws iam get-role`, `list-role-policies`, `get-role-policy` and `list-attached-role-policies` for the new role, so the attached text can be compared with the
   repository file (the CLI user cannot read it, and a missing or mistyped account id would otherwise show only as a failed first call). **No managed policy may be attached**
   (`list-attached-role-policies` must be empty), and `get-role` must show no permissions boundary the administrator does not intend.

No existing policy is changed or removed. The shared role keeps every permission current features depend on. A newly created role may need a few seconds before Lambda can use it;
if `create-function` says the role cannot be assumed, wait and repeat the same command.

## Variables

```powershell
$ErrorActionPreference = 'Stop'; $PSNativeCommandUseErrorActionPreference = $true
$env:AWS_DEFAULT_REGION = 'ap-northeast-1'
$Account = aws sts get-caller-identity --query Account --output text
$Fn = 'yobi-analytics-api'; $New = 'yobi-analytics-api-public-read'; $ApiName = 'yobi-analytics-http-api'; $Route = 'GET /creators/{creatorId}/videos/on-this-day'
$RoleArn = "arn:aws:iam::${Account}:role/yobi-analytics-api-public-read-role"
$LiveSha = 'pL09eMM8LKAeCR8FQplB6EGBHt9RGX5KV55VK+lNsIA='
if (-not $env:F37_WORK) { throw 'Set $env:F37_WORK to a folder outside the repository.' }
$Work = "$env:F37_WORK\api-readonly"; New-Item -ItemType Directory -Force $Work | Out-Null
$Bucket = "yobi-analytics-lambda-artifacts-$Account"; $CandidateKey = 'f37-api/api-f37-candidate.zip'
function Get-Sha([string]$Path) { [Convert]::ToBase64String([Security.Cryptography.SHA256]::HashData([IO.File]::ReadAllBytes($Path))) }
$Api = aws apigatewayv2 get-apis --query "Items[?Name=='$ApiName'].ApiId | [0]" --output text
$Base = aws apigatewayv2 get-api --api-id $Api --query ApiEndpoint --output text
```

## 1. Capture `before` and Gate 0 (read only)

After the Variables block above, run **only** the "Capture" code block of the [checklist](f37-stage-a-checklist.md) (not its Variables block, which would overwrite `$Work` and
`$CandidateKey`): it defines `Save-State` and takes `before` (the seven existing functions, routes, stage, CORS, account limits, schedules and public answers). Then define the
capture of the new function, used after it exists:

```powershell
function Save-New([string]$Label) {
  $out = "$Work\$Label"; New-Item -ItemType Directory -Force $out | Out-Null
  aws lambda get-function-configuration --function-name $New --query "{sha:CodeSha256,modified:LastModified,role:Role,memory:MemorySize,timeout:Timeout,envKeys:sort(keys(Environment.Variables || ``{}``))}" > "$out\new-function.json"
  aws lambda get-function-concurrency --function-name $New > "$out\new-function.concurrency.json"
  try { aws lambda get-policy --function-name $New --query Policy --output text > "$out\new-function.policy.json" } catch { 'no resource policy yet' | Set-Content "$out\new-function.policy.json" }   # none exists until step 4
  $since = (Get-Date).ToUniversalTime().AddHours(-24).ToString('s') + 'Z'; $until = (Get-Date).ToUniversalTime().ToString('s') + 'Z'
  foreach ($metric in 'Invocations','Errors','Throttles') {
    aws cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name $metric --dimensions "Name=FunctionName,Value=$New" --start-time $since --end-time $until --period 86400 --statistics Sum --query "Datapoints[0].Sum" > "$out\new-function.$metric.txt" }
}
```

`before` must show:

| Item | Must be |
|---|---|
| `yobi-analytics-api` hash, role, concurrency | `$LiveSha`, `yobi-analytics-lambda-role`, 50 |
| the other six function hashes | as in [the release plan](f37-release-plan.md) |
| `YOBI_ACTUAL_START_WRITES` among any function's environment **names** | absent everywhere (the writer switch is off) |
| function `yobi-analytics-api-public-read` | does not exist |
| routes | 35, none containing `on-this-day`; all authorization `NONE`; stage `$default` throttle 10 / 20 and **no route settings at all** (`update-stage --route-settings` is assumed to replace the whole map: with settings present, merge them instead) |
| `account.json`, `UnreservedConcurrentExecutions` | at least 120 (the reservation of 20 must leave at least 100 free; read 2026-12-02: 949) |
| role `yobi-analytics-api-public-read-role` | the administrator's output (step 0.5) shows trust only `lambda.amazonaws.com` and exactly the repository policy with the account id filled in |
| objects under `f37-api/` in the artifacts bucket | none |

## 2. Build the candidate (local) and upload

**This candidate comes from an unmerged branch.** Pull request #176 is a Draft and is **not merged**: the package is built from `feat/f37_actual_start_on_this_day`, not from a
merged release. **Uploading or deploying it needs the owner's explicit approval to use an artifact built from that unmerged branch**; approval of a later step does not imply it,
and it does not merge the pull request. Without that approval, stop here. (The alternative, merging first and building from the merged head, needs its own merge authorization
and a new comparison of the hash.)

Provenance, checked read only on 2026-12-03 against the package built on 2026-12-02 (nothing was rebuilt or uploaded for the check):

| Item | Value |
|---|---|
| Candidate | `3obHNcm1UYkcPO8ji36ndPUT5Ab3sasWqGi6csI99EE=`, 77,230,106 bytes, 6,074 entries |
| Base | the live package `pL09eMM8LKAeCR8FQplB6EGBHt9RGX5KV55VK+lNsIA=`; only `api/api_handler.py` and `api/read_api.py` edited by insertion, `added: []`, 6,072 entries unchanged (build summary) |
| Source commit | built from `fc897a2`. The build summary records no commit, so this was confirmed by content: the packaged handler equals `src/api/api_handler.py`, and the inserted read block is the one in `src/api/read_api.py`, at both `fc897a2` and `3b25c98` |
| Later commits | `src/` and `scripts/deploy/` are identical at `fc897a2` and `3b25c98`. If either changes afterwards, this record no longer applies: stop and compare again |

The builder refuses any other base. A rebuild must give the same hash; the block below stops if it does not.

```powershell
python scripts\deploy\build_f37_api_candidate.py "<saved live api.zip>" "$Work\build"
$CandidateSha = (Get-Content "$Work\build\summary.json" -Raw | ConvertFrom-Json).candidate.sha256
$ExpectedSha = '3obHNcm1UYkcPO8ji36ndPUT5Ab3sasWqGi6csI99EE='
if ($CandidateSha -cne $ExpectedSha -or (Get-Sha "$Work\build\api-f37-candidate.zip") -cne $ExpectedSha) { throw "Stop: the built package is not the recorded candidate." }
aws s3api put-object --bucket $Bucket --key $CandidateKey --body "$Work\build\api-f37-candidate.zip" --checksum-algorithm SHA256 --query ChecksumSHA256 --output text   # equals $CandidateSha
```

## 3. Create the function (not reachable from the API yet)

```powershell
aws lambda create-function --function-name $New --runtime python3.12 --handler api.api_handler.lambda_handler --role $RoleArn --timeout 25 --memory-size 1024 `
  --code "S3Bucket=$Bucket,S3Key=$CandidateKey" --query State --output text
aws lambda wait function-active-v2 --function-name $New
aws lambda put-function-concurrency --function-name $New --reserved-concurrent-executions 20
Save-New 'function-created'
Get-Content "$Work\function-created\new-function.json"
```

Gate A pass: `sha` equals `$CandidateSha`; role is the new role; it has **no environment variable at all** (no secret locator, no bucket override, no switch); the concurrency file says 20;
the existing function's configuration and hash are byte-identical to `before`. Direct check of the new code (this function only). **Run it before the 18:00 JST daily run**: then today's
ranking object is missing and the first lookback day exercises `s3:ListBucket` (expected `200` from an earlier day, never `500`). The second request reads the topic catalog:

```powershell
'{"routeKey":"GET /creators/{creatorId}/videos/on-this-day","pathParameters":{"creatorId":"aizawa_ema"},"queryStringParameters":{"month":"3","day":"15"}}' | Set-Content "$Work\direct.json"
'{"routeKey":"GET /creators/{creatorId}/videos/on-this-day","pathParameters":{"creatorId":"aizawa_ema"},"queryStringParameters":{"month":"3","day":"15","topic":"chatting"}}' | Set-Content "$Work\direct-topic.json"
foreach ($name in 'direct', 'direct-topic') {
  aws lambda invoke --function-name $New --cli-binary-format raw-in-base64-out --payload "file://$Work\$name.json" "$Work\$name.out.json"
  (Get-Content "$Work\$name.out.json" -Raw | ConvertFrom-Json).statusCode
}
```

Expected `200` for both (or `503` `RANKING_NOT_READY` if no result exists yet). **Stop** on `500` (no route exists yet, so this is **Pre-route cleanup**): read the new function's log for `AccessDenied` (a permission of the new policy is
missing or not in effect; the existing API is unaffected) and report it; add nothing. Also search the log for the text `topic catalog could not be read`
(`aws logs filter-log-events --log-group-name /aws/lambda/yobi-analytics-api-public-read --filter-pattern '"topic catalog could not be read"'`, or the console): any hit means
`dynamodb:Query` is not in effect although the answer was 200.

## 4. Connect the route (live at once: the stage deploys automatically)

```powershell
aws lambda add-permission --function-name $New --statement-id apigateway-invoke-on-this-day --action lambda:InvokeFunction --principal apigateway.amazonaws.com `
  --source-arn "arn:aws:execute-api:ap-northeast-1:${Account}:${Api}/*/GET/creators/*/videos/on-this-day"
$Integration = aws apigatewayv2 create-integration --api-id $Api --integration-type AWS_PROXY --integration-uri "arn:aws:lambda:ap-northeast-1:${Account}:function:$New" --payload-format-version 2.0 --query IntegrationId --output text
$RouteId = aws apigatewayv2 create-route --api-id $Api --route-key $Route --target "integrations/$Integration" --query RouteId --output text
```

The permission names the one route, not `/*/*`. If the first request returns `500` and the new function's log shows no invocation, the permission's source pattern is the
first suspect (it was never exercised on real AWS): report it; the route is removed by Rollback.

If `add-permission`, `create-integration` or `create-route` fails, stop. If the route does not exist, a permission or an integration may be left behind: see **Pre-route cleanup**.
If it does exist, use **Rollback**.

Recommended with the route (needs approval): a route limit well below what the function can serve. **Assumption, not measured:** at 1 to 2 seconds per request (the existing API's
hourly average was about 0.6 s, a cold start of this large package takes longer) 20 concurrent executions serve roughly 10 to 20 requests per second. A limit of 5 per second, burst 10,
should make the **stage** answer 429 (which the app retries and explains) before the function's concurrency is exhausted (which API Gateway probably reports as a 5xx the app cannot
retry; unverified for HTTP APIs). The limit is global: one heavy client can use it up for every visitor.

```powershell
$Limits = @{ $Route = @{ ThrottlingRateLimit = 5; ThrottlingBurstLimit = 10 } } | ConvertTo-Json -Compress
aws apigatewayv2 update-stage --api-id $Api --stage-name '$default' --route-settings $Limits
```

## 5. Gate B: the route

| Request | Expected |
|---|---|
| `GET …/creators/aizawa_ema/videos/on-this-day?month=<M>&day=<D>` | `200` (or `503` `RANKING_NOT_READY`); body has `years`, `coverage`, `total`; all livestreams undated until the writers are updated |
| the same with `&topic=chatting` | `200`, and no `topic catalog could not be read` in the new function's log |
| the same with `month=13` | `400` |
| `POST` to the same path | `404` |
| a request with an `Origin` header | `Access-Control-Allow-Origin: *` |
| CloudWatch `Invocations` of `$New` (`Save-New 'gate-b'`) | rises by the number of requests; `Errors` 0; `Throttles` 0 (the shared function's own count cannot show this: it serves live traffic) |

## 6. Gate C: nothing else changed (`Save-State after` and `Save-New 'after'`, and again after 30 minutes)

Allowed differences from `before`: `routes.json` (exactly the one added route), `integrations.json` (exactly one added integration), `stages.json` (only the route limit, if added),
`account.json` (`UnreservedConcurrentExecutions` lower by exactly 20), the public-answer line of the new route (404 to 200 or 503), and the new function's own files. **The shared
function's hash and `LastModified` must not change.** The other six hashes, schedules, CORS and the 35 existing routes are identical. Errors and Throttles of every existing function
are not above `before`. After the next 18:00 JST run the `reportDate` of `/videos/recent` advances.

## Pre-route cleanup (a failure before the route exists)

Only for a failure in step 3 or step 4 while the route was never created (a failed Gate A, or step 4 stopping part way). Once the route exists, including a failed Gate B, use
**Rollback** instead. **Running this needs the owner's separate authorization**; a stopped release does not authorize it.

| Failed after | What may exist |
|---|---|
| step 2 | the uploaded object only: nothing to clean up, it remains |
| step 3 | the new function, with 20 reserved executions or none; its log group, if it was invoked |
| step 4, part way | the above, plus the invoke permission `apigateway-invoke-on-this-day` and possibly one integration whose target is the new function. Never a route or a route setting |

Run the Variables block first. Every check comes before the first deletion, and any unexpected result stops with nothing deleted: another function identity (name, role,
handler, code hash, environment) or reservation; a changed shared function; the route existing; a route not on the shared integration; a missing, extra or unexpected
integration; a stage setting for the route; a resource policy with anything but the one expected statement, or one that cannot be read. Only `$New`, and an integration whose
target is exactly `$New`, are ever changed.

```powershell
function Stop-Cleanup([string]$Why) { throw "Stop: $Why Nothing was deleted; report it." }
if (-not $Account -or -not $Api -or $Api -eq 'None') { Stop-Cleanup 'the Variables block has not been run.' }
$ExpectedSha = '3obHNcm1UYkcPO8ji36ndPUT5Ab3sasWqGi6csI99EE='
$NewArn = "arn:aws:lambda:ap-northeast-1:${Account}:function:$New"; $SharedArn = "arn:aws:lambda:ap-northeast-1:${Account}:function:$Fn"
# The exact dedicated function (a missing function stops here too).
$F = aws lambda get-function-configuration --function-name $New --output json | ConvertFrom-Json
if ($F.FunctionArn -cne $NewArn -or $F.Role -cne $RoleArn -or $F.Handler -cne 'api.api_handler.lambda_handler' -or $F.CodeSha256 -cne $ExpectedSha -or $F.Environment.Variables) { Stop-Cleanup 'the function is not the one step 3 creates.' }
$Reserved = (aws lambda get-function-concurrency --function-name $New --output json | ConvertFrom-Json).ReservedConcurrentExecutions
if ($null -ne $Reserved -and $Reserved -notin 0, 20) { Stop-Cleanup "unexpected reserved concurrency $Reserved." }
if ((aws lambda get-function-configuration --function-name $Fn --query CodeSha256 --output text) -cne $LiveSha) { Stop-Cleanup 'the shared function differs from its baseline.' }
# No route (complete JSON, all pages), the shared integration intact, at most one integration of the new function, no route setting.
$Routes = @((aws apigatewayv2 get-routes --api-id $Api --output json | ConvertFrom-Json).Items)
$Integrations = @((aws apigatewayv2 get-integrations --api-id $Api --output json | ConvertFrom-Json).Items)
$SharedInt = @($Integrations | Where-Object { $_.IntegrationUri -ceq $SharedArn }); $Mine = @($Integrations | Where-Object { "$($_.IntegrationUri)" -like "*$New*" })
if (-not $Routes.Count -or @($Routes | Where-Object { $_.RouteKey -ceq $Route }).Count) { Stop-Cleanup 'the route exists (use Rollback), or no route was listed.' }
if ($SharedInt.Count -ne 1 -or $Mine.Count -gt 1 -or $Integrations.Count -ne 1 + $Mine.Count -or @($Mine | Where-Object { $_.IntegrationUri -cne $NewArn }).Count) { Stop-Cleanup 'the integrations are not the expected ones.' }
if (@($Routes | Where-Object { $_.Target -cne "integrations/$($SharedInt[0].IntegrationId)" }).Count) { Stop-Cleanup 'a route does not point at the shared integration.' }
$Stage = aws apigatewayv2 get-stage --api-id $Api --stage-name '$default' --output json | ConvertFrom-Json
if ($Stage.RouteSettings.PSObject.Properties.Name -ccontains $Route) { Stop-Cleanup 'the stage already has a setting for the route.' }
# The new function's resource policy: none, or exactly the one statement of step 4.
$Raw = & { $PSNativeCommandUseErrorActionPreference = $false; aws lambda get-policy --function-name $New --query Policy --output text 2>&1 }
$Statements = @()
if ($LASTEXITCODE -eq 0) { $Statements = @(("$Raw" | ConvertFrom-Json).Statement) } elseif ("$Raw" -notmatch 'ResourceNotFoundException') { Stop-Cleanup 'the resource policy could not be read.' }
$SourceArn = "arn:aws:execute-api:ap-northeast-1:${Account}:${Api}/*/GET/creators/*/videos/on-this-day"
if ($Statements.Count -gt 1 -or @($Statements | Where-Object { $_.Sid -cne 'apigateway-invoke-on-this-day' -or $_.Effect -cne 'Allow' -or $_.Principal.Service -cne 'apigateway.amazonaws.com' -or $_.Action -cne 'lambda:InvokeFunction' -or $_.Resource -cne $NewArn -or $_.Condition.ArnLike.'AWS:SourceArn' -cne $SourceArn }).Count) { Stop-Cleanup 'the resource policy holds something unexpected.' }
# All checks passed. Delete in this order; a failing command stops the block.
if ($Mine.Count) { aws apigatewayv2 delete-integration --api-id $Api --integration-id $Mine[0].IntegrationId }
if ($Statements.Count) { aws lambda remove-permission --function-name $New --statement-id apigateway-invoke-on-this-day }
aws lambda delete-function --function-name $New
```

**Reserved concurrency.** Deleting the function returns its 20 executions to the account's unreserved pool. Until then they stay reserved even though nothing can reach the
function through the API. If deletion is not permitted, `aws lambda put-function-concurrency --function-name $New --reserved-concurrent-executions 0` on **this** function
(never on `yobi-analytics-api`) releases the reservation and blocks every invocation; it needs the same authorization.

Afterwards run `Save-State after-cleanup` (in a new session define it from the checklist's Capture block **without** its last line, `Save-State before`, which would overwrite the
baseline) and compare with `before`: the shared function, the 35 routes, the one integration, the stage and `UnreservedConcurrentExecutions` must be as they were.
The role, the uploaded object and any log group remain. If the block stops after a deletion, or is run again after one, continuing needs a separately reviewed manual
step based on the resources that actually remain; nothing here authorizes it.

## Rollback (order matters)

In a new session first run the Variables block again (the commands need `$Api`, `$New` and `$Route`).

Before deleting anything the block checks the route: it stops if no route, more than one route or a route with an unexpected target matches. Running it again after the route
was deleted therefore does **not** resume the rollback. Recovering from a partial rollback needs a manual continuation that is reviewed separately, based on the AWS resources that
actually remain. Continuing the deletions by hand is not automatically safe, and this plan does not authorize it.

```powershell
# Look the route up first (read only; nothing is deleted until these checks pass). Use the complete JSON and filter here: the API has 35 routes in two pages, and
# `--query` with `--output text` runs once per page ("None" for a page without the route), which would give an invalid or multiple route id.
$Matching = @((aws apigatewayv2 get-routes --api-id $Api --output json | ConvertFrom-Json).Items | Where-Object { $_.RouteKey -ceq $Route })
$RouteId = $null
if ($Matching.Count -gt 1) { throw "Stop: $($Matching.Count) routes have the key '$Route'. Nothing was deleted; report it." }
elseif ($Matching.Count -eq 1) {
  $RouteId = "$($Matching[0].RouteId)"; $TargetId = "$($Matching[0].Target)" -replace '^integrations/', ''
  $TargetUri = aws apigatewayv2 get-integration --api-id $Api --integration-id $TargetId --query IntegrationUri --output text
  if (-not $RouteId -or "$TargetUri" -notlike "*:function:$New") { throw "Stop: the route's target is '$TargetUri', not the new function. Nothing was deleted; report it." }
} else { throw "Stop: no route has the key '$Route'. Nothing was deleted. Report it; any continuation needs a separate review of the AWS resources that actually remain." }
try { aws apigatewayv2 delete-route-settings --api-id $Api --stage-name '$default' --route-key $Route } catch { "no route setting removed: $_" }
if ($RouteId) { aws apigatewayv2 delete-route --api-id $Api --route-id $RouteId }       # the path answers 404 again
# Only an integration whose target is the NEW function is deleted, found by its target, never by a remembered id (the shared integration points at yobi-analytics-api).
$Found = aws apigatewayv2 get-integrations --api-id $Api --query "Items[?IntegrationUri && ends_with(IntegrationUri,':function:$New')].IntegrationId" --output text
foreach ($Id in ($Found -split '\s+' | Where-Object { $_ })) { aws apigatewayv2 delete-integration --api-id $Api --integration-id $Id }
try { aws lambda remove-permission --function-name $New --statement-id apigateway-invoke-on-this-day } catch { "no permission removed: $_" }
try { aws lambda delete-function --function-name $New } catch { "function not deleted: $_" }
```

If deleting the function is not permitted, `aws lambda put-function-concurrency --function-name $New --reserved-concurrent-executions 0` on **this** function stops it (never on
`yobi-analytics-api`). The shared function was never changed, so there is nothing to restore there. The role, the uploaded object and the log group remain; the administrator may remove
the role. After rollback `Save-State` must equal `before` apart from those leftovers.

## Real API acceptance afterwards (read only)

With the route live and Gate C passed: run the paced, read-only acceptance script for R1 to R6 ([the release plan](f37-release-plan.md), "Real-data acceptance"); R7 is Gate C
repeated after the next daily pipeline; R8 needs the writers updated; R9 is your own devices.

## Terraform, and keeping two functions in step

`terraform/proposals/api_public_read.tf` (a function, an integration, a dedicated route, a one-route invoke permission) is a proposal in a folder Terraform does not read, so the live configuration is
unchanged. If it is ever applied: remove the route's entry from `local.api_routes` in `api_gateway.tf` (otherwise two routes would claim the same key); expect a function with the placeholder
package and a live route pointing at it until code is uploaded (500 meanwhile); import anything already created by the CLI first; and note that a later apply of the stage removes a route limit
set by hand (as the checklist warns). It passed `terraform validate` on a scratch copy; `terraform plan` was not run (it reads AWS). **Do not run `terraform apply`**: the existing configuration has
unapplied drift; use `-target` only after a reviewed plan. Terraform does not manage the role. `test_readonly_role_on_moto.py` keeps the proposal, the policy and this plan consistent.

After this release the On this day code lives in two functions. Every later API release must start from the then-live package **and** update the new function from the same build, or the route
and the rest of the API drift apart (the shared function's copy of the route is not served: API Gateway sends that route to the new function only).

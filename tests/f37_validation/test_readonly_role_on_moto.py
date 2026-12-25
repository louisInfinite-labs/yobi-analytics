"""F37 least privilege on fake AWS (TEST-ONLY, moto): the public On this day route needs only the permissions of terraform/manual-iam/policy-api-public-read.json.

What is proved here, and what is not
- PROVED, on emulated AWS that enforces IAM for S3: the real handler, run with the credentials of a user holding ONLY that policy, answers the route (with and without a
  topic filter); the same credentials are refused every write, every other S3 prefix, every other table and the secret store.
- PROVED by an independent evaluator over the policy text: every AWS call a request makes (recorded as in test_on_this_day_public_access.py) is allowed by an
  Allow statement, and the document holds no wildcard action, no wildcard resource beyond the two object prefixes, no Deny, no condition.
- NOT PROVED: real IAM. Moto does not match DynamoDB resource ARNs (it enforces actions only, so the DynamoDB check here runs with the resource widened to "*" and the
  ARN is checked by the evaluator instead) and it does not evaluate condition keys. Effective permissions in the real account stay unverified until the first real call.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.client import BaseClient
from botocore.exceptions import ClientError
from moto import mock_aws, settings
from moto.core.responses import ActionAuthenticatorMixin

from api import api_handler
from stores import client_credential_store, dynamodb_store, topic_catalog_store
from stores.client_credential_store import CLIENT_CREDENTIALS_TABLE
from stores.topic_catalog_store import TOPIC_CATALOG_TABLE
from stores.video_ranking_store import S3VideoRankingStore
from tests import f37_events
from tracking import video_topics
from tracking.video_master import Video

ROOT = Path(__file__).resolve().parents[2]
POLICY_FILE = ROOT / "terraform" / "manual-iam" / "policy-api-public-read.json"
TRUST_FILE = ROOT / "terraform" / "manual-iam" / "trust-api-public-read.json"
TEMPLATE_FILES = sorted((ROOT / "terraform" / "manual-iam").glob("policy-lambda-*.json"))
CATALOG_FIXTURE = ROOT / "tests" / "fixtures" / "topic_catalog_global.json"
REGION, ACCOUNT, BUCKET, CREATOR = "ap-northeast-1", "123456789012", "yobi-analytics-history", "aizawa_ema"
YESTERDAY = datetime.now(ZoneInfo("Asia/Tokyo")).date() - timedelta(days=1)
OPERATIONS = {("s3", "GetObject"): "s3:GetObject", ("s3", "ListObjectsV2"): "s3:ListBucket", ("s3", "HeadObject"): "s3:GetObject",
              ("dynamodb", "Query"): "dynamodb:Query"}
VIDEO_MASTER = "YobiVideoMaster"


def _policy(path: Path = POLICY_FILE) -> dict:
    """A policy file with the account placeholder filled in with the emulated account."""
    text = path.read_text(encoding="utf-8").replace("<ACCOUNT_ID>", ACCOUNT)
    return json.loads(re.sub(r"\b\d{12}\b", ACCOUNT, text))  # the older templates carry the real account id: use the emulated one


def _as_list(value) -> list:
    """A string or a list as a list."""
    return [value] if isinstance(value, str) else list(value)


def allows(policy: dict, action: str, resource: str) -> bool:
    """An independent, minimal IAM evaluation: Allow statements only, action and resource wildcards; refuses to judge a Deny or a Condition."""
    allowed = False
    for statement in policy["Statement"]:
        assert statement["Effect"] == "Allow" and "Condition" not in statement and "NotAction" not in statement and "NotResource" not in statement, statement
        if any(fnmatch.fnmatchcase(action.lower(), pattern.lower()) for pattern in _as_list(statement["Action"])) and any(
                fnmatch.fnmatchcase(resource, pattern) for pattern in _as_list(statement["Resource"])):
            allowed = True
    return allowed


def _object(key: str) -> str:
    """The ARN of a history object."""
    return f"arn:aws:s3:::{BUCKET}/{key}"


def _table(name: str) -> str:
    """The ARN of a table in the emulated account."""
    return f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{name}"


# --- the policy text itself --------------------------------------------------------------------------------------------------------------------


def test_the_policy_names_only_what_the_route_needs():
    """Exactly: read ranking objects, list the one bucket, query the catalog, write its own logs. No wildcard action, nothing else."""
    policy = _policy()
    granted = {(action, resource) for statement in policy["Statement"] for action in _as_list(statement["Action"]) for resource in _as_list(statement["Resource"])}
    assert {action for action, _ in granted} == {"s3:GetObject", "s3:ListBucket", "dynamodb:Query", "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}
    assert all(statement["Effect"] == "Allow" and "Condition" not in statement for statement in policy["Statement"])
    assert not [action for action, _ in granted if "*" in action]
    assert {resource for action, resource in granted if action == "s3:GetObject"} == {f"arn:aws:s3:::{BUCKET}/video-ranking/*"}
    assert {resource for action, resource in granted if action == "s3:ListBucket"} == {f"arn:aws:s3:::{BUCKET}"}
    assert {resource for action, resource in granted if action == "dynamodb:Query"} == {_table(TOPIC_CATALOG_TABLE)}
    assert all("yobi-analytics-api-public-read" in resource for action, resource in granted if action.startswith("logs:"))
    assert not [resource for _, resource in granted if resource == "*"]
    assert "<ACCOUNT_ID>" in POLICY_FILE.read_text(encoding="utf-8") and not re.search(r"\b\d{12}\b", POLICY_FILE.read_text(encoding="utf-8"))  # no real account id in the file


def test_the_trust_policy_lets_only_lambda_assume_the_role():
    """One principal, one action."""
    statements = json.loads(TRUST_FILE.read_text(encoding="utf-8"))["Statement"]
    assert statements == [{"Effect": "Allow", "Principal": {"Service": "lambda.amazonaws.com"}, "Action": "sts:AssumeRole"}]


@pytest.mark.parametrize("action, resource, expected", [
    ("s3:GetObject", _object("video-ranking/date=2026-01-01/creator=x.json"), True),
    ("s3:ListBucket", f"arn:aws:s3:::{BUCKET}", True),
    ("dynamodb:Query", _table(TOPIC_CATALOG_TABLE), True),
    ("s3:GetObject", _object("catalog/current/shard=00.parquet"), False),
    ("s3:GetObject", _object("history/date=2026-01-01/shard=00.parquet"), False),
    ("s3:PutObject", _object("video-ranking/date=2026-01-01/creator=x.json"), False),
    ("s3:DeleteObject", _object("video-ranking/date=2026-01-01/creator=x.json"), False),
    ("dynamodb:Query", _table(VIDEO_MASTER), False),
    ("dynamodb:Scan", _table(TOPIC_CATALOG_TABLE), False),
    ("dynamodb:GetItem", _table(TOPIC_CATALOG_TABLE), False),
    ("dynamodb:PutItem", _table(TOPIC_CATALOG_TABLE), False),
    ("dynamodb:UpdateItem", _table(VIDEO_MASTER), False),
    ("dynamodb:DeleteItem", _table(CLIENT_CREDENTIALS_TABLE), False),
    ("ssm:GetParameter", f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/yobi-analytics/admin-api-key", False),
    ("lambda:InvokeFunction", f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:yobi-analytics-collector", False),
    ("iam:PassRole", f"arn:aws:iam::{ACCOUNT}:role/yobi-analytics-lambda-role", False),
])
def test_the_policy_evaluates_as_intended(action, resource, expected):
    """What it allows and what it does not, by the independent evaluator (this covers the DynamoDB resource ARNs that moto cannot)."""
    assert allows(_policy(), action, resource) is expected


def test_the_repository_templates_of_the_shared_role_do_write():
    """Contrast: the templates written for the shared function role allow what this role must not (the real role is not read; this is the template text)."""
    union = {"Statement": [statement for path in TEMPLATE_FILES for statement in _policy(path)["Statement"]]}
    assert allows(union, "s3:PutObject", _object("video-ranking/date=2026-01-01/creator=x.json"))
    assert allows(union, "dynamodb:PutItem", _table(VIDEO_MASTER))
    assert allows(union, "ssm:GetParameter", f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/yobi-analytics/admin-api-key")  # the admin key is readable by the shared role


# --- the real handler under enforced IAM ------------------------------------------------------------------------------------------------------


def _widen_dynamodb(policy: dict) -> dict:
    """Moto matches no DynamoDB resource ARN: keep the actions, widen the resource (the ARN is covered by the evaluator tests above)."""
    widened = copy.deepcopy(policy)
    for statement in widened["Statement"]:
        if all(action.startswith("dynamodb:") for action in _as_list(statement["Action"])):
            statement["Resource"] = "*"
    return widened


def _reset_clients() -> None:
    """Forget cached boto3 resources so the next call uses the credentials now in the environment."""
    boto3.DEFAULT_SESSION = None  # the default session caches the credentials it first resolved
    topic_catalog_store._cached_resource = None
    client_credential_store._cached_resource = None
    for holder in (dynamodb_store._thread_local,):
        if hasattr(holder, "dynamodb_resource"):
            del holder.dynamodb_resource


@pytest.fixture
def enforced(monkeypatch):
    """Emulated storage with the real tables and objects; then IAM enforcement on, with a user that holds only `policy`. Yields (grant, calls)."""
    monkeypatch.delenv("YOBI_STORAGE_BACKEND", raising=False)  # the new function carries no environment variable at all
    monkeypatch.delenv("YOBI_HISTORY_BUCKET", raising=False)
    with mock_aws():
        settings.INITIAL_NO_AUTH_ACTION_COUNT = float("inf")
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        dynamodb = boto3.client("dynamodb", region_name=REGION)
        dynamodb.create_table(TableName=TOPIC_CATALOG_TABLE, BillingMode="PAY_PER_REQUEST",
                              KeySchema=[{"AttributeName": "catalog_id", "KeyType": "HASH"}, {"AttributeName": "topic_tag", "KeyType": "RANGE"}],
                              AttributeDefinitions=[{"AttributeName": "catalog_id", "AttributeType": "S"}, {"AttributeName": "topic_tag", "AttributeType": "S"}])
        for name in (VIDEO_MASTER, CLIENT_CREDENTIALS_TABLE):
            dynamodb.create_table(TableName=name, BillingMode="PAY_PER_REQUEST", KeySchema=[{"AttributeName": "videoId" if name == VIDEO_MASTER else "clientId", "KeyType": "HASH"}],
                                  AttributeDefinitions=[{"AttributeName": "videoId" if name == VIDEO_MASTER else "clientId", "AttributeType": "S"}])
        catalog = boto3.resource("dynamodb", region_name=REGION).Table(TOPIC_CATALOG_TABLE)
        for item in json.loads(CATALOG_FIXTURE.read_text(encoding="utf-8"))["items"]:
            catalog.put_item(Item=json.loads(json.dumps(item), parse_float=str))
        old = YESTERDAY.replace(year=YESTERDAY.year - (4 if (YESTERDAY.month, YESTERDAY.day) == (2, 29) else 1))
        row = {"creatorId": CREATOR, "videoId": "v1", "contentType": "upload", "liveStatus": None, "topic": "chatting", "title": "t", "thumbnailUrl": None,
               "currentViewCount": 1, "publishedAt": f"{old.isoformat()}T03:00:00+00:00"}
        S3VideoRankingStore(BUCKET).write_result(YESTERDAY, CREATOR, {"reportDate": YESTERDAY.isoformat(), "creatorId": CREATOR, "generatedAt": datetime.now(timezone.utc).isoformat(), "videos": [row]})
        s3.put_object(Bucket=BUCKET, Key="catalog/current/shard=00.parquet", Body=b"manifest")
        video_topics.set_catalog_loader(None)  # read the emulated table, as the deployed function does
        iam = boto3.client("iam", region_name=REGION)
        users = {"n": 0}

        def grant(policy: dict) -> None:
            """A new user that holds only `policy`; from now on this process uses its credentials and IAM is enforced."""
            settings.INITIAL_NO_AUTH_ACTION_COUNT = float("inf")
            users["n"] += 1
            name = f"user{users['n']}"
            iam.create_user(UserName=name)
            iam.put_user_policy(UserName=name, PolicyName="only", PolicyDocument=json.dumps(policy))
            key = iam.create_access_key(UserName=name)["AccessKey"]
            monkeypatch.setenv("AWS_ACCESS_KEY_ID", key["AccessKeyId"])
            monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", key["SecretAccessKey"])
            monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
            monkeypatch.delenv("AWS_SECURITY_TOKEN", raising=False)
            _reset_clients()
            settings.INITIAL_NO_AUTH_ACTION_COUNT = 0
            ActionAuthenticatorMixin.request_count = 1

        calls: list[tuple[str, str, str, str]] = []
        real = BaseClient._make_api_call

        def record(client, operation, params):
            """Every operation any client makes, with its target."""
            target = params.get("Key") if "Bucket" in params else params.get("TableName")
            calls.append((client.meta.service_model.service_name, operation, str(params.get("Bucket", "")), str(target)))
            return real(client, operation, params)

        monkeypatch.setattr(BaseClient, "_make_api_call", record)
        try:
            yield grant, calls
        finally:
            settings.INITIAL_NO_AUTH_ACTION_COUNT = float("inf")
            ActionAuthenticatorMixin.request_count = 0
            _reset_clients()


def _get(**query) -> tuple[int, dict]:
    """(status, body) of an anonymous GET for yesterday's month and day through the real API entry point."""
    response = api_handler.lambda_handler(f37_events.event(CREATOR, {"month": YESTERDAY.month, "day": YESTERDAY.day, **query}), None)
    return response["statusCode"], json.loads(response["body"])


@pytest.mark.parametrize("query", [{}, {"topic": "chatting"}, {"contentType": "upload", "excludeShorts": "true"}, {"timeZone": "Asia/Tokyo", "topic": "all"}])
def test_the_route_works_with_only_the_new_policy(enforced, query):
    """Status 200 with the real handler, real stores and enforced IAM; every call it made is allowed by the independent evaluator."""
    grant, calls = enforced
    policy = _policy()
    grant(_widen_dynamodb(policy))
    status, body = _get(**query)
    assert status == 200 and body["total"] == (1 if query.get("topic", "all") in ("all", "chatting") and query.get("contentType", "upload") == "upload" else 0), body
    made = [call for call in calls if call[0] in ("s3", "dynamodb")]
    assert made, "the request made no storage call"
    for service, operation, bucket, target in made:
        action = OPERATIONS[(service, operation)]
        resource = _table(target) if service == "dynamodb" else (_object(target) if operation == "GetObject" else f"arn:aws:s3:::{bucket}")
        assert allows(policy, action, resource), (service, operation, bucket, target)
    if "topic" in query and query["topic"] != "all":
        assert any(call[:2] == ("dynamodb", "Query") for call in made)


def test_a_day_without_a_stored_result_is_the_documented_answer_not_an_error(enforced):
    """No ranking object for any lookback day: 503 RANKING_NOT_READY. (Real S3 answers 'not found' rather than 'denied' only if the role may list the bucket; this emulator cannot
    show that difference, so `s3:ListBucket` is covered by the policy-text and evaluator tests only, and in real AWS by the plan's direct invoke before the daily run.)"""
    grant, _ = enforced
    boto3.client("s3", region_name=REGION).delete_object(Bucket=BUCKET, Key=f"video-ranking/date={YESTERDAY.isoformat()}/creator={CREATOR}.json")
    grant(_widen_dynamodb(_policy()))
    status, body = _get()
    assert status == 503 and "RANKING_NOT_READY" in json.dumps(body)


def test_an_unknown_creator_is_refused_before_any_storage_call(enforced):
    """Roster check first: a bad id costs no S3 or DynamoDB request."""
    grant, calls = enforced
    grant(_widen_dynamodb(_policy()))
    calls.clear()
    response = api_handler.lambda_handler(f37_events.event("nobody_here", {"month": 3, "day": 15}), None)
    assert response["statusCode"] in (400, 404) and not [call for call in calls if call[0] in ("s3", "dynamodb")]


def _denied(call) -> bool:
    """Whether the call is refused by IAM."""
    try:
        call()
    except ClientError as error:
        return error.response["Error"]["Code"] in ("AccessDenied", "AccessDeniedException", "403", "UnauthorizedOperation") or error.response["ResponseMetadata"]["HTTPStatusCode"] == 403
    return False


def test_the_new_role_is_refused_everything_else(enforced):
    """Writes, other prefixes, other tables, scans, the secret store and function invocation: all refused under enforced IAM."""
    grant, _ = enforced
    grant(_widen_dynamodb(_policy()))
    s3 = boto3.client("s3", region_name=REGION)
    ddb = boto3.client("dynamodb", region_name=REGION)
    ssm = boto3.client("ssm", region_name=REGION)
    key = {"videoId": {"S": "v"}}
    probes = {
        "PutObject over a ranking result": lambda: s3.put_object(Bucket=BUCKET, Key=f"video-ranking/date={YESTERDAY.isoformat()}/creator={CREATOR}.json", Body=b"{}"),
        "PutObject in another prefix": lambda: s3.put_object(Bucket=BUCKET, Key="catalog/current/shard=00.parquet", Body=b"x"),
        "DeleteObject of a ranking result": lambda: s3.delete_object(Bucket=BUCKET, Key=f"video-ranking/date={YESTERDAY.isoformat()}/creator={CREATOR}.json"),
        "GetObject of the manifest": lambda: s3.get_object(Bucket=BUCKET, Key="catalog/current/shard=00.parquet"),
        "PutItem into Video Master": lambda: ddb.put_item(TableName=VIDEO_MASTER, Item=key),
        "UpdateItem on Video Master": lambda: ddb.update_item(TableName=VIDEO_MASTER, Key=key, UpdateExpression="SET a = :v", ExpressionAttributeValues={":v": {"S": "1"}}),
        "DeleteItem on Video Master": lambda: ddb.delete_item(TableName=VIDEO_MASTER, Key=key),
        "BatchWriteItem on Video Master": lambda: ddb.batch_write_item(RequestItems={VIDEO_MASTER: [{"PutRequest": {"Item": key}}]}),
        "Scan of Video Master": lambda: ddb.scan(TableName=VIDEO_MASTER),
        "GetItem on the credentials table": lambda: ddb.get_item(TableName=CLIENT_CREDENTIALS_TABLE, Key={"clientId": {"S": "c"}}),
        "PutItem into the credentials table": lambda: ddb.put_item(TableName=CLIENT_CREDENTIALS_TABLE, Item={"clientId": {"S": "c"}}),
        "GetParameter (the secret store)": lambda: ssm.get_parameter(Name="/yobi-analytics/admin-api-key", WithDecryption=True),
    }
    survivors = [name for name, call in probes.items() if not _denied(call)]
    assert survivors == [], survivors


def test_the_application_code_cannot_write_with_the_new_role(enforced):
    """The real store functions (not raw calls) fail when they try to write: even a future code defect could not change stored data."""
    grant, _ = enforced
    grant(_widen_dynamodb(_policy()))
    with pytest.raises(Exception) as caught:
        dynamodb_store.upsert_videos([Video(video_id="v", creator_id=CREATOR, title="t", published_at="2026-01-01T00:00:00+00:00", activity_state="Hot", content_type="upload")])
    assert "AccessDenied" in repr(caught.value) or "403" in repr(caught.value) or "denied" in repr(caught.value).lower()
    with pytest.raises(Exception):
        S3VideoRankingStore(BUCKET).write_result(YESTERDAY, CREATOR, {"reportDate": YESTERDAY.isoformat(), "creatorId": CREATOR, "videos": []})


def test_the_templates_of_the_shared_role_would_let_the_same_writes_through(enforced):
    """Contrast on the same emulated storage: credentials holding the repository's shared-role templates can overwrite a ranking result and write Video Master."""
    grant, _ = enforced
    union = {"Version": "2012-10-17", "Statement": [statement for path in TEMPLATE_FILES for statement in _policy(path)["Statement"]]}
    grant(_widen_dynamodb(union))
    s3 = boto3.client("s3", region_name=REGION)
    assert not _denied(lambda: s3.put_object(Bucket=BUCKET, Key=f"video-ranking/date={YESTERDAY.isoformat()}/creator={CREATOR}.json", Body=b"{}"))
    assert not _denied(lambda: boto3.client("dynamodb", region_name=REGION).put_item(TableName=VIDEO_MASTER, Item={"videoId": {"S": "v"}}))


def test_importing_the_handler_and_refusing_a_bad_request_make_no_aws_call():
    """A fresh process with every AWS call recorded: loading the module and answering a request that is refused before storage touches nothing, so the new function
    needs no permission to start (and no secret-store read: only the storage variable the new function would carry is set)."""
    import subprocess
    import sys

    code = (
        "import json, sys\n"
        "from botocore.client import BaseClient\n"
        "calls = []\n"
        "real = BaseClient._make_api_call\n"
        "BaseClient._make_api_call = lambda self, op, params: (calls.append(op), real(self, op, params))[1]\n"
        "from api import api_handler\n"
        "from tests import f37_events\n"
        "bad = api_handler.lambda_handler(f37_events.event('nobody_here', {'month': 3, 'day': 15}), None)\n"
        "worse = api_handler.lambda_handler(f37_events.event('aizawa_ema', {'month': 13, 'day': 1}), None)\n"
        "print(json.dumps({'calls': calls, 'status': [bad['statusCode'], worse['statusCode']]}))\n"
    )
    inherited = {name: value for name, value in __import__("os").environ.items() if name.upper() in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP", "TMPDIR", "HOME")}
    env = {**inherited, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
           "AWS_DEFAULT_REGION": REGION, "AWS_EC2_METADATA_DISABLED": "true", "PYTHONPATH": f"{Path(api_handler.__file__).resolve().parents[1]}{__import__('os').pathsep}{ROOT}"}  # the code under test, wherever it is
    done = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert done.returncode == 0, done.stderr[-1500:]
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result["calls"] == [] and all(status in (400, 404) for status in result["status"]), result


# --- the Terraform definition and the plan say what the policy assumes --------------------------------------------------------------------------

DEFINITION = ROOT / "terraform" / "api_public_read.tf"
PLAN = ROOT / "docs" / "f37-stage-a-readonly-function.md"
FUNCTION, ROLE, ROUTE = "yobi-analytics-api-public-read", "yobi-analytics-api-public-read-role", "GET /creators/{creatorId}/videos/on-this-day"


def test_the_terraform_definition_matches_the_policy_and_the_plan():
    """Names, concurrency, the missing environment, the one-route permission and the absence of any IAM resource, so the three documents cannot drift apart."""
    text = DEFINITION.read_text(encoding="utf-8")
    assert f'function_name = "{FUNCTION}"' in text and f"role/{ROLE}" in text and "reserved_concurrent_executions = 20" in text
    assert "environment {" not in text and "aws_iam_" not in text, "the function carries no variable and Terraform makes no IAM resource"
    assert text.count('resource "aws_lambda_function"') == 1 and text.count('resource "aws_apigatewayv2_route"') == 1
    assert f'route_key = "{ROUTE}"' in text and f"/*/GET/creators/*/videos/on-this-day" in text and "/*/*" not in text
    lambda_tf = (ROOT / "terraform" / "lambda.tf").read_text(encoding="utf-8")
    assert 'handler       = "api.api_handler.lambda_handler"' in text and 'handler       = "api.api_handler.lambda_handler"' in lambda_tf
    log_groups = {resource for statement in _policy()["Statement"] for resource in _as_list(statement["Resource"]) if ":log-group:" in resource}
    assert log_groups and all(f"/aws/lambda/{FUNCTION}" in group for group in log_groups)
    plan = PLAN.read_text(encoding="utf-8")
    assert "--timeout 25" in plan and "timeout       = 25" in text and "direct-topic" in plan and "UnreservedConcurrentExecutions" in plan
    assert "ends_with(IntegrationUri,':function:$New')" in plan, "the rollback must find the integration by its target, never by a remembered id"
    assert FUNCTION in plan and ROLE in plan and "--reserved-concurrent-executions 20" in plan and "terraform/manual-iam/policy-api-public-read.json" in plan


def test_only_the_dedicated_route_reaches_the_public_read_function():
    """A move of the route back to the shared function, a second route or integration to this one, or a lost limit must fail here."""
    root_files = sorted((ROOT / "terraform").glob("*.tf"))
    assert [path.name for path in root_files if FUNCTION in path.read_text(encoding="utf-8") or ROLE in path.read_text(encoding="utf-8")] == [DEFINITION.name]
    everything = "".join(path.read_text(encoding="utf-8") for path in root_files)
    assert everything.count(f'"{ROUTE}"') == 1, "declared once, and so not in the shared function's api_routes"
    assert everything.count("aws_apigatewayv2_integration.api_public_read.id") == 1
    definition = DEFINITION.read_text(encoding="utf-8")
    assert 'target    = "integrations/${aws_apigatewayv2_integration.api_public_read.id}"' in definition
    assert "integration_uri        = aws_lambda_function.api_public_read.arn" in definition


def _settings(text: str, resource: str) -> dict:
    """Name -> value of every assignment in one resource block, comments ignored, so a value is compared whole and never as a substring."""
    [block] = re.findall(rf'resource "{resource}" \{{\n(.*?)\n\}}', text, re.DOTALL)
    return dict(re.findall(r"^\s*(\w+)\s*=\s*(.+?)\s*$", block, re.MULTILINE))


def test_the_definition_is_exactly_the_live_one():
    """A wider invoke permission, another concurrency or size, an added authorizer, or a lost ignore_changes (an apply would then upload the placeholder) must fail."""
    text = DEFINITION.read_text(encoding="utf-8")
    assert _settings(text, 'aws_lambda_function" "api_public_read') == {
        "function_name": f'"{FUNCTION}"', "role": "local.api_public_read_role_arn", "handler": '"api.api_handler.lambda_handler"', "runtime": '"python3.12"',
        "timeout": "25", "memory_size": "1024", "filename": "local.lambda_placeholder_zip", "reserved_concurrent_executions": "20",
        "ignore_changes": "[filename, source_code_hash]"}
    assert _settings(text, 'aws_lambda_permission" "apigw_invoke_api_public_read') == {
        "statement_id": '"apigateway-invoke-on-this-day"', "action": '"lambda:InvokeFunction"',
        "function_name": "aws_lambda_function.api_public_read.function_name", "principal": '"apigateway.amazonaws.com"',
        "source_arn": '"${aws_apigatewayv2_api.http_api.execution_arn}/*/GET/creators/*/videos/on-this-day"'}
    assert set(_settings(text, 'aws_apigatewayv2_route" "on_this_day')) == {"api_id", "route_key", "target"}
    assert set(_settings(text, 'aws_apigatewayv2_integration" "api_public_read')) == {"api_id", "integration_type", "integration_uri", "payload_format_version"}


def test_the_on_this_day_route_keeps_its_own_request_limit():
    gateway = (ROOT / "terraform" / "api_gateway.tf").read_text(encoding="utf-8")
    [limit] = re.findall(r"\n  route_settings \{(.*?)\n  \}", gateway, re.DOTALL)
    assert dict(re.findall(r"(\w+)\s*=\s*(\S+)", limit)) == {
        "route_key": "aws_apigatewayv2_route.on_this_day.route_key", "throttling_burst_limit": "10", "throttling_rate_limit": "5"}
    assert re.search(r"default_route_settings \{\s*throttling_burst_limit = 20\s*throttling_rate_limit\s*= 10\s*\}", gateway)

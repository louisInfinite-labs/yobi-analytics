"""F37 public access: any visitor may read GET /creators/{creatorId}/videos/on-this-day without signing in, and can change nothing.

The shared Lambda role can write, so "read only" rests on the code: every AWS call a request makes is recorded and must be a read of the stored ranking
object or of the topic catalog, and nothing stored may change. The existing write routes are checked to still refuse a caller without credentials.
Synthetic data in moto, behind the offline guard.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.client import BaseClient
from moto import mock_aws

from api import api_handler
from stores.client_credential_store import CLIENT_CREDENTIALS_TABLE
from stores.topic_catalog_store import TOPIC_CATALOG_TABLE
from stores.video_ranking_store import S3VideoRankingStore, video_ranking_key
from tests import f37_events
from tracking import video_topics

BUCKET = "yobi-analytics-history"  # the real bucket NAME, inside moto only: the live API function has no bucket variable
REGION = "ap-northeast-1"
CREATOR = "aizawa_ema"
YESTERDAY = datetime.now(ZoneInfo("Asia/Tokyo")).date() - timedelta(days=1)
ALLOWED_CALLS = {("s3", "GetObject"), ("dynamodb", "Query")}
CATALOG_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "topic_catalog_global.json"
ON_THIS_DAY_PATH = "/creators/{creatorId}/videos/on-this-day"
# The write routes that accept a caller without credentials today, by design (first contact of a new browser). F37 must not add to this set.
ANONYMOUS_WRITE_ROUTES = {"POST /heartbeat", "POST /clients/{clientId}/credential"}
CLIENT_WRITE_ROUTES = sorted(
    route for route in api_handler._ROUTES if not route.startswith("GET ") and route not in ANONYMOUS_WRITE_ROUTES and "{clientId}" in route)


def _snapshot(s3, dynamodb) -> tuple:
    """Everything stored."""
    buckets = sorted(bucket["Name"] for bucket in s3.list_buckets()["Buckets"])
    objects = sorted((name, item["Key"], item["ETag"]) for name in buckets for item in s3.list_objects_v2(Bucket=name).get("Contents", []))
    tables = {name: sorted(json.dumps(item, sort_keys=True) for item in dynamodb.scan(TableName=name)["Items"]) for name in dynamodb.list_tables()["TableNames"]}
    return buckets, objects, tables


@pytest.fixture
def world(monkeypatch):
    """Emulated storage holding one creator's catalog; records every AWS call a request makes and every stored byte."""
    monkeypatch.setenv("YOBI_STORAGE_BACKEND", "dynamodb")  # the live API function's setting
    monkeypatch.delenv("YOBI_HISTORY_BUCKET", raising=False)
    with mock_aws():
        s3 = boto3.client("s3", region_name=REGION)
        s3.create_bucket(Bucket=BUCKET, CreateBucketConfiguration={"LocationConstraint": REGION})
        dynamodb = boto3.client("dynamodb", region_name=REGION)
        dynamodb.create_table(TableName=TOPIC_CATALOG_TABLE, BillingMode="PAY_PER_REQUEST",
                              KeySchema=[{"AttributeName": "catalog_id", "KeyType": "HASH"}, {"AttributeName": "topic_tag", "KeyType": "RANGE"}],
                              AttributeDefinitions=[{"AttributeName": "catalog_id", "AttributeType": "S"}, {"AttributeName": "topic_tag", "AttributeType": "S"}])
        table = boto3.resource("dynamodb", region_name=REGION).Table(TOPIC_CATALOG_TABLE)
        for item in json.loads(CATALOG_FIXTURE.read_text(encoding="utf-8"))["items"]:
            table.put_item(Item=json.loads(json.dumps(item), parse_float=str))
        video_topics.set_catalog_loader(None)  # read the (emulated) table, as the deployed function does
        old = YESTERDAY.replace(year=YESTERDAY.year - (4 if (YESTERDAY.month, YESTERDAY.day) == (2, 29) else 1))
        row = {"creatorId": CREATOR, "videoId": "v1", "contentType": "upload", "liveStatus": None, "topic": "chatting", "title": "t",
               "thumbnailUrl": None, "currentViewCount": 1, "publishedAt": f"{old.isoformat()}T03:00:00+00:00"}
        S3VideoRankingStore(BUCKET).write_result(
            YESTERDAY, CREATOR, {"reportDate": YESTERDAY.isoformat(), "creatorId": CREATOR, "generatedAt": datetime.now(timezone.utc).isoformat(), "videos": [row]})
        before = _snapshot(s3, dynamodb)
        calls: list[tuple[str, str, str]] = []
        real = BaseClient._make_api_call

        def record(client, operation, params):
            calls.append((client.meta.service_model.service_name, operation, params.get("Key") if "Bucket" in params else params.get("TableName")))
            return real(client, operation, params)

        monkeypatch.setattr(BaseClient, "_make_api_call", record)

        def unchanged() -> None:
            """Fail if anything but an allowed read happened, or if anything stored differs."""
            made = list(calls)
            for service, operation, target in made:
                assert (service, operation) in ALLOWED_CALLS, f"not an allowed read: {service} {operation} {target}"
                assert target == TOPIC_CATALOG_TABLE if service == "dynamodb" else str(target).startswith("video-ranking/"), (service, operation, target)
            assert _snapshot(s3, dynamodb) == before, "a request changed stored data"
            calls[:] = made

        yield {"calls": calls, "s3": s3, "unchanged": unchanged}


def request(creator: str = CREATOR, headers: dict | None = None, **query) -> tuple[int, dict, dict]:
    """(status, body, headers) of an anonymous GET for yesterday's month and day, through the real API entry point."""
    built = f37_events.event(creator, {"month": YESTERDAY.month, "day": YESTERDAY.day, **query}, headers=headers)
    response = api_handler.lambda_handler(built, None)
    return response["statusCode"], json.loads(response["body"]), response["headers"]


def test_a_visitor_without_any_credential_reads_the_day(world):
    """No header, token or body: the answer is the day's videos, with the same plain headers as the other creator reads."""
    status, answer, headers = request()
    assert status == 200 and answer["total"] == 1 and answer["years"][0]["videos"][0]["videoId"] == "v1"
    assert headers == {"Content-Type": "application/json"}
    assert world["calls"]
    world["unchanged"]()


@pytest.mark.parametrize("query", [{"topic": "chatting"}, {"contentType": "upload"}, {"excludeShorts": "true"}, {"timeZone": "America/New_York"},
                                   {"reportDate": "2020-01-01", "limit": "100000"}])
def test_the_filters_work_for_a_visitor_and_unknown_parameters_change_nothing(world, query):
    """Documented filters are honoured; a parameter the route does not know is ignored."""
    status, answer, _ = request(**query)
    assert status == 200 and answer["creatorId"] == CREATOR
    world["unchanged"]()


def test_credentials_a_caller_sends_are_neither_needed_nor_echoed(world, capsys):
    """A stray credential header changes nothing and is not logged."""
    status, answer, _ = request(headers={"authorization": "Bearer not-a-real-token", "x-admin-key": "guess", "x-client-secret": "guess"})
    captured = capsys.readouterr()
    assert status == 200 and "not-a-real-token" not in json.dumps(answer) + captured.out + captured.err
    world["unchanged"]()


@pytest.mark.parametrize("query, status", [
    ({"month": "13"}, 400), ({"month": "0"}, 400), ({"day": "32"}, 400), ({"month": "2", "day": "30"}, 400), ({"month": ""}, 400),
    ({"month": "1.5"}, 400), ({"month": "9" * 5000}, 400), ({"day": "-" + "9" * 400}, 400), ({"month": "1; DROP"}, 400),
    ({"timeZone": "x/../y"}, 400), ({"timeZone": "../../etc/passwd"}, 400), ({"timeZone": "A" * 2000}, 400),
    ({"topic": "nope"}, 400), ({"topic": "x" * 5000}, 400), ({"contentType": "movie"}, 400), ({"excludeShorts": "yes"}, 400),
])
def test_hostile_or_malformed_input_is_a_client_error(world, query, status):
    """Bad input is refused with a 4xx, never a 500, and changes nothing."""
    got, answer, _ = request(**query)
    assert got == status and "error" in answer
    world["unchanged"]()


@pytest.mark.parametrize("creator, status", [("nobody", 400), ("../../history", 400), ("x" * 129, 400), ("mano_aloe", 404), ("hoshimachi_suisei", 503)])
def test_creator_errors_keep_their_meaning(world, creator, status):
    """Unknown or malformed ids are refused; a creator without history or without a computed result is reported as such."""
    assert request(creator)[0] == status
    world["unchanged"]()


def test_a_creator_id_in_the_query_cannot_override_the_path(world):
    """The path's creator wins over a same-named query parameter."""
    status, answer, _ = request(creatorId="hoshimachi_suisei")
    assert status == 200 and answer["creatorId"] == CREATOR


def test_a_storage_failure_reveals_nothing(world, monkeypatch):
    """An unexpected failure is a plain 500."""
    monkeypatch.setenv("YOBI_HISTORY_BUCKET", "no-such-bucket")
    status, answer, _ = request()
    assert status == 500 and answer == {"error": "Internal server error"}


def test_a_corrupt_stored_result_is_a_plain_500(world):
    """Unreadable stored data is not described to the caller."""
    world["s3"].put_object(Bucket=BUCKET, Key=video_ranking_key(YESTERDAY, CREATOR), Body=b"not json")
    status, answer, _ = request()
    assert status == 500 and answer == {"error": "Internal server error"}


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_the_path_accepts_no_writing_method(world, method):
    """Only GET exists: any other method on the path is no route at all and touches no storage."""
    response = api_handler.lambda_handler({**f37_events.event(CREATOR, {"month": 1, "day": 1}), "routeKey": f"{method} {ON_THIS_DAY_PATH}", "body": "{}"}, None)
    assert response["statusCode"] == 404 and "No such route" in json.loads(response["body"])["error"]
    assert not world["calls"]
    world["unchanged"]()


def test_the_only_on_this_day_route_is_the_public_get():
    """The retired sign-in design is not reachable through the API."""
    assert [route for route in api_handler._ROUTES if "on-this-day" in route] == [f37_events.ROUTE]
    assert not any("on-this-day" in route for route in api_handler._ADMIN_PROTECTED_ROUTES)
    source = Path(api_handler.__file__).read_text(encoding="utf-8")
    assert "on_this_day_access" not in source and "f37_read_handler" not in source


def test_the_anonymous_write_routes_are_exactly_the_ones_that_existed():
    """Every other writing route is either client-scoped or admin-protected."""
    unprotected = {route for route in api_handler._ROUTES if not route.startswith("GET ")} - set(CLIENT_WRITE_ROUTES) - api_handler._ADMIN_PROTECTED_ROUTES
    assert unprotected == ANONYMOUS_WRITE_ROUTES
    assert len(CLIENT_WRITE_ROUTES) >= 8


@pytest.mark.parametrize("route", CLIENT_WRITE_ROUTES)
@pytest.mark.parametrize("headers", [{}, {"x-client-secret": "wrong"}])
def test_every_client_write_route_still_refuses_a_caller_without_the_secret(monkeypatch, route, headers):
    """A visitor cannot write: without the client's secret each route answers 403 before any AWS write."""
    monkeypatch.setenv("YOBI_STORAGE_BACKEND", "dynamodb")
    writes: list[str] = []
    real = BaseClient._make_api_call

    def record(client, operation, params):
        if operation.startswith(("Put", "Update", "Delete", "BatchWrite", "TransactWrite")):
            writes.append(operation)
        return real(client, operation, params)

    with mock_aws():
        dynamodb = boto3.client("dynamodb", region_name=REGION)
        dynamodb.create_table(TableName=CLIENT_CREDENTIALS_TABLE, BillingMode="PAY_PER_REQUEST",
                              KeySchema=[{"AttributeName": "clientId", "KeyType": "HASH"}],
                              AttributeDefinitions=[{"AttributeName": "clientId", "AttributeType": "S"}])
        monkeypatch.setattr(BaseClient, "_make_api_call", record)
        event = {"routeKey": route, "headers": headers, "body": "{}",
                 "pathParameters": {"clientId": "client-abcdefgh", "creatorId": CREATOR, "scope": "all", "videoId": "v1"}}
        response = api_handler.lambda_handler(event, None)
    assert response["statusCode"] == 403, (route, response)
    assert not writes


@pytest.mark.parametrize("route", sorted(api_handler._ADMIN_PROTECTED_ROUTES))
def test_every_admin_route_still_refuses_a_caller_without_the_key(monkeypatch, route):
    """Admin routes fail closed for a visitor."""
    monkeypatch.setattr(api_handler.config, "get_admin_api_key", lambda: "the-real-admin-key")
    for headers in ({}, {"x-admin-key": "wrong"}):
        assert api_handler.lambda_handler({"routeKey": route, "headers": headers, "body": "{}"}, None)["statusCode"] == 403

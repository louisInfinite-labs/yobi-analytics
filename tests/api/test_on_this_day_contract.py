"""F37 contract between the app and the API, and who may write.

The field names are read from the app's own TypeScript (frontend/dashboard/src/features/home-room/data/onThisDay.ts) and checked against what
the real handler answers, so neither side can drift alone. The write checks go through the real API entry point on fake AWS: a credential
opens only its own client's routes. Synthetic data in moto, behind the offline guard.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import boto3
import pytest
from botocore.client import BaseClient
from moto import mock_aws

from api import api_handler, read_api
from stores.client_credential_store import CLIENT_CREDENTIALS_TABLE
from tests import f37_events
from tracking.creator_master import Creator

ROOT = Path(__file__).resolve().parents[2]
APP = (ROOT / "frontend" / "dashboard" / "src" / "features" / "home-room" / "data" / "onThisDay.ts").read_text(encoding="utf-8")
REGION = "ap-northeast-1"
LAST_YEAR = datetime.now(ZoneInfo("Asia/Tokyo")).year - 1
WRITE_PREFIXES = ("Put", "Update", "Delete", "BatchWrite", "TransactWrite")


def _fields(interface: str) -> set[str]:
    """The property names one TypeScript interface of the app declares (nested object types included)."""
    body = re.search(rf"interface {interface} \{{\n(.*?)\n\}}", APP, re.S).group(1)
    return {name for line in body.split("\n") if not line.strip().startswith(("/", "*")) for name in re.findall(r"(\w+)\??:", line)}


@pytest.fixture
def answer(monkeypatch):
    """The handler's answer for a catalog with one livestream and one upload of last year."""
    rows = [
        {"videoId": kind, "creatorId": "emma", "topic": "chatting", "contentType": kind, "liveStatus": "completed" if kind == "live" else None,
         "currentViewCount": 7, "title": kind, "thumbnailUrl": None, "publishedAt": f"{LAST_YEAR}-03-15T03:00:00+00:00",
         "actualStartAt": f"{LAST_YEAR}-03-15T01:00:00+00:00" if kind == "live" else None}
        for kind in ("live", "upload")
    ]
    payload = {"schemaVersion": 2, "reportDate": date.today().isoformat(), "creatorId": "emma", "generatedAt": datetime.now(timezone.utc).isoformat(), "videos": rows}

    class _Store:
        @classmethod
        def from_environment_or_default(cls, *, s3_client=None):
            return cls()

        def read_result(self, report_date, creator_id):
            return payload

    monkeypatch.setattr(read_api, "S3VideoRankingStore", _Store)
    monkeypatch.setattr(read_api, "load_creators", lambda: [Creator(
        creator_id="emma", display_name="emma", organization="vspo", youtube_channel_id="UC_emma", active=True, branch="vspo_jp",
        group_key=["1"], channel_type="member", lifecycle_stage="active", display_order=0)])

    def ask(query: dict) -> tuple[int, dict]:
        response = api_handler.lambda_handler(f37_events.event("emma", query), None)
        return response["statusCode"], json.loads(response["body"])

    return ask


def test_every_field_the_app_reads_is_in_the_answer(answer):
    """Response, coverage, year group and video: nothing the app declares is missing."""
    status, body = answer({"month": 3, "day": 15})
    assert status == 200 and body["total"] == 2
    assert _fields("OnThisDayResponse") - {"year", "videos", "catalogStart", "undatedLivestreams"} <= set(body)
    assert {"catalogStart", "undatedLivestreams"} <= set(body["coverage"])
    assert {"year", "videos"} <= set(body["years"][0])
    wanted = _fields("MemoryVideoDto")
    assert wanted >= {"videoId", "title", "topic", "contentType", "currentViewCount", "date", "eventAt", "dateKind"}
    for video in body["years"][0]["videos"]:
        assert wanted <= set(video), wanted - set(video)
        assert video["dateKind"] in ("actualStart", "published")


@pytest.mark.parametrize("topic, content_type, exclude_shorts", [
    ("all", "all", "true"), ("minecraft", "all", "true"), ("all", "upload", "true"), ("all", "live", "true"), ("all", "short", "false"),
])
def test_every_query_the_app_builds_is_accepted(answer, topic, content_type, exclude_shorts):
    """The exact parameters of buildOnThisDayPath, for each kind of selection the Video List can make."""
    names = re.search(r"new URLSearchParams\(\{(.*?)\}\)", APP, re.S).group(1)
    sent = re.findall(r"^\s*(\w+):", names, re.M)
    assert sent == ["month", "day", "timeZone", "topic", "contentType", "excludeShorts"]
    values = {"month": 3, "day": 15, "timeZone": "Asia/Tokyo", "topic": topic, "contentType": content_type, "excludeShorts": exclude_shorts}
    status, body = answer({name: values[name] for name in sent})
    assert status == 200, body
    assert (body["topic"], body["contentType"], body["timeZone"]) == (topic, content_type, "Asia/Tokyo")


def test_the_path_the_app_calls_is_the_route_the_api_serves():
    """Same path template, read only: the app sends no method or body, so the request is a GET."""
    template = re.search(r"return `(/creators/[^?`]*)\?", APP).group(1)
    assert "GET " + template.replace("${encodeURIComponent(creatorId)}", "{creatorId}") == f37_events.ROUTE
    assert f37_events.ROUTE in api_handler._ROUTES
    call = re.search(r"apiRequest<OnThisDayResponse>\([^\n]*\)", APP).group(0)
    assert "method" not in call and "body" not in call


@pytest.fixture
def clients(monkeypatch):
    """Two registered visitors on fake AWS, through the real registration route, and a record of the writes made afterwards."""
    monkeypatch.setenv("YOBI_STORAGE_BACKEND", "dynamodb")
    with mock_aws():
        dynamodb = boto3.client("dynamodb", region_name=REGION)
        dynamodb.create_table(TableName=CLIENT_CREDENTIALS_TABLE, BillingMode="PAY_PER_REQUEST",
                              KeySchema=[{"AttributeName": "clientId", "KeyType": "HASH"}],
                              AttributeDefinitions=[{"AttributeName": "clientId", "AttributeType": "S"}])
        secrets = {}
        for client_id in ("visitor-aaaaaaaa", "visitor-bbbbbbbb"):
            response = api_handler.lambda_handler({"routeKey": "POST /clients/{clientId}/credential", "pathParameters": {"clientId": client_id}}, None)
            assert response["statusCode"] == 200
            secrets[client_id] = json.loads(response["body"])["clientSecret"]
        writes: list[str] = []
        real = BaseClient._make_api_call

        def record(client, operation, params):
            if operation.startswith(WRITE_PREFIXES):
                writes.append(operation)
            return real(client, operation, params)

        monkeypatch.setattr(BaseClient, "_make_api_call", record)

        def stored() -> list[str]:
            return sorted(json.dumps(item, sort_keys=True) for item in dynamodb.scan(TableName=CLIENT_CREDENTIALS_TABLE)["Items"])

        yield secrets, writes, stored


CLIENT_ROUTES = sorted(route for route in api_handler._ROUTES if "{clientId}" in route and not route.startswith("GET ") and not route.endswith("/credential"))


@pytest.mark.parametrize("route", CLIENT_ROUTES)
def test_one_visitors_credential_cannot_write_for_another(clients, route):
    """A real secret of visitor A on visitor B's route: 403, and nothing is written."""
    secrets, writes, stored = clients
    before = stored()
    response = api_handler.lambda_handler(
        {"routeKey": route, "headers": {"x-client-secret": secrets["visitor-aaaaaaaa"]}, "body": "{}",
         "pathParameters": {"clientId": "visitor-bbbbbbbb", "creatorId": "aizawa_ema", "scope": "all", "videoId": "v1"}}, None)
    assert response["statusCode"] == 403, (route, response)
    assert not writes and stored() == before


def test_registering_an_existing_visitor_again_cannot_take_it_over(clients):
    """The anonymous registration route issues a secret once: a second call is refused and the stored secret is unchanged."""
    _, _, stored = clients
    before = stored()
    response = api_handler.lambda_handler({"routeKey": "POST /clients/{clientId}/credential", "pathParameters": {"clientId": "visitor-aaaaaaaa"}}, None)
    assert response["statusCode"] == 400 and "clientSecret" not in response["body"]
    assert stored() == before


def test_a_visitors_credential_opens_no_admin_route(clients, monkeypatch):
    """Admin routes want the admin key; a client secret in either header is refused."""
    secrets, writes, _ = clients
    monkeypatch.setattr(api_handler.config, "get_admin_api_key", lambda: "the-real-admin-key")
    for route in sorted(api_handler._ADMIN_PROTECTED_ROUTES):
        for header in ("x-admin-key", "x-client-secret"):
            response = api_handler.lambda_handler({"routeKey": route, "headers": {header: secrets["visitor-aaaaaaaa"]}, "body": "{}"}, None)
            assert response["statusCode"] == 403, (route, header)
    assert not writes

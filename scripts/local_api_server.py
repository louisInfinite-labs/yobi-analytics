"""Local HTTP server for browser (Playwright) integration tests.

Runs the REAL `api_handler.lambda_handler` -- the same route dispatch,
validation and computation the deployed Lambda runs -- behind a tiny stdlib
HTTP server, against the local JSON storage backend (no AWS). By default it
only serves the read routes that need no cloud service (`GET /dashboard/*`);
every other route answers 404.

`--enable-smoke-routes` additionally serves a small, hand-picked allowlist of
routes used by the V1 production-smoke API-contract spec
(`e2e/smoke/api-contract.spec.ts`, via its own `playwright.smoke.config.ts`):
`GET /live-streams`, `GET /recent-streams`, `GET /topics`,
`GET /videos/{videoId}/growth`, `GET /about-content`.

ISOLATION (enforced before any application code is imported, and verified before
the port is opened -- the server refuses to start otherwise):
- the shared offline guard (scripts/testing/offline_guard.py): inherited AWS,
  application, API-key and proxy variables are removed, `.env` is never loaded,
  and nothing but this machine can be reached;
- every AWS call raises (`AwsDisabled`); the Topic Catalog is the committed
  snapshot tests/fixtures/topic_catalog_global.json;
- Holodex and the YouTube classification lookup answer with SYNTHETIC data
  defined below; no real key exists in this process;
- the local JSON storage backend over an empty temporary directory, which has no
  classification write path; GET about content comes from the committed files.

Deliberately NOT included in the allowlist, even though they are real GET
routes: `GET /creators/{creatorId}/videos/ranking`, `GET /creators/{creatorId}/videos/recent`,
`GET /creators/{creatorId}/oshi-status`, and `GET /subscribers/leaderboard`.
All four read S3 in production and have no local fixture here.

This flag is opt-in and changes nothing for the existing
`playwright.config.ts` webServer invocation, which never passes it. Only GET
is ever dispatched (no `do_POST`/`do_PUT`/`do_DELETE` exists on the handler
below), so nothing here can mutate anything regardless.

`--seed-fixture` is accepted for backward CLI compatibility (frontend/
dashboard/playwright.config.ts's webServer still passes it) but is now a
no-op: it used to seed YobiTrendingCache stand-in data for the comparison
feature's `/dashboard/comparison-*` endpoints (history_ranking.
creator_period_partials + ranking_reducer.persist_creator_summaries), and
both the comparison feature and that reducer API were retired (PR #60,
AWS Cost Recovery). No route this server still serves (_ROUTES only has
`/dashboard/chart-catalog` under `/dashboard/*`) reads seeded fixture data,
so there is nothing left to seed.

    .venv/bin/python scripts/local_api_server.py --port 8787 --seed-fixture
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

ROOT = Path(__file__).resolve().parent.parent

# See the module docstring for why this list stops here (S3-backed routes
# are deliberately excluded -- they default to the real production bucket).
# GET /about-content IS S3-backed in production, but main() below always
# points it at the local content directory instead (YOBI_ABOUT_CONTENT_DIR),
# so serving it here never risks a real S3 call.
SMOKE_SAFE_ROUTE_KEYS = frozenset({
    "GET /live-streams",
    "GET /recent-streams",
    "GET /topics",
    "GET /videos/{videoId}/growth",
    "GET /about-content",
})


sys.path.insert(0, str(ROOT))

from scripts.testing import offline_guard  # noqa: E402  (standard library only; imports nothing from the application)

TOPIC_CATALOG_FIXTURE = ROOT / "tests" / "fixtures" / "topic_catalog_global.json"
_PROBING = False


class IsolationError(RuntimeError):
    """The server cannot prove it is isolated, so it must not run."""


def fixture_settings() -> dict[str, str]:
    """The only application settings this process has: local paths and a bucket name that does not exist."""
    return {
        "YOBI_ABOUT_CONTENT_DIR": str(ROOT / "src" / "content" / "about"),
        "YOBI_DATA_DIR": tempfile.mkdtemp(prefix="smoke-fixture-data-"),
        "YOBI_HISTORY_BUCKET": "offline-fixture-bucket-that-does-not-exist",
    }


def load_topic_catalog() -> list[dict]:
    """The committed Topic Catalog snapshot."""
    return json.loads(TOPIC_CATALOG_FIXTURE.read_text(encoding="utf-8"))["items"]


def synthetic_holodex_get(path: str, params: dict[str, str] | None = None) -> list[dict]:
    """A synthetic Holodex /users/live answer: one live and one upcoming stream on two of the requested channels."""
    from api.holodex_client import HolodexAPIError

    channels = [c for c in (params or {}).get("channels", "").split(",") if c]
    if path != "/users/live" or len(channels) < 2:
        raise HolodexAPIError(f"offline fixture: no synthetic answer for {path!r}")
    now = datetime.now(timezone.utc)

    def stream(number: int, status: str, offset: timedelta) -> dict:
        start = (now + offset).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        item = {"id": f"offline-{status}", "status": status, "title": f"[synthetic] {status} stream", "start_scheduled": start,
                "channel": {"id": channels[number], "name": "[synthetic] channel"}}
        return {**item, "start_actual": start} if status == "live" else item

    return [stream(0, "live", timedelta(hours=-1)), stream(1, "upcoming", timedelta(hours=3))]


def synthetic_classifications(video_ids: list[str]) -> dict[str, tuple[str, str]]:
    """Every unclassified upcoming stream is an ordinary upcoming livestream."""
    return {video_id: ("live", "upcoming") for video_id in video_ids}


def deny_aws(client, operation_name, api_params):
    """Replaces every AWS call."""
    from botocore.exceptions import BotoCoreError

    class AwsDisabled(BotoCoreError):
        fmt = "AWS is disabled in the offline fixture server: {operation}"

    operation = f"{client.meta.service_model.service_name}.{operation_name}"
    if not _PROBING:
        offline_guard.record(f"aws {operation}")
    raise AwsDisabled(operation=operation)


def load_isolated_application(settings: dict[str, str]):
    """Isolate the process, then import the real API handler with every outside dependency replaced."""
    offline_guard.activate()
    os.environ.update(settings)
    sys.path.insert(0, str(ROOT / "src"))
    from botocore.client import BaseClient

    BaseClient._make_api_call = deny_aws
    from api import api_handler, holodex_client, livestream_classification
    from tracking import video_topics

    real_holodex_get = holodex_client.holodex_get
    for module in list(sys.modules.values()):
        if getattr(module, "holodex_get", None) is real_holodex_get:
            module.holodex_get = synthetic_holodex_get
    livestream_classification._fetch_classifications = synthetic_classifications
    video_topics.set_catalog_loader(load_topic_catalog)
    return api_handler


def isolation_problems(settings: dict[str, str]) -> list[str]:
    """Everything that stops this process from being provably isolated (empty when it is)."""
    global _PROBING
    problems = offline_guard.environment_problems(allowed=settings)
    try:
        offline_guard.self_check()
    except RuntimeError as exc:
        problems.append(str(exc))

    import boto3
    from botocore.client import BaseClient
    from dotenv import load_dotenv

    from api import livestream_classification, read_api
    from ops import config
    from tracking import video_topics

    with tempfile.TemporaryDirectory() as folder:
        probe = Path(folder) / ".env"
        probe.write_text("OFFLINE_DOTENV_PROBE=1", encoding="utf-8")
        load_dotenv(probe)
        if os.environ.pop("OFFLINE_DOTENV_PROBE", None) is not None:
            problems.append(".env files can still be loaded")
    if BaseClient._make_api_call is not deny_aws:
        problems.append("AWS calls are not denied")
    else:
        _PROBING = True
        try:
            boto3.client("dynamodb").list_tables()
            problems.append("an AWS call succeeded")
        except Exception as exc:  # noqa: BLE001 -- anything but the denial is a failure
            if "AWS is disabled" not in str(exc):
                problems.append(f"an AWS call was not denied by this server ({type(exc).__name__})")
        finally:
            _PROBING = False
    for name, module in list(sys.modules.items()):
        if getattr(module, "holodex_get", synthetic_holodex_get) is not synthetic_holodex_get:
            problems.append(f"{name} can still call Holodex")
    if livestream_classification._fetch_classifications is not synthetic_classifications:
        problems.append("the YouTube classification lookup is not synthetic")
    if video_topics._loader is not load_topic_catalog:
        problems.append("the Topic Catalog would be read from DynamoDB")
    for label, getter, missing in (("Holodex", config.get_holodex_api_key, config.MissingHolodexApiKeyError), ("YouTube", config.get_api_key, config.MissingAPIKeyError)):
        try:
            getter()
            problems.append(f"a {label} API key is available")
        except missing:
            pass
    if read_api.set_video_classification is not None:
        problems.append("a Video Master classification write path is active")
    return problems


def _route_patterns(routes: dict) -> list[tuple[str, re.Pattern[str], str]]:
    patterns = []
    for route_key in routes:
        method, template = route_key.split(" ", 1)
        regex = re.sub(r"\{(\w+)\}", r"(?P<\1>[^/]+)", template)
        patterns.append((method, re.compile(f"^{regex}$"), route_key))
    return patterns


def make_handler(api_handler_module, *, enable_smoke_routes: bool = False):
    patterns = _route_patterns(api_handler_module._ROUTES)

    class Handler(BaseHTTPRequestHandler):
        def _cors(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "content-type")

        def _send(self, status: int, payload: dict | None, headers: dict | None = None) -> None:
            body = json.dumps(payload).encode("utf-8") if payload is not None else b""
            self.send_response(status)
            self._cors()
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the browser aborted the request (e.g. a page navigation); nothing to report

        def do_OPTIONS(self) -> None:  # noqa: N802 - http.server API
            self._send(204, None)

        def do_GET(self) -> None:  # noqa: N802 - http.server API
            parts = urlsplit(self.path)
            excluded_by_fixture = False
            for method, pattern, route_key in patterns:
                if method != "GET" or not pattern.match(parts.path):
                    continue
                if not (route_key.startswith("GET /dashboard/") or (enable_smoke_routes and route_key in SMOKE_SAFE_ROUTE_KEYS)):
                    excluded_by_fixture = True
                    continue
                match = pattern.match(parts.path)
                event = {
                    "routeKey": route_key,
                    "queryStringParameters": dict(parse_qsl(parts.query, keep_blank_values=True)) or None,
                    "pathParameters": match.groupdict() or None,
                    "headers": {key.lower(): value for key, value in self.headers.items()},
                    "body": None,
                    "isBase64Encoded": False,
                }
                response = api_handler_module.lambda_handler(event, None)
                self._send(response["statusCode"], json.loads(response["body"]), response.get("headers"))
                return
            if excluded_by_fixture:
                self._send(404, {"error": f"Not served by this test fixture (see local_api_server.py's module docstring): {parts.path}"})
            else:
                self._send(404, {"error": f"No such route: GET {parts.path}"})

        def log_message(self, format: str, *args) -> None:  # noqa: A002 - http.server API
            pass

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--seed-fixture", action="store_true", help="serve seeded creator summaries in place of YobiTrendingCache")
    parser.add_argument("--enable-smoke-routes", action="store_true", help="also serve SMOKE_SAFE_ROUTE_KEYS (see module docstring)")
    args = parser.parse_args()

    settings = fixture_settings()
    try:
        api_handler = load_isolated_application(settings)
        problems = isolation_problems(settings)
        if problems:
            raise IsolationError("; ".join(problems))
    except Exception as exc:  # noqa: BLE001 -- no proof of isolation, no server
        print(f"local API server REFUSING TO START: isolation could not be verified: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        raise SystemExit(2) from exc

    if args.seed_fixture:
        print("--seed-fixture is a no-op: the comparison feature it fed was retired (PR #60)", flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(api_handler, enable_smoke_routes=args.enable_smoke_routes))
    print(f"local API server on http://127.0.0.1:{args.port} (offline, verified; smoke_routes: {args.enable_smoke_routes})", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()

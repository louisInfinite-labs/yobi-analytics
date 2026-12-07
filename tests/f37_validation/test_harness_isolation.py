"""F37 validation (TEST-ONLY): proof that the local API harness cannot reach AWS, the production bucket or any non-loopback host. Each check runs the
harness code in its own subprocess (a fresh interpreter, so the module-level environment/network hardening is exactly what a real run gets)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

import pytest

HARNESS = Path(__file__).with_name("local_f37_api_server.py")
CLEAN_ENV = {k: v for k, v in os.environ.items() if not k.startswith("AWS_") and k not in ("YOBI_HISTORY_BUCKET", "HOLODEX_SSM_PARAMETER", "HOLODEX_API_KEY")}


def _run(code: str, *, extra_env: dict | None = None) -> dict:
    """Import the harness module in a fresh interpreter (it hardens env + network at import), run `code`, and return the JSON it prints."""
    program = (
        "import sys, json; sys.path.insert(0, %r); import local_f37_api_server as h\n%s" % (str(HARNESS.parent), code)
    )
    completed = subprocess.run([sys.executable, "-I", "-c", program], capture_output=True, text=True, timeout=180,
                               env={**CLEAN_ENV, "PYTHONUTF8": "1", **(extra_env or {})})
    assert completed.returncode == 0, completed.stderr[-1500:]
    return json.loads(completed.stdout.strip().splitlines()[-1])


def test_hostile_ambient_environment_is_overridden_at_import():
    """Even if the calling shell exports a real profile, a real bucket and an endpoint override, the harness replaces them before any AWS client exists."""
    state = _run(
        "import os; print(json.dumps({k: os.environ.get(k) for k in ('AWS_PROFILE','AWS_ENDPOINT_URL','YOBI_HISTORY_BUCKET','AWS_EC2_METADATA_DISABLED','AWS_ACCESS_KEY_ID','HOLODEX_SSM_PARAMETER')}))",
        extra_env={"AWS_PROFILE": "default", "AWS_ENDPOINT_URL": "https://example.invalid", "YOBI_HISTORY_BUCKET": "a-real-production-bucket",
                   "AWS_ACCESS_KEY_ID": "AKIAREALKEYSHOULDNEVERSURVIVE", "HOLODEX_SSM_PARAMETER": "/prod/holodex"},
    )
    assert state == {"AWS_PROFILE": None, "AWS_ENDPOINT_URL": None, "YOBI_HISTORY_BUCKET": "f37-local-harness-bucket", "AWS_EC2_METADATA_DISABLED": "true",
                     "AWS_ACCESS_KEY_ID": "testing", "HOLODEX_SSM_PARAMETER": None}


def test_non_loopback_connections_and_dns_are_refused_and_recorded():
    """A raw TCP connect, a DNS lookup and an un-mocked boto3 call to a public host all fail inside the harness process, and each attempt is recorded."""
    out = _run(
        "import socket, boto3\n"
        "results = {}\n"
        "for name, call in (('tcp', lambda: socket.create_connection(('93.184.216.34', 443), timeout=3)),\n"
        "                   ('dns', lambda: socket.getaddrinfo('example.com', 443)),\n"
        "                   ('boto3', lambda: boto3.client('s3', region_name='ap-northeast-1').list_buckets())):\n"
        "    try:\n        call(); results[name] = 'CONNECTED'\n    except Exception as exc:\n        results[name] = type(exc).__name__\n"
        "print(json.dumps({'results': results, 'blocked': h.BLOCKED}))"
    )
    assert "CONNECTED" not in out["results"].values(), out
    assert any("93.184.216.34" in entry for entry in out["blocked"]) and any(entry == "dns example.com" for entry in out["blocked"]), out
    assert any("amazonaws.com" in entry for entry in out["blocked"]), out  # the un-mocked boto3 call tried an AWS host and was stopped at DNS


def test_loopback_is_still_allowed():
    """The guard only blocks non-loopback targets: the harness's own server and the browser can still talk to 127.0.0.1."""
    out = _run("import socket\ns = socket.socket(); s.bind(('127.0.0.1', 0)); s.listen(1); c = socket.create_connection(s.getsockname(), timeout=3); print(json.dumps({'ok': True, 'blocked': h.BLOCKED}))")
    assert out == {"ok": True, "blocked": []}


def test_the_production_bucket_fallback_cannot_be_reached():
    """S3VideoRankingStore.from_environment_or_default() falls back to the production bucket when YOBI_HISTORY_BUCKET is unset: in the harness it is always the fake one."""
    out = _run("from stores.video_ranking_store import S3VideoRankingStore as S\nstore = S.from_environment_or_default()\nprint(json.dumps({'bucket': store.bucket_name}))")
    assert out == {"bucket": "f37-local-harness-bucket"}


def test_the_served_server_is_allowlisted_read_only_and_reports_no_external_attempts():
    """Start the real harness server; writes are 405, an un-served route is 404, On this day answers a visitor's GET, the report lists nothing blocked."""
    process = subprocess.Popen([sys.executable, "-I", str(HARNESS), "--port", "8797"], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env={**CLEAN_ENV, "PYTHONUTF8": "1"})
    try:
        seen = []
        while True:  # seeding may print a warning before READY; stop at READY (the server then blocks forever, so never read past it)
            line = process.stdout.readline()
            assert line, f"harness exited before READY: {seen} {process.stderr.read()[-500:]}"
            seen.append(line)
            if line.startswith("READY http://127.0.0.1:8797"):
                break
            assert len(seen) < 20, seen
        base = "http://127.0.0.1:8797"

        def call(method: str, path: str) -> int:
            request = urllib.request.Request(base + path, method=method, data=b"{}" if method != "GET" else None)
            try:
                with urllib.request.urlopen(request, timeout=20) as response:
                    return response.status
            except urllib.error.HTTPError as exc:
                return exc.code

        assert call("POST", "/clients/x/credential") == 405 and call("PUT", "/clients/x/push-subscription") == 405 and call("DELETE", "/clients/x/push-subscription") == 405
        assert call("GET", "/live-streams") == 404          # needs Holodex: deliberately not served
        assert call("GET", "/subscribers/leaderboard") == 404
        assert call("GET", "/creators/aizawa_ema/videos/on-this-day?month=1&day=1") == 200   # a visitor's anonymous read
        assert call("POST", "/creators/aizawa_ema/videos/on-this-day?month=1&day=1") == 405  # no writing method exists on the path
        with urllib.request.urlopen(base + "/__harness/report", timeout=20) as response:
            report = json.loads(response.read())
        assert report["blockedAttempts"] == [] and report["bucket"] == "f37-local-harness-bucket"
    finally:
        process.terminate()
        process.wait(timeout=20)

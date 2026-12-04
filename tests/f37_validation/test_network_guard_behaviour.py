"""TEST-ONLY: proves the session-wide fail-closed network guard in tests/conftest.py does what it claims, by running tiny probe tests in a FRESH pytest
process (so the guard is installed exactly as in a real run) and checking their outcomes:
  - a real AWS / YouTube call outside moto cannot connect AND fails the test that made it, even when the test (or the code under test) swallows the error;
  - the same AWS call inside moto, and any loopback traffic (a local HTTP server, a socketpair, localhost by name), still work;
  - the error the application sees is the one an offline machine would give (the guard does not change application behaviour or hide the failure);
  - if the guard were ineffective the session aborts before any test runs."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROBE_DIR = Path(__file__).parent / "_guard_probes"  # under tests/, so tests/conftest.py (the guard) applies to the probes
ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("AWS_")}, "PYTHONUTF8": "1", "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
       "AWS_DEFAULT_REGION": "ap-northeast-1", "AWS_EC2_METADATA_DISABLED": "true"}


def _run_probe(name: str, body: str) -> subprocess.CompletedProcess:
    """Write one probe test file, run it alone in a fresh pytest process, delete it, return the process."""
    PROBE_DIR.mkdir(exist_ok=True)
    path = PROBE_DIR / f"test_probe_{name}.py"
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    try:
        return subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(path)], cwd=ROOT, env=ENV, capture_output=True, text=True, timeout=240)
    finally:
        path.unlink(missing_ok=True)
        try:
            PROBE_DIR.rmdir()
        except OSError:
            pass


def test_a_real_aws_call_is_blocked_and_the_test_fails_even_if_the_error_is_swallowed():
    """Outside moto, boto3 cannot reach DynamoDB; the app-level except swallows the error; the test still FAILS with the host named."""
    result = _run_probe("aws_swallowed", """
        import boto3

        def test_swallows_the_error_like_the_app_does():
            try:
                boto3.client("dynamodb", region_name="ap-northeast-1").list_tables()
            except Exception as exc:  # the application code does exactly this in several places
                assert "dynamodb.ap-northeast-1.amazonaws.com" in str(exc)  # the error is the ordinary connection error an offline machine gives
    """)
    assert result.returncode == 1, result.stdout[-800:]
    assert "tried to reach the network (blocked)" in result.stdout and "dynamodb.ap-northeast-1.amazonaws.com" in result.stdout


def test_a_real_youtube_style_request_is_blocked_and_fails_the_test():
    """urllib / urllib3 style HTTPS to a YouTube API host: blocked at name resolution, recorded, and the test is failed."""
    result = _run_probe("youtube", """
        import urllib.request

        def test_calls_youtube():
            try:
                urllib.request.urlopen("https://youtube.googleapis.com/youtube/v3/videos?id=x", timeout=3)
            except OSError:
                pass
    """)
    assert result.returncode == 1 and "youtube.googleapis.com" in result.stdout, result.stdout[-800:]


def test_a_raw_ip_connection_is_blocked_too():
    """A literal public IP (no DNS involved) is refused at connect()."""
    result = _run_probe("rawip", """
        import socket

        def test_raw_ip():
            try:
                socket.create_connection(("93.184.216.34", 443), timeout=2)
            except OSError:
                pass
    """)
    assert result.returncode == 1 and "93.184.216.34" in result.stdout, result.stdout[-800:]


def test_moto_and_loopback_traffic_are_unaffected():
    """The same AWS call inside moto, a real local HTTP server over 127.0.0.1 and by the name `localhost`, and a socketpair all work and the test passes."""
    result = _run_probe("allowed", """
        import socket, threading, urllib.request
        from http.server import BaseHTTPRequestHandler, HTTPServer

        import boto3
        from moto import mock_aws

        def test_moto_works():
            with mock_aws():
                assert boto3.client("dynamodb", region_name="ap-northeast-1").list_tables()["TableNames"] == []

        def test_a_local_http_server_works_by_ip_and_by_name():
            class H(BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
                def log_message(self, *a): pass
            server = HTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            port = server.server_address[1]
            assert urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5).read() == b"ok"
            assert urllib.request.urlopen(f"http://localhost:{port}/", timeout=5).read() == b"ok"
            server.shutdown()

        def test_socketpair_works():
            a, b = socket.socketpair()
            a.sendall(b"x"); assert b.recv(1) == b"x"
    """)
    assert result.returncode == 0 and "3 passed" in result.stdout, result.stdout[-800:]


def test_the_session_aborts_before_any_test_if_the_guard_is_ineffective(monkeypatch):
    """pytest_sessionstart probes a public address; if that connection could still be opened it must exit with code 3 instead of running tests."""
    import socket

    from _pytest.outcomes import Exit
    from tests import conftest

    monkeypatch.setattr(conftest, "_install_network_guard", lambda: None)  # an ineffective guard
    monkeypatch.setattr(socket, "create_connection", lambda *args, **kwargs: object())  # ... lets the public probe connect
    with pytest.raises(Exit) as excinfo:
        conftest.pytest_sessionstart(None)
    assert excinfo.value.returncode == 3

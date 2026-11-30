"""The offline test isolation works: nothing outside this machine is reachable from a test process or its children, directly or through a proxy; inherited
Production settings are removed; and the browser fixture server refuses to start when it cannot prove that. Every refused attempt happens in a child process.

A "witness" is a local server standing in for a proxy: it records what reaches it, so "nothing was asked of the proxy" is observed, not assumed.

RULE FOR EVERY PROBE HERE: nothing real may happen even with the guard switched off (these tests are also run that way, to show they fail). Two layers make
that so: scripts/testing/outside_simulation.py lies under the guard in this process and its children (tests/conftest.py), and the probes are harmless on their
own: outside names are `.invalid`, outside addresses are TEST-NET, AWS clients get an `.invalid` endpoint, a program probe points `executable` at a file that
does not exist, and an event that a real call would raise is simulated with `sys.audit`. Never probe with a real service, remote or program."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from scripts.testing import offline_guard, outside_simulation

ROOT = Path(__file__).resolve().parents[1]
OUTSIDE_IP = "192.0.2.1"  # TEST-NET-1: harmless even if a guard failed
OUTSIDE_NAME = "offline-guard-test.invalid"
NO_SUCH_DIRECTORY = "offline-guard-test-no-such-directory"


class Witness:
    """A loopback listener that keeps everything any client sends it."""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.server = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self.server.getsockname()[1]}"
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                connection.settimeout(5)
                try:
                    data = connection.recv(4096)
                except OSError:
                    data = b""
                if data:
                    self.received.append(data)
                    connection.sendall(b"HTTP/1.1 502 witness\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")


@pytest.fixture
def witness():
    server = Witness()
    yield server
    server.server.close()


@pytest.fixture
def run(tmp_path):
    """Run code in a child Python; returns (completed process, the child's own refusal log)."""
    log = tmp_path / "guard.log"

    def _run(code: str, *, flags: tuple[str, ...] = (), env: dict | None = None, expect: int = 0, timeout: int = 120):
        environment = {**(os.environ if env is None else env), offline_guard.LOG_ENV: str(log), "PYTHONUTF8": "1"}
        done = subprocess.run([sys.executable, *flags, "-c", textwrap.dedent(code)], cwd=ROOT, env=environment, capture_output=True, text=True, timeout=timeout)
        assert done.returncode == expect, f"exit {done.returncode}\n{done.stdout[-1500:]}\n{done.stderr[-2500:]}"
        return done, log.read_text(encoding="utf-8") if log.exists() else ""

    return _run


TRY = """
import json, sys
results = {}
def attempt(name, call):
    try:
        call()
        results[name] = "REACHED"
    except BaseException as exc:
        results[name] = type(exc).__name__ + ": " + str(exc)[:400]
"""


def _results(done) -> dict[str, str]:
    return json.loads(done.stdout.strip().splitlines()[-1])


def _all_refused(results: dict[str, str]) -> None:
    for name, outcome in results.items():
        assert "offline guard" in outcome, f"{name} was not refused by the guard: {outcome}"


def test_every_direct_route_out_is_refused(run):
    done, log = run(TRY + f"""
import asyncio, socket, urllib.request
import boto3, requests
from botocore.config import Config

attempt("tcp ip", lambda: socket.socket().connect(("{OUTSIDE_IP}", 443)))
attempt("lookup", lambda: socket.getaddrinfo("{OUTSIDE_NAME}", 443))
attempt("gethostbyname", lambda: socket.gethostbyname("{OUTSIDE_NAME}"))
attempt("loopback look-alike", lambda: socket.getaddrinfo("127.0.0.1.offline-guard-test.invalid", 443))
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ("{OUTSIDE_IP}", 53)))
attempt("audit backstop", lambda: sys.audit("socket.connect", socket.socket(), ("{OUTSIDE_IP}", 443)))  # what a caller of an original function raises
attempt("asyncio", lambda: asyncio.run(asyncio.open_connection("{OUTSIDE_IP}", 443)))
attempt("urllib", lambda: urllib.request.urlopen("https://{OUTSIDE_NAME}/", timeout=3))
attempt("requests", lambda: requests.get("https://{OUTSIDE_NAME}/", timeout=3))
attempt("boto3", lambda: boto3.client("dynamodb", region_name="ap-northeast-1", endpoint_url="https://{OUTSIDE_NAME}", config=Config(retries={{"total_max_attempts": 1}})).list_tables())
s = socket.socket(); results["connect_ex"] = "refused" if s.connect_ex(("{OUTSIDE_IP}", 443)) else "REACHED"
print(json.dumps(results))
""")
    results = _results(done)
    assert results.pop("connect_ex") == "refused"
    assert set(results) == {"tcp ip", "lookup", "gethostbyname", "loopback look-alike", "udp", "audit backstop", "asyncio", "urllib", "requests", "boto3"}
    assert all(outcome != "REACHED" for outcome in results.values()), results
    for name in ("tcp ip", "lookup", "gethostbyname", "loopback look-alike", "udp", "audit backstop", "asyncio", "urllib", "requests"):
        assert "offline guard" in results[name], results[name]
    assert OUTSIDE_IP in log and OUTSIDE_NAME in log


def test_inherited_proxy_settings_are_ignored(run, witness):
    proxies = {name: witness.url for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy")}
    done, log = run(TRY + f"""
import os, urllib.request
import boto3, requests
from botocore.config import Config

results["proxy variables left"] = sorted(n for n in os.environ if n.upper().endswith("_PROXY") and n.upper() != "NO_PROXY")
attempt("urllib", lambda: urllib.request.urlopen("https://{OUTSIDE_NAME}/", timeout=3))
attempt("requests", lambda: requests.get("http://{OUTSIDE_NAME}/", timeout=3))
attempt("boto3", lambda: boto3.client("s3", region_name="ap-northeast-1", endpoint_url="https://{OUTSIDE_NAME}", config=Config(retries={{"total_max_attempts": 1}})).list_buckets())
print(json.dumps(results))
""", env={**os.environ, **proxies})
    results = _results(done)
    assert results.pop("proxy variables left") == []
    assert all(outcome != "REACHED" for outcome in results.values()), results
    assert witness.received == [], witness.received
    assert log.count(OUTSIDE_NAME) >= 3, log


def test_a_proxy_configured_inside_the_program_is_not_asked_for_an_outside_host(run, witness):
    """A client given the local proxy explicitly, or a proxy found some other way (the Windows registry): the request for the outside host never leaves."""
    done, log = run(TRY + f"""
import urllib.request
import boto3, requests
from botocore.config import Config

proxy = "{witness.url}"
attempt("requests https", lambda: requests.get("https://{OUTSIDE_NAME}/", proxies={{"https": proxy}}, timeout=3))
attempt("requests http", lambda: requests.get("http://{OUTSIDE_NAME}/", proxies={{"http": proxy}}, timeout=3))
attempt("boto3", lambda: boto3.client("s3", region_name="ap-northeast-1", endpoint_url="https://{OUTSIDE_NAME}", config=Config(proxies={{"https": proxy}}, retries={{"total_max_attempts": 1}})).list_buckets())
urllib.request.getproxies = lambda: {{"https": proxy}}
urllib.request.proxy_bypass = lambda host: False
attempt("urllib registry-style", lambda: urllib.request.build_opener(urllib.request.ProxyHandler({{"https": proxy}})).open("https://{OUTSIDE_NAME}/", timeout=3))
print(json.dumps(results))
""", env=dict(os.environ))
    results = _results(done)
    assert len(results) == 4 and all(outcome != "REACHED" for outcome in results.values()), results
    assert witness.received == [], witness.received
    assert log.count("proxy-request") >= 4, log


def test_loopback_traffic_still_works(run):
    done, log = run("""
        import socket, threading, urllib.request
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
            def log_message(self, *arguments): pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        for host in ("127.0.0.1", "localhost"):
            assert urllib.request.urlopen(f"http://{host}:{server.server_address[1]}/", timeout=10).read() == b"ok"
        left, right = socket.socketpair(); left.sendall(b"x"); assert right.recv(1) == b"x"
        server.shutdown(); print("ok")
    """)
    assert done.stdout.strip() == "ok" and log == ""


@pytest.mark.parametrize("how", ["inherited", "minimal environment", "-I", "-E", "grandchild", "multiprocessing"])
def test_child_processes_are_guarded(run, how, tmp_path):
    probe = f"""
import socket
try:
    socket.socket().connect(("{OUTSIDE_IP}", 443)); print("REACHED")
except OSError as exc:
    print("refused" if "offline guard" in str(exc) else "other: " + str(exc))
"""
    script = tmp_path / "probe.py"
    script.write_text(probe, encoding="utf-8")
    if how == "multiprocessing":
        script.write_text(textwrap.dedent(f"""
            import multiprocessing, socket

            def child(queue):
                try:
                    socket.socket().connect(("{OUTSIDE_IP}", 443)); queue.put("REACHED")
                except OSError as exc:
                    queue.put("refused" if "offline guard" in str(exc) else "other: " + str(exc))

            if __name__ == "__main__":
                context = multiprocessing.get_context("spawn")
                queue = context.Queue()
                process = context.Process(target=child, args=(queue,))
                process.start(); print(queue.get(timeout=60)); process.join()
        """), encoding="utf-8")
    minimal = {name: os.environ[name] for name in ("SYSTEMROOT", "PATH", "TEMP", "TMP") if name in os.environ}
    if how in ("grandchild", "multiprocessing"):
        flags = '"-I", ' if how == "grandchild" else ""
        extra = ', env={k: v for k, v in os.environ.items() if k in ("SYSTEMROOT", "PATH", "TEMP", "TMP")}' if how == "grandchild" else ""
        done, log = run(f"import os, subprocess, sys; print(subprocess.run([sys.executable, {flags}{str(script)!r}], capture_output=True, text=True{extra}).stdout.strip())")
    else:
        done, log = run(probe, flags=(how,) if how.startswith("-") else (), env=minimal if how == "minimal environment" else None)
    assert done.stdout.strip() == "refused", done.stdout + done.stderr
    assert f"connect {OUTSIDE_IP}" in log


def test_a_child_whose_guard_cannot_load_does_not_run(tmp_path, monkeypatch):
    broken = tmp_path / "bootstrap"
    broken.mkdir()
    real = Path(offline_guard.BOOTSTRAP) / "sitecustomize.py"
    (broken / "sitecustomize.py").write_text(real.read_text(encoding="utf-8"), encoding="utf-8")
    (tmp_path / "outside_simulation.py").write_text(Path(outside_simulation.__file__).read_text(encoding="utf-8"), encoding="utf-8")  # only the guard is broken
    (tmp_path / "offline_guard.py").write_text("raise ImportError('deliberately broken')\n", encoding="utf-8")
    monkeypatch.setitem(subprocess.Popen.__init__.__globals__, "BOOTSTRAP", str(broken))
    done = subprocess.run([sys.executable, "-c", "print('ran')"], capture_output=True, text=True, timeout=60)
    assert done.returncode == 97 and "ran" not in done.stdout and "could not be installed" in done.stderr


def test_programs_that_could_leave_the_machine_are_refused(run):
    done, log = run(TRY + f"""
import os, subprocess

def launch(name, argv, **options):
    # `executable` is a file that does not exist: the guard judges the program by that file name, and with every protection off nothing could start anyway
    missing = os.path.join("{NO_SUCH_DIRECTORY}", argv[0] + ".exe")
    attempt(name, lambda: subprocess.run(argv, executable=missing, capture_output=True, timeout=60, **options))

launch("curl", ["curl", "https://{OUTSIDE_NAME}/"])
launch("aws", ["aws", "sts", "get-caller-identity"])
launch("node", ["node", "-e", "0"])
for command in ("fetch", "push", "pull", "clone", "ls-remote", "lfs"):
    launch("git " + command, ["git", command])
launch("git alias", ["git", "-c", "alias.x=!echo", "x"])
attempt("shell", lambda: subprocess.run("echo", shell=True, executable=os.path.join("{NO_SUCH_DIRECTORY}", "sh"), capture_output=True))
attempt("os.system", lambda: sys.audit("os.system", b"echo"))  # the event the real call raises; nothing is run
attempt("python -S", lambda: subprocess.run([sys.executable, "-S", "-c", "0"], capture_output=True, timeout=60))
results["git rev-parse"] = str(subprocess.run(["git", "rev-parse", "--is-inside-work-tree"], capture_output=True, timeout=60).returncode)
print(json.dumps(results))
""")
    results = _results(done)
    assert results.pop("git rev-parse") == "0"
    assert len(results) == 13
    _all_refused(results)
    assert log.count("process ") >= 13, log


def test_the_simulated_outside_world_lies_under_the_guard(run):
    """Defence in depth: this process and a child both have it, so the probes above cannot reach anything even with the guard switched off."""
    assert os.environ[outside_simulation.SIM_ENV] == "1"
    done, _ = run("""
        import socket, subprocess, sys
        state = sys.__dict__.get("_outside_simulation_state", {})
        print(state.get("installed") is True, subprocess.Popen._execute_child.__name__)
    """)
    assert done.stdout.split() == ["True", "execute_child"]


def test_inherited_production_settings_are_removed_and_env_files_stay_unread(run, tmp_path):
    hostile = {**os.environ, "AWS_PROFILE": "default", "AWS_ACCESS_KEY_ID": "AKIAHOSTILEVALUE", "AWS_ENDPOINT_URL": "https://example.invalid",
               "YOBI_STORAGE_BACKEND": "dynamodb", "YOBI_VIDEO_MASTER_TABLE": "YobiVideoMaster", "HOLODEX_API_KEY": "hostile-holodex", "YOUTUBE_API_KEY": "hostile-youtube",
               "VAPID_PRIVATE_KEY": "hostile-vapid", "HTTPS_PROXY": "http://127.0.0.1:9"}
    env_file = tmp_path / ".env"
    env_file.write_text("OFFLINE_PROBE_FROM_FILE=1\n", encoding="utf-8")
    done, _ = run(f"""
        import json, os
        from scripts.testing import offline_guard
        removed = offline_guard.activate()
        from dotenv import load_dotenv
        load_dotenv({str(env_file)!r})
        names = ("AWS_PROFILE", "AWS_ENDPOINT_URL", "YOBI_STORAGE_BACKEND", "YOBI_VIDEO_MASTER_TABLE", "HOLODEX_API_KEY", "YOUTUBE_API_KEY", "VAPID_PRIVATE_KEY",
                 "HTTPS_PROXY", "OFFLINE_PROBE_FROM_FILE", "AWS_ACCESS_KEY_ID")
        print(json.dumps({{"left": {{n: os.environ.get(n) for n in names}}, "removed": removed, "problems": offline_guard.environment_problems()}}))
    """, env=hostile)
    outcome = json.loads(done.stdout.strip().splitlines()[-1])
    assert outcome["left"] == {name: ("testing" if name == "AWS_ACCESS_KEY_ID" else None) for name in outcome["left"]}
    assert {"AWS_PROFILE", "YOBI_STORAGE_BACKEND", "HOLODEX_API_KEY", "YOUTUBE_API_KEY"} <= set(outcome["removed"])
    assert outcome["problems"] == [] and "hostile" not in done.stdout


# ------------------------------------------------------------------------------------------------------------------------ the browser fixture server


def test_the_fixture_server_serves_synthetic_data_even_in_a_hostile_environment(tmp_path, witness):
    log = tmp_path / "guard.log"
    hostile = {**os.environ, "AWS_PROFILE": "default", "YOBI_STORAGE_BACKEND": "dynamodb", "HOLODEX_API_KEY": "hostile-holodex", "YOUTUBE_API_KEY": "hostile-youtube",
               "HOLODEX_SSM_PARAMETER": "/prod/holodex", "HTTPS_PROXY": witness.url, "HTTP_PROXY": witness.url, offline_guard.LOG_ENV: str(log), "PYTHONUTF8": "1"}
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    process = subprocess.Popen([sys.executable, str(ROOT / "scripts" / "local_api_server.py"), "--port", str(port), "--enable-smoke-routes"],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=hostile, cwd=ROOT)
    try:
        line = process.stdout.readline()
        assert "offline, verified" in line, line + (process.stderr.read() if process.poll() is not None else "")

        def call(path: str, method: str = "GET"):
            request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method, data=None if method == "GET" else b"{}")
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, None

        status, body = call("/live-streams")
        assert status == 200 and {s["videoId"] for s in body["streams"]} == {"offline-live", "offline-upcoming"}
        status, body = call("/topics")
        assert status == 200 and body["topics"]
        assert call("/about-content")[0] == 200
        assert call("/dashboard/chart-catalog")[0] == 200
        assert call("/videos/unknown-video/growth?reportDate=2026-01-01&timeZone=Asia/Tokyo&period=1d")[0] == 404
        assert call("/creators/aizawa_ema/videos/ranking")[0] == 404
        assert call("/clients/x/credential", "POST")[0] == 501
    finally:
        process.terminate()
        process.wait(timeout=30)
    assert witness.received == [] and not log.exists(), log.read_text(encoding="utf-8") if log.exists() else witness.received


@pytest.mark.parametrize("sabotage, reason", [
    ("from botocore.client import BaseClient; BaseClient._make_api_call = lambda *a: {}", "AWS calls are not denied"),
    ("from api import read_api; read_api.set_video_classification = print", "classification write path"),
    ("from api import read_api; read_api.holodex_get = print", "can still call Holodex"),
    ("from tracking import video_topics; video_topics.set_catalog_loader(None)", "Topic Catalog"),
    ("import os; os.environ['AWS_PROFILE'] = 'default'", "AWS_PROFILE must not be set"),
    ("import os; os.environ['YOBI_STORAGE_BACKEND'] = 'dynamodb'", "YOBI_STORAGE_BACKEND must not be set"),
    ("import os; os.environ['HOLODEX_API_KEY'] = 'x'", "Holodex API key is available"),
    ("from api import livestream_classification as c; c._fetch_classifications = print", "lookup is not synthetic"),
    ("def broken(): raise RuntimeError('self-check sabotaged')\n    s.offline_guard.self_check = broken", "self-check sabotaged"),
])
def test_the_fixture_server_refuses_to_start_when_isolation_cannot_be_verified(run, sabotage, reason):
    done, _ = run(f"""
import sys
sys.path.insert(0, "scripts")
import local_api_server as s

real = s.load_isolated_application
def sabotaged(settings):
    handler = real(settings)
    {sabotage}
    return handler
s.load_isolated_application = sabotaged
sys.argv = ["local_api_server.py", "--port", "0", "--enable-smoke-routes"]
s.main()
""", expect=2, timeout=90)
    assert "REFUSING TO START" in done.stderr and reason in done.stderr, done.stderr[-1500:]
    assert "local API server on" not in done.stdout


def test_the_test_session_itself_is_guarded():
    """This very process: no inherited Production setting beyond the fake ones, `.env` disabled, guard effective."""
    offline_guard.self_check()
    assert os.environ["PYTHON_DOTENV_DISABLED"] == "true" and os.environ["OFFLINE_GUARD"] == "1"
    assert not [n for n in os.environ if n.startswith(("HOLODEX", "YOUTUBE", "VAPID")) or (n.upper().endswith("_PROXY") and n.upper() != "NO_PROXY")]

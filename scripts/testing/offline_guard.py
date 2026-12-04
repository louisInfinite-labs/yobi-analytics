"""Fail-closed offline isolation for test processes (standard library only; never packaged into a Lambda).

`activate()` is what a test process calls first: it removes inherited Production settings (AWS, application, API-key and proxy variables), sets fake AWS
credentials, disables `.env` loading and then `install()`s the guard. The guard, in this process and in every Python child it starts:

  - refuses every name lookup and connection to anything but this machine (socket calls, an audit hook behind them, Windows asyncio);
  - ignores proxy configuration (environment, Windows registry) and refuses a proxy request sent to a local proxy for an outside host;
  - starts only Python (itself guarded, `-I`/`-E` rewritten so the guard still loads) and read-only local `git` commands; everything else is refused.

Every refusal is appended to ATTEMPTS and, when OFFLINE_GUARD_LOG names a file, to that file.

Not covered: native code that opens its own sockets (no application or test code here does), programs other than Python started by a means other than
`subprocess`, and a local port that someone else forwards to an outside service. Those rely on no real credential being present.
"""

from __future__ import annotations

import inspect
import ipaddress
import os
import re
import socket
import subprocess
import sys
import tempfile

GUARD_ENV = "OFFLINE_GUARD"
LOG_ENV = "OFFLINE_GUARD_LOG"
MARKER = "blocked by the offline guard: only this machine may be reached"
BOOTSTRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bootstrap")
_NOWHERE = os.path.join(tempfile.gettempdir(), "offline-guard-no-such-directory")

# Inherited settings that could name a real account, resource, secret or route to one.
FORBIDDEN_PREFIXES = ("AWS_", "YOBI_", "HOLODEX", "YOUTUBE", "VAPID", "F37_", "GOOGLE_", "GCLOUD", "FIREBASE")
# Local file paths a test asks for by name, and the switch that makes the compatibility test fail instead of skip without one.
KEPT_TEST_INPUTS = frozenset({"F37_OLD_SRC_ROOT", "F37_REQUIRE_OLD_SRC", "YOBI_MILESTONES_MARKDOWN"})
SAFE_VALUES = {
    "AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing", "AWS_DEFAULT_REGION": "ap-northeast-1", "AWS_EC2_METADATA_DISABLED": "true",
    "AWS_CONFIG_FILE": os.path.join(_NOWHERE, "config"), "AWS_SHARED_CREDENTIALS_FILE": os.path.join(_NOWHERE, "credentials"),
    "PYTHON_DOTENV_DISABLED": "true", "NO_PROXY": "*",
}
# An allowlist, so that an unknown subcommand, an alias or an extension such as `git lfs` is refused too.
_LOCAL_GIT_COMMANDS = frozenset({"archive", "cat-file", "diff", "hash-object", "log", "ls-files", "ls-tree", "merge-base", "rev-parse", "show", "status"})
_PROXY_REQUEST = re.compile(rb"^(?:CONNECT[ \t]+([^ \t\r\n]+)|(?:DELETE|GET|HEAD|OPTIONS|PATCH|POST|PUT|TRACE)[ \t]+(?:ftp|https?|wss?)://([^/ \t\r\n]+))[ \t/]")

# Shared by every copy of this module in the process (the child bootstrap loads it under another name).
_STATE = sys.__dict__.setdefault("_offline_guard_state", {"installed": False, "checking": False, "attempts": []})
ATTEMPTS: list[str] = _STATE["attempts"]


class OfflineViolation(OSError):
    """A refused connection (an OSError, so application code reacts as it would on an offline machine)."""


OfflineViolation = _STATE.setdefault("violation", OfflineViolation)  # one class, whichever copy of this module installed the wrappers


def record(entry: str) -> None:
    """Remember a refusal, and log it unless it is the guard checking itself."""
    ATTEMPTS.append(entry)
    path = os.environ.get(LOG_ENV)
    if path and not _STATE["checking"]:
        try:
            with open(path, "a", encoding="utf-8") as log:
                log.write(f"{os.getpid()}\t{entry}\t{os.environ.get('PYTEST_CURRENT_TEST', '')}\n")
        except OSError:
            pass


def _text(host) -> str:
    """A host name or address as lower-case text."""
    if isinstance(host, (bytes, bytearray)):
        host = bytes(host).decode("ascii", "replace")
    return str(host).strip().strip("[]").lower()


def is_loopback(host) -> bool:
    """Whether a host means this machine. Names are never trusted by their spelling (127.0.0.1.example.com is outside)."""
    if host is None:
        return True
    text = _text(host)
    if text in ("", "localhost") or text.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(text.split("%")[0])
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    address = mapped or address
    return address.is_loopback or address.is_unspecified


def _is_internet(sock) -> bool:
    """Whether a socket can leave the machine."""
    return sock.family in (socket.AF_INET, socket.AF_INET6)


def _refuse(kind: str, host) -> None:
    """Record and raise for an outside connection."""
    record(f"{kind} {_text(host)}")
    raise OfflineViolation(f"{MARKER} ({kind} {_text(host)})")


def _check_lookup(host) -> None:
    """Refuse resolving any outside name or address (this machine's own name may be asked)."""
    if is_loopback(host) or _text(host) == _real_gethostname().lower():
        return
    record(f"dns {_text(host)}")
    raise socket.gaierror(-2, f"{MARKER} (dns {_text(host)})")


_real_gethostname = socket.gethostname


def proxy_target(data) -> str | None:
    """The outside-or-local host an outgoing HTTP proxy request (or SOCKS greeting) asks for, if `data` starts one."""
    try:
        head = bytes(memoryview(data)[:2048])
    except TypeError:
        return None
    if (head[:2] in (b"\x05\x01", b"\x05\x02") and len(head) in (3, 4)) or (head[:2] == b"\x04\x01" and len(head) >= 9 and head[-1:] == b"\x00"):
        return "socks-proxy"
    match = _PROXY_REQUEST.match(head)
    if not match:
        return None
    authority = (match.group(1) or match.group(2)).decode("ascii", "replace").rsplit("@", 1)[-1]
    if authority.startswith("["):
        return authority[1:].split("]")[0]
    return authority.rsplit(":", 1)[0] if authority.count(":") == 1 else authority


def _check_payload(sock, data) -> None:
    """Refuse asking a (local) proxy to reach an outside host."""
    if _is_internet(sock):
        target = proxy_target(data)
        if target is not None and not is_loopback(target):
            _refuse("proxy-request", target)


def _patch_sockets() -> None:
    """Replace the socket entry points with checking versions."""
    base = socket.socket
    real_connect, real_connect_ex, real_sendto = base.connect, base.connect_ex, base.sendto

    def connect(self, address):
        """connect(), refused for any outside internet address."""
        if _is_internet(self) and not is_loopback(address[0]):
            _refuse("connect", address[0])
        return real_connect(self, address)

    def connect_ex(self, address):
        """connect_ex(), refused for any outside internet address."""
        if _is_internet(self) and not is_loopback(address[0]):
            record(f"connect_ex {_text(address[0])}")
            return 111
        return real_connect_ex(self, address)

    def sendto(self, data, *arguments):
        """sendto(), refused for any outside internet address."""
        if _is_internet(self) and arguments and not is_loopback(arguments[-1][0]):
            _refuse("sendto", arguments[-1][0])
        return real_sendto(self, data, *arguments)

    base.connect, base.connect_ex, base.sendto = connect, connect_ex, sendto

    import ssl

    for owner in (base, ssl.SSLSocket):
        for name in ("send", "sendall"):
            def wrapper(self, data, *arguments, _real=getattr(owner, name)):
                _check_payload(self, data)
                return _real(self, data, *arguments)

            setattr(owner, name, wrapper)

    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        def lookup(host, *arguments, _real=getattr(socket, name), **keywords):
            _check_lookup(host)
            return _real(host, *arguments, **keywords)

        setattr(socket, name, lookup)


def _audit(event: str, arguments) -> None:
    """The backstop behind the wrappers: it sees callers that hold an original function, and it cannot be removed."""
    if event.startswith("socket."):
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg"):
            sock, address = arguments[0], arguments[1]
            if isinstance(address, tuple) and getattr(sock, "family", None) in (socket.AF_INET, socket.AF_INET6) and not is_loopback(address[0]):
                _refuse(event.split(".")[1], address[0])
        elif event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
            _check_lookup(arguments[0])
    elif event in ("os.system", "os.startfile", "os.exec", "os.spawn"):
        record(f"process {event}")
        raise PermissionError(f"{MARKER} ({event} is not allowed; use subprocess with Python or local git)")


def _ignore_proxies() -> None:
    """Make every proxy lookup answer 'none', including the Windows registry one."""
    import urllib.request

    for name in ("getproxies", "getproxies_environment", "getproxies_registry"):
        if hasattr(urllib.request, name):
            setattr(urllib.request, name, lambda: {})
    urllib.request.proxy_bypass = lambda host: True


def _patch_windows_asyncio() -> None:
    """Windows' proactor connects without the socket module's connect()."""
    if sys.platform != "win32":
        return
    from asyncio import windows_events

    proactor = windows_events.IocpProactor
    real_connect, real_sendto = proactor.connect, proactor.sendto

    def connect(self, conn, address):
        """Proactor connect, refused for any outside address."""
        if _is_internet(conn) and not is_loopback(address[0]):
            _refuse("connect", address[0])
        return real_connect(self, conn, address)

    def sendto(self, conn, buf, flags=0, addr=None):
        """Proactor sendto, refused for any outside address."""
        if addr is not None and _is_internet(conn) and not is_loopback(addr[0]):
            _refuse("sendto", addr[0])
        return real_sendto(self, conn, buf, flags, addr)

    proactor.connect, proactor.sendto = connect, sendto


def _refuse_process(program: str) -> None:
    """Record and raise for a program the guard cannot vouch for."""
    record(f"process {program}")
    raise PermissionError(f"{MARKER} (starting {program!r} is not allowed: only guarded Python and local git)")


def checked_command(command, *, shell: bool = False, executable=None) -> tuple[object, bool]:
    """The command to run, and whether it asked for Python's isolated mode; raises PermissionError for anything that could leave the machine."""
    if shell:
        if isinstance(command, str) and command.strip().lower() == "ver":  # platform.system() on Windows
            return command, False
        _refuse_process("a shell command")
    if isinstance(command, (str, bytes, os.PathLike)):
        command = [command]
    argv = [os.fsdecode(part) for part in command]
    program = os.path.basename(os.fsdecode(executable or argv[0])).lower().removesuffix(".exe")
    if program == "git":
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            index += 2 if argv[index] in ("-C", "-c") else 1
        subcommand = argv[index] if index < len(argv) else ""
        if subcommand not in _LOCAL_GIT_COMMANDS or any(part.startswith(("--remote", "--ext-diff")) for part in argv):
            _refuse_process(f"git {subcommand}")
        return argv, False
    if not re.fullmatch(r"python(\d+(\.\d+)?)?w?", program):
        _refuse_process(program)
    isolated, index = False, 1
    while index < len(argv) and argv[index].startswith("-") and argv[index][:2] not in ("-c", "-m", "-"):
        flag = argv[index]
        if flag.startswith("--"):
            index += 1
            continue
        if flag[:2] in ("-W", "-X"):
            index += 2 if len(flag) == 2 else 1
            continue
        letters = flag[1:]
        if "S" in letters:
            _refuse_process(f"{program} -S")  # without site initialisation the guard cannot load
        if "I" in letters or "E" in letters:
            isolated = True
            replacement = letters.replace("E", "").replace("I", "sP")
            if replacement:
                argv[index] = "-" + replacement
            else:
                del argv[index]
                continue
        index += 1
    return argv, isolated


def child_environment(environment, *, isolated: bool = False) -> dict[str, str]:
    """A child's environment with the guard switched on (isolated mode drops every other inherited Python setting)."""
    result = dict(environment)
    if isolated:
        for name in [n for n in result if n.upper().startswith("PYTHON") and n.upper() not in ("PYTHONUTF8", "PYTHONIOENCODING", "PYTHON_DOTENV_DISABLED")]:
            del result[name]
    paths = [p for p in result.get("PYTHONPATH", "").split(os.pathsep) if p and p != BOOTSTRAP]
    result["PYTHONPATH"] = os.pathsep.join([BOOTSTRAP, *paths])
    result[GUARD_ENV] = "1"
    if os.environ.get(LOG_ENV):
        result.setdefault(LOG_ENV, os.environ[LOG_ENV])
    return result


def _patch_processes() -> None:
    """Check every subprocess and hand the guard to the Python ones."""
    real_init = subprocess.Popen.__init__
    signature = inspect.signature(real_init)

    def __init__(self, *arguments, **keywords):
        """Popen, limited to guarded Python and local git."""
        bound = signature.bind(self, *arguments, **keywords)
        values = bound.arguments
        values["args"], isolated = checked_command(values["args"], shell=values.get("shell", False), executable=values.get("executable"))
        environment = values.get("env")
        values["env"] = child_environment(os.environ if environment is None else environment, isolated=isolated)
        real_init(*bound.args, **bound.kwargs)

    subprocess.Popen.__init__ = __init__


def self_check() -> None:
    """Prove the guard refuses an outside address, an outside name, a proxy request and an unknown program; raise RuntimeError otherwise."""
    before, _STATE["checking"] = len(ATTEMPTS), True
    failures = []
    try:
        # No probe here sends anything even if the guard is missing: connecting a UDP socket only sets its destination, and a numeric address is never looked up.
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            probe.connect(("192.0.2.1", 9))  # a documentation address
            failures.append("an outside connection succeeded")
        except OfflineViolation:
            pass
        except OSError:
            failures.append("an outside connection was attempted")
        finally:
            probe.close()
        try:
            socket.getaddrinfo("192.0.2.1", 443, flags=socket.AI_NUMERICHOST)
            failures.append("an outside name resolved")
        except socket.gaierror as exc:
            if MARKER not in str(exc):
                failures.append("an outside name lookup was attempted")
        if proxy_target(b"CONNECT offline-guard-check.invalid:443 HTTP/1.1\r\n") != "offline-guard-check.invalid":
            failures.append("a proxy request is not recognised")
        try:
            checked_command(["curl", "https://offline-guard-check.invalid"])
            failures.append("an unknown program is allowed")
        except PermissionError:
            pass
    finally:
        del ATTEMPTS[before:]
        _STATE["checking"] = False
    if failures:
        raise RuntimeError("the offline guard is not effective: " + "; ".join(failures))


def install() -> None:
    """Switch the guard on for this process and the processes it starts (safe to call more than once), then prove it works."""
    for name in [n for n in os.environ if n.upper().endswith("_PROXY")]:
        del os.environ[name]
    os.environ.update(child_environment(os.environ))
    os.environ["NO_PROXY"] = "*"
    if not _STATE["installed"]:
        _patch_sockets()
        _ignore_proxies()
        _patch_windows_asyncio()
        _patch_processes()
        sys.addaudithook(_audit)
        _STATE["installed"] = True
    self_check()


def scrub_environment(environment=None) -> list[str]:
    """Remove inherited Production-capable settings; returns the removed variable NAMES (never values)."""
    environment = os.environ if environment is None else environment
    removed = [n for n in environment if (n.upper().startswith(FORBIDDEN_PREFIXES) and n.upper() not in KEPT_TEST_INPUTS) or n.upper().endswith("_PROXY")]
    for name in removed:
        del environment[name]
    return sorted(removed)


def activate() -> list[str]:
    """Isolate this process: scrub the environment, set fake AWS settings, disable `.env`, install the guard. Call before importing application code."""
    removed = scrub_environment()
    os.environ.update(SAFE_VALUES)
    install()
    return removed


def environment_problems(environment=None, *, allowed: dict[str, str] | None = None) -> list[str]:
    """What still makes an environment unsafe, by variable NAME. `allowed` lists application settings the caller set on purpose, with their exact values."""
    environment = os.environ if environment is None else environment
    allowed = {**SAFE_VALUES, **(allowed or {})}
    problems = [f"{name} has a value this process did not set" for name, value in allowed.items() if environment.get(name) != value]
    for name in environment:
        upper = name.upper()
        if upper not in allowed and ((upper.startswith(FORBIDDEN_PREFIXES) and upper not in KEPT_TEST_INPUTS) or upper.endswith("_PROXY")):
            problems.append(f"{name} must not be set")
    problems += [f"{name} points at a file that exists" for name in ("AWS_CONFIG_FILE", "AWS_SHARED_CREDENTIALS_FILE") if os.path.exists(environment.get(name, ""))]
    return sorted(problems)

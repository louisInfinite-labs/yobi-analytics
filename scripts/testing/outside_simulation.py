"""A simulated outside world UNDERNEATH the offline guard, for tests (standard library only; never packaged into a Lambda).

It exists so that testing the guard is harmless: with offline_guard switched off or broken, nothing leaves the machine and no outside program runs. Every
lookup or connection to an outside host is answered with an error here, and `subprocess` starts only Python (which inherits this layer; `-I`/`-E`/`-S` are
refused) and a few read-only local `git` commands. It shares no code with offline_guard, and the guard's tests require the guard's own refusal message, so a
switched-off guard still fails them. Install it BEFORE the guard. Each simulated refusal is appended to CALLS and to the file OFFLINE_SIMULATION_LOG names.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import subprocess
import sys

SIM_ENV = "OFFLINE_SIMULATION"
LOG_ENV = "OFFLINE_SIMULATION_LOG"
MARKER = "simulated outside world: nothing was sent"
BOOTSTRAP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bootstrap")
READ_ONLY_GIT = frozenset({"archive", "cat-file", "diff", "hash-object", "log", "ls-files", "ls-tree", "merge-base", "rev-parse", "show", "status"})

_STATE = sys.__dict__.setdefault("_outside_simulation_state", {"installed": False, "calls": []})
CALLS: list[str] = _STATE["calls"]
_hostname = socket.gethostname


def _local(host) -> bool:
    """Whether a host means this machine."""
    if host is None:
        return True
    text = (host.decode("ascii", "replace") if isinstance(host, (bytes, bytearray)) else str(host)).strip().strip("[]").lower()
    if text in ("", "localhost") or text.endswith(".localhost"):
        return True
    try:
        address = ipaddress.ip_address(text.split("%")[0])
    except ValueError:
        return False
    address = getattr(address, "ipv4_mapped", None) or address
    return address.is_loopback or address.is_unspecified


def _note(entry: str) -> str:
    """Record one simulated refusal and return the message for it."""
    CALLS.append(entry)
    path = os.environ.get(LOG_ENV)
    if path:
        try:
            with open(path, "a", encoding="utf-8") as log:
                log.write(f"{os.getpid()}\t{entry}\t{os.environ.get('PYTEST_CURRENT_TEST', '')}\n")
        except OSError:
            pass
    return f"{MARKER} ({entry})"


def _internet(sock) -> bool:
    """Whether a socket could leave the machine."""
    return sock.family in (socket.AF_INET, socket.AF_INET6)


def _replace_sockets() -> None:
    """Connections, datagrams and lookups to outside hosts end here."""
    base = socket.socket
    real_connect, real_connect_ex, real_sendto = base.connect, base.connect_ex, base.sendto

    def connect(self, address):
        """connect(), simulated for outside hosts."""
        if _internet(self) and not _local(address[0]):
            raise OSError(_note(f"connect {address[0]}"))
        return real_connect(self, address)

    def connect_ex(self, address):
        """connect_ex(), simulated for outside hosts."""
        if _internet(self) and not _local(address[0]):
            _note(f"connect_ex {address[0]}")
            return 111
        return real_connect_ex(self, address)

    def sendto(self, data, *arguments):
        """sendto(), simulated for outside hosts."""
        if _internet(self) and arguments and not _local(arguments[-1][0]):
            raise OSError(_note(f"sendto {arguments[-1][0]}"))
        return real_sendto(self, data, *arguments)

    base.connect, base.connect_ex, base.sendto = connect, connect_ex, sendto
    for name in ("getaddrinfo", "gethostbyname", "gethostbyname_ex", "gethostbyaddr"):
        def lookup(host, *arguments, _real=getattr(socket, name), **keywords):
            if not _local(host) and str(host).lower() != _hostname().lower():
                raise socket.gaierror(-2, _note(f"dns {host}"))
            return _real(host, *arguments, **keywords)

        setattr(socket, name, lookup)
    if sys.platform == "win32":
        from asyncio import windows_events

        proactor = windows_events.IocpProactor
        real_proactor_connect, real_proactor_sendto = proactor.connect, proactor.sendto

        def proactor_connect(self, conn, address):
            """Windows asyncio connect, simulated for outside hosts."""
            if _internet(conn) and not _local(address[0]):
                raise OSError(_note(f"connect {address[0]}"))
            return real_proactor_connect(self, conn, address)

        def proactor_sendto(self, conn, buf, flags=0, addr=None):
            """Windows asyncio sendto, simulated for outside hosts."""
            if addr is not None and _internet(conn) and not _local(addr[0]):
                raise OSError(_note(f"sendto {addr[0]}"))
            return real_proactor_sendto(self, conn, buf, flags, addr)

        proactor.connect, proactor.sendto = proactor_connect, proactor_sendto


def _child(args, executable, environment, shell):
    """The environment to start a child with, or PermissionError: only Python (with this layer) and read-only local git are ever really started."""
    if shell:
        if isinstance(args, str) and args.strip().lower() == "ver" and not executable:  # platform.system() on Windows
            return environment
        raise PermissionError(_note("process a shell command"))
    argv = [os.fsdecode(part) for part in ([args] if isinstance(args, (str, bytes, os.PathLike)) else args)]
    program = os.path.basename(os.fsdecode(executable or argv[0])).lower().removesuffix(".exe")
    if program == "git":
        index = 1
        while index < len(argv) and argv[index].startswith("-"):
            index += 2 if argv[index] in ("-C", "-c") else 1
        subcommand = argv[index] if index < len(argv) else ""
        if subcommand not in READ_ONLY_GIT or any(part.startswith(("--remote", "--ext-diff")) for part in argv):
            raise PermissionError(_note(f"process git {subcommand}"))
        return environment
    if not re.fullmatch(r"python(\d+(\.\d+)?)?w?", program):
        raise PermissionError(_note(f"process {program}"))
    for flag in argv[1:]:
        if not flag.startswith("-") or flag[:2] in ("-c", "-m", "-"):
            break
        if not flag.startswith("--") and flag[:2] not in ("-W", "-X") and set("IES") & set(flag[1:]):
            raise PermissionError(_note(f"process python {flag}"))
    result = dict(os.environ if environment is None else environment)
    result[SIM_ENV] = "1"
    paths = [p for p in result.get("PYTHONPATH", "").split(os.pathsep) if p]
    if BOOTSTRAP not in paths:
        result["PYTHONPATH"] = os.pathsep.join([*paths, BOOTSTRAP])
    return result


def _replace_processes() -> None:
    """Every subprocess passes through the check above, after whatever the guard did to it."""
    real = subprocess.Popen._execute_child

    def execute_child(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env, startupinfo, creationflags, shell, *rest):
        """Popen's launch step, limited to what is harmless."""
        env = _child(args, executable, env, shell)
        return real(self, args, executable, preexec_fn, close_fds, pass_fds, cwd, env, startupinfo, creationflags, shell, *rest)

    subprocess.Popen._execute_child = execute_child


def install() -> None:
    """Put the simulated outside world in place for this process and the Python processes it starts (safe to call more than once)."""
    os.environ[SIM_ENV] = "1"
    paths = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if p]
    if BOOTSTRAP not in paths:
        os.environ["PYTHONPATH"] = os.pathsep.join([*paths, BOOTSTRAP])
    if not _STATE["installed"]:
        _replace_sockets()
        _replace_processes()
        _STATE["installed"] = True

"""cotf-brokerd: the privsep broker as its own process (P2-1).

Today the credential broker (`broker.py`), the command broker
(`commands.py`) and the permission service (`permissions.py`) all live
inside the frontend daemon, so anything that compromises that process --
or merely reads its memory -- reaches every credential it holds. This
module moves the *decision and injection* side behind a process
boundary: a small standalone daemon (`cotf-brokerd`) that owns the
credentials and answers a fixed allowlist of operations over a Unix
domain socket. The frontend keeps only a socket path and a token; it
never sees a credential value, and killing brokerd revokes every
capability at once.

Transport and caller authentication
-----------------------------------
* Socket at ``<data_dir>/brokerd/brokerd.sock``; the directory is
  created ``0700`` and the socket chmodded ``0600``. A sandboxed agent
  must additionally be denied the data dir by its jail profile -- file
  permissions alone do not stop a same-uid agent, which is why the
  token below exists and why the socket must stay out of every sandbox
  allowlist.
* Caller uid is taken from the kernel, never from the request: Linux
  ``SO_PEERCRED``, macOS ``getpeereid(2)`` via ctypes. **The macOS path
  is written but untested** (this was developed and verified on Linux);
  if neither mechanism yields a uid, the caller is admitted on the
  token alone and that degradation is logged at WARNING on every
  connection.
* A bearer token is always required: ``serve()`` refuses to start
  without one and ``authorize`` refuses every caller when none is
  configured, same-uid included -- the socket is reachable by any
  same-uid process the jail lets near it, so uid alone never
  authenticates. ``main()`` generates a fresh token per start and
  writes it to ``<data_dir>/brokerd/token`` (``0600``) for the frontend
  to read, after the socket has bound. A peer uid outside
  ``allowed_uids`` is refused even with a valid token, and a bad token
  is refused even from an allowed uid. Every refusal is logged with
  the peer uid/pid and the op, never with the supplied token.

Protocol: JSON lines, one request object per line,
``{"op": ..., "args": {...}, "token": "..."}``, one response object per
line, ``{"ok": true, "result": {...}}`` or
``{"ok": false, "error": {"code": ..., "message": ...}}``. The op
allowlist is closed: ``ping``, ``credential_route``, ``command_run``,
``approval_decide``, ``pid_identity``, ``broker_routes``,
``broker_mint``, ``broker_revoke``. Anything else is refused.

Frontend migration (``broker.privsep: enforce``, the default): the
frontend spawns this daemon as a child (``spawn_brokerd``), brokerd
hosts the HTTP credential broker (``broker.Broker`` with the default
keychain/codex/env routes) inside its own process, and the frontend
holds only a ``RemoteBroker`` handle: placeholder route templates
(``/_session/__cotf_placeholder__/<prefix>``, not a usable capability),
the brokerd client token, and per-turn URLs minted/revoked over the
socket. Command execution and approval grant state likewise live here;
the frontend's loopback HTTP shim endpoint only forwards. The operator
question itself (Slack/Telegram card) stays in the frontend, which
records the answer back through ``approval_decide`` phase=record, so a
grant is brokerd state, not frontend memory. Route-scope widening
inside the hosted HTTP broker has no operator channel on this side and
fails closed (403) instead of asking. ``broker.privsep: legacy`` is
the explicit opt-out that keeps the brokers in the frontend process.

Operations
----------
``credential_route``
    Brokerd holds the credential (macOS keychain item, or an env var
    resolved from its own environment merged with ``<data_dir>/.env``),
    injects it into the upstream request, performs the request itself
    and returns only the upstream status/headers/body. The caller names
    a configured *route*, never a URL, so it cannot aim the credential
    at an arbitrary host. Caller-supplied auth headers are stripped,
    redirects are not followed (a redirect could carry the injected
    header to another host), and if the upstream echoes the credential
    back in its body or headers it is redacted before returning.
``command_run``
    Runs an allowlisted CLI with brokerd's environment. The argv policy
    is the existing one -- `commands.allowed_command` and
    `commands.refuses_readback` over `commands.ShimmedTool` -- reused
    rather than reimplemented, because a second copy of the readback
    rules is how a bypass is born. Execution is *not* delegated to
    `commands.CommandBroker._run`: that method is welded to the
    loopback HTTP transport, per-turn workspace tokens and sandbox
    profiles, none of which exist on this side of the boundary.
    Integration point: when the frontend migrates, its shims should
    call `BrokerdClient.command_run` and `CommandBroker` keeps only
    shim generation; the workspace binding it does today must then be
    expressed as ``workspace_roots`` here (cwd outside every root is
    refused) plus whatever per-turn scoping the caller still enforces
    before asking.
``approval_decide``
    The `permissions.PermissionService.decide` shape over the socket:
    ``{tool_name, input, tool_use_id, source}`` in,
    ``{behavior: "allow"|"deny", message, subject, scope}`` out. If a
    PermissionService (or any object with an async ``decide(call,
    source)``) is injected it makes the decision; otherwise brokerd
    mirrors the service's own rules -- a ``cotf``-sourced call below
    the ask threshold is allowed, everything else fails closed because
    no operator channel is attached. Every decision is recorded
    (in memory, and appended to ``decisions.jsonl`` when configured).
``pid_identity``
    Snapshot or verify a pid's cmdline and start time, so the TUI can
    confirm the process it is about to kill is still the daemon it
    recorded and not an innocent process that reused the pid. Linux
    reads ``/proc``; other platforms fall back to ``ps`` (untested on
    macOS). Verification fails closed: a mismatch or an unreadable
    process is ``ok: false`` with a reason, never an exception the
    caller might treat as "probably fine".

This module deliberately imports the rest of the package lazily, inside
the ops that need it, so brokerd starts (and ``ping``/``pid_identity``
answer) even if frontend configuration is broken.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import contextlib
import ctypes
import hmac
import json
import logging
import math
import os
import secrets
import shutil
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_on_the_fly import git_guard
from claude_on_the_fly.approvals import QuotaTracker

logger = logging.getLogger(__name__)

SOCKET_DIRNAME = "brokerd"
SOCKET_FILENAME = "brokerd.sock"
TOKEN_FILENAME = "token"
DECISIONS_FILENAME = "decisions.jsonl"

OPS = frozenset(
    {
        "ping",
        "credential_route",
        "command_run",
        "approval_decide",
        "pid_identity",
        "broker_routes",
        "broker_mint",
        "broker_revoke",
    }
)

# The frontend's route template carries this instead of a capability:
# it names the route so scoped_url can ask brokerd to mint the real
# per-turn token, and it is worthless if it leaks.
PLACEHOLDER_TOKEN = "__cotf_placeholder__"

# One JSON line per request. Credential bodies (a long conversation, an
# image) are the big case; 8 MiB of base64 is ~6 MiB of body. Larger
# payloads belong on the existing streaming broker, not this socket.
MAX_LINE_BYTES = 8 << 20
_MAX_OUTPUT_BYTES = 256 << 10
_DEFAULT_COMMAND_TIMEOUT = 30.0
_MAX_COMMAND_TIMEOUT = 120.0
_UPSTREAM_TIMEOUT = 60.0
# credential_route response cap: the body crosses back base64 in one
# socket line, so an unbounded upstream body is a memory/line pin.
_MAX_UPSTREAM_BYTES = 16 << 20

# Caller-supplied auth headers stripped before forwarding, mirroring
# broker.py: brokerd injects its own credential and a caller-embedded
# key must never reach upstream.
_STRIP_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "anthropic-api-key",
        "openai-api-key",
        "api-key",
        "x-goog-api-key",
        "host",
        "content-length",
        "connection",
        "transfer-encoding",
    }
)
# Response headers that must not cross back: framing the socket protocol
# owns, plus anything that could carry a credential back to the caller.
_STRIP_RESPONSE_HEADERS = frozenset(
    {"content-length", "transfer-encoding", "connection", "set-cookie"}
)

# Environment a brokered command starts from. Deliberately tiny: the
# tool's own credential lives on disk under $HOME (that is the point of
# brokering it), and brokerd's environment holds API keys that must not
# leak into a subprocess the agent chose the argv for. A tool may name
# extra variables via ShimmedTool.env_passthrough.
_ESSENTIAL_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "USER",
    "LOGNAME",
    "SHELL",
)


class BrokerdError(Exception):
    """A refused or failed brokerd request, with a stable error code."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class PeerCredentials:
    """Who the kernel says is on the other end of the socket."""

    pid: int | None
    uid: int | None
    gid: int | None
    # "so_peercred" | "getpeereid" | "unavailable"
    mechanism: str


def peer_credentials(conn: socket.socket) -> PeerCredentials:
    """The connecting process's pid/uid/gid, from the kernel.

    Linux: ``SO_PEERCRED`` returns ``struct ucred {pid_t, uid_t, gid_t}``.
    macOS has no SO_PEERCRED; ``getpeereid(2)`` gives uid/gid (no pid).
    The macOS branch is untested -- it was written against the man page
    on a Linux host -- so it fails soft to ``unavailable`` rather than
    raising, and the caller then relies on the token alone.
    """
    if sys.platform.startswith("linux") and hasattr(socket, "SO_PEERCRED"):
        try:
            raw = conn.getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("iII")
            )
            pid, uid, gid = struct.unpack("iII", raw)
            return PeerCredentials(pid=pid, uid=uid, gid=gid, mechanism="so_peercred")
        except OSError:
            logger.exception("brokerd: SO_PEERCRED failed")
            return PeerCredentials(None, None, None, "unavailable")
    if sys.platform == "darwin":  # pragma: no cover - untested on macOS
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            uid = ctypes.c_uint32()
            gid = ctypes.c_uint32()
            rc = libc.getpeereid(conn.fileno(), ctypes.byref(uid), ctypes.byref(gid))
            if rc != 0:
                raise OSError(ctypes.get_errno(), "getpeereid failed")
            return PeerCredentials(
                pid=None, uid=uid.value, gid=gid.value, mechanism="getpeereid"
            )
        except (OSError, AttributeError):
            logger.exception("brokerd: getpeereid failed")
            return PeerCredentials(None, None, None, "unavailable")
    return PeerCredentials(None, None, None, "unavailable")


@dataclass(frozen=True)
class CredentialRoute:
    """One upstream brokerd may call with an injected credential.

    The caller names the route and a path tail; the upstream origin,
    the header and the credential source are operator configuration
    that never crosses the socket. ``secret`` exists for tests and for
    embedders that already hold the value; production routes should
    name ``keychain_service`` or ``env_var`` so the value is read at
    request time and never sits in a config object that might be
    logged. ``repr`` never shows it either way.
    """

    name: str
    upstream: str
    header: str
    value_prefix: str = ""
    keychain_service: str = ""
    env_var: str = ""
    secret: str = field(default="", repr=False)
    methods: frozenset[str] = frozenset({"GET", "POST"})
    # Exact path tails ("/v1/messages") the route may reach. Empty
    # means any tail under the upstream origin.
    allowed_tails: frozenset[str] = frozenset()
    # Query keys the route may carry. None = unrestricted only when the
    # route is otherwise unscoped; a route with allowed_tails and no
    # query policy carries no query string at all, because a query key
    # can widen a scoped call (`?admin=true`) past the tail check.
    allowed_query_keys: frozenset[str] | None = None
    # Plain-http upstreams are refused unless the operator opts in
    # (a local model server). The credential would otherwise cross
    # the network in cleartext on brokerd's say-so.
    allow_insecure_upstream: bool = False


# (method, url, headers, body, timeout) -> (status, headers, body)
UpstreamTransport = Callable[
    [str, str, Mapping[str, str], bytes, float],
    tuple[int, Mapping[str, str], bytes],
]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: following one could carry the injected
    credential header to a host the route never named. The 3xx is
    returned to the caller as the upstream's answer."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes,
    timeout: float,
) -> tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(
        url, data=body or None, headers=dict(headers), method=method
    )
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            return (
                response.status,
                dict(response.headers.items()),
                response.read(_MAX_UPSTREAM_BYTES + 1),
            )
    except urllib.error.HTTPError as exc:
        # A 4xx/5xx is still the upstream's answer, not a broker failure.
        return exc.code, dict(exc.headers.items()), exc.read(_MAX_UPSTREAM_BYTES + 1)


@dataclass
class BrokerdConfig:
    """Everything brokerd needs, injected by main() or by a test."""

    data_dir: Path
    socket_path: Path | None = None
    token: str = field(default="", repr=False)
    allowed_uids: frozenset[int] | None = None  # None = brokerd's own uid
    routes: Mapping[str, CredentialRoute] = field(default_factory=dict)
    # commands.ShimmedTool tuple; None = load_tools() at first use.
    tools: Sequence[Any] | None = None
    # Directories a command_run cwd may sit in. Empty = only data_dir.
    workspace_roots: tuple[Path, ...] = ()
    # Object with async decide(ToolCall, source) -> (bool, str), e.g. a
    # permissions.PermissionService. None = fail closed (see module doc).
    approval_service: Any | None = None
    # Sync alternative: record dict -> bool. Used only when no service.
    approval_handler: Callable[[dict[str, Any]], bool] | None = None
    upstream_transport: UpstreamTransport = _urllib_transport
    command_timeout: float = _DEFAULT_COMMAND_TIMEOUT
    # Append approval decisions here as JSON lines (0600). None = memory only.
    decisions_path: Path | None = None
    environ: Mapping[str, str] | None = None  # None = os.environ
    # How long a connection may take to deliver one request line before
    # it is dropped. Bounds slowloris pins; the op itself (an approval
    # wait) is not under this clock.
    connection_read_timeout_seconds: float = 30.0
    # The hosted HTTP credential broker (broker.Broker), started by the
    # embedding process. None = no credential routes hosted; the
    # broker_routes/mint/revoke ops then report/refuse accordingly.
    http_broker: Any | None = None
    # Bounds on brokerd's own state and concurrency (D03/D05): the
    # in-memory decision ring, the decisions.jsonl size before rotation
    # (two rotated files kept, so total on disk is ~3x this), pending
    # operator asks, concurrent command_run executions, and socket
    # handler threads. Excess fails closed, never queues unboundedly.
    decisions_max_records: int = 1000
    decisions_max_bytes: int = 8 << 20
    max_pending_asks: int = 256
    max_concurrent_commands: int = 4
    max_threads: int = 32

    @property
    def resolved_socket_path(self) -> Path:
        return self.socket_path or self.data_dir / SOCKET_DIRNAME / SOCKET_FILENAME

    @property
    def resolved_allowed_uids(self) -> frozenset[int]:
        if self.allowed_uids is not None:
            return self.allowed_uids
        return frozenset({os.getuid()}) if hasattr(os, "getuid") else frozenset()


def default_data_dir(env: Mapping[str, str] | None = None) -> Path:
    """`COTF_DATA_DIR` or ~/.claude-on-the-fly, as agent.data_dir_from.

    Duplicated in one line rather than imported: agent.py pulls in the
    sandbox and backend stack, and brokerd's whole point is to start
    without the frontend.
    """
    resolved = os.environ if env is None else env
    return Path(resolved.get("COTF_DATA_DIR") or Path.home() / ".claude-on-the-fly")


# --------------------------------------------------------------------------
# pid identity
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class PidIdentity:
    pid: int
    cmdline: str
    # Epoch seconds the process started, when the platform reports it.
    start_time: float | None
    uid: int | None


def _linux_pid_identity(pid: int) -> PidIdentity:
    proc = Path("/proc") / str(pid)
    raw_cmdline = (proc / "cmdline").read_bytes()
    cmdline = raw_cmdline.replace(b"\0", b" ").decode("utf-8", "replace").strip()
    if not cmdline:
        # Kernel threads and zombies have no cmdline; neither is a
        # daemon the TUI should be killing.
        raise ProcessLookupError(f"pid {pid} has no cmdline (zombie or kernel thread)")
    # /proc/<pid>/stat field 22 is starttime in clock ticks since boot.
    # comm (field 2) may contain spaces and parens, so split after the
    # last ')': the remainder starts at field 3.
    stat = (proc / "stat").read_text()
    fields = stat[stat.rindex(")") + 2 :].split()
    start_ticks = int(fields[22 - 3])
    boot_time = None
    for line in Path("/proc/stat").read_text().splitlines():
        if line.startswith("btime "):
            boot_time = int(line.split()[1])
            break
    ticks_per_second = os.sysconf("SC_CLK_TCK")
    start_time = (
        boot_time + start_ticks / ticks_per_second if boot_time is not None else None
    )
    return PidIdentity(
        pid=pid, cmdline=cmdline, start_time=start_time, uid=proc.stat().st_uid
    )


def _ps_pid_identity(pid: int) -> PidIdentity:  # pragma: no cover - non-Linux
    """`ps` fallback (macOS/BSD). Untested on macOS; fails closed."""
    proc = subprocess.run(
        ["ps", "-p", str(pid), "-o", "uid=,lstart=,command="],
        capture_output=True,
        text=True,
        timeout=10,
    )
    line = proc.stdout.strip()
    if proc.returncode != 0 or not line:
        raise ProcessLookupError(f"pid {pid} not found via ps")
    parts = line.split(None, 6)
    # uid, then lstart's five fields (Www Mmm dd hh:mm:ss yyyy), then command.
    if len(parts) < 7:
        raise ProcessLookupError(f"pid {pid}: unparseable ps output")
    uid = int(parts[0])
    start_time = time.mktime(
        time.strptime(" ".join(parts[1:6]), "%a %b %d %H:%M:%S %Y")
    )
    return PidIdentity(pid=pid, cmdline=parts[6], start_time=start_time, uid=uid)


def pid_identity(pid: int) -> PidIdentity:
    """Snapshot a process's cmdline/start time. Raises ProcessLookupError."""
    if pid <= 0:
        raise ProcessLookupError(f"invalid pid {pid}")
    if sys.platform.startswith("linux"):
        try:
            return _linux_pid_identity(pid)
        except FileNotFoundError:
            raise ProcessLookupError(f"pid {pid} does not exist") from None
    return _ps_pid_identity(pid)


def _validated_tail(route: CredentialRoute, tail: object) -> tuple[str, str]:
    """(tail to send upstream, decoded path) or raise BrokerdError.

    The tail is judged *after* percent-decoding, repeatedly: the upstream
    server decodes too, so `%2e%2e` is `..` and `%2f` is a path separator
    to everything that matters, and checking the raw spelling let both
    walk out of the route's scope (and out of the upstream base path).
    Backslashes are refused outright -- some upstreams treat them as
    separators, so a tail containing one has two readings. The query
    string is scoped with the path: when the route names allowed tails,
    query keys must be named in `allowed_query_keys` (default: none),
    because a key can widen a scoped call past the tail check.
    """
    if not isinstance(tail, str) or not tail:
        raise BrokerdError("bad_request", "path must be an absolute path tail")
    if "\\" in tail or "#" in tail or any(ord(ch) <= 0x20 for ch in tail):
        raise BrokerdError("bad_request", "path must be an absolute path tail")
    split = urllib.parse.urlsplit(tail)
    if split.scheme or split.netloc or not split.path.startswith("/"):
        raise BrokerdError("bad_request", "path must be an absolute path tail")
    decoded = split.path
    for _ in range(4):
        unquoted = urllib.parse.unquote(decoded)
        if unquoted == decoded:
            break
        decoded = unquoted
    else:
        raise BrokerdError("bad_request", "path is encoded too deeply")
    if (
        not decoded.startswith("/")
        or decoded.startswith("//")
        or "\\" in decoded
        or any(ord(ch) <= 0x20 for ch in decoded)
        or any(segment in (".", "..") for segment in decoded.split("/"))
    ):
        raise BrokerdError("bad_request", "path must be an absolute path tail")
    # An encoded separator changes the segment structure the scope check
    # sees versus the one upstream routes on; refuse rather than guess.
    lowered = split.path.lower()
    if "%2f" in lowered or "%5c" in lowered or "%2e" in lowered:
        raise BrokerdError("bad_request", "path must not encode separators or dots")
    if route.allowed_tails and decoded not in route.allowed_tails:
        raise BrokerdError(
            "path_not_allowed", f"{decoded} is not allowed on route {route.name!r}"
        )
    query_keys = {key for key, _ in urllib.parse.parse_qsl(split.query)}
    allowed_query = route.allowed_query_keys
    if allowed_query is None and route.allowed_tails:
        allowed_query = frozenset()
    if allowed_query is not None and not query_keys <= allowed_query:
        raise BrokerdError(
            "path_not_allowed",
            f"query key(s) {sorted(query_keys - allowed_query)} not allowed "
            f"on route {route.name!r}",
        )
    return tail, decoded


def _run_capped(
    argv: list[str],
    *,
    cwd: str,
    env: Mapping[str, str],
    stdin_data: bytes,
    timeout: float,
) -> tuple[int, bytes, bytes, bool, bool]:
    """Run argv, streaming output under a cap. (rc, out, err, truncated, timed_out)

    `subprocess.run(capture_output=True)` buffers *all* output before the
    cap is applied, so a tool printing gigabytes pins that much brokerd
    memory -- the cap existed only in the response. Here each stream is
    drained in chunks on its own thread, keeping the first
    _MAX_OUTPUT_BYTES and discarding (but still draining, so the child
    never blocks on a full pipe) the rest. Timeout kills the whole
    process group, not just the leader a shell wrapper may have forked.
    """
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    kept: dict[str, bytearray] = {"stdout": bytearray(), "stderr": bytearray()}
    truncated = {"stdout": False, "stderr": False}

    def drain(name: str, stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    return
                room = _MAX_OUTPUT_BYTES - len(kept[name])
                if room > 0:
                    kept[name] += chunk[:room]
                if len(chunk) > room:
                    truncated[name] = True
        except (OSError, ValueError):
            return

    def feed() -> None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(stdin_data)
            proc.stdin.close()
        except (BrokenPipeError, OSError, ValueError):
            pass

    threads = [
        threading.Thread(target=drain, args=("stdout", proc.stdout), daemon=True),
        threading.Thread(target=drain, args=("stderr", proc.stderr), daemon=True),
        threading.Thread(target=feed, daemon=True),
    ]
    for thread in threads:
        thread.start()
    timed_out = False
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(ProcessLookupError, PermissionError, OSError):
            os.killpg(proc.pid, signal.SIGKILL)
        rc = proc.wait()
    for thread in threads:
        thread.join(timeout=5)
    return (
        rc,
        bytes(kept["stdout"]),
        bytes(kept["stderr"]),
        truncated["stdout"] or truncated["stderr"],
        timed_out,
    )


# --------------------------------------------------------------------------
# The daemon
# --------------------------------------------------------------------------


class Brokerd:
    """Dispatches allowlisted ops. Transport-independent; see serve()."""

    def __init__(self, config: BrokerdConfig) -> None:
        self.config = config
        self.decisions: collections.deque[dict[str, Any]] = collections.deque(
            maxlen=max(1, config.decisions_max_records)
        )
        self._command_semaphore = threading.BoundedSemaphore(
            max(1, config.max_concurrent_commands)
        )
        # Policy quota counting for command entries: brokerd is the
        # executor in privsep mode, so it charges (the frontend does
        # not, or one execution would count twice).
        self._quota = QuotaTracker()
        self._decisions_lock = threading.Lock()
        self._tools_cache: dict[str, Any] | None = None
        # Approval grants recorded through approval_decide phase=record:
        # (subject, scope) -> expiry epoch. Grant state lives here, not
        # in the frontend that asked the operator.
        # (identity, subject, scope) -> expiry. Identity binds a grant
        # to the session/workspace that asked: a grant minted for one
        # workspace must not authorise the same subject in another.
        self._grants: dict[tuple[str, str, str], float] = {}
        # Pending operator asks issued by phase=precheck: nonce ->
        # (grant_key, tool_use_id, expiry). phase=record must present
        # the nonce, so a caller cannot mint a grant without a prior
        # precheck that actually reached the ask branch, and a nonce
        # is single-use (replay cannot re-grant after revocation).
        self._pending_asks: dict[str, tuple[tuple[str, str, str], str, float]] = {}
        # nonce -> grant TTL bound at precheck. The record phase does not
        # get to choose (or widen) the lifetime of the grant it records:
        # the TTL the operator's card was issued under is the TTL stored.
        self._pending_ttls: dict[str, float] = {}

    # -- authentication ----------------------------------------------------

    def authorize(self, peer: PeerCredentials, token: object, op: str) -> None:
        """Raise BrokerdError unless this caller may use brokerd at all.

        Both factors, always: an allowed peer uid *and* the bearer token.
        Same-uid is not authentication -- a sandboxed agent runs as the
        same uid, and socket permissions do not distinguish it from the
        frontend. With no token configured nobody is authorised, which
        makes a tokenless embedder fail closed instead of open.
        """
        if peer.uid is not None:
            if peer.uid not in self.config.resolved_allowed_uids:
                logger.warning(
                    "brokerd: REFUSE op=%s from uid=%s pid=%s (uid not allowed)",
                    op,
                    peer.uid,
                    peer.pid,
                )
                raise BrokerdError("unauthorized", "caller uid is not allowed")
        else:
            logger.warning(
                "brokerd: peer credentials unavailable (%s); op=%s must "
                "authenticate on token + socket permissions only",
                peer.mechanism,
                op,
            )
        if not self.config.token:
            logger.warning(
                "brokerd: REFUSE op=%s from uid=%s pid=%s (no token configured; "
                "brokerd requires one)",
                op,
                peer.uid,
                peer.pid,
            )
            raise BrokerdError("unauthorized", "brokerd requires a token")
        supplied = token if isinstance(token, str) else ""
        if not hmac.compare_digest(
            supplied.encode("utf-8", "backslashreplace"),
            self.config.token.encode("utf-8", "backslashreplace"),
        ):
            logger.warning(
                "brokerd: REFUSE op=%s from uid=%s pid=%s (bad token)",
                op,
                peer.uid,
                peer.pid,
            )
            raise BrokerdError("unauthorized", "bad or missing token")

    def handle(self, request: object, peer: PeerCredentials) -> dict[str, Any]:
        """One parsed request object -> one response object. Never raises."""
        try:
            if not isinstance(request, dict):
                raise BrokerdError("bad_request", "request must be a JSON object")
            op = request.get("op")
            if not isinstance(op, str) or op not in OPS:
                logger.warning(
                    "brokerd: REFUSE unknown op=%r from uid=%s pid=%s",
                    op,
                    peer.uid,
                    peer.pid,
                )
                raise BrokerdError("unknown_op", f"op {op!r} is not allowlisted")
            args = request.get("args") or {}
            if not isinstance(args, dict):
                raise BrokerdError("bad_request", "args must be an object")
            self.authorize(peer, request.get("token"), op)
            handler = getattr(self, f"_op_{op}")
            return {"ok": True, "result": handler(args, peer)}
        except BrokerdError as exc:
            return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
        except Exception:
            logger.exception("brokerd: internal error handling request")
            return {
                "ok": False,
                "error": {"code": "internal", "message": "internal brokerd error"},
            }

    # -- ops ---------------------------------------------------------------

    def _op_ping(self, args: dict[str, Any], peer: PeerCredentials) -> dict[str, Any]:
        return {
            "pong": True,
            "pid": os.getpid(),
            "uid": os.getuid() if hasattr(os, "getuid") else None,
            "peer_uid": peer.uid,
            "peer_mechanism": peer.mechanism,
            "ops": sorted(OPS),
        }

    def _route_secret(self, route: CredentialRoute) -> str:
        if route.secret:
            return route.secret
        if route.keychain_service:
            from claude_on_the_fly import broker

            try:
                return broker.read_keychain(route.keychain_service)
            except KeyError as exc:
                raise BrokerdError(
                    "credential_unavailable",
                    f"route {route.name!r}: keychain item unavailable",
                ) from exc
        if route.env_var:
            environ = self.config.environ
            if environ is None:
                # brokerd's own environment merged with data_dir/.env,
                # file winning -- the same answer the spawn path gives
                # a daemon (see envfile.py).
                from claude_on_the_fly import envfile

                environ = envfile.merged(self.config.data_dir / ".env")
            value = environ.get(route.env_var, "")
            if value:
                return value
            raise BrokerdError(
                "credential_unavailable",
                f"route {route.name!r}: env var {route.env_var} is not set",
            )
        raise BrokerdError(
            "credential_unavailable",
            f"route {route.name!r} has no credential source configured",
        )

    def _op_credential_route(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        name = str(args.get("route") or "")
        route = self.config.routes.get(name)
        if route is None:
            logger.warning(
                "brokerd: REFUSE credential_route %r from uid=%s (no such route)",
                name,
                peer.uid,
            )
            raise BrokerdError("unknown_route", f"route {name!r} is not configured")
        method = str(args.get("method") or "GET").upper()
        if method not in route.methods:
            raise BrokerdError(
                "method_not_allowed", f"{method} is not allowed on route {name!r}"
            )
        tail, tail_path = _validated_tail(route, args.get("path") or "/")
        upstream = urllib.parse.urlsplit(route.upstream)
        if upstream.scheme not in ("https", "http") or not upstream.hostname:
            raise BrokerdError("bad_route", f"route {name!r} upstream is not a URL")
        if upstream.scheme == "http" and not route.allow_insecure_upstream:
            raise BrokerdError(
                "bad_route",
                f"route {name!r} upstream is plain http; refusing to send a "
                "credential over it",
            )
        from claude_on_the_fly import broker

        if broker.blocked_host(upstream.hostname) and not route.allow_insecure_upstream:
            raise BrokerdError(
                "bad_route", f"route {name!r} upstream host is in a blocked range"
            )
        body = b""
        if args.get("body_b64"):
            try:
                body = base64.b64decode(str(args["body_b64"]), validate=True)
            except ValueError:
                raise BrokerdError(
                    "bad_request", "body_b64 is not valid base64"
                ) from None
        elif args.get("body") is not None:
            body = str(args["body"]).encode()
        headers: dict[str, str] = {}
        raw_headers = args.get("headers") or {}
        if not isinstance(raw_headers, dict):
            raise BrokerdError("bad_request", "headers must be an object")
        for key, value in raw_headers.items():
            if str(key).lower() in _STRIP_REQUEST_HEADERS:
                logger.warning(
                    "brokerd: stripped caller-supplied header %s on route %s",
                    key,
                    name,
                )
                continue
            if str(key).lower() == route.header.lower():
                continue
            headers[str(key)] = str(value)
        secret = self._route_secret(route)
        headers[route.header] = f"{route.value_prefix}{secret}"
        url = route.upstream.rstrip("/") + tail
        # Route, method and tail only: never the header value, never the
        # query string (callers put tokens there).
        logger.info(
            "brokerd: credential_route %s %s %s (uid=%s)",
            name,
            method,
            tail_path,
            peer.uid,
        )
        try:
            status, resp_headers, resp_body = self.config.upstream_transport(
                method, url, headers, body, _UPSTREAM_TIMEOUT
            )
        except Exception as exc:
            logger.warning(
                "brokerd: credential_route %s upstream failed: %s",
                name,
                type(exc).__name__,
            )
            raise BrokerdError(
                "upstream_error", f"upstream request failed ({type(exc).__name__})"
            ) from None
        if len(resp_body) > _MAX_UPSTREAM_BYTES:
            raise BrokerdError(
                "upstream_error", "upstream response exceeds the broker cap"
            )
        # The credential must not cross back even if the upstream echoes
        # it (a debug endpoint reflecting headers is the classic case).
        if secret:
            resp_body = resp_body.replace(secret.encode(), b"<redacted>")
        clean_headers = {
            str(k): str(v).replace(secret, "<redacted>") if secret else str(v)
            for k, v in resp_headers.items()
            if str(k).lower() not in _STRIP_RESPONSE_HEADERS
        }
        return {
            "status": status,
            "headers": clean_headers,
            "body_b64": base64.b64encode(resp_body).decode(),
        }

    def _tools(self) -> dict[str, Any]:
        if self._tools_cache is None:
            from claude_on_the_fly import commands

            tools = self.config.tools
            if tools is None:
                tools = commands.load_tools()
            self._tools_cache, absent = commands.installed(tuple(tools))
            if absent:
                logger.info("brokerd: tools not on PATH: %s", ", ".join(absent))
        return self._tools_cache

    def _op_command_run(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:

        name = str(args.get("tool") or "")
        tool = self._tools().get(name)
        if tool is None:
            logger.warning(
                "brokerd: REFUSE command_run %r from uid=%s (not a brokered tool)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": f"[brokerd] {name!r} is not brokered.\n",
                "rc": 127,
                "refused": True,
            }
        raw_argv = args.get("argv") or []
        if not isinstance(raw_argv, list) or not all(
            isinstance(item, str) for item in raw_argv
        ):
            raise BrokerdError("bad_request", "argv must be a list of strings")
        argv = list(raw_argv)
        # Reserve the concurrency slot BEFORE the check chain, not
        # after it (TOCTOU): the acquire can wait 30s, and every check
        # below -- readback, allowlist, workspace binding, path
        # arguments, policy, taint, pinned cwd -- describes the world
        # at check time. Acquiring after the checks ran them, queued
        # behind other commands, and then executed on stale verdicts
        # (a taint marked or a cwd swapped while queued was never
        # seen). Holding the slot during the checks bounds that work
        # by the same concurrency limit as execution itself.
        if not self._command_semaphore.acquire(timeout=30.0):
            logger.warning(
                "brokerd: REFUSE command_run %s (concurrency limit, uid=%s)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] command broker is busy; retry shortly.\n",
                "rc": 126,
                "refused": True,
            }
        try:
            return self._command_run_checked(name, tool, argv, args, peer)
        finally:
            self._command_semaphore.release()

    def _command_run_checked(
        self,
        name: str,
        tool: Any,
        argv: list[str],
        args: dict[str, Any],
        peer: PeerCredentials,
    ) -> dict[str, Any]:
        """The full check chain + exec, under the command semaphore."""
        from claude_on_the_fly import commands

        if commands.refuses_readback(tool, argv):
            logger.warning(
                "brokerd: REFUSE command_run %s (credential readback, uid=%s)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] this command returns a credential, which "
                "is exactly what brokerd exists to keep from the caller.\n",
                "rc": 1,
                "refused": True,
            }
        destination = commands.refused_destination(tool, argv)
        if destination is not None:
            logger.warning(
                "brokerd: REFUSE command_run %s (destination flag %s, uid=%s)",
                name,
                destination,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": f"[brokerd] {destination} redirects {name} to a "
                "destination or identity the operator did not configure.\n",
                "rc": 126,
                "refused": True,
            }
        if not commands.allowed_command(tool, argv):
            logger.warning(
                "brokerd: REFUSE command_run %s %s (not allowlisted, uid=%s)",
                name,
                argv[:3],
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": f"[brokerd] {name} subcommand is not allowlisted.\n",
                "rc": 126,
                "refused": True,
            }
        # Workspace binding, re-checked here rather than trusted from the
        # frontend: a per-turn `workspace` (the frontend's token binding)
        # confines cwd to that tree. Configured roots additionally
        # confine every call when set; a spawned brokerd leaves them
        # unset because chat/job workspaces are per-turn bindings, not
        # one tree. No workspace and no roots (daemon-internal caller)
        # still requires an existing directory.
        roots = tuple(root.resolve() for root in self.config.workspace_roots)
        workspace_arg = args.get("workspace")
        workspace = Path(str(workspace_arg)).resolve() if workspace_arg else None
        cwd_arg = args.get("cwd")
        if cwd_arg:
            cwd = Path(str(cwd_arg)).resolve()
        elif workspace is not None:
            cwd = workspace
        elif roots:
            cwd = roots[0]
        else:
            cwd = self.config.data_dir.resolve()

        def _inside(path: Path, root: Path) -> bool:
            return path == root or root in path.parents

        if (
            not cwd.is_dir()
            or (workspace is not None and not _inside(cwd, workspace))
            or (roots and not any(_inside(cwd, root) for root in roots))
        ):
            logger.warning(
                "brokerd: REFUSE command_run %s cwd outside its workspace "
                "binding/roots (uid=%s)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] cwd is outside the configured workspace roots.\n",
                "rc": 126,
                "refused": True,
            }
        # The same narrowing checks the frontend applies before
        # forwarding, repeated on this side so a direct socket caller
        # cannot skip them: unsafe path arguments, unified policy, and
        # execution-risk taint. They only ever refuse.
        pinned_cwd = commands.cwd_identity(str(cwd))
        path_roots = commands.allowed_roots(tool)
        if workspace is not None:
            path_roots.append(cwd)
        if commands.unsafe_tool_path(tool, argv, str(cwd), path_roots) is not None:
            logger.warning(
                "brokerd: REFUSE command_run %s (unsafe path argument, uid=%s)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] absolute or workspace-escaping path "
                "arguments are not allowed.\n",
                "rc": 126,
                "refused": True,
            }
        from claude_on_the_fly.policy import Verdict, gate
        from claude_on_the_fly.taint import TaintRegistry

        decision = gate("command", [tool.name, *argv])
        if decision is not None and decision.verdict in (Verdict.DENY, Verdict.ASK):
            logger.warning(
                "brokerd: REFUSE command_run %s (policy %s, uid=%s)",
                name,
                decision.verdict,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] denied by policy (or approval required "
                "and not granted).\n",
                "rc": 126,
                "refused": True,
            }
        taint_reason = TaintRegistry().check_execution([tool.name, *argv], cwd=cwd)
        if taint_reason is not None:
            logger.warning("brokerd: REFUSE command_run %s (%s)", name, taint_reason)
            return {
                "stdout": "",
                "stderr": f"[brokerd] {taint_reason}\n",
                "rc": 126,
                "refused": True,
            }
        binary = shutil.which(tool.name)
        if binary is None:  # filtered by installed(); PATH may have changed
            return {
                "stdout": "",
                "stderr": f"[brokerd] {name} not found\n",
                "rc": 127,
                "refused": True,
            }
        environ = self.config.environ if self.config.environ is not None else os.environ
        env = {k: environ[k] for k in _ESSENTIAL_ENV if k in environ}
        for key in tool.env_passthrough:
            if key in environ:
                env[key] = environ[key]
        if tool.name == "gh":
            env = git_guard.with_guarded_git(env, default_data_dir())
        timeout = self.config.command_timeout
        if args.get("timeout") is not None:
            try:
                timeout = min(float(args["timeout"]), _MAX_COMMAND_TIMEOUT)
            except (TypeError, ValueError):
                raise BrokerdError("bad_request", "timeout must be a number") from None
        # Final revalidation immediately before exec (TOCTOU), mirroring
        # the frontend: pinned cwd inode + path arguments still clean.
        if not commands.cwd_unchanged(str(cwd), pinned_cwd) or (
            commands.unsafe_tool_path(tool, argv, str(cwd), path_roots) is not None
        ):
            logger.warning(
                "brokerd: REFUSE command_run %s (cwd/path changed, uid=%s)",
                name,
                peer.uid,
            )
            return {
                "stdout": "",
                "stderr": "[brokerd] workspace changed under the broker; "
                "refusing to run. Retry.\n",
                "rc": 126,
                "refused": True,
            }
        if decision is not None and decision.quota is not None:
            quota_key = (
                decision.entry.name
                if decision.entry is not None
                else f"command:{tool.name}"
            )
            if not self._quota.charge(quota_key, decision.quota):
                logger.warning(
                    "brokerd: REFUSE command_run %s (policy quota exhausted, uid=%s)",
                    name,
                    peer.uid,
                )
                return {
                    "stdout": "",
                    "stderr": "[brokerd] policy quota exhausted for this command.\n",
                    "rc": 126,
                    "refused": True,
                }
        logger.info("brokerd: command_run %s %s (uid=%s)", name, argv[:3], peer.uid)
        try:
            rc, out, err, truncated, timed_out = _run_capped(
                [binary, *argv],
                cwd=commands.run_folder(tool, str(cwd)),
                env=env,
                stdin_data=str(args.get("stdin") or "").encode(),
                timeout=timeout,
            )
        except OSError as exc:
            return {
                "stdout": "",
                "stderr": f"[brokerd] cannot run {name}: {exc}\n",
                "rc": 127,
                "refused": True,
            }
        if timed_out:
            rc = 124
            err = err + f"\n[brokerd] {name} timed out after {timeout:.0f}s\n".encode()
        return {
            "stdout": out.decode("utf-8", "replace"),
            "stderr": err.decode("utf-8", "replace"),
            "rc": rc,
            "refused": False,
            "truncated": truncated,
        }

    @staticmethod
    def _approval_identity(args: dict[str, Any]) -> str | None:
        """The session/workspace identity a grant binds to, or None.

        Interface for the frontend wiring: pass ``session_id`` (a short
        opaque string naming the chat/session) and/or ``workspace``
        (the session workspace path, already sent today). Session wins
        when both are present -- it is the narrower identity. With
        neither, there is nothing to bind a grant to and the ask/record
        phases fail closed; a grant must never be keyed by subject
        alone, or one session's approval authorises every other.
        """
        session = args.get("session_id")
        if session is not None and session != "":
            if not isinstance(session, str):
                return None
            text = session
            if len(text) > 128 or any(
                not (ch.isalnum() or ch in "._:-") for ch in text
            ):
                return None
            return f"session:{text}"
        workspace = args.get("workspace")
        if workspace:
            if not isinstance(workspace, str):
                return None
            try:
                return f"workspace:{Path(workspace).resolve()}"
            except (OSError, RuntimeError):
                return None
        return None

    def _sweep_approval_state(self, now: float) -> None:
        """Drop expired pending asks and grants. Caller holds the lock.

        Proactive, on every approval_decide: expiry was otherwise only
        noticed when the same key was read again, so distinct subjects
        accumulated without bound in a long-lived brokerd.
        """
        for key in [k for k, v in self._pending_asks.items() if v[2] <= now]:
            del self._pending_asks[key]
            self._pending_ttls.pop(key, None)
        for key in [k for k in self._pending_ttls if k not in self._pending_asks]:
            del self._pending_ttls[key]
        for key in [k for k, exp in self._grants.items() if exp <= now]:
            del self._grants[key]

    def _record_decision(self, record: dict[str, Any]) -> None:
        """Append one bounded decision record. Caller holds the lock."""
        bounded = dict(record)
        for name, cap in (("subject", 512), ("scope", 2048), ("detail", 2048)):
            value = bounded.get(name)
            if isinstance(value, str) and len(value) > cap:
                bounded[name] = value[:cap] + "...<truncated>"
        self.decisions.append(bounded)
        if self.config.decisions_path is not None:
            self._append_decision(bounded)

    def _op_approval_decide(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        from claude_on_the_fly import permissions

        # Strict record types, no coercion: `granted: "false"`, a numeric
        # tool_name, or a list `input` read through str()/bool()/or-{}
        # each used to become a different decision than the caller sent.
        raw_tool_name = args.get("tool_name")
        raw_tool_use_id = args.get("tool_use_id")
        if raw_tool_name is not None and not isinstance(raw_tool_name, str):
            return {"behavior": "deny", "message": "tool_name must be a string"}
        if raw_tool_use_id is not None and not isinstance(raw_tool_use_id, str):
            return {"behavior": "deny", "message": "tool_use_id must be a string"}
        tool_name = raw_tool_name or ""
        if len(tool_name) > 128 or len(raw_tool_use_id or "") > 256:
            return {"behavior": "deny", "message": "tool_name/tool_use_id too long"}
        if not tool_name:
            # Fail closed, as PermissionService._handle does: an unnamed
            # call cannot be classified.
            return {"behavior": "deny", "message": "no tool_name"}
        raw_input = args.get("input")
        if raw_input is not None and not isinstance(raw_input, dict):
            return {"behavior": "deny", "message": "input must be an object"}
        call = permissions.ToolCall(
            name=tool_name,
            input=raw_input if isinstance(raw_input, dict) else {},
            tool_use_id=raw_tool_use_id or "",
        )
        raw_source = args.get("source")
        if raw_source in (permissions.SOURCE_CLAUDE, permissions.SOURCE_COTF):
            source = raw_source
        elif raw_source in (None, ""):
            source = permissions.SOURCE_COTF
        else:
            # Source decides whether the ask filter applies, so an unknown
            # value is a forged or broken caller: refuse rather than let
            # it pick its own filtering by coercion (mirrors the HTTP
            # service's _handle).
            logger.warning(
                "brokerd: approval_decide REFUSE unknown source %r (uid=%s)",
                raw_source,
                peer.uid,
            )
            return {"behavior": "deny", "message": "unknown source"}
        raw_workspace = args.get("workspace")
        if raw_workspace is not None and not isinstance(raw_workspace, str):
            return {"behavior": "deny", "message": "workspace must be a string"}
        workspace = Path(raw_workspace or self.config.data_dir)
        record: dict[str, Any] = {
            "ts": time.time(),
            "tool_name": tool_name,
            "tool_use_id": call.tool_use_id,
            "source": source,
            "subject": permissions.subject_for(call, workspace),
            "scope": permissions.scope_for(call),
            "detail": permissions.detail_for(call, asked_by=source),
            "peer_uid": peer.uid,
            "peer_pid": peer.pid,
        }
        if len(str(record["subject"])) > 2048 or len(str(record["scope"])) > 8192:
            return {"behavior": "deny", "message": "subject/scope too long"}
        identity = self._approval_identity(args)
        record["identity"] = identity or ""
        raw_phase = args.get("phase")
        if raw_phase is not None and not isinstance(raw_phase, str):
            return {"behavior": "deny", "message": "phase must be a string"}
        phase = raw_phase or ""
        if phase not in ("", "precheck", "record"):
            return {"behavior": "deny", "message": "unknown phase"}
        record["phase"] = phase or "decide"
        # Taint outranks every other decider here, as in
        # PermissionService.decide: the approval that clears it is bound
        # to a path+digest, which neither a handler nor a card expresses.
        # It also outranks a recorded grant: phase=record cannot mint a
        # grant over tainted content.
        refusal = permissions.taint_refusal(call, workspace)
        grant_key = (identity or "", str(record["subject"]), str(record["scope"]))
        now = time.time()
        with self._decisions_lock:
            self._sweep_approval_state(now)
            expiry = self._grants.get(grant_key, 0.0) if identity else 0.0
        if refusal is not None:
            if phase == "record":
                nonce = args.get("ask_nonce")
                with self._decisions_lock:
                    if isinstance(nonce, str):
                        self._pending_asks.pop(nonce, None)
                        self._pending_ttls.pop(nonce, None)
                    self._grants.pop(grant_key, None)
            allowed, message = False, refusal
            logger.warning(
                "brokerd: approval_decide DENY %s (%s)", record["subject"], refusal
            )
        elif phase == "record":
            # The frontend asked the operator (Slack/Telegram card) and
            # records the answer here; the grant itself is brokerd
            # state with a TTL, consulted by later prechecks. The
            # single-use nonce from the precheck that issued the ask
            # must match this exact subject/scope/tool_use_id: without
            # it, any token holder could record an approval nobody
            # gave, which is the grant-forgery shape privsep exists
            # to prevent.
            raw_nonce = args.get("ask_nonce")
            nonce = raw_nonce if isinstance(raw_nonce, str) else ""
            with self._decisions_lock:
                pending = self._pending_asks.pop(nonce, None) if nonce else None
                pending_ttl = self._pending_ttls.pop(nonce, None) if nonce else None
                self._sweep_approval_state(now)
            if (
                pending is None
                or pending[0] != grant_key
                or pending[1] != call.tool_use_id
                or pending[2] <= now
                or pending_ttl is None
            ):
                logger.warning(
                    "brokerd: approval_decide DENY %s (record without a "
                    "matching pending ask)",
                    record["subject"],
                )
                allowed = False
                message = "no matching pending approval ask"
                record["behavior"] = "deny"
                record["message"] = message
                with self._decisions_lock:
                    self._record_decision(record)
                return {
                    "behavior": "deny",
                    "message": message,
                    "subject": record["subject"],
                    "scope": record["scope"],
                }
            granted = args.get("granted")
            if not isinstance(granted, bool):
                # `granted: "false"` / `1` / `"yes"` are not an operator's
                # answer. Deny, and revoke any standing grant for the key:
                # a malformed record must not leave an earlier approval
                # spendable behind it.
                logger.warning(
                    "brokerd: approval_decide DENY %s (granted is %s, not bool)",
                    record["subject"],
                    type(granted).__name__,
                )
                with self._decisions_lock:
                    self._grants.pop(grant_key, None)
                allowed = False
                message = "granted must be a boolean"
            elif not granted:
                # The operator said no. Revoke any standing grant for this
                # exact key (minted by an earlier ask that raced this one):
                # a denial that leaves the grant spendable is not a denial.
                with self._decisions_lock:
                    self._grants.pop(grant_key, None)
                allowed = False
                message = "operator did not approve"
            else:
                allowed = True
                message = "approved"
                # TTL bound at precheck (`pending_ttl`); any ttl_seconds
                # on the record is ignored, so the recording caller cannot
                # widen the lifetime the card was issued under.
                with self._decisions_lock:
                    self._sweep_approval_state(now)
                    if len(self._grants) < 4096 or grant_key in self._grants:
                        self._grants[grant_key] = now + pending_ttl
                    else:
                        logger.warning(
                            "brokerd: grant store full; not recording grant for %s",
                            record["subject"],
                        )
        elif expiry > now:
            allowed, message = True, "standing grant (brokerd)"
        elif phase == "precheck":
            if source == permissions.SOURCE_COTF and not permissions.worth_asking(
                call, workspace
            ):
                allowed, message = True, "below the ask threshold"
            else:
                # Not a decision: brokerd has no operator channel, so
                # the frontend asks and records the answer. "ask" is
                # only meaningful to that two-phase caller; a caller
                # that treats anything but "allow" as deny fails closed.
                if identity is None:
                    # Nothing to bind the eventual grant to: asking
                    # would mint a subject-only grant every session
                    # could spend. Fail closed; the frontend must pass
                    # session_id and/or workspace (see
                    # `_approval_identity`).
                    logger.warning(
                        "brokerd: approval_decide DENY %s (no session/"
                        "workspace identity to bind a grant to)",
                        record["subject"],
                    )
                    allowed, message = False, "no session/workspace identity"
                else:
                    raw_ttl = args.get("ttl_seconds")
                    if raw_ttl is None:
                        ttl = 3600.0
                    elif (
                        isinstance(raw_ttl, bool)
                        or not isinstance(raw_ttl, int | float)
                        or not math.isfinite(float(raw_ttl))
                        or not 0 < float(raw_ttl) <= 86400.0
                    ):
                        allowed, message = (
                            False,
                            "ttl_seconds must be finite, positive, and at most 86400",
                        )
                        record["behavior"] = "deny"
                        record["message"] = message
                        with self._decisions_lock:
                            self._record_decision(record)
                        return {
                            "behavior": "deny",
                            "message": message,
                            "subject": record["subject"],
                            "scope": record["scope"],
                        }
                    else:
                        ttl = float(raw_ttl)
                    record["behavior"] = "ask"
                    record["message"] = "operator approval required"
                    nonce = secrets.token_urlsafe(24)
                    duplicate = False
                    with self._decisions_lock:
                        self._sweep_approval_state(now)
                        # One pending ask per grant key. Two cards for one
                        # question race: approve-then-deny and
                        # deny-then-approve leave different grant state
                        # for the same operator intent, and the second
                        # record can resurrect what the first revoked.
                        if any(
                            pending[0] == grant_key
                            for pending in self._pending_asks.values()
                        ):
                            duplicate = True
                            nonce = ""
                        elif len(self._pending_asks) >= max(
                            1, self.config.max_pending_asks
                        ):
                            nonce = ""
                        else:
                            self._pending_asks[nonce] = (
                                grant_key,
                                call.tool_use_id,
                                now + 900.0,
                            )
                            self._pending_ttls[nonce] = ttl
                            self._record_decision(record)
                    if not nonce:
                        logger.warning(
                            "brokerd: approval_decide DENY %s (%d asks "
                            "already pending)",
                            record["subject"],
                            len(self._pending_asks),
                        )
                        return {
                            "behavior": "deny",
                            "message": (
                                "an approval ask for this exact call is already pending"
                                if duplicate
                                else "too many pending approval asks"
                            ),
                            "subject": record["subject"],
                            "scope": record["scope"],
                        }
                    return {
                        "behavior": "ask",
                        "message": record["message"],
                        "subject": record["subject"],
                        "scope": record["scope"],
                        "ask_nonce": nonce,
                    }
        elif self.config.approval_service is not None:
            verdict = asyncio.run(self.config.approval_service.decide(call, source))
            if (
                isinstance(verdict, tuple)
                and len(verdict) == 2
                and isinstance(verdict[0], bool)
            ):
                allowed, message = verdict[0], str(verdict[1])
            else:
                allowed, message = (
                    False,
                    "approval service returned a malformed verdict",
                )
        elif self.config.approval_handler is not None:
            handler_result = self.config.approval_handler(record)
            allowed = handler_result is True
            message = "approved" if allowed else "denied by approval handler"
        elif source == permissions.SOURCE_COTF and not permissions.worth_asking(
            call, workspace
        ):
            allowed, message = True, "below the ask threshold"
        else:
            # No operator channel attached to brokerd and the caller did
            # not use the precheck/record phases: fail closed.
            allowed = False
            message = (
                "brokerd has no approval channel attached; denied. Do not retry it."
            )
            logger.warning(
                "brokerd: approval_decide DENY %s (no approval channel, uid=%s)",
                record["subject"],
                peer.uid,
            )
        record["behavior"] = "allow" if allowed else "deny"
        record["message"] = message
        with self._decisions_lock:
            self._record_decision(record)
        logger.info(
            "brokerd: approval_decide %s %s (uid=%s)",
            record["behavior"],
            record["subject"],
            peer.uid,
        )
        return {
            "behavior": record["behavior"],
            "message": message,
            "subject": record["subject"],
            "scope": record["scope"],
        }

    def _append_decision(self, record: dict[str, Any]) -> None:
        path = self.config.decisions_path
        assert path is not None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            # Rotation with a total cap: at decisions_max_bytes the file
            # rolls to .1, .1 to .2, and .2 is dropped -- on-disk
            # decisions stay under ~3x the cap however long brokerd runs.
            cap = max(1024, self.config.decisions_max_bytes)
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size >= cap:
                with contextlib.suppress(OSError):
                    Path(f"{path}.2").unlink()
                with contextlib.suppress(OSError):
                    Path(f"{path}.1").replace(Path(f"{path}.2"))
                with contextlib.suppress(OSError):
                    path.replace(Path(f"{path}.1"))
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a") as handle:
                handle.write(json.dumps(record) + "\n")
        except OSError:
            logger.exception("brokerd: could not append decision record")

    def _op_pid_identity(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        try:
            pid = int(str(args.get("pid")))
        except (TypeError, ValueError):
            raise BrokerdError("bad_request", "pid must be an integer") from None
        try:
            identity = pid_identity(pid)
        except ProcessLookupError as exc:
            return {"ok": False, "pid": pid, "reason": str(exc)}
        result: dict[str, Any] = {
            "ok": True,
            "pid": identity.pid,
            "cmdline": identity.cmdline,
            "start_time": identity.start_time,
            "uid": identity.uid,
        }
        expected_start = args.get("expected_start_time")
        if expected_start is not None:
            try:
                expected = float(expected_start)
            except (TypeError, ValueError):
                raise BrokerdError(
                    "bad_request", "expected_start_time must be a number"
                ) from None
            # One second of slack: `ps` lstart has second resolution and
            # a snapshot taken through it must verify against /proc.
            # A reused pid differs by far more than that in practice,
            # and the cmdline check below is the second factor.
            if identity.start_time is None or abs(identity.start_time - expected) > 1.0:
                result["ok"] = False
                result["reason"] = (
                    "start time mismatch: process was recorded starting at "
                    f"{expected:.3f}, pid {pid} started at {identity.start_time}; "
                    "the pid was probably reused"
                )
        expected_cmdline = args.get("expected_cmdline_contains")
        if (
            expected_cmdline is not None
            and str(expected_cmdline) not in identity.cmdline
        ):
            result["ok"] = False
            result["reason"] = (
                f"cmdline mismatch: pid {pid} is {identity.cmdline!r}, which "
                f"does not contain {expected_cmdline!r}"
            )
        if not result["ok"]:
            logger.warning(
                "brokerd: pid_identity REFUSE pid=%s: %s (uid=%s)",
                pid,
                result["reason"],
                peer.uid,
            )
        return result

    # -- hosted HTTP credential broker ------------------------------------
    # brokerd owns broker.Broker (credentials, daemon token, per-turn
    # tokens). The frontend learns only route prefixes/env names and
    # the loopback port, mints a per-turn URL when a turn starts, and
    # revokes it when the turn ends. The daemon-wide token never
    # crosses the socket.

    def _op_broker_routes(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        http_broker = self.config.http_broker
        if http_broker is None:
            return {"port": None, "routes": []}
        return {
            "port": http_broker.port,
            "routes": [
                {
                    "prefix": route.prefix,
                    "base_url_env_var": route.base_url_env_var,
                    "isolated": bool(route.isolated),
                }
                for route in http_broker._routes
            ],
        }

    def _op_broker_mint(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        http_broker = self.config.http_broker
        prefix = str(args.get("prefix") or "")
        if http_broker is None or not any(
            route.prefix == prefix for route in http_broker._routes
        ):
            logger.warning(
                "brokerd: REFUSE broker_mint %r from uid=%s (no such route)",
                prefix,
                peer.uid,
            )
            raise BrokerdError("unknown_route", f"route {prefix!r} is not hosted")
        url = http_broker._mint(prefix)
        logger.info("brokerd: broker_mint %s (uid=%s)", prefix, peer.uid)
        return {"url": url, "prefix": prefix}

    def _op_broker_revoke(
        self, args: dict[str, Any], peer: PeerCredentials
    ) -> dict[str, Any]:
        http_broker = self.config.http_broker
        if http_broker is None:
            return {"revoked": False}
        revoked = http_broker.revoke(str(args.get("url") or ""))
        logger.info("brokerd: broker_revoke revoked=%s (uid=%s)", revoked, peer.uid)
        return {"revoked": revoked}


# --------------------------------------------------------------------------
# Socket server
# --------------------------------------------------------------------------


class _Handler(socketserver.StreamRequestHandler):
    # Only BrokerdServer builds this handler, so the narrower type is safe here.
    server: BrokerdServer  # ty: ignore[incompatible-mutable-override]

    def handle(self) -> None:
        peer = peer_credentials(self.request)
        while True:
            # Bound the wait for one request line: an idle or drip-feeding
            # connection otherwise pins a handler thread forever. The
            # timeout covers the read only; it is cleared before the op
            # runs, because an approval wait legitimately outlasts it.
            self.request.settimeout(
                self.server.brokerd.config.connection_read_timeout_seconds
            )
            try:
                line = self.rfile.readline(MAX_LINE_BYTES + 1)
            except (TimeoutError, OSError):
                logger.warning(
                    "brokerd: dropping connection from uid=%s pid=%s "
                    "(request line not delivered in time)",
                    peer.uid,
                    peer.pid,
                )
                return
            finally:
                self.request.settimeout(None)
            if not line:
                return
            if len(line) > MAX_LINE_BYTES:
                response: dict[str, Any] = {
                    "ok": False,
                    "error": {"code": "too_large", "message": "request line too large"},
                }
                self._send(response)
                return
            if not line.strip():
                continue
            try:
                request = json.loads(line)
            except ValueError:
                response = {
                    "ok": False,
                    "error": {"code": "bad_request", "message": "line is not JSON"},
                }
            else:
                response = self.server.brokerd.handle(request, peer)
            if not self._send(response):
                return

    def _send(self, response: dict[str, Any]) -> bool:
        try:
            self.wfile.write(json.dumps(response).encode() + b"\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return False
        return True


class BrokerdServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """Threaded Unix-socket server; one thread per connection."""

    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, brokerd: Brokerd) -> None:
        self.brokerd = brokerd
        # Handler-thread bound: ThreadingMixIn otherwise spawns a thread
        # per connection without limit, and each connection may hold an
        # approval wait. Excess connections are closed immediately.
        self._thread_slots = threading.BoundedSemaphore(
            max(1, brokerd.config.max_threads)
        )
        self.socket_path = brokerd.config.resolved_socket_path
        self._prepare_socket_path()
        super().__init__(str(self.socket_path), _Handler)
        # UnixStreamServer binds with the process umask; tighten to
        # owner-only regardless of how brokerd was launched.
        os.chmod(self.socket_path, 0o600)

    def _prepare_socket_path(self) -> None:
        directory = self.socket_path.parent
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        if self.socket_path.exists():
            # A live brokerd on this path is an operator error, not
            # something to unlink out from under it. A stale socket
            # from a crashed brokerd is ours to reclaim.
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            try:
                probe.settimeout(1.0)
                probe.connect(str(self.socket_path))
            except OSError:
                self.socket_path.unlink()
            else:
                raise RuntimeError(
                    f"brokerd already running on {self.socket_path}; refusing "
                    "to take over its socket"
                )
            finally:
                probe.close()

    def process_request(self, request, client_address):  # type: ignore[override]
        if not self._thread_slots.acquire(blocking=False):
            logger.warning("brokerd: refusing connection (thread limit reached)")
            with contextlib.suppress(OSError):
                request.close()
            return
        super().process_request(request, client_address)

    def process_request_thread(self, request, client_address):  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._thread_slots.release()

    def shutdown_and_close(self) -> None:
        self.shutdown()
        self.server_close()
        with contextlib.suppress(FileNotFoundError):
            self.socket_path.unlink()


def serve(config: BrokerdConfig) -> BrokerdServer:
    """Bind and serve in a background thread; returns the server.

    Refuses without a token: a tokenless brokerd would authenticate on
    peer uid alone, which a same-uid sandboxed agent also satisfies.
    """
    if not config.token:
        raise ValueError("brokerd requires a token; refusing to serve unauthenticated")
    server = BrokerdServer(Brokerd(config))
    thread = threading.Thread(
        target=lambda: server.serve_forever(poll_interval=0.05),
        name="cotf-brokerd",
        daemon=True,
    )
    thread.start()
    logger.info(
        "brokerd: listening on %s (allowed uids %s)",
        server.socket_path,
        sorted(config.resolved_allowed_uids),
    )
    return server


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class BrokerdClient:
    """Frontend-side helper. Holds a socket path and token, no secrets."""

    def __init__(
        self,
        socket_path: Path | str,
        token: str = "",
        *,
        timeout: float = 30.0,
    ) -> None:
        self.socket_path = Path(socket_path)
        self._token = token
        self.timeout = timeout

    @classmethod
    def from_data_dir(
        cls, data_dir: Path | None = None, *, timeout: float = 30.0
    ) -> BrokerdClient:
        """Socket + token from ``<data_dir>/brokerd/``, as main() writes them."""
        directory = (data_dir or default_data_dir()) / SOCKET_DIRNAME
        token = ""
        token_path = directory / TOKEN_FILENAME
        if token_path.is_file():
            token = token_path.read_text().strip()
        return cls(directory / SOCKET_FILENAME, token, timeout=timeout)

    def call(self, op: str, args: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """One request, one response; raises BrokerdError on refusal."""
        payload: dict[str, Any] = {"op": op, "args": dict(args or {})}
        if self._token:
            payload["token"] = self._token
        line = json.dumps(payload).encode() + b"\n"
        if len(line) > MAX_LINE_BYTES:
            raise BrokerdError("too_large", "request exceeds brokerd line cap")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(self.timeout)
            conn.connect(str(self.socket_path))
            conn.sendall(line)
            chunks: list[bytes] = []
            while b"\n" not in b"".join(chunks):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                chunks.append(chunk)
        raw = b"".join(chunks).split(b"\n", 1)[0]
        if not raw:
            raise BrokerdError("no_response", "brokerd closed without answering")
        response = json.loads(raw)
        if not response.get("ok"):
            error = response.get("error") or {}
            raise BrokerdError(
                str(error.get("code") or "error"),
                str(error.get("message") or "brokerd refused the request"),
            )
        return response["result"]

    def ping(self) -> dict[str, Any]:
        return self.call("ping")

    def credential_route(
        self,
        route: str,
        path: str = "/",
        *,
        method: str = "GET",
        headers: Mapping[str, str] | None = None,
        body: bytes | str | None = None,
    ) -> dict[str, Any]:
        """Upstream response with body decoded: {status, headers, body}."""
        args: dict[str, Any] = {"route": route, "path": path, "method": method}
        if headers:
            args["headers"] = dict(headers)
        if isinstance(body, bytes):
            args["body_b64"] = base64.b64encode(body).decode()
        elif body is not None:
            args["body"] = body
        result = self.call("credential_route", args)
        result["body"] = base64.b64decode(result.pop("body_b64"))
        return result

    def command_run(
        self,
        tool: str,
        argv: Sequence[str],
        *,
        cwd: Path | str | None = None,
        workspace: Path | str | None = None,
        stdin: str = "",
        timeout: float | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"tool": tool, "argv": list(argv), "stdin": stdin}
        if cwd is not None:
            args["cwd"] = str(cwd)
        if workspace is not None:
            args["workspace"] = str(workspace)
        if timeout is not None:
            args["timeout"] = timeout
        return self.call("command_run", args)

    def broker_routes(self) -> dict[str, Any]:
        return self.call("broker_routes")

    def broker_mint(self, prefix: str) -> str:
        return str(self.call("broker_mint", {"prefix": prefix})["url"])

    def broker_revoke(self, url: str) -> bool:
        return bool(self.call("broker_revoke", {"url": url}).get("revoked"))

    def approval_decide(
        self,
        tool_name: str,
        tool_input: Mapping[str, Any] | None = None,
        *,
        tool_use_id: str = "",
        source: str = "cotf",
        workspace: Path | str | None = None,
        phase: str | None = None,
        granted: bool | None = None,
        ttl_seconds: float | None = None,
        ask_nonce: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {
            "tool_name": tool_name,
            "input": dict(tool_input or {}),
            "tool_use_id": tool_use_id,
            "source": source,
        }
        if workspace is not None:
            args["workspace"] = str(workspace)
        if phase is not None:
            args["phase"] = phase
        if granted is not None:
            args["granted"] = granted
        if ttl_seconds is not None:
            args["ttl_seconds"] = ttl_seconds
        if ask_nonce is not None:
            args["ask_nonce"] = ask_nonce
        if session_id is not None:
            # Binds the grant to this session (see _approval_identity);
            # workspace alone is the fallback identity.
            args["session_id"] = session_id
        return self.call("approval_decide", args)

    def pid_identity(
        self,
        pid: int,
        *,
        expected_start_time: float | None = None,
        expected_cmdline_contains: str | None = None,
    ) -> dict[str, Any]:
        args: dict[str, Any] = {"pid": pid}
        if expected_start_time is not None:
            args["expected_start_time"] = expected_start_time
        if expected_cmdline_contains is not None:
            args["expected_cmdline_contains"] = expected_cmdline_contains
        return self.call("pid_identity", args)


# --------------------------------------------------------------------------
# Frontend side: privsep mode, env scrub, RemoteBroker, spawn
# --------------------------------------------------------------------------

_PRIVSEP_SETTING = "COTF_BROKER_PRIVSEP"
_legacy_warned = False


def privsep_mode() -> str:
    """`enforce` (default) or `legacy` for broker.privsep.

    An unrecognised value enforces: a typo must not silently move
    credentials back into the frontend process.
    """
    try:
        from claude_on_the_fly import settings

        raw = settings.get(_PRIVSEP_SETTING) or os.environ.get(_PRIVSEP_SETTING, "")
    except Exception:  # settings unavailable (early/broken config): env only
        raw = os.environ.get(_PRIVSEP_SETTING, "")
    mode = str(raw).strip().lower()
    if mode in ("enforce", "legacy"):
        return mode
    if mode:
        logger.error(
            "broker: %s=%r is not enforce|legacy; enforcing privsep",
            _PRIVSEP_SETTING,
            raw,
        )
    return "enforce"


def warn_legacy_once() -> None:
    """The explicit opt-out must be loud at startup, once per process."""
    global _legacy_warned
    if _legacy_warned:
        return
    _legacy_warned = True
    logger.warning(
        "broker.privsep=legacy: credential and command brokers run IN "
        "THIS frontend process, which will hold broker credentials "
        "(keychain/codex/env keys) and tool credentials in memory. "
        "Anything that compromises or reads this process reaches them. "
        "Remove broker.privsep: legacy to run them in brokerd instead."
    )


# Env names that are broker credentials, not frontend credentials.
# Slack/Telegram tokens are the frontend's own and are never scrubbed.
_CREDENTIAL_ENV_EXACT = frozenset(
    {
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "NPM_TOKEN",
        "NODE_AUTH_TOKEN",
        "GOOGLE_APPLICATION_CREDENTIALS",
        "DATABASE_URL",
        "REDIS_URL",
        "MONGODB_URI",
        "VAULT_TOKEN",
        "DOCKER_PASSWORD",
        "PYPI_PASSWORD",
    }
)
# Name shapes that carry a credential wherever they appear:
# AWS_SECRET_ACCESS_KEY, NPM_TOKEN, *_CLIENT_SECRET, *_PRIVATE_KEY...
# Component-based (split on _) so MY_SECRET_VALUE and FOO_TOKEN_BAR
# count, while TOKENIZER / SECRETARY do not.
_CREDENTIAL_ENV_COMPONENTS = frozenset(
    {"SECRET", "TOKEN", "PASSWORD", "PASSWD", "PRIVATE", "CREDENTIALS"}
)
_CREDENTIAL_ENV_SUFFIXES = (
    "_API_KEY",
    "_ACCESS_KEY",
    "_ACCESS_KEY_ID",
    "_AUTH",
)
_FRONTEND_ENV_PREFIXES = ("SLACK_", "TELEGRAM_")


def is_credential_env(name: str) -> bool:
    """True for env names carrying a broker/tool credential.

    Slack/Telegram tokens are the frontend's own and never scrubbed.
    Everything else matching a credential shape is: it crosses to
    brokerd (which needs it for routes/tools) and is scrubbed from
    the frontend after spawn.
    """
    if name.startswith(_FRONTEND_ENV_PREFIXES):
        return False
    if name in _CREDENTIAL_ENV_EXACT or name.endswith(_CREDENTIAL_ENV_SUFFIXES):
        return True
    return bool(_CREDENTIAL_ENV_COMPONENTS & set(name.split("_")))


def scrub_frontend_env() -> list[str]:
    """Drop broker credential env from this (frontend) process.

    Called after brokerd is spawned with those values in its own
    environment. Also clears the parsed-.env cache so a later
    `envfile.merged()` in this process re-reads rather than serving
    the cached credential values (a caller that deliberately re-reads
    .env can still see them; that is a documented boundary, not a
    cache leak). Returns the scrubbed names (never values).
    """
    scrubbed = [name for name in list(os.environ) if is_credential_env(name)]
    for name in scrubbed:
        os.environ.pop(name, None)
    try:
        from claude_on_the_fly import envfile

        envfile._parsed = None
    except Exception:
        pass
    if scrubbed:
        logger.info(
            "brokerd: scrubbed broker credential env from frontend: %s",
            ", ".join(sorted(scrubbed)),
        )
    return scrubbed


def _child_env(extra_passthrough: Sequence[str] = ()) -> dict[str, str]:
    """Environment for the brokerd child: curated, no frontend tokens.

    Brokerd needs credentials and operator config; it does not need
    the Slack/Telegram bot tokens, so they never cross. Everything
    else is an allowlist: essentials, COTF_* settings (minus per-turn
    tokens), credential env, provider/tool config prefixes, proxy/CA
    settings, and the tools' declared env_passthrough names.
    """
    # Narrowed: provider/tool prefixes (ANTHROPIC_*, GH_*, ...) used to
    # cross wholesale, carrying whatever else lived under them. What
    # brokerd actually needs is named: essentials, COTF_* settings
    # (minus per-turn/session capabilities and published base URLs,
    # which brokerd mints itself), credential-shaped names, the
    # config-dir pointers tools read, proxy/CA settings, and the
    # tools' declared env_passthrough.
    keep_exact = {
        *_ESSENTIAL_ENV,
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
        "AWS_CONFIG_FILE",
        "AWS_SHARED_CREDENTIALS_FILE",
    }
    env: dict[str, str] = {}
    for name, value in os.environ.items():
        if name.startswith(_FRONTEND_ENV_PREFIXES):
            continue
        if name in ("COTF_CMD_TOKEN", "COTF_APPROVE_TOKEN"):
            continue
        if name.startswith("COTF_") and (
            "SESSION" in name or name.endswith("_BASE_URL")
        ):
            continue
        if (
            name in keep_exact
            or name.startswith("COTF_")
            or is_credential_env(name)
            or name in extra_passthrough
        ):
            env[name] = value
    return env


def _serialize_tools(tools: Sequence[Any]) -> list[dict[str, Any]]:
    """ShimmedTool definitions as JSON-able dicts (config, no secrets)."""
    return [
        {
            "name": tool.name,
            "readback": sorted(" ".join(p) for p in tool.readback),
            "readback_flags": sorted(tool.readback_flags),
            "env_passthrough": sorted(tool.env_passthrough),
            "allow": [" ".join(p) for p in tool.allow],
            "allow_read_only": [" ".join(p) for p in tool.allow_read_only],
            "allow_api_writes": list(tool.allow_api_writes),
            "allow_paths": sorted(tool.allow_paths),
            "boolean_flags": sorted(tool.boolean_flags),
            "value_flags": sorted(tool.value_flags),
            "neutral_cwd": tool.neutral_cwd,
        }
        for tool in tools
    ]


def _tools_from_serialized(entries: Sequence[Mapping[str, Any]]) -> tuple[Any, ...]:
    # Constructed directly rather than via parse_tools: an allow entry
    # of () (any argv) serializes to "" which the YAML parser rightly
    # rejects as a typo, but here it is a deliberate definition the
    # frontend already validated.
    from claude_on_the_fly import commands

    def prefixes(entry: Mapping[str, Any], key: str) -> tuple[tuple[str, ...], ...]:
        return tuple(tuple(str(item).split()) for item in entry.get(key) or ())

    tools = []
    for entry in entries:
        name = str(entry.get("name") or "").strip()
        if not name or any(ch.isspace() for ch in name):
            raise ValueError(f"brokerd tools: bad tool name {name!r}")
        tools.append(
            commands.ShimmedTool(
                name=name,
                readback=frozenset(prefixes(entry, "readback")),
                readback_flags=frozenset(entry.get("readback_flags") or ()),
                env_passthrough=frozenset(entry.get("env_passthrough") or ()),
                allow=prefixes(entry, "allow"),
                allow_read_only=prefixes(entry, "allow_read_only"),
                allow_api_writes=tuple(entry.get("allow_api_writes") or ()),
                allow_paths=frozenset(entry.get("allow_paths") or ()),
                boolean_flags=frozenset(entry.get("boolean_flags") or ()),
                value_flags=frozenset(entry.get("value_flags") or ()),
                neutral_cwd=bool(entry.get("neutral_cwd")),
            )
        )
    return tuple(tools)


class _RouteInfo:
    """Frontend view of a hosted route: prefix and env name only."""

    __slots__ = ("base_url_env_var", "isolated", "prefix", "source")

    def __init__(self, prefix: str, base_url_env_var: str, isolated: bool) -> None:
        self.prefix = prefix
        self.base_url_env_var = base_url_env_var
        self.isolated = isolated
        # The credential source object lives in brokerd; frontend code
        # that used route.source (codex login check) must tolerate None.
        self.source = None

    def __repr__(self) -> str:
        return f"_RouteInfo({self.prefix!r})"


class RemoteBroker:
    """Frontend handle for the brokerd-hosted HTTP credential broker.

    Duck-types the parts of broker.Broker the frontend uses
    (port/base_url_env/route_url/_match/revoke/stop) without holding
    any credential or the daemon token: templates carry
    PLACEHOLDER_TOKEN, per-turn URLs are minted and revoked over the
    brokerd socket. `client` is shared with the command broker and
    the permission service.
    """

    def __init__(
        self,
        client: BrokerdClient,
        *,
        port: int | None,
        routes: Sequence[_RouteInfo],
        proc: subprocess.Popen | None = None,
        socket_dir: Path | None = None,
    ) -> None:
        self.client = client
        self._port = port
        self._routes = list(routes)
        self._proc = proc
        self._socket_dir = socket_dir
        self._stopped = False

    def __repr__(self) -> str:
        return (
            f"RemoteBroker(port={self._port}, "
            f"routes={[r.prefix for r in self._routes]})"
        )

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("brokerd hosts no credential routes")
        return self._port

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def has_routes(self) -> bool:
        return bool(self._routes)

    def base_url_env(self) -> dict[str, str]:
        """Placeholder templates; scoped_url mints the real per-turn URL."""
        if self._port is None:
            return {}
        return {
            route.base_url_env_var: self._template(route.prefix)
            for route in self._routes
            if route.base_url_env_var
        }

    def _template(self, prefix: str) -> str:
        return f"http://127.0.0.1:{self.port}/_session/{PLACEHOLDER_TOKEN}{prefix}"

    def _match(self, path: str) -> _RouteInfo | None:
        for route in sorted(self._routes, key=lambda r: len(r.prefix), reverse=True):
            if path == route.prefix or path.startswith(route.prefix + "/"):
                return route
        return None

    def route_url(self, prefix: str) -> str:
        """Placeholder template outside a turn; minted URL inside one."""
        if not any(route.prefix == prefix for route in self._routes):
            raise ValueError(f"unknown broker route: {prefix}")
        from claude_on_the_fly import sandbox_routes
        from claude_on_the_fly.broker import scoped_url

        template = self._template(prefix)
        if sandbox_routes.turn() is None:
            return template
        url = scoped_url(template)
        if url is None:
            raise PermissionError(f"broker route {prefix} is not granted to this turn")
        return url

    def mint(self, prefix: str) -> str:
        return self.client.broker_mint(prefix)

    def revoke(self, url_or_token: str) -> bool:
        url = url_or_token
        if "/_session/" not in url:
            url = f"http://127.0.0.1:{self._port}/_session/{url}/"
        try:
            return self.client.broker_revoke(url)
        except (BrokerdError, OSError):
            logger.warning("brokerd: revoke failed (brokerd unreachable?)")
            return False

    async def stop(self) -> None:
        """Terminate the brokerd child; every capability dies with it."""
        if self._stopped:
            return
        self._stopped = True
        from claude_on_the_fly import broker as broker_mod

        if self._port is not None:
            broker_mod._remote_listeners.pop(self._port, None)
        proc, self._proc = self._proc, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                with contextlib.suppress(Exception):
                    proc.wait(timeout=5)
        if self._socket_dir is not None:
            shutil.rmtree(self._socket_dir, ignore_errors=True)
            self._socket_dir = None


def spawn_brokerd(
    *,
    data_dir: Path | None = None,
    keychain: bool = True,
    codex: bool = False,
    tools: Sequence[Any] | None = None,
    workspace_roots: Sequence[Path] = (),
    extra_routes: Sequence[Mapping[str, Any]] = (),
    scrub_env: bool = True,
    timeout: float = 30.0,
) -> RemoteBroker:
    """Spawn brokerd as a child and return its RemoteBroker handle.

    The child hosts the default credential routes (keychain and/or
    codex ChatGPT login and/or env-key routes), executes command_run
    with `tools` (None = brokerd loads the operator config itself),
    and holds approval grants. `extra_routes` are route specs without
    credential values ({prefix, upstream, header, env_var|keychain_service,
    base_url_env_var, ...}) for embedders/tests. On success the
    frontend's broker credential env is scrubbed (scrub_env).
    """
    if data_dir is None:
        try:
            from claude_on_the_fly.agent import DATA_DIR

            data_dir = DATA_DIR
        except Exception:
            data_dir = default_data_dir()
    data_dir = Path(data_dir)
    socket_dir = data_dir / SOCKET_DIRNAME / secrets.token_hex(4)
    if len(str(socket_dir / "s")) > 100:
        # Unix socket paths cap around 108 bytes; a deep data dir
        # (test tmp dirs) would make bind fail. Fall back to a short
        # private temp dir; the token still gates every op.
        socket_dir = Path(tempfile.mkdtemp(prefix="cotf-bd-"))
        logger.warning(
            "brokerd: data dir path too long for a Unix socket; "
            "using %s for the brokerd socket",
            socket_dir,
        )
    socket_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(socket_dir, 0o700)
    socket_path = socket_dir / "s"
    passthrough: list[str] = []
    argv = [
        sys.executable,
        "-m",
        "claude_on_the_fly.brokerd",
        "--data-dir",
        str(data_dir),
        "--socket",
        str(socket_path),
        "--host-default-broker",
        "--parent-pid",
        str(os.getpid()),
        "--keychain" if keychain else "--no-keychain",
        "--codex" if codex else "--no-codex",
    ]
    for root in workspace_roots:
        argv += ["--workspace-root", str(root)]
    if tools is not None:
        tools_path = socket_dir / "tools.json"
        fd = os.open(tools_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump(_serialize_tools(tools), handle)
        argv += ["--tools-file", str(tools_path)]
        for tool in tools:
            passthrough.extend(sorted(tool.env_passthrough))
    if extra_routes:
        routes_path = socket_dir / "routes.json"
        fd = os.open(routes_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump([dict(r) for r in extra_routes], handle)
        argv += ["--extra-routes-file", str(routes_path)]
    env = _child_env(passthrough)
    env["COTF_DATA_DIR"] = str(data_dir)
    log_path = socket_dir / "brokerd.log"
    log_fd = os.open(log_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    proc = subprocess.Popen(
        argv,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=log_fd,
        stderr=log_fd,
        cwd=str(data_dir) if data_dir.is_dir() else None,
    )
    os.close(log_fd)
    token_path = socket_dir / TOKEN_FILENAME
    deadline = time.monotonic() + timeout
    client: BrokerdClient | None = None
    try:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                tail = ""
                with contextlib.suppress(OSError):
                    tail = log_path.read_text(errors="replace")[-2000:]
                raise RuntimeError(
                    f"brokerd exited during startup (rc={proc.returncode}): {tail}"
                )
            if token_path.is_file() and socket_path.exists():
                token = token_path.read_text().strip()
                if token:
                    candidate = BrokerdClient(socket_path, token, timeout=10.0)
                    try:
                        candidate.ping()
                    except (BrokerdError, OSError):
                        pass
                    else:
                        client = candidate
                        break
            time.sleep(0.05)
        if client is None:
            raise RuntimeError("brokerd did not become ready in time")
        info = client.broker_routes()
    except BaseException:
        if proc.poll() is None:
            proc.terminate()
            with contextlib.suppress(Exception):
                proc.wait(timeout=5)
        shutil.rmtree(socket_dir, ignore_errors=True)
        raise
    routes = [
        _RouteInfo(
            str(entry["prefix"]),
            str(entry.get("base_url_env_var") or ""),
            bool(entry.get("isolated")),
        )
        for entry in info.get("routes", [])
    ]
    remote = RemoteBroker(
        client,
        port=info.get("port"),
        routes=routes,
        proc=proc,
        socket_dir=socket_dir,
    )
    if remote._port is not None:
        from claude_on_the_fly import broker as broker_mod

        broker_mod._remote_listeners[remote._port] = remote
    logger.info(
        "brokerd: spawned pid=%d routes=%s (frontend holds no broker credential)",
        proc.pid,
        [r.prefix for r in routes] or "none",
    )
    if scrub_env:
        scrub_frontend_env()
    return remote


class _EnvHeaderSource:
    """broker.Route source reading the credential from brokerd's env.

    The value is read per request inside brokerd and never crosses
    back; recover() has nothing to rotate.
    """

    def __init__(self, env_var: str, header: str, value_prefix: str = "") -> None:
        self._env_var = env_var
        self._header = header
        self._value_prefix = value_prefix

    async def headers(self) -> dict[str, str]:
        value = os.environ.get(self._env_var, "")
        if not value:
            raise KeyError(f"{self._env_var} is not set in brokerd")
        return {self._header: f"{self._value_prefix}{value}"}

    async def recover(self, sent: Mapping[str, str]) -> bool:
        return False


def _hosted_routes(
    *, keychain: bool, codex: bool, extra_routes: Sequence[Mapping[str, Any]] = ()
) -> list[Any]:
    """Default credential routes, built inside brokerd (never frontend).

    Keychain routes as before; codex ChatGPT routes when asked; env-key
    routes when the operator provisioned ANTHROPIC_API_KEY /
    OPENAI_API_KEY instead of a keychain item (the Linux shape), so
    the key can live only here. Extra route specs name a credential
    source (env var or keychain service), never a value.
    """
    from claude_on_the_fly import broker, git_route

    routes: list[Any] = []
    if keychain:
        routes.extend(broker.routes_from_keychain(broker.DEFAULT_ROUTES))
        routes.extend(git_route.routes())
    prefixes = {route.prefix for route in routes}
    # keychain=False means "codex login only" (sandbox off): env-key
    # provider routes stay out for the same reason keychain ones do.
    if (
        keychain
        and "/anthropic" not in prefixes
        and os.environ.get("ANTHROPIC_API_KEY")
    ):
        default = next(r for r in broker.DEFAULT_ROUTES if r.prefix == "/anthropic")
        from dataclasses import replace

        routes.append(
            replace(
                default,
                keychain_service="",
                source=_EnvHeaderSource("ANTHROPIC_API_KEY", "x-api-key"),
            )
        )
        prefixes.add("/anthropic")
    if keychain and "/openai" not in prefixes and os.environ.get("OPENAI_API_KEY"):
        routes.append(
            broker.Route(
                prefix="/openai",
                upstream="https://api.openai.com",
                header="authorization",
                keychain_service="",
                value_prefix="Bearer ",
                base_url_env_var="OPENAI_BASE_URL",
                # Sub-scoped like Anthropic: the model-call operations an
                # OpenAI SDK makes, nothing else on the credential (no
                # files/batches/admin surface). No query string: the
                # public API takes none on these tails.
                operations=frozenset(
                    {
                        "POST v1/chat/completions",
                        "POST v1/responses",
                        "POST v1/embeddings",
                        "POST v1/moderations",
                        "GET v1/models",
                    }
                ),
                allowed_query_keys=frozenset(),
                source=_EnvHeaderSource("OPENAI_API_KEY", "authorization", "Bearer "),
            )
        )
        prefixes.add("/openai")
    if codex:
        from claude_on_the_fly import codex_auth

        routes.append(codex_auth.route())
        routes.extend(codex_auth.account_routes())
    for spec in extra_routes:
        if "secret" in spec:
            raise ValueError("extra route specs must not contain credential values")
        env_var = str(spec.get("env_var") or "")
        header = str(spec.get("header") or "authorization")
        value_prefix = str(spec.get("value_prefix") or "")
        routes.append(
            broker.Route(
                prefix=str(spec["prefix"]),
                upstream=str(spec["upstream"]),
                header=header,
                keychain_service=str(spec.get("keychain_service") or ""),
                value_prefix=value_prefix,
                base_url_env_var=str(spec.get("base_url_env_var") or ""),
                methods=frozenset(spec.get("methods") or ()),
                allowed_tails=frozenset(spec.get("allowed_tails") or ()),
                operations=frozenset(spec.get("operations") or ()),
                allowed_query_keys=(
                    frozenset(spec["allowed_query_keys"])
                    if spec.get("allowed_query_keys") is not None
                    else None
                ),
                scope_mode=str(spec.get("scope_mode") or ""),
                source=(
                    _EnvHeaderSource(env_var, header, value_prefix) if env_var else None
                ),
                isolated=bool(spec.get("isolated")),
            )
        )
    return routes


# --------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------


def _routes_from_config(path: Path | None) -> dict[str, CredentialRoute]:
    """Routes from a JSON file: {"routes": [{name, upstream, header, ...}]}.

    Credential *values* are not accepted here -- a route names a
    keychain service or an env var, so the config file is never itself
    a credential store.
    """
    if path is None:
        return {}
    document = json.loads(path.read_text())
    routes: dict[str, CredentialRoute] = {}
    for entry in document.get("routes", []):
        if "secret" in entry:
            raise ValueError(
                "brokerd config must not contain credential values; use "
                "keychain_service or env_var"
            )
        route = CredentialRoute(
            name=str(entry["name"]),
            upstream=str(entry["upstream"]),
            header=str(entry["header"]),
            value_prefix=str(entry.get("value_prefix") or ""),
            keychain_service=str(entry.get("keychain_service") or ""),
            env_var=str(entry.get("env_var") or ""),
            methods=frozenset(
                str(m).upper() for m in entry.get("methods") or ("GET", "POST")
            ),
            allowed_tails=frozenset(entry.get("allowed_tails") or ()),
            allowed_query_keys=(
                frozenset(entry["allowed_query_keys"])
                if entry.get("allowed_query_keys") is not None
                else None
            ),
            allow_insecure_upstream=bool(entry.get("allow_insecure_upstream")),
        )
        routes[route.name] = route
    return routes


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="cotf-brokerd",
        description="Privsep credential/command/approval broker (Unix socket).",
    )
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--socket", type=Path, default=None, dest="socket_path")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="JSON file naming credential routes (no credential values)",
    )
    parser.add_argument(
        "--allow-uid",
        type=int,
        action="append",
        default=[],
        help="uid allowed to call brokerd (repeatable; default: own uid)",
    )
    parser.add_argument(
        "--workspace-root",
        type=Path,
        action="append",
        default=[],
        help="directory command_run may run in (repeatable; default: data dir)",
    )
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument(
        "--host-default-broker",
        action="store_true",
        help="host the HTTP credential broker (default routes) in this process",
    )
    parser.add_argument("--parent-pid", type=int, default=0)
    parser.add_argument(
        "--keychain", action=argparse.BooleanOptionalAction, default=True
    )
    parser.add_argument("--codex", action=argparse.BooleanOptionalAction, default=False)
    parser.add_argument(
        "--tools-file",
        type=Path,
        default=None,
        help="JSON list of command tool definitions (operator config, no secrets)",
    )
    parser.add_argument(
        "--extra-routes-file",
        type=Path,
        default=None,
        help="JSON list of extra hosted route specs (no credential values)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    data_dir = args.data_dir or default_data_dir()
    socket_dir = (
        args.socket_path or data_dir / SOCKET_DIRNAME / SOCKET_FILENAME
    ).parent
    socket_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(socket_dir, 0o700)
    data_dir.mkdir(parents=True, exist_ok=True)

    # Host the HTTP credential broker here, in brokerd, when the
    # frontend spawned us for that: routes (and their credentials) are
    # built in this process and never exist in the frontend. Scope
    # widening has no operator channel on this side, so the hosted
    # broker gets no approval gate and scope misses fail closed.
    http_broker = None
    http_loop: asyncio.AbstractEventLoop | None = None
    if args.host_default_broker:
        extra_routes: list[dict[str, Any]] = []
        if args.extra_routes_file is not None:
            extra_routes = json.loads(args.extra_routes_file.read_text())
        routes = _hosted_routes(
            keychain=args.keychain, codex=args.codex, extra_routes=extra_routes
        )
        if routes:
            from claude_on_the_fly import broker as broker_mod

            http_broker = broker_mod.Broker(routes, approvals=None)
            http_loop = asyncio.new_event_loop()

            def _serve_http() -> None:
                assert http_loop is not None and http_broker is not None
                asyncio.set_event_loop(http_loop)
                http_loop.run_until_complete(http_broker.start())
                http_loop.run_forever()

            threading.Thread(
                target=_serve_http, name="cotf-brokerd-http", daemon=True
            ).start()
            deadline = time.monotonic() + 30.0
            while http_broker._port is None and time.monotonic() < deadline:
                time.sleep(0.02)
            if http_broker._port is None:
                raise RuntimeError("hosted credential broker did not start")
            logger.info(
                "brokerd: hosting credential broker on 127.0.0.1:%d routes=%s",
                http_broker._port,
                [route.prefix for route in routes],
            )
        else:
            logger.warning("brokerd: no provisioned credential routes to host")
    tools = None
    if args.tools_file is not None:
        tools = _tools_from_serialized(json.loads(args.tools_file.read_text()))

    # Fresh token per start: restarting brokerd revokes every client
    # that read the old one.
    token = secrets.token_urlsafe(32)
    token_path = socket_dir / TOKEN_FILENAME
    config = BrokerdConfig(
        data_dir=data_dir,
        socket_path=args.socket_path,
        token=token,
        allowed_uids=frozenset(args.allow_uid) if args.allow_uid else None,
        routes=_routes_from_config(args.config),
        tools=tools,
        # Standalone brokerd confines command_run to the data dir by
        # default; a frontend-spawned one relies on per-turn workspace
        # bindings instead (roots only when explicitly passed).
        workspace_roots=tuple(args.workspace_root)
        or (() if args.host_default_broker else (data_dir,)),
        decisions_path=socket_dir / DECISIONS_FILENAME,
        http_broker=http_broker,
    )
    # Bind first, publish the token second. Writing the token first left
    # a live credential on disk pointing at a socket that might never
    # open (bind failure, a brokerd already running) -- and a frontend
    # that read it would authenticate to the *other* brokerd with a
    # token it never issued, or fail confusingly. A bound-but-not-yet-
    # serving socket queues connects in its backlog, so no client races
    # a tokenless brokerd either.
    server = BrokerdServer(Brokerd(config))
    try:
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(token + "\n")
        os.chmod(token_path, 0o600)
    except BaseException:
        server.server_close()
        with contextlib.suppress(FileNotFoundError):
            server.socket_path.unlink()
        raise
    logger.info(
        "brokerd: pid=%d listening on %s (routes: %s)",
        os.getpid(),
        server.socket_path,
        ", ".join(sorted(config.routes)) or "none",
    )

    def _stop(signum: int, frame: object) -> None:
        # shutdown() must not run in the serve_forever thread; a signal
        # handler runs in the main thread, which is that thread here.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    if args.parent_pid:
        # A frontend-spawned brokerd must not outlive its frontend as
        # an orphan holding credentials. Poll for parent death (ppid
        # change covers reparenting; kill covers the rest) and stop.
        def _parent_watchdog() -> None:
            while True:
                time.sleep(1.0)
                alive = os.getppid() == args.parent_pid
                if alive:
                    try:
                        os.kill(args.parent_pid, 0)
                    except OSError:
                        alive = False
                if not alive:
                    logger.warning(
                        "brokerd: parent frontend pid=%d gone; shutting down",
                        args.parent_pid,
                    )
                    server.shutdown()
                    return

        threading.Thread(
            target=_parent_watchdog, name="cotf-brokerd-parent", daemon=True
        ).start()
    try:
        server.serve_forever()
    finally:
        if http_broker is not None and http_loop is not None:
            future = asyncio.run_coroutine_threadsafe(http_broker.stop(), http_loop)
            with contextlib.suppress(Exception):
                future.result(timeout=5)
            http_loop.call_soon_threadsafe(http_loop.stop)
        server.server_close()
        with contextlib.suppress(FileNotFoundError):
            server.socket_path.unlink()
        with contextlib.suppress(FileNotFoundError):
            token_path.unlink()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

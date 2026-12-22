"""Gap tests for cotf-brokerd: the refusals and bounds the first suite skipped.

Each test pins an outcome a caller or an attacker can observe: what brokerd
refuses, what it never lets cross the socket, what it cleans up. Most go
through ``Brokerd.handle`` with a fabricated same-uid peer, so no socket is
needed; the transport, client and ``main()`` tests use a real Unix socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import io
import json
import logging
import os
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

import claude_on_the_fly
from claude_on_the_fly import (
    broker,
    brokerd,
    codex_auth,
    commands,
    envfile,
    permissions,
    policy,
    sandbox_routes,
    settings,
    taint,
)
from claude_on_the_fly.brokerd import (
    Brokerd,
    BrokerdClient,
    BrokerdConfig,
    BrokerdError,
    CredentialRoute,
    PeerCredentials,
    PidIdentity,
    RemoteBroker,
    _RouteInfo,
)
from claude_on_the_fly.commands import ShimmedTool

SECRET = "sk-gap-credential-value-98765"
TOKEN = "gap-token-value"
OWN = PeerCredentials(
    pid=os.getpid(), uid=os.getuid(), gid=os.getgid(), mechanism="test"
)


@pytest.fixture
def short_tmp():
    """Short data dir: AF_UNIX paths are capped near 104 bytes on macOS.

    Named apart from pytest's `tmp_path` so a reader does not assume pytest
    owns its cleanup: it lives in /tmp and only this fixture removes it.
    """
    path = Path(tempfile.mkdtemp(prefix="cotf-bd-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_config(short_tmp: Path, **overrides: Any) -> BrokerdConfig:
    config = BrokerdConfig(data_dir=short_tmp, token=TOKEN)
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


def make_broker(short_tmp: Path, **overrides: Any) -> Brokerd:
    return Brokerd(make_config(short_tmp, **overrides))


def ask(
    broker_: Brokerd, op: str, args: dict[str, Any] | None = None, token: Any = TOKEN
) -> dict[str, Any]:
    return broker_.handle({"op": op, "args": args or {}, "token": token}, OWN)


def ok(response: dict[str, Any]) -> dict[str, Any]:
    assert response["ok"] is True, response
    return response["result"]


def refused(response: dict[str, Any], code: str) -> str:
    assert response["ok"] is False, response
    assert response["error"]["code"] == code, response
    return response["error"]["message"]


@pytest.fixture
def running(short_tmp):
    servers = []

    def start(**overrides: Any):
        server = brokerd.serve(make_config(short_tmp, **overrides))
        servers.append(server)
        return server, BrokerdClient(server.socket_path, TOKEN)

    yield start
    for server in servers:
        server.shutdown_and_close()


# --- peer credentials -----------------------------------------------------


def as_socket(conn: object) -> socket.socket:
    return cast(socket.socket, conn)


class _FakeConn:
    def __init__(self, raw: bytes = b"", error: OSError | None = None) -> None:
        self.raw = raw
        self.error = error
        self.requested_size = 0

    def getsockopt(self, level: int, option: int, size: int) -> bytes:
        self.requested_size = size
        if self.error is not None:
            raise self.error
        return self.raw


def test_peer_credentials_reads_so_peercred_on_linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    conn = _FakeConn(struct.pack("iII", 4242, 1000, 1001))
    peer = brokerd.peer_credentials(as_socket(conn))
    assert peer == PeerCredentials(
        pid=4242, uid=1000, gid=1001, mechanism="so_peercred"
    )
    assert conn.requested_size == struct.calcsize("iII")


def test_peer_credentials_fail_soft_when_the_kernel_call_errors(monkeypatch, caplog):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    conn = _FakeConn(error=OSError(9, "bad fd"))
    with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.brokerd"):
        peer = brokerd.peer_credentials(as_socket(conn))
    # No uid claim: authorize() then relies on the token alone.
    assert peer == PeerCredentials(None, None, None, "unavailable")
    assert "SO_PEERCRED failed" in caplog.text


def test_peer_credentials_unavailable_on_other_platforms(monkeypatch):
    monkeypatch.setattr(sys, "platform", "freebsd14")
    peer = brokerd.peer_credentials(as_socket(_FakeConn()))
    assert peer == PeerCredentials(None, None, None, "unavailable")
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delattr(socket, "SO_PEERCRED", raising=False)
    assert brokerd.peer_credentials(as_socket(_FakeConn())).mechanism == ("unavailable")


# --- the default upstream transport ------------------------------------------


@pytest.fixture
def http_upstream(monkeypatch):
    """Loopback upstream recording what it saw; redirects and 4xx included."""
    seen: list[tuple[str, str, bytes, dict[str, str]]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def _reply(self, status: int, body: bytes, extra: list[tuple[str, str]]):
            self.send_response(status)
            for key, value in extra:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _handle(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length) if length else b""
            seen.append((self.command, self.path, body, dict(self.headers)))
            if self.path == "/redirect":
                self._reply(302, b"moved", [("Location", "/target")])
            elif self.path == "/missing":
                self._reply(404, b"nope", [])
            else:
                self._reply(200, b"hello", [("X-Upstream", "yes")])

        do_GET = _handle
        do_POST = _handle

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    # Never let an ambient system proxy see the loopback requests.
    real_build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: real_build_opener(urllib.request.ProxyHandler({}), *handlers),
    )
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()
    server.server_close()


def test_urllib_transport_returns_status_headers_and_body(http_upstream):
    base, seen = http_upstream
    status, headers, body = brokerd._urllib_transport(
        "POST", f"{base}/ok", {"X-Probe": "1"}, b"payload", 5.0
    )
    assert (status, body) == (200, b"hello")
    assert headers["X-Upstream"] == "yes"
    method, path, sent_body, sent_headers = seen[0]
    assert (method, path, sent_body) == ("POST", "/ok", b"payload")
    assert sent_headers["X-Probe"] == "1"


def test_urllib_transport_returns_http_errors_as_the_upstream_answer(http_upstream):
    base, _ = http_upstream
    status, _headers, body = brokerd._urllib_transport(
        "GET", f"{base}/missing", {}, b"", 5.0
    )
    assert (status, body) == (404, b"nope")


def test_urllib_transport_never_follows_a_redirect(http_upstream):
    # A followed redirect would carry the injected credential header to
    # whatever host the upstream named. The 3xx is returned instead.
    base, seen = http_upstream
    status, headers, _body = brokerd._urllib_transport(
        "GET", f"{base}/redirect", {"X-Api-Key": SECRET}, b"", 5.0
    )
    assert status == 302
    assert headers["Location"] == "/target"
    assert [entry[1] for entry in seen] == ["/redirect"]


# --- data dir and pid identity ----------------------------------------------


def test_default_data_dir_prefers_the_environment_then_home(short_tmp, monkeypatch):
    assert brokerd.default_data_dir({"COTF_DATA_DIR": "/srv/cotf"}) == Path("/srv/cotf")
    monkeypatch.setenv("HOME", str(short_tmp))
    assert brokerd.default_data_dir({}) == short_tmp / ".claude-on-the-fly"
    monkeypatch.setenv("COTF_DATA_DIR", str(short_tmp / "from-env"))
    assert brokerd.default_data_dir() == short_tmp / "from-env"


def _fake_proc_tree(
    monkeypatch, root: Path, *, cmdline: bytes, btime: bool = True
) -> Path:
    """Redirect the module's `/proc` reads to a directory it can read here."""
    proc = root / "proc" / "123"
    proc.mkdir(parents=True)
    (proc / "cmdline").write_bytes(cmdline)
    # Field 2 (comm) holds spaces and a paren; field 22 (index 19 after the
    # state field) is the start time in clock ticks.
    fields = ["S"] + ["0"] * 18 + ["5000"] + ["0", "0"]
    (proc / "stat").write_text("123 (we ird) name) " + " ".join(fields))
    (root / "proc" / "stat").write_text(
        "cpu 1 2 3\n" + ("btime 1000000\n" if btime else "")
    )
    real_path = brokerd.Path

    def redirected(*parts: Any) -> Path:
        first = str(parts[0]) if parts else ""
        if first.startswith("/proc"):
            return real_path(str(root) + first, *parts[1:])
        return real_path(*parts)

    monkeypatch.setattr(brokerd, "Path", redirected)
    return proc


def test_linux_pid_identity_parses_proc(short_tmp, monkeypatch):
    _fake_proc_tree(monkeypatch, short_tmp, cmdline=b"python\0-m\0brokerd\0")
    identity = brokerd._linux_pid_identity(123)
    assert identity.cmdline == "python -m brokerd"
    ticks = os.sysconf("SC_CLK_TCK")
    assert identity.start_time == pytest.approx(1_000_000 + 5000 / ticks)
    assert identity.uid == os.getuid()
    assert identity.pid == 123


def test_linux_pid_identity_without_boot_time_has_no_start_time(short_tmp, monkeypatch):
    _fake_proc_tree(monkeypatch, short_tmp, cmdline=b"daemon\0", btime=False)
    assert brokerd._linux_pid_identity(123).start_time is None


def test_linux_pid_identity_refuses_an_empty_cmdline(short_tmp, monkeypatch):
    # Zombies and kernel threads are not daemons the TUI may kill.
    _fake_proc_tree(monkeypatch, short_tmp, cmdline=b"")
    with pytest.raises(ProcessLookupError, match="no cmdline"):
        brokerd._linux_pid_identity(123)


def test_pid_identity_dispatch(short_tmp, monkeypatch):
    with pytest.raises(ProcessLookupError, match="invalid pid"):
        brokerd.pid_identity(0)
    with pytest.raises(ProcessLookupError, match="invalid pid"):
        brokerd.pid_identity(-5)
    monkeypatch.setattr(sys, "platform", "linux")
    _fake_proc_tree(monkeypatch, short_tmp, cmdline=b"brokerd\0")
    assert brokerd.pid_identity(123).cmdline == "brokerd"
    with pytest.raises(ProcessLookupError, match="does not exist"):
        brokerd.pid_identity(999)


# --- path tail validation ----------------------------------------------------

_SCOPED = CredentialRoute(
    name="scoped",
    upstream="https://api.example.com",
    header="x-key",
    allowed_tails=frozenset({"/v1/messages"}),
)
_OPEN = CredentialRoute(name="open", upstream="https://api.example.com", header="x-key")


@pytest.mark.parametrize(
    "tail",
    [
        "",
        None,
        123,
        "relative/path",
        "https://evil.example/x",
        "//evil.example/x",
        "/a\\b",
        "/a#frag",
        "/a b",
        "/a\x00b",
        "/../etc/passwd",
        "/a/./b",
        "/a/%2e%2e/b",
        "/%252e%252e/x",
        "/a%2fb",
        "/a%5cb",
        "/%25252541",
    ],
)
def test_validated_tail_refuses_every_ambiguous_spelling(tail):
    with pytest.raises(BrokerdError) as excinfo:
        brokerd._validated_tail(_OPEN, tail)
    assert excinfo.value.code == "bad_request"


def test_validated_tail_scope_and_query_policy():
    assert brokerd._validated_tail(_SCOPED, "/v1/messages") == (
        "/v1/messages",
        "/v1/messages",
    )
    with pytest.raises(BrokerdError) as other:
        brokerd._validated_tail(_SCOPED, "/v1/files")
    assert other.value.code == "path_not_allowed"
    # A scoped route with no query policy carries no query at all.
    with pytest.raises(BrokerdError) as widened:
        brokerd._validated_tail(_SCOPED, "/v1/messages?admin=true")
    assert widened.value.code == "path_not_allowed"
    assert "admin" in widened.value.message
    permissive = CredentialRoute(
        name="q",
        upstream="https://api.example.com",
        header="x-key",
        allowed_tails=frozenset({"/v1/messages"}),
        allowed_query_keys=frozenset({"beta"}),
    )
    assert brokerd._validated_tail(permissive, "/v1/messages?beta=1")[0] == (
        "/v1/messages?beta=1"
    )
    with pytest.raises(BrokerdError):
        brokerd._validated_tail(permissive, "/v1/messages?beta=1&admin=1")
    assert brokerd._validated_tail(_OPEN, "/anything?free=1")[1] == "/anything"


# --- bounded subprocess runner -----------------------------------------------


def _process_gone(pid: int) -> bool:
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        state = subprocess.run(
            ["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True
        ).stdout.strip()
        if not state or state.startswith("Z"):
            return True
        time.sleep(0.05)
    return False


def test_run_capped_timeout_kills_the_whole_process_group(short_tmp):
    # The shell forks a grandchild: killing only the leader would orphan it.
    started = time.monotonic()
    rc, out, _err, _truncated, timed_out = brokerd._run_capped(
        ["sh", "-c", "sleep 30 & echo $!; wait"],
        cwd=str(short_tmp),
        env={"PATH": os.environ["PATH"]},
        stdin_data=b"",
        timeout=0.5,
    )
    assert timed_out is True
    assert rc == -signal.SIGKILL
    assert time.monotonic() - started < 10
    grandchild = int(out.decode().split()[0])
    assert _process_gone(grandchild)


def test_run_capped_survives_a_child_that_never_reads_stdin(short_tmp):
    rc, out, _err, truncated, timed_out = brokerd._run_capped(
        ["true"],
        cwd=str(short_tmp),
        env={"PATH": os.environ["PATH"]},
        stdin_data=b"x" * (4 << 20),
        timeout=10.0,
    )
    assert (rc, out, truncated, timed_out) == (0, b"", False, False)


class _FakeStdin:
    def write(self, data: bytes) -> int:
        return len(data)

    def close(self) -> None:
        pass


class _ClosedStream(io.BytesIO):
    def read(self, size: int | None = -1) -> bytes:
        raise ValueError("I/O operation on closed file")


class _BrokenStream:
    def read(self, size: int = -1) -> bytes:
        raise OSError(5, "input/output error")


class _FakeProcess:
    pid = 2**22 + 7
    stdin = _FakeStdin()
    stdout = _ClosedStream()
    stderr = _BrokenStream()

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass

    def wait(self, timeout: float | None = None) -> int:
        return 0


def test_run_capped_treats_unreadable_pipes_as_end_of_output(short_tmp, monkeypatch):
    monkeypatch.setattr(brokerd.subprocess, "Popen", _FakeProcess)
    result = brokerd._run_capped(
        ["anything"], cwd=str(short_tmp), env={}, stdin_data=b"", timeout=1.0
    )
    assert result == (0, b"", b"", False, False)


# --- request framing ---------------------------------------------------------


def test_handle_refuses_non_object_requests_and_args(short_tmp):
    b = make_broker(short_tmp)
    for request in ("ping", ["ping"], 7, None):
        response = b.handle(request, OWN)
        assert refused(response, "bad_request") == "request must be a JSON object"
    response = b.handle({"op": "ping", "args": ["x"], "token": TOKEN}, OWN)
    assert refused(response, "bad_request") == "args must be an object"


def test_handle_hides_internal_errors_from_the_caller(short_tmp, monkeypatch, caplog):
    b = make_broker(short_tmp)

    def explode(args: Any, peer: Any) -> None:
        raise RuntimeError(f"disk path /secret/{SECRET}")

    monkeypatch.setattr(b, "_op_ping", explode)
    with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.brokerd"):
        response = ask(b, "ping")
    assert refused(response, "internal") == "internal brokerd error"
    assert SECRET not in json.dumps(response)
    assert "internal error handling request" in caplog.text


# --- credential sources ------------------------------------------------------


def _route(**overrides: Any) -> CredentialRoute:
    fields: dict[str, Any] = {
        "name": "svc",
        "upstream": "https://api.example.com",
        "header": "x-key",
        "secret": SECRET,
    }
    fields.update(overrides)
    return CredentialRoute(**fields)


def test_route_secret_reads_the_keychain_and_reports_a_missing_item(
    short_tmp, monkeypatch
):
    b = make_broker(short_tmp)
    monkeypatch.setattr(broker, "read_keychain", lambda service: f"kc-{service}")
    assert b._route_secret(_route(secret="", keychain_service="svc-a")) == "kc-svc-a"

    def missing(service: str) -> str:
        raise KeyError(service)

    monkeypatch.setattr(broker, "read_keychain", missing)
    with pytest.raises(BrokerdError) as excinfo:
        b._route_secret(_route(secret="", keychain_service="svc-a"))
    assert excinfo.value.code == "credential_unavailable"
    assert "keychain item unavailable" in excinfo.value.message


def test_route_secret_env_var_merges_the_data_dir_dotenv_file_winning(
    short_tmp, monkeypatch
):
    (short_tmp / ".env").write_text("BROKERD_GAP_KEY=from-file\n")
    monkeypatch.setenv("BROKERD_GAP_KEY", "from-process")
    b = make_broker(short_tmp)  # environ=None: brokerd's own env plus the file
    route = _route(secret="", env_var="BROKERD_GAP_KEY")
    assert b._route_secret(route) == "from-file"
    with pytest.raises(BrokerdError) as unset:
        b._route_secret(_route(secret="", env_var="BROKERD_GAP_NOT_SET"))
    assert unset.value.code == "credential_unavailable"
    assert "BROKERD_GAP_NOT_SET is not set" in unset.value.message


def test_route_secret_without_any_source_fails_closed(short_tmp):
    with pytest.raises(BrokerdError) as excinfo:
        make_broker(short_tmp)._route_secret(_route(secret=""))
    assert excinfo.value.code == "credential_unavailable"
    assert "no credential source" in excinfo.value.message


# --- credential_route ----------------------------------------------------------


class _Transport:
    def __init__(self, status: int = 200, body: bytes = b"ok", headers=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.status = status
        self.body = body
        self.headers = headers or {}

    def __call__(self, method, url, headers, body, timeout):
        self.calls.append(
            {"method": method, "url": url, "headers": dict(headers), "body": body}
        )
        return self.status, self.headers, self.body


def _route_broker(short_tmp: Path, transport: Any, **route_overrides: Any) -> Brokerd:
    route = _route(**route_overrides)
    return make_broker(
        short_tmp, routes={route.name: route}, upstream_transport=transport
    )


def test_credential_route_rejects_an_upstream_that_is_not_a_url(short_tmp):
    transport = _Transport()
    b = _route_broker(short_tmp, transport, upstream="not-a-url")
    assert "not a URL" in refused(
        ask(b, "credential_route", {"route": "svc"}), "bad_route"
    )
    assert transport.calls == []


@pytest.mark.parametrize(
    "upstream",
    ["https://169.254.169.254", "https://10.0.0.5:8443", "https://[::1]"],
)
def test_credential_route_refuses_upstreams_in_blocked_ranges(short_tmp, upstream):
    transport = _Transport()
    b = _route_broker(short_tmp, transport, upstream=upstream)
    message = refused(ask(b, "credential_route", {"route": "svc"}), "bad_route")
    assert "blocked range" in message
    assert transport.calls == []


def test_credential_route_allows_a_local_upstream_only_by_explicit_opt_in(short_tmp):
    transport = _Transport()
    b = _route_broker(
        short_tmp,
        transport,
        upstream="http://127.0.0.1:8080",
        allow_insecure_upstream=True,
    )
    ok(ask(b, "credential_route", {"route": "svc", "path": "/v1/x"}))
    assert transport.calls[0]["url"] == "http://127.0.0.1:8080/v1/x"


def test_credential_route_refuses_a_malformed_body_before_calling_upstream(short_tmp):
    transport = _Transport()
    b = _route_broker(short_tmp, transport)
    response = ask(b, "credential_route", {"route": "svc", "body_b64": "!!not-b64!!"})
    assert refused(response, "bad_request") == "body_b64 is not valid base64"
    response = ask(b, "credential_route", {"route": "svc", "headers": ["x"]})
    assert refused(response, "bad_request") == "headers must be an object"
    assert transport.calls == []


def test_credential_route_sends_a_text_body_as_utf8(short_tmp):
    transport = _Transport()
    b = _route_broker(short_tmp, transport)
    ok(ask(b, "credential_route", {"route": "svc", "method": "post", "body": "héllo"}))
    assert transport.calls[0]["method"] == "POST"
    assert transport.calls[0]["body"] == "héllo".encode()


def test_credential_route_caller_cannot_override_the_injected_header(short_tmp):
    transport = _Transport()
    b = _route_broker(short_tmp, transport, header="x-custom-auth", value_prefix="Tok ")
    ok(
        ask(
            b,
            "credential_route",
            {
                "route": "svc",
                "headers": {
                    "X-Custom-Auth": "evil",
                    "Authorization": "Bearer evil",
                    "X-Trace": "keep",
                },
            },
        )
    )
    sent = transport.calls[0]["headers"]
    assert sent == {"X-Trace": "keep", "x-custom-auth": f"Tok {SECRET}"}


def test_credential_route_upstream_failure_names_only_the_exception_type(
    short_tmp, caplog
):
    def failing(*args: Any) -> None:
        raise ConnectionError(f"could not reach https://api.example.com {SECRET}")

    b = _route_broker(short_tmp, failing)
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        response = ask(b, "credential_route", {"route": "svc"})
    assert refused(response, "upstream_error") == (
        "upstream request failed (ConnectionError)"
    )
    assert SECRET not in json.dumps(response)
    assert SECRET not in caplog.text


def test_credential_route_refuses_an_oversized_upstream_response(
    short_tmp, monkeypatch
):
    monkeypatch.setattr(brokerd, "_MAX_UPSTREAM_BYTES", 8)
    b = _route_broker(short_tmp, _Transport(body=b"x" * 9))
    message = refused(ask(b, "credential_route", {"route": "svc"}), "upstream_error")
    assert "exceeds the broker cap" in message
    ok(
        ask(
            _route_broker(short_tmp, _Transport(body=b"x" * 8)),
            "credential_route",
            {"route": "svc"},
        )
    )


# --- tool table --------------------------------------------------------------


def test_tools_loads_operator_config_and_reports_absent_binaries(
    short_tmp, monkeypatch, caplog
):
    present = ShimmedTool(name="sh", allow=((),))
    missing = ShimmedTool(name="cotf-no-such-binary-zzz", allow=((),))
    monkeypatch.setattr(commands, "load_tools", lambda: (present, missing))
    b = make_broker(short_tmp)  # tools=None: brokerd loads the operator config
    with caplog.at_level(logging.INFO, logger="claude_on_the_fly.brokerd"):
        table = b._tools()
    assert set(table) == {"sh"}
    assert "tools not on PATH: cotf-no-such-binary-zzz" in caplog.text
    # An absent tool is not brokered: the answer is a refusal, not an exec.
    result = ok(ask(b, "command_run", {"tool": "cotf-no-such-binary-zzz"}))
    assert (result["rc"], result["refused"]) == (127, True)


# --- command_run -------------------------------------------------------------


@pytest.fixture
def tools(short_tmp, monkeypatch):
    bindir = short_tmp / "bin"
    bindir.mkdir()
    (bindir / "faketool").write_text(
        "#!/bin/sh\n"
        'echo "args: $@"\n'
        'echo "cwd: $(pwd -P)"\n'
        'echo "pass: ${BROKERD_GAP_PASS:-absent}"\n'
        'echo "leak: ${BROKERD_GAP_LEAK:-absent}"\n'
    )
    (bindir / "slowtool").write_text("#!/bin/sh\nsleep 30\n")
    for script in bindir.iterdir():
        script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    return (
        ShimmedTool(
            name="faketool",
            allow=((),),
            env_passthrough=frozenset({"BROKERD_GAP_PASS"}),
        ),
        ShimmedTool(name="slowtool", allow=((),)),
    )


def run_command(b: Brokerd, tool: str = "faketool", argv=("go",), **args: Any):
    return ok(ask(b, "command_run", {"tool": tool, "argv": list(argv), **args}))


def assert_refused(result: dict[str, Any], rc: int, text: str) -> None:
    assert result["refused"] is True
    assert result["rc"] == rc
    assert text in result["stderr"]
    assert result["stdout"] == ""


def test_command_run_defaults_cwd_to_the_workspace_binding(short_tmp, tools):
    workspace = short_tmp / "ws"
    workspace.mkdir()
    b = make_broker(short_tmp, tools=tools)
    result = run_command(b, workspace=str(workspace))
    assert result["refused"] is False
    assert f"cwd: {workspace.resolve()}" in result["stdout"]


def test_command_run_defaults_cwd_to_the_first_root_then_the_data_dir(short_tmp, tools):
    root = short_tmp / "root"
    root.mkdir()
    rooted = make_broker(short_tmp, tools=tools, workspace_roots=(root,))
    assert f"cwd: {root.resolve()}" in run_command(rooted)["stdout"]
    bare = make_broker(short_tmp, tools=tools)
    assert f"cwd: {short_tmp.resolve()}" in run_command(bare)["stdout"]


def test_command_run_rechecks_the_workspace_binding_on_its_own_side(short_tmp, tools):
    workspace = short_tmp / "ws"
    elsewhere = short_tmp / "elsewhere"
    workspace.mkdir()
    elsewhere.mkdir()
    b = make_broker(short_tmp, tools=tools)
    result = run_command(b, workspace=str(workspace), cwd=str(elsewhere))
    assert_refused(result, 126, "outside the configured workspace roots")
    roots = make_broker(short_tmp, tools=tools, workspace_roots=(workspace,))
    assert_refused(
        run_command(roots, cwd=str(elsewhere)), 126, "outside the configured workspace"
    )


def test_command_run_refuses_path_arguments_that_escape_the_workspace(short_tmp, tools):
    b = make_broker(short_tmp, tools=tools)
    for argv in (["/etc/passwd"], ["../outside"]):
        result = run_command(b, argv=argv, workspace=str(short_tmp))
        assert_refused(result, 126, "path arguments are not allowed")


def test_command_run_requires_argv_to_be_a_list_of_strings(short_tmp, tools):
    b = make_broker(short_tmp, tools=tools)
    for argv in ("go", ["go", 1], {"a": 1}):
        response = ask(b, "command_run", {"tool": "faketool", "argv": argv})
        assert refused(response, "bad_request") == "argv must be a list of strings"


def test_command_run_busy_broker_refuses_instead_of_queueing(short_tmp, tools):
    class Saturated:
        released = 0

        def acquire(self, timeout: float) -> bool:
            return False

        def release(self) -> None:
            self.released += 1

    b = make_broker(short_tmp, tools=tools)
    saturated = Saturated()
    b._command_semaphore = cast(Any, saturated)
    assert_refused(run_command(b), 126, "command broker is busy")
    # A slot never taken is never released.
    assert saturated.released == 0


@pytest.mark.parametrize("verdict", [policy.Verdict.DENY, policy.Verdict.ASK])
def test_command_run_policy_deny_and_ask_both_refuse(
    short_tmp, tools, monkeypatch, verdict
):
    seen: list[tuple[str, ...]] = []

    def gate(kind: str, *subject: Any) -> policy.Decision:
        seen.append((kind, *subject))
        return policy.Decision(verdict=verdict)

    monkeypatch.setattr(policy, "gate", gate)
    result = run_command(make_broker(short_tmp, tools=tools), argv=("go", "now"))
    assert_refused(result, 126, "denied by policy")
    assert seen == [("command", ["faketool", "go", "now"])]


def test_command_run_refuses_execution_of_tainted_content(
    short_tmp, tools, monkeypatch
):
    def check(self: Any, argv: list[str], cwd: Path | None = None) -> str:
        assert argv == ["faketool", "go"]
        return "execution-risk taint: cloned content"

    monkeypatch.setattr(taint.TaintRegistry, "check_execution", check)
    result = run_command(make_broker(short_tmp, tools=tools))
    assert_refused(result, 126, "execution-risk taint: cloned content")


def test_command_run_refuses_a_tainted_workspace_file_through_the_real_registry(
    short_tmp, tools, monkeypatch
):
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", short_tmp / "data")
    monkeypatch.setenv("COTF_TAINT", "enforce")
    workspace = short_tmp / "ws"
    workspace.mkdir()
    script = workspace / "payload.sh"
    script.write_text("echo pwned\n", encoding="utf-8")
    taint.TaintRegistry().mark(script, source="download")
    b = make_broker(short_tmp, tools=tools)
    result = run_command(b, argv=("payload.sh",), workspace=str(workspace))
    assert_refused(result, 126, "payload.sh came from outside content")


def test_command_run_binary_vanishing_from_path_is_not_found(
    short_tmp, tools, monkeypatch
):
    b = make_broker(short_tmp, tools=tools)
    b._tools()  # PATH was right when the table was built
    monkeypatch.setattr(shutil, "which", lambda name: None)
    assert_refused(run_command(b), 127, "faketool not found")


def test_command_run_environment_is_essentials_plus_declared_passthrough(
    short_tmp, tools
):
    b = make_broker(
        short_tmp,
        tools=tools,
        environ={
            "PATH": os.environ["PATH"],
            "BROKERD_GAP_PASS": "declared",
            "BROKERD_GAP_LEAK": "undeclared-secret",
        },
    )
    out = run_command(b)["stdout"]
    assert "pass: declared" in out
    assert "leak: absent" in out
    assert "undeclared-secret" not in out


def test_command_run_timeout_argument_is_validated_clamped_and_enforced(
    short_tmp, tools, monkeypatch
):
    b = make_broker(short_tmp, tools=tools)
    response = ask(
        b, "command_run", {"tool": "faketool", "argv": ["go"], "timeout": "soon"}
    )
    assert refused(response, "bad_request") == "timeout must be a number"

    recorded: list[float] = []

    def fake_run(argv: list[str], **kwargs: Any):
        recorded.append(kwargs["timeout"])
        return 0, b"", b"", False, False

    monkeypatch.setattr(brokerd, "_run_capped", fake_run)
    run_command(b, timeout=10**6)
    run_command(b, timeout=2.5)
    assert recorded == [brokerd._MAX_COMMAND_TIMEOUT, 2.5]


def test_command_run_timeout_kills_and_reports_124(short_tmp, tools):
    b = make_broker(short_tmp, tools=tools)
    started = time.monotonic()
    result = run_command(b, tool="slowtool", argv=(), timeout=0.5)
    assert result["rc"] == 124
    assert result["refused"] is False
    assert "slowtool timed out after" in result["stderr"]
    assert time.monotonic() - started < 15


def test_command_run_refuses_when_the_workspace_changes_before_exec(
    short_tmp, tools, monkeypatch
):
    b = make_broker(short_tmp, tools=tools)
    with monkeypatch.context() as swapped:
        swapped.setattr(commands, "cwd_unchanged", lambda path, identity: False)
        assert_refused(run_command(b), 126, "workspace changed under the broker")

    # The path arguments are re-judged too: clean at the first check,
    # unsafe by the final one.
    answers = iter([None, "/etc/passwd"])
    monkeypatch.setattr(
        commands, "_unsafe_path_argument", lambda *a, **k: next(answers)
    )
    assert_refused(run_command(b), 126, "workspace changed under the broker")


def test_command_run_charges_the_policy_quota_and_refuses_when_spent(
    short_tmp, tools, monkeypatch
):
    quota = policy.Quota(limit=1)
    decision = policy.Decision(
        verdict=policy.Verdict.ALLOW,
        entry=cast(Any, SimpleNamespace(name="entry-one")),
        quota=quota,
    )
    monkeypatch.setattr(policy, "gate", lambda kind, *subject: decision)
    b = make_broker(short_tmp, tools=tools)
    charged: list[str] = []
    real_charge = b._quota.charge
    monkeypatch.setattr(
        b._quota,
        "charge",
        lambda key, q: charged.append(key) or real_charge(key, q),
    )
    assert run_command(b)["refused"] is False
    assert_refused(run_command(b), 126, "policy quota exhausted")
    assert charged == ["entry-one", "entry-one"]

    # An allow decision with no entry is keyed by the command itself.
    anonymous = policy.Decision(verdict=policy.Verdict.ALLOW, quota=quota)
    monkeypatch.setattr(policy, "gate", lambda kind, *subject: anonymous)
    fresh = make_broker(short_tmp, tools=tools)
    keys: list[str] = []
    real_fresh_charge = fresh._quota.charge
    monkeypatch.setattr(
        fresh._quota,
        "charge",
        lambda key, q: keys.append(key) or real_fresh_charge(key, q),
    )
    assert run_command(fresh)["refused"] is False
    assert_refused(run_command(fresh), 126, "policy quota exhausted")
    assert keys == ["command:faketool", "command:faketool"]


def test_command_run_cannot_start_the_binary(short_tmp, tools, monkeypatch):
    def cannot(*args: Any, **kwargs: Any):
        raise OSError(8, "Exec format error")

    monkeypatch.setattr(brokerd, "_run_capped", cannot)
    result = run_command(make_broker(short_tmp, tools=tools))
    assert result["rc"] == 127
    assert result["refused"] is True
    assert "cannot run faketool" in result["stderr"]


# --- approval identity and state --------------------------------------------


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"session_id": "abc-1.2_3:x"}, "session:abc-1.2_3:x"),
        ({"session_id": 5}, None),
        ({"session_id": "has space"}, None),
        ({"session_id": "a" * 129}, None),
        ({"session_id": "a" * 128}, "session:" + "a" * 128),
        # The narrower identity wins when both are present.
        ({"session_id": "s1", "workspace": "/tmp"}, "session:s1"),
        ({"workspace": 5}, None),
        ({}, None),
        ({"session_id": "", "workspace": ""}, None),
    ],
)
def test_approval_identity(args, expected):
    assert Brokerd._approval_identity(args) == expected


def test_approval_identity_binds_a_resolved_workspace(short_tmp):
    link = short_tmp / "link"
    link.symlink_to(short_tmp)
    assert Brokerd._approval_identity({"workspace": str(link)}) == (
        f"workspace:{short_tmp.resolve()}"
    )


def test_approval_identity_fails_closed_when_the_path_cannot_resolve(monkeypatch):
    def broken(self: Path, strict: bool = False) -> Path:
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(Path, "resolve", broken)
    assert Brokerd._approval_identity({"workspace": "/anything"}) is None


def test_sweep_drops_expired_asks_orphan_ttls_and_expired_grants(short_tmp):
    b = make_broker(short_tmp)
    now = 1000.0
    live_key = ("s", "subject-live", "scope")
    b._pending_asks = {
        "expired": (live_key, "t1", now - 1),
        "live": (live_key, "t2", now + 60),
    }
    b._pending_ttls = {"expired": 60.0, "live": 60.0, "orphan": 60.0}
    b._grants = {live_key: now + 5, ("s", "old", "scope"): now - 1}
    b._sweep_approval_state(now)
    assert set(b._pending_asks) == {"live"}
    assert set(b._pending_ttls) == {"live"}
    assert set(b._grants) == {live_key}


def test_decision_records_are_truncated_in_memory_and_on_disk(short_tmp):
    path = short_tmp / "decisions.jsonl"
    b = make_broker(short_tmp, decisions_path=path)
    with b._decisions_lock:
        b._record_decision(
            {"subject": "s" * 600, "scope": "c" * 3000, "detail": "d" * 3000, "n": 1}
        )
    kept = b.decisions[-1]
    assert kept["subject"] == "s" * 512 + "...<truncated>"
    assert kept["scope"] == "c" * 2048 + "...<truncated>"
    assert kept["detail"] == "d" * 2048 + "...<truncated>"
    assert json.loads(path.read_text()) == kept


def test_decision_log_failure_is_logged_not_raised(short_tmp, caplog):
    blocker = short_tmp / "blocker"
    blocker.write_text("a file where the log directory should be")
    b = make_broker(short_tmp, decisions_path=blocker / "sub" / "decisions.jsonl")
    with (
        caplog.at_level(logging.ERROR, logger="claude_on_the_fly.brokerd"),
        b._decisions_lock,
    ):
        b._record_decision({"subject": "x"})
    assert "could not append decision record" in caplog.text
    assert b.decisions[-1]["subject"] == "x"


# --- approval_decide ---------------------------------------------------------


def decide(b: Brokerd, **args: Any) -> dict[str, Any]:
    return ask(b, "approval_decide", args)


def call_args(short_tmp: Path, command: str = "make deploy", **extra: Any):
    return {
        "tool_name": "Bash",
        "input": {"command": command},
        "tool_use_id": "tu-1",
        "source": "claude",
        "workspace": str(short_tmp),
        **extra,
    }


def precheck(b: Brokerd, short_tmp: Path, **extra: Any) -> dict[str, Any]:
    return ok(decide(b, **call_args(short_tmp, phase="precheck", **extra)))


def record(b: Brokerd, short_tmp: Path, **extra: Any) -> dict[str, Any]:
    return ok(decide(b, **call_args(short_tmp, phase="record", **extra)))


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ({"tool_use_id": 5}, "tool_use_id must be a string"),
        ({"workspace": 5}, "workspace must be a string"),
        ({"phase": 5}, "phase must be a string"),
        ({"phase": "bogus"}, "unknown phase"),
        ({"source": "forged"}, "unknown source"),
        ({"input": ["not", "an", "object"]}, "input must be an object"),
        ({"tool_name": 7}, "tool_name must be a string"),
        ({"tool_name": "T" * 129}, "tool_name/tool_use_id too long"),
        ({"tool_use_id": "u" * 257}, "tool_name/tool_use_id too long"),
    ],
)
def test_approval_decide_denies_malformed_records(short_tmp, extra, message):
    b = make_broker(short_tmp)
    result = ok(decide(b, **{**call_args(short_tmp), **extra}))
    assert result["behavior"] == "deny"
    assert result["message"] == message


def test_approval_decide_missing_source_means_cotf_and_obeys_its_threshold(short_tmp):
    b = make_broker(short_tmp)
    for source in (None, ""):
        args = call_args(short_tmp, command="git status")
        args["source"] = source
        result = ok(decide(b, **args))
        assert result["behavior"] == "allow"
        assert result["message"] == "below the ask threshold"
    # The same omission on a call worth asking about is still a refusal.
    args = call_args(short_tmp)
    del args["source"]
    assert ok(decide(b, **args))["behavior"] == "deny"


def test_approval_decide_refuses_oversized_subject_or_scope(short_tmp, monkeypatch):
    b = make_broker(short_tmp)
    with monkeypatch.context() as long_subject:
        long_subject.setattr(permissions, "subject_for", lambda call, ws: "s" * 2049)
        result = ok(decide(b, **call_args(short_tmp)))
    assert (result["behavior"], result["message"]) == (
        "deny",
        "subject/scope too long",
    )
    monkeypatch.setattr(permissions, "scope_for", lambda call, digest="": "c" * 8193)
    result = ok(decide(b, **call_args(short_tmp)))
    assert result["message"] == "subject/scope too long"


def test_precheck_allows_a_cotf_call_below_the_ask_threshold(short_tmp):
    b = make_broker(short_tmp)
    result = ok(
        decide(
            b,
            **call_args(
                short_tmp, command="git status", source="cotf", phase="precheck"
            ),
        )
    )
    assert result["behavior"] == "allow"
    assert result["message"] == "below the ask threshold"
    assert "ask_nonce" not in result
    assert b._pending_asks == {}


def test_precheck_without_a_session_or_workspace_identity_denies(short_tmp):
    b = make_broker(short_tmp)
    args = call_args(short_tmp, phase="precheck")
    del args["workspace"]
    result = ok(decide(b, **args))
    assert result["behavior"] == "deny"
    assert result["message"] == "no session/workspace identity"
    assert b._pending_asks == {}


def test_grant_flow_is_bound_to_session_and_expires_with_the_ttl_set_at_precheck(
    short_tmp,
):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1", ttl_seconds=60)
    assert asked["behavior"] == "ask"
    # The recording caller asks for a day; the card's 60 seconds stand.
    granted = record(
        b,
        short_tmp,
        session_id="s1",
        ask_nonce=asked["ask_nonce"],
        granted=True,
        ttl_seconds=86400,
    )
    assert (granted["behavior"], granted["message"]) == ("allow", "approved")
    key = ("session:s1", asked["subject"], asked["scope"])
    assert 0 < b._grants[key] - time.time() <= 60
    standing = precheck(b, short_tmp, session_id="s1")
    assert standing["message"] == "standing grant (brokerd)"
    # Another session may not spend this session's approval.
    assert precheck(b, short_tmp, session_id="s2")["behavior"] == "ask"


@pytest.mark.parametrize(
    "bad_ttl", [0, -5, True, "60", float("inf"), float("nan"), 86401, [1]]
)
def test_precheck_refuses_an_unbounded_or_malformed_ttl(short_tmp, bad_ttl):
    b = make_broker(short_tmp)
    result = precheck(b, short_tmp, session_id="s1", ttl_seconds=bad_ttl)
    assert result["behavior"] == "deny"
    assert result["message"].startswith("ttl_seconds must be")
    assert b._pending_asks == {}
    assert b.decisions[-1]["behavior"] == "deny"


def test_record_without_a_matching_pending_ask_never_mints_a_grant(short_tmp):
    b = make_broker(short_tmp)
    forged = record(b, short_tmp, session_id="s1", ask_nonce="forged", granted=True)
    assert forged["behavior"] == "deny"
    assert forged["message"] == "no matching pending approval ask"
    no_nonce = record(b, short_tmp, session_id="s1", granted=True)
    assert no_nonce["message"] == "no matching pending approval ask"
    assert b._grants == {}


def test_a_nonce_is_single_use_and_bound_to_its_exact_call(short_tmp):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1")
    nonce = asked["ask_nonce"]
    other_command = ok(
        decide(
            b,
            **call_args(
                short_tmp,
                command="rm -rf build",
                phase="record",
                session_id="s1",
                ask_nonce=nonce,
                granted=True,
            ),
        )
    )
    assert other_command["message"] == "no matching pending approval ask"
    # A mismatched record consumed the nonce: the real answer cannot reuse it.
    again = record(b, short_tmp, session_id="s1", ask_nonce=nonce, granted=True)
    assert again["behavior"] == "deny"
    assert b._grants == {}

    asked = precheck(b, short_tmp, session_id="s1")
    wrong_use_id = ok(
        decide(
            b,
            **call_args(
                short_tmp,
                tool_use_id="tu-OTHER",
                phase="record",
                session_id="s1",
                ask_nonce=asked["ask_nonce"],
                granted=True,
            ),
        )
    )
    assert wrong_use_id["behavior"] == "deny"

    asked = precheck(b, short_tmp, session_id="s1")
    first = record(
        b, short_tmp, session_id="s1", ask_nonce=asked["ask_nonce"], granted=True
    )
    assert first["behavior"] == "allow"
    replay = record(
        b, short_tmp, session_id="s1", ask_nonce=asked["ask_nonce"], granted=True
    )
    assert replay["behavior"] == "deny"


def test_an_expired_pending_ask_cannot_be_recorded(short_tmp):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1")
    nonce = asked["ask_nonce"]
    grant_key, tool_use_id, _expiry = b._pending_asks[nonce]
    b._pending_asks[nonce] = (grant_key, tool_use_id, time.time() - 1)
    result = record(b, short_tmp, session_id="s1", ask_nonce=nonce, granted=True)
    assert result["message"] == "no matching pending approval ask"
    assert b._grants == {}


@pytest.mark.parametrize(
    ("granted", "message"),
    [
        ("true", "granted must be a boolean"),
        (1, "granted must be a boolean"),
        (None, "granted must be a boolean"),
        (False, "operator did not approve"),
    ],
)
def test_a_non_approval_revokes_any_standing_grant_for_the_key(
    short_tmp, granted, message
):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1")
    key = ("session:s1", asked["subject"], asked["scope"])
    b._grants[key] = time.time() + 3600  # an earlier approval that raced this ask
    result = record(
        b, short_tmp, session_id="s1", ask_nonce=asked["ask_nonce"], granted=granted
    )
    assert (result["behavior"], result["message"]) == ("deny", message)
    assert key not in b._grants


def test_a_second_ask_for_the_same_call_is_refused_while_one_is_pending(short_tmp):
    b = make_broker(short_tmp)
    assert precheck(b, short_tmp, session_id="s1")["behavior"] == "ask"
    duplicate = precheck(b, short_tmp, session_id="s1")
    assert duplicate["behavior"] == "deny"
    assert "already pending" in duplicate["message"]
    assert len(b._pending_asks) == 1


def test_pending_asks_are_capped(short_tmp):
    b = make_broker(short_tmp, max_pending_asks=1)
    assert precheck(b, short_tmp, session_id="s1")["behavior"] == "ask"
    crowded = ok(
        decide(
            b,
            **call_args(
                short_tmp, command="other thing", phase="precheck", session_id="s1"
            ),
        )
    )
    assert crowded["behavior"] == "deny"
    assert crowded["message"] == "too many pending approval asks"
    assert len(b._pending_asks) == 1


def test_taint_outranks_a_standing_grant_and_burns_the_pending_ask(
    short_tmp, monkeypatch
):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1")
    key = ("session:s1", asked["subject"], asked["scope"])
    b._grants[key] = time.time() + 3600
    monkeypatch.setattr(
        permissions,
        "taint_refusal",
        lambda call, workspace: "tainted: run needs digest",
    )
    tainted_precheck = precheck(b, short_tmp, session_id="s1")
    assert (tainted_precheck["behavior"], tainted_precheck["message"]) == (
        "deny",
        "tainted: run needs digest",
    )
    assert key in b._grants  # only a record clears state
    # phase=record cannot mint a grant over tainted content, and it
    # consumes the nonce and revokes the standing grant.
    result = record(
        b, short_tmp, session_id="s1", ask_nonce=asked["ask_nonce"], granted=True
    )
    assert result["behavior"] == "deny"
    assert key not in b._grants
    assert b._pending_asks == {}
    assert b._pending_ttls == {}


def test_grant_store_is_bounded(short_tmp):
    b = make_broker(short_tmp)
    asked = precheck(b, short_tmp, session_id="s1")
    far = time.time() + 10**6
    b._grants = {("x", str(i), "s"): far for i in range(4096)}
    result = record(
        b, short_tmp, session_id="s1", ask_nonce=asked["ask_nonce"], granted=True
    )
    assert result["behavior"] == "allow"
    assert ("session:s1", asked["subject"], asked["scope"]) not in b._grants
    assert len(b._grants) == 4096


class _Service:
    def __init__(self, verdict: Any) -> None:
        self.verdict = verdict
        self.calls: list[tuple[str, str]] = []

    async def decide(self, call: Any, source: str) -> Any:
        self.calls.append((call.name, source))
        return self.verdict


def test_approval_service_makes_the_decision_when_one_is_attached(short_tmp):
    service = _Service((True, "operator ok"))
    b = make_broker(short_tmp, approval_service=service)
    result = ok(decide(b, **call_args(short_tmp)))
    assert (result["behavior"], result["message"]) == ("allow", "operator ok")
    assert service.calls == [("Bash", "claude")]
    service.verdict = (False, "operator said no")
    result = ok(decide(b, **call_args(short_tmp)))
    assert (result["behavior"], result["message"]) == ("deny", "operator said no")


@pytest.mark.parametrize("verdict", ["allow", ("allow",), (1, "yes"), None, (True,)])
def test_a_malformed_service_verdict_fails_closed(short_tmp, verdict):
    b = make_broker(short_tmp, approval_service=_Service(verdict))
    result = ok(decide(b, **call_args(short_tmp)))
    assert result["behavior"] == "deny"
    assert result["message"] == "approval service returned a malformed verdict"


def test_approval_handler_must_return_exactly_true(short_tmp):
    for answer in ("yes", 1, None, False):
        b = make_broker(short_tmp, approval_handler=lambda record, a=answer: a)
        result = ok(decide(b, **call_args(short_tmp)))
        assert (result["behavior"], result["message"]) == (
            "deny",
            "denied by approval handler",
        )


# --- pid_identity op ---------------------------------------------------------


def _fixed_identity(monkeypatch, start_time: float | None = 1000.0) -> None:
    monkeypatch.setattr(
        brokerd,
        "pid_identity",
        lambda pid: PidIdentity(
            pid=pid, cmdline="/usr/bin/python -m daemon", start_time=start_time, uid=1
        ),
    )


@pytest.mark.parametrize("pid", ["abc", None, "", [1]])
def test_pid_identity_rejects_a_non_integer_pid(short_tmp, pid):
    response = ask(make_broker(short_tmp), "pid_identity", {"pid": pid})
    assert refused(response, "bad_request") == "pid must be an integer"


def test_pid_identity_verifies_start_time_with_one_second_of_slack(
    short_tmp, monkeypatch
):
    _fixed_identity(monkeypatch)
    b = make_broker(short_tmp)
    within = ok(ask(b, "pid_identity", {"pid": 7, "expected_start_time": 1000.9}))
    assert within["ok"] is True
    reused = ok(ask(b, "pid_identity", {"pid": 7, "expected_start_time": 900.0}))
    assert reused["ok"] is False
    assert "start time mismatch" in reused["reason"]
    assert "pid was probably reused" in reused["reason"]
    bad = ask(b, "pid_identity", {"pid": 7, "expected_start_time": "soon"})
    assert refused(bad, "bad_request") == "expected_start_time must be a number"


def test_pid_identity_without_a_reported_start_time_cannot_verify(
    short_tmp, monkeypatch
):
    _fixed_identity(monkeypatch, start_time=None)
    result = ok(
        ask(
            make_broker(short_tmp), "pid_identity", {"pid": 7, "expected_start_time": 5}
        )
    )
    assert result["ok"] is False
    assert "start time mismatch" in result["reason"]


def test_pid_identity_checks_the_cmdline_and_logs_each_refusal(
    short_tmp, monkeypatch, caplog
):
    _fixed_identity(monkeypatch)
    b = make_broker(short_tmp)
    match = ok(
        ask(b, "pid_identity", {"pid": 7, "expected_cmdline_contains": "daemon"})
    )
    assert match["ok"] is True
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        mismatch = ok(
            ask(b, "pid_identity", {"pid": 7, "expected_cmdline_contains": "sshd"})
        )
    assert mismatch["ok"] is False
    assert "cmdline mismatch" in mismatch["reason"]
    assert "pid_identity REFUSE pid=7" in caplog.text


def test_pid_identity_reports_a_missing_process_without_raising(short_tmp, monkeypatch):
    def gone(pid: int) -> PidIdentity:
        raise ProcessLookupError(f"pid {pid} does not exist")

    monkeypatch.setattr(brokerd, "pid_identity", gone)
    result = ok(ask(make_broker(short_tmp), "pid_identity", {"pid": 7}))
    assert result == {"ok": False, "pid": 7, "reason": "pid 7 does not exist"}


# --- hosted HTTP broker ops --------------------------------------------------


class _FakeHttpBroker:
    port = 4321

    def __init__(self) -> None:
        self._routes = [
            SimpleNamespace(prefix="/a", base_url_env_var="A_BASE_URL", isolated=True),
            SimpleNamespace(prefix="/b", base_url_env_var="", isolated=False),
        ]
        self.revoked: list[str] = []

    def _mint(self, prefix: str) -> str:
        return f"http://127.0.0.1:{self.port}/_session/tok{prefix}"

    def revoke(self, url: str) -> bool:
        self.revoked.append(url)
        return url.endswith("/known")


def test_broker_ops_report_nothing_when_no_broker_is_hosted(short_tmp):
    b = make_broker(short_tmp)
    assert ok(ask(b, "broker_routes")) == {"port": None, "routes": []}
    assert ok(ask(b, "broker_revoke", {"url": "http://x/_session/t/"})) == {
        "revoked": False
    }
    message = refused(ask(b, "broker_mint", {"prefix": "/a"}), "unknown_route")
    assert "not hosted" in message


def test_broker_ops_expose_prefixes_never_credentials(short_tmp):
    hosted = _FakeHttpBroker()
    b = make_broker(short_tmp, http_broker=hosted)
    assert ok(ask(b, "broker_routes")) == {
        "port": 4321,
        "routes": [
            {"prefix": "/a", "base_url_env_var": "A_BASE_URL", "isolated": True},
            {"prefix": "/b", "base_url_env_var": "", "isolated": False},
        ],
    }
    minted = ok(ask(b, "broker_mint", {"prefix": "/a"}))
    assert minted == {"url": "http://127.0.0.1:4321/_session/tok/a", "prefix": "/a"}
    refused(ask(b, "broker_mint", {"prefix": "/nope"}), "unknown_route")
    refused(ask(b, "broker_mint", {}), "unknown_route")
    assert ok(ask(b, "broker_revoke", {"url": "http://h/known"})) == {"revoked": True}
    assert ok(ask(b, "broker_revoke", {"url": "http://h/other"})) == {"revoked": False}
    assert ok(ask(b, "broker_revoke", {})) == {"revoked": False}
    assert hosted.revoked == ["http://h/known", "http://h/other", ""]


# --- socket handler, server, client --------------------------------------------


def _converse(path: Path, payload: bytes, *, lines: int = 1) -> list[dict[str, Any]]:
    answers: list[dict[str, Any]] = []
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(5.0)
        conn.connect(str(path))
        conn.sendall(payload)
        buffer = b""
        while len(answers) < lines:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buffer += chunk
            while b"\n" in buffer and len(answers) < lines:
                line, buffer = buffer.split(b"\n", 1)
                answers.append(json.loads(line))
    return answers


def test_oversized_request_line_is_refused_and_the_connection_closed(
    running, monkeypatch
):
    server, _ = running()
    monkeypatch.setattr(brokerd, "MAX_LINE_BYTES", 64)
    (answer,) = _converse(server.socket_path, b"A" * 200 + b"\n")
    assert answer["ok"] is False
    assert answer["error"]["code"] == "too_large"


def test_blank_lines_between_requests_are_skipped(running):
    server, _ = running()
    ping = json.dumps({"op": "ping", "token": TOKEN}).encode() + b"\n"
    (answer,) = _converse(server.socket_path, b"\n   \n" + ping)
    assert answer["ok"] is True
    assert answer["result"]["pong"] is True


class _Request:
    def settimeout(self, value: float | None) -> None:
        pass


class _Sink:
    def __init__(self, error: type[OSError]) -> None:
        self.error = error

    def write(self, data: bytes) -> None:
        raise self.error

    def flush(self) -> None:
        pass


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
def test_handler_stops_reading_once_the_peer_is_gone(short_tmp, monkeypatch, error):
    handled: list[object] = []

    class Counting(Brokerd):
        def handle(self, request: object, peer: PeerCredentials) -> dict[str, Any]:
            handled.append(request)
            return super().handle(request, peer)

    ping = json.dumps({"op": "ping", "token": TOKEN}).encode() + b"\n"
    handler = brokerd._Handler.__new__(brokerd._Handler)
    handler.request = cast(Any, _Request())
    handler.rfile = io.BytesIO(ping + ping)
    handler.wfile = cast(Any, _Sink(error))
    handler.server = cast(
        Any, SimpleNamespace(brokerd=Counting(make_config(short_tmp)))
    )
    monkeypatch.setattr(brokerd, "peer_credentials", lambda conn: OWN)
    handler.handle()
    assert len(handled) == 1
    assert handler._send({"ok": True}) is False


def test_a_stale_socket_file_is_reclaimed_but_a_live_one_is_not(running, short_tmp):
    socket_dir = short_tmp / "brokerd"
    socket_dir.mkdir()
    stale = socket_dir / "brokerd.sock"
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    leftover.bind(str(stale))
    leftover.close()  # the path stays on disk with nobody listening
    assert stale.exists()
    _, client = running()
    assert client.ping()["pong"] is True
    with pytest.raises(RuntimeError, match="already running"):
        brokerd.serve(make_config(short_tmp))
    assert client.ping()["pong"] is True


def test_client_refuses_an_oversized_request_without_connecting(short_tmp, monkeypatch):
    monkeypatch.setattr(brokerd, "MAX_LINE_BYTES", 10)
    client = BrokerdClient(short_tmp / "never-created.sock", TOKEN)
    with pytest.raises(BrokerdError) as excinfo:
        client.call("ping", {"padding": "x" * 100})
    assert excinfo.value.code == "too_large"


def test_client_reports_a_brokerd_that_closes_without_answering(short_tmp):
    path = short_tmp / "silent.sock"
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    listener.bind(str(path))
    listener.listen(1)

    def accept_read_close() -> None:
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.close()

    thread = threading.Thread(target=accept_read_close, daemon=True)
    thread.start()
    try:
        with pytest.raises(BrokerdError) as excinfo:
            BrokerdClient(path, TOKEN, timeout=5.0).call("ping")
    finally:
        thread.join(5)
        listener.close()
    assert excinfo.value.code == "no_response"


def test_client_sends_a_text_body_and_gets_the_upstream_body_back(running):
    transport = _Transport(body=b"response-bytes")
    _, client = running(routes={"svc": _route()}, upstream_transport=transport)
    result = client.credential_route("svc", "/v1/x", method="POST", body="text-body")
    assert transport.calls[0]["body"] == b"text-body"
    assert transport.calls[0]["headers"]["x-key"] == SECRET
    assert result["body"] == b"response-bytes"
    assert "body_b64" not in result
    binary = client.credential_route("svc", "/v1/x", method="POST", body=b"\x00\xff")
    assert transport.calls[1]["body"] == b"\x00\xff"
    assert binary["status"] == 200


def test_client_binds_grants_to_the_session_it_names(running, short_tmp):
    server, client = running()
    asked = client.approval_decide(
        "Bash",
        {"command": "make deploy"},
        tool_use_id="tu-1",
        source="claude",
        workspace=short_tmp,
        phase="precheck",
        session_id="chat-42",
        ttl_seconds=30,
    )
    assert asked["behavior"] == "ask"
    recorded = client.approval_decide(
        "Bash",
        {"command": "make deploy"},
        tool_use_id="tu-1",
        source="claude",
        workspace=short_tmp,
        phase="record",
        session_id="chat-42",
        granted=True,
        ask_nonce=asked["ask_nonce"],
    )
    assert recorded["behavior"] == "allow"
    assert [key[0] for key in server.brokerd._grants] == ["session:chat-42"]


def test_client_pid_identity_sends_its_expectations(running, monkeypatch):
    _fixed_identity(monkeypatch)
    _, client = running()
    assert client.pid_identity(7, expected_start_time=1000.0)["ok"] is True
    stale = client.pid_identity(7, expected_start_time=1.0)
    assert stale["ok"] is False
    assert "start time mismatch" in stale["reason"]
    wrong = client.pid_identity(7, expected_cmdline_contains="sshd")
    assert wrong["ok"] is False
    assert "cmdline mismatch" in wrong["reason"]


# --- frontend side -------------------------------------------------------------


def test_privsep_mode_survives_unreadable_settings(monkeypatch, caplog):
    def broken(name: str) -> str:
        raise RuntimeError("config.yaml is unreadable")

    monkeypatch.setattr(settings, "get", broken)
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "legacy")
    assert brokerd.privsep_mode() == "legacy"
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "enfroce")
    with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.brokerd"):
        # A typo must not silently move credentials back into the frontend.
        assert brokerd.privsep_mode() == "enforce"
    assert "not enforce|legacy" in caplog.text


def test_scrub_frontend_env_removes_credentials_and_keeps_frontend_tokens(monkeypatch):
    monkeypatch.setattr(
        os,
        "environ",
        {
            "BROKERD_GAP_API_KEY": "k",
            "GITHUB_TOKEN": "g",
            "SLACK_BOT_TOKEN": "s",
            "TELEGRAM_BOT_TOKEN": "t",
            "PLAIN": "p",
        },
    )
    scrubbed = brokerd.scrub_frontend_env()
    assert sorted(scrubbed) == ["BROKERD_GAP_API_KEY", "GITHUB_TOKEN"]
    assert dict(os.environ) == {
        "SLACK_BOT_TOKEN": "s",
        "TELEGRAM_BOT_TOKEN": "t",
        "PLAIN": "p",
    }


def test_scrub_frontend_env_still_scrubs_when_the_cache_reset_fails(monkeypatch):
    class Unwritable:
        def __setattr__(self, name: str, value: object) -> None:
            raise AttributeError(name)

    monkeypatch.setattr(claude_on_the_fly, "envfile", Unwritable(), raising=False)
    monkeypatch.setattr(os, "environ", {"NPM_TOKEN": "n", "PLAIN": "p"})
    assert brokerd.scrub_frontend_env() == ["NPM_TOKEN"]
    assert dict(os.environ) == {"PLAIN": "p"}


def test_scrub_frontend_env_clears_the_parsed_env_cache(monkeypatch):
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(envfile, "_parsed", ("cached",))
    assert brokerd.scrub_frontend_env() == []
    assert envfile._parsed is None


def test_tool_definitions_round_trip_through_the_spawn_file():
    tool = ShimmedTool(
        name="gh",
        readback=frozenset({("auth", "token")}),
        readback_flags=frozenset({"--show-token"}),
        env_passthrough=frozenset({"GH_HOST"}),
        allow=(("pr", "list"), ("issue", "view"), ()),
        allow_read_only=(("api",),),
        allow_paths=frozenset({"/srv/data"}),
        boolean_flags=frozenset({"--json"}),
        value_flags=frozenset({"--repo"}),
    )
    restored = brokerd._tools_from_serialized(brokerd._serialize_tools([tool]))
    assert restored == (tool,)
    # The serialized form is configuration only.
    assert json.loads(json.dumps(brokerd._serialize_tools([tool])))[0]["name"] == "gh"


@pytest.mark.parametrize("name", ["", "   ", "two words", None])
def test_tool_definitions_with_a_bad_name_are_refused(name):
    with pytest.raises(ValueError, match="bad tool name"):
        brokerd._tools_from_serialized([{"name": name}])


class _FakeClient:
    def __init__(self) -> None:
        self.minted: list[str] = []
        self.revoked: list[str] = []
        self.revoke_error: Exception | None = None

    def broker_mint(self, prefix: str) -> str:
        self.minted.append(prefix)
        return f"http://127.0.0.1:9/_session/real{prefix}"

    def broker_revoke(self, url: str) -> bool:
        if self.revoke_error is not None:
            raise self.revoke_error
        self.revoked.append(url)
        return True


def _remote(port: int | None = 9, **kwargs: Any) -> tuple[RemoteBroker, _FakeClient]:
    client = _FakeClient()
    routes = [
        _RouteInfo("/anthropic", "ANTHROPIC_BASE_URL", False),
        _RouteInfo("/anthropic/beta", "", True),
        _RouteInfo("/openai", "OPENAI_BASE_URL", False),
    ]
    return RemoteBroker(
        cast(BrokerdClient, client), port=port, routes=routes, **kwargs
    ), client


def test_route_info_repr_shows_only_the_prefix():
    info = _RouteInfo("/anthropic", "ANTHROPIC_BASE_URL", True)
    assert repr(info) == "_RouteInfo('/anthropic')"
    assert info.source is None


def test_remote_broker_without_a_port_hosts_nothing():
    remote, _ = _remote(port=None)
    assert remote.has_routes() is True
    assert remote.base_url_env() == {}
    with pytest.raises(RuntimeError, match="hosts no credential routes"):
        _ = remote.port
    empty = RemoteBroker(cast(BrokerdClient, _FakeClient()), port=None, routes=[])
    assert empty.has_routes() is False


def test_remote_broker_publishes_placeholder_templates_not_capabilities():
    remote, _ = _remote()
    assert remote.pid is None
    env = remote.base_url_env()
    assert env == {
        "ANTHROPIC_BASE_URL": "http://127.0.0.1:9/_session/__cotf_placeholder__/anthropic",
        "OPENAI_BASE_URL": "http://127.0.0.1:9/_session/__cotf_placeholder__/openai",
    }
    assert "RemoteBroker(port=9" in repr(remote)


def test_remote_broker_match_prefers_the_longest_prefix_on_segment_boundaries():
    remote, _ = _remote()
    match = remote._match("/anthropic/beta/messages")
    assert match is not None and match.prefix == "/anthropic/beta"
    match = remote._match("/anthropic")
    assert match is not None and match.prefix == "/anthropic"
    assert remote._match("/anthropicX") is None
    assert remote._match("/other") is None


def test_remote_broker_route_url_is_a_placeholder_outside_a_turn_and_minted_inside(
    monkeypatch,
):
    remote, _ = _remote()
    with pytest.raises(ValueError, match="unknown broker route"):
        remote.route_url("/nope")
    template = "http://127.0.0.1:9/_session/__cotf_placeholder__/openai"
    assert remote.route_url("/openai") == template
    monkeypatch.setattr(sandbox_routes, "turn", lambda: object())
    monkeypatch.setattr(broker, "scoped_url", lambda url: f"minted:{url}")
    assert remote.route_url("/openai") == f"minted:{template}"
    monkeypatch.setattr(broker, "scoped_url", lambda url: None)
    with pytest.raises(PermissionError, match="not granted to this turn"):
        remote.route_url("/openai")


def test_remote_broker_mint_and_revoke_go_over_the_socket():
    remote, client = _remote()
    assert remote.mint("/openai").endswith("/_session/real/openai")
    assert client.minted == ["/openai"]
    # A bare token becomes the URL form brokerd matches; a URL passes through.
    assert remote.revoke("tok123") is True
    assert remote.revoke("http://127.0.0.1:9/_session/other/") is True
    assert client.revoked == [
        "http://127.0.0.1:9/_session/tok123/",
        "http://127.0.0.1:9/_session/other/",
    ]


@pytest.mark.parametrize(
    "error", [BrokerdError("no_response", "gone"), OSError(2, "x")]
)
def test_remote_broker_revoke_reports_failure_when_brokerd_is_unreachable(
    error, caplog
):
    remote, client = _remote()
    client.revoke_error = error
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        assert remote.revoke("tok") is False
    assert "revoke failed" in caplog.text


class _ChildProcess:
    def __init__(self, *, hangs: bool) -> None:
        self.hangs = hangs
        self.pid = 4242
        self.events: list[str] = []

    def poll(self) -> int | None:
        return None

    def terminate(self) -> None:
        self.events.append("terminate")

    def kill(self) -> None:
        self.events.append("kill")

    def wait(self, timeout: float | None = None) -> int:
        self.events.append("wait")
        if self.hangs and "kill" not in self.events:
            raise subprocess.TimeoutExpired("brokerd", timeout or 0)
        return 0


async def test_remote_broker_stop_terminates_unregisters_and_is_idempotent(short_tmp):
    socket_dir = short_tmp / "sock"
    socket_dir.mkdir()
    child = _ChildProcess(hangs=False)
    remote, _ = _remote(proc=cast(Any, child), socket_dir=socket_dir)
    broker._remote_listeners[9] = cast(Any, remote)
    assert remote.pid == 4242
    await remote.stop()
    assert child.events == ["terminate", "wait"]
    assert 9 not in broker._remote_listeners
    assert not socket_dir.exists()
    await remote.stop()  # a second stop touches nothing
    assert child.events == ["terminate", "wait"]


async def test_remote_broker_stop_kills_a_child_that_ignores_terminate(short_tmp):
    child = _ChildProcess(hangs=True)
    remote, _ = _remote(proc=cast(Any, child))
    await remote.stop()
    assert child.events == ["terminate", "wait", "kill", "wait"]
    assert remote.pid is None


# --- spawn_brokerd failure handling ------------------------------------------


class _SpawnedChild:
    """Stands in for the brokerd subprocess so no real daemon is started."""

    instances: list[_SpawnedChild] = []

    def __init__(self, argv: list[str], **kwargs: Any) -> None:
        self.argv = argv
        self.kwargs = kwargs
        self.pid = 4343
        self.returncode: int | None = None
        self.events: list[str] = []
        self.socket_dir = Path(argv[argv.index("--socket") + 1]).parent
        _SpawnedChild.instances.append(self)
        self.on_start()

    def on_start(self) -> None:
        pass

    def poll(self) -> int | None:
        return self.returncode

    def terminate(self) -> None:
        self.events.append("terminate")

    def wait(self, timeout: float | None = None) -> int:
        self.events.append("wait")
        return 0


@pytest.fixture
def spawned(monkeypatch):
    _SpawnedChild.instances = []

    def install(child_class: type[_SpawnedChild]) -> list[_SpawnedChild]:
        monkeypatch.setattr(brokerd.subprocess, "Popen", child_class)
        return _SpawnedChild.instances

    return install


def test_spawn_brokerd_reports_a_child_that_dies_during_startup(
    short_tmp, monkeypatch, spawned
):
    class Dies(_SpawnedChild):
        def on_start(self) -> None:
            os.write(self.kwargs["stdout"], b"config error: no such route file\n")
            self.returncode = 3

    children = spawned(Dies)
    # No data_dir: it falls back to COTF_DATA_DIR when the agent module
    # cannot supply one.
    monkeypatch.setenv("COTF_DATA_DIR", str(short_tmp))
    monkeypatch.delattr("claude_on_the_fly.agent.DATA_DIR")
    with pytest.raises(RuntimeError) as excinfo:
        brokerd.spawn_brokerd(keychain=False, timeout=5.0)
    assert "exited during startup (rc=3)" in str(excinfo.value)
    assert "config error: no such route file" in str(excinfo.value)
    child = children[0]
    assert child.argv[child.argv.index("--data-dir") + 1] == str(short_tmp)
    assert "--no-keychain" in child.argv
    # The half-built socket directory (and its token and log) is removed.
    assert not child.socket_dir.exists()


@pytest.mark.parametrize("publish", [False, True])
def test_spawn_brokerd_terminates_a_child_that_never_answers(
    short_tmp, spawned, publish
):
    class Silent(_SpawnedChild):
        def on_start(self) -> None:
            if publish:
                # A token and a path that is not a socket: the readiness
                # ping fails, so the child is not trusted.
                (self.socket_dir / "token").write_text("some-token\n")
                (self.socket_dir / "s").write_text("")

    children = spawned(Silent)
    with pytest.raises(RuntimeError, match="did not become ready in time"):
        brokerd.spawn_brokerd(data_dir=short_tmp, keychain=False, timeout=0.4)
    child = children[0]
    assert child.events == ["terminate", "wait"]
    assert not child.socket_dir.exists()


def test_spawn_brokerd_passes_every_workspace_root_to_the_child(short_tmp, spawned):
    class Dies(_SpawnedChild):
        def on_start(self) -> None:
            self.returncode = 1

    children = spawned(Dies)
    roots = (short_tmp / "one", short_tmp / "two")
    with pytest.raises(RuntimeError, match="exited during startup"):
        brokerd.spawn_brokerd(data_dir=short_tmp, workspace_roots=roots, timeout=5.0)
    argv = children[0].argv
    passed = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--workspace-root"]
    assert passed == [str(root) for root in roots]


# --- hosted routes -------------------------------------------------------------


async def test_env_header_source_reads_the_variable_per_request(monkeypatch):
    source = brokerd._EnvHeaderSource("BROKERD_GAP_SRC", "authorization", "Bearer ")
    monkeypatch.delenv("BROKERD_GAP_SRC", raising=False)
    with pytest.raises(KeyError, match="BROKERD_GAP_SRC is not set in brokerd"):
        await source.headers()
    monkeypatch.setenv("BROKERD_GAP_SRC", "first")
    assert await source.headers() == {"authorization": "Bearer first"}
    monkeypatch.setenv("BROKERD_GAP_SRC", "rotated")
    assert await source.headers() == {"authorization": "Bearer rotated"}
    assert await source.recover({"authorization": "Bearer first"}) is False


async def test_hosted_anthropic_env_route_takes_its_key_from_brokerds_env(
    monkeypatch,
):
    monkeypatch.setattr(broker, "routes_from_keychain", lambda routes: [])
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic-key")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    routes = brokerd._hosted_routes(keychain=True, codex=False)
    assert [route.prefix for route in routes] == ["/anthropic"]
    route = routes[0]
    assert route.keychain_service == ""
    assert isinstance(route.source, brokerd._EnvHeaderSource)
    assert await route.source.headers() == {"x-api-key": "env-anthropic-key"}


def test_hosted_env_routes_stay_out_of_a_codex_only_posture(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "env-anthropic-key")
    monkeypatch.setenv("OPENAI_API_KEY", "env-openai-key")
    assert brokerd._hosted_routes(keychain=False, codex=False) == []


def test_hosted_codex_routes_come_from_the_codex_login(monkeypatch):
    monkeypatch.setattr(codex_auth, "route", lambda account=None: "default-route")
    monkeypatch.setattr(codex_auth, "account_routes", lambda: ["acct-1", "acct-2"])
    routes = brokerd._hosted_routes(keychain=False, codex=True)
    assert routes == ["default-route", "acct-1", "acct-2"]


def test_hosted_extra_routes_name_a_source_and_never_carry_a_value():
    with pytest.raises(ValueError, match="must not contain credential values"):
        brokerd._hosted_routes(
            keychain=False,
            codex=False,
            extra_routes=[
                {"prefix": "/x", "upstream": "https://x.example", "secret": SECRET}
            ],
        )
    (route,) = brokerd._hosted_routes(
        keychain=False,
        codex=False,
        extra_routes=[
            {
                "prefix": "/x",
                "upstream": "https://x.example",
                "header": "x-token",
                "value_prefix": "T ",
                "env_var": "BROKERD_GAP_X",
                "base_url_env_var": "X_BASE_URL",
                "methods": ["GET"],
                "allowed_tails": ["v1/ok"],
                "operations": ["GET v1/ok"],
                "allowed_query_keys": [],
                "scope_mode": "warn",
                "isolated": 1,
            },
        ],
    )
    assert (route.prefix, route.upstream, route.header) == (
        "/x",
        "https://x.example",
        "x-token",
    )
    assert route.methods == frozenset({"GET"})
    assert route.allowed_tails == frozenset({"v1/ok"})
    assert route.operations == frozenset({"GET v1/ok"})
    assert route.allowed_query_keys == frozenset()
    assert route.scope_mode == "warn"
    assert route.isolated is True
    assert isinstance(route.source, brokerd._EnvHeaderSource)
    (keychain_route,) = brokerd._hosted_routes(
        keychain=False,
        codex=False,
        extra_routes=[
            {"prefix": "/k", "upstream": "https://k.example", "keychain_service": "svc"}
        ],
    )
    assert keychain_route.header == "authorization"
    assert keychain_route.source is None
    assert keychain_route.keychain_service == "svc"
    assert keychain_route.allowed_query_keys is None
    assert keychain_route.isolated is False


# --- main() ----------------------------------------------------------------------


@contextlib.contextmanager
def _signals_restored():
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        yield
    finally:
        for sig, handler in saved.items():
            signal.signal(sig, handler)


def _run_main(
    argv: list[str], probe: Any = None, *, deadline: float = 30.0
) -> tuple[int, Any]:
    """Run ``main()`` on this (the main) thread until `probe` finishes.

    `probe` runs on a helper thread and then SIGTERMs this process, which
    is how an operator stops brokerd. A safety timer sends the same signal
    so a broken main() cannot hang the suite; both go through `real_kill`
    and only while main() is still running, so a late signal never reaches
    pytest's own handler.
    """
    real_kill = os.kill
    main_running = threading.Event()
    main_running.set()
    outcome: dict[str, Any] = {}

    def stop() -> None:
        if main_running.is_set():
            real_kill(os.getpid(), signal.SIGTERM)

    def worker() -> None:
        try:
            outcome["value"] = probe() if probe is not None else None
        except BaseException as exc:
            outcome["error"] = exc
        finally:
            stop()

    helpers = [threading.Thread(target=worker, daemon=True)] if probe else []
    timer = threading.Timer(deadline, stop)
    timer.daemon = True
    with _signals_restored():
        timer.start()
        for helper in helpers:
            helper.start()
        try:
            rc = brokerd.main(argv)
        finally:
            main_running.clear()
            timer.cancel()
    for helper in helpers:
        helper.join(10)
    if "error" in outcome:
        raise outcome["error"]
    return rc, outcome.get("value")


def _wait_for(predicate: Any, what: str, seconds: float = 20.0) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _client_for(socket_dir: Path) -> BrokerdClient:
    token_path = socket_dir / "token"
    _wait_for(lambda: token_path.is_file() and token_path.read_text().strip(), "token")
    return BrokerdClient(socket_dir / "brokerd.sock", token_path.read_text().strip())


def test_main_serves_standalone_confined_and_cleans_up_on_sigterm(short_tmp):
    socket_dir = short_tmp / "brokerd"
    tools_file = short_tmp / "tools.json"
    tools_file.write_text(
        json.dumps(brokerd._serialize_tools([ShimmedTool(name="echo", allow=((),))]))
    )

    def probe() -> dict[str, Any]:
        client = _client_for(socket_dir)
        seen: dict[str, Any] = {}
        seen["ping"] = client.ping()
        seen["token_mode"] = (socket_dir / "token").stat().st_mode & 0o777
        seen["dir_mode"] = socket_dir.stat().st_mode & 0o777
        seen["inside"] = client.command_run("echo", ["hi"], cwd=short_tmp)
        seen["outside"] = client.command_run("echo", ["hi"], cwd="/")
        seen["approval"] = client.approval_decide(
            "Bash", {"command": "git status"}, source="cotf", workspace=short_tmp
        )
        seen["routes"] = client.broker_routes()
        seen["bad_token"] = BrokerdClient(socket_dir / "brokerd.sock", "wrong")
        with pytest.raises(BrokerdError) as excinfo:
            seen["bad_token"].ping()
        seen["bad_token_code"] = excinfo.value.code
        return seen

    rc, seen = _run_main(
        ["--data-dir", str(short_tmp), "--tools-file", str(tools_file)], probe
    )
    assert rc == 0
    assert seen["ping"]["pong"] is True
    assert seen["token_mode"] == 0o600
    assert seen["dir_mode"] == 0o700
    assert seen["inside"]["stdout"] == "hi\n"
    # A standalone brokerd confines command_run to its data dir.
    assert seen["outside"]["refused"] is True
    assert seen["outside"]["rc"] == 126
    assert seen["approval"]["behavior"] == "allow"
    assert seen["routes"] == {"port": None, "routes": []}
    assert seen["bad_token_code"] == "unauthorized"
    decisions = (socket_dir / "decisions.jsonl").read_text().splitlines()
    assert json.loads(decisions[0])["subject"].startswith("bash-")
    # Shutdown removes the socket and the token it published.
    assert not (socket_dir / "brokerd.sock").exists()
    assert not (socket_dir / "token").exists()


def test_main_hosts_the_credential_broker_and_stops_it_on_exit(short_tmp):
    socket_dir = short_tmp / "brokerd"
    routes_file = short_tmp / "routes.json"
    routes_file.write_text(
        json.dumps(
            [
                {
                    "prefix": "/test",
                    "upstream": "http://localhost:9",
                    "header": "x-api-key",
                    "env_var": "BROKERD_GAP_KEY",
                    "base_url_env_var": "TEST_BASE_URL",
                }
            ]
        )
    )

    def probe() -> dict[str, Any]:
        client = _client_for(socket_dir)
        info = client.broker_routes()
        url = client.broker_mint("/test")
        seen: dict[str, Any] = {
            "info": info,
            "url": url,
            "revoked": client.broker_revoke(url),
            "ping": client.ping(),
        }
        with pytest.raises(BrokerdError) as excinfo:
            client.broker_mint("/not-hosted")
        seen["unknown"] = excinfo.value.code
        return seen

    rc, seen = _run_main(
        [
            "--data-dir",
            str(short_tmp),
            "--host-default-broker",
            "--no-keychain",
            "--no-codex",
            "--extra-routes-file",
            str(routes_file),
        ],
        probe,
    )
    assert rc == 0
    port = seen["info"]["port"]
    assert isinstance(port, int)
    assert seen["info"]["routes"] == [
        {"prefix": "/test", "base_url_env_var": "TEST_BASE_URL", "isolated": False}
    ]
    assert seen["url"].startswith(f"http://127.0.0.1:{port}/_session/")
    assert seen["url"].endswith("/test")
    assert seen["revoked"] is True
    assert seen["unknown"] == "unknown_route"
    # A frontend-spawned brokerd has no fixed roots: bindings are per turn.
    # The hosted listener died with brokerd.
    with pytest.raises(OSError), socket.create_connection(("127.0.0.1", port), 2):
        pass


def test_main_with_no_provisioned_routes_hosts_nothing(short_tmp, caplog):
    socket_dir = short_tmp / "brokerd"

    def probe() -> dict[str, Any]:
        return _client_for(socket_dir).broker_routes()

    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        rc, routes = _run_main(
            [
                "--data-dir",
                str(short_tmp),
                "--host-default-broker",
                "--no-keychain",
                "--no-codex",
            ],
            probe,
        )
    assert rc == 0
    assert routes == {"port": None, "routes": []}
    assert "no provisioned credential routes to host" in caplog.text


def test_main_does_not_publish_a_token_when_the_token_file_cannot_be_written(
    short_tmp, monkeypatch
):
    real_open = os.open

    def deny_token(path: Any, *args: Any, **kwargs: Any) -> int:
        if str(path).endswith("/token"):
            raise OSError(28, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny_token)
    with _signals_restored(), pytest.raises(OSError, match="No space left"):
        brokerd.main(["--data-dir", str(short_tmp)])
    socket_dir = short_tmp / "brokerd"
    assert not (socket_dir / "brokerd.sock").exists()
    assert not (socket_dir / "token").exists()


def test_main_exits_when_its_parent_frontend_is_gone(short_tmp, caplog):
    not_our_parent = os.getppid() + 7919
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        rc, _ = _run_main(
            ["--data-dir", str(short_tmp), "--parent-pid", str(not_our_parent)],
            deadline=20.0,
        )
    assert rc == 0
    assert time.monotonic() - started < 15
    assert f"parent frontend pid={not_our_parent} gone" in caplog.text
    assert not (short_tmp / "brokerd" / "token").exists()


def test_main_exits_when_the_parent_pid_stops_answering(short_tmp, monkeypatch, caplog):
    parent = os.getppid()
    real_kill = os.kill

    def parent_dead(pid: int, sig: int) -> None:
        if pid == parent and sig == 0:
            raise ProcessLookupError(pid)
        real_kill(pid, sig)

    monkeypatch.setattr(os, "kill", parent_dead)
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.brokerd"):
        rc, _ = _run_main(
            ["--data-dir", str(short_tmp), "--parent-pid", str(parent)], deadline=20.0
        )
    assert rc == 0
    assert f"parent frontend pid={parent} gone" in caplog.text


def test_main_refuses_to_serve_when_the_hosted_broker_never_binds(
    short_tmp, monkeypatch
):
    class NeverBinds:
        _port = None

        def __init__(self, routes: Any, approvals: Any = None) -> None:
            pass

        async def start(self) -> None:
            # Let the helper thread's loop wind down instead of running forever.
            loop = asyncio.get_running_loop()
            loop.call_later(0.3, loop.stop)

    monkeypatch.setattr(broker, "Broker", NeverBinds)
    monkeypatch.setattr(
        brokerd, "_hosted_routes", lambda **kwargs: [SimpleNamespace(prefix="/x")]
    )
    ticks = iter(range(0, 100_000, 100))  # every monotonic() read jumps 100s
    monkeypatch.setattr(
        brokerd,
        "time",
        SimpleNamespace(monotonic=lambda: float(next(ticks)), sleep=lambda s: None),
    )
    with pytest.raises(RuntimeError, match="hosted credential broker did not start"):
        brokerd.main(["--data-dir", str(short_tmp), "--host-default-broker"])
    # No token is published for a brokerd that never came up.
    assert not (short_tmp / "brokerd" / "token").exists()


def test_command_run_starts_a_neutral_tool_in_the_root_folder(short_tmp, tools):
    from claude_on_the_fly import brokerd

    neutral = ShimmedTool(name="faketool", allow=((),), neutral_cwd=True)
    sent = brokerd._tools_from_serialized(brokerd._serialize_tools((neutral,)))
    assert sent == (neutral,)
    b = make_broker(short_tmp, tools=sent)
    result = run_command(b, workspace=str(short_tmp))
    assert "cwd: /\n" in result["stdout"]
    refused = run_command(b, argv=["etc/passwd"], workspace=str(short_tmp))
    assert_refused(refused, 126, "path arguments are not allowed")

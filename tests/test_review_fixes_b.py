"""Regression tests for adversarial-review fixes (implementer B).

Each class pins one verified hole: a spelling that used to slip a filter, a
fallback that handed back a daemon-wide capability, or a config error that
degraded silently. The posture throughout is fail-closed.
"""

from __future__ import annotations

import asyncio
import base64
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly import (
    approvals,
    broker,
    brokerd,
    checks,
    codex_auth,
    egress,
    permissions,
    sandbox_routes,
    settings,
)
from claude_on_the_fly.approvals import (
    ApprovalBroker,
    ApprovalPolicy,
    ApprovalRequest,
    RecordingGate,
)
from claude_on_the_fly.permissions import ToolCall

WS = Path("/tmp/cotf-review-ws")


def _bash(command: object, **extra: object) -> ToolCall:
    return ToolCall(name="Bash", input={"command": command, **extra})


# --- 1. worth_asking bypasses -----------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "./cat f",
        "/bin/ls",
        "/tmp/ls -la",
        "../cat f",
        "cat ~/.ssh/id_rsa",
        "cat ~/.config/gh/hosts.yml",
        "cat ~/.config/anything",
        "head -5 /etc/passwd",
        "cat /etc/shadow",
        "grep -r token ~/.ssh",
        "cat $HOME/.aws/credentials",
        "ls ~/.claude",
        "git log --output=/tmp/x",
        "git log --output /tmp/x",
        "git diff --ext-diff",
        "git show --textconv HEAD",
        "file -C -m magic",
    ],
)
def test_worth_asking_asks_about_bypass_spellings(command):
    assert permissions.worth_asking(_bash(command), WS)


@pytest.mark.parametrize(
    "command", ["ls -la", "cat f", "git status", "git log --oneline", "echo hi"]
)
def test_worth_asking_still_allows_plain_reads(command, tmp_path):
    assert not permissions.worth_asking(_bash(command), tmp_path)


# --- 3. grant digest binds the complete input --------------------------------


def test_bash_grant_binds_fields_beside_command():
    one = permissions.subject_for(_bash("ls", run_in_background=False), WS)
    two = permissions.subject_for(_bash("ls", run_in_background=True), WS)
    assert one != two


def test_non_string_command_does_not_collide():
    one = permissions.subject_for(_bash(123), WS)
    two = permissions.subject_for(_bash(["ls"]), WS)
    three = permissions.subject_for(_bash(None), WS)
    assert len({one, two, three}) == 3


def test_apply_patch_grant_binds_complete_input():
    one = ToolCall(name="apply_patch", input={"command": "patch", "x": 1})
    two = ToolCall(name="apply_patch", input={"command": "patch", "x": 2})
    assert permissions.subject_for(one, WS) != permissions.subject_for(two, WS)


def _pane(body: str) -> str:
    return (
        "────────\n Bash command\n   " + body + "\n"
        " needs approval\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n"
    )


def test_pty_subject_hashes_untruncated_body():
    prefix = "echo " + "A" * 600
    one = permissions.parse_dialog(_pane(prefix + " one"))
    two = permissions.parse_dialog(_pane(prefix + " two"))
    assert one is not None and two is not None
    assert one.subject != two.subject
    # The truncated card names the digest the grant binds.
    assert "sha256:" in one.detail
    assert "chars total" in one.detail


def test_truncated_scope_carries_digest_marker():
    call = _bash("echo " + "B" * 600)
    assert "sha256:" in permissions.scope_for(call)
    assert "sha256:" in permissions.detail_for(call, asked_by="cotf")


# --- 11. configured() strict semantics ---------------------------------------


def test_permissions_mode_typo_raises_under_enforce(operator_settings, monkeypatch):
    operator_settings.write_text("permissions:\n  mode: aks\n")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        permissions.configured()


def test_permissions_negative_ttl_raises_under_enforce(operator_settings, monkeypatch):
    operator_settings.write_text("permissions:\n  mode: ask\n  ttl_seconds: -5\n")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        permissions.configured()


def test_permissions_typo_degrades_only_under_warn(operator_settings, monkeypatch):
    operator_settings.write_text(
        "security:\n  strict_config: warn\npermissions:\n  mode: aks\n"
    )
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    assert permissions.configured().mode == "off"


def test_egress_never_ask_type_error_raises_under_enforce(
    operator_settings, monkeypatch
):
    operator_settings.write_text("egress:\n  never_ask: metadata.example\n")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        egress.default_never_ask()


def test_egress_never_ask_non_string_entry_raises(operator_settings, monkeypatch):
    operator_settings.write_text("egress:\n  never_ask: [123]\n")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        egress.default_never_ask()


def test_egress_never_ask_type_error_degrades_under_warn(
    operator_settings, monkeypatch
):
    operator_settings.write_text(
        "security:\n  strict_config: warn\negress:\n  never_ask: metadata.example\n"
    )
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    assert "metadata.google.internal" in egress.default_never_ask()


# --- 2. permission token delivery --------------------------------------------


async def test_permission_service_token_only_in_env_and_header(tmp_path):
    service = permissions.PermissionService(
        broker=ApprovalBroker(RecordingGate(default=True)),
        workspace=tmp_path,
        label="test",
    )
    await service.start()
    try:
        env = service.agent_env()
        token = env["COTF_APPROVE_TOKEN"]
        assert token
        assert token not in env["COTF_APPROVE_URL"]
        assert token not in env["COTF_APPROVE_NOTIFY_URL"]
        assert token not in service.base_url

        import aiohttp

        body = {
            "tool_name": "Bash",
            "input": {"command": "chmod 700 f"},
            "source": "cotf",
        }
        async with aiohttp.ClientSession() as http:
            # Header form works.
            async with http.post(
                env["COTF_APPROVE_URL"],
                json=body,
                headers={"X-COTF-Approve-Token": token},
            ) as resp:
                assert resp.status == 200
            # Path form is not routed any more.
            async with http.post(
                f"{service.base_url}/{token}/decide", json=body
            ) as resp:
                assert resp.status == 404
            # Non-ASCII token refuses, does not 500.
            async with http.post(
                env["COTF_APPROVE_URL"],
                json=body,
                headers={"X-COTF-Approve-Token": "tökén-ü"},
            ) as resp:
                assert resp.status == 403
    finally:
        await service.stop()


def test_token_matches_never_raises_on_non_ascii():
    assert not permissions._token_matches("tökén", "token")
    assert not permissions._token_matches("\ud800", "token")
    assert permissions._token_matches("token", "token")


# --- 7. never-ask outranks a standing grant ----------------------------------


async def test_never_ask_revokes_and_refuses_standing_grant():
    gate = RecordingGate(default=True)
    broker_ = ApprovalBroker(
        gate, policy=ApprovalPolicy(never_ask=frozenset({"metadata:*"}))
    )
    req = ApprovalRequest(kind="host", subject="metadata:443", detail="x")
    broker_.store.grant(req.key, 3600)
    assert broker_.allows(req.key)
    assert await broker_.check(req) is False
    assert not broker_.allows(req.key)
    assert gate.seen == []


def test_grant_store_remaining():
    now = [100.0]
    store = approvals.GrantStore(clock=lambda: now[0])
    store.grant("k", 60)
    assert store.remaining("k") == 60
    now[0] += 61
    assert store.remaining("k") is None
    assert not store.allows("k")


# --- 4. Slack approvers env + checks semantics -------------------------------


def _slack_frontend(allowed: set[str]):
    from claude_on_the_fly.slack import SlackFrontend

    with patch("claude_on_the_fly.slack.AsyncApp") as mock_app_cls:
        mock_app = MagicMock()
        mock_app.client = MagicMock()
        mock_app.client.chat_postMessage = AsyncMock(return_value={"ts": "1"})
        mock_app.client.chat_update = AsyncMock()
        mock_app.client.conversations_info = AsyncMock(side_effect=RuntimeError("no"))
        mock_app_cls.return_value = mock_app
        return SlackFrontend(
            "xapp-tok",
            "xoxb-tok",
            "U_SELF",
            allowed_user_ids=allowed,
        )


def test_slack_approvers_env_is_honoured(monkeypatch, operator_settings):
    monkeypatch.setenv("SLACK_APPROVERS", "U_OP, U_TWO")
    fe = _slack_frontend({"*"})
    assert fe._approver_ids() == {"U_OP", "U_TWO"}
    assert fe._is_approver("U_OP")


def test_slack_approvers_env_wildcard_approves_nobody(monkeypatch, operator_settings):
    monkeypatch.setenv("SLACK_APPROVERS", "*")
    fe = _slack_frontend({"U_OP"})
    assert fe._approver_ids() == set()


def test_slack_approvers_env_empty_means_nobody(monkeypatch, operator_settings):
    monkeypatch.setenv("SLACK_APPROVERS", "")
    fe = _slack_frontend({"U_OP"})
    assert fe._approver_ids() == set()


def _posture(env, mode="ask"):
    return {r.name: r for r in checks.check_posture(env, mode)}


def test_checks_wildcard_with_approvers_is_ok():
    results = _posture({"SLACK_ALLOWED_SENDER_IDS": "*", "SLACK_APPROVERS": "U_OP"})
    assert results["approvers"].status == "ok"


def test_checks_wildcard_without_approvers_warns_nobody_can_approve():
    results = _posture({"SLACK_ALLOWED_SENDER_IDS": "*"})
    assert results["approvers"].status == "warn"
    assert "nobody can approve" in results["approvers"].detail


def test_checks_broker_scope_warn_is_reported():
    results = _posture({"COTF_BROKER_ROUTE_SCOPE": "warn"})
    assert results["broker.scope_enforce"].status == "warn"
    results = _posture({"COTF_BROKER_ROUTE_SCOPE": "enforce"})
    assert results["broker.scope_enforce"].status == "ok"
    # Unset reads as enforce: warn is an explicit migration opt-in,
    # never the shipped posture.
    results = _posture({})
    assert results["broker.scope_enforce"].status == "ok"


# --- 5/12. egress tunnel limits, grant cap, proxy auth -----------------------


def test_configured_tunnel_limits_read_settings(monkeypatch, operator_settings):
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_TTL_SECONDS", "123")
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_MAX_BYTES", "456")
    assert egress.configured_tunnel_limits() == (123.0, 456)
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_MAX_BYTES", "off")
    assert egress.configured_tunnel_limits() == (123.0, None)


def test_configured_tunnel_limits_bad_value_raises_enforce(
    monkeypatch, operator_settings
):
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_TTL_SECONDS", "-1")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        egress.configured_tunnel_limits()


async def _echo_server():
    async def handle(reader, writer):
        data = await reader.read(1024)
        writer.write(b"echo:" + data)
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server.sockets[0].getsockname()[1], server


async def _connect(port, target, headers=""):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{headers}\r\n".encode()
    )
    await writer.drain()
    status = await reader.readuntil(b"\r\n\r\n")
    writer.close()
    return status


async def test_egress_proxy_requires_session_token(monkeypatch):
    echo_port, echo = await _echo_server()
    proxy = egress.EgressProxy(
        ApprovalBroker(RecordingGate(default=True)),
        allowed_hosts=frozenset({"127.0.0.1"}),
        private_allowed_hosts=frozenset({"127.0.0.1"}),
        allowed_ports=frozenset({echo_port}),
    )
    port = await proxy.start()
    try:
        # No token: another same-host process cannot borrow the session.
        status = await _connect(port, f"127.0.0.1:{echo_port}")
        assert status.startswith(b"HTTP/1.1 407")
        # Wrong token.
        bad = base64.b64encode(b"cotf:wrong").decode()
        status = await _connect(
            port,
            f"127.0.0.1:{echo_port}",
            f"Proxy-Authorization: Basic {bad}\r\n",
        )
        assert status.startswith(b"HTTP/1.1 407")
        # The token proxy_env publishes, as a client would send it.
        url = proxy.proxy_env()["HTTPS_PROXY"]
        token = url.split("cotf:", 1)[1].split("@", 1)[0]
        good = base64.b64encode(f"cotf:{token}".encode()).decode()
        status = await _connect(
            port,
            f"127.0.0.1:{echo_port}",
            f"Proxy-Authorization: Basic {good}\r\n",
        )
        assert status.startswith(b"HTTP/1.1 200")
    finally:
        await proxy.stop()
        echo.close()


async def test_tunnel_ttl_capped_at_grant_remaining():
    gate = RecordingGate(default=True)
    approvals_ = ApprovalBroker(gate)
    proxy = egress.EgressProxy(
        approvals_,
        grant_ttl_seconds=3600,
        tunnel_ttl_seconds=3600,
        require_auth=False,
    )
    # Standing grant with only ~5s left.
    approvals_.store.grant("host:example.com:443", 5)
    proxy._resolve_public = AsyncMock(return_value="203.0.113.7")  # type: ignore[method-assign]
    decision = await proxy._permitted("example.com", 443)
    assert decision.address == "203.0.113.7"
    assert decision.tunnel_ttl_seconds is not None
    assert decision.tunnel_ttl_seconds <= 5


# --- 6. broker upstream + capability fallbacks -------------------------------


@pytest.mark.parametrize(
    "host",
    [
        "100.64.0.1",  # CGNAT / Tailscale
        "64:ff9b::a9fe:a9fe",  # NAT64 embedding 169.254.169.254
        "2001::1",  # Teredo
        "198.18.0.1",  # benchmarking
        "::ffff:100.64.0.1",  # mapped CGNAT
        "169.254.169.254",
        "127.0.0.1",
    ],
)
def test_broker_blocked_host_shares_egress_judgement(host):
    assert broker.blocked_host(host)


def test_broker_blocked_host_passes_public_and_names():
    assert not broker.blocked_host("8.8.8.8")
    assert not broker.blocked_host("api.anthropic.com")


def test_localhost_subdomain_not_exempt_from_resolution_check():
    assert broker._resolved_blocked("foo.localhost", ["127.0.0.1"]) == "127.0.0.1"
    assert broker._resolved_blocked("localhost", ["127.0.0.1"]) is None
    assert broker._resolved_blocked("api.example.com", ["100.64.0.1"]) == "100.64.0.1"


def test_scoped_url_outside_turn_returns_none():
    assert sandbox_routes.turn() is None
    assert broker.scoped_url("http://127.0.0.1:1/_session/t/anthropic") is None


def test_sandbox_routes_drops_unscopable_urls():
    with sandbox_routes.use(
        "jail", {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9/_session/t/anthropic"}
    ):
        assert sandbox_routes.urls() == {}


def test_published_url_no_daemon_env_fallback(monkeypatch):
    monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_session/t/chatgpt")
    assert codex_auth.published_url() is None


# --- 8. brokerd internals -----------------------------------------------------


def _peer(uid=None):
    return brokerd.PeerCredentials(
        pid=123, uid=os.getuid() if uid is None else uid, gid=0, mechanism="test"
    )


def test_brokerd_serve_requires_token(tmp_path):
    with pytest.raises(ValueError, match="token"):
        brokerd.serve(brokerd.BrokerdConfig(data_dir=tmp_path, token=""))


def test_brokerd_authorize_requires_token_even_same_uid(tmp_path):
    daemon = brokerd.Brokerd(brokerd.BrokerdConfig(data_dir=tmp_path, token=""))
    with pytest.raises(brokerd.BrokerdError):
        daemon.authorize(_peer(), "", "ping")
    daemon = brokerd.Brokerd(brokerd.BrokerdConfig(data_dir=tmp_path, token="sekret"))
    with pytest.raises(brokerd.BrokerdError):
        daemon.authorize(_peer(), "tökén", "ping")  # non-ASCII: refuse, not raise
    daemon.authorize(_peer(), "sekret", "ping")


def _route(**kw):
    return brokerd.CredentialRoute(
        name="anthropic",
        upstream="https://api.example.test",
        header="x-api-key",
        secret="s3cr3t-value",
        allowed_tails=frozenset({"/v1/messages"}),
        **kw,
    )


@pytest.mark.parametrize(
    "tail",
    [
        "/v1/%2e%2e/admin",
        "/v1/messages%2f..%2fadmin",
        "/v1\\messages",
        "/v1/../admin",
        "/%252e%252e/admin",
        "//evil.example/x",
        "/v1/messages?admin=true",
        "/v1/messages#fragment",
    ],
)
def test_brokerd_tail_decoded_before_scope_check(tail):
    with pytest.raises(brokerd.BrokerdError):
        brokerd._validated_tail(_route(), tail)


def test_brokerd_tail_query_scope_allows_named_keys():
    route = _route(allowed_query_keys=frozenset({"beta"}))
    _tail, path = brokerd._validated_tail(route, "/v1/messages?beta=true")
    assert path == "/v1/messages"


def test_brokerd_command_run_output_capped_while_streaming(tmp_path):
    rc, out, _err, truncated, timed_out = brokerd._run_capped(
        [sys.executable, "-c", "import sys; sys.stdout.write('x' * 5_000_000)"],
        cwd=str(tmp_path),
        env=dict(os.environ),
        stdin_data=b"",
        timeout=30,
    )
    assert rc == 0 and not timed_out
    assert len(out) == brokerd._MAX_OUTPUT_BYTES
    assert truncated


def test_brokerd_approval_decide_unknown_source_refused(tmp_path):
    daemon = brokerd.Brokerd(brokerd.BrokerdConfig(data_dir=tmp_path, token="sekret"))
    result = daemon._op_approval_decide(
        {
            "tool_name": "Bash",
            "input": {"command": "ls"},
            "source": "forged",
            "workspace": str(tmp_path),
        },
        _peer(),
    )
    assert result["behavior"] == "deny"


@pytest.fixture
def short_data_dir():
    """A data dir whose socket path fits: macOS caps AF_UNIX at 104 bytes and
    the pytest tmp_path under /var/folders is longer than that."""
    path = Path(tempfile.mkdtemp(prefix="cotf-bd-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def test_brokerd_connection_read_timeout(short_data_dir):
    config = brokerd.BrokerdConfig(
        data_dir=short_data_dir,
        token="sekret",
        connection_read_timeout_seconds=0.2,
    )
    server = brokerd.serve(config)
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.settimeout(5)
            conn.connect(str(server.socket_path))
            conn.sendall(b'{"op": "pin')  # never completes the line
            started = time.monotonic()
            assert conn.recv(4096) == b""
            assert time.monotonic() - started < 4
    finally:
        server.shutdown_and_close()


def test_brokerd_main_binds_before_writing_token(short_data_dir, monkeypatch):
    # A second brokerd on the same socket must fail to bind and must not
    # overwrite the running one's token file.
    config = brokerd.BrokerdConfig(data_dir=short_data_dir, token="first-token")
    server = brokerd.serve(config)
    token_path = short_data_dir / "brokerd" / "token"
    token_path.write_text("first-token\n")
    try:
        with pytest.raises(RuntimeError, match="already running"):
            brokerd.main(["--data-dir", str(short_data_dir)])
        assert token_path.read_text() == "first-token\n"
    finally:
        server.shutdown_and_close()


# --- 9. supervisor pid identity -----------------------------------------------


def test_signal_daemon_refuses_unverified_pid():
    from claude_on_the_fly.tui import supervisor

    # A real, innocent process: sleep, not a daemon. No os.kill mocking --
    # supervisor.os is the os module, so patching it would patch the
    # test's own cleanup too.
    proc = subprocess.Popen(["sleep", "30"])
    try:
        time.sleep(0.2)
        assert supervisor._signal_daemon("slack", proc.pid, signal.SIGTERM) is False
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


def test_signal_daemon_signals_verified_daemon(monkeypatch, tmp_path):
    from claude_on_the_fly.tui import supervisor

    monkeypatch.setattr(supervisor, "_agent_group_owned", lambda f, pid: False)
    # Structural argv: an entry-point script under a Python interpreter.
    # (`python -c ... claude_on_the_fly` is the spoof shape now refused.)
    entry = tmp_path / "claude-slack"
    entry.write_text("import time\ntime.sleep(30)\n")
    proc = subprocess.Popen([sys.executable, str(entry)])
    try:
        # Wait for exec so /proc shows the real cmdline.
        for _ in range(50):
            if supervisor._pid_is_daemon(proc.pid):
                break
            time.sleep(0.1)
        assert supervisor._signal_daemon("slack", proc.pid, signal.SIGTERM) is True
        assert proc.wait(timeout=5) == -signal.SIGTERM
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# --- 13. taint wired into the decide path -------------------------------------


async def test_decide_denies_tainted_execution_under_enforce(
    tmp_path, monkeypatch, operator_settings
):
    from claude_on_the_fly.taint import TaintRegistry

    script = tmp_path / "downloaded.py"
    script.write_text("print('hi')\n")
    # Mark in the default registry location decide() consults.
    registry = TaintRegistry()
    registry.mark(script, source="test")
    monkeypatch.setenv("COTF_TAINT", "enforce")
    service = permissions.PermissionService(
        broker=ApprovalBroker(RecordingGate(default=True)),
        workspace=tmp_path,
        label="test",
    )
    allowed, message = await service.decide(
        _bash(f"python3 {script}"), permissions.SOURCE_COTF
    )
    assert not allowed
    assert "taint" in message


async def test_decide_allows_untainted_below_threshold(tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    service = permissions.PermissionService(
        broker=ApprovalBroker(RecordingGate(default=False)),
        workspace=tmp_path,
        label="test",
    )
    allowed, _ = await service.decide(_bash("ls -la"), permissions.SOURCE_COTF)
    assert allowed


def test_orchestrator_env_shape_and_tunnel_wiring():
    # Source-level pin: the wiring points use agent_env / configured limits.
    import inspect

    from claude_on_the_fly import orchestrator

    env_src = inspect.getsource(orchestrator.SessionPermissions._env)
    assert "agent_env()" in env_src
    assert "base_url" not in env_src
    egress_src = inspect.getsource(orchestrator.SessionEgress.env_for)
    assert "configured_tunnel_limits" in egress_src
    assert "tunnel_ttl_seconds" in egress_src
    assert "tunnel_max_bytes" in egress_src


def test_brokerd_client_roundtrip_still_works(short_data_dir):
    config = brokerd.BrokerdConfig(data_dir=short_data_dir, token="sekret")
    server = brokerd.serve(config)
    try:
        client = brokerd.BrokerdClient(server.socket_path, "sekret")
        assert client.ping()["pong"] is True
        with pytest.raises(brokerd.BrokerdError):
            brokerd.BrokerdClient(server.socket_path, "").ping()
    finally:
        server.shutdown_and_close()

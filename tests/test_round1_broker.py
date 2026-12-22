"""Round-1 broker/egress/commands/brokerd hardening regressions.

Each test names the finding it pins: B1 route scope, D02/B4 broker
budgets, B3/D05 egress bounds, B5/B6/B7 host grammar, F9 destination
flags, F10 TOCTOU, H4 grant identity, D03/D05/D06 bounded state,
D11 quota counting, F13 env scrub, B8 DoH card warning.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import shutil
import tempfile
from pathlib import Path

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker, brokerd, codex_auth, commands, egress
from claude_on_the_fly.approvals import (
    ApprovalBroker,
    ApprovalRequest,
    GlobalApprovalBudget,
    QuotaTracker,
    RecordingGate,
)
from claude_on_the_fly.broker import Broker, Route
from claude_on_the_fly.brokerd import Brokerd, BrokerdConfig, PeerCredentials
from claude_on_the_fly.commands import ShimmedTool
from tests.test_egress import EgressProxy  # pinned-token wrapper
from tests.test_egress_hardening import (
    connect_through,
    pin_resolution,
    start_echo_server,
)

PEER = PeerCredentials(pid=None, uid=None, gid=None, mechanism="unavailable")


# --- B1: route scope defaults -------------------------------------------------


def test_anthropic_route_enforces_by_default(monkeypatch):
    monkeypatch.delenv(broker.SCOPE_MODE_SETTING, raising=False)
    route = broker.DEFAULT_ROUTES[0]
    assert route.scope_mode == ""  # enforce; warn is explicit opt-in only
    assert broker._scope_mode(route) == "enforce"
    monkeypatch.setenv(broker.SCOPE_MODE_SETTING, "warn")
    assert broker._scope_mode(route) == "warn"


def test_openai_env_route_is_sub_scoped(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    routes = brokerd._hosted_routes(keychain=True, codex=False)
    openai = next(r for r in routes if r.prefix == "/openai")
    assert "POST v1/chat/completions" in openai.operations
    assert "POST v1/responses" in openai.operations
    assert openai.allowed_query_keys == frozenset()
    assert broker._scope_misses(openai, "GET", "v1/files", []) != []
    assert broker._scope_misses(openai, "POST", "v1/responses", ["api-version"]) != []


def test_codex_route_operations_are_exact_pairs():
    assert codex_auth.ALLOWED_OPERATIONS
    tails = {op.split(" ", 1)[1] for op in codex_auth.ALLOWED_OPERATIONS}
    assert tails == set(codex_auth.ALLOWED_TAILS)
    assert "POST backend-api/codex/responses" in codex_auth.ALLOWED_OPERATIONS
    assert "GET backend-api/codex/responses" not in codex_auth.ALLOWED_OPERATIONS
    assert "DELETE backend-api/ps/mcp" not in codex_auth.ALLOWED_OPERATIONS
    assert frozenset({"client_version"}) == codex_auth.ALLOWED_QUERY_KEYS


# --- B5/B6/B7/B8: host grammar, ports, never-ask, DoH -------------------------


@pytest.mark.parametrize(
    "host",
    [
        "2130706433",
        "0x7f000001",
        "0177.0.0.1",
        "127.1",
        "0x7f.0.0.1",
        "example.123",
        "-bad.example",
        "bad-.example",
        "a" * 64 + ".example",
        "exa mple.com",
        "under_score.example",
    ],
)
def test_numeric_and_malformed_hosts_are_not_valid(host):
    assert egress.is_valid_host(host) is False


@pytest.mark.parametrize(
    "host",
    ["example.com", "api.anthropic.com", "metadata", "127.0.0.1", "fd00:ec2::254"],
)
def test_ordinary_hosts_stay_valid(host):
    assert egress.is_valid_host(host) is True


@pytest.mark.parametrize(
    "target",
    [
        "example.com:0443",
        "example.com:٤٤٣",
        "example.com:²",
        "example.com:443 ",
        "example.com:+443",
        "example.com:65536",
        "example.com:0",
        "example.com:",
    ],
)
def test_port_grammar_is_strict_ascii_decimal(target):
    assert egress.parse_connect_target(target) is None


def test_port_grammar_accepts_ordinary_ports():
    assert egress.parse_connect_target("example.com:443") == ("example.com", 443)
    assert egress.parse_connect_target("[fd00:ec2::254]:443") == ("fd00:ec2::254", 443)


def test_never_ask_includes_imds_ipv6():
    assert "fd00:ec2::254" in egress.default_never_ask()
    assert "fd00:ec2::254:*" in egress.never_ask_subjects()


def test_doh_hosts_recognised():
    assert egress.is_doh_host("dns.google")
    assert egress.is_doh_host("doh.example.net")
    assert not egress.is_doh_host("api.anthropic.com")


async def test_numeric_host_refused_without_asking(monkeypatch):
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    decision = await proxy._permitted("2130706433", 443)
    assert decision.address is None
    assert gate.seen == []


async def test_doh_approval_card_warns(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    try:
        decision = await proxy._permitted("dns.google", 443)
        assert decision.address is not None
        assert "DNS-over-HTTPS" in gate.seen[0].detail
    finally:
        echo.close()


# --- broker harness ------------------------------------------------------------


@pytest.fixture
def fake_keychain(monkeypatch):
    monkeypatch.setattr(broker, "read_keychain", lambda service: "REAL")
    monkeypatch.delenv(broker.SCOPE_MODE_SETTING, raising=False)


async def _start_broker(routes, *, upstream_handler=None, **broker_kwargs):
    received: list[dict] = []

    async def handler(request: web.Request) -> web.StreamResponse:
        received.append({"method": request.method, "path": request.path})
        if upstream_handler is not None:
            return await upstream_handler(request)
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    up_port = runner.addresses[0][1]
    routes = [
        dataclasses.replace(route, upstream=f"http://localhost:{up_port}")
        for route in routes
    ]
    bro = Broker(routes, **broker_kwargs)
    await bro.start()
    return bro, runner, received


def _route() -> Route:
    return Route(
        "/anthropic",
        "https://api.anthropic.com",
        "x-api-key",
        "cotf-a",
        operations=frozenset({"POST v1/messages"}),
        allowed_query_keys=frozenset({"beta"}),
    )


async def test_anthropic_scope_miss_denied_by_default(fake_keychain):
    bro, runner, received = await _start_broker([_route()])
    try:
        async with ClientSession() as client:
            base = bro.route_url("/anthropic")
            assert (await client.post(base + "/v1/messages", json={})).status == 200
            assert (await client.get(base + "/v1/models")).status == 403
        assert [r["path"] for r in received] == ["/v1/messages"]
    finally:
        await bro.stop()
        await runner.cleanup()


# --- D02/B4: per-turn budgets, body caps, response cap ------------------------


async def test_per_turn_request_budget(fake_keychain):
    bro, runner, _ = await _start_broker([_route()], max_requests_per_turn=2)
    try:
        async with ClientSession() as client:
            with bro.turn_url("/anthropic") as url:
                assert (await client.post(url + "/v1/messages", json={})).status == 200
                assert (await client.post(url + "/v1/messages", json={})).status == 200
                assert (await client.post(url + "/v1/messages", json={})).status == 429
            # A fresh turn token has a fresh budget.
            with bro.turn_url("/anthropic") as url:
                assert (await client.post(url + "/v1/messages", json={})).status == 200
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_per_turn_byte_budget(fake_keychain):
    bro, runner, _ = await _start_broker([_route()], max_bytes_per_turn=64)
    try:
        async with ClientSession() as client:
            with bro.turn_url("/anthropic") as url:
                big = {"model": "m", "pad": "x" * 200}
                assert (await client.post(url + "/v1/messages", json=big)).status == 429
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_body_model_and_token_caps(fake_keychain):
    bro, runner, received = await _start_broker([_route()])
    try:
        async with ClientSession() as client:
            base = bro.route_url("/anthropic")
            ok = {"model": "claude-x", "max_tokens": 128000}
            assert (await client.post(base + "/v1/messages", json=ok)).status == 200
            huge = {"model": "claude-x", "max_tokens": 10_000_000}
            assert (await client.post(base + "/v1/messages", json=huge)).status == 400
            bad_model = {"model": 42, "max_tokens": 10}
            assert (
                await client.post(base + "/v1/messages", json=bad_model)
            ).status == 400
            # Unparseable bodies are upstream's problem, not refused here.
            resp = await client.post(
                base + "/v1/messages",
                data=b"not json",
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 200
        assert len(received) == 2
    finally:
        await bro.stop()
        await runner.cleanup()


def test_body_refusal_unit():
    assert broker._body_refusal(b'{"max_output_tokens": 999999999}') is not None
    assert broker._body_refusal(b'{"max_tokens": true}') is not None
    assert broker._body_refusal(b'{"model": "m", "max_tokens": 4096}') is None
    assert broker._body_refusal(b"plain text") is None


async def test_response_byte_cap_truncates(fake_keychain):
    async def big(request: web.Request) -> web.Response:
        return web.Response(body=b"x" * 10000)

    bro, runner, _ = await _start_broker(
        [_route()], upstream_handler=big, max_response_bytes=1000
    )
    try:
        async with ClientSession() as client:
            base = bro.route_url("/anthropic")
            resp = await client.post(base + "/v1/messages", json={})
            body = await resp.read()
            assert len(body) <= 1000 + broker._CHUNK
            assert len(body) < 10000
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_per_turn_concurrency_limit(fake_keychain):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(request: web.Request) -> web.Response:
        started.set()
        await release.wait()
        return web.json_response({"ok": True})

    bro, runner, _ = await _start_broker(
        [_route()], upstream_handler=slow, max_concurrent_per_turn=1
    )
    try:
        async with ClientSession() as client:
            with bro.turn_url("/anthropic") as url:
                first = asyncio.ensure_future(
                    client.post(url + "/v1/messages", json={})
                )
                await asyncio.wait_for(started.wait(), timeout=5)
                second = asyncio.ensure_future(
                    client.post(url + "/v1/messages", json={})
                )
                await asyncio.sleep(0.2)
                assert not second.done()  # queued on the semaphore
                release.set()
                assert (await first).status == 200
                assert (await second).status == 200
    finally:
        release.set()
        await bro.stop()
        await runner.cleanup()


def test_connector_limits_are_explicit():
    bro = Broker([_route()], connector_limit=7, connector_limit_per_host=3)
    assert bro._connector_limit == 7
    assert bro._connector_limit_per_host == 3
    with pytest.raises(ValueError):
        Broker([_route()], max_requests_per_turn=0)


# --- B3/D05: egress session bounds ---------------------------------------------


async def test_preapproved_tunnel_gets_ttl(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"upstream.example"}),
    )
    try:
        decision = await proxy._permitted("upstream.example", 443)
        assert decision.because == "pre-approved host"
        assert decision.tunnel_ttl_seconds == egress.DEFAULT_PREAPPROVED_TTL_SECONDS
    finally:
        echo.close()


async def test_session_aggregate_budget_refuses_new_tunnels(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)),
        allowed_hosts=frozenset({"upstream.example"}),
        session_max_bytes=10,
    )
    port = await proxy.start()
    try:
        status, _body = await connect_through(port, "upstream.example:443", b"hello")
        assert status.startswith(b"HTTP/1.1 200")
        assert proxy._session_bytes > 0
        proxy._session_bytes = 10  # budget spent
        decision = await proxy._permitted("upstream.example", 443)
        assert decision.address is None
        assert "budget" in decision.refusal.body
    finally:
        await proxy.stop()
        echo.close()


async def test_concurrent_tunnel_limit(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)),
        allowed_hosts=frozenset({"upstream.example"}),
        max_concurrent_tunnels=1,
    )
    port = await proxy.start()
    try:
        # Hold one tunnel open by hand.
        from tests.test_egress import proxy_authorization

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.example:443 HTTP/1.1\r\n"
            + proxy_authorization().encode()
            + b"\r\n\r\n"
        )
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        status, _ = await connect_through(port, "upstream.example:443")
        assert status.startswith(b"HTTP/1.1 403")
        writer.close()
    finally:
        await proxy.stop()
        echo.close()


async def test_idle_tunnel_closes(monkeypatch):
    async def greet_then_silence(reader, writer):
        writer.write(b"hi")
        await writer.drain()
        await asyncio.sleep(3600)

    quiet = await asyncio.start_server(greet_then_silence, "127.0.0.1", 0)
    pin_resolution(monkeypatch, quiet.sockets[0].getsockname()[1])
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)),
        allowed_hosts=frozenset({"upstream.example"}),
        idle_timeout_seconds=0.2,
        preapproved_ttl_seconds=None,
    )
    port = await proxy.start()
    try:
        from tests.test_egress import proxy_authorization

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.example:443 HTTP/1.1\r\n"
            + proxy_authorization().encode()
            + b"\r\n\r\n"
        )
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        assert await reader.readexactly(2) == b"hi"
        assert await asyncio.wait_for(reader.read(64), timeout=5) == b""
        writer.close()
    finally:
        await proxy.stop()
        quiet.close()


async def test_revoke_host_cuts_live_tunnel(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    port = await proxy.start()
    try:
        from tests.test_egress import proxy_authorization

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.example:443 HTTP/1.1\r\n"
            + proxy_authorization().encode()
            + b"\r\n\r\n"
        )
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        assert proxy.revoke_host("upstream.example") == 1
        assert await asyncio.wait_for(reader.read(64), timeout=5) == b""
        assert not proxy._approvals.allows("host:upstream.example:443")
        writer.close()
    finally:
        await proxy.stop()
        echo.close()


async def test_policy_refresh_cuts_tunnel_to_removed_host(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"upstream.example"}),
    )
    port = await proxy.start()
    try:
        from tests.test_egress import proxy_authorization

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.example:443 HTTP/1.1\r\n"
            + proxy_authorization().encode()
            + b"\r\n\r\n"
        )
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        # Simulate the operator removing the host: front-loaded set is
        # what _refresh_policy unions, so dropping it there is the edit.
        proxy._front_loaded_allowed = frozenset()
        proxy._refresh_policy()
        assert await asyncio.wait_for(reader.read(64), timeout=5) == b""
        writer.close()
    finally:
        await proxy.stop()
        echo.close()


# --- F9/F10: command destination flags and TOCTOU ------------------------------


@pytest.mark.parametrize(
    "tool,argv",
    [
        ("aws", ["logs", "tail", "g", "--endpoint-url", "https://evil.example"]),
        ("aws", ["logs", "tail", "g", "--endpoint-u=https://evil.example"]),
        ("aws", ["logs", "tail", "g", "--profile", "prod"]),
        ("gh", ["pr", "view", "1", "--web"]),
        ("gh", ["pr", "create", "--base-u", "https://evil.example"]),
        ("curlish", ["get", "--base", "https://evil.example"]),
        ("gh", ["pr", "view", "1", "-w"]),
        ("gh", ["pr", "view", "1", "--hostname", "evil.example"]),
        ("kubectl", ["get", "pods", "--context", "other"]),
        ("gcloud", ["compute", "list", "--project", "other"]),
    ],
)
def test_destination_flags_refused(tool, argv):
    assert commands.refused_destination(ShimmedTool(tool), argv) is not None


@pytest.mark.parametrize(
    "tool,argv",
    [
        ("gh", ["pr", "view", "1", "--json", "title"]),
        ("aws", ["logs", "tail", "g", "--since", "1h"]),
        ("gh", ["pr", "list", "--limit", "5"]),
        # Whole flags that only look like a shortened --base-url, --region-endpoint.
        ("gh", ["pr", "create", "--base", "main"]),
        ("gh", ["pr", "create", "--base=main"]),
        ("aws", ["rds", "describe-db-instances", "--region", "us-west-2"]),
    ],
)
def test_ordinary_flags_not_destination_refused(tool, argv):
    assert commands.refused_destination(ShimmedTool(tool), argv) is None


async def test_destination_flag_refused_by_broker_run(tmp_path):
    tool = ShimmedTool(name="echo", allow=(("logs", "tail"),))
    broker = commands.CommandBroker(tmp_path / "shims", (tool,))
    result = await broker._run(
        tool,
        ["logs", "tail", "g", "--endpoint-url", "https://evil.example"],
        {"cwd": str(tmp_path)},
        workspace=tmp_path,
    )
    assert result.refused and result.rc == 126
    assert "endpoint-url" in result.stderr


def test_symlink_component_refused(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "file.txt").write_text("x")
    os.symlink(tmp_path / "real", tmp_path / "link")
    assert (
        commands._unsafe_path_argument(["link/file.txt"], str(tmp_path), [tmp_path])
        is not None
    )
    assert (
        commands._unsafe_path_argument(["real/file.txt"], str(tmp_path), [tmp_path])
        is None
    )


def test_cwd_pin_detects_swap(tmp_path):
    identity = commands.cwd_identity(str(tmp_path))
    assert commands.cwd_unchanged(str(tmp_path), identity)
    other = tmp_path / "other"
    other.mkdir()
    assert not commands.cwd_unchanged(str(other), identity)


async def test_command_concurrency_semaphore(tmp_path):
    broker = commands.CommandBroker(
        tmp_path / "shims", (ShimmedTool(name="echo", allow=((),)),), max_concurrent=1
    )
    assert broker._run_semaphore._value == 1


# --- H4/D03: brokerd grant identity and bounded state ---------------------------


def _brokerd(tmp_path, **overrides) -> Brokerd:
    config = BrokerdConfig(data_dir=tmp_path, token="tok", workspace_roots=(tmp_path,))
    for key, value in overrides.items():
        setattr(config, key, value)
    return Brokerd(config)


def _approval_args(tmp_path, **extra):
    args = {
        "tool_name": "Bash",
        "input": {"command": "ls -la /"},
        "tool_use_id": "tu-1",
        "source": "claude",
        "workspace": str(tmp_path),
    }
    args.update(extra)
    return args


def test_grant_binds_to_workspace_identity(tmp_path):
    daemon = _brokerd(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    pre = daemon._op_approval_decide(_approval_args(tmp_path, phase="precheck"), PEER)
    assert pre["behavior"] == "ask"
    recorded = daemon._op_approval_decide(
        _approval_args(
            tmp_path, phase="record", granted=True, ask_nonce=pre["ask_nonce"]
        ),
        PEER,
    )
    assert recorded["behavior"] == "allow"
    # Same workspace: standing grant.
    again = daemon._op_approval_decide(_approval_args(tmp_path, phase="precheck"), PEER)
    assert again["behavior"] == "allow"
    # Different workspace: the grant does not travel.
    elsewhere = daemon._op_approval_decide(
        _approval_args(other, phase="precheck"), PEER
    )
    assert elsewhere["behavior"] == "ask"


def test_grant_binds_to_session_identity(tmp_path):
    daemon = _brokerd(tmp_path)
    pre = daemon._op_approval_decide(
        _approval_args(tmp_path, phase="precheck", session_id="chat-1"), PEER
    )
    assert pre["behavior"] == "ask"
    # Recording under a different session cannot spend the nonce.
    wrong = daemon._op_approval_decide(
        _approval_args(
            tmp_path,
            phase="record",
            granted=True,
            ask_nonce=pre["ask_nonce"],
            session_id="chat-2",
        ),
        PEER,
    )
    assert wrong["behavior"] == "deny"


def test_ask_without_identity_fails_closed(tmp_path):
    daemon = _brokerd(tmp_path)
    args = _approval_args(tmp_path, phase="precheck")
    del args["workspace"]
    result = daemon._op_approval_decide(args, PEER)
    assert result["behavior"] == "deny"
    assert "identity" in result["message"]


def test_pending_asks_capped_and_swept(tmp_path):
    daemon = _brokerd(tmp_path, max_pending_asks=2)
    for index in range(2):
        result = daemon._op_approval_decide(
            _approval_args(
                tmp_path,
                phase="precheck",
                tool_use_id=f"tu-{index}",
                input={"command": f"ls /{index}"},
            ),
            PEER,
        )
        assert result["behavior"] == "ask"
    third = daemon._op_approval_decide(
        _approval_args(
            tmp_path, phase="precheck", tool_use_id="tu-3", input={"command": "ls /3"}
        ),
        PEER,
    )
    assert third["behavior"] == "deny"
    # Expired pendings are swept proactively, freeing the cap.
    for key in list(daemon._pending_asks):
        grant_key, tid, _ = daemon._pending_asks[key]
        daemon._pending_asks[key] = (grant_key, tid, 0.0)
    fourth = daemon._op_approval_decide(
        _approval_args(
            tmp_path, phase="precheck", tool_use_id="tu-4", input={"command": "ls /4"}
        ),
        PEER,
    )
    assert fourth["behavior"] == "ask"


def test_decisions_bounded_and_rotated(tmp_path):
    decisions = tmp_path / "decisions.jsonl"
    daemon = _brokerd(
        tmp_path,
        decisions_path=decisions,
        decisions_max_records=3,
        decisions_max_bytes=1024,
    )
    for index in range(30):
        daemon._op_approval_decide(
            _approval_args(
                tmp_path,
                phase="precheck",
                tool_use_id=f"tu-{index}",
                input={"command": f"ls /{index} " + "x" * 50},
            ),
            PEER,
        )
    assert len(daemon.decisions) == 3
    total = sum(
        path.stat().st_size
        for path in tmp_path.glob("decisions.jsonl*")
        if path.is_file()
    )
    assert total < 3 * 1024 + 4096
    assert Path(f"{decisions}.1").exists()


def test_tool_name_length_capped(tmp_path):
    daemon = _brokerd(tmp_path)
    result = daemon._op_approval_decide(
        _approval_args(tmp_path, tool_name="x" * 200), PEER
    )
    assert result["behavior"] == "deny"


def test_brokerd_command_destination_flag_refused(tmp_path):
    tool = ShimmedTool(name="echo", allow=(("logs", "tail"),))
    daemon = _brokerd(tmp_path, tools=(tool,))
    result = daemon._op_command_run(
        {
            "tool": "echo",
            "argv": ["logs", "tail", "g", "--profile", "prod"],
            "cwd": str(tmp_path),
            "workspace": str(tmp_path),
        },
        PEER,
    )
    assert result["refused"] is True and result["rc"] == 126


# --- D06: approvals global budget, sweep, pending cap ---------------------------


async def test_global_approval_budget_shared_across_brokers():
    budget = GlobalApprovalBudget(limit=2, window_seconds=600)
    brokers = [
        ApprovalBroker(RecordingGate(default=True), global_budget=budget)
        for _ in range(2)
    ]
    for index, broker_ in enumerate(brokers):
        assert await broker_.check(
            ApprovalRequest(kind="host", subject=f"h{index}.example:443", detail="d")
        )
    third = ApprovalBroker(RecordingGate(default=True), global_budget=budget)
    assert not await third.check(
        ApprovalRequest(kind="host", subject="h3.example:443", detail="d")
    )


async def test_approval_broker_sweep_and_pending_cap():
    broker_ = ApprovalBroker(RecordingGate(default=False), max_pending=1)
    broker_.store.grant("host:old.example:443", -1)
    broker_._denied_until["host:gone.example:443"] = 0.0
    broker_.sweep()
    assert broker_.store.active() == []
    assert broker_._denied_until == {}

    gate = RecordingGate(default=True)
    capped = ApprovalBroker(gate, max_pending=0)
    assert not await capped.check(
        ApprovalRequest(kind="host", subject="x.example:443", detail="d")
    )
    assert gate.seen == []


# --- D11: quota counting ---------------------------------------------------------


def test_quota_tracker_counts_and_windows():
    from claude_on_the_fly.policy import Quota

    now = [1000.0]
    tracker = QuotaTracker(clock=lambda: now[0])
    quota = Quota(limit=2, window_seconds=60)
    assert tracker.charge("k", quota)
    assert tracker.charge("k", quota)
    assert not tracker.charge("k", quota)
    now[0] += 61
    assert tracker.charge("k", quota)
    assert tracker.charge("other", None)


async def test_egress_quota_refuses_after_limit(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    from claude_on_the_fly import policy

    decision = policy.Decision(
        policy.Verdict.ASK,
        policy.PolicyEntry(
            name="quota-host",
            kind="host",
            decision=policy.Verdict.ASK,
            scope="upstream.example",
            quota=policy.Quota(limit=1),
        ),
        "test",
        policy.Quota(limit=1),
    )
    monkeypatch.setattr(policy, "gate", lambda *a: decision)
    proxy = EgressProxy(ApprovalBroker(RecordingGate(default=True)))
    try:
        first = await proxy._permitted("upstream.example", 443)
        assert first.address is not None
        second = await proxy._permitted("upstream.example", 443)
        assert second.address is None
        assert "quota" in second.refusal.body
    finally:
        echo.close()


# --- F13: env scrub and child env ------------------------------------------------


def test_credential_env_shapes():
    for name in (
        "AWS_SECRET_ACCESS_KEY",
        "AWS_ACCESS_KEY_ID",
        "NPM_TOKEN",
        "NODE_AUTH_TOKEN",
        "MY_CLIENT_SECRET",
        "FOO_PRIVATE_KEY",
        "OPENAI_API_KEY",
        "DATABASE_URL",
    ):
        assert brokerd.is_credential_env(name), name
    for name in ("SLACK_BOT_TOKEN", "TELEGRAM_BOT_TOKEN", "HOME", "TOKENIZER_PATH"):
        assert not brokerd.is_credential_env(name), name


def test_child_env_narrowed(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("GH_UNRELATED_SETTING", "x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("ANTHROPIC_UNRELATED", "x")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "secret")
    monkeypatch.setenv("COTF_CMD_TOKEN", "secret")
    monkeypatch.setenv("COTF_SESSION_TOKEN", "secret")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    env = brokerd._child_env()
    assert env["GH_TOKEN"] == "secret"
    assert env["ANTHROPIC_API_KEY"] == "secret"
    assert env["AWS_SECRET_ACCESS_KEY"] == "secret"
    assert "GH_UNRELATED_SETTING" not in env
    assert "ANTHROPIC_UNRELATED" not in env
    assert "SLACK_BOT_TOKEN" not in env
    assert "COTF_CMD_TOKEN" not in env
    assert "COTF_SESSION_TOKEN" not in env


def test_scrub_frontend_env_expanded(monkeypatch):
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "secret")
    monkeypatch.setenv("NPM_TOKEN", "secret")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "keep")
    scrubbed = brokerd.scrub_frontend_env()
    assert "AWS_SECRET_ACCESS_KEY" in scrubbed
    assert "NPM_TOKEN" in scrubbed
    assert os.environ.get("SLACK_BOT_TOKEN") == "keep"


# --- relay connection limit -------------------------------------------------------


@pytest.fixture
def tmp_path():
    """Short data dir: macOS caps AF_UNIX at 104 bytes and pytest's basetemp
    under /var/folders is longer than that once the relay socket is appended."""
    path = Path(tempfile.mkdtemp(prefix="cotf-rl-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


async def test_relay_connection_limit(tmp_path):
    from claude_on_the_fly import netns_relay

    async def echo(reader, writer):
        try:
            while data := await reader.read(1024):
                writer.write(data)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    relay = netns_relay.LoopbackRelay(tmp_path / "relay", max_connections=1)
    sockets = await relay.start([port])
    try:
        first_reader, first_writer = await asyncio.open_unix_connection(
            path=str(sockets[port])
        )
        first_writer.write(b"hi")
        await first_writer.drain()
        assert await first_reader.readexactly(2) == b"hi"
        second_reader, second_writer = await asyncio.open_unix_connection(
            path=str(sockets[port])
        )
        second_writer.write(b"yo")
        await second_writer.drain()
        try:
            refused = await asyncio.wait_for(second_reader.read(64), timeout=5)
        except ConnectionResetError:
            refused = b""
        assert refused == b""
        first_writer.close()
        second_writer.close()
    finally:
        await relay.stop()
        server.close()


def test_decision_record_json_shape(tmp_path):
    daemon = _brokerd(tmp_path)
    daemon._op_approval_decide(_approval_args(tmp_path, phase="precheck"), PEER)
    record = daemon.decisions[-1]
    assert record["identity"].startswith("workspace:")
    json.dumps(record)  # serialisable for decisions.jsonl


def test_brokerd_thread_limit_refuses_excess_connections(tmp_path):
    import socket as socket_module

    daemon = _brokerd(tmp_path, max_threads=1)
    server = brokerd.BrokerdServer(daemon)
    try:
        assert server._thread_slots.acquire(blocking=False)
        left, right = socket_module.socketpair()
        try:
            server.process_request(left, None)
            # Refused: the accepted socket was closed, not queued.
            assert right.recv(1) == b""
        finally:
            right.close()
            server._thread_slots.release()
    finally:
        server.server_close()


async def test_policy_default_deny_does_not_block_broker(fake_keychain, monkeypatch):
    from claude_on_the_fly import policy

    # No matching entry: the credential-kind default is DENY, but that
    # is legacy-posture modelling, not an operator decision.
    monkeypatch.setattr(
        policy, "gate", lambda *a: policy.Decision(policy.Verdict.DENY, None, "default")
    )
    bro, runner, _ = await _start_broker([_route()])
    try:
        async with ClientSession() as client:
            base = bro.route_url("/anthropic")
            assert (await client.post(base + "/v1/messages", json={})).status == 200
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_policy_entry_deny_blocks_broker(fake_keychain, monkeypatch):
    from claude_on_the_fly import policy

    entry = policy.PolicyEntry(
        name="no-messages",
        kind="credential",
        decision=policy.Verdict.DENY,
        scope="POST /anthropic/v1/messages",
    )
    monkeypatch.setattr(
        policy, "gate", lambda *a: policy.Decision(policy.Verdict.DENY, entry, "test")
    )
    bro, runner, received = await _start_broker([_route()])
    try:
        async with ClientSession() as client:
            base = bro.route_url("/anthropic")
            assert (await client.post(base + "/v1/messages", json={})).status == 403
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()

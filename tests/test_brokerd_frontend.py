"""Frontend privsep migration: credentials live in brokerd, not here.

Load-bearing properties: (a) the frontend process/env/objects hold no
broker credential after spawn, (b) brokerd refuses unauthorized peers
on uid and token independently, (c) the op allowlist is closed,
(d) per-turn mint/revoke really gates the HTTP route, (e) command
execution happens in brokerd's environment, not the frontend's, and
(f) legacy mode is a loud explicit opt-out. Approval grants recorded
through the frontend card live in brokerd.
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import stat
import tempfile
from pathlib import Path

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker, brokerd, commands, sandbox_routes
from claude_on_the_fly.brokerd import BrokerdClient, BrokerdConfig, BrokerdError
from claude_on_the_fly.commands import ShimmedTool

SENTINEL = "sentinel-credential-value-7f3a"
ECHO = ShimmedTool(name="echo", allow=((),))


@pytest.fixture
def tmp_path():
    """Short data dir: macOS caps AF_UNIX at 104 bytes and pytest's basetemp
    under /var/folders is longer than that once brokerd.sock is appended."""
    path = Path(tempfile.mkdtemp(prefix="cotf-bd-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


async def _upstream(received: list[dict]) -> tuple[web.AppRunner, int]:
    async def handle(request: web.Request) -> web.Response:
        received.append(dict(request.headers))
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, runner.addresses[0][1]


def _spawn(tmp_path, upstream_port: int, tools=(ECHO,)):
    return brokerd.spawn_brokerd(
        data_dir=tmp_path,
        keychain=False,
        codex=False,
        tools=tools,
        extra_routes=[
            {
                "prefix": "/test",
                "upstream": f"http://localhost:{upstream_port}",
                "header": "x-api-key",
                "env_var": "ANTHROPIC_API_KEY",
                "base_url_env_var": "TEST_BASE_URL",
            }
        ],
    )


def _all_strings(obj: object, seen: set[int] | None = None) -> list[str]:
    seen = seen if seen is not None else set()
    if id(obj) in seen:
        return []
    seen.add(id(obj))
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        out: list[str] = []
        for key, value in obj.items():
            out += _all_strings(key, seen) + _all_strings(value, seen)
        return out
    if isinstance(obj, (list, tuple, set, frozenset)):
        out = []
        for item in obj:
            out += _all_strings(item, seen)
        return out
    namespace = getattr(obj, "__dict__", None)
    if isinstance(namespace, dict):
        return _all_strings(namespace, seen)
    return []


async def test_frontend_holds_no_credential_after_spawn(tmp_path, monkeypatch):
    """(a) Sentinel in env before spawn; gone from frontend after, and
    absent from the RemoteBroker object and its placeholder template,
    while brokerd still injects it upstream."""
    received: list[dict] = []
    runner, port = await _upstream(received)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    monkeypatch.setenv("OPENAI_API_KEY", SENTINEL + "-openai")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "slack-frontend-token")
    remote = await asyncio.to_thread(_spawn, tmp_path, port)
    try:
        assert "ANTHROPIC_API_KEY" not in os.environ
        assert "OPENAI_API_KEY" not in os.environ
        # The frontend's own token is not scrubbed.
        assert os.environ["SLACK_BOT_TOKEN"] == "slack-frontend-token"
        assert SENTINEL not in repr(remote)
        assert SENTINEL not in " ".join(_all_strings(vars(remote)))
        template = remote.base_url_env()["TEST_BASE_URL"]
        assert brokerd.PLACEHOLDER_TOKEN in template
        assert SENTINEL not in template
        # Brokerd does hold it: a minted URL injects the sentinel.
        url = remote.mint("/test")
        async with (
            ClientSession() as client,
            client.get(url + "/v1/messages") as resp,
        ):
            assert resp.status == 200
        headers = {k.lower(): v for k, v in received[-1].items()}
        assert headers.get("x-api-key") == SENTINEL
        remote.revoke(url)
    finally:
        await remote.stop()
        await runner.cleanup()


def test_brokerd_refuses_unauthorized_peers(tmp_path):
    """(b) Wrong uid with the right token, and right uid with the
    wrong token, are both refused."""
    config = BrokerdConfig(
        data_dir=tmp_path,
        token="the-right-token",
        allowed_uids=frozenset({os.getuid() + 4242}),
    )
    server = brokerd.serve(config)
    try:
        with pytest.raises(BrokerdError) as excinfo:
            BrokerdClient(server.socket_path, "the-right-token").ping()
        assert excinfo.value.code == "unauthorized"
    finally:
        server.shutdown_and_close()

    config = BrokerdConfig(data_dir=tmp_path, token="the-right-token")
    server = brokerd.serve(config)
    try:
        with pytest.raises(BrokerdError) as excinfo:
            BrokerdClient(server.socket_path, "the-wrong-token").ping()
        assert excinfo.value.code == "unauthorized"
        assert BrokerdClient(server.socket_path, "the-right-token").ping()["pong"]
    finally:
        server.shutdown_and_close()


async def test_op_allowlist_is_closed(tmp_path, monkeypatch):
    """(c) Ops outside the allowlist are refused, as are mints for
    routes brokerd does not host."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    remote = await asyncio.to_thread(
        brokerd.spawn_brokerd,
        data_dir=tmp_path,
        keychain=False,
        codex=False,
        tools=(ECHO,),
    )
    try:
        for op in ("read_credential", "exec", "broker_stop", ""):
            with pytest.raises(BrokerdError) as excinfo:
                remote.client.call(op, {})
            assert excinfo.value.code == "unknown_op"
        with pytest.raises(BrokerdError) as excinfo:
            remote.client.broker_mint("/anthropic")
        assert excinfo.value.code == "unknown_route"
    finally:
        await remote.stop()


async def test_per_turn_mint_and_revoke_gate_the_route(tmp_path, monkeypatch):
    """(d) A minted per-turn URL works; after the turn ends (revoke
    notified to brokerd) the same URL is 403. The placeholder
    template itself never works."""
    received: list[dict] = []
    runner, port = await _upstream(received)
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    remote = await asyncio.to_thread(_spawn, tmp_path, port)
    try:
        template = remote.base_url_env()["TEST_BASE_URL"]
        async with ClientSession() as client:
            async with client.get(template + "/v1/messages") as resp:
                assert resp.status == 403
            with sandbox_routes.use("jail", remote.base_url_env()):
                scoped = sandbox_routes.urls()["TEST_BASE_URL"]
                assert scoped != template
                assert brokerd.PLACEHOLDER_TOKEN not in scoped
                async with client.get(scoped + "/v1/messages") as resp:
                    assert resp.status == 200
            # Turn ended: sandbox_routes closed the stack, which
            # revoked the token in brokerd.
            async with client.get(scoped + "/v1/messages") as resp:
                assert resp.status == 403
            # Explicit mint/revoke pair, same property.
            url = remote.mint("/test")
            async with client.get(url + "/v1/messages") as resp:
                assert resp.status == 200
            assert remote.revoke(url) is True
            async with client.get(url + "/v1/messages") as resp:
                assert resp.status == 403
    finally:
        await remote.stop()
        await runner.cleanup()


async def test_command_run_executes_in_brokerd_not_frontend(tmp_path, monkeypatch):
    """(e) The shim HTTP endpoint forwards; the tool runs with
    brokerd's environment (a credential env scrubbed from the
    frontend) under a different parent process."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    tool = bindir / "faketool"
    tool.write_text('#!/bin/sh\necho "key=$FAKE_TOOL_API_KEY ppid=$PPID args=$*"\n')
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_TOOL_API_KEY", SENTINEL)
    shimmed = ShimmedTool(
        name="faketool",
        allow=((),),
        env_passthrough=frozenset({"FAKE_TOOL_API_KEY"}),
    )
    remote = await asyncio.to_thread(
        brokerd.spawn_brokerd,
        data_dir=tmp_path,
        keychain=False,
        codex=False,
        tools=(shimmed,),
    )
    # Scrubbed from the frontend at spawn; only brokerd still has it.
    assert "FAKE_TOOL_API_KEY" not in os.environ
    workspace = tmp_path / "ws"
    workspace.mkdir()
    command_broker = commands.CommandBroker(
        tmp_path / "shims", (shimmed,), brokerd_client=remote.client
    )
    await command_broker.start()
    try:
        env = command_broker.agent_env(workspace)
        async with (
            ClientSession() as client,
            client.post(
                f"{env[commands.ENDPOINT_ENV]}/run",
                json={"tool": "faketool", "argv": ["hello"], "cwd": str(workspace)},
                headers={commands.TOKEN_HEADER: env[commands.TOKEN_ENV]},
            ) as resp,
        ):
            payload = await resp.json()
        assert payload["rc"] == 0
        assert f"key={SENTINEL}" in payload["stdout"]
        ppid = int(payload["stdout"].split("ppid=")[1].split()[0])
        assert ppid != os.getpid()
        assert ppid == remote.pid
        # Workspace binding still enforced on the forwarded path.
        async with (
            ClientSession() as client,
            client.post(
                f"{env[commands.ENDPOINT_ENV]}/run",
                json={"tool": "faketool", "argv": ["hello"], "cwd": str(tmp_path)},
                headers={commands.TOKEN_HEADER: env[commands.TOKEN_ENV]},
            ) as resp,
        ):
            payload = await resp.json()
        assert payload["rc"] == 126 and payload["refused"] is True
    finally:
        await command_broker.stop()
        await remote.stop()


async def test_approval_grant_lives_in_brokerd(tmp_path, monkeypatch):
    """Operator card in the frontend, grant state in brokerd: a fresh
    PermissionService (new frontend grant store, denying gate) is
    still allowed by the grant recorded earlier."""
    from claude_on_the_fly import permissions
    from claude_on_the_fly.approvals import ApprovalBroker, RecordingGate, tool_policy

    remote = await asyncio.to_thread(
        brokerd.spawn_brokerd,
        data_dir=tmp_path,
        keychain=False,
        codex=False,
        tools=(ECHO,),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    call = permissions.ToolCall(
        name="Bash", input={"command": "make deploy"}, tool_use_id="t1"
    )
    try:
        gate = RecordingGate(default=True)
        service = permissions.PermissionService(
            broker=ApprovalBroker(gate, policies={"tool": tool_policy()}),
            workspace=workspace,
            brokerd_client=remote.client,
        )
        allowed, _ = await service.decide(call, permissions.SOURCE_CLAUDE)
        assert allowed is True
        assert len(gate.seen) == 1

        denying_gate = RecordingGate(default=False)
        fresh = permissions.PermissionService(
            broker=ApprovalBroker(denying_gate, policies={"tool": tool_policy()}),
            workspace=workspace,
            brokerd_client=remote.client,
        )
        allowed, message = await fresh.decide(call, permissions.SOURCE_CLAUDE)
        assert allowed is True
        assert "brokerd" in message
        assert denying_gate.seen == []
    finally:
        await remote.stop()


def test_privsep_is_the_default(monkeypatch):
    monkeypatch.delenv("COTF_BROKER_PRIVSEP", raising=False)
    assert brokerd.privsep_mode() == "enforce"
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "bogus")
    assert brokerd.privsep_mode() == "enforce"


async def test_legacy_mode_warns_loudly(tmp_path, monkeypatch, caplog):
    """(f) Legacy is an explicit opt-out with a startup WARNING
    naming the risk; execution returns to the frontend process."""
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "legacy")
    monkeypatch.setattr(brokerd, "_legacy_warned", False)
    assert brokerd.privsep_mode() == "legacy"
    command_broker = commands.CommandBroker(tmp_path / "shims", (ECHO,))
    with caplog.at_level(logging.WARNING):
        await command_broker.start()
    try:
        assert command_broker.brokerd_client is None
        warnings = [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING
        ]
        assert any(
            "broker.privsep=legacy" in message and "hold" in message
            for message in warnings
        )
    finally:
        await command_broker.stop()


async def test_start_default_broker_privsep_publishes_placeholder(
    tmp_path, monkeypatch
):
    """The default path: start_default_broker spawns brokerd, the
    published base URL is a placeholder template, and the env key is
    scrubbed from the frontend."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", SENTINEL)
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", tmp_path)
    with sandbox_routes.use("jail", {}) as urls:
        remote = await broker.start_default_broker(tools=(ECHO,))
        try:
            assert isinstance(remote, brokerd.RemoteBroker)
            assert "ANTHROPIC_API_KEY" not in os.environ
            assert brokerd.PLACEHOLDER_TOKEN in urls["ANTHROPIC_BASE_URL"]
            assert SENTINEL not in urls["ANTHROPIC_BASE_URL"]
        finally:
            await remote.stop()

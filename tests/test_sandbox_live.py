"""The sandbox settings are live: an edit applies from the next turn.

A turn holds the values it started with, because it spawns more than once
(a retry, a compaction) and each spawn decides its boundary from them.
"""

from __future__ import annotations

import pytest

from claude_on_the_fly import sandbox, sandbox_ops, sandbox_routes, settings


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    for name in ("COTF_SANDBOX", "COTF_SANDBOX_EGRESS"):
        monkeypatch.delenv(name, raising=False)


def test_the_sandbox_mode_follows_an_edit(operator_settings):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    settings.check_operator_settings()
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    assert sandbox.default_mode() == "jail"
    assert "sandbox.mode" not in settings.check_reload()


def test_the_egress_mode_follows_an_edit(operator_settings):
    operator_settings.write_text("sandbox:\n  egress: gated\n")
    settings.check_operator_settings()
    operator_settings.write_text("sandbox:\n  egress: open\n")
    assert sandbox.egress_mode() == "open"
    assert not sandbox.egress_asks()
    assert "sandbox.egress" not in settings.check_reload()


def test_the_routing_blocks_follow_an_edit(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: jail\n  chat:\n    mode: jail\n")
    settings.check_operator_settings()
    operator_settings.write_text(
        "sandbox:\n  mode: jail\n  chat:\n    mode: jail\n    slack:\n      C1: env\n"
    )
    assert sandbox_routes.policy().chat("slack", "C1") == "env"
    changed = settings.check_reload()
    for name in ("sandbox.chat", "sandbox.scheduler", "sandbox.profiles"):
        assert name not in changed


def test_a_turn_keeps_the_sandbox_settings_it_started_with(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: env\n  egress: gated\n")
    token = sandbox.pin_turn()
    try:
        operator_settings.write_text("sandbox:\n  mode: jail\n  egress: open\n")
        assert sandbox.default_mode() == "env"
        assert sandbox.egress_mode() == "gated"
    finally:
        sandbox.reset_turn(token)
    assert sandbox.default_mode() == "jail"
    assert sandbox.egress_mode() == "open"


def test_a_broken_mode_is_refused_when_the_turn_pins_it(operator_settings):
    """A typo is still refused, now at the turn that would have used it."""
    operator_settings.write_text("sandbox:\n  mode: jial\n")
    with pytest.raises(sandbox.SandboxModeError, match="jial"):
        sandbox.pin_turn()


# --- The chat daemon builds what a turn's mode needs, or refuses the turn -----

import asyncio  # noqa: E402
from unittest.mock import AsyncMock, MagicMock  # noqa: E402

from claude_on_the_fly import orchestrator as orchestrator_mod  # noqa: E402
from claude_on_the_fly.agent import Response  # noqa: E402
from claude_on_the_fly.orchestrator import (  # noqa: E402
    GlobalApprovalBudget,
    Orchestrator,
    SandboxServices,
    ServiceSet,
    Turn,
)
from tests.test_orchestrator import StubFrontend  # noqa: E402


def _fake_services(monkeypatch, events: list[str], *, verify_fails: bool = False):
    """_start_sandbox and verify_boundary stubbed; records what was built when."""
    commands_broker = MagicMock()
    commands_broker.agent_env = lambda workspace: {
        orchestrator_mod.commands.ENDPOINT_ENV: "http://127.0.0.1:9",
        orchestrator_mod.commands.TOKEN_ENV: "t",
    }
    egress_manager = MagicMock()
    egress_manager.env_for = AsyncMock(
        return_value={"HTTPS_PROXY": "http://127.0.0.1:8"}
    )
    egress_manager.close_all = AsyncMock()
    commands_broker.stop = AsyncMock()
    credential_broker = MagicMock()
    credential_broker.stop = AsyncMock()

    async def start_sandbox(_frontend, _budget=None):
        # Yield once, as a real bind would, so racing turns actually overlap.
        await asyncio.sleep(0)
        if not sandbox.enabled():
            events.append("start:off")
            return None, None, None
        events.append(f"start:{sandbox.mode()}")
        if sandbox.mode() == "jail":
            await sandbox.verify_boundary()
        return credential_broker, egress_manager, commands_broker

    async def verify_boundary(workspace=None):
        events.append("verify")
        if verify_fails:
            raise RuntimeError("jail could not hold its egress deny")

    monkeypatch.setattr(orchestrator_mod, "_start_sandbox", start_sandbox)
    monkeypatch.setattr(orchestrator_mod.sandbox, "verify_boundary", verify_boundary)
    return egress_manager


async def _daemon(monkeypatch, tmp_path, events, **kw):
    frontend = StubFrontend()
    egress_manager = _fake_services(monkeypatch, events, **kw)
    services = SandboxServices(frontend, GlobalApprovalBudget(), {})
    await services.start(None)
    orch = Orchestrator(frontend, "test", sandbox_services=services)
    seen: list[dict] = []

    async def fake_run(*_args, **_kwargs):
        env = sandbox._SESSION_ENV.get() or {}
        events.append(f"run:{sandbox.mode()}")
        seen.append(dict(env))
        return Response(body="done")

    monkeypatch.setattr(orchestrator_mod.agent, "run", fake_run)
    monkeypatch.setattr(orch, "_workspace_for", lambda _chat: tmp_path, raising=False)
    return frontend, orch, seen, egress_manager


async def test_a_jail_turn_after_an_off_start_builds_and_verifies_first(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _frontend, orch, seen, _ = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    await orch._process(1, Turn(text="first"))
    await orch._process(1, Turn(text="second"))
    assert events == ["start:off", "start:jail", "verify", "run:jail", "run:jail"]
    assert seen[0]["HTTPS_PROXY"] == "http://127.0.0.1:8"
    assert orchestrator_mod.commands.ENDPOINT_ENV in seen[0]


async def test_a_jail_that_fails_its_check_refuses_the_turn(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    frontend, orch, seen, _ = await _daemon(
        monkeypatch, tmp_path, events, verify_fails=True
    )
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    await orch._process(1, Turn(text="hi"))
    assert seen == []
    assert "did not run" in frontend.sent[-1][1].body
    assert frontend.complete_notifications == [1]


async def test_a_broken_mode_refuses_the_turn_instead_of_running_bare(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    frontend, orch, seen, _ = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text("sandbox:\n  mode: jial\n")
    await orch._process(1, Turn(text="hi"))
    assert seen == []
    assert "did not run" in frontend.sent[-1][1].body


async def test_an_env_start_then_a_jail_turn_verifies_before_spawning(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    events: list[str] = []
    _frontend, orch, _seen, _ = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    await orch._process(1, Turn(text="hi"))
    assert events == ["start:env", "verify", "run:jail"]


async def test_a_turn_under_egress_off_starts_no_proxy(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text("sandbox:\n  mode: env\n  egress: gated\n")
    events: list[str] = []
    _frontend, orch, seen, egress_manager = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text('sandbox:\n  mode: env\n  egress: "off"\n')
    await orch._process(1, Turn(text="hi"))
    egress_manager.env_for.assert_not_called()
    assert "HTTPS_PROXY" not in seen[0]


async def test_switching_egress_to_open_replaces_the_session_proxy(
    operator_settings, monkeypatch
):
    """The question is fixed per proxy, so a gated->open edit must replace it."""
    operator_settings.write_text("sandbox:\n  mode: env\n  egress: gated\n")
    manager = orchestrator_mod.SessionEgress(StubFrontend())
    try:
        await manager.env_for(1, "sess")
        first = manager._proxies[1][1]
        assert first._ask is True
        await manager.env_for(1, "sess")
        assert manager._proxies[1][1] is first
        operator_settings.write_text("sandbox:\n  mode: env\n  egress: open\n")
        await manager.env_for(1, "sess")
        assert manager._proxies[1][1] is not first
        assert manager._proxies[1][1]._ask is False
    finally:
        await manager.close_all()


async def test_a_login_only_broker_is_replaced_by_the_full_set(
    operator_settings, monkeypatch
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_services(monkeypatch, events)
    login_only = MagicMock()
    login_only.stop = AsyncMock()
    built: list[object] = []
    services = SandboxServices(
        StubFrontend(), GlobalApprovalBudget(), {}, on_built=built.append
    )
    services._install(ServiceSet(login_only, None, sandbox_ops.services_fingerprint()))
    operator_settings.write_text("sandbox:\n  mode: env\n")
    token = sandbox.pin_turn()
    try:
        await services.ensure(None)
    finally:
        sandbox.reset_turn(token)
    login_only.stop.assert_awaited_once()
    assert services.broker is not login_only
    assert built == [services]
    await services.stop()


async def test_the_daemon_stop_revokes_every_service(operator_settings, monkeypatch):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    services._install(
        ServiceSet(MagicMock(stop=AsyncMock()), MagicMock(stop=AsyncMock()), "")
    )
    services.egress = MagicMock(close_all=AsyncMock())
    await services.stop()
    services.broker.stop.assert_awaited_once()
    services.egress.close_all.assert_awaited_once()
    services.commands.stop.assert_awaited_once()


async def test_the_canary_runs_under_a_pinned_mode_with_its_services(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _frontend, orch, _seen, _ = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text("sandbox:\n  mode: env\n")

    async def canary_agent_turn():
        events.append(f"canary:{sandbox.mode()}")
        return "ok"

    monkeypatch.setattr(orch, "_canary_agent_turn", canary_agent_turn)
    assert await orch._canary_turn() == "ok"
    assert events == ["start:off", "start:env", "canary:env"]


async def test_two_turns_racing_build_the_services_once(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_services(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start(None)
    operator_settings.write_text("sandbox:\n  mode: env\n")

    async def one_turn():
        token = sandbox.pin_turn()
        try:
            await services.ensure(None)
        finally:
            sandbox.reset_turn(token)

    await asyncio.gather(one_turn(), one_turn())
    assert events == ["start:off", "start:env"]


async def test_an_off_turn_builds_nothing(operator_settings, monkeypatch):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_services(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    token = sandbox.pin_turn()
    try:
        await services.ensure(None)
    finally:
        sandbox.reset_turn(token)
    assert events == []
    assert services.commands is None


async def test_a_refused_background_turn_posts_nothing(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    frontend, orch, seen, _ = await _daemon(monkeypatch, tmp_path, events)
    operator_settings.write_text("sandbox:\n  mode: jial\n")
    await orch._process(1, Turn(text="hi", background=True))
    assert seen == []
    assert frontend.sent == []

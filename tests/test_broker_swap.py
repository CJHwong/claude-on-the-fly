"""commands, accounts, the codex login route and policy shims are live.

All four are baked into the brokers when they start. An edit makes the next
turn build a fresh set from the file; turns already running keep the old set,
which stops when the last of them ends.
"""

from __future__ import annotations

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock

import pytest

from claude_on_the_fly import commands, sandbox, sandbox_ops, settings
from claude_on_the_fly import orchestrator as orchestrator_mod
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.orchestrator import GlobalApprovalBudget, SandboxServices
from tests.test_orchestrator import StubFrontend

TOOL_A = "commands:\n  tools:\n    - name: echo\n      allow: [[]]\n"
TOOL_B = "commands:\n  tools:\n    - name: printf\n      allow: [[]]\n"


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    for name in ("COTF_SANDBOX", "COTF_SANDBOX_EGRESS", commands.ENDPOINT_ENV):
        monkeypatch.delenv(name, raising=False)


def _service_mock(name: str, events: list[str]) -> MagicMock:
    service = MagicMock(name=name)

    async def stop():
        events.append(f"stop:{name}")

    service.stop = stop
    return service


def _fake_chat_build(monkeypatch, events: list[str], *, fail_on: int | None = None):
    count = {"n": 0}

    async def start_sandbox(_frontend, _budget=None):
        await asyncio.sleep(0)
        count["n"] += 1
        n = count["n"]
        events.append(f"build:{n}")
        if not sandbox.enabled():
            return None, None, None
        sandbox_routes_urls = orchestrator_mod.sandbox_routes.turn()
        if sandbox_routes_urls is not None:
            sandbox_routes_urls.urls["ANTHROPIC_BASE_URL"] = f"http://127.0.0.1:{n}"
        if n == fail_on:
            raise OSError("address in use")
        egress = MagicMock(name=f"egress{n}", close_all=AsyncMock())
        return (
            _service_mock(f"broker{n}", events),
            egress,
            _service_mock(f"commands{n}", events),
        )

    monkeypatch.setattr(orchestrator_mod, "_start_sandbox", start_sandbox)
    monkeypatch.setattr(orchestrator_mod.sandbox, "verify_boundary", AsyncMock())


async def _acquire(services: SandboxServices):
    token = sandbox.pin_turn()
    try:
        return await services.acquire("env")
    finally:
        sandbox.reset_turn(token)


async def test_a_commands_edit_gives_the_next_turn_a_new_set(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")
    running = await _acquire(services)
    first = services.commands

    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_B)
    later = await _acquire(services)
    assert services.commands is not first
    assert later.commands is services.commands
    # The running turn still holds the old set, so nothing has stopped.
    assert "stop:commands1" not in events

    await services.release(running)
    assert events[-2:] == ["stop:commands1", "stop:broker1"]
    await services.release(later)
    await services.stop()


async def test_an_unchanged_file_reuses_the_set(operator_settings, monkeypatch):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")
    for _ in range(3):
        await services.release(await _acquire(services))
    assert events == ["build:1"]
    await services.stop()


async def test_the_egress_sessions_survive_a_swap(operator_settings, monkeypatch):
    """Per-chat proxies and their grants do not depend on these settings."""
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")
    egress = services.egress
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_B)
    await services.release(await _acquire(services))
    assert services.egress is egress
    await services.stop()


async def test_a_failed_rebuild_keeps_the_old_set_and_its_routes(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events, fail_on=2)
    urls: dict[str, str] = {}
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), urls)
    await services.start("env")
    first = services.commands
    assert urls == {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}

    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_B)
    with pytest.raises(sandbox.SandboxUnavailable):
        await _acquire(services)
    assert services.commands is first
    assert urls == {"ANTHROPIC_BASE_URL": "http://127.0.0.1:1"}
    assert "stop:commands1" not in events
    await services.stop()


async def test_a_failed_rebuild_restores_the_published_environment(
    operator_settings, monkeypatch
):
    """Without routing blocks the endpoints live in the daemon's environment."""
    monkeypatch.setenv(commands.ENDPOINT_ENV, "http://127.0.0.1:1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:1")
    with sandbox_ops.restore_published_on_failure({}):
        pass
    with pytest.raises(OSError), sandbox_ops.restore_published_on_failure({}):
        os.environ[commands.ENDPOINT_ENV] = "http://127.0.0.1:2"
        os.environ["ANTHROPIC_BASE_URL"] = "http://127.0.0.1:2"
        os.environ["OPENAI_BASE_URL"] = "http://127.0.0.1:2"
        raise OSError("address in use")
    assert os.environ[commands.ENDPOINT_ENV] == "http://127.0.0.1:1"
    assert os.environ["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:1"
    assert "OPENAI_BASE_URL" not in os.environ


async def test_a_codex_login_edit_under_off_rebuilds(operator_settings, monkeypatch):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start(None)
    operator_settings.write_text(
        'sandbox:\n  mode: "off"\nagent:\n  codex:\n    chatgpt_via_broker: true\n'
    )
    token = sandbox.pin_turn()
    try:
        held = await services.acquire(None)
    finally:
        sandbox.reset_turn(token)
    assert events == ["build:1", "build:2"]
    await services.release(held)
    await services.stop()


async def test_the_daemon_stop_also_stops_a_set_still_in_use(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")
    await _acquire(services)  # never released: the daemon is stopping
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_B)
    await _acquire(services)
    await services.stop()
    assert {"stop:commands1", "stop:broker1", "stop:commands2", "stop:broker2"} <= set(
        events
    )


def test_the_fingerprint_follows_each_of_the_four_settings(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    seen = {sandbox_ops.services_fingerprint()}
    for text in (
        TOOL_A,
        "agent:\n  codex:\n    chatgpt_via_broker: true\n",
        "policy:\n  mode: enforce\n",
        "accounts:\n  work:\n    backend: claude\n    home: /tmp/x\n",
    ):
        operator_settings.write_text("sandbox:\n  mode: env\n" + text)
        seen.add(sandbox_ops.services_fingerprint())
    assert len(seen) == 5


def test_the_four_settings_need_no_restart(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    settings.check_operator_settings()
    operator_settings.write_text(
        "sandbox:\n  mode: env\n" + TOOL_A + "policy:\n  mode: enforce\n"
        "agent:\n  codex:\n    chatgpt_via_broker: true\n"
    )
    changed = settings.check_reload()
    for name in (
        "commands",
        "accounts",
        "agent.codex.chatgpt_via_broker",
        "policy.mode",
    ):
        assert name not in changed
        assert name not in settings.RESTART_REQUIRED


# --- jobs and cron shells ------------------------------------------------------


def _fake_job_build(monkeypatch, events: list[str], *, fail_on: int | None = None):
    count = {"n": 0}

    async def start(self):
        count["n"] += 1
        n = count["n"]
        events.append(f"build:{n}")
        self._commands = _service_mock(f"commands{n}", events)
        self._commands.agent_env = lambda _ws: {commands.TOKEN_ENV: f"t{n}"}
        os.environ[commands.ENDPOINT_ENV] = f"http://127.0.0.1:{n}"
        if n == fail_on:
            raise OSError("address in use")

    monkeypatch.setattr(JobBrokers, "_start", start)
    monkeypatch.setattr(sandbox, "verify_boundary", AsyncMock())


async def _job_env(brokers: JobBrokers, tmp_path):
    token = sandbox.pin_turn()
    try:
        await brokers.ensure()
        scope = brokers.for_job(tmp_path, "k")
        env = await scope.__aenter__()
        return scope, env
    finally:
        sandbox.reset_turn(token)


async def test_a_job_edit_swaps_after_the_running_job_ends(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_A)
    events: list[str] = []
    _fake_job_build(monkeypatch, events)
    brokers = JobBrokers()
    token = sandbox.pin_turn()
    try:
        await brokers.start()
        scope, env = await _job_env(brokers, tmp_path)
        assert env[commands.TOKEN_ENV] == "t1"
        operator_settings.write_text(
            'sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_B
        )
        later, later_env = await _job_env(brokers, tmp_path)
        assert later_env[commands.TOKEN_ENV] == "t2"
        assert "stop:commands1" not in events
        await scope.__aexit__(None, None, None)
        assert "stop:commands1" in events
        await later.__aexit__(None, None, None)
        assert "stop:commands2" not in events
    finally:
        sandbox.reset_turn(token)
    await brokers.stop()


async def test_a_failed_job_rebuild_keeps_the_old_set(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_A)
    events: list[str] = []
    _fake_job_build(monkeypatch, events, fail_on=2)
    brokers = JobBrokers()
    token = sandbox.pin_turn()
    try:
        await brokers.start()
        first = brokers.command_broker
        operator_settings.write_text(
            'sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_B
        )
        with pytest.raises(sandbox.SandboxUnavailable):
            await brokers.ensure()
        assert brokers.command_broker is first
        assert os.environ[commands.ENDPOINT_ENV] == "http://127.0.0.1:1"
        assert "stop:commands1" not in events
    finally:
        sandbox.reset_turn(token)
    await brokers.stop()


# --- approvals follow the new brokerd -------------------------------------------


async def test_an_existing_approval_service_moves_to_the_new_brokerd(
    operator_settings, monkeypatch
):
    operator_settings.write_text("permissions:\n  mode: ask\n")
    manager = orchestrator_mod.SessionPermissions(
        StubFrontend(), "slack", brokerd_client="old"
    )
    try:
        await manager.env_for(1, "sess", orchestrator_mod.Path("/tmp/ws"))
        manager.brokerd_client = "new"
        manager.begin_turn(1, "sess")
        assert manager._services[1][1].brokerd_client == "new"
    finally:
        await manager.close_all()


def test_a_nested_setting_reads_its_own_leaf(operator_settings):
    operator_settings.write_text("agent:\n  codex:\n    chatgpt_via_broker: true\n")
    assert settings.value("agent.codex.chatgpt_via_broker") is True
    operator_settings.write_text("agent:\n  codex:\n    model: x\n")
    assert settings.value("agent.codex.chatgpt_via_broker", "unset") == "unset"


async def test_a_bad_policy_mode_refuses_the_turn_instead_of_crashing(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")

    async def bad_build(_frontend, _budget=None):
        from claude_on_the_fly import policy

        policy.policy_mode()

    monkeypatch.setattr(orchestrator_mod, "_start_sandbox", bad_build)
    operator_settings.write_text(
        "sandbox:\n  mode: env\n" + TOOL_A + "policy:\n  mode: enforc\n"
    )
    with pytest.raises(sandbox.SandboxUnavailable):
        await _acquire(services)
    await services.stop()


async def test_a_replaced_set_that_fails_to_stop_does_not_break_the_turn(
    operator_settings, monkeypatch, caplog
):
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_A)
    events: list[str] = []
    _fake_chat_build(monkeypatch, events)
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.start("env")
    running = await _acquire(services)

    async def broken_stop():
        raise OSError("socket gone")

    running.commands.stop = broken_stop
    operator_settings.write_text("sandbox:\n  mode: env\n" + TOOL_B)
    await services.release(await _acquire(services))
    await services.release(running)
    assert "could not stop a replaced broker set" in caplog.text
    await services.stop()


async def test_a_job_set_that_fails_to_stop_does_not_break_the_job(
    operator_settings, monkeypatch, tmp_path, caplog
):
    operator_settings.write_text('sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_A)
    events: list[str] = []
    _fake_job_build(monkeypatch, events)
    brokers = JobBrokers()
    token = sandbox.pin_turn()
    try:
        await brokers.start()
        scope, _env = await _job_env(brokers, tmp_path)

        async def broken_stop():
            raise OSError("socket gone")

        brokers.command_broker.stop = broken_stop
        operator_settings.write_text(
            'sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_B
        )
        await brokers.ensure()
        await scope.__aexit__(None, None, None)
    finally:
        sandbox.reset_turn(token)
    assert "could not stop a replaced broker set" in caplog.text
    await brokers.stop()


def test_the_fingerprint_does_not_raise_on_a_broken_accounts_edit(operator_settings):
    """The build reads accounts and refuses the turn; the fingerprint must not.

    A wholly malformed file never gets here: `sandbox.pin_turn` refuses first.
    """
    operator_settings.write_text("accounts: wrong-type")
    assert sandbox_ops.services_fingerprint()


async def test_releasing_no_set_is_a_no_op(operator_settings):
    services = SandboxServices(StubFrontend(), GlobalApprovalBudget(), {})
    await services.release(None)
    await services.stop()


async def test_the_worker_stop_also_stops_a_job_set_still_in_use(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text('sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_A)
    events: list[str] = []
    _fake_job_build(monkeypatch, events)
    brokers = JobBrokers()
    token = sandbox.pin_turn()
    try:
        await brokers.start()
        await _job_env(brokers, tmp_path)  # never exits: the worker is stopping
        operator_settings.write_text(
            'sandbox:\n  mode: env\n  egress: "off"\n' + TOOL_B
        )
        await brokers.ensure()
    finally:
        sandbox.reset_turn(token)
    await brokers.stop()
    assert {"stop:commands1", "stop:commands2"} <= set(events)


def test_an_unreadable_settings_file_refuses_the_turn(operator_settings):
    """Every caller of pin_turn refuses on SandboxModeError; a malformed file
    must land there too, not escape as a SettingsError."""
    operator_settings.write_text("sandbox: [")
    with pytest.raises(sandbox.SandboxModeError, match="cannot read"):
        sandbox.pin_turn()

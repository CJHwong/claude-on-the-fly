"""The jobs worker follows a sandbox.mode edit without a restart.

A job's pinned mode decides what it needs. The worker builds the brokers on
the first job that needs them, verifies a jail before the first jail job, and
refuses a job whose sandbox cannot be set up rather than running it bare.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly import sandbox
from claude_on_the_fly.agent import Response
from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import Job


@pytest.fixture(autouse=True)
def _no_env_override(monkeypatch):
    for name in ("COTF_SANDBOX", "COTF_SANDBOX_EGRESS"):
        monkeypatch.delenv(name, raising=False)


def _fake_build(monkeypatch, events: list[str], *, verify_fails: bool = False):
    async def start(self):
        if not sandbox.enabled():
            events.append("start:off")
            return
        events.append(f"start:{sandbox.mode()}")
        self._commands = MagicMock(stop=AsyncMock())
        self._commands.agent_env = lambda _workspace: {
            "COTF_CMD_ENDPOINT": "http://127.0.0.1:9",
            "COTF_CMD_TOKEN": "t",
        }

    async def verify_boundary(workspace=None):
        events.append("verify")
        if verify_fails:
            raise RuntimeError("jail could not hold its egress deny")

    monkeypatch.setattr(JobBrokers, "_start", start)
    monkeypatch.setattr(sandbox, "verify_boundary", verify_boundary)


async def _ensure_pinned(brokers: JobBrokers) -> None:
    token = sandbox.pin_turn()
    try:
        await brokers.ensure()
    finally:
        sandbox.reset_turn(token)


async def test_a_jail_job_after_an_off_start_builds_and_verifies_once(
    operator_settings, monkeypatch
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers()
    await brokers.start()
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    await _ensure_pinned(brokers)
    await _ensure_pinned(brokers)
    assert events == ["start:off", "start:jail", "verify"]
    await brokers.stop()


async def test_an_env_start_verifies_before_the_first_jail_job(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers()
    await brokers.start()
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    await _ensure_pinned(brokers)
    assert events == ["start:env", "verify"]
    await brokers.stop()


async def test_a_worker_verified_at_start_does_not_verify_again(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers(jail_verified=True)
    await brokers.start()
    await _ensure_pinned(brokers)
    assert events == ["start:jail"]
    await brokers.stop()


async def test_a_jail_that_fails_its_check_raises(operator_settings, monkeypatch):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_build(monkeypatch, events, verify_fails=True)
    brokers = JobBrokers()
    await brokers.start()
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    with pytest.raises(sandbox.SandboxUnavailable):
        await _ensure_pinned(brokers)
    await brokers.stop()


async def test_a_login_only_broker_is_replaced_by_the_full_set(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers()
    login_only = MagicMock(stop=AsyncMock())
    brokers._credentials = login_only
    await _ensure_pinned(brokers)
    login_only.stop.assert_awaited_once()
    assert brokers._credentials is None
    await brokers.stop()


async def test_a_failed_build_keeps_the_login_only_broker(
    operator_settings, monkeypatch
):
    operator_settings.write_text("sandbox:\n  mode: env\n")

    async def start(self):
        raise OSError("address in use")

    monkeypatch.setattr(JobBrokers, "_start", start)
    brokers = JobBrokers()
    login_only = MagicMock(stop=AsyncMock())
    brokers._credentials = login_only
    with pytest.raises(sandbox.SandboxUnavailable):
        await _ensure_pinned(brokers)
    login_only.stop.assert_not_awaited()
    assert brokers._credentials is login_only


async def test_an_off_job_gets_no_broker_env_after_the_set_exists(
    operator_settings, monkeypatch, tmp_path
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers()
    await brokers.start()
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    token = sandbox.pin_turn()
    try:
        async with brokers.for_job(tmp_path, "k") as env:
            assert env == {}
    finally:
        sandbox.reset_turn(token)
    await brokers.stop()


def _job() -> Job:
    return Job(id="j1", platform="jobs", prompt="hi", origin={"kind": "cron"})


async def _run(runner: OrchestratorAgentRunner, run_mock: AsyncMock):
    with (
        patch("claude_on_the_fly.jobs.agent_runner.agent.run", run_mock),
        patch("claude_on_the_fly.jobs.agent_runner.agent.ensure_persona"),
        patch(
            "claude_on_the_fly.jobs.agent_runner.current_backend_key",
            return_value="claude:native:sonnet",
        ),
    ):
        return await runner.run(_job())


async def test_a_job_whose_sandbox_fails_is_refused(
    operator_settings, monkeypatch, tmp_path: Path
):
    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_build(monkeypatch, events, verify_fails=True)
    brokers = JobBrokers()
    await brokers.start()
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    run = AsyncMock(return_value=Response(body="ok"))
    result = await _run(
        OrchestratorAgentRunner(data_dir=tmp_path, brokers=brokers), run
    )
    run.assert_not_called()
    assert not result.ok
    assert "sandbox" in result.text
    await brokers.stop()


async def test_a_broken_mode_refuses_the_job(operator_settings, tmp_path: Path):
    operator_settings.write_text("sandbox:\n  mode: jial\n")
    run = AsyncMock(return_value=Response(body="ok"))
    result = await _run(OrchestratorAgentRunner(data_dir=tmp_path), run)
    run.assert_not_called()
    assert not result.ok
    assert "jial" in result.text


async def test_a_job_keeps_the_mode_it_started_with(
    operator_settings, monkeypatch, tmp_path: Path
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    events: list[str] = []
    _fake_build(monkeypatch, events)
    brokers = JobBrokers()
    await brokers.start()
    modes: list[str] = []

    async def run(**_kwargs):
        operator_settings.write_text('sandbox:\n  mode: "off"\n')
        modes.append(sandbox.mode())
        return Response(body="ok")

    await _run(
        OrchestratorAgentRunner(data_dir=tmp_path, brokers=brokers),
        AsyncMock(side_effect=run),
    )
    assert modes == ["env"]
    await brokers.stop()


# --- Cron shell commands: a scheduler rule added after start applies ----------


async def test_a_scheduler_rule_added_after_start_jails_the_next_shell(
    operator_settings, monkeypatch, tmp_path: Path
):
    from claude_on_the_fly import cron
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore

    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_build(monkeypatch, events)
    monkeypatch.setattr(cron, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cron, "log_path", lambda n: tmp_path / (n + ".log"))
    monkeypatch.setattr(
        sandbox,
        "wrap",
        lambda argv, _ws: events.append(f"wrap:{sandbox.mode()}") or argv,
    )
    daemon = cron.CronDaemon(
        tmp_path / "cron.yaml",
        FileInboxQueue(tmp_path / "jobs"),
        KeyStateStore(tmp_path / "jobs"),
    )
    async with daemon.shell_services():
        assert daemon._shell_brokers is not None
        assert daemon._shell_brokers.command_broker is None
        operator_settings.write_text(
            "sandbox:\n  mode: jail\n  scheduler:\n    jobs:\n      tracker: jail\n"
        )
        await daemon._run_side_effect(
            cron.CronEntry(name="tracker", command="true"), "when"
        )
    assert events == ["start:jail", "verify", "wrap:jail"]


async def test_a_shell_whose_sandbox_fails_does_not_run(
    operator_settings, monkeypatch, tmp_path: Path
):
    from claude_on_the_fly import cron
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore

    operator_settings.write_text('sandbox:\n  mode: "off"\n')
    events: list[str] = []
    _fake_build(monkeypatch, events, verify_fails=True)
    monkeypatch.setattr(cron, "DATA_DIR", tmp_path)
    monkeypatch.setattr(
        sandbox, "wrap", lambda argv, _ws: events.append("wrap") or argv
    )
    daemon = cron.CronDaemon(
        tmp_path / "cron.yaml",
        FileInboxQueue(tmp_path / "jobs"),
        KeyStateStore(tmp_path / "jobs"),
    )
    async with daemon.shell_services():
        operator_settings.write_text(
            "sandbox:\n  mode: jail\n  scheduler:\n    jobs:\n      tracker: jail\n"
        )
        with pytest.raises(sandbox.SandboxUnavailable):
            async with daemon._shell_process("tracker", "true", "now"):
                pytest.fail("shell started without a verified jail")
    assert "wrap" not in events


async def test_for_job_without_ensure_refuses_instead_of_running_bare(
    operator_settings, tmp_path: Path
):
    operator_settings.write_text("sandbox:\n  mode: env\n")
    brokers = JobBrokers()
    token = sandbox.pin_turn()
    try:
        with pytest.raises(sandbox.SandboxUnavailable):
            async with brokers.for_job(tmp_path, "k"):
                pytest.fail("a sandboxed job ran without its brokers")
    finally:
        sandbox.reset_turn(token)

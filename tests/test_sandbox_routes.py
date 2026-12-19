"""A mixed sandbox policy must survive concurrency, restart and queue routing."""

import asyncio
import os
import tempfile
from pathlib import Path

import pytest
import yaml

from claude_on_the_fly import agent, commands, sandbox, settings
from claude_on_the_fly import sandbox_routes as routes
from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import Job


@pytest.fixture
def policy(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump(
            {
                "sandbox": {
                    "chat": {
                        "mode": "off",
                        "slack": {"C1": "jail"},
                        "telegram": {"-100": "env"},
                    },
                    "scheduler": {
                        "mode": "env",
                        "jobs": {"tracker": "jail", "legacy": "off"},
                    },
                }
            }
        )
    )
    settings.check_operator_settings()
    return cfg


def test_policy_and_reload(policy):
    p = routes.policy()
    assert p.chat("slack", "C1") == "jail"
    assert p.chat("slack", "C12") == "off"
    assert p.chat("telegram", "-100") == "env"
    assert p.scheduled("tracker") == "jail"
    assert p.scheduled("tracker-2") == "env"
    assert p.scheduled("legacy") == "off"
    assert p.worker_mode() == "jail"
    assert p.chat_mode("telegram") == "env"
    # Live: the next turn reads the edit, and no restart is asked for.
    policy.write_text("sandbox: {}\n")
    assert routes.policy().chat("slack", "C1") is None
    assert not {"sandbox.chat", "sandbox.scheduler"} & set(settings.check_reload())


@pytest.mark.parametrize(
    "block",
    [
        {"chat": {"slak": {"C1": "jail"}}},
        {"scheduler": {"mode": "jaill"}},
        {"chat": {"slack": {"C1": True}}},
        {"chat": {"telegram": []}},
        {"scheduler": {"jobs": {"": "env"}}},
        {"scheduler": ["off"]},
    ],
)
def test_bad_rules_are_never_off_by_accident(policy, block):
    policy.write_text(yaml.safe_dump({"sandbox": block}))
    # Strict config refuses an unrecognised key at load; the rest are
    # refused by the route policy itself. Either way: never off.
    with pytest.raises((sandbox.SandboxModeError, settings.SettingsError)):
        settings.check_operator_settings()
        routes.policy()


@pytest.fixture
def short_data_dir(policy, monkeypatch):
    # A Linux relay adds a run UUID and port to the data path. The default
    # xdist tmp_path leaves too little room for that Unix socket name.
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        data = Path(short)
        (data / "config.yaml").write_bytes(policy.read_bytes())
        monkeypatch.setattr(agent, "DATA_DIR", data)
        yield data


async def test_job_origins_keep_concurrent_routes_separate(short_data_dir, monkeypatch):
    monkeypatch.setattr(
        "claude_on_the_fly.jobs.agent_runner.tmux.hosting_available", lambda: False
    )
    monkeypatch.setattr("claude_on_the_fly.broker.routes_from_keychain", lambda _: [])
    monkeypatch.setenv("ROUTING_TEST_MARKER", "host")
    monkeypatch.delenv(commands.ENDPOINT_ENV, raising=False)
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "off")
    barrier = asyncio.Barrier(4)
    seen = {}

    async def fake_run(**kw):
        await asyncio.wait_for(barrier.wait(), timeout=5)
        env = sandbox.agent_env()
        if env is None:
            env = os.environ
        seen[kw["prompt"]] = (
            sandbox.mode(),
            commands.TOKEN_ENV in env,
            env.get("ROUTING_TEST_MARKER"),
            commands.ENDPOINT_ENV in env,
        )
        return agent.Response(body="ok")

    monkeypatch.setattr(agent, "run", fake_run)
    brokers = JobBrokers(tools=(commands.ShimmedTool("echo", allow=((),)),))
    await brokers.start()
    try:
        runner = OrchestratorAgentRunner(data_dir=short_data_dir, brokers=brokers)
        jobs = [
            Job(
                "a",
                "item",
                {"kind": "cron", "entry": "tracker"},
                key="tracker/ticket-1",
                platform="cron",
            ),
            Job("b", "legacy", {"kind": "cron", "entry": "legacy"}, platform="cron"),
            Job("c", "thread", {"kind": "slack", "channel": "C1", "thread_ts": "1.0"}),
            Job("d", "dm", {"channel": "D1"}),
        ]
        responses = await asyncio.gather(*(runner.run(j) for j in jobs))
        assert all(r.ok for r in responses)
        assert seen == {
            "item": ("jail", True, None, True),
            "legacy": ("off", False, "host", False),
            "thread": ("jail", True, None, True),
            "dm": ("off", False, "host", False),
        }
        assert commands.ENDPOINT_ENV not in os.environ
    finally:
        await brokers.stop()


async def test_scheduled_commands_and_producers_use_the_definition(
    policy, monkeypatch, tmp_path
):
    from claude_on_the_fly import cron
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore

    monkeypatch.setattr(cron, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cron, "log_path", lambda n: tmp_path / (n + ".log"))
    monkeypatch.setenv("ROUTING_TEST_MARKER", "host")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "off")
    monkeypatch.setattr(sandbox, "verify_boundary", _assert_jailed)
    # Exercise the actual subprocess, substituting only the OS-specific jail.
    seen = []

    def wrap(argv, ws):
        seen.append((sandbox.mode(), ws))
        return argv

    monkeypatch.setattr(sandbox, "wrap", wrap)
    queue = FileInboxQueue(tmp_path / "jobs")
    daemon = cron.CronDaemon(
        tmp_path / "cron.yaml", queue, KeyStateStore(tmp_path / "jobs")
    )
    async with daemon.shell_services():
        await daemon._run_side_effect(
            cron.CronEntry(name="legacy", command='echo "$ROUTING_TEST_MARKER"'), "when"
        )
        await daemon._run_side_effect(
            cron.CronEntry(
                name="normal",
                command='echo "${ROUTING_TEST_MARKER-unset}:$COTF_SCHEDULED_AT"',
            ),
            "when",
        )
        await daemon._fire_producer(
            cron.CronEntry(
                name="tracker",
                command="""test -n "$COTF_CMD_TOKEN" && test -z "$ROUTING_TEST_MARKER" && printf '{"key":"item"}'""",
                prompt="summarize {{ item.key }}",
            ),
            "when",
        )
    assert "host" in (tmp_path / "legacy.log").read_text()
    assert "unset:when" in (tmp_path / "normal.log").read_text()
    assert seen == [
        (name, tmp_path / "workspaces" / "scheduler" / entry)
        for name, entry in [("env", "normal"), ("jail", "tracker")]
    ]
    job = queue.claim()
    assert (
        job
        and job.origin["entry"] == "tracker"
        and routes.policy().job(job.origin) == "jail"
    )
    assert sandbox.mode() == "off"


async def _assert_jailed():
    assert sandbox.mode() == "jail"


def test_independent_defaults_and_host_shell_compatibility(policy):
    policy.write_text("""sandbox:
  mode: jail
  chat: {mode: off}
""")
    settings.check_operator_settings()
    p = routes.policy()
    assert p.chat("slack", "C1") == "off"
    assert p.scheduled("unlisted") == "jail"
    assert p.shell("unlisted") is None
    assert p.shell_mode() is None
    policy.write_text("""sandbox:
  mode: off
  chat: {telegram: {-100: jail}}
  scheduler: {mode: env, jobs: {unlisted: off}}
""")
    settings.check_operator_settings()
    p = routes.policy()
    assert p.chat("telegram", "-100") == "jail"
    assert p.worker_mode() == "env"
    assert p.scheduled("unlisted") == p.shell("unlisted") == "off"


async def test_real_broker_urls_are_limited_to_selected_scope(
    policy, monkeypatch, tmp_path
):
    """A real broker template is re-minted per turn: the jail turn sees a
    scoped URL (never the daemon-wide template, never a mock/unscopable
    URL passed through), and an off turn nested inside it sees nothing."""
    import json

    from claude_on_the_fly import broker, codex_auth

    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "true")
    monkeypatch.setenv("COTF_CODEX_CHATGPT_VIA_BROKER", "1")
    monkeypatch.delenv(codex_auth.BASE_URL_ENV, raising=False)
    monkeypatch.setattr(sandbox, "_claude_oauth_token", lambda: "fixture")
    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "a",
                    "refresh_token": "r",
                    "account_id": "acct",
                }
            }
        )
    )
    login = codex_auth.ChatGPTLogin(auth, tmp_path / "codex-auth.lock")
    running = broker.Broker(
        [
            broker.Route(
                prefix=codex_auth.ROUTE_PREFIX,
                upstream=codex_auth.UPSTREAM,
                header="authorization",
                keychain_service="",
                base_url_env_var=codex_auth.BASE_URL_ENV,
                methods=codex_auth.ALLOWED_METHODS,
                allowed_tails=codex_auth.ALLOWED_TAILS,
                source=login,
            )
        ]
    )
    await running.start()
    try:
        template = running.base_url_env()[codex_auth.BASE_URL_ENV]
        # Unscopable mock URL: dropped, not published unscoped.
        with routes.use(
            "jail", {codex_auth.BASE_URL_ENV: "http://127.0.0.1:9124/mock"}
        ):
            assert codex_auth.published_url() is None
            assert codex_auth.BASE_URL_ENV not in sandbox.agent_env()
        with routes.use("jail", {codex_auth.BASE_URL_ENV: template}):
            published = codex_auth.published_url()
            assert published is not None
            assert published != template
            assert published.endswith(codex_auth.ROUTE_PREFIX)
            assert sandbox.agent_env()[codex_auth.BASE_URL_ENV] == published
            with routes.use("off", routes.urls()):
                assert not sandbox.scoped_sessions()
                assert codex_auth.published_url() is None
                assert not codex_auth.enabled()
                assert sandbox.agent_env() is None
            assert sandbox.scoped_sessions()
    finally:
        await running.stop()
    with routes.use("jail", shell=True):
        assert "ANTHROPIC_AUTH_TOKEN" not in sandbox.agent_env()
        assert sandbox._codex_auth_denied() is not None


async def test_no_shell_broker_means_no_sandboxed_command(policy, tmp_path):
    from claude_on_the_fly import cron
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore

    daemon = cron.CronDaemon(
        tmp_path / "cron.yaml",
        FileInboxQueue(tmp_path / "jobs"),
        KeyStateStore(tmp_path / "jobs"),
    )
    with pytest.raises(sandbox.SandboxModeError):
        async with daemon._shell_process("tracker", "echo unexpected", "now"):
            pytest.fail("shell started without its required services")
    policy.write_text("sandbox: {mode: jail}")
    settings.check_operator_settings()
    async with daemon.shell_services():
        # No scheduler rule: nothing starts until a later rule needs it.
        assert daemon._shell_brokers is not None
        assert daemon._shell_brokers.command_broker is None


def test_cron_rejects_unknown_definition_names(policy, tmp_path):
    from claude_on_the_fly import cron
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore

    config = tmp_path / "cron.yaml"
    config.write_text("entries: [{name: legacy, cron: '* * * * *', command: echo}]")
    daemon = cron.CronDaemon(
        config, FileInboxQueue(tmp_path / "jobs"), KeyStateStore(tmp_path / "jobs")
    )
    with pytest.raises(ValueError, match="tracker"):
        daemon.reload()


async def test_mixed_chat_and_compaction_keep_independent_broker_env(
    policy, monkeypatch, tmp_path
):
    from unittest.mock import AsyncMock, MagicMock

    from claude_on_the_fly import orchestrator as orch
    from tests.test_orchestrator import StubFrontend

    monkeypatch.setattr(orch, "DATA_DIR", tmp_path)
    monkeypatch.setattr(orch.tmux, "hosting_available", lambda: False)
    # Privsep: the credential lives in brokerd, provisioned via env;
    # frontend keychain mocks no longer reach the broker.
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    monkeypatch.setattr(sandbox, "verify_boundary", _assert_jailed)
    monkeypatch.setattr(sandbox, "_claude_oauth_token", lambda: None)
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    monkeypatch.delenv(commands.ENDPOINT_ENV, raising=False)
    frontend = StubFrontend()
    monkeypatch.setattr(
        frontend,
        "account_subjects",
        lambda chat_id: ("C1" if chat_id in (11, 12) else "C12", "user"),
    )
    with routes.use(routes.policy().chat_mode("slack")) as urls:
        credentials, proxy, cmd = await orch._start_sandbox(frontend)
    assert cmd is not None and credentials is not None
    assert urls == credentials.base_url_env()
    assert (
        "ANTHROPIC_BASE_URL" not in os.environ
        and commands.ENDPOINT_ENV not in os.environ
    )
    manager = MagicMock()
    manager.env_for = AsyncMock(return_value={"HTTPS_PROXY": "http://127.0.0.1:47322"})
    main = orch.Orchestrator(
        frontend, "slack", command_broker=cmd, egress_manager=manager
    )
    main._sandbox_urls = urls
    seen = {}

    async def capture(workspace, *args, **kwargs):
        env = sandbox.agent_env()
        if env is None:
            env = os.environ
        seen[workspace.name] = (
            sandbox.mode(),
            commands.TOKEN_ENV in env,
            env.get("ANTHROPIC_BASE_URL"),
        )
        return agent.Response(body="fixture")

    async def compact(chat_id, workspace, *a, **kw):
        return await capture(workspace)

    monkeypatch.setattr(agent, "run", capture)
    monkeypatch.setattr(main, "_run_compaction", compact)
    try:
        await asyncio.gather(
            main._process(11, orch.Turn("one")),
            main._process(12, orch.Turn("", compact=True)),
            main._process(13, orch.Turn("other")),
        )
        # Per-turn revocable tokens: each turn gets its own scoped URL for
        # the same route, never the daemon template.
        for chat in ("11", "12"):
            mode, present, url = seen[chat]
            assert (mode, present) == ("jail", True)
            assert url.endswith("/anthropic") and url != urls["ANTHROPIC_BASE_URL"]
        assert seen["11"][2] != seen["12"][2]
        assert seen["13"] == ("off", False, None)
        assert manager.env_for.await_count == 2
        assert not cmd._session_workspaces
    finally:
        if proxy:
            await proxy.close_all()
        await cmd.stop()
        await credentials.stop()

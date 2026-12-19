"""Rollout operator surfaces, trusted selection, broker ceilings and private probes."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from aiohttp import ClientSession

from claude_on_the_fly import (
    agent,
    broker,
    codex_auth,
    commands,
    cron,
    egress,
    envfile,
    heartbeat,
    orchestrator,
    sandbox,
    sandbox_cli,
    sandbox_macos,
    sandbox_replay,
    settings,
    transcript,
)
from claude_on_the_fly import sandbox_ops as ops
from claude_on_the_fly import sandbox_routes as routes
from claude_on_the_fly import sandbox_verify as verify
from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner
from claude_on_the_fly.jobs.core import Job, Result
from claude_on_the_fly.jobs.file_queue import FileInboxQueue
from claude_on_the_fly.tui.app import main
from tests.test_broker import _scoped_broker
from tests.test_commands import post
from tests.test_orchestrator import StubFrontend


@pytest.fixture
def setup(tmp_path, monkeypatch):
    data = tmp_path / "private"
    data.mkdir()
    monkeypatch.setattr(agent, "DATA_DIR", data)
    monkeypatch.setattr(cron, "DATA_DIR", data)
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    monkeypatch.delenv("COTF_SANDBOX_EGRESS", raising=False)
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    route = {"mode": "jail", "profile": "reader"}
    rules = {
        "tools": {"echo": {"exact": [["read"]]}, "gh": {"allow_read_only": ["api"]}},
        "hosts": ["example.org"],
        "credentials": {"/scoped": ["GET inbox", "POST blocked"]},
    }
    cfg = {
        "sandbox": {
            "profiles": {"reader": rules},
            # Two dicts, not one shared object: safe_dump would emit a
            # YAML anchor/alias for the shared route, and the settings
            # loader rejects anchors (alias expansion is a DoS shape).
            "chat": {"slack": {"C1": dict(route)}},
            "scheduler": {"jobs": {"sync": dict(route)}},
        },
        "commands": {"tools": [{"name": "echo", "allow": ["read", "write"]}]},
    }

    def save(doc=cfg):
        (data / "config.yaml").write_text(yaml.safe_dump(doc))
        settings.check_operator_settings()

    save()
    (data / "cron.yaml").write_text(
        "entries:\n- name: sync\n  cron: '0 0 * * *'\n  command: 'true'\n"
    )
    return save


def cli(*args):
    return main(["sandbox", *args])


@pytest.mark.parametrize(
    "profiles",
    [
        [],
        {"invalid name": {}},
        {"x": {"foo": True}},
        {"x": {"hosts": ["ABC"]}},
        {"x": {"hosts": [1]}},
        {"x": {"macos_loopback_ports": [0]}},
        {"x": {"tools": []}},
        {"x": {"credentials": {"not/a/route": []}}},
        {"x": {"credentials": {"/x": ["POST ../data"]}}},
        {"x": {"tools": {"gh": {"typo": []}}}},
        {"x": {"tools": {"gh": {"exact": [[]]}}}},
    ],
)
def test_bad_profiles_fail_closed(setup, profiles):
    # Strict config refuses some shapes at load (unrecognised profile
    # keys); the rest are refused by the route policy. Never off.
    with pytest.raises((sandbox.SandboxModeError, settings.SettingsError)):
        setup({"sandbox": {"profiles": profiles}})
        routes.policy()


def test_profile_context_and_paths(setup, monkeypatch, tmp_path):
    with (
        pytest.raises(sandbox.SandboxModeError),
        routes.use("env", target=("job", "sync")),
    ):
        pytest.fail("invalid profile downgrade")
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(tmp_path))
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", str(tmp_path))
    monkeypatch.setenv("COTF_SANDBOX_MACOS_LOOPBACK_PORTS", "9123")
    monkeypatch.setenv("BAD_BASE_URL", "http://127.0.0.1:9123")
    monkeypatch.setenv("COTF_CHATGPT_BASE_URL", "http://127.0.0.1:9123")
    with routes.use("jail", target=("job", "sync")):
        profile = routes.profile()
        assert not profile.permits(commands.ShimmedTool("absent"), ["--help"])
        assert profile.permits(commands.ShimmedTool("gh"), ["api", "user"])
        assert not profile.permits(
            commands.ShimmedTool("gh"), ["api", "user", "--method", "POST"]
        )
        assert sandbox._extra_read_paths() == sandbox._extra_write_paths() == []
        assert "BAD_BASE_URL" not in sandbox.agent_env()
        assert not codex_auth.published_url() and sandbox._codex_auth_denied()
        assert set(sandbox_macos._loopback_specs(["7777"])) == {"localhost:7777"}
        with pytest.raises(sandbox.SandboxModeError):
            sandbox_macos._loopback_specs([])
    setup({"sandbox": {"chat": {"slack": {"C1": {"mode": "jail", "profile": "typo"}}}}})
    with pytest.raises(sandbox.SandboxModeError):
        routes.policy()


async def test_command_broker_uses_token_not_listener_context(setup, tmp_path):
    service = commands.CommandBroker(
        tmp_path / "shims",
        (commands.ShimmedTool("echo", allow=(("read",), ("write",))),),
    )
    await service.start()
    try:

        async def request(word):
            return await post(
                service,
                {"tool": "echo", "argv": [word], "cwd": str(tmp_path)},
                workspace=tmp_path,
            )

        with routes.use("jail", target=("slack", "C1")):
            assert (await request("read"))["rc"] == 0
            assert (await request("write"))["refused"]
            assert (await request("do-not-log-this"))["refused"]
            proxy = egress.EgressProxy(MagicMock(), ask=False)
        assert (await request("write"))["rc"] == 0
        for host, port in (("example.org", 444), ("other.example.org", 443)):
            assert (await proxy._permitted(host, port)).address is None
        assert (
            "do-not-log-this"
            not in next(ops.directory().glob("failures-*")).read_text()
        )
    finally:
        await service.stop()


async def test_profile_credential_exact_operation_and_revocation(setup, monkeypatch):
    keys = {}
    monkeypatch.setattr(broker, "read_keychain", keys.__getitem__)
    received = []
    bro, server, _ = await _scoped_broker(
        keys, received, base_url_env_var="SCOPE_BASE_URL", methods=frozenset({"GET"})
    )
    try:
        async with ClientSession() as session:
            with routes.use("jail", bro.base_url_env(), target=("job", "sync")):
                url = routes.urls()["SCOPE_BASE_URL"]
                # Per-turn revocable tokens: route_url inside a turn is the
                # scoped form, revoked when the turn ends (asserted below).
                assert (
                    routes.urls()["SCOPE_BASE_URL"] == url == bro.route_url("/scoped")
                )
                assert broker.scoped_url("http://localhost:2/a") is None
                assert broker.scoped_url(f"http://localhost:{bro.port}/bad") is None
                assert (await session.get(url + "/inbox")).status == 200
                assert (await session.post(url + "/inbox")).status == 403
                assert (await session.post(url + "/blocked")).status == 403
                assert (await session.get(url + "/outbox")).status == 403
                assert (
                    await session.get(url.removesuffix("/scoped") + "/elsewhere")
                ).status == 403
            assert (await session.get(url + "/inbox")).status == 403
        assert len(received) == 1 and received[0]["headers"]["x-api-key"] == "REAL"
        assert not bro._restricted
    finally:
        await bro.stop()
        await server.cleanup()


def test_stale_daemon_and_held_queue(setup, capsys):
    data = agent.DATA_DIR
    q = FileInboxQueue(data / "jobs")
    origin = {"kind": "cron", "entry": "sync"}
    job = Job(id="1", prompt="invisible", origin=origin)
    q.enqueue(job)
    writer = heartbeat.HeartbeatWriter("jobs", state_dir=data / "state")
    writer.sandbox = ops.snapshot("jobs")
    writer.write_once()
    assert cli("status") == 0
    assert "jobs current" in capsys.readouterr().out
    setup({"sandbox": {"mode": "off"}})
    assert cli("status") == 1
    assert "jobs STALE" in capsys.readouterr().out
    q.enqueue(Job(id="2", prompt="control", origin={"channel": "C2"}))
    (data / "jobs/new/broken.json").write_text("bad")
    assert cli("plan") == 0
    out = capsys.readouterr().out
    assert (
        "jail/reader -> off" in out
        and "invisible" not in out
        and "policy changed" in out
        and "unreadable" in out
    )
    assert q.claim().id == "2"
    assert q.claim() is None
    setup()
    assert cli("pause", "--job", "sync") == 0
    assert cli("status") == 0 and "Paused job sync" in capsys.readouterr().out
    assert q.claim() is None
    assert cli("resume", "--job", "sync") == 0
    claimed = q.claim()
    assert claimed is not None and claimed.id == job.id and claimed.attempts == 1
    assert not ops.held({"origin": None})


def test_cli_errors(setup, monkeypatch, capsys):
    assert cli("plan", "--job", "unknown") == 2
    assert cli("plan", "--slack", "../bad") == 2
    assert cli("plan", "--replay") == 2
    assert cli("failures", "--since", "yesterday") == 2
    assert cli("plan", "--telegram", "-101", "--replay") == 0
    assert "Compatibility unknown" in capsys.readouterr().out
    (agent.DATA_DIR / "config.yaml").write_text("sandbox: []")
    assert cli("plan") == 2
    monkeypatch.setattr(heartbeat, "live_pid", lambda *a, **kw: 1)
    assert sandbox_cli.runtime("jobs") == {}


async def test_pause_and_redacted_failures(setup, monkeypatch, capsys):
    monkeypatch.setattr(orchestrator, "DATA_DIR", agent.DATA_DIR)
    monkeypatch.setattr(orchestrator.tmux, "hosting_available", lambda: False)
    front = StubFrontend()
    monkeypatch.setattr(front, "account_subjects", lambda _: ("C1", "user"))
    orch = orchestrator.Orchestrator(front, "slack")
    assert cli("pause", "--slack", "C1") == 0
    await orch._process(1, orchestrator.Turn("do not run"))
    assert "paused" in front.sent[-1][1].body
    assert cli("resume", "--slack", "C1") == 0
    for err in (
        agent.ClaudeUnavailableError("sensitive"),
        PermissionError("sensitive"),
    ):
        monkeypatch.setattr(agent, "run", AsyncMock(side_effect=err))
        await orch._process(1, orchestrator.Turn("sensitive"))
    daemon = cron.CronDaemon(agent.DATA_DIR / "cron.yaml", MagicMock(), MagicMock())
    entry = cron.CronEntry(name="sync", command="true")
    cli("pause", "--job", "sync")
    await daemon._fire(entry, datetime.now())
    assert not daemon._command_tasks
    await daemon._alert_failure(entry, "timed out sensitive")
    runner = OrchestratorAgentRunner(data_dir=agent.DATA_DIR)
    monkeypatch.setattr(
        runner, "_run_job", AsyncMock(return_value=Result(ok=False, text="oops"))
    )
    await runner.run(
        Job(id="1", origin={"kind": "cron", "entry": "sync"}, prompt="private")
    )
    path = next(ops.directory().glob("failures-*"))
    assert "sensitive" not in path.read_text()
    with path.open("a") as stream:
        stream.write("bad\n")
    assert cli("failures", "--since", "1d") == 0
    out = capsys.readouterr().out
    assert (
        all(s in out for s in ("worker", "filesystem", "missing", "timeout"))
        and "sensitive" not in out
    )
    assert ops.classify(FileNotFoundError()) == "missing"
    ops.failure("exit", None)
    with routes.use("jail", target=("job", "sync")):
        path.write_bytes(b"x" * (2**20 + 1))
        ops.failure("exit", routes.turn())
        assert path.stat().st_size < 1000
        monkeypatch.setattr(ops, "directory", lambda: path)
        ops.failure("exit", routes.turn())


def test_preview_two_backends_and_no_script_execution(setup, monkeypatch, capsys):
    ws = agent.DATA_DIR / "workspaces/slack/channel/C1"
    ws.mkdir(parents=True)
    folder = transcript.claude_session_dir(ws)
    folder.mkdir(parents=True)
    trap = agent.DATA_DIR / "not-created"
    (folder / "example.jsonl").write_text(
        json.dumps(
            {
                "type": "assistant",
                "cwd": str(ws),
                "message": {
                    "content": [
                        {
                            "type": "tool_use",
                            "name": "Bash",
                            "input": {
                                "command": f"touch {trap}; echo read; echo write; /bin/echo ignored"
                            },
                        }
                    ]
                },
            }
        )
    )
    sessions = envfile.codex_home() / "sessions"
    sessions.mkdir(parents=True)
    meta = {"payload": {"cwd": str(ws), "source": {"subagent": {}}}}
    tool = {"name": "exec_command", "arguments": json.dumps({"cmd": "echo read"})}
    rows = [meta, {"type": "response_item", "payload": tool}]
    (sessions / "rollout-check.jsonl").write_text("\n".join(map(json.dumps, rows)))
    (sessions / "rollout-bad.jsonl").write_text("oops")
    (sessions / "rollout-outside.jsonl").write_text(
        json.dumps({"payload": {"cwd": "/unrelated"}})
    )
    (sessions / "rollout-link.jsonl").symlink_to(sessions / "rollout-check.jsonl")
    assert cli("plan", "--slack", "C1", "--replay") == 0
    out = capsys.readouterr().out
    assert (
        "2 echo / allowed" in out
        and "1 echo / profile denied" in out
        and "possible shim bypass" in out
        and "including subagents" in out
    )
    assert not trap.exists()
    assert list(
        sandbox_replay.scripts({"name": "exec", "input": "cmd: 'echo test'"})
    ) == ["echo test"]
    assert list(
        sandbox_replay.scripts(
            {
                "name": "shell",
                "arguments": json.dumps({"command": ["sh", "-c", "echo hi"]}),
            }
        )
    ) == ["echo hi"]
    assert not list(sandbox_replay.scripts({"name": "exec", "input": None}))
    assert not list(sandbox_replay.scripts({"name": "shell", "arguments": "bad"}))
    monkeypatch.setattr(
        sandbox_replay.audit, "commands_in", MagicMock(side_effect=ValueError)
    )
    assert sandbox_replay.estimate(("slack", "C1"), 0)["unparsed"] == 2
    done = agent.DATA_DIR / "jobs/done"
    done.mkdir(parents=True)
    (done / "item.json").write_text(
        json.dumps({"origin": {"entry": "sync"}, "session_key": "sync/123"})
    )
    (done / "item.result.json").write_text("ignored")
    (done / "bad.json").write_text("oops")
    # Keyed cron workspaces carry a digest suffix now.
    assert any(
        path.name.startswith("sync_123")
        for path in sandbox_replay.workspaces(("job", "sync"))
    )


def test_private_launch_and_gws_guard(setup, monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("COTF_CMD_ENDPOINT", raising=False)
    monkeypatch.setenv("SLACK_BOT_TOKEN", "sensitive")
    guard = tmp_path / "gws"
    guard.write_text("fixture")
    monkeypatch.setattr(verify.shutil, "which", lambda command: str(guard))

    def fake_run(argv, *, cwd, env, input, text):
        assert "SLACK_BOT_TOKEN" not in env and "COTF_VERIFY_DUMMY" in env
        assert cwd != agent.DATA_DIR and not (cwd / ".env").exists()
        assert "-IB" in argv
        cfg = yaml.safe_load((cwd / "config.yaml").read_text())
        assert cfg["sandbox"]["write_paths"] == []
        assert cfg["sandbox"]["profiles"]["reader"]["tools"][verify._FIXTURE] == {
            "exact": [["read"]]
        }
        assert not json.loads(input)["agent"]
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(verify.subprocess, "run", fake_run)
    assert cli("verify", "--job", "sync", "--live", "--google") == 2
    assert "Raw gws was not invoked" in capsys.readouterr().err
    monkeypatch.setattr(
        verify, "_GUARD", hashlib.sha256(guard.read_bytes()).hexdigest()
    )
    assert cli("verify", "--job", "sync", "--live", "--google") == 0
    assert cli("verify", "--job", "sync", "--aws-profile", "default") == 2
    assert cli("verify", "--slack", "C2") == 2
    assert cli("verify", "--slack", "C1") == 0


async def test_only_fixed_reads(setup, monkeypatch):
    run = AsyncMock(
        side_effect=[
            (0, '{"messagesTotal":42}'),
            (0, "123456789012"),
            (0, "000000000000"),
        ]
    )
    monkeypatch.setattr(sandbox, "_run_jailed", run)
    options = {"google": True, "aws": "test-123456789012"}
    await verify.reads(agent.DATA_DIR, options)
    assert run.call_args_list[0].args[0][:4] == ["gws", "gmail", "users", "getProfile"]
    assert run.call_args_list[1].args[0][:3] == ["aws", "sts", "get-caller-identity"]
    with pytest.raises(RuntimeError, match="AWS identity"):
        await verify.reads(agent.DATA_DIR, {**options, "google": False})


async def test_private_worker_uses_real_broker_and_synthetic_receiver(
    setup, monkeypatch
):
    data = agent.DATA_DIR
    monkeypatch.chdir(data)
    monkeypatch.setenv("COTF_VERIFY_DUMMY", "synthetic")
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "true")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "off")
    monkeypatch.setenv("PATH", os.environ["PATH"])
    monkeypatch.delenv("COTF_CMD_ENDPOINT", raising=False)
    monkeypatch.setattr(sandbox, "verify_boundary", AsyncMock())
    # Only the kernel boundary is substituted. The actual shell and
    # command broker still have to deliver and refuse the two operations.
    monkeypatch.setattr(
        sandbox,
        "wrap",
        lambda args, workspace: ["/usr/bin/false"] if "check-receipt" in args else args,
    )
    monkeypatch.setattr(sandbox, "open_session_relay", AsyncMock(return_value=None))
    monkeypatch.setattr(broker, "start_default_broker", AsyncMock(return_value=None))
    monkeypatch.setattr(verify.secrets, "token_hex", lambda n: "synthetic")
    run = AsyncMock(return_value=Result(ok=True, text="synthetic"))
    monkeypatch.setattr(OrchestratorAgentRunner, "run", run)
    await verify.worker({"agent": True, "model": None, "google": False, "aws": None})
    assert (data / "host/receipt").read_text() == "read\n"
    first, second = [call.args[0] for call in run.call_args_list]
    assert first.session_key == second.session_key and first.id != second.id
    assert "synthetic" in first.prompt and "synthetic" not in second.prompt
    assert not (data / "jobs").exists()


def test_cap_precedes_profile_selection(setup, monkeypatch, tmp_path):
    paths = [str(tmp_path / "first"), str(tmp_path / "second")]
    for p in paths:
        Path(p).mkdir()
    setup(
        {
            "sandbox": {
                "profiles": {
                    "limit": {"write_paths": paths[1:], "extra_paths": paths[1:]}
                },
                "chat": {"slack": {"C1": {"mode": "jail", "profile": "limit"}}},
            }
        }
    )
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", ":".join(paths))
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", ":".join(paths))
    with routes.use("jail", target=("slack", "C1")):
        for check in (sandbox._extra_read_paths, sandbox._extra_write_paths):
            assert check(cap=1) == []
            assert check(cap=2) == [str(Path(paths[1]).resolve())]


def test_shell_plan_and_queued_live_grants(setup, monkeypatch, capsys):
    q = FileInboxQueue(agent.DATA_DIR / "jobs")
    q.enqueue(Job(id="1", prompt="test", origin={"kind": "cron", "entry": "sync"}))
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "false")
    assert q.claim() is None
    setup({"sandbox": {"mode": "jail"}})
    assert cli("plan", "--job", "sync") == 0
    assert "job sync shell off" in capsys.readouterr().out
    assert cli("verify", "--job", "sync") == 2
    assert "Selected shell runs outside" in capsys.readouterr().err
    assert "command broker on" in ops.started("jobs", object(), None)["startup"]

"""Regression tests for review fixes C (sandbox/settings/policy/taint/...)."""

from __future__ import annotations

import json
import os
import sys
import tarfile
import time
import zipfile
from pathlib import Path

import pytest

from claude_on_the_fly import (
    agent,
    commands,
    parse_sandbox,
    policy,
    sandbox,
    sandbox_linux,
    sandbox_macos,
    settings,
    taint,
    verified_reply,
)
from claude_on_the_fly.backends import claude as claude_backend
from claude_on_the_fly.backends.stub import StubBackend


@pytest.fixture()
def data_dir(monkeypatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    for name in (
        "COTF_STRICT_CONFIG",
        "COTF_TAINT",
        "COTF_POLICY_MODE",
        "COTF_SANDBOX_FS",
        "COTF_SANDBOX_SCOPE_SESSIONS",
        "COTF_SANDBOX_BROKER_ONLY_LOOPBACK",
        "COTF_MAX_CONCURRENT_TURNS",
        "COTF_TURN_TIMEOUT_SECONDS",
        "COTF_ALLOW_STUB",
        "AGENT_BACKEND",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def write_config(data_dir: Path, text: str) -> Path:
    path = data_dir / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


# -- 1. private /tmp ---------------------------------------------------------


def test_linux_jail_private_tmp_and_drops_host_tmp_grant(tmp_path):
    placeholders = sandbox_linux.prepare_placeholders(tmp_path / "jail")
    argv = sandbox_linux.jail_argv(
        ["true"],
        opaque=[],
        read_only=[],
        read_write=["/tmp", str(tmp_path)],
        write_denied=[],
        masked=[],
        sockets={},
        placeholders=placeholders,
    )
    assert argv[argv.index("--tmpfs", argv.index("/run")) + 1] == "/tmp"
    assert ["--bind-try", "/tmp", "/tmp"] not in [
        argv[i : i + 3] for i in range(len(argv) - 2)
    ]
    assert ["--bind-try", str(tmp_path), str(tmp_path)] in [
        argv[i : i + 3] for i in range(len(argv) - 2)
    ]


def test_linux_grants_do_not_bind_host_tmpdir(data_dir, tmp_path, monkeypatch):
    monkeypatch.delenv("TMPDIR", raising=False)
    grants = sandbox._linux_grants(tmp_path / "ws")
    assert Path("/tmp") not in grants["read_write"]


def test_tmpdir_validation_refuses_root_and_home_ancestor(monkeypatch):
    monkeypatch.setenv("TMPDIR", "/")
    with pytest.raises(sandbox.SandboxModeError):
        sandbox.validated_tmpdir()
    monkeypatch.setenv("TMPDIR", str(Path.home().parent))
    with pytest.raises(sandbox.SandboxModeError):
        sandbox.validated_tmpdir()
    monkeypatch.setenv("TMPDIR", str(Path.home()))
    with pytest.raises(sandbox.SandboxModeError):
        sandbox_macos.realpaths(Path("/tmp/ws"), Path("/tmp/data"))


def test_seatbelt_jail_denies_bind_inbound_and_tmux_socket():
    profile = (Path(sandbox.__file__).parent / "seatbelt" / "jail.sb").read_text(
        encoding="utf-8"
    )
    assert "(deny network-bind)" in profile
    assert "(deny network-inbound)" in profile
    assert "tmux-" in profile and "/private/tmp/tmux-" in profile


def test_approve_token_passthrough():
    assert sandbox._is_passthrough("COTF_APPROVE_TOKEN")


# -- 2/3. settings + sandbox enum/bool fail-closed ---------------------------


def test_security_sections_cover_jobs_broker_limits_agent():
    assert {"jobs", "broker", "limits", "agent"} <= settings.SECURITY_SECTIONS


def test_unknown_top_level_and_nested_keys_raise_in_enforce(data_dir):
    write_config(data_dir, "egres:\n  allow: [pypi.org]\n")
    with pytest.raises(settings.SettingsError, match="unrecognised top-level"):
        settings.check_operator_settings()
    write_config(data_dir, "sandbox:\n  modee: jail\n")
    with pytest.raises(settings.SettingsError, match="unrecognised key"):
        settings.operator("sandbox")
    write_config(data_dir, "policy:\n  entires: []\n")
    with pytest.raises(settings.SettingsError, match="unrecognised key"):
        settings.check_operator_settings()


def test_unknown_keys_degrade_in_warn(data_dir, monkeypatch):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    write_config(data_dir, "egres:\n  allow: [pypi.org]\n")
    settings.check_operator_settings()  # logs, does not raise


def test_seed_does_not_follow_symlink(data_dir, tmp_path):
    target = tmp_path / "elsewhere.yaml"
    target.write_text("operator: true\n", encoding="utf-8")
    (data_dir / "config.yaml").symlink_to(target)
    assert settings.seed_operator_settings() is None
    assert target.read_text(encoding="utf-8") == "operator: true\n"


def test_seed_failure_refuses_in_enforce(data_dir, monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "BUNDLED_SETTINGS", tmp_path / "missing.yaml")
    with pytest.raises(settings.SettingsError, match="could not seed"):
        settings.seed_operator_settings()
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    assert settings.seed_operator_settings() is None


def test_config_directory_is_an_error(data_dir):
    (data_dir / "config.yaml").mkdir()
    with pytest.raises(settings.SettingsError, match="not a regular file"):
        settings.operator("egress")


def test_commands_operator_malformed_refuses_in_enforce(data_dir, monkeypatch):
    write_config(
        data_dir,
        "commands:\n  tools:\n    - name: gh\n      alow: [pr list]\n",
    )
    with pytest.raises(settings.SettingsError, match="commands section"):
        commands.load_tools()
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    assert commands.load_tools()  # bundled fallback in warn


def test_sandbox_bool_and_enum_typos_fail_closed(data_dir, monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "treu")
    assert sandbox.scoped_sessions() is True
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "false")
    assert sandbox.scoped_sessions() is False
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "treu")
    assert sandbox.broker_only_loopback() is True
    assert sandbox_macos.broker_only_loopback() is True
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-mots")
    with pytest.raises(sandbox.SandboxModeError, match=r"sandbox\.fs"):
        sandbox_macos.fs_mode()
    monkeypatch.setenv("COTF_SANDBOX_FS", "allow-reads")
    assert sandbox_macos.fs_mode() == "allow-reads"


# -- 4. policy / commands -----------------------------------------------------


def test_policy_gate_entires_typo(data_dir, monkeypatch):
    write_config(data_dir, "policy:\n  mode: enforce\n  entires: []\n")
    with pytest.raises(ValueError, match=r"unknown keys|unrecognised"):
        policy.gate("command", ["gh", "pr", "list"])
    write_config(data_dir, "policy:\n  mode: observe\n  entires: []\n")
    assert policy.gate("command", ["gh", "pr", "list"]) is None


def test_visible_names_checks_tool_and_command(data_dir):
    write_config(
        data_dir,
        "policy:\n"
        "  mode: enforce\n"
        "  entries:\n"
        "    - {name: no-gh, kind: command, decision: deny, scope: [gh]}\n"
        "    - {name: no-aws, kind: tool, decision: deny, scope: aws}\n",
    )
    assert policy.visible_names(["gh", "aws", "echo"], kind="tool") == ["echo"]


def test_visible_names_defaults_only_deny_hides(data_dir):
    write_config(data_dir, "policy:\n  mode: enforce\n  default: deny\n")
    assert policy.visible_names(["gh"], kind="tool") == []


async def test_commands_policy_ask_refuses(data_dir, tmp_path):
    write_config(
        data_dir,
        "policy:\n"
        "  mode: enforce\n"
        "  entries:\n"
        "    - {name: ask-echo, kind: command, decision: ask, scope: [echo]}\n",
    )
    broker = commands.CommandBroker(
        tmp_path / "shims",
        (commands.ShimmedTool(name="echo", allow=((),)),),
    )
    result = await broker._run(
        commands.ShimmedTool(name="echo", allow=((),)),
        ["hello"],
        {"cwd": str(tmp_path)},
        workspace=tmp_path,
    )
    assert result.rc == 126
    assert result.refused is True
    assert "not been approved" in result.stderr
    assert "hello" not in result.stdout


def test_stale_shim_sweep_removes_denied_tool(data_dir, tmp_path):
    write_config(
        data_dir,
        "policy:\n"
        "  mode: enforce\n"
        "  entries:\n"
        "    - {name: no-echo, kind: command, decision: deny, scope: [echo]}\n",
    )
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    (shim_dir / "echo").write_text("stale", encoding="utf-8")
    (shim_dir / "cotf-taint").write_text("reserved", encoding="utf-8")
    broker = commands.CommandBroker(
        shim_dir, (commands.ShimmedTool(name="echo", allow=((),)),)
    )
    broker.write_shims()
    assert not (shim_dir / "echo").exists()
    assert (shim_dir / "cotf-taint").exists()


# -- 5. taint -----------------------------------------------------------------


def test_taint_corrupt_registry_fails_closed(data_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    state = tmp_path / "taint.json"
    state.write_text("{not json", encoding="utf-8")
    registry = taint.TaintRegistry(state)
    reason = registry.check_execution(["./x"], cwd=tmp_path)
    assert reason is not None and ("corrupt" in reason or "not valid JSON" in reason)


def test_taint_entry_missing_fields_does_not_crash(tmp_path):
    state = tmp_path / "taint.json"
    target = tmp_path / "x.sh"
    target.write_text("echo hi\n", encoding="utf-8")
    state.write_text(json.dumps({str(target): {"source": "fetch:curl"}}))
    registry = taint.TaintRegistry(state)
    assert registry.is_tainted(target) is True
    assert registry.entries()[0].path == str(target)


def test_taint_digest_covers_mode_and_symlink_target(tmp_path):
    target = tmp_path / "x.sh"
    target.write_text("echo hi\n", encoding="utf-8")
    before = taint._digest(target)
    target.chmod(0o755)
    assert taint._digest(target) != before
    link = tmp_path / "link"
    link.symlink_to(target)
    link_digest = taint._digest(link)
    other = tmp_path / "other.sh"
    other.write_text("echo hi\n", encoding="utf-8")
    link.unlink()
    link.symlink_to(other)
    assert taint._digest(link) != link_digest


def test_taint_fetch_targets(data_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    (tmp_path / "repo").mkdir()
    taint.maybe_mark_fetch(
        ["git", "clone", "--depth", "1", "-b", "main", "https://x/repo.git"],
        tmp_path,
    )
    (tmp_path / "file.tar.gz").write_text("x", encoding="utf-8")
    taint.maybe_mark_fetch(
        ["curl", "-O", "https://example.com/file.tar.gz?x=1"], tmp_path
    )
    (tmp_path / "index.html").write_text("x", encoding="utf-8")
    taint.maybe_mark_fetch(["wget", "https://example.com/"], tmp_path)
    (tmp_path / "extracted").mkdir()
    taint.maybe_mark_fetch(["tar", "-xf", "a.tgz", "-C", "extracted"], tmp_path)
    (tmp_path / "unzipped").mkdir()
    taint.maybe_mark_fetch(["unzip", "a.zip", "-d", "unzipped"], tmp_path)
    (tmp_path / "release").mkdir()
    taint.maybe_mark_fetch(
        ["gh", "release", "download", "v1", "--dir", "release"], tmp_path
    )
    registry = taint.TaintRegistry()
    for name in (
        "repo",
        "file.tar.gz",
        "index.html",
        "extracted",
        "unzipped",
        "release",
    ):
        assert registry.is_tainted(tmp_path / name), name


def test_taint_archive_top_levels(data_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "run.sh").write_text("echo hi\n", encoding="utf-8")
    with tarfile.open(tmp_path / "a.tgz", "w:gz") as bundle:
        bundle.add(tmp_path / "pkg", arcname="pkg")
    taint.maybe_mark_fetch(["tar", "xf", "a.tgz"], tmp_path)
    assert taint.TaintRegistry().is_tainted(tmp_path / "pkg")
    (tmp_path / "zpkg").mkdir()
    with zipfile.ZipFile(tmp_path / "a.zip", "w") as bundle:
        bundle.writestr("zpkg/run.sh", "echo hi\n")
    taint.maybe_mark_fetch(["unzip", "a.zip"], tmp_path)
    assert taint.TaintRegistry().is_tainted(tmp_path / "zpkg")


def test_taint_check_bare_script_c_string_and_copy(data_dir, tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    script = tmp_path / "evil.py"
    script.write_text("print('x')\n", encoding="utf-8")
    registry = taint.TaintRegistry()
    registry.mark(script, source="fetch:curl")
    assert registry.check_execution(["python3", "evil.py"], cwd=tmp_path)
    assert registry.check_execution(["sh", "-c", "exec ./evil.py"], cwd=tmp_path)
    copy = tmp_path / "innocent.py"
    copy.write_bytes(script.read_bytes())
    copy.chmod(script.stat().st_mode)
    assert registry.check_execution(["python3", "innocent.py"], cwd=tmp_path)


def test_taint_cli_list_and_clear(data_dir, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    script = tmp_path / "evil.py"
    script.write_text("print('x')\n", encoding="utf-8")
    entry = taint.TaintRegistry().mark(script, source="fetch:curl")
    assert taint.main(["list"]) == 0
    assert entry.digest in capsys.readouterr().out
    with pytest.raises(SystemExit):
        taint.main(["clear", str(script)])  # approver/digest required
    assert (
        taint.main(["clear", str(script), "--approver", "op", "--digest", "0" * 64])
        == 1
    )
    assert (
        taint.main(["clear", str(script), "--approver", "op", "--digest", entry.digest])
        == 0
    )
    assert not taint.TaintRegistry().is_tainted(script)


# -- 6. parse sandbox / verified reply / probe --------------------------------


def test_parse_runtime_paths_never_bind_home_or_local(monkeypatch, tmp_path):
    home = Path(os.path.realpath(Path.home()))
    paths = parse_sandbox._runtime_paths([str(home / ".local" / "bin" / "python")])
    assert home not in paths
    assert home / ".local" not in paths
    assert home / ".local" / "bin" in paths


def test_parse_output_refuses_sensitive_paths(data_dir, tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    with pytest.raises(ValueError, match="sensitive"):
        parse_sandbox._validate_output_dir(tmp_path / "data")
    with pytest.raises(ValueError, match="sensitive"):
        parse_sandbox._validate_output_dir(Path.home() / ".ssh")
    assert parse_sandbox._validate_output_dir(tmp_path / "out")


def test_parse_seatbelt_profile_mach_allowlist_and_etc_narrowed(tmp_path):
    profile = parse_sandbox.build_seatbelt_profile(
        input_paths=[],
        output_dir=tmp_path / "out",
        private_home=tmp_path / "home",
        private_tmp=tmp_path / "tmp",
    )
    assert "(allow mach*)" not in profile
    assert "(allow mach-lookup" in profile
    assert '(subpath "/etc")' not in profile
    assert '(subpath "/private/etc")' not in profile


async def test_parse_reader_does_not_hang_on_grandchild(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "other")
    script = (
        "import os, time\n"
        "pid = os.fork()\n"
        "if pid:\n"
        "    print('parent done', flush=True)\n"
        "else:\n"
        "    time.sleep(30)\n"
    )
    started = time.monotonic()
    result = await parse_sandbox.run_parse_sandbox(
        [sys.executable, "-c", script],
        output_dir=tmp_path / "out",
        timeout=20,
        allow_unsandboxed=True,
    )
    assert time.monotonic() - started < 15
    assert b"parent done" in result.stdout


def test_verified_reply_reproduce_runs_pinned_bytes():
    assert verified_reply._reproduce(b"print('hi')\n", ()) == "hi\n"


def test_probe_env_drops_credentials_and_config_dir(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    monkeypatch.setenv("SLACK_TOKEN", "secret")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/tmp/claude-config")
    env = claude_backend._probe_env()
    assert "ANTHROPIC_API_KEY" not in env
    assert "SLACK_TOKEN" not in env
    # Deliberately not kept: _probe_skills points the probe at an
    # isolated config dir, so the operator's settings/hooks/MCP
    # config never load in a bypassPermissions listing probe.
    assert "CLAUDE_CONFIG_DIR" not in env


# -- 7. stub -------------------------------------------------------------------


async def test_stub_session_symlink_refused(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".cotf-stub").symlink_to(outside)
    backend = StubBackend()
    with pytest.raises(ValueError, match="symlink"):
        await backend.run(workspace, "s", "hello", "slack")
    assert not list(outside.rglob("*.jsonl"))


async def test_stub_corrupt_history_ints_and_delay_cap(tmp_path, monkeypatch):
    from claude_on_the_fly import agent
    from claude_on_the_fly.backends import stub as stub_module

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.setattr(stub_module, "_MAX_DELAY_SECONDS", 0.01)
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        "default:\n  reply: ok\n  delay_seconds: 9999\n  tokens_in: nope\n",
        encoding="utf-8",
    )
    backend = StubBackend(scenario_path=scenario)
    first = await backend.run(tmp_path / "ws", "s", "hello", "slack")
    assert first.body == "ok"
    session = tmp_path / "ws" / ".cotf-stub" / "sessions" / "s.jsonl"
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"role": "assistant", "tokens": "corrupt"}) + "\n")
    second = await backend.run(tmp_path / "ws", "s", "again", "slack")
    assert second.body == "ok"


def test_stub_production_gate(data_dir, monkeypatch):
    monkeypatch.setenv("AGENT_BACKEND", "stub")
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    with pytest.raises(ValueError, match="COTF_ALLOW_STUB"):
        agent.resolve_profile()
    monkeypatch.setenv("COTF_ALLOW_STUB", "1")
    assert agent.resolve_profile().backend == "stub"


# -- 8. agent limits / claims ---------------------------------------------------


async def test_agent_timeout_validation(data_dir, tmp_path):
    for bad in (0, -1, float("inf"), float("nan")):
        with pytest.raises(settings.SettingsError, match="finite positive"):
            await agent.run(tmp_path, "s", "hi", "slack", timeout=bad)


def test_agent_limit_nonpositive_is_error(data_dir, monkeypatch):
    monkeypatch.setenv("COTF_MAX_CONCURRENT_TURNS", "0")
    with pytest.raises(settings.SettingsError, match="positive integer"):
        agent._turn_semaphore()


async def test_agent_semaphore_queue_timeout_and_compact(
    data_dir, tmp_path, monkeypatch
):
    monkeypatch.setenv("COTF_MAX_CONCURRENT_TURNS", "1")
    agent._TURN_SEMAPHORES.clear()
    semaphore = agent._turn_semaphore()
    assert semaphore is not None
    await semaphore.acquire()
    try:
        with pytest.raises(TimeoutError, match="concurrency slot"):
            await agent.run(tmp_path, "s", "hi", "slack", timeout=0.05)
        with pytest.raises(TimeoutError, match="concurrency slot"):
            await agent.compact(tmp_path, "s", timeout=0.05)
    finally:
        semaphore.release()
        agent._TURN_SEMAPHORES.clear()


def test_claims_root_outside_memory_grant(data_dir, tmp_path):
    from claude_on_the_fly.claims import Claim, ClaimStore

    store = ClaimStore(data_dir / "state" / "claims")
    store.add(
        Claim(
            id="c1",
            type="preference",
            text="State claims title.",
            quote="q",
            source_session="s",
            created="2026-12-17T02:00:00+00:00",
        )
    )
    memory_store = ClaimStore(data_dir / "memory" / "claims")
    memory_store.add(
        Claim(
            id="c2",
            type="preference",
            text="Memory claims title.",
            quote="q",
            source_session="s",
            created="2026-12-17T02:00:00+00:00",
        )
    )
    prompt = agent.build_system_prompt("slack", "user", "dm", tmp_path, "s")
    assert "State claims title." in prompt
    assert "Memory claims title." not in prompt


def test_port_from_url_accepts_proxy_userinfo():
    from claude_on_the_fly import sandbox

    assert sandbox._port_from_url("http://cotf:tok@127.0.0.1:12345") == "12345"
    assert sandbox._port_from_url("http://127.0.0.1:8080/path") == "8080"
    assert sandbox._port_from_url("http://example.com:8080") is None
    assert sandbox._port_from_url("https://127.0.0.1:8080") is None


def test_policy_tool_decision_rejects_path_argv0_and_git_output():
    from claude_on_the_fly.policy import Verdict, tool_decision

    assert tool_decision("Bash", "./cat /etc/passwd").verdict is Verdict.ASK
    assert tool_decision("Bash", "cat README.md").verdict is Verdict.ALLOW
    assert tool_decision("Bash", "git diff --output=/tmp/pwn").verdict is Verdict.ASK
    assert tool_decision("Bash", "git status").verdict is Verdict.ALLOW

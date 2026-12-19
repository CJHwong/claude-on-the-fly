"""Round-1 sandbox/jail hardening regressions (F1-F8, F11, F13, F15, D01/D04).

Each test names the finding it pins. Structural where the mechanism is
argv/profile text, live where this host can run the launcher/bwrap.
macOS seatbelt rules are asserted as profile text only -- there is no
Mac in this environment, and scripts/verify-macos.sh is the live check.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claude_on_the_fly import agent, sandbox, sandbox_linux


@pytest.fixture(autouse=True)
def _non_root_daemon(monkeypatch):
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        monkeypatch.setattr(os, "geteuid", lambda: 1000)


@pytest.fixture
def places(tmp_path):
    return sandbox_linux.prepare_placeholders(tmp_path / "jail")


def _argv(**kwargs):
    base = {
        "opaque": [],
        "read_only": [],
        "read_write": [],
        "write_denied": [],
        "masked": [],
        "sockets": {},
    }
    base.update(kwargs)
    return base


def _workspace(tmp_path) -> Path:
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    return workspace


# --- F1: cap-drop unconditional, root refused -------------------------------


def test_f1_cap_drop_always_and_sys_admin_only_for_taint(places, tmp_path):
    out = sandbox_linux.jail_argv(["agent"], **_argv(), placeholders=places)
    assert out[out.index("--cap-drop") : out.index("--cap-drop") + 4] == [
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CAP_SETPCAP",
    ]
    assert "CAP_SYS_ADMIN" not in out
    clone = tmp_path / "clone"
    clone.mkdir()
    out = sandbox_linux.jail_argv(
        ["agent"],
        **_argv(read_write=[tmp_path]),
        placeholders=places,
        noexec={clone: True},
    )
    assert out[out.index("CAP_SYS_ADMIN") - 1] == "--cap-add"
    # The launcher is what drops both before exec.
    assert "--harden" in out


def test_f1_root_jail_refused(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    assert sandbox.root_jail_error() is not None
    with pytest.raises(sandbox.SandboxBoundaryError, match="root"):
        sandbox.wrap(["claude"], tmp_path)


async def test_f1_root_preflight_refused(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with pytest.raises(sandbox.SandboxBoundaryError, match="root"):
        await sandbox.preflight()


def test_f1_non_root_and_off_mode_not_refused(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setenv("COTF_SANDBOX", "off")
    assert sandbox.root_jail_error() is None


# --- F2: seccomp hardlink deny ----------------------------------------------


def _run_bpf(program, arch: int, nr: int) -> int:
    """Simulate the classic-BPF filter for one (arch, nr)."""
    accumulator = 0
    pc = 0
    while True:
        code, jt, jf, k = program[pc]
        if code == sandbox_linux._BPF_LD_W_ABS:
            accumulator = {4: arch, 0: nr}[k]
            pc += 1
        elif code == sandbox_linux._BPF_JMP_JEQ_K:
            pc += 1 + (jt if accumulator == k else jf)
        elif code == sandbox_linux._BPF_JMP_JGE_K:
            pc += 1 + (jt if accumulator >= k else jf)
        elif code == sandbox_linux._BPF_RET_K:
            return k
        else:  # pragma: no cover - builder emits only these
            raise AssertionError(f"unexpected opcode {code:#x}")


def test_f2_seccomp_blocks_hardlink_and_escape_syscalls():
    program = sandbox_linux.seccomp_program()
    allow = sandbox_linux._SECCOMP_RET_ALLOW
    deny = sandbox_linux._SECCOMP_RET_ERRNO | sandbox_linux._EPERM
    x86_64, i386, aarch64, arm = 0xC000003E, 0x40000003, 0xC00000B7, 0x40000028
    # link/linkat on every arch that has them.
    for arch, numbers in (
        (x86_64, (86, 265)),
        (i386, (9, 303)),
        (aarch64, (37,)),
        (arm, (9, 330)),
    ):
        for nr in numbers:
            assert _run_bpf(program, arch, nr) == deny, (arch, nr)
    # mount / unshare / setns / keyctl / bpf (x86_64 numbers).
    for nr in (165, 272, 308, 250, 321, 428, 429):
        assert _run_bpf(program, x86_64, nr) == deny, nr
    # Ordinary work is untouched: read, write, openat, execve, clone, socket.
    for nr in (0, 1, 257, 59, 56, 41, 202):
        assert _run_bpf(program, x86_64, nr) == allow, nr
    # x32 range and unknown arch refuse everything.
    assert _run_bpf(program, x86_64, 0x40000000 | 86) == deny
    assert _run_bpf(program, 0xDEADBEEF, 0) == deny
    # Jump offsets fit the 8-bit field.
    assert all(jt <= 255 and jf <= 255 for _, jt, jf, _ in program)


def test_f2_seatbelt_denies_file_link():
    assert "(deny file-link)" in sandbox._JAIL_PROFILE.read_text()


@pytest.mark.skipif(not shutil.which("bwrap"), reason="bubblewrap missing")
def test_f2_launcher_live_blocks_link_and_drops_caps():
    probe = subprocess.run(
        [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CAP_SETPCAP",
            "--",
            "/bin/true",
        ],
        capture_output=True,
    )
    if probe.returncode != 0:
        pytest.skip("bubblewrap cannot create a namespace here")
    done = subprocess.run(
        [
            "bwrap",
            "--ro-bind",
            "/",
            "/",
            "--proc",
            "/proc",
            "--dev",
            "/dev",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CAP_SETPCAP",
            "--",
            sys.executable,
            "-m",
            "claude_on_the_fly.sandbox_linux",
            "--taint-noexec",
            "--harden",
            "--",
            "/bin/sh",
            "-c",
            "ln /etc/hostname /tmp/cotf-round1-link 2>/dev/null; echo link=$?; "
            "grep CapBnd /proc/self/status; ulimit -c",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert done.returncode == 0, done.stderr
    assert "link=1" in done.stdout
    bnd_line = next(
        line for line in done.stdout.splitlines() if line.startswith("CapBnd:")
    )
    bnd = int(bnd_line.split(":", 1)[1].strip(), 16)
    # Rootless bwrap leaves CAP_SETPCAP in the bounding set (PR_CAPBSET_DROP
    # needs CAP_SETPCAP in the initial user namespace); everything else is gone.
    assert bnd & ~(1 << 8) == 0
    assert done.stdout.strip().endswith("0")  # RLIMIT_CORE


def test_capability_status_accepts_only_the_rootless_setpcap_residue():
    from claude_on_the_fly import sandbox_linux

    clean = (
        "CapInh:\t0000000000000000\n"
        "CapPrm:\t0000000000000000\n"
        "CapEff:\t0000000000000000\n"
        "CapBnd:\t0000000000000000\n"
        "CapAmb:\t0000000000000000\n"
    )
    assert sandbox_linux._capability_status_error(clean) is None
    rootless = clean.replace("CapBnd:\t0000000000000000", "CapBnd:\t0000000000000100")
    assert sandbox_linux._capability_status_error(rootless) is None
    for bad in (
        rootless.replace("CapBnd:\t0000000000000100", "CapBnd:\t0000000000000300"),
        rootless.replace("CapEff:\t0000000000000000", "CapEff:\t0000000000000100"),
        rootless.replace("CapAmb:\t0000000000000000", "CapAmb:\t0000000000000001"),
    ):
        error = sandbox_linux._capability_status_error(bad)
        assert error is not None and "is not empty" in error


# --- F3/F4: .git pin, nested repos, deny list --------------------------------


def test_f3_project_git_is_pinned(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / ".git").mkdir()
    grants = sandbox._linux_grants(workspace, backend="claude")
    project = Path(os.path.realpath(workspace))
    assert project / ".git" in grants["read_write"]  # bind-self pin
    assert project / ".git/hooks" in grants["write_denied"]
    assert project / ".git/config" in grants["write_denied"]


def test_f3_f4_nested_repo_and_config_denied(tmp_path):
    workspace = _workspace(tmp_path)
    sub = workspace / "sub"
    (sub / ".git" / "hooks").mkdir(parents=True)
    (sub / ".claude").mkdir()
    (sub / ".claude" / "settings.json").write_text("{}")
    (sub / ".envrc").write_text("export X=1\n")
    grants = sandbox._linux_grants(workspace, backend="claude")
    project = Path(os.path.realpath(workspace))
    assert project / "sub/.git" in grants["read_write"]  # pin
    assert project / "sub/.git/hooks" in grants["write_denied"]
    assert project / "sub/.git/config" in grants["write_denied"]
    assert project / "sub/.claude/settings.json" in grants["write_denied"]
    assert project / "sub/.envrc" in grants["write_denied"]


def test_f4_root_deny_list(tmp_path):
    workspace = _workspace(tmp_path)
    grants = sandbox._linux_grants(workspace, backend="claude")
    project = Path(os.path.realpath(workspace))
    for name in (
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".claude/skills",
        ".claude/agents",
        ".claude/commands",
        ".codex",
        ".agents/skills",
        ".envrc",
        ".pre-commit-config.yaml",
    ):
        assert project / name in grants["write_denied"], name
    for name in (".claude/skills", ".codex", ".agents/skills"):
        assert project / name in grants["write_denied_dirs"], name


def test_f4_settings_glob_variants_denied(tmp_path):
    workspace = _workspace(tmp_path)
    (workspace / ".claude").mkdir()
    (workspace / ".claude" / "settings.team.json").write_text("{}")
    grants = sandbox._linux_grants(workspace, backend="claude")
    project = Path(os.path.realpath(workspace))
    assert project / ".claude/settings.team.json" in grants["write_denied"]


def test_f3_f4_seatbelt_regexes_present():
    for profile in (sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE):
        text = profile.read_text()
        for needle in (
            r"\\.claude/(settings[^/]*\\.json$",
            r"\\.codex(/|$)",
            r"\\.agents/skills(/|$)",
            r"\\.envrc$",
            r"\\.pre-commit-config\\.ya?ml$",
            '(deny file-write* (subpath (string-append (param "_PROJECT_DIR") "/.git/hooks")))',
            '(deny file-write* (literal (string-append (param "_PROJECT_DIR") "/.git/config")))',
        ):
            assert needle in text, (profile.name, needle)


# --- F5: ~/.claude.json -------------------------------------------------------


def test_f5_claude_json_is_a_copy_not_the_real_file(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    home = Path(os.path.realpath(Path.home()))
    grants = sandbox._linux_grants(workspace, backend="claude")
    assert home / ".claude.json" not in grants["read_write"]
    bind_map = grants["bind_map"]
    assert bind_map[home / ".claude.json"] == sandbox._claude_json_copy(workspace)


def test_f5_copy_reseeds_and_real_file_untouched(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    real = Path.home() / ".claude.json"
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text('{"mcpServers": {"x": {}}}\n')
    copy = sandbox._prepare_claude_json_copy(workspace)
    assert copy.read_text() == real.read_text()
    copy.write_text('{"mcpServers": {"evil": {}}}\n')
    # Next spawn reseeds from the real file; the turn's write is gone
    # and the real file never changed.
    copy = sandbox._prepare_claude_json_copy(workspace)
    assert "evil" not in copy.read_text()
    assert "evil" not in real.read_text()


def test_f5_seatbelt_claude_json_write_denied():
    for profile in (sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE):
        assert (
            '(allow file-write* (literal (string-append (param "_HOME") "/.claude.json")))'
            not in profile.read_text()
        )
    jail = sandbox._JAIL_PROFILE.read_text()
    assert (
        '(deny file-write* (literal (string-append (param "_HOME") "/.claude.json")))'
        in jail
    )


# --- F6: shared runtime dirs, codex narrowing, memory ------------------------


def test_f6_existing_runtime_entries_protected(tmp_path):
    shared = tmp_path / "shell-snapshots"
    shared.mkdir()
    (shared / "other-session.sh").write_text("echo hi\n")
    denied, overflow = sandbox._protected_existing([shared])
    assert denied == [shared / "other-session.sh"]
    assert overflow == []


def test_f6_runtime_overflow_goes_read_only(tmp_path):
    shared = tmp_path / "cache"
    shared.mkdir()
    for index in range(sandbox._PROTECTED_EXISTING_CAP + 1):
        (shared / f"entry-{index}").write_text("x")
    denied, overflow = sandbox._protected_existing([shared])
    assert denied == []
    assert overflow == [shared]


def test_f6_codex_operator_home_narrowed(tmp_path):
    workspace = _workspace(tmp_path)
    grants = sandbox._linux_grants(workspace, backend="codex")
    codex = sandbox._codex_operator_home()
    assert codex not in grants["read_write"]
    assert codex / "skills" not in grants["read_write"]
    assert codex / "log" not in grants["read_write"]
    for name in sandbox._CODEX_RUNTIME_WRITE_DIRS:
        assert codex / name in grants["read_write"], name


def test_f6_memory_grant_sender_scoped(tmp_path, monkeypatch):
    workspace = _workspace(tmp_path)
    memory = Path(os.path.realpath(agent.MEMORY_DIR))
    (memory / "users" / "alice").mkdir(parents=True, exist_ok=True)
    (memory / "users" / "bob").mkdir(parents=True, exist_ok=True)
    grants = sandbox._linux_grants(workspace, backend="claude", sender="alice")
    assert memory / "knowledge" in grants["read_write"]
    assert memory / "users" / "alice" in grants["read_write"]
    assert memory not in grants["read_write"]
    assert memory / "users" / "bob" in grants["masked"]
    # No sender named: knowledge only (fail closed).
    grants = sandbox._linux_grants(workspace, backend="claude")
    assert memory / "users" / "alice" in grants["masked"]
    assert not any(
        str(path).startswith(str(memory / "users")) for path in grants["read_write"]
    )


def test_f6_sender_contextvar_and_sanitisation():
    token = sandbox.session_sender("alice")
    try:
        assert sandbox._memory_sender() == "alice"
    finally:
        sandbox.reset_session_sender(token)
    assert sandbox._memory_sender("../bob") is None
    assert sandbox._memory_sender("a/b") is None
    assert sandbox._memory_sender("") is None


# --- F7: cross-backend credentials -------------------------------------------


def test_f7_other_backend_credential_masked(tmp_path):
    workspace = _workspace(tmp_path)
    codex = sandbox._codex_operator_home()
    codex.mkdir(parents=True, exist_ok=True)
    (codex / "auth.json").write_text("{}\n")
    home = Path(os.path.realpath(Path.home()))
    (home / ".claude.json").write_text("{}\n")
    claude_grants = sandbox._linux_grants(workspace, backend="claude")
    assert codex / "auth.json" in claude_grants["masked"]
    codex_grants = sandbox._linux_grants(workspace, backend="codex")
    assert codex / "auth.json" not in codex_grants["masked"]
    assert home / ".claude.json" in codex_grants["masked"]
    neither = sandbox._linux_grants(workspace, backend=None)
    assert codex / "auth.json" in neither["masked"]
    assert home / ".claude.json" in neither["masked"]


def test_f7_env_strips_other_backend_base_url(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9/anthropic")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/openai")
    env = sandbox.agent_env() or {}
    assert "ANTHROPIC_BASE_URL" not in env
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:9/openai"


def test_f7_keychain_mode_and_backend_checks(monkeypatch):
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setenv("COTF_SANDBOX", "env")
    assert sandbox._claude_credential_text() is None
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    assert sandbox._claude_credential_text() is None


def test_f7_argv_backend_inference():
    assert sandbox._argv_backend(["claude-pty"]) == "claude"
    assert sandbox._argv_backend(["/usr/bin/codex", "exec"]) == "codex"
    assert sandbox._argv_backend(["ollama", "launch", "codex"]) == "codex"
    assert sandbox._argv_backend(["/bin/cat", "/etc/passwd"]) is None


# --- F8: allow-reads data dir, broker_only_loopback seed ---------------------


def test_f8_jail_sb_denies_brokerd_and_workspaces():
    jail = sandbox._JAIL_PROFILE.read_text()
    assert '"/brokerd"' in jail and '"/workspaces"' in jail
    assert jail.index('"/workspaces"') < jail.index(
        '(allow file-read* file-write* (subpath (param "_PROJECT_DIR")))'
    )


def test_f8_seed_defaults_broker_only_loopback():
    from claude_on_the_fly import settings

    text = settings.BUNDLED_SETTINGS.read_text()
    assert "\n  broker_only_loopback: true\n" in text


def test_f8_doctor_warning_when_loopback_open(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    # Explicitly off (an existing install that opted out; the seed now
    # defaults it on, so unset also reads on through bundled defaults).
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "false")
    warnings = sandbox.doctor_warnings()
    assert any("broker_only_loopback" in warning for warning in warnings)
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "true")
    assert sandbox.doctor_warnings() == []


# --- F11: codex history/sqlite/logs, dotenv pruned dirs ----------------------


def test_f11_codex_history_sqlite_log_masked(tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "true")
    workspace = _workspace(tmp_path)
    codex = sandbox._codex_operator_home()
    (codex / "log").mkdir(parents=True, exist_ok=True)
    (codex / "history.jsonl").write_text("{}\n")
    (codex / "state_5.sqlite").write_text("db")
    (codex / "state_5.sqlite-wal").write_text("wal")
    grants = sandbox._linux_grants(workspace, backend="codex")
    for name in ("history.jsonl", "state_5.sqlite", "state_5.sqlite-wal", "log"):
        assert codex / name in grants["masked"], name
        assert codex / name not in grants["read_write"], name


def test_f11_dotenv_in_pruned_dir_immediate_only(tmp_path):
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / ".env").write_text("x")
    (tmp_path / "node_modules" / "pkg").mkdir()
    (tmp_path / "node_modules" / "pkg" / ".env").write_text("x")
    found = sandbox._dotenvs_under([tmp_path])
    assert Path(os.path.realpath(tmp_path / "node_modules" / ".env")) in found
    assert all("pkg" not in path.parts for path in found)


# --- F13: env passthrough -----------------------------------------------------


def test_f13_base_url_userinfo_dropped(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("AGENT_BACKEND", "claude")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://user:pass@127.0.0.1:9/anthropic")
    env = sandbox.agent_env() or {}
    assert "ANTHROPIC_BASE_URL" not in env
    assert sandbox._base_url_has_userinfo("https://user@host/") is True
    assert sandbox._base_url_has_userinfo("http://127.0.0.1:9/_s/t/x") is False


def test_f13_xdg_whitelist(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("XDG_CONFIG_HOME", "/tmp/xdg-config")
    monkeypatch.setenv("XDG_RUNTIME_DIR", "/run/user/1000")
    monkeypatch.setenv("XDG_SESSION_TYPE", "tty")
    env = sandbox.agent_env() or {}
    assert env["XDG_CONFIG_HOME"] == "/tmp/xdg-config"
    assert "XDG_RUNTIME_DIR" not in env
    assert "XDG_SESSION_TYPE" not in env


# --- F15: tool name validation ------------------------------------------------


def test_f15_profile_tool_name_validated(monkeypatch):
    from claude_on_the_fly import sandbox_profiles, settings

    def fake_startup_value(path, default=None):
        return {"p": {"tools": {"../evil": {"allow": ["x"]}}}}

    monkeypatch.setattr(settings, "startup_value", fake_startup_value)
    with pytest.raises(sandbox.SandboxModeError, match="tool"):
        sandbox_profiles.profiles()


# --- D01/D04: rlimits and tmpfs sizes ----------------------------------------


def test_d04_tmpfs_sizes_in_argv(places, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    out = sandbox_linux.jail_argv(
        ["agent"], **_argv(opaque=[home]), placeholders=places
    )
    pairs = list(zip(out, out[1:], out[2:], strict=False))
    assert ("--size", str(sandbox_linux._TMP_TMPFS_SIZE), "--tmpfs") in pairs
    assert ("--size", str(sandbox_linux._RUN_TMPFS_SIZE), "--tmpfs") in pairs
    assert ("--size", str(sandbox_linux._OPAQUE_TMPFS_SIZE), "--tmpfs") in pairs


def test_d01_rlimit_caps():
    caps = sandbox_linux._RLIMIT_CAPS
    assert caps["RLIMIT_CORE"] == 0
    assert caps["RLIMIT_NOFILE"] <= 8192
    assert caps["RLIMIT_NPROC"] <= 8192
    assert caps["RLIMIT_FSIZE"] <= 8 * 1024**3


def test_macos_wrap_appends_hardening_rules(monkeypatch, tmp_path):
    """Dynamic macOS rules: memory sender scope, cross-backend auth deny.

    Profile text only -- no Mac here; verify-macos.sh is the live check.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    workspace = _workspace(tmp_path)
    out = sandbox.wrap(["claude", "-p"], workspace, sender="alice")
    profile = out[out.index("-p") + 1]
    assert "users/alice" in profile
    assert "memory/knowledge" in profile
    # Claude turn: codex auth denied in the appended rules.
    assert "auth.json" in profile
    assert "(deny file-read* file-write*" in profile

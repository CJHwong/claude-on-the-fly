"""sandbox: the refusals and fallbacks the main sandbox tests do not reach.

Each case here pins a security outcome: which input is refused, which file is left
alone, which grant is withheld, or which error stops a spawn. They are grouped by
the function they exercise, in file order.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

import pytest

from claude_on_the_fly import agent, sandbox, sandbox_linux, sandbox_routes, tmux


@pytest.fixture(autouse=True)
def _non_root_daemon(monkeypatch):
    """The jail refuses to spawn as root; the suite may run as root in a container."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        monkeypatch.setattr(os, "geteuid", lambda: 1000)


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


@pytest.fixture
def data_dir(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    monkeypatch.setattr(agent, "DATA_DIR", path)
    return path


def _age(path: Path, seconds: float) -> None:
    then = time.time() - seconds
    os.utime(path, (then, then), follow_symlinks=False)


DAY = 24 * 60 * 60


# --- staged system prompts ---------------------------------------------------


def test_staging_a_prompt_sweeps_directories_a_dead_daemon_left_behind(data_dir):
    """A day-old staging directory belongs to no live turn. A fresh one might, and a
    link planted in the root must never make the sweep delete its target."""
    root = data_dir / "jail" / "prompts"
    stale = root / "stale"
    fresh = root / "fresh"
    outside = data_dir / "outside"
    for directory in (stale, fresh, outside):
        directory.mkdir(parents=True)
    (stale / "left-over").write_text("old prompt")
    link = root / "link"
    link.symlink_to(outside, target_is_directory=True)
    _age(stale, 2 * DAY)
    _age(outside, 2 * DAY)

    path = sandbox.stage_system_prompt("new prompt")
    try:
        assert not stale.exists()
        assert fresh.is_dir()
        assert link.is_symlink()
        assert outside.is_dir()
        assert path.read_text() == "new prompt"
    finally:
        sandbox.discard_staged_prompt(path)


def test_a_prompt_that_cannot_be_written_leaves_nothing_staged(data_dir, monkeypatch):
    """A half-staged prompt would be granted to the jail on the next spawn. The
    failure removes the file and its private directory, and registers nothing."""
    before = sandbox._STAGED_PROMPTS.get()

    def broken(_fd):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(OSError, match="No space left"):
        sandbox.stage_system_prompt("prompt")
    root = data_dir / "jail" / "prompts"
    assert list(root.iterdir()) == []
    assert sandbox._STAGED_PROMPTS.get() == before


# --- broker-only loopback ----------------------------------------------------


@pytest.mark.parametrize("body", ["~", "''"], ids=["null", "blank"])
def test_a_blanked_broker_only_loopback_is_off_not_an_error(
    monkeypatch, operator_settings, body
):
    """The shipped default is on. An operator who nulls or blanks the key has said
    nothing parseable, and that reads as the documented off posture, not a typo."""
    monkeypatch.delenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", raising=False)
    operator_settings.write_text(f"sandbox:\n  broker_only_loopback: {body}\n")
    assert sandbox.broker_only_loopback() is False


def test_an_unrecognised_broker_only_loopback_narrows_instead_of_opening(
    monkeypatch, operator_settings
):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "maybe")
    assert sandbox.broker_only_loopback() is True


# --- URL and argv helpers ----------------------------------------------------


def test_a_base_url_that_cannot_be_parsed_is_treated_as_carrying_userinfo():
    """Unparseable means unknowable, and the safe direction is to drop it rather
    than forward a URL that might hold credentials."""
    assert sandbox._base_url_has_userinfo("http://[::1") is True
    assert sandbox._base_url_has_userinfo("http://127.0.0.1:9/") is False


@pytest.mark.parametrize(
    "value",
    ["http://127.0.0.1:99999/", "http://127.0.0.1:notaport/"],
)
def test_a_loopback_url_with_an_invalid_port_names_no_port(value):
    assert sandbox._port_from_url(value) is None


def test_the_proxy_port_is_read_past_its_userinfo():
    assert sandbox._port_from_url("http://cotf:token@127.0.0.1:19099") == "19099"


def test_an_empty_argv_names_no_backend():
    assert sandbox._argv_backend([]) is None


def test_a_shell_route_is_not_a_backend_turn(monkeypatch):
    monkeypatch.setattr(sandbox_routes, "is_shell", lambda: False)
    assert sandbox._spawn_backend(["claude", "-p"]) == "claude"
    monkeypatch.setattr(sandbox_routes, "is_shell", lambda: True)
    assert sandbox._spawn_backend(["claude", "-p"]) is None


# --- agent guidance ----------------------------------------------------------


def test_macos_guidance_without_broker_only_loopback_states_only_the_egress_rule(
    monkeypatch, operator_settings, tmp_path
):
    """Off, a macOS jail can reach other loopback services, so the agent must not
    be told that only brokers are reachable."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "0")
    text = sandbox.agent_guidance(tmp_path)
    assert "Only broker and operator-approved local services" not in text
    external, _scenario = sandbox._EGRESS_GUIDANCE[sandbox.egress_mode()]
    assert external in text

    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    assert "Only broker and operator-approved local services" in sandbox.agent_guidance(
        tmp_path
    )


# --- write grants: protected paths -------------------------------------------


def test_a_write_grant_that_is_not_a_directory_protects_nothing_under_it(
    tmp_path, data_dir
):
    """Placeholders are for the workspace only: an operator's own tree must not
    gain files it never had, so an absent or non-directory grant adds no entries."""
    a_file = tmp_path / "grant-file"
    a_file.write_text("x")
    assert sandbox._write_grant_protected([str(a_file)]) == []
    assert sandbox._write_grant_protected([str(tmp_path / "absent")]) == []
    assert not (tmp_path / "absent").exists()


def test_a_write_grant_protects_every_claude_settings_variant_but_not_links(
    tmp_path, data_dir
):
    root = tmp_path / "grant"
    claude = root / ".claude"
    claude.mkdir(parents=True)
    (claude / "settings.json").write_text("{}")
    (claude / "settings-extra.json").write_text("{}")
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_text("{}")
    (claude / "settings-link.json").symlink_to(elsewhere)

    protected = sandbox._write_grant_protected([str(root)])
    assert claude / "settings.json" in protected
    assert claude / "settings-extra.json" in protected
    assert claude / "settings-link.json" not in protected


def test_a_write_grant_with_too_many_directories_refuses_instead_of_protecting_a_prefix(
    tmp_path, data_dir, monkeypatch
):
    root = tmp_path / "grant"
    for name in ("a", "b", "c"):
        (root / name).mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_NESTED_SCAN_MAX_DIRS", 2)
    with pytest.raises(sandbox.SandboxBoundaryError, match="more than 2 directories"):
        sandbox._write_grant_protected([str(root)])


# --- workspace: nested repositories ------------------------------------------


def test_a_workspace_with_too_many_directories_refuses_to_be_jailed(
    tmp_path, monkeypatch
):
    project = tmp_path / "ws"
    for name in ("a", "b", "c"):
        (project / name).mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_NESTED_SCAN_MAX_DIRS", 2)
    with pytest.raises(sandbox.SandboxBoundaryError, match="more than 2 directories"):
        sandbox._nested_project_denies(project)


def test_a_workspace_with_too_many_nested_repositories_refuses_to_be_jailed(
    tmp_path, monkeypatch
):
    project = tmp_path / "ws"
    for name in ("a", "b"):
        (project / name / ".git").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_NESTED_SCAN_MAX_REPOS", 1)
    with pytest.raises(sandbox.SandboxBoundaryError, match="more than 1 nested"):
        sandbox._nested_project_denies(project)


def test_a_nested_gitfile_is_denied_but_is_not_pinned_as_a_repository(tmp_path):
    """A worktree or submodule `.git` is a file pointing at the real git dir.
    Writing it redirects git, so it is denied; there is no hooks directory to
    protect or mount point to pin."""
    project = tmp_path / "ws"
    (project / "sub").mkdir(parents=True)
    gitfile = project / "sub" / ".git"
    gitfile.write_text("gitdir: ../elsewhere\n")
    denied, denied_dirs, pins = sandbox._nested_project_denies(project)
    assert gitfile in denied
    assert pins == []
    assert denied_dirs == []


def test_a_nested_deny_directory_is_marked_as_a_directory(tmp_path):
    """`sub/.vscode` is a directory, and denying it as a file would mount the wrong
    placeholder kind over it."""
    project = tmp_path / "ws"
    (project / "sub" / ".vscode").mkdir(parents=True)
    denied, denied_dirs, _pins = sandbox._nested_project_denies(project)
    assert project / "sub" / ".vscode" in denied
    assert project / "sub" / ".vscode" in denied_dirs


# --- the per-session ~/.claude.json copy -------------------------------------


@pytest.fixture
def claude_json_home(tmp_path, data_dir, monkeypatch):
    """A home with no ~/.claude.json and a config dir that may hold one."""
    home = tmp_path / "home"
    home.mkdir()
    config = tmp_path / "config"
    config.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    return home, config, workspace


def test_the_copy_is_seeded_from_the_config_dir_when_home_has_none(claude_json_home):
    _home, config, workspace = claude_json_home
    (config / ".claude.json").write_text('{"mcpServers": {"ops": {}}}')
    copy = sandbox._prepare_claude_json_copy(workspace)
    assert copy.read_text() == '{"mcpServers": {"ops": {}}}'
    assert copy != config / ".claude.json"


def test_an_unreadable_source_seeds_an_empty_document_not_a_failure(
    claude_json_home, monkeypatch
):
    home, _config, workspace = claude_json_home
    source = home / ".claude.json"
    source.write_text("secret")
    real = Path.read_bytes

    def refuse(self):
        if self == source:
            raise PermissionError(13, "denied")
        return real(self)

    monkeypatch.setattr(Path, "read_bytes", refuse)
    copy = sandbox._prepare_claude_json_copy(workspace)
    assert copy.read_bytes() == b"{}\n"


def test_old_copies_are_swept_by_age_and_links_are_never_followed(claude_json_home):
    _home, _config, workspace = claude_json_home
    base = sandbox._claude_json_copy(workspace)
    base.parent.mkdir(parents=True)
    stale = base.parent / f"{base.stem}-stale.json"
    fresh = base.parent / f"{base.stem}-fresh.json"
    link = base.parent / f"{base.stem}-link.json"
    victim = base.parent / "victim.json"
    for path in (stale, fresh, victim):
        path.write_text("{}")
    link.symlink_to(victim)
    _age(stale, 2 * DAY)
    _age(victim, 2 * DAY)

    copy = sandbox._prepare_claude_json_copy(workspace)
    assert not stale.exists()
    assert fresh.exists()
    assert link.is_symlink()
    assert victim.exists()
    assert copy.exists()


def test_a_copy_that_cannot_be_written_is_removed_and_the_error_propagates(
    claude_json_home, monkeypatch
):
    _home, _config, workspace = claude_json_home

    def broken(_fd):
        raise OSError(5, "I/O error")

    monkeypatch.setattr(os, "fsync", broken)
    with pytest.raises(OSError, match="I/O error"):
        sandbox._prepare_claude_json_copy(workspace)
    directory = sandbox._claude_json_copy(workspace).parent
    assert list(directory.iterdir()) == []


def test_a_claude_turn_binds_the_copy_over_the_config_dirs_claude_json_too(
    claude_json_home, monkeypatch
):
    """With CLAUDE_CONFIG_DIR set, the CLI reads `<dir>/.claude.json`. Both paths
    must map to the one per-turn copy, or the turn writes the real file."""
    home, config, workspace = claude_json_home
    (config / ".claude.json").write_text("{}")
    grants = sandbox._linux_grants(workspace, backend="claude")
    bind_map = grants["bind_map"]
    assert {Path(os.path.realpath(key)) for key in bind_map} == {
        Path(os.path.realpath(home)) / ".claude.json",
        Path(os.path.realpath(config)) / ".claude.json",
    }
    assert len(set(bind_map.values())) == 1


# --- taint noexec mounts -----------------------------------------------------


def test_a_tainted_path_under_the_jails_private_tmpfs_gets_no_mount(caplog):
    """/tmp is replaced by a private tmpfs in the jail. Binding a host path from
    there back in would re-expose exactly what the tmpfs hides."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        tainted = Path(name)
        with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
            mounts = sandbox._noexec_mounts(
                {
                    "opaque": [],
                    "read_only": [],
                    "read_write": [],
                    "write_denied": [],
                    "masked": [],
                    "write_denied_dirs": [],
                    "bind_map": {},
                },
                [tainted],
            )
    assert mounts == {}
    assert "under the jail's private tmpfs" in "\n".join(
        r.getMessage() for r in caplog.records
    )


# --- the Linux wrap ----------------------------------------------------------


@pytest.fixture
def short_data_dir(monkeypatch):
    """A data dir short enough for the tmux socket path (sun_path is 104 bytes)."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        path = Path(name)
        monkeypatch.setattr(agent, "DATA_DIR", path)
        yield path


def test_wrap_creates_the_panes_directory_before_computing_grants(
    linux, short_data_dir, tmp_path, monkeypatch
):
    """`_linux_grants` masks the tmux socket directory by name, and an opaque mount
    over an absent path fails the spawn. So the directory exists, 0700, first."""
    seen: dict[str, bool] = {}
    real_grants = sandbox._linux_grants

    def grants(*args, **kwargs):
        seen["panes_existed"] = tmux.panes_root().is_dir()
        return real_grants(*args, **kwargs)

    monkeypatch.setattr(sandbox, "_linux_grants", grants)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert not tmux.panes_root().exists()
    sandbox.wrap(["/bin/true"], workspace)
    assert seen == {"panes_existed": True}
    assert tmux.panes_root().stat().st_mode & 0o777 == 0o700


def test_wrap_applies_a_noexec_mount_to_a_tainted_clone_and_logs_it(
    linux, short_data_dir, tmp_path, caplog
):
    workspace = tmp_path / "ws"
    clone = workspace / "clone"
    clone.mkdir(parents=True)
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        out = sandbox._linux_wrap(["/bin/true"], workspace, [clone])
    index = out.index("--noexec-rw")
    assert out[index + 1] == str(clone)
    assert "taint noexec mounts" in "\n".join(r.getMessage() for r in caplog.records)


def test_wrap_asks_the_host_about_the_mount_capability_only_for_taint(
    linux, short_data_dir, tmp_path, monkeypatch
):
    """The probe spawns bwrap once per process. An untainted turn never needs
    the answer, so it must not pay for it."""
    asked: list[bool] = []
    monkeypatch.setattr(
        sandbox_linux, "mount_capability_usable", lambda: asked.append(True) or False
    )
    workspace = tmp_path / "ws"
    clone = workspace / "clone"
    clone.mkdir(parents=True)

    plain = sandbox._linux_wrap(["/bin/true"], workspace)
    assert asked == []
    assert "--force-landlock" not in plain

    tainted = sandbox._linux_wrap(["/bin/true"], workspace, [clone])
    assert asked == [True]
    assert "--force-landlock" in tainted
    assert "CAP_SYS_ADMIN" not in tainted


def test_wrap_refuses_to_spawn_when_a_grant_is_swapped_while_the_jail_is_built(
    linux, short_data_dir, tmp_path, monkeypatch
):
    """A read-write grant replaced by a link between snapshot and spawn would mount
    over the link's target. The identity check turns that into a refusal."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real_jail_argv = sandbox_linux.jail_argv

    def swapping(*args, **kwargs):
        built = real_jail_argv(*args, **kwargs)
        moved = tmp_path / "ws-moved"
        workspace.rename(moved)
        workspace.symlink_to(moved, target_is_directory=True)
        return built

    monkeypatch.setattr(sandbox_linux, "jail_argv", swapping)
    with pytest.raises(sandbox.SandboxBoundaryError, match="changed identity"):
        sandbox._linux_wrap(["/bin/true"], workspace)


# --- seatbelt paths ----------------------------------------------------------


@pytest.mark.parametrize("bad", ["/tmp/a\nb", "/tmp/a\x00b", "/tmp/a\x7fb"])
def test_a_path_with_a_control_character_cannot_enter_a_seatbelt_profile(bad):
    with pytest.raises(sandbox.SandboxBoundaryError, match="control character"):
        sandbox._sbpl_path(bad)


def test_a_clean_path_is_emitted_for_a_seatbelt_profile():
    assert "/tmp/ok dir" in sandbox._sbpl_path("/tmp/ok dir")


def test_a_taint_path_seatbelt_cannot_express_stops_the_macos_jail(
    monkeypatch, tmp_path
):
    """Dropping the deny for a path the profile cannot spell would run tainted
    content with the boundary reporting itself intact."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_jail_taint_paths", lambda: [Path("/x/bad\nname")])
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with pytest.raises(sandbox.SandboxBoundaryError, match="execution-risk taint"):
        sandbox.wrap(["/bin/true"], workspace)


# --- preflight ---------------------------------------------------------------


async def test_preflight_logs_every_posture_warning_before_probing(
    linux, monkeypatch, caplog
):
    monkeypatch.setattr(sandbox, "doctor_warnings", lambda: ["posture is loose"])

    async def broken(argv, workspace, timeout=20):
        return 1, "bwrap: nope"

    monkeypatch.setattr(sandbox, "_run_jailed", broken)
    with (
        caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"),
        pytest.raises(sandbox.SandboxBoundaryError, match="trivial command"),
    ):
        await sandbox.preflight()
    assert "sandbox: posture is loose" in "\n".join(
        r.getMessage() for r in caplog.records
    )


async def test_daemons_probing_session_writes_at_once_keep_their_own_markers(
    tmp_path, monkeypatch
):
    """Slack, cron and jobs start within a second of each other. Without
    `scope_sessions` they probe one shared claude projects directory, and a fixed
    marker name let one daemon unlink the marker another had just written. The
    victim saw exit 0 and no file, and refused to start. Measured on the deployed
    macOS host on 2026-12-19: the jobs daemon stayed down after an upgrade."""
    projects = tmp_path / "projects"
    projects.mkdir()
    codex_home = tmp_path / "codex"
    (codex_home / "sessions").mkdir(parents=True)
    monkeypatch.setattr(
        sandbox, "_claude_session_paths", lambda _ws: (tmp_path, projects, projects)
    )
    monkeypatch.setattr(
        sandbox, "_codex_session_paths", lambda _ws: (codex_home, codex_home)
    )
    # Both probes write before either checks: the interleaving that hit the host.
    both_wrote = asyncio.Barrier(2)

    async def run_jailed(argv, _workspace, timeout=20):
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        await both_wrote.wait()
        return done.returncode, done.stdout + done.stderr

    monkeypatch.setattr(sandbox, "_run_jailed", run_jailed)
    await asyncio.gather(
        sandbox._preflight_session_write(tmp_path),
        sandbox._preflight_session_write(tmp_path),
    )
    assert list(projects.iterdir()) == []
    assert list((codex_home / "sessions").iterdir()) == []

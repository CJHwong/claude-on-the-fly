"""Per-chat temp directories for jailed macOS turns.

Both seatbelt bases grant writes to all of /private/tmp, and cotf passed the
operator's TMPDIR through, so one chat's jailed turn could read and replace
another chat's temp files. Each jailed macOS turn now gets
/private/tmp/cotf-<hash of its workspace>, and the profiles hide every other
cotf-* directory. Linux is unchanged: its jail gives each turn a private /tmp.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox, sandbox_macos


@pytest.fixture
def tmp_root(tmp_path, monkeypatch):
    root = tmp_path / "private-tmp"
    root.mkdir()
    monkeypatch.setattr(sandbox, "_TURN_TMP_ROOT", root)
    return root


def test_the_name_is_a_short_hash_of_the_resolved_workspace(tmp_path, tmp_root):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    link = tmp_path / "link"
    link.symlink_to(workspace)
    digest = hashlib.sha256(os.path.realpath(workspace).encode()).hexdigest()[:12]
    assert sandbox.turn_tmpdir(workspace) == tmp_root / f"cotf-{digest}"
    assert sandbox.turn_tmpdir(link) == sandbox.turn_tmpdir(workspace)
    assert sandbox.turn_tmpdir(tmp_path) != sandbox.turn_tmpdir(workspace)


def test_the_real_path_leaves_room_for_unix_sockets():
    """macOS caps a socket path at 104 bytes; tmux and ssh put theirs in TMPDIR."""
    path = str(sandbox.turn_tmpdir(Path("/x")))
    assert re.fullmatch(r"/private/tmp/cotf-[0-9a-f]{12}", path)
    assert len(path) <= 31


def test_it_is_created_private(tmp_path, tmp_root):
    path = sandbox.ensure_turn_tmpdir(tmp_path)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o700
    assert sandbox.ensure_turn_tmpdir(tmp_path) == path


def test_a_loose_one_of_ours_is_tightened(tmp_path, tmp_root):
    path = sandbox.turn_tmpdir(tmp_path)
    path.mkdir(mode=0o755)
    path.chmod(0o755)
    sandbox.ensure_turn_tmpdir(tmp_path)
    assert stat.S_IMODE(path.lstat().st_mode) == 0o700


def test_a_planted_link_refuses_the_turn(tmp_path, tmp_root):
    """/private/tmp is writable by every local user. A link planted at the name
    would send this chat's temp files wherever its owner chose."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    sandbox.turn_tmpdir(tmp_path).symlink_to(elsewhere)
    with pytest.raises(sandbox.SandboxBoundaryError, match="not a directory"):
        sandbox.ensure_turn_tmpdir(tmp_path)


def test_a_planted_file_refuses_the_turn(tmp_path, tmp_root):
    sandbox.turn_tmpdir(tmp_path).write_text("x")
    with pytest.raises(sandbox.SandboxBoundaryError, match="not a directory"):
        sandbox.ensure_turn_tmpdir(tmp_path)


def test_another_users_directory_refuses_the_turn(tmp_path, tmp_root, monkeypatch):
    sandbox.turn_tmpdir(tmp_path).mkdir(mode=0o700)
    other = os.getuid() + 1
    monkeypatch.setattr(sandbox.os, "getuid", lambda: other)
    with pytest.raises(sandbox.SandboxBoundaryError, match="owned by uid"):
        sandbox.ensure_turn_tmpdir(tmp_path)


# --- the environment ---


def _env(monkeypatch, tmp_path, *, platform: str, mode: str) -> dict[str, str]:
    monkeypatch.setenv("COTF_SANDBOX", mode)
    monkeypatch.setenv("TMPDIR", str(tmp_path / "operator-tmp"))
    monkeypatch.setattr(sandbox, "_platform", lambda: platform)
    env = sandbox.agent_env(workspace=tmp_path / "ws")
    assert env is not None
    return env


def test_a_jailed_macos_turn_gets_its_own_tmpdir(tmp_path, tmp_root, monkeypatch):
    env = _env(monkeypatch, tmp_path, platform="darwin", mode="jail")
    assert env["TMPDIR"] == str(sandbox.turn_tmpdir(tmp_path / "ws"))
    assert sandbox.turn_tmpdir(tmp_path / "ws").is_dir()


def test_a_jailed_linux_turn_keeps_its_private_tmp(tmp_path, tmp_root, monkeypatch):
    assert (
        _env(monkeypatch, tmp_path, platform="linux", mode="jail")["TMPDIR"] == "/tmp"
    )


def test_an_unjailed_turn_keeps_the_operator_tmpdir(tmp_path, tmp_root, monkeypatch):
    env = _env(monkeypatch, tmp_path, platform="darwin", mode="env")
    assert env["TMPDIR"] == str(tmp_path / "operator-tmp")


def test_a_daemon_started_inside_a_turn_drops_its_tmpdir():
    """Kept, that chat's folder would become the daemon's TMPDIR, which the jail
    grants to every later turn."""
    environ = {
        "COTF_CMD_ENDPOINT": "http://127.0.0.1:1",
        "TMPDIR": "/private/tmp/cotf-0123456789ab",
    }
    assert "TMPDIR" in sandbox.drop_inherited_turn_env(environ)
    assert "TMPDIR" not in environ


def test_an_operator_tmpdir_survives_a_restart_from_a_turn():
    environ = {
        "COTF_CMD_ENDPOINT": "http://127.0.0.1:1",
        "TMPDIR": "/var/folders/ab/xyz/T/",
    }
    sandbox.drop_inherited_turn_env(environ)
    assert environ["TMPDIR"] == "/var/folders/ab/xyz/T/"


# --- the seatbelt profiles ---


def _jail_argv(tmp_path: Path, **kwargs) -> list[str]:
    return sandbox_macos.jail_argv(
        ["/bin/true"],
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        project=tmp_path / "project",
        tmpdir=tmp_path / "tmp",
        claude_config=tmp_path / "claude",
        claude_projects=tmp_path / "claude/projects",
        claude_project=tmp_path / "claude/projects/p",
        codex_sessions=tmp_path / "codex/sessions",
        codex_home=tmp_path / "codex",
        codex_operator_home=tmp_path / "codex",
        pane_socket=tmp_path / "panes/sock",
        base=sandbox._BASE_PROFILE,
        loopback=("0", "0", "0", "0", "0"),
        extra_paths=[],
        **kwargs,
    )


def test_the_argv_names_the_turn_tmpdir(tmp_path):
    argv = _jail_argv(tmp_path, turn_tmpdir="/private/tmp/cotf-0123456789ab")
    assert "_TURN_TMPDIR=/private/tmp/cotf-0123456789ab" in argv


def test_without_one_the_parameter_grants_nothing(tmp_path):
    filler = tmp_path / "project" / ".cotf-unused-tmpdir"
    assert f"_TURN_TMPDIR={filler}" in _jail_argv(tmp_path)
    assert not filler.exists()


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_both_bases_hide_other_chats_and_grant_this_one(profile):
    """Order matters: SBPL is last-match-wins. The deny must follow the
    /private/tmp grant, and the turn's own grant must follow the deny."""
    text = profile.read_text()
    shared = text.index('(allow file-write* (subpath "/private/tmp/"))')
    deny = text.index(
        '(deny file-read* file-write* (regex #"^/private/tmp/cotf-[0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f][0-9a-f](/|$)"))'
    )
    own = text.index('(allow file-read* file-write* (subpath (param "_TURN_TMPDIR")))')
    assert shared < deny < own
    # SBPL regex takes `{n}` without complaint and then matches nothing.
    assert "{" not in text[deny : text.index("\n", deny)]

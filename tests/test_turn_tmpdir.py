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
from functools import partial
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox, sandbox_macos


@pytest.fixture
def tmp_root(isolate_turn_tmp_root):
    return isolate_turn_tmp_root


def test_the_name_is_a_short_hash_of_the_resolved_workspace(tmp_path, tmp_root):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    link = tmp_path / "link"
    link.symlink_to(workspace)
    digest = hashlib.sha256(os.path.realpath(workspace).encode()).hexdigest()[:12]
    assert sandbox.turn_tmpdir(workspace) == tmp_root / f"cotf-{digest}"
    assert sandbox.turn_tmpdir(link) == sandbox.turn_tmpdir(workspace)
    assert sandbox.turn_tmpdir(tmp_path) != sandbox.turn_tmpdir(workspace)


def test_the_real_path_leaves_room_for_unix_sockets(monkeypatch):
    """macOS caps a socket path at 104 bytes; tmux and ssh put theirs in TMPDIR."""
    monkeypatch.setattr(sandbox, "_TURN_TMP_ROOT", Path("/private/tmp"))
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


# --- the marker ---


def test_ensure_marks_the_turns_use(tmp_path, tmp_root):
    path = sandbox.ensure_turn_tmpdir(tmp_path)
    marker = path / sandbox._TURN_TMP_MARKER
    assert marker.is_file()
    assert stat.S_IMODE(marker.lstat().st_mode) == 0o600
    old = marker.stat().st_mtime - 30 * 86400
    os.utime(marker, (old, old))
    sandbox.ensure_turn_tmpdir(tmp_path)
    assert marker.stat().st_mtime > old


def test_a_planted_marker_link_refuses_the_turn(tmp_path, tmp_root):
    path = sandbox.ensure_turn_tmpdir(tmp_path)
    marker = path / sandbox._TURN_TMP_MARKER
    marker.unlink()
    victim = tmp_path / "victim"
    victim.write_text("x")
    old = victim.stat().st_mtime - 30 * 86400
    os.utime(victim, (old, old))
    marker.symlink_to(victim)
    with pytest.raises(sandbox.SandboxBoundaryError, match="marker"):
        sandbox.ensure_turn_tmpdir(tmp_path)
    assert victim.stat().st_mtime == old


def test_a_marker_directory_refuses_the_turn(tmp_path, tmp_root):
    path = sandbox.ensure_turn_tmpdir(tmp_path)
    marker = path / sandbox._TURN_TMP_MARKER
    marker.unlink()
    marker.mkdir()
    with pytest.raises(sandbox.SandboxBoundaryError, match="marker"):
        sandbox.ensure_turn_tmpdir(tmp_path)


def test_another_users_marker_refuses_the_turn(tmp_path, tmp_root, monkeypatch):
    sandbox.ensure_turn_tmpdir(tmp_path)
    real_fstat = os.fstat

    class Foreign:
        def __init__(self, info):
            self.st_mode = info.st_mode
            self.st_uid = info.st_uid + 1

    monkeypatch.setattr(sandbox.os, "fstat", lambda fd: Foreign(real_fstat(fd)))
    with pytest.raises(sandbox.SandboxBoundaryError, match="regular file"):
        sandbox.ensure_turn_tmpdir(tmp_path)


# --- the retention sweep ---


@pytest.fixture
def sweep_root(tmp_path, monkeypatch):
    root = tmp_path / "private-tmp"
    root.mkdir()
    monkeypatch.setattr(sandbox, "_TURN_TMP_ROOT", root)
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    return root


def _age(path: Path, days: float = 30) -> None:
    when = path.lstat().st_mtime - days * 86400
    os.utime(path, (when, when), follow_symlinks=False)


def _entry(
    root: Path,
    name: str = "cotf-aaaaaaaaaaaa",
    *,
    marker: bool = True,
    body: bytes = b"x" * 10,
) -> Path:
    """A turn temp directory nothing inside of has changed for 30 days."""
    entry = root / name
    (entry / "deep").mkdir(parents=True)
    (entry / "deep" / "file").write_bytes(body)
    if marker:
        (entry / sandbox._TURN_TMP_MARKER).write_text("")
    entry.chmod(0o700)
    for path in sorted(entry.rglob("*"), reverse=True):
        _age(path)
    _age(entry)
    return entry


def test_the_sweep_removes_an_unused_turn_tmpdir(sweep_root):
    entry = _entry(sweep_root)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (1, 10)
    assert not entry.exists()


def test_a_pre_marker_directory_is_swept_by_its_tree_age(sweep_root):
    """Directories from before the marker existed are judged by the same
    newest-mtime rule, not kept forever for lacking one."""
    entry = _entry(sweep_root, marker=False)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (1, 10)
    assert not entry.exists()


def test_a_fresh_marker_keeps_the_directory(sweep_root):
    entry = _entry(sweep_root)
    os.utime(entry / sandbox._TURN_TMP_MARKER)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_one_recent_file_deep_inside_keeps_the_directory(sweep_root):
    entry = _entry(sweep_root)
    os.utime(entry / "deep" / "file")
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_a_symlink_entry_is_never_followed(sweep_root, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    _age(victim / "keep.txt")
    _age(victim)
    link = sweep_root / "cotf-bbbbbbbbbbbb"
    link.symlink_to(victim)
    _age(link)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert link.is_symlink()
    assert (victim / "keep.txt").exists()


def test_another_users_directory_is_kept(sweep_root, monkeypatch):
    entry = _entry(sweep_root)
    real_uid = os.getuid()
    monkeypatch.setattr(sandbox.os, "getuid", lambda: real_uid + 1)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_a_loose_directory_is_kept(sweep_root):
    """ensure tightens its own directories to 0700, so a loose one is not
    cotf's to remove."""
    entry = _entry(sweep_root)
    entry.chmod(0o755)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_names_that_are_not_turn_tmpdirs_are_kept(sweep_root):
    kept = [
        _entry(sweep_root, "cotf-AAAAAAAAAAAA"),
        _entry(sweep_root, "cotf-aaaaaaaaaaaaa"),
        _entry(sweep_root, "someone-elses"),
    ]
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert all(path.exists() for path in kept)


def test_a_dry_run_counts_and_removes_nothing(sweep_root):
    entry = _entry(sweep_root)
    assert sandbox.sweep_turn_tmpdirs(14) == (1, 10)
    assert entry.exists()


def test_the_sweep_stops_when_asked(sweep_root):
    first = _entry(sweep_root, "cotf-aaaaaaaaaaaa")
    second = _entry(sweep_root, "cotf-bbbbbbbbbbbb")
    answers = iter([False, False, True])
    assert sandbox.sweep_turn_tmpdirs(
        14, apply=True, stopping=lambda: next(answers)
    ) == (1, 10)
    assert not first.exists()
    assert second.exists()


def test_the_sweep_refuses_a_root_that_is_a_symlink(tmp_path, monkeypatch, sweep_root):
    link = tmp_path / "root-link"
    link.symlink_to(sweep_root)
    monkeypatch.setattr(sandbox, "_TURN_TMP_ROOT", link)
    with pytest.raises(ValueError, match="refusing to sweep"):
        sandbox.sweep_turn_tmpdirs(14, apply=True)


def test_the_sweep_is_a_no_op_off_macos(sweep_root, monkeypatch):
    entry = _entry(sweep_root)
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_the_sweep_needs_a_positive_age(sweep_root):
    with pytest.raises(ValueError):
        sandbox.sweep_turn_tmpdirs(0, apply=True)


async def test_the_scratch_retention_job_sweeps_turn_tmpdirs_too(
    tmp_path, monkeypatch, sweep_root
):
    """The cron scratch sweep carries the temp directories at the same age;
    disabling scratch retention disables both."""
    import asyncio

    from claude_on_the_fly import agent
    from tests.test_cron import WHEN, daemon

    config = tmp_path / "cron.yaml"
    config.write_text("workspace_retention_days: 0\nscratch_retention_days: 2\n")
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    entry = _entry(sweep_root)
    engine = daemon(tmp_path, config)
    engine.reload()
    job = engine._state["scratch-retention"].entry
    await engine._fire(job, WHEN)
    await asyncio.gather(*engine._command_tasks)
    assert not entry.exists()


def test_the_sweep_with_no_root_yet_is_nothing_to_do(sweep_root, monkeypatch):
    monkeypatch.setattr(sandbox, "_TURN_TMP_ROOT", sweep_root / "absent")
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)


def test_the_sweep_refuses_where_rmtree_would_follow_symlinks(sweep_root, monkeypatch):
    _entry(sweep_root)
    monkeypatch.setattr(sandbox.shutil.rmtree, "avoids_symlink_attacks", False)
    with pytest.raises(RuntimeError, match="symlink"):
        sandbox.sweep_turn_tmpdirs(14, apply=True)


def test_the_sweep_reports_a_root_it_cannot_list(sweep_root, monkeypatch):
    _entry(sweep_root)
    real_scandir = os.scandir

    def guarded(path):
        if str(path) == str(sweep_root):
            raise PermissionError("denied")
        return real_scandir(path)

    monkeypatch.setattr(sandbox.os, "scandir", guarded)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)


def test_the_sweep_skips_an_entry_it_cannot_judge(sweep_root, monkeypatch):
    entry = _entry(sweep_root)

    def unreadable(_path):
        raise PermissionError("denied")

    monkeypatch.setattr(sandbox, "_turn_tmp_tree", unreadable)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_the_sweep_skips_an_entry_replaced_while_judged(sweep_root, monkeypatch):
    entry = _entry(sweep_root)

    def replaced(path):
        path.rename(sweep_root / "moved-aside")
        path.mkdir(mode=0o700)
        return 0.0, 10

    monkeypatch.setattr(sandbox, "_turn_tmp_tree", replaced)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()
    assert (sweep_root / "moved-aside").exists()


def test_the_sweep_skips_an_entry_it_cannot_remove(sweep_root, monkeypatch):
    entry = _entry(sweep_root)

    def boom(_path):
        raise PermissionError("denied")

    boom.avoids_symlink_attacks = True
    monkeypatch.setattr(sandbox.shutil, "rmtree", boom)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert entry.exists()


def test_the_sweep_stops_before_removing_when_asked(sweep_root):
    entry = _entry(sweep_root)
    answers = iter([False, True])
    assert sandbox.sweep_turn_tmpdirs(
        14, apply=True, stopping=lambda: next(answers)
    ) == (0, 0)
    assert entry.exists()


# --- a turn that starts while the sweep runs --------------------------------


def _turn_starts_after_the_walk(monkeypatch, *, then=None):
    """Wrap the tree walk: the first walk (the age check) returns the old
    age, then a turn touches the marker, as `ensure_turn_tmpdir` does at the
    start of a turn. `then` runs on the second walk, after the set-aside."""
    real = sandbox._turn_tmp_tree
    walks = []

    def walk(path):
        result = real(path)
        walks.append(path)
        if len(walks) == 1:
            os.utime(path / sandbox._TURN_TMP_MARKER)
        elif then is not None:
            then()
        return result if len(walks) == 1 else real(path)

    monkeypatch.setattr(sandbox, "_turn_tmp_tree", walk)
    return walks


def test_a_turn_starting_during_the_sweep_keeps_its_directory(sweep_root, monkeypatch):
    entry = _entry(sweep_root)
    _turn_starts_after_the_walk(monkeypatch)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert (entry / "deep" / "file").read_bytes() == b"x" * 10
    assert [p.name for p in sweep_root.iterdir()] == [entry.name]


def test_a_turn_that_recreates_the_path_keeps_its_new_directory(
    sweep_root, monkeypatch
):
    """The old directory is set aside first; a turn starting then makes a
    fresh one at the same path, and only the old one is removed."""
    entry = _entry(sweep_root)
    real = sandbox._turn_tmp_tree
    walks = []

    def walk(path):
        walks.append(path)
        if len(walks) == 2:
            entry.mkdir(mode=0o700)  # the new turn's ensure_turn_tmpdir
        return real(path)

    monkeypatch.setattr(sandbox, "_turn_tmp_tree", walk)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (1, 10)
    assert entry.is_dir() and not any(entry.iterdir())
    assert [p.name for p in sweep_root.iterdir()] == [entry.name]


def test_a_fresh_directory_that_cannot_go_back_is_kept_aside(
    sweep_root, monkeypatch, caplog
):
    entry = _entry(sweep_root)
    _turn_starts_after_the_walk(monkeypatch, then=lambda: entry.mkdir(mode=0o700))
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    # The aside name carries a random suffix, so a planted fixed name
    # cannot block the rename.
    (aside,) = sweep_root.glob(f".cotf-sweep-{entry.name}-*")
    assert (aside / "deep" / "file").read_bytes() == b"x" * 10
    assert "kept aside" in caplog.text


def test_a_leftover_set_aside_directory_no_longer_blocks_the_entry(sweep_root):
    """The aside name used to be fixed, so one planted
    `.cotf-sweep-cotf-<hash>` vetoed that chat's sweep forever. The
    random suffix routes around it; the leftover itself is fresh and
    loose-moded, so it is left alone."""
    entry = _entry(sweep_root)
    leftover = sweep_root / f".cotf-sweep-{entry.name}"
    (leftover / "old").mkdir(parents=True)
    assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (1, 10)
    assert not entry.exists() and leftover.exists()


def test_an_aside_directory_it_cannot_reread_goes_back(sweep_root, monkeypatch, caplog):
    entry = _entry(sweep_root)
    real = sandbox._turn_tmp_tree
    walks = []

    def walk(path):
        walks.append(path)
        if len(walks) == 2:
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(sandbox, "_turn_tmp_tree", walk)
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        assert sandbox.sweep_turn_tmpdirs(14, apply=True) == (0, 0)
    assert (entry / "deep" / "file").exists()
    assert "cannot re-read" in caplog.text


def test_concurrent_ensures_of_one_turn_tmpdir_all_succeed(tmp_path, tmp_root):
    """Same race as the scratch marker: concurrent O_CREAT of the marker on
    APFS could fail with ENOENT and refuse the turn."""
    from tests.test_scratch import _all_at_once

    for trial in range(50):
        workspace = tmp_path / f"ws{trial}"
        workspace.mkdir()
        assert _all_at_once(partial(sandbox.ensure_turn_tmpdir, workspace)) == []

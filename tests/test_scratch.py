"""Per-chat scratch directories: where a turn puts large working trees.

A workspace the jail must scan for nested repositories cannot hold cloned source,
snapshots and test environments, because the scan refuses a tree over 4,096
directories. The scratch directory keeps the two properties the agents used the
workspace for, private to the chat and kept between turns, outside the scan.
"""

from __future__ import annotations

import os
import re
import stat
from functools import partial
from pathlib import Path

import pytest

from claude_on_the_fly import agent, cron, sandbox, sandbox_macos, scratch

DAY = 86400


def _old(path: Path, days: float = 30) -> None:
    when = os.path.getmtime(path) - days * DAY
    os.utime(path, (when, when), follow_symlinks=False)


# --- where a chat's scratch directory is ---


def test_a_workspace_maps_to_the_same_path_under_scratch(tmp_path):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    assert (
        scratch.directory_for(workspace, data)
        == data / "scratch" / "slack" / "dm" / "U1"
    )


def test_a_directory_outside_the_workspaces_has_no_scratch(tmp_path):
    """The jail's own probes and tests run in arbitrary directories. Mapping those
    would put a scratch directory next to nothing, so there is none."""
    data = tmp_path / "data"
    (data / "workspaces").mkdir(parents=True)
    assert scratch.directory_for(tmp_path / "elsewhere", data) is None
    assert scratch.directory_for(data / "workspaces", data) is None


def test_the_mapping_resolves_symlinks(tmp_path):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(workspace)
    assert scratch.directory_for(link, data) == data.resolve() / "scratch/slack/dm/U1"


def test_ensure_creates_a_private_directory_and_marks_its_use(tmp_path):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    made = scratch.ensure(workspace, data)
    assert made == data.resolve() / "scratch/slack/dm/U1"
    assert stat.S_IMODE(made.stat().st_mode) == 0o700
    marker = made / scratch.MARKER
    assert marker.is_file()
    _old(marker)
    stale = marker.stat().st_mtime
    assert scratch.ensure(workspace, data) == made
    assert marker.stat().st_mtime > stale


def test_ensure_outside_the_workspaces_creates_nothing(tmp_path):
    data = tmp_path / "data"
    (data / "workspaces").mkdir(parents=True)
    assert scratch.ensure(tmp_path / "elsewhere", data) is None
    assert not (data / "scratch").exists()


# --- the turn's environment ---


def test_an_unsandboxed_turn_is_told_its_scratch_directory(monkeypatch):
    """Off, with no overrides, `agent_env()` returns None so the spawn inherits.
    Given a workspace, it has to return the variable, or the instruction to use
    `$COTF_SCRATCH` points every unjailed chat at an empty string."""
    monkeypatch.setenv("COTF_SANDBOX", "off")
    workspace = agent.DATA_DIR / "workspaces" / "slack" / "dm" / "U9"
    workspace.mkdir(parents=True, exist_ok=True)
    assert sandbox.agent_env() is None
    env = sandbox.agent_env(workspace=workspace)
    assert env is not None
    assert env[scratch.ENV] == str(agent.DATA_DIR.resolve() / "scratch/slack/dm/U9")
    assert env["PATH"] == os.environ["PATH"]


def test_a_sandboxed_turn_is_told_its_scratch_directory(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    workspace = agent.DATA_DIR / "workspaces" / "slack" / "dm" / "U8"
    workspace.mkdir(parents=True, exist_ok=True)
    env = sandbox.agent_env(workspace=workspace)
    assert env is not None
    assert env[scratch.ENV].endswith("scratch/slack/dm/U8")


def test_a_turn_outside_the_workspaces_gets_no_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    env = sandbox.agent_env(workspace=tmp_path)
    assert env is not None
    assert scratch.ENV not in env


# --- the jails ---


def test_the_linux_jail_grants_this_chats_scratch_and_no_other(tmp_path):
    workspace = agent.DATA_DIR / "workspaces" / "slack" / "dm" / "U7-grant"
    workspace.mkdir(parents=True, exist_ok=True)
    # `wrap` ensures before it computes grants; before that, the read-only
    # grant computation (guidance, audit) reports no scratch rather than
    # naming a directory that is not there.
    assert not any(
        path.is_relative_to(agent.DATA_DIR.resolve() / "scratch")
        for path in sandbox._linux_grants(workspace)["read_write"]
    )
    scratch.ensure(workspace)
    grants = sandbox._linux_grants(workspace)
    own = agent.DATA_DIR.resolve() / "scratch/slack/dm/U7-grant"
    assert own in grants["read_write"]
    assert not any(
        path != own and path.is_relative_to(agent.DATA_DIR.resolve() / "scratch")
        for path in grants["read_write"]
    )


def test_the_seatbelt_argv_names_the_scratch_directory(tmp_path):
    argv = _jail_argv(tmp_path, scratch=tmp_path / "scratch-here")
    assert f"_SCRATCH_DIR={tmp_path / 'scratch-here'}" in argv


def test_without_a_scratch_directory_the_parameter_grants_nothing_new(tmp_path):
    """The profile always references the parameter, so it always needs a value.
    Not the project itself: a write allow of the project placed below its write
    denies re-opens `.git/hooks` (the _CODEX_HOME finding). A name that does not
    exist is inert wherever the rule sits."""
    argv = _jail_argv(tmp_path, scratch=None)
    filler = tmp_path / "project" / ".cotf-unused-scratch"
    assert f"_SCRATCH_DIR={filler}" in argv
    assert not filler.exists()


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_both_seatbelt_bases_grant_writes_to_the_scratch_directory(profile):
    text = profile.read_text()
    assert '(allow file-write* (subpath (param "_SCRATCH_DIR")))' in text


def test_deny_most_also_grants_reads_of_the_scratch_directory():
    """deny-most makes $HOME opaque, so a write grant alone leaves a tree the agent
    can create but not list. The allow-reads base reads it already."""
    text = sandbox._DENY_MOST_PROFILE.read_text()
    assert '(allow file-read* (subpath (param "_SCRATCH_DIR")))' in text


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_no_write_deny_covering_scratch_comes_after_its_grant(profile):
    """SBPL is last-match-wins. A later deny of the whole data dir, or of
    `scratch/`, would cancel the grant. Narrower data-dir denies placed last on
    purpose, such as `state/`, do not cover it."""
    text = profile.read_text()
    grant = text.index('(allow file-write* (subpath (param "_SCRATCH_DIR")))')
    later = text[grant:]
    covering = re.findall(
        r'\(deny file-write\*[^\n]*\(param "_DATA_DIR"\)(?: "(?:/scratch[^"]*)?")?\)\)',
        later,
    )
    assert covering == []
    assert "/scratch" not in "".join(
        line for line in later.splitlines() if line.startswith("(deny file-write")
    )


def _jail_argv(tmp_path: Path, *, scratch: Path | None) -> list[str]:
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
        scratch=scratch,
    )


# --- the sweep ---


def _chat(data: Path, name: str = "U1") -> Path:
    workspace = data / "workspaces" / "slack" / "dm" / name
    workspace.mkdir(parents=True, exist_ok=True)
    made = scratch.ensure(workspace, data)
    assert made is not None
    return made


def test_the_sweep_removes_an_entry_unused_for_the_retention_period(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    old = root / "clone"
    (old / "src").mkdir(parents=True)
    (old / "src" / "a.py").write_text("x" * 10)
    for path in (old / "src" / "a.py", old / "src", old):
        _old(path)
    fresh = root / "today"
    fresh.mkdir()
    assert scratch.sweep(data, 14, apply=True) == (1, 10)
    assert not old.exists()
    assert fresh.exists()
    assert (root / scratch.MARKER).exists()


def test_one_recent_file_deep_inside_keeps_the_whole_entry(tmp_path):
    """A long-lived clone is used by touching one file in it. Judging the entry
    by its own mtime would delete the tree under an agent still working in it."""
    data = tmp_path / "data"
    root = _chat(data)
    clone = root / "clone"
    (clone / "deep" / "deeper").mkdir(parents=True)
    (clone / "deep" / "deeper" / "edited.py").write_text("x")
    for path in (clone / "deep" / "deeper", clone / "deep", clone):
        _old(path)
    assert scratch.sweep(data, 14, apply=True) == (0, 0)
    assert (clone / "deep" / "deeper" / "edited.py").exists()


def test_the_sweep_removes_a_symlink_entry_and_never_what_it_points_at(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    _old(outside / "keep.txt")
    _old(outside)
    link = root / "link"
    link.symlink_to(outside)
    _old(link)
    assert scratch.sweep(data, 14, apply=True) == (1, 0)
    assert not link.is_symlink()
    assert (outside / "keep.txt").exists()


def test_a_symlink_inside_an_entry_is_removed_not_followed(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    outside = tmp_path / "precious"
    outside.mkdir()
    (outside / "keep.txt").write_text("x")
    entry = root / "clone"
    entry.mkdir()
    (entry / "into").symlink_to(outside)
    for path in (entry / "into", entry):
        _old(path)
    assert scratch.sweep(data, 14, apply=True) == (1, 0)
    assert not entry.exists()
    assert (outside / "keep.txt").exists()


def test_a_dry_run_counts_and_removes_nothing(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    old = root / "old.tar"
    old.write_text("x" * 7)
    _old(old)
    assert scratch.sweep(data, 14) == (1, 7)
    assert old.exists()


def test_an_unused_chat_directory_is_removed_once_empty(tmp_path):
    """Every cron and job run has its own workspace, so its scratch directory is
    never used again. Leaving the empty directories would grow without bound."""
    data = tmp_path / "data"
    root = _chat(data)
    _old(root / scratch.MARKER)
    assert scratch.sweep(data, 14, apply=True) == (0, 0)
    assert not root.exists()
    assert (data / "scratch").exists()


def test_a_chat_directory_in_use_is_kept_even_when_empty(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    assert scratch.sweep(data, 14, apply=True) == (0, 0)
    assert root.exists()


def test_the_sweep_stops_when_asked(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    old = root / "old"
    old.write_text("x")
    _old(old)
    assert scratch.sweep(data, 14, apply=True, stopping=lambda: True) == (0, 0)
    assert old.exists()


def test_the_sweep_refuses_a_scratch_root_that_is_a_symlink(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    (data / "scratch").symlink_to(tmp_path)
    with pytest.raises(ValueError, match="symlink"):
        scratch.sweep(data, 14, apply=True)


def test_the_sweep_refuses_where_rmtree_would_follow_symlinks(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _chat(data)
    monkeypatch.setattr(scratch.shutil.rmtree, "avoids_symlink_attacks", False)
    with pytest.raises(RuntimeError, match="symlink"):
        scratch.sweep(data, 14, apply=True)


def test_the_sweep_needs_a_positive_age(tmp_path):
    with pytest.raises(ValueError):
        scratch.sweep(tmp_path, 0)


def test_no_scratch_directory_yet_is_nothing_to_do(tmp_path):
    assert scratch.sweep(tmp_path, 14, apply=True) == (0, 0)


def test_a_directory_without_the_marker_is_left_alone(tmp_path):
    """Only directories `ensure` made are swept. Anything else under scratch/
    is not cotf's to judge."""
    data = tmp_path / "data"
    stray = data / "scratch" / "someone-elses"
    stray.mkdir(parents=True)
    (stray / "file").write_text("x")
    _old(stray / "file")
    assert scratch.sweep(data, 14, apply=True) == (0, 0)
    assert (stray / "file").exists()


# --- the daily cron entry ---


def _cron(tmp_path: Path, text: str) -> list[cron.CronEntry]:
    path = tmp_path / "cron.yaml"
    path.write_text(text)
    return cron.load_config(path)


_ONE = "entries:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n"


def test_the_scratch_sweep_is_on_by_default(tmp_path):
    entries = _cron(tmp_path, _ONE)
    sweeps = {e.name: e for e in entries if e.kind == "retention"}
    assert sweeps["scratch-retention"].retention_days == 14
    assert sweeps["scratch-retention"].retention_target == "scratch"
    assert sweeps["workspace-retention"].retention_target == "workspaces"


def test_zero_turns_the_scratch_sweep_off_and_leaves_the_workspace_sweep(tmp_path):
    entries = _cron(tmp_path, "scratch_retention_days: 0\n" + _ONE)
    assert [e.name for e in entries] == ["a", "workspace-retention"]


def test_the_two_sweeps_are_set_independently(tmp_path):
    entries = _cron(
        tmp_path, "workspace_retention_days: 0\nscratch_retention_days: 3\n" + _ONE
    )
    # With the workspace sweep off, the inbox trim still runs.
    assert [(e.name, e.retention_days) for e in entries] == [
        ("a", None),
        ("inbox-trim", 0),
        ("scratch-retention", 3),
    ]


def test_a_config_with_only_the_scratch_key_is_valid(tmp_path):
    entries = _cron(tmp_path, "scratch_retention_days: 5\n")
    assert [e.name for e in entries] == ["workspace-retention", "scratch-retention"]


def test_an_entry_named_like_the_scratch_sweep_names_the_opt_out(tmp_path):
    with pytest.raises(ValueError, match="scratch_retention_days: 0"):
        _cron(
            tmp_path,
            "entries:\n  - name: scratch-retention\n    cron: '* * * * *'\n"
            "    command: date\n",
        )


def test_an_unknown_root_key_names_the_scratch_key(tmp_path):
    with pytest.raises(ValueError, match="scratch_retention_days"):
        _cron(tmp_path, "scratch_retention: 3\n" + _ONE)


async def test_the_engine_runs_the_scratch_sweep(tmp_path, monkeypatch):
    import asyncio

    from claude_on_the_fly.tui.state import _job_preview
    from tests.test_cron import WHEN, daemon

    config = tmp_path / "cron.yaml"
    config.write_text("workspace_retention_days: 0\nscratch_retention_days: 2\n")
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    root = _chat(tmp_path)
    old = root / "old"
    old.write_text("x")
    _old(old)
    engine = daemon(tmp_path, config)
    engine.reload()
    job = engine._state["scratch-retention"].entry
    assert "scratch" in _job_preview(job) and "2 days" in _job_preview(job)
    await engine._fire(job, WHEN)
    await asyncio.gather(*engine._command_tasks)
    assert not old.exists()


def test_the_sweep_stops_between_entries_of_one_chat(tmp_path):
    """A stop during a large chat ends the sweep there, not after the chat."""
    data = tmp_path / "data"
    root = _chat(data)
    for name in ("a", "b"):
        (root / name).write_text("x")
        _old(root / name)
    answers = iter([False, False, True])
    assert scratch.sweep(data, 14, apply=True, stopping=lambda: next(answers)) == (1, 1)
    assert not (root / "a").exists()
    assert (root / "b").exists()


def test_the_sweep_never_crosses_onto_another_device(tmp_path):
    """A mount inside scratch/ is not cotf's to empty."""
    data = tmp_path / "data"
    root = _chat(data)
    assert scratch._chat_directories(root.parent, root.stat().st_dev) == [root]
    assert scratch._chat_directories(root.parent, -1) == []


# --- planted symlinks: ensure and the grant paths refuse ---


def _victim(tmp_path: Path) -> Path:
    """A directory a planted link points at, with state ensure must not touch."""
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("x")
    (victim / scratch.MARKER).write_text("")
    victim.chmod(0o755)
    _old(victim / scratch.MARKER)
    return victim


@pytest.mark.parametrize("planted", ["scratch", "slack", "dm", "U1"])
def test_ensure_refuses_a_symlink_at_any_component(tmp_path, planted):
    """mkdir/chmod/touch by path all follow the link: the victim would be
    chmodded, marked, and then granted to the chat. Every component of
    scratch/slack/dm/U1 is walked without following links instead."""
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    victim = _victim(tmp_path)
    marker_mtime = (victim / scratch.MARKER).stat().st_mtime
    parts = ["scratch", "slack", "dm", "U1"]
    parent = data
    for part in parts[: parts.index(planted)]:
        parent = parent / part
        parent.mkdir()
    (parent / planted).symlink_to(victim)
    with pytest.raises(scratch.ScratchRefused, match="Remove it and retry"):
        scratch.ensure(workspace, data)
    assert stat.S_IMODE(victim.stat().st_mode) == 0o755
    assert (victim / scratch.MARKER).stat().st_mtime == marker_mtime
    assert (victim / "keep.txt").exists()


def test_ensure_refuses_a_file_where_the_leaf_belongs(tmp_path):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    leaf = data / "scratch" / "slack" / "dm" / "U1"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("x")
    with pytest.raises(scratch.ScratchRefused, match="Remove it and retry"):
        scratch.ensure(workspace, data)
    assert leaf.read_text() == "x"


@pytest.mark.parametrize("shape", ["link", "directory", "fifo"])
def test_ensure_refuses_a_marker_that_is_not_our_file(tmp_path, shape):
    """The marker is touched every turn; a link would touch its target, a
    fifo would block a plain open. Neither may pass or hang."""
    data = tmp_path / "data"
    root = _chat(data)
    marker = root / scratch.MARKER
    marker.unlink()
    victim_file = tmp_path / "victim-file"
    victim_file.write_text("x")
    _old(victim_file)
    if shape == "link":
        marker.symlink_to(victim_file)
    elif shape == "directory":
        marker.mkdir()
    else:
        os.mkfifo(marker)
    with pytest.raises(scratch.ScratchRefused, match="Remove it and retry"):
        scratch.ensure(data / "workspaces" / "slack" / "dm" / "U1", data)
    assert victim_file.stat().st_mtime < os.path.getmtime(root)


def test_ensure_tightens_every_loose_component(tmp_path):
    data = tmp_path / "data"
    root = _chat(data)
    for path in (root, root.parent, root.parent.parent, root.parent.parent.parent):
        path.chmod(0o755)
    scratch.ensure(data / "workspaces" / "slack" / "dm" / "U1", data)
    for path in (root, root.parent, root.parent.parent, root.parent.parent.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o700


def test_ensure_refuses_another_users_directory(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _chat(data)
    real_uid = os.getuid()
    monkeypatch.setattr(scratch.os, "getuid", lambda: real_uid + 1)
    with pytest.raises(scratch.ScratchRefused, match="owned by uid"):
        scratch.ensure(data / "workspaces" / "slack" / "dm" / "U1", data)


def test_check_reports_absence_without_creating_anything(tmp_path):
    """Guidance and audit describe grants before ensure runs: absence is
    None, not a refusal, and check creates nothing."""
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    assert scratch.check(workspace, data) is None
    assert not (data / "scratch").exists()
    with pytest.raises(scratch.ScratchRefused, match="missing"):
        scratch.check(workspace, data, require=True)
    made = scratch.ensure(workspace, data)
    assert scratch.check(workspace, data) == made
    assert scratch.check(workspace, data, require=True) == made
    assert scratch.check(tmp_path / "elsewhere", data) is None


def test_check_refuses_a_planted_leaf_without_touching_it(tmp_path):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    victim = _victim(tmp_path)
    leaf = data / "scratch" / "slack" / "dm" / "U1"
    leaf.parent.mkdir(parents=True)
    leaf.symlink_to(victim)
    with pytest.raises(scratch.ScratchRefused, match="symlink"):
        scratch.check(workspace, data)
    assert stat.S_IMODE(victim.stat().st_mode) == 0o755


def test_the_linux_grants_refuse_a_planted_scratch_leaf(tmp_path):
    """The grant end of the same plant: naming the leaf would bind the
    victim read-write into the jail."""
    import shutil

    workspace = agent.DATA_DIR / "workspaces" / "slack" / "dm" / "U-plant-grant"
    workspace.mkdir(parents=True, exist_ok=True)
    made = scratch.ensure(workspace)
    assert made is not None
    victim = _victim(tmp_path)
    shutil.rmtree(made)
    made.symlink_to(victim)
    try:
        with pytest.raises(scratch.ScratchRefused, match="symlink"):
            sandbox._linux_grants(workspace)
    finally:
        made.unlink()


def test_check_refuses_a_file_and_a_foreign_directory(tmp_path, monkeypatch):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    leaf = data / "scratch" / "slack" / "dm" / "U1"
    leaf.parent.mkdir(parents=True)
    leaf.write_text("x")
    with pytest.raises(scratch.ScratchRefused, match="not a directory"):
        scratch.check(workspace, data)
    leaf.unlink()
    scratch.ensure(workspace, data)
    real_uid = os.getuid()
    monkeypatch.setattr(scratch.os, "getuid", lambda: real_uid + 1)
    with pytest.raises(scratch.ScratchRefused, match="owned by uid"):
        scratch.check(workspace, data)


def test_check_refuses_a_component_it_cannot_inspect(tmp_path, monkeypatch):
    data = tmp_path / "data"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    scratch.ensure(workspace, data)
    real_lstat = Path.lstat

    def guarded(self):
        if self.name == "slack":
            raise PermissionError("denied")
        return real_lstat(self)

    monkeypatch.setattr(Path, "lstat", guarded)
    with pytest.raises(scratch.ScratchRefused, match="cannot be inspected"):
        scratch.check(workspace, data)


def test_ensure_refuses_another_users_marker(tmp_path, monkeypatch):
    data = tmp_path / "data"
    _chat(data)
    real_fstat = os.fstat

    class Foreign:
        def __init__(self, info):
            self.st_mode = info.st_mode
            self.st_uid = info.st_uid + 1

    def fstat(fd):
        info = real_fstat(fd)
        return Foreign(info) if stat.S_ISREG(info.st_mode) else info

    monkeypatch.setattr(scratch.os, "fstat", fstat)
    with pytest.raises(scratch.ScratchRefused, match="regular file"):
        scratch.ensure(data / "workspaces" / "slack" / "dm" / "U1", data)


# --- concurrent ensures ------------------------------------------------------


def _all_at_once(call, workers: int = 4) -> list[BaseException]:
    """Run `call` in `workers` threads released together; their errors."""
    import threading

    gate = threading.Barrier(workers)
    errors: list[BaseException] = []

    def run() -> None:
        gate.wait()
        try:
            call()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run) for _ in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return errors


def test_concurrent_ensures_of_one_chat_all_succeed(tmp_path):
    """`wrap_async` runs up to four wraps at once, so a cron job and a chat
    turn can ensure the same scratch together. On APFS, concurrent
    open(O_CREAT) of one new name can fail with ENOENT, which read as a
    planted marker and refused the turn (about 1 in 10 on macOS 27)."""
    for trial in range(50):
        data = tmp_path / f"data{trial}"
        workspace = data / "workspaces" / "slack" / "dm" / "U1"
        workspace.mkdir(parents=True)
        assert _all_at_once(partial(scratch.ensure, workspace, data)) == []


def test_a_marker_someone_else_creates_first_is_opened(tmp_path, monkeypatch):
    """The open-or-create sequence: missing on the first open, created by a
    concurrent caller before our exclusive create, then opened as theirs."""
    real_open = os.open
    seen: list[str] = []

    def racing_open(path, flags, *args, **kwargs):
        if flags & os.O_EXCL:
            seen.append("exclusive")
            real_open(path, os.O_WRONLY | os.O_CREAT, 0o600, **kwargs)  # them
            raise FileExistsError(path)
        seen.append("existing")
        return real_open(path, flags, *args, **kwargs)

    folder = tmp_path / "chat"
    folder.mkdir()
    dir_fd = os.open(folder, os.O_RDONLY)
    monkeypatch.setattr(scratch.os, "open", racing_open)
    try:
        os.close(scratch.open_marker("m", dir_fd=dir_fd))
    finally:
        os.close(dir_fd)
    assert seen == ["existing", "exclusive", "existing"]
    assert (folder / "m").is_file()


def test_a_marker_that_keeps_vanishing_gives_up(tmp_path, monkeypatch):
    def vanishing(path, flags, *args, **kwargs):
        raise FileExistsError(path) if flags & os.O_EXCL else FileNotFoundError(path)

    monkeypatch.setattr(scratch.os, "open", vanishing)
    with pytest.raises(FileNotFoundError):
        scratch.open_marker(tmp_path / "m")

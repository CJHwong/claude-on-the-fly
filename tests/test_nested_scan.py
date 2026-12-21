"""The nested-repository scans: same answers as before, no folder cap, faster.

`_nested_project_denies` and `_write_grant_protected` walk a whole tree before a
jailed turn. They used to call stat on every protected name in every folder and
refused a tree over 4,096 folders. The reference copies below are the code they
replaced, minus the cap, so the rewrite is pinned to its old answers.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
import time
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox


# The reference copies are the pre-casefold code, so the equivalence tests
# below pin exact-case trees only. Capitalised variants (.GIT, .MCP.JSON,
# .Claude/SETTINGS.JSON) are new behaviour, covered by the dedicated tests
# at the end of this file rather than by the reference.
def _reference_nested(project: Path) -> tuple[list[Path], list[Path], list[Path]]:
    denied: list[Path] = []
    denied_dirs: list[Path] = []
    pins: list[Path] = []
    claude_dir = project / ".claude"
    if claude_dir.is_dir() and not claude_dir.is_symlink():
        denied += sorted(
            path
            for path in claude_dir.glob("settings*.json")
            if path.name not in ("settings.json", "settings.local.json")
            and not path.is_symlink()
        )
    for parent, dirnames, _filenames in os.walk(project, followlinks=False):
        here = Path(parent)
        dirnames[:] = [
            name
            for name in dirnames
            if name not in sandbox._NESTED_SCAN_PRUNED
            and name != ".git"
            and not (here / name).is_symlink()
        ]
        if here == project:
            continue
        dot_git = here / ".git"
        if dot_git.is_dir() and not dot_git.is_symlink():
            denied += [dot_git / "hooks", dot_git / "config"]
            denied_dirs.append(dot_git / "hooks")
            pins.append(dot_git)
        elif dot_git.exists():
            denied.append(dot_git)
        for name in sandbox._PROJECT_WRITE_DENIES:
            if name.startswith(".git/"):
                continue
            candidate = here / name
            if candidate.exists() and not candidate.is_symlink():
                denied.append(candidate)
                if name in sandbox._PROJECT_WRITE_DENY_DIRS:
                    denied_dirs.append(candidate)
        nested_claude = here / ".claude"
        if nested_claude.is_dir() and not nested_claude.is_symlink():
            denied += sorted(
                path
                for path in nested_claude.glob("settings*.json")
                if not path.is_symlink() and path not in denied
            )
    return denied, denied_dirs, pins


def _reference_grant(granted: list[str]) -> list[Path]:
    roots = [Path(path) for path in granted]
    candidates = sandbox._data_dir_link_targets()
    for root in roots:
        if not root.is_dir():
            candidates += [root / name for name in sandbox._GRANT_PROTECTED_NAMES]
            continue
        for parent, dirnames, _filenames in os.walk(root, followlinks=False):
            here = Path(parent)
            dirnames[:] = [
                name
                for name in dirnames
                if name not in sandbox._NESTED_SCAN_PRUNED
                and name != ".git"
                and not (here / name).is_symlink()
            ]
            candidates += [here / name for name in sandbox._GRANT_PROTECTED_NAMES]
            claude_dir = here / ".claude"
            if claude_dir.is_dir() and not claude_dir.is_symlink():
                candidates += sorted(
                    path
                    for path in claude_dir.glob("settings*.json")
                    if not path.is_symlink()
                )
    protected: list[Path] = []
    for path in candidates:
        if path in roots or path in protected or not path.exists():
            continue
        if any(path.is_relative_to(root) for root in roots):
            protected.append(path)
    return protected


def _every_case(root: Path, outside: Path) -> Path:
    """A tree holding each shape the scans distinguish."""
    outside.mkdir(parents=True, exist_ok=True)
    (outside / "target").mkdir(exist_ok=True)
    (outside / "file").write_text("x")
    files = {
        ".claude/settings.json": "{}",
        ".claude/settings-extra.json": "{}",
        ".bashrc": "x",
        "repo/.git/hooks/pre-commit": "x",
        "repo/.git/config": "x",
        "repo/.mcp.json": "{}",
        "repo/deep/er/.zshrc": "x",
        "repo/deep/er/.claude/settings.json": "{}",
        "repo/deep/er/.claude/settings-local2.json": "{}",
        "worktree/.git": "gitdir: ../elsewhere\n",
        "plain/.gitconfig": "x",
        "plain/.envrc": "x",
        "plain/.vscode/tasks.json": "{}",
        "plain/.idea/workspace.xml": "x",
        "plain/.claude/skills/s/SKILL.md": "x",
        "plain/.codex/config.toml": "x",
        "node_modules/hidden/.git/config": "x",
        ".venv/lib/.bashrc": "x",
        "files-named-like-dirs/.vscode": "a file, not a folder",
    }
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    (root / "plain/.claude/settings-link.json").symlink_to(outside / "file")
    (root / "linked-dir").symlink_to(outside / "target")
    (root / "links").mkdir()
    (root / "links/.mcp.json").symlink_to(outside / "file")
    (root / "links/.git").symlink_to(outside / "target")
    (root / "dangling").mkdir()
    (root / "dangling/.git").symlink_to(outside / "missing")
    (root / "dangling/.bashrc").symlink_to(outside / "missing")
    return root


def test_the_workspace_scan_gives_the_old_answers(tmp_path):
    project = _every_case(tmp_path / "ws", tmp_path / "outside")
    assert sandbox._nested_project_denies(project) == _reference_nested(project)


def test_the_write_grant_scan_gives_the_old_answers(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_data_dir_link_targets", lambda: [])
    root = _every_case(tmp_path / "grant", tmp_path / "outside")
    missing = tmp_path / "not-there"
    granted = [str(root), str(missing)]
    assert sandbox._write_grant_protected(granted) == _reference_grant(granted)


def _wide(root: Path, count: int) -> None:
    for index in range(count):
        (root / f"d{index // 100}" / f"e{index}").mkdir(parents=True)


def test_a_workspace_past_the_old_cap_is_scanned_to_the_end(tmp_path):
    """The repository sits after more than 4,096 folders. The old scan refused the
    whole workspace; the new one protects it."""
    project = tmp_path / "ws"
    _wide(project, 4200)
    (project / "zz-last/.git/hooks").mkdir(parents=True)
    _denied, denied_dirs, pins = sandbox._nested_project_denies(project)
    assert pins == [project / "zz-last/.git"]
    assert project / "zz-last/.git/hooks" in denied_dirs


def test_a_write_grant_past_the_old_cap_is_scanned_to_the_end(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_data_dir_link_targets", lambda: [])
    root = tmp_path / "grant"
    _wide(root, 4200)
    (root / "zz-last").mkdir()
    (root / "zz-last/.bashrc").write_text("x")
    assert sandbox._write_grant_protected([str(root)]) == [root / "zz-last/.bashrc"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a chmod-0 folder regardless")
def test_an_unreadable_folder_is_skipped_as_before(tmp_path):
    project = tmp_path / "ws"
    locked = project / "locked"
    (locked / "repo/.git/hooks").mkdir(parents=True)
    locked.chmod(0)
    try:
        assert sandbox._nested_project_denies(project) == ([], [], [])
    finally:
        locked.chmod(0o755)


def test_a_slow_scan_is_logged_with_its_size(tmp_path, monkeypatch, caplog):
    """No cap any more, so a huge workspace shows up in the log, not as a refusal."""
    project = tmp_path / "ws"
    (project / "a").mkdir(parents=True)
    clock = iter([0.0, sandbox._NESTED_SCAN_SLOW_S + 1])
    monkeypatch.setattr(sandbox.time, "monotonic", lambda: next(clock))
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.sandbox"):
        sandbox._nested_project_denies(project)
    assert "2 directories" in caplog.text
    assert "COTF_SCRATCH" in caplog.text


def test_a_fast_scan_logs_nothing(tmp_path, caplog):
    project = tmp_path / "ws"
    (project / "a").mkdir(parents=True)
    with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.sandbox"):
        sandbox._nested_project_denies(project)
    assert caplog.text == ""


def test_an_entry_that_cannot_be_typed_counts_as_absent():
    """A folder removed between the listing and the type check is not entered."""

    class Vanished:
        def is_dir(self, *, follow_symlinks: bool = True) -> bool:
            raise FileNotFoundError

    assert sandbox._real_dir(Vanished()) is False  # ty: ignore[invalid-argument-type]


# --- capitalised variants: APFS folds case, the scan must too ---


def _write(root: Path, name: str, body: str = "x") -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    return path


def test_a_capitalised_nested_repository_is_denied_and_pinned(tmp_path):
    """On APFS `sub/.GIT` is the repository git opens in `sub`; denying a
    `.git` that is not there would leave its hooks writable. The actual
    spelling is denied and pinned, and the scan enters `.GIT` to find the
    real repository in its modules."""
    project = tmp_path / "ws"
    _write(project, "sub/.GIT/hooks/pre-commit")
    _write(project, "sub/.GIT/config")
    _write(project, "sub/.GIT/modules/inner/.git/hooks/pre-commit")
    _write(project, "sub/.GIT/modules/inner/.git/config")
    denied, denied_dirs, pins = sandbox._nested_project_denies(project)
    assert project / "sub/.GIT/hooks" in denied
    assert project / "sub/.GIT/config" in denied
    assert project / "sub/.GIT/hooks" in denied_dirs
    assert project / "sub/.GIT" in pins
    inner = project / "sub/.GIT/modules/inner/.git"
    assert inner / "hooks" in denied
    assert inner in pins


def _folds_case(folder: Path) -> bool:
    """Whether `folder`'s filesystem treats `a` and `A` as one name (APFS
    and HFS+ by default). Probed, not inferred from the OS name."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "case-probe").touch()
    return (folder / "CASE-PROBE").exists()


def test_git_and_its_capitalised_twin_are_both_protected(tmp_path):
    """On a case-sensitive filesystem they are two repositories; keying the
    listing by folded name must not keep only one of them."""
    if _folds_case(tmp_path):
        pytest.skip("this filesystem folds case: .git and .GIT are one folder")
    project = tmp_path / "ws"
    _write(project, "sub/.git/hooks/pre-commit")
    _write(project, "sub/.GIT/hooks/pre-commit")
    denied, _dirs, pins = sandbox._nested_project_denies(project)
    assert project / "sub/.git/hooks" in denied
    assert project / "sub/.GIT/hooks" in denied
    assert project / "sub/.git" in pins
    assert project / "sub/.GIT" in pins


def test_capitalised_project_deny_names_are_denied(tmp_path):
    project = tmp_path / "ws"
    _write(project, "sub/.MCP.JSON", "{}")
    _write(project, "sub/.Claude/SETTINGS.JSON", "{}")
    _write(project, "sub/.Claude/Settings-Extra.JSON", "{}")
    # Its own parent: on a case-folding filesystem `.claude` under `sub/`
    # would be the `.Claude` above, listed by that spelling.
    _write(project, "other/.claude/SETTINGS.LOCAL.JSON", "{}")
    denied, _dirs, _pins = sandbox._nested_project_denies(project)
    assert project / "sub/.MCP.JSON" in denied
    assert project / "sub/.Claude/SETTINGS.JSON" in denied
    assert project / "sub/.Claude/Settings-Extra.JSON" in denied
    assert project / "other/.claude/SETTINGS.LOCAL.JSON" in denied


def test_root_capitalised_variants_are_denied_without_duplicating_the_root(
    tmp_path,
):
    """The canonical root names are denied by `_project_write_denies`; a
    variant that exists at the root needs its own deny under its actual
    spelling, and the canonical paths must not be named again here."""
    project = tmp_path / "ws"
    _write(project, ".GIT/hooks/pre-commit")
    _write(project, ".GIT/config")
    _write(project, ".MCP.JSON", "{}")
    _write(project, ".Claude/SETTINGS.JSON", "{}")
    (project / ".VSCODE").mkdir(parents=True)
    denied, denied_dirs, pins = sandbox._nested_project_denies(project)
    assert project / ".GIT/hooks" in denied
    assert project / ".GIT/config" in denied
    assert project / ".GIT/hooks" in denied_dirs
    assert pins == [project / ".GIT"]
    assert project / ".MCP.JSON" in denied
    assert project / ".Claude/SETTINGS.JSON" in denied
    assert project / ".VSCODE" in denied
    assert project / ".VSCODE" in denied_dirs
    assert project / ".git/hooks" not in denied
    assert project / ".mcp.json" not in denied
    assert project / ".claude/settings.json" not in denied


def test_a_root_without_variants_gains_no_placeholder_names(tmp_path):
    """Absent variants are not named: materialising them would litter every
    Linux workspace with `.GIT` and `.MCP.JSON` placeholders."""
    project = tmp_path / "ws"
    _write(project, "README.md")
    assert sandbox._nested_project_denies(project) == ([], [], [])


def test_the_write_grant_scan_protects_capitalised_variants(tmp_path, monkeypatch):
    monkeypatch.setattr(sandbox, "_data_dir_link_targets", lambda: [])
    root = tmp_path / "grant"
    _write(root, "sub/.GIT/hooks/pre-commit")
    _write(root, "sub/.GIT/config")
    _write(root, ".MCP.JSON", "{}")
    _write(root, "sub/.Claude/SETTINGS.JSON", "{}")
    protected = sandbox._write_grant_protected([str(root)])
    assert root / "sub/.GIT/hooks" in protected
    assert root / "sub/.GIT/config" in protected
    assert root / ".MCP.JSON" in protected
    assert root / "sub/.Claude/SETTINGS.JSON" in protected


def test_a_capitalised_pruned_tree_is_still_pruned(tmp_path):
    project = tmp_path / "ws"
    _write(project, "NODE_MODULES/hidden/.git/config")
    _write(project, ".VENV/lib/.bashrc")
    assert sandbox._nested_project_denies(project) == ([], [], [])


def test_a_capitalised_settings_link_is_not_denied(tmp_path):
    project = tmp_path / "ws"
    _write(project, "sub/.Claude/real.json", "{}")
    (project / "sub/.Claude/SETTINGS-LINK.JSON").symlink_to(
        project / "sub/.Claude/real.json"
    )
    denied, _dirs, _pins = sandbox._nested_project_denies(project)
    assert project / "sub/.Claude/SETTINGS-LINK.JSON" not in denied


# --- the scan runs off the event loop ---


async def test_wrap_async_runs_off_the_loop_with_the_turns_context(monkeypatch):
    """The nested scan is seconds of filesystem work; on the loop it stalls
    every other chat. `wrap_async` runs it in a thread, carrying the
    session sender ContextVar across."""
    seen: dict[str, object] = {}

    def slow_wrap(argv, workspace, sender=None):
        seen["thread"] = threading.get_ident()
        seen["sender"] = sandbox._SESSION_SENDER.get()
        seen["sender_arg"] = sender
        time.sleep(0.3)
        return [*argv, "--wrapped"]

    monkeypatch.setattr(sandbox, "wrap", slow_wrap)
    token = sandbox.session_sender("alice")
    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    task = asyncio.create_task(ticker())
    try:
        result = await sandbox.wrap_async(["claude"], Path("/ws"), sender="bob")
    finally:
        task.cancel()
        sandbox.reset_session_sender(token)
    assert result == ["claude", "--wrapped"]
    assert seen["thread"] != threading.get_ident()
    assert seen["sender"] == "alice"
    assert seen["sender_arg"] == "bob"
    assert ticks >= 5
    # Without a named sender the call keeps wrap's two-argument shape.
    assert await sandbox.wrap_async(["claude"], Path("/ws")) == [
        "claude",
        "--wrapped",
    ]
    assert seen["sender_arg"] is None


def test_capitalised_git_children_are_denied_under_their_actual_names(tmp_path):
    project = tmp_path / "ws"
    _write(project, "sub/.git/HOOKS/pre-commit")
    _write(project, "sub/.git/CONFIG")
    denied, denied_dirs, _pins = sandbox._nested_project_denies(project)
    assert project / "sub/.git/hooks" in denied
    assert project / "sub/.git/HOOKS" in denied
    assert project / "sub/.git/HOOKS" in denied_dirs
    assert project / "sub/.git/CONFIG" in denied


def test_a_file_where_a_claude_directory_belongs_matches_nothing(tmp_path):
    project = tmp_path / "ws"
    _write(project, "sub/.claude")
    denied, _dirs, _pins = sandbox._nested_project_denies(project)
    assert denied == []
    assert sandbox._settings_files(tmp_path / "absent") == []
    assert sandbox._git_child_denies(tmp_path / "absent") == (
        [tmp_path / "absent/hooks", tmp_path / "absent/config"],
        [tmp_path / "absent/hooks"],
    )


def test_a_linked_spelling_of_hooks_is_not_denied_by_its_own_name(tmp_path):
    """A `Hooks` symlink is skipped: denying the link's name would let the
    jail bind follow it. The canonical names stay denied whatever it is."""
    git_dir = tmp_path / ".git"
    git_dir.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (git_dir / "Hooks").symlink_to(tmp_path / "elsewhere")
    denied, dirs = sandbox._git_child_denies(git_dir)
    assert denied == [git_dir / "hooks", git_dir / "config"]
    assert dirs == [git_dir / "hooks"]

"""The nested-repository scans: same answers as before, no folder cap, faster.

`_nested_project_denies` and `_write_grant_protected` walk a whole tree before a
jailed turn. They used to call stat on every protected name in every folder and
refused a tree over 4,096 folders. The reference copies below are the code they
replaced, minus the cap, so the rewrite is pinned to its old answers.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from claude_on_the_fly import sandbox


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

"""Per-chat scratch directories: where a turn puts large working trees.

The jail scans a workspace for nested repositories before every jailed turn, so
its cost grows with the workspace: about 2 s for the largest one measured, 98,056
directories. Agents filled workspaces with cloned source, review snapshots and
test environments, because the workspace is the one place that is private to the
chat and kept between turns. A scratch directory keeps both properties and sits
outside the workspace, so the scan never walks it.

`DATA_DIR/workspaces/slack/dm/U1` gets `DATA_DIR/scratch/slack/dm/U1`, exported
to the turn as `COTF_SCRATCH`. A jailed turn is granted its own scratch
directory and no other.

The scan exists because an operator may run git in a workspace later, outside
the jail, and a planted `.git/hooks` would then run unjailed. Nobody runs git in
a scratch directory outside a turn; a hook planted there runs only in a later
jailed turn of the same chat. An operator who does run git there by hand takes
that risk back.

A daily sweep (`scratch_retention_days` in cron.yaml, 14 by default) removes
each top-level entry nothing inside of has changed for that long, and a chat
directory left empty and unused. It removes whole trees, unlike the workspace
sweep, which keeps git trees and notes: scratch holds nothing meant to last.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path

ENV = "COTF_SCRATCH"
# Written by `ensure` and touched on every turn: it marks a directory cotf made,
# and its mtime is when the chat last used its scratch.
MARKER = ".cotf-scratch"
ROOT_NAME = "scratch"


def directory_for(workspace: Path, data_dir: Path) -> Path | None:
    """The chat's scratch directory, or None for a directory that is no chat's."""
    workspaces = (data_dir / "workspaces").resolve()
    resolved = workspace.resolve()
    if resolved == workspaces or not resolved.is_relative_to(workspaces):
        return None
    return data_dir.resolve() / ROOT_NAME / resolved.relative_to(workspaces)


def ensure(workspace: Path, data_dir: Path | None = None) -> Path | None:
    """Create the chat's scratch directory and mark this turn's use of it."""
    if data_dir is None:
        # Deferred: agent imports sandbox, which imports this module.
        from claude_on_the_fly.agent import DATA_DIR

        data_dir = DATA_DIR
    target = directory_for(workspace, data_dir)
    if target is None:
        return None
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    (target / MARKER).touch()
    return target


def sweep(
    data_dir: Path,
    days: int,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Count (or remove) entries unused for `days`: (entries, bytes in them)."""
    if days < 1:
        raise ValueError("Retention days must be positive")
    root = data_dir / ROOT_NAME
    if root.is_symlink():
        raise ValueError(f"{root} is a symlink; refusing to sweep through it")
    if not root.is_dir():
        return 0, 0
    if apply and not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError(
            "shutil.rmtree on this platform follows symlinks; refusing to sweep"
        )
    cutoff = time.time() - days * 86400
    device = root.stat().st_dev
    removed = size = 0
    for chat in _chat_directories(root, device):
        if stopping and stopping():
            break
        for entry in sorted(chat.iterdir()):
            if entry.name == MARKER:
                continue
            if stopping and stopping():
                return removed, size
            newest, entry_bytes = _newest_change(entry)
            if newest >= cutoff:
                continue
            if apply:
                _remove(entry)
            removed += 1
            size += entry_bytes
        if apply:
            _remove_if_abandoned(chat, cutoff)
    return removed, size


def _chat_directories(root: Path, device: int) -> list[Path]:
    """Every directory `ensure` made, without descending into one."""
    found: list[Path] = []
    for folder, dirs, files in os.walk(root, followlinks=False):
        here = Path(folder)
        if here.stat().st_dev != device:
            dirs.clear()
            continue
        if MARKER in files:
            found.append(here)
            dirs.clear()
    return found


def _newest_change(entry: Path) -> tuple[float, int]:
    """The latest mtime anywhere in `entry`, links not followed, and its bytes."""
    info = entry.lstat()
    newest, total = info.st_mtime, 0
    if stat.S_ISREG(info.st_mode):
        return newest, info.st_size
    if not stat.S_ISDIR(info.st_mode):
        return newest, 0
    for folder, dirs, files in os.walk(entry, followlinks=False):
        for name in dirs + files:
            child = os.lstat(os.path.join(folder, name))
            newest = max(newest, child.st_mtime)
            if stat.S_ISREG(child.st_mode):
                total += child.st_size
    return newest, total


def _remove(entry: Path) -> None:
    if entry.is_dir() and not entry.is_symlink():
        shutil.rmtree(entry)
    else:
        entry.unlink(missing_ok=True)


def _remove_if_abandoned(chat: Path, cutoff: float) -> None:
    """Drop a chat directory holding only its marker, unused since `cutoff`."""
    marker = chat / MARKER
    if [path.name for path in chat.iterdir()] != [MARKER]:
        return
    if marker.lstat().st_mtime >= cutoff:
        return
    marker.unlink()
    chat.rmdir()

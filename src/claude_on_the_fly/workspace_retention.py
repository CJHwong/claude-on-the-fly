"""Age-based retention for workspace output.

`inbox/` is included, not protected: uploads are sender-chosen bulk, and
protecting the directory wholesale made it the one unbounded tree in the
workspace (the per-workspace quota in `agent` refuses *new* uploads at the
cap, but nothing ever reclaimed the old ones, so a full inbox stayed full
forever). Inbox files follow the ordinary age rule, and each inbox is
additionally held to the same file/byte caps the upload path enforces
(`agent.MAX_INBOX_FILES` / `MAX_INBOX_BYTES`): over either cap, the
oldest files are eligible first until the inbox is back under both, even
when they are younger than the age cutoff. The capacity target sits one
message's worth *below* each cap (see `_inbox_targets`): trimming to
exactly the cap left the inbox still full, so the next upload -- the one
the trim exists to make room for -- was refused anyway, and with the age
sweep off that refusal was permanent. `memory/` and `outbox/` stay
protected (operator/agent notes and undelivered output). Symlinks and
hard links outside an inbox are never counted or removed; inside an
attachment inbox a link name is agent-planted bulk like any other entry
-- unlinking the name cannot touch its target -- so links there follow
the same age/capacity rules, or a thousand planted links would fill the
inbox past reclaiming.
"""

from __future__ import annotations

import argparse
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

from claude_on_the_fly.agent import (
    MAX_ATTACHMENT_BYTES,
    MAX_ATTACHMENTS_PER_MESSAGE,
    MAX_INBOX_BYTES,
    MAX_INBOX_FILES,
    data_dir_from,
)

PROTECTED = {"memory", "outbox", ".git", ".hg", ".svn"}
PERSONAS = {"claude.md", "agents.md"}
# `.claude/` and `.codex/` inside a workspace are NOT protected wholesale:
# they are where a jailed turn plants execution-control config
# (settings/hooks/MCP) that later runs load. Settings-class files are
# eligible immediately (reported in preview, removed on apply); other
# files there follow the ordinary age rule like any workspace output.
SETTINGS_CLASS = {
    "settings.json",
    "settings.local.json",
    "hooks.json",
    ".mcp.json",
    "mcp.json",
    "config.toml",
    "config.json",
}
CONFIG_DIRS = {".claude", ".codex"}
INBOX = "inbox"


# Workspace containers that sit between the platform and the workspace
# itself: Slack conversations (`slack/dm/<id>`) and one-shot job runs
# (`<platform>/__runs/<run>`). Every other workspace is a direct child of
# its platform (`telegram/<id>`, `cron/<entry>`, a legacy `slack/<name>`).
_AGGREGATE_DIRS = {"dm", "channel", "mpim", "__runs"}


def _inbox_key(parts: tuple[str, ...]) -> tuple[str, ...] | None:
    """The attachment inbox a path sits in, as root-relative directory parts.

    Only the workspace-root shape counts: `<platform>/<workspace>/inbox`
    or `<platform>/<aggregate>/<workspace>/inbox`. The first `inbox`
    component used to name the inbox wherever it sat, so a project the
    agent checked out inside its workspace (`<workspace>/project/inbox/`,
    a maildir, a test fixture) was capacity-trimmed as if it were
    sender-chosen upload bulk -- fresh files deleted for a quota that
    was never theirs. Everything below a real attachment inbox
    (including a nested `memory/` planted to hide bulk) is inbox
    content. None when the path is not in an attachment inbox.
    """
    lowered = [part.lower() for part in parts]
    if INBOX not in lowered:
        return None
    index = lowered.index(INBOX)
    prefix = lowered[:index]
    if len(prefix) == 2 or (len(prefix) == 3 and prefix[1] in _AGGREGATE_DIRS):
        return parts[: index + 1]
    return None


def _inbox_targets(max_files: int, max_bytes: int) -> tuple[int, int]:
    """The (files, bytes) a capacity pass trims an inbox down to.

    One message's worth below each cap -- up to
    `MAX_ATTACHMENTS_PER_MESSAGE` files and one maximum-size attachment
    of bytes -- so the upload that arrives after the trim fits instead
    of meeting an inbox trimmed to exactly full. The headroom scales
    down for the small caps tests and tiny installs use, but never to
    zero: a cap of 1 trims to empty rather than staying full forever.
    """
    file_headroom = min(MAX_ATTACHMENTS_PER_MESSAGE, max(1, max_files // 100))
    byte_headroom = min(MAX_ATTACHMENT_BYTES, max(1, max_bytes // 10))
    return max(0, max_files - file_headroom), max(0, max_bytes - byte_headroom)


def sweep(
    data: Path,
    days: int,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
    inbox_max_files: int = MAX_INBOX_FILES,
    inbox_max_bytes: int = MAX_INBOX_BYTES,
) -> tuple[int, int]:
    """Count eligible (or removed) regular files and their logical bytes.

    Eligible means: older than `days` (settings-class config files
    immediately), or an inbox entry evicted oldest-first to bring its
    inbox down to the headroom target under `inbox_max_files` /
    `inbox_max_bytes` (see `_inbox_targets`).
    """
    if days < 1:
        raise ValueError("Retention days must be positive")
    return _sweep(data, days, apply, stopping, inbox_max_files, inbox_max_bytes)


def trim_inboxes(
    data: Path,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
    inbox_max_files: int | None = None,
    inbox_max_bytes: int | None = None,
) -> tuple[int, int]:
    """Hold each inbox below the upload caps, oldest first. Nothing else.

    For an install with the age sweep off (`workspace_retention_days: 0`):
    the upload path refuses new files at the cap, so without this an inbox
    that reached it stayed full and every later upload was refused.
    """
    return _sweep(
        data,
        None,
        apply,
        stopping,
        MAX_INBOX_FILES if inbox_max_files is None else inbox_max_files,
        MAX_INBOX_BYTES if inbox_max_bytes is None else inbox_max_bytes,
    )


def _sweep(
    data: Path,
    days: int | None,
    apply: bool,
    stopping: Callable[[], bool] | None,
    inbox_max_files: int,
    inbox_max_bytes: int,
) -> tuple[int, int]:
    """The age rule (unless `days` is None), then the inbox capacity pass."""
    if inbox_max_files < 1 or inbox_max_bytes < 1:
        raise ValueError("Inbox caps must be positive")
    root = data / "workspaces"
    if root.resolve() != root.absolute():
        raise ValueError("Workspace path traverses a symlink")
    if not root.exists():
        return 0, 0
    device = root.stat().st_dev
    # No age rule: nothing is old enough, so only the capacity pass removes.
    cutoff = float("-inf") if days is None else time.time() - days * 86400
    count = size = 0
    # Inbox survivors of the age rule, per inbox, for the capacity pass:
    # (mtime, folder, name, accounted size, ino, ctime_ns). Link names
    # inside the inbox are recorded too (accounted size 0 for a symlink,
    # whose target's bytes are not inbox bulk; a hard link accounts its
    # content, which is) -- the same set the age rule may remove there.
    inbox_files: dict[tuple[str, ...], list[tuple]] = {}

    def fail(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

    def remove(folder: Path, name: str, ino: int, ctime_ns: int) -> bool:
        """Unlink `folder/name` iff it is still the inode the scan named.

        Opened component by component with O_NOFOLLOW below the
        workspaces root, so a directory swapped for a symlink between
        the scan and the unlink cannot redirect the deletion.
        """
        fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            for part in folder.relative_to(root).parts:
                child = os.open(
                    part,
                    os.O_RDONLY
                    | getattr(os, "O_DIRECTORY", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=fd,
                )
                os.close(fd)
                fd = child
            current = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (current.st_ino, current.st_ctime_ns) != (ino, ctime_ns):
                return False
            os.unlink(name, dir_fd=fd)
            return True
        except FileNotFoundError:
            return False
        finally:
            os.close(fd)

    for folder, dirs, files, fd in os.fwalk(root, onerror=fail):
        if stopping and stopping():
            break
        parts = Path(folder).relative_to(root).parts
        names = set(dirs) | set(files)
        if (
            os.fstat(fd).st_dev != device
            or ".git" in names
            or {"HEAD", "refs", "objects"} <= names
        ):
            dirs.clear()
            continue
        inbox_key = _inbox_key(parts)
        if inbox_key is None:
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in PROTECTED and not d.lower().endswith(".git")
            ]
        else:
            # Inside an inbox nothing is protected by name: a nested
            # `memory/` or `outbox/` is agent-planted bulk, not notes.
            dirs[:] = [d for d in dirs if not d.lower().endswith(".git")]
        if inbox_key is not None:
            # A symlinked directory is listed among `dirs` but never entered.
            # It is a link entry like any other, so judge it with the files.
            links = {d for d in dirs if (Path(folder) / d).is_symlink()}
            dirs[:] = [d for d in dirs if d not in links]
            files = [*files, *sorted(links)]
        if not parts:
            continue

        in_config_dir = any(part.lower() in CONFIG_DIRS for part in parts)
        for name in files:
            if inbox_key is None and (days is None or name.lower() in PERSONAS):
                continue
            settings_class = (
                days is not None
                and name.lower() in SETTINGS_CLASS
                and (in_config_dir or name.lower() in {".mcp.json", "mcp.json"})
            )
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                regular = stat.S_ISREG(info.st_mode)
                if not regular or info.st_nlink != 1:
                    # A link (or fifo/socket) name. Outside an inbox it
                    # is never ours to remove; inside one it is planted
                    # bulk, and unlinking the name -- inode-checked,
                    # O_NOFOLLOW throughout -- cannot touch the target.
                    if inbox_key is None:
                        continue
                    accounted = info.st_size if regular else 0
                    if days is None or info.st_mtime >= cutoff:
                        inbox_files.setdefault(inbox_key, []).append(
                            (
                                info.st_mtime,
                                Path(folder),
                                name,
                                accounted,
                                info.st_ino,
                                info.st_ctime_ns,
                            )
                        )
                        continue
                    if apply:
                        if stopping and stopping():
                            return count, size
                        if not remove(
                            Path(folder), name, info.st_ino, info.st_ctime_ns
                        ):
                            continue
                    count += 1
                    size += accounted
                    continue
                if info.st_mtime >= cutoff and not settings_class:
                    if inbox_key is not None:
                        inbox_files.setdefault(inbox_key, []).append(
                            (
                                info.st_mtime,
                                Path(folder),
                                name,
                                info.st_size,
                                info.st_ino,
                                info.st_ctime_ns,
                            )
                        )
                    continue
                if apply:
                    if stopping and stopping():
                        return count, size
                    current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                    if (current.st_ino, current.st_ctime_ns) != (
                        info.st_ino,
                        info.st_ctime_ns,
                    ):
                        continue
                    os.unlink(name, dir_fd=fd)
                count += 1
                size += info.st_size
            except FileNotFoundError:
                continue

    # Capacity pass: each inbox down to the headroom target under both
    # caps, oldest first -- not merely to the caps, which is still full.
    target_files, target_bytes = _inbox_targets(inbox_max_files, inbox_max_bytes)
    for entries in inbox_files.values():
        total_files = len(entries)
        total_bytes = sum(entry[3] for entry in entries)
        if total_files <= target_files and total_bytes <= target_bytes:
            continue
        for _mtime, folder, name, entry_size, ino, ctime_ns in sorted(
            entries, key=lambda entry: (entry[0], entry[2])
        ):
            if total_files <= target_files and total_bytes <= target_bytes:
                break
            if apply:
                if stopping and stopping():
                    return count, size
                if not remove(folder, name, ino, ctime_ns):
                    continue
            count += 1
            size += entry_size
            total_files -= 1
            total_bytes -= entry_size
    return count, size


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--apply", action="store_true", help="Delete eligible files")
    args = parser.parse_args()
    if args.days < 1:
        parser.error("--days must be positive")
    count, size = sweep(data_dir_from(os.environ), args.days, apply=args.apply)
    print(f"{'Removed' if args.apply else 'Eligible'}: {count} files, {size} bytes")
    return 0


if __name__ == "__main__":  # pragma: no cover - console entry point
    raise SystemExit(main())

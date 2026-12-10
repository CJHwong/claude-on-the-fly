"""Age-based retention for workspace output."""

from __future__ import annotations

import argparse
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

from claude_on_the_fly.agent import data_dir_from

PROTECTED = {"memory", "inbox", "outbox", ".git", ".hg", ".svn", ".claude", ".codex"}
PERSONAS = {"claude.md", "agents.md"}


def sweep(
    data: Path,
    days: int,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Count eligible (or removed) regular files and their logical bytes."""
    if days < 1:
        raise ValueError("Retention days must be positive")
    root = data / "workspaces/slack/channel"
    if root.resolve() != root.absolute():
        raise ValueError("Workspace path traverses a symlink")
    if not root.exists():
        return 0, 0
    device = root.stat().st_dev
    cutoff = time.time() - days * 86400
    count = size = 0

    def fail(error: OSError) -> None:
        if not isinstance(error, FileNotFoundError):
            raise error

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
        dirs[:] = [
            d
            for d in dirs
            if d.lower() not in PROTECTED and not d.lower().endswith(".git")
        ]
        if not parts:
            continue

        for name in files:
            if name.lower() in PERSONAS:
                continue
            try:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_mtime >= cutoff
                ):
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

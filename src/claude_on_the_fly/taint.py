"""Execution-risk taint gate (P1-3).

Content that arrived from outside -- a clone, a download, an attachment, a
producer item -- is data, not instructions, and must not become executable
just because a later turn asks. This registry records tainted paths with the
SHA-256 of their content at mark time. The command broker consults
`check_execution` before running anything: a tainted argv[0] or script
argument is refused (enforce), logged (warn), or ignored (off). Clearing a
taint requires an approval bound to the exact path and digest; if the content
changes afterwards the digest no longer matches and the path is tainted again.

State lives in DATA_DIR/state/taint.json (0600, atomic replace), outside the
sandbox write allowlist, so a jailed agent cannot clear its own taint.

Fail-closed details, each closing a verified hole:

  * A corrupt registry (unparseable, wrong shape, malformed entries) is not
    an empty registry. In enforce mode `check_execution` refuses with the
    reason; treating corruption as "nothing tainted" would let one bad
    write switch the gate off.
  * Digests cover mode and symlink targets and never follow symlinks, so
    chmod +x or repointing a link after approval re-taints. Hashing is
    capped; oversize content cannot be digest-cleared.
  * Execution checks look past argv[0]: bare script arguments resolved
    against the cwd, path tokens inside `-c` strings, and -- by
    content-only digest -- copies of tainted content under a fresh name
    or mode.
  * Archive extraction (`tar`/`unzip`) is marked by resolved destination,
    not just top-level name: an entry that slips outside the extraction
    directory, is absolute, or is a symlink/hardlink/device marks the
    whole extraction subtree (plus the resolved outside destination),
    because later entries can be written through it. Host-side archive
    parsing is bounded (archive bytes, entry count, declared
    decompressed bytes, streaming early stop); an archive past a bound,
    or unreadable, marks the whole subtree instead of being parsed
    unbounded or waved through unmarked.

Candidate parsing in `check_execution` (glob expansion, `cd` tracking,
variable/assignment expansion inside `-c` strings) is a conservative
heuristic, NOT a security boundary: shell is Turing-complete and this
parser will miss constructions (`eval`, decoding, interpreter imports,
...). It exists to catch the plain shapes early with a clear refusal.
The boundary is the jail's noexec layer (`jail_taint_paths`) plus the
broker's own allowlists; nothing here should be relied on as the only
thing between tainted content and execution.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import functools
import glob
import hashlib
import json
import logging
import os
import re
import shlex
import shutil
import stat
import sys
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from claude_on_the_fly import settings

logger = logging.getLogger(__name__)

# Commands that fetch outside content into the workspace. Their target
# directory is tainted when the command succeeds.
FETCH_COMMANDS = frozenset(
    {"git", "curl", "wget", "gh", "npm", "pip", "uv", "tar", "unzip"}
)

# Hashing bound. A taint digest is computed at mark/clear/check time on the
# broker path; unbounded hashing of a multi-GB clone would wedge it. Content
# past the cap stays tainted and cannot be cleared by digest.
_MAX_DIGEST_BYTES = 64 * 1024 * 1024
# Candidate files are hashed on every execution check, so their cap is lower.
_MAX_CANDIDATE_BYTES = 16 * 1024 * 1024
# Content-only copy detection bounds: how much of a tainted tree is
# content-hashed at mark/check time. Past a bound the tree stays
# path-tainted; only copy detection for the unscanned tail is lost.
_MAX_CONTENT_DIGEST_FILES = 1000
_MAX_CONTENT_DIGEST_BYTES = 64 * 1024 * 1024
# Host-side archive parsing bounds (fetch marking). The daemon parses an
# attacker-chosen archive to decide what to taint; that parse must not be
# the denial of service. Past any bound -- or on any unreadable/unsafe
# shape -- the whole extraction subtree is tainted instead.
MAX_ARCHIVE_FILE_BYTES = 256 * 1024 * 1024
MAX_ARCHIVE_ENTRIES = 10_000
MAX_ARCHIVE_UNCOMPRESSED_BYTES = 512 * 1024 * 1024
MAX_ARCHIVE_ENTRY_NAME_BYTES = 4096


class TaintDigestTooLarge(ValueError):
    """Content too large to digest within the cap."""


class TaintRegistryCorrupt(ValueError):
    """The registry cannot be trusted, so taint state is unknown.

    Raised by the jail path collection, where the caller refuses to start
    the jail at all: a jail built from a guessed-empty taint set would run
    fetched content with the boundary claiming otherwise.
    """


def taint_mode() -> str:
    """enforce | warn | off. Default warn; new installs seed enforce."""
    value = settings.get("COTF_TAINT", "warn").strip().lower() or "warn"
    if value not in ("enforce", "warn", "off"):
        raise settings.SettingsError(
            f"security.taint must be enforce|warn|off, got {value!r}"
        )
    return value


def _digest(path: Path) -> str:
    """SHA-256 over content, mode, and symlink targets. Never follows links.

    A symlink contributes its target string, not the target's content:
    following it would let approval of one file silently cover whatever the
    link is later repointed at. Mode is included so chmod +x after approval
    changes the digest and re-taints.

    The walk is fd-relative and identity-checked (TOCTOU): each entry is
    lstat'ed, opened with O_NOFOLLOW relative to its parent directory fd,
    and the opened fd's fstat must match the lstat (device, inode, mode,
    size, mtime) before and after reading. A file swapped between the
    check and the open -- or mutated mid-read -- raises OSError instead
    of producing a digest of whatever it became, so callers refuse
    (clear) or keep the taint (check) rather than bless the swap.
    """
    digest = hashlib.sha256()
    total = 0

    def identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
        return (
            info.st_dev,
            info.st_ino,
            info.st_mode,
            info.st_size,
            info.st_mtime_ns,
        )

    def feed_file(name: str, rel: str, dir_fd: int | None) -> None:
        nonlocal total
        before = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(name, flags, dir_fd=dir_fd)
        try:
            opened = os.fstat(fd)
            if identity(opened) != identity(before) or not stat.S_ISREG(opened.st_mode):
                raise OSError(f"{path}: {rel or name} changed during digest")
            digest.update(f"file\0{rel}\0{stat.S_IMODE(opened.st_mode):o}\0".encode())
            read = 0
            while chunk := os.read(fd, 1024 * 1024):
                read += len(chunk)
                total += len(chunk)
                if total > _MAX_DIGEST_BYTES:
                    raise TaintDigestTooLarge(
                        f"{path} exceeds the {_MAX_DIGEST_BYTES}-byte digest cap"
                    )
                digest.update(chunk)
            if read != opened.st_size or identity(os.fstat(fd)) != identity(opened):
                raise OSError(f"{path}: {rel or name} changed during digest")
        finally:
            os.close(fd)

    def feed(name: str, rel: str, dir_fd: int | None) -> None:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            target = os.readlink(name, dir_fd=dir_fd)
            # Re-stat: the link target read must belong to the same link.
            if identity(os.stat(name, dir_fd=dir_fd, follow_symlinks=False)) != (
                identity(info)
            ):
                raise OSError(f"{path}: {rel or name} changed during digest")
            digest.update(f"link\0{rel}\0{mode:o}\0{target}\0".encode())
        elif stat.S_ISDIR(info.st_mode):
            flags = (
                os.O_RDONLY
                | getattr(os, "O_DIRECTORY", 0)
                | getattr(os, "O_NOFOLLOW", 0)
            )
            fd = os.open(name, flags, dir_fd=dir_fd)
            try:
                opened = os.fstat(fd)
                if identity(opened) != identity(info):
                    raise OSError(f"{path}: {rel or name} changed during digest")
                digest.update(f"dir\0{rel}\0{mode:o}\0".encode())
                for entry in sorted(os.listdir(fd)):
                    feed(entry, f"{rel}/{entry}" if rel else entry, fd)
                if identity(os.fstat(fd)) != identity(opened):
                    raise OSError(f"{path}: {rel or name} changed during digest")
            finally:
                os.close(fd)
        elif stat.S_ISREG(info.st_mode):
            feed_file(name, rel, dir_fd)
        else:
            digest.update(f"other\0{rel}\0{mode:o}\0".encode())

    feed(str(path), "", None)
    return digest.hexdigest()


def _content_digest(path: Path) -> str:
    """SHA-256 of one regular file's bytes only -- no name, no mode.

    This is the copy-detection digest: `cp evil.sh innocent.sh && chmod +x
    innocent.sh` changes both name and mode, so the tree digest (which
    deliberately covers both, for approval binding) cannot recognise the
    copy. Content alone can. Empty files return "" -- an empty script is
    not a risk worth refusing every empty file for. Oversize or
    non-regular content also returns "" (not copy-detectable, still
    path-tainted).
    """
    try:
        fd = os.open(
            path,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
        )
    except OSError:
        return ""
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not info.st_size:
            return ""
        if info.st_size > _MAX_CANDIDATE_BYTES:
            return ""
        digest = hashlib.sha256()
        total = 0
        while chunk := os.read(fd, 1024 * 1024):
            total += len(chunk)
            if total > _MAX_CANDIDATE_BYTES:
                return ""
            digest.update(chunk)
        return digest.hexdigest() if total else ""
    except OSError:
        return ""
    finally:
        os.close(fd)


def _content_digests_under(root: Path) -> set[str]:
    """Content digests of the regular files under a tainted root, bounded.

    Never follows symlinks inside the tree. A tainted root that is itself
    a symlink contributes its target's content (that is the content
    executing through the link would run), resolved once here.
    """
    digests: set[str] = set()
    scanned_files = 0
    scanned_bytes = 0
    try:
        root_info = root.lstat()
    except OSError:
        return digests
    if stat.S_ISLNK(root_info.st_mode):
        root = root.resolve()
        try:
            root_info = root.lstat()
        except OSError:
            return digests
    if stat.S_ISREG(root_info.st_mode):
        digest = _content_digest(root)
        return {digest} if digest else set()
    if not stat.S_ISDIR(root_info.st_mode):
        return digests
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                names = sorted(entry.name for entry in entries)
        except OSError:
            continue
        for name in names:
            child = current / name
            try:
                info = child.lstat()
            except OSError:
                continue
            if stat.S_ISDIR(info.st_mode):
                stack.append(child)
            elif stat.S_ISREG(info.st_mode):
                scanned_files += 1
                scanned_bytes += info.st_size
                if (
                    scanned_files > _MAX_CONTENT_DIGEST_FILES
                    or scanned_bytes > _MAX_CONTENT_DIGEST_BYTES
                ):
                    return digests
                digest = _content_digest(child)
                if digest:
                    digests.add(digest)
    return digests


def _oversize_sizes_under(root: Path) -> set[int]:
    """Sizes of the files under a tainted root too large to fingerprint.

    A copy keeps its size, so an oversize candidate of one of these sizes
    may be such a copy. Bounded like `_content_digests_under`.
    """
    sizes: set[int] = set()
    stack = [root.resolve() if root.is_symlink() else root]
    visited = 0
    while stack and visited < _MAX_CONTENT_DIGEST_FILES:
        current = stack.pop()
        visited += 1
        try:
            info = current.lstat()
            if stat.S_ISDIR(info.st_mode):
                stack.extend(current.iterdir())
        except OSError:
            # Bash cannot read through it either; nothing here to compare.
            continue
        if stat.S_ISREG(info.st_mode) and info.st_size > _MAX_CANDIDATE_BYTES:
            sizes.add(info.st_size)
    return sizes


def _refuse_or_warn(mode: str, reason: str) -> str | None:
    """The reason in enforce mode; in warn mode, log it and allow."""
    if mode == "enforce":
        return reason
    logger.warning("taint (warn): %s", reason)
    return None


@dataclass(frozen=True)
class TaintEntry:
    path: str
    source: str = ""
    digest: str = ""
    marked_at: float = 0.0
    cleared_digest: str = ""
    cleared_by: str = ""
    # Content-only digests of the files under `path` at mark time, for
    # copy detection. Stored (not only recomputed) so a copy of the
    # originally-marked bytes is still recognised after the original is
    # edited or deleted.
    content_digests: tuple[str, ...] = ()

    @classmethod
    def from_raw(cls, key: str, raw: object) -> TaintEntry:
        """One registry entry, tolerant of missing/extra fields.

        A hand-edited or partially-written entry must not crash the gate
        (the old `TaintEntry(**raw)` raised TypeError on any missing field,
        on the broker path). Missing fields take defaults; the path falls
        back to the registry key, which is the path that was marked.
        """
        if not isinstance(raw, dict):
            return cls(path=key)
        marked = raw.get("marked_at")
        stored = raw.get("content_digests")
        return cls(
            path=str(raw.get("path") or key),
            source=str(raw.get("source") or ""),
            digest=str(raw.get("digest") or ""),
            marked_at=float(marked) if isinstance(marked, int | float) else 0.0,
            cleared_digest=str(raw.get("cleared_digest") or ""),
            cleared_by=str(raw.get("cleared_by") or ""),
            content_digests=tuple(
                str(item) for item in stored if isinstance(item, str) and item
            )
            if isinstance(stored, list)
            else (),
        )


class TaintRegistry:
    def __init__(self, state_path: Path | None = None) -> None:
        if state_path is None:
            from claude_on_the_fly.agent import DATA_DIR

            state_path = DATA_DIR / "state" / "taint.json"
        self.state_path = state_path

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Exclusive flock over one registry read-modify-write.

        mark/clear are load-modify-save sequences run by several
        processes (chat daemon, jobs daemon, brokerd, the operator
        CLI); without the lock two concurrent marks lose one entry,
        and a clear racing a mark can resurrect the cleared state or
        drop the fresh taint. The lock file sits beside the registry
        and is opened O_NOFOLLOW so a planted link cannot redirect
        the lock (and with it the mutual exclusion) elsewhere.
        """
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = self.state_path.with_name(self.state_path.name + ".lock")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(lock_path, flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _load_raw(self) -> tuple[dict[str, Any], str | None]:
        """(registry, corruption reason). Missing file is empty, not corrupt."""
        try:
            # O_NOFOLLOW + fstat: a registry swapped for a symlink (or
            # a fifo/device) between the existence check and the read
            # is corruption, not a registry to trust.
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(self.state_path, flags)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    return {}, "taint registry is not a regular file"
                chunks = []
                while chunk := os.read(fd, 1024 * 1024):
                    chunks.append(chunk)
                text = b"".join(chunks).decode("utf-8")
            finally:
                os.close(fd)
        except FileNotFoundError:
            return {}, None
        except (OSError, UnicodeDecodeError) as exc:
            return {}, f"taint registry unreadable: {exc}"
        try:
            raw = json.loads(text)
        except ValueError as exc:
            return {}, f"taint registry is not valid JSON: {exc}"
        if not isinstance(raw, dict):
            return {}, "taint registry is not a mapping"
        malformed = [key for key, value in raw.items() if not isinstance(value, dict)]
        if malformed:
            return raw, f"taint registry has malformed entries: {sorted(malformed)}"
        return raw, None

    def _load(self) -> dict[str, dict[str, Any]]:
        data, _error = self._load_raw()
        return data

    def corruption(self) -> str | None:
        """Why the registry cannot be trusted, or None when it can."""
        return self._load_raw()[1]

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.state_path.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def mark(self, path: Path, source: str) -> TaintEntry:
        resolved = str(Path(path).resolve())
        # Digest and the registry RMW under one lock: a concurrent
        # clear of this path must not interleave between the digest
        # and the save and leave a cleared_digest blessing content
        # this mark just re-tainted.
        with self._locked():
            try:
                digest = _digest(Path(resolved)) if os.path.lexists(resolved) else ""
            except (OSError, TaintDigestTooLarge) as exc:
                # Still tainted; just not digest-clearable until it shrinks.
                logger.warning("taint: cannot digest %s (%s)", resolved, exc)
                digest = ""
            entry = TaintEntry(
                path=resolved,
                source=source,
                digest=digest,
                marked_at=time.time(),
                content_digests=tuple(sorted(_content_digests_under(Path(resolved))))
                if os.path.lexists(resolved)
                else (),
            )
            data, error = self._load_raw()
            if error is not None:
                # Do not overwrite a corrupt registry with a fresh one-entry
                # file: that would silently clear every other taint it held.
                raise ValueError(f"refusing to mark over a corrupt registry: {error}")
            data[resolved] = entry.__dict__.copy()
            self._save(data)
        logger.warning("taint: marked %s (source=%s)", resolved, source)
        return entry

    def entries(self) -> list[TaintEntry]:
        data, _error = self._load_raw()
        return [TaintEntry.from_raw(key, raw) for key, raw in sorted(data.items())]

    def tainted_paths(self) -> list[Path]:
        """Roots that are tainted *now*, for the jail's noexec layer.

        Cleared-and-unchanged roots are excluded (that exact content was
        approved); cleared-but-changed roots are back in, because the
        approval was bound to a digest the content no longer has. Nested
        roots collapse to the outermost: a noexec mount (or a seatbelt
        subpath deny) on the parent already covers the child, and mounting
        the child separately would only stack a second mount the parent
        remount has to recurse into.

        Raises TaintRegistryCorrupt rather than returning a partial list.
        The broker gate can refuse one execution on a corrupt registry;
        the jail is built once per spawn from this list, so a corrupt
        registry there has to refuse the spawn, not quietly jail with
        whichever entries happened to parse.
        """
        _data, error = self._load_raw()
        if error is not None:
            raise TaintRegistryCorrupt(error)
        roots = [
            Path(entry.path)
            for entry in self.entries()
            if self.is_tainted(Path(entry.path))
        ]
        kept: list[Path] = []
        for root in sorted(roots, key=lambda p: (len(p.parts), str(p))):
            if not any(root.is_relative_to(parent) for parent in kept):
                kept.append(root)
        return sorted(kept, key=str)

    def entry_for(self, path: Path) -> TaintEntry | None:
        """The taint entry covering `path` (itself or an ancestor), if any."""
        resolved = Path(path).resolve()
        data, _error = self._load_raw()
        for candidate in (resolved, *resolved.parents):
            raw = data.get(str(candidate))
            if raw is not None:
                return TaintEntry.from_raw(str(candidate), raw)
        return None

    def is_tainted(self, path: Path) -> bool:
        if self.corruption() is not None:
            # Unknown taint state reads as tainted; the mode decides whether
            # that refuses (enforce) or only logs (warn) in check_execution.
            return True
        entry = self.entry_for(path)
        if entry is None:
            return False
        if entry.cleared_digest:
            # Cleared for one exact content. Any change re-taints.
            root = Path(entry.path)
            if not os.path.lexists(root):
                return True
            try:
                return _digest(root) != entry.cleared_digest
            except (OSError, TaintDigestTooLarge):
                return True
        return True

    def clear(self, path: Path, digest: str, approver: str) -> bool:
        """Clear only with the digest the approval was bound to."""
        if not approver:
            raise ValueError("taint clear requires an approver")
        if not digest:
            raise ValueError("taint clear requires the approved digest")
        with self._locked():
            if self.corruption() is not None:
                logger.warning("taint: clear refused, registry is corrupt")
                return False
            entry = self.entry_for(path)
            if entry is None:
                return False
            root = Path(entry.path)
            try:
                current = _digest(root) if os.path.lexists(root) else ""
            except (OSError, TaintDigestTooLarge) as exc:
                logger.warning("taint: clear refused for %s (%s)", entry.path, exc)
                return False
            if digest != current:
                logger.warning(
                    "taint: clear refused for %s: approved digest does not match "
                    "current content",
                    entry.path,
                )
                return False
            data = self._load()
            raw = data[entry.path]
            if not isinstance(raw, dict):
                raw = entry.__dict__.copy()
                data[entry.path] = raw
            raw["cleared_digest"] = current
            raw["cleared_by"] = approver
            self._save(data)
            return True

    def _tainted_content_digests(self) -> set[str]:
        """Content-only digests of currently-tainted files, for copy detection.

        A copy of tainted bytes under a new name (and typically a new,
        executable mode) is the same execution risk with a clean path.
        Both the digests stored at mark time and a bounded scan of the
        current tree contribute: the stored set recognises copies of the
        originally-marked bytes after the original changed, the scan
        recognises copies of whatever the tree holds now. Cleared content
        (tree digest still matching the approval) is excluded entirely:
        that exact content was approved, copies included.
        """
        digests: set[str] = set()
        for entry in self.entries():
            root = Path(entry.path)
            current = ""
            if os.path.lexists(root):
                try:
                    current = _digest(root)
                except (OSError, TaintDigestTooLarge):
                    current = ""
            if entry.cleared_digest and current == entry.cleared_digest:
                continue
            digests.update(entry.content_digests)
            if not entry.content_digests or current != entry.digest:
                # No stored set (pre-existing registry) or the tree moved
                # since marking: scan what is there now.
                digests.update(_content_digests_under(root))
        return digests

    def _live_entries(self) -> list[TaintEntry]:
        """Entries still tainted: a cleared entry counts again once it changes."""
        return [entry for entry in self.entries() if self.is_tainted(Path(entry.path))]

    def _tainted_oversize_sizes(self) -> set[int]:
        """Sizes of tainted files too large for `_tainted_content_digests`."""
        sizes: set[int] = set()
        for entry in self._live_entries():
            sizes.update(_oversize_sizes_under(Path(entry.path)))
        return sizes

    def check_execution(self, argv: list[str], cwd: Path | None = None) -> str | None:
        """Refusal reason if argv would execute tainted content, else None."""
        mode = taint_mode()
        if mode == "off" or not argv:
            return None
        corruption = self.corruption()
        if corruption is not None:
            return _refuse_or_warn(
                mode,
                f"execution-risk taint: {corruption}; refusing to execute "
                "until the registry is repaired",
            )
        base = cwd or Path.cwd()
        candidates = _execution_candidates(argv, base)
        has_taint = functools.cache(lambda: bool(self._live_entries()))
        if len(candidates) >= _MAX_CANDIDATES and has_taint():
            # The candidate list stops at the limit, so a path past it was
            # never checked: `env A=1 ...x600 ./evil.sh` hid the script.
            refusal = _refuse_or_warn(
                mode,
                f"execution-risk taint: the command names {_MAX_CANDIDATES} or "
                "more paths, too many paths to check while tainted content "
                "exists; split it into smaller commands",
            )
            if refusal is not None:
                return refusal
        digests = functools.cache(self._tainted_content_digests)
        oversize = functools.cache(self._tainted_oversize_sizes)
        for candidate in candidates:
            path = Path(candidate)
            if not path.is_absolute():
                path = base / path
            reason = self._candidate_refusal(
                candidate, path, digests=digests, oversize=oversize, has_taint=has_taint
            )
            if reason is not None:
                return _refuse_or_warn(mode, reason)
        return None

    def _candidate_refusal(
        self,
        candidate: str,
        path: Path,
        *,
        digests: Callable[[], set[str]],
        oversize: Callable[[], set[int]],
        has_taint: Callable[[], bool],
    ) -> str | None:
        """Why one candidate may run tainted content, else None.

        The tainted path itself, a copy of tainted bytes, or a file the
        copy check cannot read while there is tainted content to copy.
        """
        tainted = (
            f"execution-risk taint: {candidate} came from outside content and "
            "has not been approved for execution (path+digest approval required)"
        )
        uncheckable = (
            f"execution-risk taint: {candidate} cannot be checked against "
            "tainted content (unreadable); refusing while tainted content exists"
        )
        if self.is_tainted(path):
            return tainted
        try:
            info = os.lstat(path)
        except PermissionError:
            return uncheckable if has_taint() else None
        except OSError:
            # Missing, or not a usable path name: nothing there runs.
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
            return None
        if info.st_size > _MAX_CANDIDATE_BYTES:
            if info.st_size not in oversize():
                return None
            return (
                f"execution-risk taint: {candidate} is too large to fingerprint "
                "and has the size of tainted content; it may be a copy"
            )
        if not digests():
            return None
        digest = _content_digest(path)
        if not digest:
            return uncheckable
        return tainted if digest in digests() else None


_MAX_CANDIDATES = 512
_MAX_GLOB_MATCHES = 256
_VAR_RE = re.compile(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))")
_ASSIGNMENT_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.DOTALL)


def _expand_variables(token: str, env: dict[str, str]) -> list[str]:
    """`token` with $VAR/${VAR} expanded from `env`, plus fallbacks.

    An unknown variable cannot be resolved, but the path suffix after it
    (`$DIR/sub/evil.py` -> `sub/evil.py`) is still a candidate worth
    checking against the cwd: refusing when that suffix is tainted is
    conservative in the safe direction. `~`/`~/` expand to $HOME.
    """
    unknown = False

    def replace(match: re.Match[str]) -> str:
        nonlocal unknown
        name = match.group(1) or match.group(2)
        if name in env:
            return env[name]
        unknown = True
        return match.group(0)

    expanded = _VAR_RE.sub(replace, token)
    if expanded == "~" or expanded.startswith("~/"):
        expanded = env.get("HOME", "~") + expanded[1:]
    results = [expanded]
    if unknown:
        suffix = _VAR_RE.sub("", token).lstrip("/")
        if suffix and suffix != token:
            results.append(suffix)
    return results


def _token_candidates(token: str, base: Path, env: dict[str, str]) -> list[str]:
    """Candidates one token could name: variable/glob expansion, the
    `--flag=value` / `NAME=value` value half, colon-list members, a
    path-like token resolved against `base`, and a bare token naming an
    existing file in `base` (`python evil.py`)."""
    if not token or len(token) > 4096 or "\0" in token:
        return []
    pieces = [token]
    if "=" in token:
        pieces.append(token.split("=", 1)[1])
    candidates: list[str] = []
    for piece in pieces:
        for member in (
            piece.split(":") if piece.count(":") and "/" in piece else [piece]
        ):
            for expanded in _expand_variables(member, env):
                if not expanded or expanded.startswith("-"):
                    continue
                if glob.has_magic(expanded):
                    try:
                        matches = sorted(
                            glob.glob(
                                expanded,
                                root_dir=None if Path(expanded).is_absolute() else base,
                                recursive="**" in expanded,
                            )
                        )[:_MAX_GLOB_MATCHES]
                    except (OSError, ValueError):
                        matches = []
                    for match in matches:
                        path = Path(match)
                        candidates.append(
                            str(path if path.is_absolute() else base / path)
                        )
                    continue
                if "/" in expanded:
                    path = Path(expanded)
                    candidates.append(str(path if path.is_absolute() else base / path))
                elif len(expanded) <= 255:
                    try:
                        if (base / expanded).is_file():
                            candidates.append(str(base / expanded))
                    except OSError:
                        pass
    return candidates


def _command_string_paths(command: str, base: Path | None = None) -> list[str]:
    """Path candidates in a shell/-c string, with cd/variable tracking.

    Conservative heuristic (see the module docstring: not a boundary).
    Segments are split on shell operators; `cd`/`pushd` move the
    effective directory for later segments, `NAME=value` assignments
    (standalone or command-prefixed) feed variable expansion for later
    tokens, and every token goes through `_token_candidates` against the
    effective directory. `cd sub && python evil.py`, `X=sub; $X/evil.py`,
    `sh -c './*.sh'` and `FOO=$HOME/x ./run` all resolve to the file
    that would actually run. Assignments persisting past their command
    and cd persisting out of a subshell are deliberate over-approximations.
    """
    effective = base or Path.cwd()
    env = dict(os.environ)
    env.setdefault("HOME", str(Path.home()))
    env["PWD"] = str(effective)
    try:
        lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        tokens = re.split(r"([;|&]+)", command)
    segments: list[list[str]] = [[]]
    for token in tokens:
        if token in (";", "&&", "||", "|", "&", "\n"):
            segments.append([])
        else:
            segments[-1].append(token)
    candidates: list[str] = []
    for segment in segments:
        index = 0
        while index < len(segment):
            match = _ASSIGNMENT_RE.match(segment[index])
            if not match:
                break
            value = _expand_variables(match.group(2), env)[0]
            env[match.group(1)] = value
            candidates.extend(_token_candidates(segment[index], effective, env))
            index += 1
        rest = segment[index:]
        if rest and rest[0] in ("cd", "pushd"):
            target = rest[1] if len(rest) > 1 else env.get("HOME", "~")
            if target == "-":
                target = env.get("OLDPWD", str(effective))
            expanded = _expand_variables(target, env)[0]
            if glob.has_magic(expanded):
                matches = _token_candidates(expanded, effective, env)
                expanded = matches[0] if matches else expanded
            path = Path(expanded)
            effective = Path(
                os.path.normpath(path if path.is_absolute() else effective / path)
            )
            env["PWD"] = str(effective)
            rest = rest[2:] if len(rest) > 1 else []
        for token in rest:
            # Redirection operators and their punctuation debris name no
            # code; the token after `>` is still scanned as a candidate,
            # which is conservative (writing over a tainted file is not
            # execution, but the check only refuses in enforce mode and
            # the path being tainted is the signal that matters).
            if token in (">", ">>", "<", "<<", "(", ")", "{", "}"):
                continue
            for part in re.split(r"[<>(),]+", token):
                if part:
                    candidates.extend(_token_candidates(part, effective, env))
        if len(candidates) >= _MAX_CANDIDATES:
            break
    return list(dict.fromkeys(candidates))[:_MAX_CANDIDATES]


def _execution_candidates(argv: list[str], base: Path) -> list[str]:
    """Every argv fragment that could name code about to run.

    argv[0] (and its PATH resolution when bare); every argument through
    `_token_candidates` (path separator, bare existing file in the cwd,
    glob expansion, $VAR expansion, `--flag=value` values); and the
    cd/variable-aware scan of any `-c`/`-e` command string. Heuristic,
    not a boundary -- see the module docstring.
    """
    env = dict(os.environ)
    env.setdefault("HOME", str(Path.home()))
    env["PWD"] = str(base)
    candidates: list[str] = [argv[0]]
    candidates.extend(_token_candidates(argv[0], base, env))
    if "/" not in argv[0]:
        found = shutil.which(argv[0])
        if found:
            candidates.append(found)
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in ("-c", "-e") and index + 1 < len(argv):
            candidates.extend(_command_string_paths(argv[index + 1], base))
            index += 2
            continue
        index += 1
        match = _ASSIGNMENT_RE.match(arg)
        if match:
            env[match.group(1)] = _expand_variables(match.group(2), env)[0]
        candidates.extend(_token_candidates(arg, base, env))
        if len(candidates) >= _MAX_CANDIDATES:
            break
    return list(dict.fromkeys(candidates))[:_MAX_CANDIDATES]


def jail_taint_paths(registry: TaintRegistry | None = None) -> list[Path]:
    """Taint roots the jail must make non-executable, by taint mode.

    Only `enforce` builds the noexec layer. `warn` means the broker logs
    and lets execution proceed; a kernel-level exec refusal in warn mode
    would make jailed spawns enforce while brokered commands warn, which
    is neither mode. `off` is the operator disabling the gate entirely.

    In enforce mode a corrupt registry raises TaintRegistryCorrupt and
    the caller refuses the spawn (fail-closed). In warn mode corruption
    is logged and the jail starts without the layer, matching
    `check_execution`'s warn behaviour.
    """
    mode = taint_mode()
    if mode == "off":
        return []
    registry = registry or TaintRegistry()
    if mode == "warn":
        corruption = registry.corruption()
        if corruption is not None:
            logger.warning(
                "taint (warn): %s; jail noexec layer not applied", corruption
            )
        return []
    return registry.tainted_paths()


# -- fetch marking ----------------------------------------------------------

_GIT_CLONE_VALUE_FLAGS = frozenset(
    {
        "-b",
        "--branch",
        "-o",
        "--origin",
        "-c",
        "--config",
        "--depth",
        "--template",
        "--separate-git-dir",
        "--reference",
        "--reference-if-able",
        "--filter",
        "-j",
        "--jobs",
        "--server-option",
        "--bundle-uri",
        "--recurse-submodules",
        "-u",
        "--upload-pack",
    }
)


def _positionals(args: list[str], value_flags: frozenset[str]) -> list[str]:
    """Positional arguments, skipping flag values (separate and attached)."""
    out: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        if arg == "--":
            out.extend(args[index + 1 :])
            break
        if arg.startswith("--") and "=" in arg:
            index += 1
            continue
        if arg in value_flags:
            index += 2
            continue
        if arg.startswith("-") and arg != "-":
            # Attached short value: -bmain, -j4. Only when the flag is a
            # known value flag; boolean bundles (-vq) stay boolean.
            if len(arg) > 2 and arg[:2] in value_flags:
                index += 1
                continue
            index += 1
            continue
        out.append(arg)
        index += 1
    return out


def _flag_values(args: list[str], flags: tuple[str, ...]) -> list[str]:
    """Every value given to any of `flags` (separate, =attached, short-attached)."""
    values: list[str] = []
    index = 0
    while index < len(args):
        arg = args[index]
        matched = False
        for flag in flags:
            if arg == flag and index + 1 < len(args):
                values.append(args[index + 1])
                index += 1
                matched = True
                break
            if flag.startswith("--") and arg.startswith(flag + "="):
                values.append(arg[len(flag) + 1 :])
                matched = True
                break
            if (
                len(flag) == 2
                and arg.startswith(flag)
                and len(arg) > 2
                and not arg.startswith("--")
            ):
                values.append(arg[2:].lstrip("="))
                matched = True
                break
        index += 1
        _ = matched
    return values


def _url_basename(url: str, default: str = "") -> str:
    name = unquote(urlsplit(url).path).rstrip("/").rsplit("/", 1)[-1]
    return name or default


def _collapse_targets(targets: list[Path]) -> list[Path]:
    """Deduped targets with nested ones dropped (the ancestor's taint
    already covers them, and marking both only re-digests the subtree)."""
    kept: list[Path] = []
    for target in sorted(
        {Path(os.path.normpath(t)) for t in targets},
        key=lambda t: (len(t.parts), str(t)),
    ):
        if not any(target.is_relative_to(parent) for parent in kept):
            kept.append(target)
    return kept


def _archive_scan(archive: Path, dest_dir: Path) -> tuple[list[Path], bool]:
    """(taint targets, mark-whole-subtree) for one extracted archive.

    Every entry's *resolved* destination is judged, not its top-level
    name: an entry written through a planted symlink lands wherever the
    link points, and only the resolved path names that file. Contained
    entries contribute their top-level destination (marking it covers
    the subtree); entries resolving outside `dest_dir` contribute the
    resolved outside path itself.

    The whole extraction subtree is marked instead of (in addition to
    any outside destinations) whenever the archive's shape cannot be
    trusted entry-by-entry: absolute or `..` (slip) entry names,
    symlink/hardlink/device/fifo entries (later entries can be written
    through them), an unreadable/corrupt archive, or any parsing bound
    exceeded. Parsing is bounded and streaming: the archive file size is
    checked before opening, zip entries are counted from the central
    directory without decompressing, tar is read in stream mode
    (`r|*`) and abandoned the moment the entry-count or declared
    decompressed-bytes bound is crossed -- a member whose declared size
    crosses the bound stops the scan before its data is read through.
    """
    dest_resolved = dest_dir.resolve()
    targets: list[Path] = []
    whole = False
    entries_seen = 0
    declared_bytes = 0

    def judge(name: str, size: int, unsafe_shape: bool) -> bool:
        """Record one entry. False means: stop scanning (bound crossed)."""
        nonlocal whole, entries_seen, declared_bytes
        entries_seen += 1
        declared_bytes += max(size, 0)
        if (
            entries_seen > MAX_ARCHIVE_ENTRIES
            or declared_bytes > MAX_ARCHIVE_UNCOMPRESSED_BYTES
        ):
            whole = True
            return False
        if unsafe_shape or len(name.encode("utf-8", "surrogatepass")) > (
            MAX_ARCHIVE_ENTRY_NAME_BYTES
        ):
            whole = True
        normalized = name.replace("\\", "/")
        if normalized.startswith("/") or re.match(r"^[A-Za-z]:/", normalized):
            whole = True
            if normalized.startswith("/"):
                targets.append(Path(normalized).resolve())
            return True
        parts = [part for part in normalized.split("/") if part not in ("", ".")]
        if not parts:
            return True
        if ".." in parts:
            whole = True
            targets.append(dest_dir.joinpath(*parts).resolve())
            return True
        resolved = dest_dir.joinpath(*parts).resolve()
        if resolved.is_relative_to(dest_resolved):
            targets.append(dest_dir / parts[0])
        else:
            whole = True
            targets.append(resolved)
        return True

    try:
        archive_size = archive.stat().st_size
    except OSError:
        return [], True
    if archive_size > MAX_ARCHIVE_FILE_BYTES:
        return [], True
    try:
        if zipfile.is_zipfile(archive):
            with zipfile.ZipFile(archive) as bundle:
                for info in bundle.infolist():
                    mode = info.external_attr >> 16
                    unsafe = stat.S_ISLNK(mode) or (
                        bool(mode) and not (stat.S_ISREG(mode) or stat.S_ISDIR(mode))
                    )
                    if not judge(info.filename, info.file_size, unsafe):
                        break
        else:
            with tarfile.open(archive, "r|*") as bundle:
                for member in bundle:
                    unsafe = not (member.isfile() or member.isdir())
                    if not judge(member.name, member.size, unsafe):
                        break
    except (OSError, tarfile.TarError, zipfile.BadZipFile, EOFError):
        whole = True
    if entries_seen == 0 and not whole:
        # A readable but empty archive extracted nothing. (An unreadable
        # one took the except path above and marks the whole subtree:
        # the extraction command succeeded, so something may have landed
        # that this parse could not see.)
        return [], False
    return _collapse_targets(targets), whole


def _fetch_targets(argv: list[str], cwd: Path) -> list[Path]:
    """Paths a successful fetch command brought in, best-effort per tool."""
    program = Path(argv[0]).name
    args = argv[1:]
    targets: list[Path] = []

    def add(raw: str | Path) -> None:
        path = Path(raw)
        targets.append(path if path.is_absolute() else cwd / path)

    if program == "git" and args[:1] == ["clone"]:
        positional = _positionals(args[1:], _GIT_CLONE_VALUE_FLAGS)
        if len(positional) >= 2:
            add(positional[1])
        elif positional:
            name = positional[0].rstrip("/").rsplit("/", 1)[-1]
            # `git clone git@host:repo.git` has no slash before the repo.
            name = name.rsplit(":", 1)[-1]
            add(name.removesuffix(".git"))
        return targets

    if program == "curl":
        for value in _flag_values(args, ("-o", "--output")):
            if value != "-":
                add(value)
        urls = [a for a in args if "://" in a]
        if any(a in ("-O", "--remote-name", "--remote-name-all") for a in args) or any(
            a.startswith("-") and not a.startswith("--") and "O" in a[1:]
            for a in args
            if a not in ("-o",)
        ):
            for url in urls:
                name = _url_basename(url)
                if name:
                    add(name)
        return targets

    if program == "wget":
        outputs = _flag_values(args, ("-O", "--output-document"))
        prefixes = _flag_values(args, ("-P", "--directory-prefix"))
        prefix = Path(prefixes[-1]) if prefixes else Path(".")
        if outputs:
            for value in outputs:
                if value != "-":
                    add(value)
        else:
            for url in (a for a in args if "://" in a):
                add(prefix / _url_basename(url, "index.html"))
        return targets

    if program in ("tar", "unzip"):
        if program == "tar":
            # Extraction only: creating/listing an archive brings nothing in.
            mode_letters = ""
            for arg in args:
                if arg.startswith("-") and not arg.startswith("--"):
                    mode_letters += arg[1:]
                elif not arg.startswith("-") and all(c.isalpha() for c in arg):
                    mode_letters += arg
                    break
            if (
                "x" not in mode_letters
                and "--extract" not in args
                and "--get" not in args
            ):
                return targets
            directories = _flag_values(args, ("-C", "--directory"))
            archives = _flag_values(args, ("-f", "--file"))
            if not archives:
                # Combined spelling: `tar xf a.tgz` / `tar -xf a.tgz`, where f
                # is the last letter and the next argument is the archive.
                for index, arg in enumerate(args[:-1]):
                    letters = arg[1:] if arg.startswith("-") else arg
                    if letters.isalpha() and letters.endswith("f"):
                        archives = [args[index + 1]]
                        break
        else:
            # Listing/testing an archive extracts nothing.
            if any(
                arg.startswith("-")
                and not arg.startswith("--")
                and any(letter in arg[1:] for letter in "ltvz")
                for arg in args
            ):
                return targets
            directories = _flag_values(args, ("-d",))
            positional = _positionals(args, frozenset({"-d", "-P", "-x"}))
            archives = positional[:1]
        dest_dir = cwd
        if directories:
            dest = Path(directories[-1])
            dest_dir = dest if dest.is_absolute() else cwd / dest
            # An explicit extraction directory is tainted wholesale, as
            # before -- but the archive is still scanned, because a slip
            # or symlink entry lands outside it and only the resolved
            # destination names that file.
            targets.append(dest_dir)
        if not archives or archives == ["-"]:
            # Extraction from stdin / an unnamed archive: nothing to
            # parse, so the whole extraction subtree is the target.
            targets.append(dest_dir)
            return _collapse_targets(targets)
        for archive in archives:
            path = Path(archive)
            if not path.is_absolute():
                path = cwd / path
            scanned, whole = _archive_scan(path, dest_dir)
            targets.extend(scanned)
            if whole:
                targets.append(dest_dir)
        return _collapse_targets(targets)

    if program == "gh" and args[:2] == ["release", "download"]:
        directories = _flag_values(args[2:], ("-D", "--dir"))
        if directories:
            add(directories[-1])
            return targets
        patterns = _flag_values(args[2:], ("-p", "--pattern"))
        for pattern in patterns:
            if not any(char in pattern for char in "*?["):
                add(pattern)
        if not patterns:
            logger.warning(
                "taint: gh release download without --dir/--pattern; "
                "downloaded files in %s are not individually tainted",
                cwd,
            )
        return targets

    # Generic download-output flags for the remaining fetch tools.
    for value in _flag_values(args, ("-o", "--output")):
        if value != "-":
            add(value)
    return targets


def maybe_mark_fetch(argv: list[str], cwd: Path) -> None:
    """After a successful fetch command, taint what it brought in."""
    if not argv or Path(argv[0]).name not in FETCH_COMMANDS:
        return
    if taint_mode() == "off":
        return
    registry = TaintRegistry()
    for target in _fetch_targets(argv, cwd):
        if target.exists():
            try:
                registry.mark(target, source=f"fetch:{Path(argv[0]).name}")
            except ValueError as exc:
                logger.error("taint: could not mark %s (%s)", target, exc)


# -- operator CLI -----------------------------------------------------------
# Wired as the `cotf-taint` entry point by the coordinator; the shim name is
# reserved in commands.RESERVED_SHIM_NAMES so the stale sweep keeps it.


def main(argv: list[str] | None = None) -> int:
    """`cotf-taint list|clear` -- inspect and clear taint, with approval."""
    parser = argparse.ArgumentParser(prog="cotf-taint")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list", help="list tainted paths with their digests")
    clear = sub.add_parser("clear", help="clear one taint, bound to its current digest")
    clear.add_argument("path")
    clear.add_argument(
        "--approver", required=True, help="who approved executing this content"
    )
    clear.add_argument(
        "--digest",
        required=True,
        help="the exact digest from `cotf-taint list` that was approved",
    )
    args = parser.parse_args(argv)
    registry = TaintRegistry()
    corruption = registry.corruption()
    if corruption is not None:
        print(f"cotf-taint: {corruption}", file=sys.stderr)
        return 1
    if args.command == "list":
        entries = registry.entries()
        if not entries:
            print("no tainted paths")
        for entry in entries:
            state = (
                f"cleared by {entry.cleared_by}" if entry.cleared_digest else "tainted"
            )
            print(f"{entry.path}\t{entry.digest or '-'}\t{entry.source}\t{state}")
        return 0
    if registry.clear(Path(args.path), args.digest, args.approver):
        print(f"cleared {args.path} (approver={args.approver})")
        return 0
    print(
        "cotf-taint: clear refused (unknown path, or digest does not match "
        "current content; re-run `cotf-taint list`)",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())

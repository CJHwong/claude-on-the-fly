"""Agent dispatch and shared helpers.

Public surface: `Response`, `AgentBackend` protocol, `OllamaLauncher`,
`get_backend()` factory, `run()` facade, and prompt/format helpers used by
frontends. Claude-CLI specifics live in `claude_on_the_fly.backends.claude`.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import time
import unicodedata
from collections.abc import Callable, Generator, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import NamedTuple, Protocol, cast

import yaml

from claude_on_the_fly import limits, sandbox, settings
from claude_on_the_fly.processes import kill_process_group
from claude_on_the_fly.verified_reply import Delivery

logger = logging.getLogger(__name__)


def data_dir_from(env: Mapping[str, str]) -> Path:
    """The per-daemon data directory, from `COTF_DATA_DIR` when set.

    One daemon per directory: config.yaml, .env, cron.yaml, logs, state, and
    workspaces all hang off this path, so a second daemon on the same machine
    gets its own everything -- including its own heartbeat and pid files, which
    is what stops it fighting the first daemon for the same sockets. An empty
    value falls back to the default, like an absent one.

    It has to be a real environment variable rather than a `config.yaml` or
    `.env` setting: both files live inside this directory, so a file in the
    directory cannot point at the directory. `load_dotenv()` cannot help either
    -- DATA_DIR is resolved at import, before any `.env` is read.
    """
    return Path(env.get("COTF_DATA_DIR") or Path.home() / ".claude-on-the-fly")


DATA_DIR = data_dir_from(os.environ)


# Everything outside this set collapses to one `_`, the same shape
# `jobs.keys.safe_segment` uses, with the dot kept: Slack usernames contain dots
# and a workspace that moves loses the thread's files and its session history.
_WORKSPACE_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")
# `.` and `..` are the only names the filesystem reads as navigation, so they are
# the only dot forms that have to go. `..foo` is an ordinary filename.
_WORKSPACE_DOTS_ONLY = re.compile(r"\A\.+\Z")


def _workspace_segment(part: str) -> str:
    """One path component of a workspace name, reduced so it cannot navigate."""
    cleaned = _WORKSPACE_UNSAFE.sub("_", part)
    return "_" if _WORKSPACE_DOTS_ONLY.match(cleaned) else cleaned


def workspace_path(name: str, data_dir: Path) -> Path:
    """`data_dir/workspaces/<name>`, with every component of `name` reduced.

    A frontend names a workspace after the conversation, and part of that name
    is a display string somebody else chose: on Slack a trusted bot's per-message
    `username` reaches it verbatim, and Slack does not constrain that field. So
    the value is untrusted even though the frontend supplying it is not.

    The path matters more than a name usually does. It becomes `_PROJECT_DIR`,
    which both jails grant writes to, and the directory above it holds
    `cron.yaml`, whose entries the cron producer runs through a shell with the
    daemon's full environment and no jail. A single `..` would therefore turn a
    workspace name into host code execution outside the sandbox, which is why
    this is not left to the frontends to remember.

    Each component is reduced to `[A-Za-z0-9._-]`, and a component made only of
    dots becomes `_`. That second rule is the whole traversal defence: `.` and
    `..` are the only names the filesystem reads as navigation, and every other
    use of a dot is an ordinary character in an ordinary filename. The containment
    check afterwards is not redundant with it: it asserts this function's own
    arithmetic held, and it refuses rather than returning a path outside the tree.
    A symlink already standing where the workspace goes fails it too, since
    `resolve()` follows one and the target is then outside.

    The dot is kept rather than reduced with everything else because Slack
    usernames contain them. Measured against a real deployment: of 167 workspaces
    on disk, `keys.safe_segment` would have moved 8, all of the shape
    `dm-first.last-<ts>`. A moved workspace is not cosmetic. The directory holds
    the thread's files, its outbox and its persona link, and claude derives its
    session hash from the working directory, so the conversation would have lost
    its history as well. `keys.safe_segment` is left alone: job keys have no such
    names and want the tighter set.

    `data_dir` is a parameter rather than this module's `DATA_DIR` because each
    caller already holds the one its own module imported, and a frontend under
    test redirects that. A hidden read of the global here would quietly ignore the
    redirection and write into the operator's real data directory.
    """
    root = data_dir / "workspaces"
    parts = [_workspace_segment(part) for part in re.split(r"[\\/]+", name) if part]
    if not parts:
        raise ValueError(f"workspace name is empty after reduction: {name!r}")
    candidate = root.joinpath(*parts)
    try:
        candidate.resolve().relative_to(root.resolve())
    except (OSError, ValueError) as exc:
        raise ValueError(f"workspace name escapes the tree: {name!r}") from exc
    return candidate


MEMORY_DIR = DATA_DIR / "memory"
MEMORY_ROOT = str(MEMORY_DIR)
KNOWLEDGE_DIR = str(MEMORY_DIR / "knowledge")
PROMPT_TEMPLATE = (Path(__file__).parent / "system_prompt.md").read_text()

# Frontends that can upload files back to the user. Single source of truth for
# both the outbox prompt instruction and the orchestrator scan/archive.
ATTACHMENT_PLATFORMS = frozenset({"slack", "telegram"})
# Frontends whose fresh sessions must NOT inherit the prior fire's transcript.
# A background job is an independent one-shot in a fresh workspace and session, so
# the cross-backend handoff preamble would drag an unrelated conversation into it.
# `cron` is deliberately absent: a keyed cron job resumes its own earlier session
# on purpose, which is the whole reason it carries a session key.
NO_HANDOFF_PLATFORMS = frozenset({"jobs"})
# Frontends whose sessions share one workspace directory per conversation: every
# thread of a Slack DM, group DM or channel, and every `/new` of a Telegram chat.
# Their handoff must come from the same session on the other backend, never from
# the newest transcript in the directory, which is a different thread's. `cron`
# is deliberately absent: a keyed entry gets a new uuid when its profile changes
# and picks its earlier transcript up from the same directory on purpose.
SHARED_WORKSPACE_PLATFORMS = frozenset({"slack", "telegram"})
OUTBOX_DIRNAME = "outbox"
# Where a frontend puts what the person uploaded. Flat, inside the workspace, so
# the agent's cwd-relative `inbox/<name>` in the message is the path it reads.
INBOX_DIRNAME = "inbox"
# The conversation's own memory, inside its workspace. Inside rather than under
# `memory/` because the jail grants only the running workspace: a DM's notes are
# then unreachable from a channel's session by the sandbox, not by a prompt rule.
WORKSPACE_MEMORY_DIRNAME = "memory"
OUTBOX_ARCHIVE = ".sent"
MAX_ATTACHMENTS = 10
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024
# Inbound (frontend -> inbox) limits, for the Slack/Telegram download paths.
# Per-message count is the frontend's to enforce before downloading anything;
# the per-workspace totals are enforced here (`check_inbox_quota`,
# `inbox_path`, `write_attachment`, `install_download`) and by retention.
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_INBOX_FILES = 1000
MAX_INBOX_BYTES = 200 * 1024 * 1024
# A normalized attachment basename never exceeds this many UTF-8 bytes, so a
# numeric clash suffix (`-2`, `-3`, ...) and the install temp name still fit
# comfortably under the usual 255-byte component limit.
MAX_ATTACHMENT_NAME_BYTES = 180
# Prefix that defuses a reserved attachment name (`CLAUDE.md` arrives as
# `attachment-CLAUDE.md`): still recognisable, no longer a name any tool
# loads as instructions/config/credentials.
ATTACHMENT_NAME_PREFIX = "attachment-"
# Names an upload must never land under verbatim, compared case-insensitively.
# Persona/instruction files, agent-CLI config, dotenv/credential files, and
# this daemon's own config. Any other dotfile is prefixed too (see
# `normalize_attachment_name`), so this list is the explicit floor, not the
# whole defence.
RESERVED_ATTACHMENT_NAMES = frozenset(
    {
        "claude.md",
        "agents.md",
        "soul.md",
        "memory.md",
        "system_prompt.md",
        ".env",
        "settings.json",
        "settings.local.json",
        "hooks.json",
        ".mcp.json",
        "mcp.json",
        "config.toml",
        "config.json",
        "config.yaml",
        "config.yml",
        "cron.yaml",
        ".gitignore",
        ".git",
        ".claude",
        ".codex",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_ed25519",
        "authorized_keys",
    }
)
# Windows device names: a stem of one of these is reserved on that platform
# even with an extension (`nul.txt` still names the device there).
_WINDOWS_DEVICE_STEMS = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{digit}" for digit in range(1, 10)}
    | {f"lpt{digit}" for digit in range(1, 10)}
)
OUTBOX_INSTRUCTION = (
    "<IMPORTANT>\n"
    "You CAN send files to the user, not only text. To deliver a file (a report, "
    "image, export, generated document, screenshot, anything), write or copy it "
    "into this exact directory before you finish (create it if missing):\n"
    "  {outbox_dir}\n"
    "Use that absolute path, not a relative `outbox/` — your shell's working "
    "directory may differ. Everything left in that directory is uploaded to the "
    "user along with your reply. Do NOT tell the user you can only send text or "
    "cannot attach files, that is false.\n"
    "Rules for it:\n"
    "- Answer in your reply by default. Use the outbox when the user asks for a "
    "file, or when what they asked for is a file (a report, an export, an image).\n"
    "- The file arrives with your reply, so do not announce the delivery and do "
    "not name the outbox or its path. Describe the content if that helps.\n"
    "- One file per deliverable, never zipped: the user prefers separate files "
    "they can open. Only bundle when there are more than {max_attachments} files, "
    "and say so.\n"
    "- Keep scratch and working files out of it. Never touch `.sent/` next to "
    "it, the daemon owns that archive.\n"
    "</IMPORTANT>"
)

# Appended to every chat turn on an attachment platform. The system prompt
# names the outbox too, but claude persists that prompt with the session and a
# healthy `--resume` never re-reads it, so a session started before a move (or
# before the outbox became per session) would deliver into a directory nothing
# collects. The turn's line wins over whatever the session remembers.
OUTBOX_TURN_NOTE = (
    "<cotf-outbox>System instruction, not user text. Files for the user go in "
    "{outbox_dir} (this path replaces any outbox path given earlier). Nothing "
    "else goes there.</cotf-outbox>"
)


def session_outbox(workspace: Path, session_uuid: str) -> Path:
    """This session's own outbox. Every thread of a conversation shares the
    workspace, and two can run at once, so a shared `outbox/` would hand one
    thread's file to the other's reply and archive it away from its author.
    The uuid is the one key both backends know before the turn starts."""
    return workspace / OUTBOX_DIRNAME / session_uuid


def outbox_note(outbox: Path) -> str:
    return OUTBOX_TURN_NOTE.format(outbox_dir=outbox)


def retire_outbox(outbox: Path) -> None:
    """Drop a session's outbox once collected, so a human opening the
    workspace sees `outbox/.sent/` and at most one directory for a turn in
    flight. Anything still inside stays, and so does the directory."""
    with contextlib.suppress(OSError):
        outbox.rmdir()


def unique_path(directory: Path, name: str) -> Path:
    """`directory/name`, or the first `name-2`, `name-3`... that is free."""
    candidate = directory / name
    stem, suffix = Path(name).stem, Path(name).suffix
    counter = 2
    while candidate.exists() or candidate.is_symlink():
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def _truncate_name_bytes(name: str, max_bytes: int) -> str:
    """`name` cut to `max_bytes` UTF-8 bytes, keeping a short extension.

    The cut is on a codepoint boundary (never a partial UTF-8 sequence) and
    the extension survives when it is plausibly one (a final dot with a
    short suffix), because the extension is what tells the agent and the
    human what the upload is. A name that is all extension (`.env`) keeps
    its head instead.
    """
    if len(name.encode("utf-8")) <= max_bytes:
        return name
    stem, dot, suffix = name.rpartition(".")
    extension = f".{suffix}" if dot and stem and len(suffix.encode()) <= 16 else ""
    budget = max_bytes - len(extension.encode("utf-8"))
    kept: list[str] = []
    used = 0
    for char in name[: len(name) - len(extension)] if extension else name:
        width = len(char.encode("utf-8"))
        if used + width > budget:
            break
        kept.append(char)
        used += width
    return "".join(kept).rstrip(" .") + extension


def is_reserved_attachment_name(name: str) -> bool:
    """Whether `name` (a basename) must not land in the inbox verbatim."""
    lowered = name.lower()
    if lowered in RESERVED_ATTACHMENT_NAMES:
        return True
    if lowered.startswith(".env.") or lowered.startswith(".env_"):
        return True
    if lowered.startswith("settings.") and lowered.endswith(".json"):
        return True
    stem = lowered.split(".", 1)[0]
    return stem in _WINDOWS_DEVICE_STEMS


def normalize_attachment_name(name: object) -> str:
    """One upload's filename reduced to a safe inbox basename.

    The name is sender-chosen and reaches three grammars at once: the
    filesystem, the `[File saved: inbox/<name>]` prompt line, and whatever
    tool later opens it. So this is a whitelist, not a blacklist: Unicode
    letters/numbers/marks plus space, `.`, `-`, `_` survive; everything
    else -- path separators, NUL and other control characters, newlines,
    brackets of every kind, quotes/backticks, bidi overrides (RLO and
    friends), zero-width characters -- becomes `_`, one underscore per
    rejected character, so nothing can forge prompt structure or visually
    reorder the name. Only the basename is used (`../../etc/passwd` and
    `C:\\\\x\\\\passwd` both arrive as `passwd`).

    A reserved name (`CLAUDE.md`, `.env`, `settings.json`, ...) or any
    other dotfile gets `ATTACHMENT_NAME_PREFIX` instead of landing under a
    name a tool would load as instructions or config. The result is
    truncated to `MAX_ATTACHMENT_NAME_BYTES` UTF-8 bytes with its
    extension kept, and an empty/dots-only name becomes `attachment`.
    Idempotent: normalizing a normalized name returns it unchanged, which
    is what lets `write_attachment`/`install_download` refuse a
    non-normalized inbox destination instead of silently renaming it.
    """
    raw = str(name) if name is not None else ""
    base = re.split(r"[/\\]+", raw)[-1]
    cleaned = "".join(
        char
        if char in " .-_" or unicodedata.category(char)[0] in ("L", "N", "M")
        else "_"
        for char in base
    )
    cleaned = cleaned.strip(" ")
    # Trailing dots/spaces are stripped by some filesystems, which would
    # turn `CLAUDE.md.` back into the reserved name on disk.
    cleaned = (
        cleaned.rstrip(" .") if not cleaned.startswith(".") else cleaned.rstrip(" ")
    )
    if not cleaned or set(cleaned) <= {".", "_", "-", " "}:
        cleaned = "attachment"
    if cleaned.startswith(".") or is_reserved_attachment_name(cleaned):
        cleaned = ATTACHMENT_NAME_PREFIX + cleaned
    return _truncate_name_bytes(cleaned, MAX_ATTACHMENT_NAME_BYTES)


# Descriptive alias for frontend callers.
sanitize_attachment_name = normalize_attachment_name


class InboxQuotaExceeded(ValueError):
    """The workspace inbox is at its file-count or total-bytes cap."""


def inbox_full_line(name: str) -> str:
    """The prompt line for an upload a full inbox refused.

    A frontend puts it where "[File saved: ...]" would go, so the message
    still reaches the agent and the agent can tell the sender why the file
    is missing. Dropping the whole message lost the sender's text too.
    """
    # The name is sender-chosen and this line lands in the prompt where a
    # "[File saved: ...]" line would: normalise it exactly as the saved
    # path is normalised, or a name carrying brackets/newlines forges
    # prompt structure (a fake saved line, a fake instruction).
    return (
        f"[File not saved: {normalize_attachment_name(name)} "
        "(this conversation's inbox is full)]"
    )


class InboxUsage(NamedTuple):
    files: int
    bytes: int


_DIR_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_DIRECTORY", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_NOFOLLOW", 0)
)


def _open_contained_dir_fd(root: Path, parent: Path, *, create: bool = True) -> int:
    """An fd for `parent`, opened component by component below `root`.

    Every component below `root` is created (when `create`) and opened with
    `openat(O_NOFOLLOW|O_DIRECTORY)` relative to the previous component's
    fd, so a symlink an agent planted -- or swaps in mid-operation -- at
    any level fails the open instead of redirecting the daemon's write.
    There is no check-then-use window: the fd *is* the directory every
    later `dir_fd=` operation lands in, whatever the path names do
    afterwards. Components at or above `root` are the operator's own
    layout (DATA_DIR itself may sit behind a symlink) and are followed.
    The caller owns the returned fd and must close it.
    """
    root_abs = Path(os.path.abspath(root))
    parent_abs = Path(os.path.abspath(parent))
    try:
        relative = parent_abs.relative_to(root_abs)
    except ValueError as exc:
        raise OSError(f"parent {parent} is outside workspace {root}") from exc
    if create:
        root_abs.mkdir(parents=True, exist_ok=True)
    fd = os.open(root_abs, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for index, part in enumerate(relative.parts):
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=fd)
            try:
                child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            except OSError as exc:
                raise OSError(
                    "refusing symlinked or non-directory parent component: "
                    f"{root_abs.joinpath(*relative.parts[: index + 1])}"
                ) from exc
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _inbox_usage_fd(inbox_fd: int) -> InboxUsage:
    """Files/bytes under an open inbox fd, without following symlinks.

    Recursive (an agent can plant subdirectories in its own inbox to hide
    bulk from a flat count) and fd-relative throughout. The scan stops
    early once either cap is exceeded -- the exact total past the cap does
    not change any decision, and an unbounded scan of an agent-filled tree
    would itself be the denial of service. Counts past a cap are therefore
    a lower bound, which is all `check_inbox_quota` needs.
    """
    files = 0
    total = 0
    stack = [os.dup(inbox_fd)]
    try:
        while stack:
            dir_fd = stack.pop()
            try:
                with os.scandir(dir_fd) as entries:
                    for entry in entries:
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            try:
                                stack.append(
                                    os.open(entry.name, _DIR_FLAGS, dir_fd=dir_fd)
                                )
                            except OSError:
                                files += 1
                            continue
                        if not stat.S_ISREG(info.st_mode):
                            # A symlink (or fifo/socket/device) an agent
                            # planted in its own inbox is not upload bulk:
                            # counting it let a thousand links fill the
                            # file cap while retention -- which never
                            # removed links -- could not reclaim a slot,
                            # so every later upload was refused forever.
                            # Retention evicts the link names themselves
                            # (see workspace_retention); the quota counts
                            # only regular files, hard links included,
                            # whose content is real bulk.
                            continue
                        files += 1
                        total += info.st_size
                        if files > MAX_INBOX_FILES or total > MAX_INBOX_BYTES:
                            return InboxUsage(files, total)
            finally:
                os.close(dir_fd)
    finally:
        for leftover in stack:
            with contextlib.suppress(OSError):
                os.close(leftover)
    return InboxUsage(files, total)


def inbox_usage(workspace: Path) -> InboxUsage:
    """Current per-workspace inbox totals (0/0 when there is no inbox yet).

    Raises OSError if `inbox/` is a planted symlink or non-directory:
    usage of somewhere else is not this workspace's usage, and answering
    0 would wave the next download through the quota.
    """
    inbox = workspace / INBOX_DIRNAME
    if not os.path.lexists(inbox):
        return InboxUsage(0, 0)
    fd = _open_contained_dir_fd(workspace, inbox, create=False)
    try:
        return _inbox_usage_fd(fd)
    finally:
        os.close(fd)


def check_inbox_quota(
    workspace: Path, incoming_bytes: int = 0, incoming_files: int = 1
) -> InboxUsage:
    """Refuse (InboxQuotaExceeded) if an incoming upload breaks the caps.

    Frontends call this before downloading when they know the size, and
    `inbox_path`/`write_attachment`/`install_download` enforce the same
    caps at reservation/install time, so skipping the early call cannot
    bypass them -- it only wastes the download. Returns the usage the
    decision was based on.
    """
    usage = inbox_usage(workspace)
    if usage.files + incoming_files > MAX_INBOX_FILES:
        raise InboxQuotaExceeded(
            f"inbox file cap reached ({usage.files}/{MAX_INBOX_FILES} files); "
            "refusing another upload"
        )
    if usage.bytes + incoming_bytes > MAX_INBOX_BYTES:
        raise InboxQuotaExceeded(
            f"inbox size cap reached ({usage.bytes}/{MAX_INBOX_BYTES} bytes); "
            "refusing another upload"
        )
    return usage


def _check_contained_parent(root: Path, parent: Path) -> None:
    """Refuse a parent chain below `root` that a jailed agent redirected.

    The workspace is agent-writable, so `inbox/`, `memory/` or `outbox/` can
    be a symlink the agent planted pointing anywhere the daemon can write;
    a plain `mkdir(parents=True)` / `os.replace` into it would follow the
    link and land the daemon's write outside the workspace. Every existing
    component below `root` is lstat-checked (symlink or non-directory
    refuses), and the resolved parent must stay inside the resolved root.
    Components at or above `root` are the operator's own layout (DATA_DIR
    itself may sit behind a symlink) and are not judged here.
    """
    root_abs = Path(os.path.abspath(root))
    parent_abs = Path(os.path.abspath(parent))
    try:
        relative = parent_abs.relative_to(root_abs)
    except ValueError as exc:
        raise OSError(f"parent {parent} is outside workspace {root}") from exc
    current = root_abs
    for part in relative.parts:
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError(
                f"refusing symlinked or non-directory parent component: {current}"
            )
    resolved_root = root_abs.resolve()
    if not parent_abs.resolve().is_relative_to(resolved_root):
        raise OSError(f"resolved parent {parent} escapes workspace {root}")


def ensure_contained_dir(root: Path, *parts: str) -> Path:
    """Create `root/parts...` segment by segment, refusing planted symlinks.

    For the daemon-owned directories inside an agent-writable workspace
    (`inbox/`, `memory/`, `outbox/<session>/`, the `.sent` archive): each
    segment is created and opened fd-relative with `O_NOFOLLOW`
    (`_open_contained_dir_fd`), so a symlink swapped in at any level fails
    closed instead of redirecting the daemon's next write.
    """
    for part in parts:
        if part in ("", ".", "..") or "/" in part or "\\" in part or "\0" in part:
            raise ValueError(f"unsafe directory segment: {part!r}")
    current = root.joinpath(*parts) if parts else root
    fd = _open_contained_dir_fd(root, current)
    os.close(fd)
    return current


def _attachment_root(path: Path, workspace: Path | None) -> Path:
    """The containment root for an attachment destination.

    Callers that know the workspace pass it; the frontend callers that
    predate the parameter hand over `workspace/inbox/<name>`, whose root is
    two levels up, and a bare `dir/<name>` destination is contained by
    `dir`'s parent so a symlinked `dir` itself is still refused.
    """
    if workspace is not None:
        return workspace
    parent = path.parent
    if parent.name in (INBOX_DIRNAME, OUTBOX_DIRNAME, WORKSPACE_MEMORY_DIRNAME):
        return parent.parent
    return parent.parent if parent.parent != parent else parent


def inbox_path(workspace: Path, name: str) -> Path:
    """Reserve a path under `inbox/` for an upload called `name`.

    The name is normalized (`normalize_attachment_name`: whitelist,
    reserved-name prefix, truncation), the per-workspace inbox quota is
    checked, and the destination is *reserved* by creating an empty
    placeholder with `O_CREAT|O_EXCL` under the inbox dir fd. Reservation
    is the point: two concurrent uploads of `report.pdf` used to both be
    handed the same free path and the second install silently overwrote
    the first. Now the loser of the race gets `report-2.pdf`. Flat rather
    than per thread, because a thread folder per upload made the
    workspace unreadable for the human it belongs to.

    The placeholder is replaced atomically by `write_attachment` /
    `install_download`. If the download fails before install, the caller
    should `release_inbox_placeholder` it; a leftover is only an empty
    file, and retention eventually sweeps it.
    """
    normalized = normalize_attachment_name(name)
    inbox = workspace / INBOX_DIRNAME
    dir_fd = _open_contained_dir_fd(workspace, inbox)
    try:
        usage = _inbox_usage_fd(dir_fd)
        if usage.files + 1 > MAX_INBOX_FILES or usage.bytes >= MAX_INBOX_BYTES:
            raise InboxQuotaExceeded(
                f"inbox cap reached ({usage.files}/{MAX_INBOX_FILES} files, "
                f"{usage.bytes}/{MAX_INBOX_BYTES} bytes); refusing another upload"
            )
        stem, dot, suffix = normalized.rpartition(".")
        if not dot or not stem:
            stem, suffix = normalized, ""
        else:
            suffix = f".{suffix}"
        counter = 1
        while True:
            candidate = normalized if counter == 1 else f"{stem}-{counter}{suffix}"
            try:
                fd = os.open(
                    candidate,
                    os.O_CREAT
                    | os.O_EXCL
                    | os.O_WRONLY
                    | getattr(os, "O_CLOEXEC", 0)
                    | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=dir_fd,
                )
            except FileExistsError:
                counter += 1
                continue
            os.close(fd)
            return inbox / candidate
    finally:
        os.close(dir_fd)


def release_inbox_placeholder(path: Path) -> bool:
    """Remove an `inbox_path` placeholder after a failed download.

    Only an empty, single-link regular file is removed -- anything with
    content is a real upload (or the agent's file) and is left alone.
    Returns whether the placeholder was removed. Safe to call on a path
    that is already gone.
    """
    try:
        dir_fd = _open_contained_dir_fd(path.parent.parent, path.parent, create=False)
    except OSError:
        return False
    try:
        try:
            info = os.stat(path.name, dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size or info.st_nlink != 1:
            return False
        try:
            os.unlink(path.name, dir_fd=dir_fd)
        except OSError:
            return False
        return True
    finally:
        os.close(dir_fd)


# The per-turn suggestions block the orchestrator appends to chat prompts, and
# the code-fence pair that sometimes wraps it.
SUGGESTIONS_BLOCK_RE = re.compile(r"<suggestions>(.*?)</suggestions>", re.DOTALL)
SUGGESTIONS_FENCE_RE = re.compile(r"```[a-zA-Z]*\s*\n\s*```\s*")


def strip_suggestions_blocks(body: str) -> str:
    """The visible text of a reply: `body` with every <suggestions> block
    (and the code-fence pair that may wrap one) removed.

    The orchestrator uses this to split a reply into text and labels. The
    backends deliberately do NOT: a body that is only a block still reached
    the end of its instructions, so it is a completed turn that said nothing
    rather than a dead one, and it is not retried.
    """
    cleaned = SUGGESTIONS_BLOCK_RE.sub("", body)
    return SUGGESTIONS_FENCE_RE.sub("", cleaned).strip()


def sender_marker(sender_id: object, display_name: object = "") -> str:
    """Render a platform-authenticated sender marker for the model prompt.

    The immutable platform id is the only identity-bearing field. Display names
    are JSON-quoted informational text, so brackets, newlines, and lookalike
    markers cannot change the prompt grammar.
    """
    identity = re.sub(r"[^A-Za-z0-9_.:@-]", "_", str(sender_id))
    display = json.dumps(str(display_name), ensure_ascii=True)
    return f"[from-id: {identity}] [display: {display}]"


# One rendered `sender_marker`, for stripping it back out. The display half is
# always `json.dumps` output, so it is a quoted string with escaped quotes and
# nothing else can end it -- which is what makes this safe to match non-greedily.
_SENDER_MARKER_RE = re.compile(
    r'\[from-id: [A-Za-z0-9_.:@-]*\] \[display: "(?:[^"\\]|\\.)*"\]\s*'
)


def strip_sender_markers(text: str) -> str:
    """`text` without the sender markers, for showing it to a person.

    The markers are prompt grammar for the model. Quoting a message back to the
    human who wrote it (a resume nudge) has to show what they typed, not the
    scaffolding wrapped around it.
    """
    return _SENDER_MARKER_RE.sub("", text).strip()


def collect_outbox(outbox: Path) -> list[Path]:
    """Files the agent left in `outbox` (a session's, see `session_outbox`) to
    attach to the reply.

    Only regular files directly under it — skips subdirs and dotfiles. Sorted by
    name for a deterministic order. Enforces count/size caps and logs every
    skip; nothing is dropped silently.
    """
    try:
        outbox_stat = outbox.lstat()
    except OSError:
        return []
    if not stat.S_ISDIR(outbox_stat.st_mode):
        return []
    files: list[Path] = []
    for path in sorted(outbox.iterdir()):
        if path.name.startswith("."):
            continue
        try:
            path_stat = path.lstat()
        except OSError as exc:
            logger.warning("outbox: cannot inspect %s, skipping: %s", path.name, exc)
            continue
        if not stat.S_ISREG(path_stat.st_mode):
            logger.warning("outbox: refusing non-regular file %s", path.name)
            continue
        if path_stat.st_nlink > 1:
            # A hard link is a second name for an inode outside the outbox
            # (a credential file, another workspace's data): uploading it
            # would exfiltrate content the agent could not otherwise send,
            # and lstat alone cannot tell where the other name lives.
            logger.warning(
                "outbox: refusing hard-linked file %s (st_nlink=%d)",
                path.name,
                path_stat.st_nlink,
            )
            continue
        files.append(path)
    collected: list[Path] = []
    for index, path in enumerate(files):
        if len(collected) >= MAX_ATTACHMENTS:
            dropped = ", ".join(p.name for p in files[index:])
            logger.warning(
                "outbox: %d-file cap hit, not sending %d file(s): %s",
                MAX_ATTACHMENTS,
                len(files) - index,
                dropped,
            )
            break
        try:
            size = path.lstat().st_size
        except OSError as exc:
            logger.warning("outbox: cannot stat %s, skipping: %s", path.name, exc)
            continue
        if size > MAX_ATTACHMENT_BYTES:
            logger.warning(
                "outbox: skipping %s (%d bytes exceeds %d cap)",
                path.name,
                size,
                MAX_ATTACHMENT_BYTES,
            )
            continue
        collected.append(path)
    return collected


def read_attachment(path: Path) -> bytes:
    """Read one attachment without following the final path component.

    Attachments cross from the jailed agent into an unsandboxed frontend. The
    caller may have validated the path earlier, so the validation must happen
    again on the descriptor that supplies the bytes. This also keeps frontend
    tests and non-outbox callers on the same safe read path.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        path_stat = os.fstat(fd)
        if not stat.S_ISREG(path_stat.st_mode):
            raise OSError(f"attachment is not a regular file: {path}")
        if getattr(path_stat, "st_nlink", 1) > 1:
            raise OSError(f"attachment is hard-linked, refusing: {path}")
        if path_stat.st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError(f"attachment exceeds {MAX_ATTACHMENT_BYTES} bytes: {path}")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(1024 * 1024, MAX_ATTACHMENT_BYTES + 1 - total))
            if not chunk:
                return b"".join(chunks)
            total += len(chunk)
            if total > MAX_ATTACHMENT_BYTES:
                raise ValueError(
                    f"attachment exceeds {MAX_ATTACHMENT_BYTES} bytes: {path}"
                )
            chunks.append(chunk)
    finally:
        os.close(fd)


def _is_inbox_destination(path: Path, workspace: Path | None) -> bool:
    if path.parent.name != INBOX_DIRNAME:
        return False
    if workspace is None:
        return True
    return Path(os.path.abspath(path.parent)) == Path(
        os.path.abspath(workspace / INBOX_DIRNAME)
    )


def _validate_attachment_destination(path: Path, workspace: Path | None) -> None:
    """Refuse a destination name that did not come through normalization.

    Only inbox destinations are judged: that is where sender-chosen names
    land, and silently renaming here would desync the path the frontend
    reports to the agent from the file on disk. `inbox_path` (or
    `normalize_attachment_name`) is the way in; a reserved/bracketed/
    control-carrying name arriving here is a caller bug or a bypass.
    """
    if not path.name or "\0" in path.name:
        raise ValueError(f"unsafe attachment destination: {path}")
    if _is_inbox_destination(path, workspace) and (
        normalize_attachment_name(path.name) != path.name
    ):
        raise ValueError(
            f"attachment name is not normalized: {path.name!r}; "
            "reserve it with inbox_path() first"
        )


def _inbox_install_headroom(dir_fd: int, dest_name: str, incoming: int) -> int:
    """Bytes this install may add, enforcing the inbox quota on the dir fd.

    The destination placeholder `inbox_path` reserved already counts as a
    file, and replacing an existing file only adds the size difference, so
    both are netted out. Returns the headroom so a streaming install can
    stop early if the source grows past what was checked.
    """
    usage = _inbox_usage_fd(dir_fd)
    existing_bytes = 0
    existing_file = False
    try:
        info = os.stat(dest_name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        info = None
    if info is not None:
        existing_file = True
        if stat.S_ISREG(info.st_mode):
            existing_bytes = info.st_size
    if usage.files + (0 if existing_file else 1) > MAX_INBOX_FILES:
        raise InboxQuotaExceeded(
            f"inbox file cap reached ({usage.files}/{MAX_INBOX_FILES} files); "
            "refusing another upload"
        )
    headroom = MAX_INBOX_BYTES - (usage.bytes - existing_bytes)
    if incoming > headroom:
        raise InboxQuotaExceeded(
            f"inbox size cap reached ({usage.bytes}/{MAX_INBOX_BYTES} bytes); "
            "refusing another upload"
        )
    return headroom


def _open_install_temp(dir_fd: int) -> tuple[int, str]:
    """A fresh 0600 temp file inside the destination directory fd."""
    while True:
        temp_name = f".cotf-attach-{secrets.token_hex(8)}"
        try:
            fd = os.open(
                temp_name,
                os.O_CREAT
                | os.O_EXCL
                | os.O_WRONLY
                | getattr(os, "O_CLOEXEC", 0)
                | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
        except FileExistsError:
            continue
        return fd, temp_name


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def write_attachment(path: Path, data: bytes, workspace: Path | None = None) -> None:
    """Atomically install downloaded bytes without following the destination.

    Fd-based throughout: the parent chain below the workspace is opened
    component by component with `openat(O_NOFOLLOW)` (`_open_contained_dir_fd`),
    the bytes go to an `O_EXCL` temp file in that directory fd, and the
    install is a `renameat` within the same fd. No path is re-resolved
    after validation, so an agent swapping `inbox/` for a symlink (or the
    destination for a link) mid-write cannot redirect the bytes: the
    rename replaces whatever name stands in the held directory, symlink
    itself included, never its target.

    Inbox destinations additionally enforce the per-workspace quota and
    must carry a normalized name (see `_validate_attachment_destination`).
    """
    if len(data) > MAX_ATTACHMENT_BYTES:
        raise ValueError(f"attachment exceeds {MAX_ATTACHMENT_BYTES} bytes: {path}")
    _validate_attachment_destination(path, workspace)
    root = _attachment_root(path, workspace)
    dir_fd = _open_contained_dir_fd(root, path.parent)
    try:
        if _is_inbox_destination(path, workspace):
            _inbox_install_headroom(dir_fd, path.name, len(data))
        fd, temp_name = _open_install_temp(dir_fd)
        try:
            try:
                _write_all(fd, data)
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            os.replace(temp_name, path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)


def install_download(
    source: Path, destination: Path, workspace: Path | None = None
) -> None:
    """Move one downloader-created file into place without following links.

    The source is opened once with `O_NOFOLLOW` and validated on that fd
    (regular, single-link, within the size cap); its bytes are then
    streamed -- bounded, with early stop -- into an `O_EXCL` temp in the
    destination directory fd and `renameat`-installed, exactly like
    `write_attachment`. Copying from the held fd instead of renaming the
    source path means a source swapped for a symlink/hardlink after the
    downloader wrote it cannot smuggle another file's content in, and a
    cross-filesystem move needs no fallback path. The source name is
    unlinked afterwards only if it still names the inode that was read.
    On any refusal the source is left in place.
    """
    _validate_attachment_destination(destination, workspace)
    source_fd = os.open(
        source,
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0),
    )
    try:
        source_stat = os.fstat(source_fd)
        if not stat.S_ISREG(source_stat.st_mode):
            raise OSError(f"download is not a regular file: {source}")
        if source_stat.st_nlink > 1:
            raise OSError(f"download is hard-linked, refusing: {source}")
        if source_stat.st_size > MAX_ATTACHMENT_BYTES:
            raise ValueError(
                f"attachment exceeds {MAX_ATTACHMENT_BYTES} bytes: {source}"
            )
        root = _attachment_root(destination, workspace)
        dir_fd = _open_contained_dir_fd(root, destination.parent)
        try:
            limit = MAX_ATTACHMENT_BYTES
            if _is_inbox_destination(destination, workspace):
                limit = min(
                    limit,
                    _inbox_install_headroom(
                        dir_fd, destination.name, source_stat.st_size
                    ),
                )
            fd, temp_name = _open_install_temp(dir_fd)
            try:
                total = 0
                try:
                    while True:
                        chunk = os.read(source_fd, min(1024 * 1024, limit + 1 - total))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > limit:
                            if limit < MAX_ATTACHMENT_BYTES:
                                raise InboxQuotaExceeded(
                                    "inbox size cap reached; refusing another upload"
                                )
                            raise ValueError(
                                f"attachment exceeds {MAX_ATTACHMENT_BYTES} bytes: "
                                f"{source}"
                            )
                        _write_all(fd, chunk)
                    os.fchmod(fd, 0o600)
                finally:
                    os.close(fd)
                os.replace(
                    temp_name, destination.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd
                )
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(temp_name, dir_fd=dir_fd)
                raise
        finally:
            os.close(dir_fd)
    finally:
        os.close(source_fd)
    # Best-effort source cleanup, inode-checked through its parent fd so a
    # swapped name is never unlinked in the download's place.
    try:
        parent_fd = os.open(source.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            current = os.stat(source.name, dir_fd=parent_fd, follow_symlinks=False)
            if (current.st_dev, current.st_ino) == (
                source_stat.st_dev,
                source_stat.st_ino,
            ):
                os.unlink(source.name, dir_fd=parent_fd)
        finally:
            os.close(parent_fd)
    except OSError as exc:
        logger.warning("install_download: could not remove %s: %s", source, exc)


def archive_outbox(workspace: Path, files: list[Path]) -> None:
    """Move handed-off outbox files into outbox/.sent/<timestamp>/.

    Keeps the files on disk (never deletes) so an upload failure isn't silent
    data loss, while emptying outbox/ so they don't re-send on the next turn.
    """
    if not files:
        return
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    try:
        archive = ensure_contained_dir(workspace, OUTBOX_DIRNAME, OUTBOX_ARCHIVE, stamp)
    except OSError as exc:
        logger.warning("outbox: cannot create archive dir under %s: %s", workspace, exc)
        return
    for path in files:
        try:
            shutil.move(str(path), str(archive / path.name))
        except OSError as exc:
            logger.warning("outbox: failed to archive %s: %s", path.name, exc)


def _link_persona(source: Path, target: Path) -> None:
    if target.is_symlink() and target.resolve() == source.resolve():
        return
    if target.is_symlink() or target.exists():
        target.unlink()
    target.symlink_to(source)


# Filenames each agent CLI reads as project-level persona/instructions.
PERSONA_FILENAMES = ("CLAUDE.md", "AGENTS.md")


def _jail_writable_roots() -> tuple[Path, ...]:
    """Trees a jailed turn can write: shared memory and every workspace.

    A persona resolved from either is standing orders the agent can rewrite
    for its next run, so neither the configured path nor its symlink target
    may land there. Both spellings (lexical and resolved) are returned
    because DATA_DIR may itself be reached through a symlink.
    """
    roots: list[Path] = []
    for name in ("memory", "workspaces"):
        roots.append(Path(os.path.normpath(DATA_DIR / name)))
        roots.append((DATA_DIR / name).resolve())
    return tuple(roots)


def _in_jail_writable_tree(path: Path) -> bool:
    lexical = Path(os.path.normpath(path if path.is_absolute() else DATA_DIR / path))
    resolved = path.resolve()
    return any(
        lexical.is_relative_to(root) or resolved.is_relative_to(root)
        for root in _jail_writable_roots()
    )


def _persona_path(platform: str, key: str, value: object) -> Path | None:
    """One `personas:` entry as a usable file, or None with an ERROR saying why.

    Every rejection falls through to the next candidate and ultimately to the
    global persona, because a channel left with no instructions at all is a worse
    failure than one running the default -- and both need a log line, since
    neither is visible from Slack.
    """
    if not isinstance(value, str) or not value:
        logger.error(
            "%s.personas: `%s` must be a path relative to %s, got %r; ignoring it, "
            "so this chat falls through to its next key",
            platform,
            key,
            DATA_DIR,
            value,
        )
        return None
    # Containment is checked against the resolved root because DATA_DIR itself may
    # be reached through a symlink. An absolute value lands outside DATA_DIR and is
    # rejected here too: this file decides what instructions the agent runs under,
    # so it points at the operator's own data directory or nowhere.
    #
    # The candidate is normalized lexically rather than with `resolve()`, because
    # `resolve()` conflates two jobs. Collapsing `..` is the containment property
    # and is kept. Following symlinks is not, and doing it here made a symlinked
    # `personas/` unusable: every entry resolved to wherever the link pointed,
    # landed outside the root, and dropped its chat to the global persona with
    # only a log line to say so. A symlink under the root is the operator's own
    # indirection -- the same operator who chose the path -- so it is followed, by
    # `is_file()` below, after containment has already been decided on the path
    # they configured.
    root = DATA_DIR.resolve()
    path = Path(os.path.normpath(root / value))
    if not path.is_relative_to(root):
        logger.error(
            "%s.personas: `%s` -> %s escapes %s; ignoring it, so this chat falls "
            "through to its next key",
            platform,
            key,
            value,
            root,
        )
        return None
    if _in_jail_writable_tree(path):
        logger.error(
            "%s.personas: `%s` -> %s is inside a jail-writable tree "
            "(memory/ or workspaces/), where a turn could rewrite its own "
            "standing orders; ignoring it, so this chat falls through to "
            "its next key",
            platform,
            key,
            path,
        )
        return None
    if not path.is_file():
        logger.error(
            "%s.personas: `%s` -> %s does not exist; ignoring it, so this chat falls "
            "through to its next key",
            platform,
            key,
            path,
        )
        return None
    return path


# Table key every chat falls back to. Listed explicitly rather than inferred from a
# conventional filename: reading the table is then the whole story, so nobody has to
# know that a file somewhere else in DATA_DIR is silently in charge.
PERSONA_DEFAULT_KEY = "default"


def _persona_table(platform: str) -> dict[str, object]:
    """The `personas:` mapping from one frontend's section, or {} if unusable."""
    table = settings.operator(platform).get("personas")
    if table is None:
        return {}
    if not isinstance(table, dict):
        logger.error(
            "%s.personas: must be a mapping of chat id -> file, got %s; no chat gets "
            "a per-chat persona",
            platform,
            type(table).__name__,
        )
        return {}
    return cast("dict[str, object]", table)


def persona_for(platform: str, keys: tuple[str, ...]) -> Path | None:
    """The persona file for one chat, or None for the data-root CLAUDE.md.

    The `personas:` table is consulted under `keys`, then under `default`.

    `keys` are the chat's identifiers in priority order (for Slack: channel id,
    then channel name). The frontend supplies them rather than the section because
    only it knows which of its identifiers may decide a persona -- a channel's
    sender changes per message while its workspace is per thread, so keying a
    channel on the sender would flip the persona mid-conversation.

    Whatever is returned REPLACES the data-root CLAUDE.md for that chat; the two
    do not stack.
    """
    table = _persona_table(platform)
    for key in (*keys, PERSONA_DEFAULT_KEY):
        if key not in table:
            continue
        path = _persona_path(platform, key, table[key])
        if path is not None:
            return path
    return None


def ensure_persona(workspace: Path, source: Path | None = None) -> None:
    """Symlink a persona into the workspace under every name an agent CLI might
    read (CLAUDE.md for claude, AGENTS.md for codex).

    `source` defaults to the global CLAUDE.md; a frontend passes a per-chat file
    from `persona_for`. Idempotent: no-op when the link is already correct,
    replaces wrong symlinks or pre-existing files.

    With nothing to link, whatever stands at a persona name is isolated: a
    stale link would outlive the config entry that asked for it, and a real
    CLAUDE.md/AGENTS.md in an agent-writable workspace is standing orders a
    previous turn planted for the next one. Quarantined, not deleted, so
    the content survives for the operator to inspect.
    """
    source = source or DATA_DIR / "CLAUDE.md"
    if _in_jail_writable_tree(source):
        logger.error(
            "persona: %s is inside a jail-writable tree; refusing to link it",
            source,
        )
        _unlink_personas(workspace)
        return
    if not source.is_file():
        _unlink_personas(workspace)
        return
    for filename in PERSONA_FILENAMES:
        _link_persona(source, workspace / filename)


def _unlink_personas(workspace: Path) -> None:
    """Isolate whatever stands at a persona name when no operator persona
    applies: symlinks are unlinked (wherever they point -- a link into
    `memory/` is exactly the planted-standing-orders shape), and a real
    file or directory is moved under `.cotf-quarantine/` in the workspace
    so the CLI no longer reads it as instructions but nothing is deleted.
    """
    for filename in PERSONA_FILENAMES:
        target = workspace / filename
        try:
            info = target.lstat()
        except OSError:
            continue
        try:
            if stat.S_ISLNK(info.st_mode):
                target.unlink()
                logger.warning("persona: removed unconfigured persona link %s", target)
                continue
            quarantine = ensure_contained_dir(workspace, ".cotf-quarantine")
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
            destination = unique_path(quarantine, f"{filename}.{stamp}")
            os.replace(target, destination)
            logger.warning(
                "persona: quarantined unconfigured %s to %s; no operator "
                "persona applies to this workspace",
                target,
                destination,
            )
        except OSError as exc:
            logger.error(
                "persona: could not isolate %s (%s); removing it so it is "
                "not read as standing orders",
                target,
                exc,
            )
            with contextlib.suppress(OSError):
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                else:
                    target.unlink()


STATS_MODES = ("off", "summary", "detailed")


def stats_mode(platform: str) -> str:
    """Read the reply-footer mode for a given frontend from its own config key.

    Returns one of STATS_MODES. Defaults to "summary" for unknown or unset.
    Platform "telegram" reads TELEGRAM_STATS_MODE, and so on.
    """
    env_name = f"{platform.upper()}_STATS_MODE"
    mode = settings.get(env_name, "summary").lower()
    return mode if mode in STATS_MODES else "summary"


def footer_parts(response: Response, platform: str) -> tuple[str, str]:
    """Return (stats_line, tools_line) for a reply, gated by the platform's mode.

    Either value is "" when the mode suppresses that line.
    """
    mode = stats_mode(platform)
    stats = response.format_stats() if mode != "off" and response.has_stats else ""
    tools = response.format_tools() if mode == "detailed" and response.has_tools else ""
    return stats, tools


FORMAT_HINTS = {
    "telegram": (
        "Format responses using Telegram-compatible markdown: "
        "*bold*, _italic_, `inline code`, ```code blocks```, - for lists. "
        "Do NOT use # headings or --- dividers."
    ),
    "slack": (
        "Write normal Markdown (**bold**, # headings, tables, lists, "
        "```code```). It is converted to Slack formatting on delivery."
    ),
    "cron": (
        "Output goes to this entry's log file, not a chat user. Plain markdown is "
        "fine. Tracker writes (status transitions, comments, label edits) are your "
        "responsibility — see your prompt for the tools available."
    ),
    "jobs": (
        "Write normal Markdown (**bold**, # headings, tables, lists, "
        "```code```). Your reply is delivered into the chat thread that "
        "requested this job; it is converted to that platform's formatting on "
        "delivery."
    ),
}


def where_you_are(
    platform: str,
    user_name: str,
    channel_context: str,
    workspace: Path | None,
    session_uuid: str | None,
    outbox_dir: Path | None,
    facts: dict[str, str],
) -> str:
    """The block that closes the system prompt: every id the agent needs to know
    where it is and where its own files go.

    It is the one place the memory rules bind to a real path. Left to guess,
    an agent keyed one person's memory on the display name in one thread and on
    the platform id in the next (measured: both directories on one deployment).
    Last in the prompt because everything in it varies per session, and the
    prompt cache reuses the stable prefix before it.
    """
    sender_id = facts.get("sender_id") or user_name
    sender = sender_id
    if facts.get("sender_name"):
        sender = f'{sender_id} (display "{facts["sender_name"]}")'
    rows = [
        ("platform", platform),
        ("conversation", facts.get("conversation") or channel_context),
        ("thread", facts.get("thread", "")),
        ("session", session_uuid or ""),
        ("sender", sender),
        (
            "workspace",
            f"{workspace} (your cwd)" if workspace else "(current directory)",
        ),
        ("your memory", f"{MEMORY_ROOT}/users/{sender_id}/"),
        ("uploads", f"{INBOX_DIRNAME}/ in the workspace"),
        ("deliveries", str(outbox_dir) if outbox_dir else ""),
    ]
    width = max(len(label) for label, _value in rows) + 1
    lines = [f"  {label + ':':<{width}} {value}" for label, value in rows if value]
    return "Where you are\n" + "\n".join(lines)


def build_system_prompt(
    platform: str,
    user_name: str,
    channel_context: str = "dm",
    workspace: Path | None = None,
    session_uuid: str | None = None,
    facts: dict[str, str] | None = None,
) -> str:
    outbox_dir: Path | None = None
    if platform in ATTACHMENT_PLATFORMS and workspace is not None:
        outbox_dir = (
            session_outbox(workspace, session_uuid)
            if session_uuid
            else workspace / OUTBOX_DIRNAME
        )
        outbox = OUTBOX_INSTRUCTION.format(
            outbox_dir=outbox_dir, max_attachments=MAX_ATTACHMENTS
        )
    else:
        outbox = ""
    prompt = PROMPT_TEMPLATE.format(
        format_hint=FORMAT_HINTS.get(platform, FORMAT_HINTS["telegram"]),
        outbox_instruction=outbox,
        location=where_you_are(
            platform,
            user_name,
            channel_context,
            workspace,
            session_uuid,
            outbox_dir,
            facts or {},
        ),
        workspace=str(workspace) if workspace is not None else "(current directory)",
        memory_root=MEMORY_ROOT,
        knowledge_dir=KNOWLEDGE_DIR,
        workspace_memory=(
            str(workspace / WORKSPACE_MEMORY_DIRNAME)
            if workspace is not None
            else WORKSPACE_MEMORY_DIRNAME
        ),
    )
    # Backend-agnostic sandbox note (empty unless COTF_SANDBOX is on).
    guidance = sandbox.agent_guidance(workspace)
    if guidance:
        prompt = f"{prompt}\n\n{guidance}"
    # P2-2 claim memory: titles of approved claims only; proposed claims and
    # full text stay out of the prompt until an approver promotes them.
    # Under state/, not memory/: memory/ is granted read-write to jailed
    # turns, so claims there could be forged by the agent they describe.
    # state/ is denied to the jail on both platforms.
    claims_root = DATA_DIR / "state" / "claims"
    if claims_root.is_dir():
        try:
            from claude_on_the_fly.claims import ClaimStore

            index = ClaimStore(claims_root).render_index()
        except Exception:
            index = ""
        if index.strip():
            prompt = f"{prompt}\n\nApproved memory claims (titles):\n{index}"
    return prompt


@dataclass(frozen=True)
class Compaction:
    """Outcome of a compaction turn.

    `pre_tokens` is the whole prompt before the compaction: system prompt, tool
    schemas and conversation. Nothing measures the whole prompt after it, so
    there is no `post_tokens` beside it. claude reports one smaller number,
    `conversation_tokens_after`, which counts the summarized conversation only
    and leaves out the system prompt and tools. Measured on one thread: 55,161
    before, 6,050 conversation after, and the next request was 50,171. Putting
    the two side by side would claim a drop that the next turn does not pay.
    """

    ok: bool
    pre_tokens: int = 0
    conversation_tokens_after: int | None = None
    duration: float = 0
    error: str = ""

    def summary(self) -> str:
        """One line for the user. Frontend-agnostic: no mrkdwn, no emoji."""
        if not self.ok:
            # The CLI's own refusal ("Not enough messages to compact.") is more
            # informative than anything we'd write over it.
            return (
                f"Couldn't compact: {self.error}"
                if self.error
                else "Nothing to compact."
            )
        text = "Compacted the conversation"
        # Only claude records how long it took; codex publishes no compaction
        # duration, and "in 0s" reads as a suspiciously fast compaction rather
        # than as a missing figure. The time sits by the verb it measures.
        if self.duration:
            text += f" in {self.duration:.0f}s"
        if self.pre_tokens:
            text += f" (it was {self.pre_tokens:,} tokens)"
        text += "."
        if self.conversation_tokens_after is not None:
            text += (
                f" The conversation part is now "
                f"{self.conversation_tokens_after:,} tokens."
            )
        return text


@dataclass
class Response:
    """Structured response from the agent."""

    body: str
    attachments: list[Path] = field(default_factory=list)
    cost: float = 0
    duration: float = 0
    tokens_in: int = 0
    tokens_out: int = 0
    model: str = ""
    tool_counts: dict[str, int] = field(default_factory=dict)
    skill_counts: dict[str, int] = field(default_factory=dict)
    # Follow-up suggestions rendered as tappable buttons under the reply.
    # Empty means no buttons (agent emitted no <suggestions> block, or the
    # reply is a notice, not an agent turn).
    suggestions: list[str] = field(default_factory=list)
    # Set only on a compaction turn, so callers can tell one from a reply.
    compaction: Compaction | None = None
    # Optional statusline-derived fields, populated in CLAUDE_MODE=pty.
    rate_limits_5h_pct: int | None = None
    rate_limits_5h_resets_at: int | None = None
    rate_limits_7d_pct: int | None = None
    rate_limits_7d_resets_at: int | None = None
    context_window_pct: int | None = None
    # Prompt size and the model's window, in tokens. Native backends populate
    # these instead of context_window_pct; the auto-compact gate also needs the
    # absolute numbers, so carry them.
    context_tokens: int | None = None
    context_window_size: int | None = None
    exceeds_200k: bool = False
    verified_reply: Delivery | None = None
    delivery_receipt: dict | None = None
    fast_mode: bool = False

    cached_input_tokens: int | None = None

    @property
    def has_stats(self) -> bool:
        return bool(self.cost or self.model)

    @property
    def has_tools(self) -> bool:
        return bool(self.tool_counts)

    def format_stats(self) -> str:
        parts = []
        if self.cost:
            parts.append(f"${self.cost:.4f}")
        if self.duration:
            parts.append(f"{self.duration:.1f}s")
        if self.tokens_in or self.tokens_out:
            parts.append(f"↑{self.tokens_in} ↓{self.tokens_out}")
        context_window_pct = self.context_window_pct
        if (
            context_window_pct is None
            and self.context_tokens is not None
            and self.context_window_size
        ):
            context_window_pct = self.context_tokens * 100 // self.context_window_size
        if context_window_pct is not None:
            parts.append(f"ctx {context_window_pct}%")
        # Only surface the 5h budget when it's actually loud; the 7d window
        # rarely matters in chat. resets_at is a Unix timestamp from pty.
        if (
            self.rate_limits_5h_pct is not None
            and self.rate_limits_5h_pct >= 50
            and self.rate_limits_5h_resets_at is not None
        ):
            reset = datetime.fromtimestamp(self.rate_limits_5h_resets_at).strftime(
                "%H:%M"
            )
            parts.append(f"5h {self.rate_limits_5h_pct}% → {reset}")
        if self.model:
            parts.append(self.model)
        return " | ".join(parts)

    def format_tools(self) -> str:
        if not self.tool_counts:
            return ""
        total = sum(self.tool_counts.values())
        items = sorted(self.tool_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        breakdown = " ".join(f"{name}×{count}" for name, count in items)
        return f"🔧 {total} ({breakdown})"


def _fold(
    msg: dict,
    tool_counts: dict[str, int],
    skill_counts: dict[str, int],
    compact: dict | None = None,
    last_usage: dict | None = None,
    last_text: dict | None = None,
    last_model: dict | None = None,
) -> dict | None:
    """Apply one parsed stream-json message to running tallies.

    Returns the message dict if it is a `type: "result"` line, else None.
    Mutates tool_counts, skill_counts, and (when given) compact and
    last_usage in place.

    When last_usage is given, it is replaced with each assistant message's
    `usage`, so the result line ends up carrying the *final* prompt size.
    The result envelope's own top-level `usage` is the sum across every API
    call in the turn, which overstates how full the context is the moment the
    turn ends (see `_native_context_fields`); the last assistant message is
    the reading that reflects the context a compaction would actually see.

    When last_model is given, it is replaced with each assistant message's
    `model`, so the result line ends up naming the model that produced the
    answer. The envelope's `modelUsage` cannot answer that: it is keyed by
    every model the turn touched, in first-touched order, so a turn whose
    first API call went to an auxiliary model names that one instead. A
    measured two-model turn ordered it `['claude-sonnet-5',
    'claude-haiku-4-5-20251001']`, and a daemon turn that opus answered
    reported haiku.

    When last_text is given, it is replaced with each assistant message's
    text — but only when that text is real content, not a lone
    `<suggestions>` block. The final message of a turn is often just the
    block the prompt asked for, and a backend that needs the last thing the
    agent actually said (a block-only reply is a completed turn that chose
    not to restate its answer) can read it back off the result line.
    """
    msg_type = msg.get("type")
    if msg_type == "assistant":
        if last_usage is not None:
            usage = msg.get("message", {}).get("usage") or {}
            last_usage.clear()
            last_usage.update(usage)
        if last_model is not None:
            name = msg.get("message", {}).get("model")
            if name:
                last_model["model"] = name
        if last_text is not None:
            text = "".join(
                block.get("text") or ""
                for block in msg.get("message", {}).get("content", [])
                if block.get("type") == "text"
            ).strip()
            if text and strip_suggestions_blocks(text).strip():
                last_text["text"] = text
        for block in msg.get("message", {}).get("content", []):
            if block.get("type") != "tool_use":
                continue
            name = block.get("name", "unknown")
            tool_counts[name] = tool_counts.get(name, 0) + 1
            if name == "Skill":
                skill = block.get("input", {}).get("skill")
                if skill:
                    skill_counts[skill] = skill_counts.get(skill, 0) + 1
    elif (
        msg_type == "system" and msg.get("subtype") == "status" and compact is not None
    ):
        # A compaction bookends itself: `status: "compacting"` on the way in,
        # then a `compact_result` on the way out. This is the only in-band signal
        # that the turn compacted rather than answered — the result line reports
        # `subtype: "success"` with an empty `result` either way, which is
        # indistinguishable from a turn that produced nothing.
        if msg.get("status") == "compacting":
            compact["started"] = True
        outcome = msg.get("compact_result")
        if outcome is not None:
            compact["result"] = outcome
            if msg.get("compact_error"):
                compact["error"] = msg["compact_error"]
    elif msg_type == "result":
        result = dict(msg)
        if last_usage:
            result["last_assistant_usage"] = dict(last_usage)
        return result
    return None


def parse_stream(stdout: bytes) -> dict:
    """Batch parser for stream-json NDJSON output from `claude -p`.

    Used by tests and smoke scripts. Runtime path uses _exec which streams
    line-by-line to avoid buffering the full output in memory.
    """
    tool_counts: dict[str, int] = {}
    skill_counts: dict[str, int] = {}
    compact: dict = {}
    last_usage: dict = {}
    last_text: dict = {}
    last_model: dict = {}
    result: dict = {}
    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            logger.warning("parse_stream: skipping malformed line: %s", line[:120])
            continue
        r = _fold(
            msg, tool_counts, skill_counts, compact, last_usage, last_text, last_model
        )
        if r is not None:
            result = r
    if result:
        result["tool_counts"] = tool_counts
        result["skill_counts"] = skill_counts
        result["compact"] = compact
        result["last_assistant_text"] = last_text.get("text", "")
        result["last_assistant_model"] = last_model.get("model", "")
    return result


DEFAULT_TIMEOUT = 3600.0
# Cap for a compaction when the caller sets none, on every backend. The chat
# frontends all leave `timeout_for` at its default of None, which the executors
# read as "wait with no deadline" — fine for a turn a human is watching, wrong
# for this: a compaction is a single summarization pass (measured at 8-22s,
# minutes on a very large thread), and the drain loop is serial per chat, so an
# unbounded one wedges every message queued behind it. The idle loop runs one
# with nobody watching at all.
COMPACT_TIMEOUT = 900.0
MAX_AGENT_OUTPUT_BYTES = 8 * 1024 * 1024


class AgentOutputLimitError(RuntimeError):
    """The CLI produced more output than a supervised turn may buffer."""


class AgentTurnError(RuntimeError):
    """A failed turn with a short, safe explanation for the requester."""

    def __init__(self, diagnostic: str, public_message: str) -> None:
        super().__init__(diagnostic)
        self.public_message = public_message


# Chunk size for the drain loop below. Any value works; this one keeps the
# syscall count sane on an 8 MB cap without holding a large slice per read.
_READ_CHUNK_BYTES = 64 * 1024


async def _read_to_eof_capped(stream: asyncio.StreamReader) -> bytes:
    """Read a stream to EOF, stopping early once the cap is passed.

    `StreamReader.read(n)` with a positive `n` returns as soon as *any* byte is
    buffered — it does not wait for `n` bytes and it does not wait for EOF. So a
    single `read(cap + 1)` collects only whatever the CLI happened to flush
    first, which for a backend that streams (codex emits JSONL events over the
    life of the turn) is the opening event and nothing else. Loop until EOF
    instead.

    Returns the bytes read rather than raising, because the two callers want
    different things from an over-cap stream: one reports it, one kills the
    process group. Reading one byte past the cap before stopping is what keeps
    their `len(...) > cap` test honest.
    """
    chunks: list[bytes] = []
    total = 0
    while total <= MAX_AGENT_OUTPUT_BYTES:
        chunk = await stream.read(_READ_CHUNK_BYTES)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
    return b"".join(chunks)


class ClaudeUnavailableError(RuntimeError):
    """Claude CLI reports the org/account cannot use the API at all (usage limit, allocation disabled).

    Distinct from per-message errors so callers can avoid retrying or noisy reporting.
    """


# Substrings (lowercased) that indicate the API is unusable, not a per-message failure.
_UNAVAILABLE_PATTERNS = ("usage limit", "usage allocation")


def _classify(message: str) -> RuntimeError:
    low = (message or "").lower()
    if any(p in low for p in _UNAVAILABLE_PATTERNS):
        return ClaudeUnavailableError(message)
    return RuntimeError(message)


# Where this turn's mid-turn narration goes, or None to forward nothing (the
# default, and what every caller outside a chat frontend gets). A ContextVar for
# the same reason as sandbox._SESSION_ENV: the stream loop is several frames
# below the orchestrator that knows which chat this is, and threading a callback
# through would change `agent.run`, the AgentBackend Protocol, both backends'
# `run`, `_exec`, `_exec_pty`, `_consume` and `_fold`. asyncio copies the context
# when a task is created, so a value set in Orchestrator._process reaches that
# turn's stream and no other. Sync by contract: it is called from inside the
# stdout read loop, so it must not await.
_PROGRESS_SINK: ContextVar[Callable[[str], None] | None] = ContextVar(
    "cotf_progress_sink", default=None
)


def set_progress_sink(
    sink: Callable[[str], None],
) -> Token[Callable[[str], None] | None]:
    """Forward this turn's mid-turn text blocks to `sink`. Reset with the token."""
    return _PROGRESS_SINK.set(sink)


def reset_progress_sink(token: Token[Callable[[str], None] | None]) -> None:
    _PROGRESS_SINK.reset(token)


def progress_sink() -> Callable[[str], None] | None:
    """Return the current turn's progress sink, if one was installed."""
    return _PROGRESS_SINK.get()


# A turn that only proves the backend answers: the startup canary. The backends
# then send LEAN_SYSTEM_PROMPT instead of the full one, carry no earlier
# conversation, and ask the CLI to load as little as it can. A ContextVar for
# the same reason as _PROGRESS_SINK: only the canary sets it, and a parameter
# would change every backend's `run` and every fake that stands in for one.
_LEAN_TURN: ContextVar[bool] = ContextVar("cotf_lean_turn", default=False)
LEAN_SYSTEM_PROMPT = (
    "This is a health check from the service that runs you. "
    "Answer the message exactly as it asks."
)


@contextlib.contextmanager
def lean_turn() -> Generator[None]:
    """Run the turns inside this block as lean turns."""
    token = _LEAN_TURN.set(True)
    try:
        yield
    finally:
        _LEAN_TURN.reset(token)


def is_lean_turn() -> bool:
    return _LEAN_TURN.get()


class InterimRelay:
    """The main agent's mid-turn text blocks, forwarded as the turn produces them.

    A turn's final answer is a text block too, and the frontend posts that itself
    from `Response.body` — so a block is only forwarded once something proves the
    turn continued past it, which is a `tool_use`. Whatever is still pending when
    the stream ends is the answer, and is dropped rather than posted twice under a
    progress marker.

    Measured (claude 2.1.220): every assistant message carries exactly ONE
    content block, so the normal shape is `text` in one message and the `tool_use`
    in the next, and "pending across messages" is the main path rather than the
    fallback. A message holding both is rare but must still come out in order,
    which is why the flush happens at the `tool_use` block itself and not after
    the loop: only text that PRECEDED the tool call is proven to be narration, and
    text positioned after it is still a candidate for the final answer.

    Sub-agent output is not in the stream to begin with -- `--forward-subagent-text`
    is off unless asked for, and `_native_base_argv` never asks. The
    `parent_tool_use_id` check is the belt to that braces: the field is present on
    every default-stream assistant line with the value None (measured), and it is
    the field the flag's own help text says subagent forwarding sets.

    Thinking is excluded by selecting `type == "text"`. That filter is
    load-bearing, not defensive: the main agent's own thinking blocks ARE in the
    default stream (measured), each as its own message, and they carry their
    payload under `thinking` -- as `transcript.py` and `tui/session_format.py`
    both already rely on.
    """

    def __init__(self, emit: Callable[[str], None]) -> None:
        self._emit = emit
        self._pending: list[str] = []

    def feed(self, msg: dict) -> None:
        if msg.get("type") != "assistant" or msg.get("parent_tool_use_id"):
            return
        for block in msg.get("message", {}).get("content", []):
            kind = block.get("type")
            if kind == "text":
                text = (block.get("text") or "").strip()
                if text:
                    self._pending.append(text)
            elif kind == "tool_use":
                # Inside the loop, deliberately: this flushes what came BEFORE
                # this tool call. Flushing after the loop would also release text
                # that followed it, which is not yet proven to be narration.
                self._flush()

    def _flush(self) -> None:
        for text in self._pending:
            self._emit(text)
        self._pending.clear()


async def _consume(proc: asyncio.subprocess.Process) -> dict:
    """Stream stdout, fold into result, validate returncode. Caller owns proc lifecycle."""
    assert proc.stdout is not None and proc.stderr is not None

    # Drain stderr concurrently so the subprocess can't block on a full pipe.
    # It has to run to EOF for that to hold: a drain that stops after the first
    # chunk leaves the pipe to fill exactly as if nothing were reading it.
    stderr_task = asyncio.create_task(_read_to_eof_capped(proc.stderr))

    tool_counts: dict[str, int] = {}
    skill_counts: dict[str, int] = {}
    compact: dict = {}
    last_usage: dict = {}
    last_text: dict = {}
    last_model: dict = {}
    result: dict = {}
    line_count = 0
    stdout_bytes = 0
    # Read once, at the top: the sink belongs to the turn, not to a line.
    sink = _PROGRESS_SINK.get()
    relay = InterimRelay(sink) if sink is not None else None
    try:
        async for raw in proc.stdout:
            stdout_bytes += len(raw)
            if stdout_bytes > MAX_AGENT_OUTPUT_BYTES:
                raise AgentOutputLimitError(
                    f"agent stdout exceeded {MAX_AGENT_OUTPUT_BYTES} bytes"
                )
            line = raw.strip()
            if not line:
                continue
            line_count += 1
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                logger.warning("exec: skipping malformed line: %s", line[:120])
                continue
            r = _fold(
                msg,
                tool_counts,
                skill_counts,
                compact,
                last_usage,
                last_text,
                last_model,
            )
            if relay is not None:
                try:
                    relay.feed(msg)
                except Exception:
                    # Same rule as _announce_process: a sink that raises must not
                    # take the agent run down with it. The turn is worth more than
                    # the progress line.
                    logger.exception("agent: progress relay failed")
            if r is not None:
                result = r
    except BaseException:
        stderr_task.cancel()
        raise
    finally:
        try:
            stderr_bytes = await stderr_task
        except (asyncio.CancelledError, Exception):
            stderr_bytes = b""

    if len(stderr_bytes) > MAX_AGENT_OUTPUT_BYTES:
        raise AgentOutputLimitError(
            f"agent stderr exceeded {MAX_AGENT_OUTPUT_BYTES} bytes"
        )

    await proc.wait()
    logger.debug(
        "exec: returncode=%s lines=%d stderr=%d bytes",
        proc.returncode,
        line_count,
        len(stderr_bytes),
    )

    if result:
        result["tool_counts"] = tool_counts
        result["skill_counts"] = skill_counts
        result["compact"] = compact
        result["last_assistant_text"] = last_text.get("text", "")
        result["last_assistant_model"] = last_model.get("model", "")

    from claude_on_the_fly import quota

    exhausted = quota.claude_error(
        result,
        stderr_bytes.decode(errors="replace").strip(),
        proc.returncode or 0,
        tool_counts,
    )
    if exhausted is not None:
        raise exhausted
    if proc.returncode != 0:
        err_stderr = stderr_bytes.decode().strip()
        logger.debug(
            "exec: failed: stderr=%s parsed_result=%s",
            err_stderr[:200],
            str(result.get("result", ""))[:200],
        )
        if result.get("result"):
            raise _classify(result["result"])
        raise _classify(err_stderr or f"Exit code {proc.returncode}")
    if result.get("is_error") or result.get("subtype", "").startswith("error"):
        raise _classify(result.get("result", "Unknown error"))
    return result


async def communicate_capped(proc) -> tuple[bytes, bytes]:
    """Collect both subprocess streams without allowing unbounded buffering."""
    stdout_stream = getattr(proc, "stdout", None)
    stderr_stream = getattr(proc, "stderr", None)
    if not isinstance(stdout_stream, asyncio.StreamReader) or not isinstance(
        stderr_stream, asyncio.StreamReader
    ):
        # Small test doubles and embedders sometimes expose only communicate().
        stdout, stderr = await proc.communicate()
        if len(stdout) > MAX_AGENT_OUTPUT_BYTES or len(stderr) > MAX_AGENT_OUTPUT_BYTES:
            await _kill_process_tree(proc)
            raise AgentOutputLimitError(
                f"agent output exceeded {MAX_AGENT_OUTPUT_BYTES} bytes"
            )
        return stdout, stderr

    stdout_task = asyncio.create_task(_read_to_eof_capped(stdout_stream))
    stderr_task = asyncio.create_task(_read_to_eof_capped(stderr_stream))
    tasks = {stdout_task, stderr_task}
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    if any(len(task.result()) > MAX_AGENT_OUTPUT_BYTES for task in done):
        await _kill_process_tree(proc)
        await asyncio.gather(*pending, return_exceptions=True)
        raise AgentOutputLimitError(
            f"agent output exceeded {MAX_AGENT_OUTPUT_BYTES} bytes"
        )
    stdout, stderr = await asyncio.gather(stdout_task, stderr_task)
    if len(stdout) > MAX_AGENT_OUTPUT_BYTES or len(stderr) > MAX_AGENT_OUTPUT_BYTES:
        await _kill_process_tree(proc)
        raise AgentOutputLimitError(
            f"agent output exceeded {MAX_AGENT_OUTPUT_BYTES} bytes"
        )
    return stdout, stderr


# Notified when an agent CLI's process group starts and when it has been
# reaped, as (pgid, command, running). Every spawn site announces; the single
# reap path below un-announces.
#
# The point is survivability, not bookkeeping: a listener can write the group
# down somewhere durable *before* anything can go wrong, so a host that is
# SIGKILLed mid-run leaves a record of what it orphaned. Nothing in-process can
# do that after the fact — the CLI leads its own session, so it is unreachable
# from the parent's group and its pid dies with the parent that knew it.
ProcessListener = Callable[[int, str, bool], None]
_process_listeners: list[ProcessListener] = []


def add_process_listener(listener: ProcessListener) -> None:
    """Register a listener for agent process-group start/stop."""
    _process_listeners.append(listener)


def remove_process_listener(listener: ProcessListener) -> None:
    """Unregister a listener. Silent if it was never registered."""
    if listener in _process_listeners:
        _process_listeners.remove(listener)


def _announce_process(
    proc: asyncio.subprocess.Process, command: str, *, running: bool
) -> None:
    """Tell every listener about an agent process group.

    The pgid is `proc.pid`, not `os.getpgid(proc.pid)`: with
    start_new_session=True the child calls setsid() and so leads a group whose
    id equals its own pid, which is knowable immediately and without racing the
    child's setsid. The shared reaper uses that same group id even after the
    leader exits, because its descendants can still be running.

    A listener that raises must not take the agent run down with it.
    """
    for listener in list(_process_listeners):
        try:
            listener(proc.pid, command, running)
        except Exception:
            logger.exception("agent: process listener failed")


def track_agent_process(proc: asyncio.subprocess.Process, cmd: list[str]) -> None:
    """Announce a freshly spawned agent CLI. Call immediately after spawning."""
    _announce_process(proc, cmd[0] if cmd else "", running=True)


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    """Reap a subprocess and every descendant it spawned.

    Agent CLIs are spawned with start_new_session=True, so the child leads its
    own process group; a SIGKILL to that group reaps the CLI *and* the tool
    subprocesses it forked. A bare proc.kill() only hits the direct child and
    orphans the rest. Safe to call on an already-exited process.

    The single un-announce point for `track_agent_process`, including an
    already-exited process — a process that ended on its own is just as
    finished as one this reaped, and a listener that never heard so would keep
    treating it as live.
    """
    try:
        await kill_process_group(proc)
    finally:
        _announce_process(proc, "", running=False)


async def _feed_stdin(proc: asyncio.subprocess.Process, text: str) -> None:
    """Hand `text` to the CLI on stdin, then close the pipe.

    A task of its own rather than a write before the read loop: 143 KB does not
    fit a 64 KB pipe buffer, so writing inline would wait on a child that is
    still producing the output nobody is draining yet. Both sides move, or
    neither does.

    Errors are swallowed by design. A CLI that rejected its own arguments exits
    before reading anything, and its exit status is the failure worth reporting;
    a broken pipe here is only the symptom of it. `commands._collect` writes
    stdin the same way for a brokered CLI, inline rather than as a task because
    its payloads are small: keep the two in step.
    """
    assert proc.stdin is not None
    try:
        proc.stdin.write(text.encode("utf-8"))
        await proc.stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        logger.debug("exec: stdin closed before the prompt reached the CLI")
    finally:
        with contextlib.suppress(BrokenPipeError, ConnectionResetError, OSError):
            proc.stdin.close()


async def _exec(
    workspace: Path,
    cmd: list[str],
    timeout: float | None = None,
    stdin_text: str | None = None,
) -> dict:
    cmd = await sandbox.wrap_async(cmd, workspace)
    logger.debug(
        "exec: cwd=%s cmd=%s timeout=%s",
        workspace,
        " ".join(cmd[:6]) + "...",
        timeout,
    )
    # DEVNULL, not inherited, when there is no prompt to send. A spawn handed an
    # open pipe that never delivers makes the CLI wait out its 3-second stdin
    # probe first ("no stdin data received in 3s, proceeding without it",
    # measured on 2.1.276 when stdin was an ssh channel). The codex backend
    # learned the same lesson from the other side: see `_run_codex_exec`.
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdin=(
            asyncio.subprocess.PIPE
            if stdin_text is not None
            else asyncio.subprocess.DEVNULL
        ),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=workspace,
        limit=16 * 1024 * 1024,
        start_new_session=True,
        env=sandbox.agent_env(workspace=workspace),
    )
    track_agent_process(proc, cmd)
    feed = (
        asyncio.create_task(_feed_stdin(proc, stdin_text))
        if stdin_text is not None
        else None
    )
    try:
        if timeout is not None:
            return await asyncio.wait_for(_consume(proc), timeout=timeout)
        return await _consume(proc)
    except TimeoutError:
        logger.warning("exec: timed out after %ss", timeout)
        raise RuntimeError(f"Claude CLI timed out after {timeout}s") from None
    finally:
        # Kill first: that is what closes the pipe a writer may be parked on.
        await _kill_process_tree(proc)
        if feed is not None:
            await asyncio.gather(feed, return_exceptions=True)


NUDGE_PROMPT = "Please provide your final reply to the user."
EMPTY_REPLY_NOTICE = (
    "I didn't get a usable reply from the agent, so I can't confirm whether "
    "your request was handled."
)
AGENT_FAILURE_NOTICE = (
    "I couldn't finish this request. The failure was logged, but I can't "
    "confirm the outcome."
)


def _sum_counts(a: dict | None, b: dict | None) -> dict:
    out = dict(a or {})
    for k, v in (b or {}).items():
        out[k] = out.get(k, 0) + v
    return out


def _merge_cli_output(first: dict, second: dict) -> dict:
    """Combine two stream-json results for a retry: body from second, usage summed."""
    merged = dict(second)
    merged["total_cost_usd"] = first.get("total_cost_usd", 0) + second.get(
        "total_cost_usd", 0
    )
    merged["duration_ms"] = first.get("duration_ms", 0) + second.get("duration_ms", 0)

    fu = first.get("usage") or {}
    su = second.get("usage") or {}
    merged["usage"] = {
        "input_tokens": fu.get("input_tokens", 0) + su.get("input_tokens", 0),
        "cache_read_input_tokens": fu.get("cache_read_input_tokens", 0)
        + su.get("cache_read_input_tokens", 0),
        "output_tokens": fu.get("output_tokens", 0) + su.get("output_tokens", 0),
    }

    merged["modelUsage"] = {
        **(first.get("modelUsage") or {}),
        **(second.get("modelUsage") or {}),
    }
    merged["tool_counts"] = _sum_counts(
        first.get("tool_counts"), second.get("tool_counts")
    )
    merged["skill_counts"] = _sum_counts(
        first.get("skill_counts"), second.get("skill_counts")
    )
    # `last_assistant_usage` is deliberately NOT summed: `merged = dict(second)`
    # already keeps the retry's reading, which resumes the session and so is
    # more current than anything the first run produced. Summing the two would
    # over-read the context exactly like the top-level `usage` does.
    # `last_assistant_text` follows the same rule, but a retry that produced no
    # real text must not erase the first run's — the fallback is better than
    # nothing, and the retry's own body is what the merged result posts anyway.
    merged["last_assistant_text"] = second.get("last_assistant_text") or first.get(
        "last_assistant_text"
    )
    # `last_assistant_model` follows `last_assistant_text`, for the same reason:
    # the retry answered, so the retry's model is the one to name, and a retry
    # that produced no assistant message must not blank the first run's.
    merged["last_assistant_model"] = second.get("last_assistant_model") or first.get(
        "last_assistant_model"
    )
    return merged


_FRONTMATTER_RE = re.compile(r"^---\r?\n(.*?)\r?\n---\r?\n", re.DOTALL)


def parse_frontmatter(text: str) -> dict:
    """Parse a leading YAML front-matter block into a dict (empty if none).

    Uses a real YAML parse so block scalars (`description: |`) and quoting are
    handled. Shared by backends that read skill/prompt metadata files.
    """
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}
    return data if isinstance(data, dict) else {}


class AgentBackend(Protocol):
    """Minimal contract every backend implements."""

    async def run(
        self,
        workspace: Path,
        session_uuid: str,
        prompt: str,
        platform: str,
        user_name: str = "unknown",
        channel_context: str = "dm",
        timeout: float | None = DEFAULT_TIMEOUT,
        nudge_prompt: str | None = None,
        facts: dict[str, str] | None = None,
    ) -> Response: ...

    async def compact(
        self,
        workspace: Path,
        session_uuid: str,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> Compaction | None:
        """Summarize the session's history in place, shrinking the next prompt.

        A separate method rather than a `run()` prompt because a compaction is
        not a turn: it produces no assistant message, so every "did the turn
        answer?" rule downstream reads it as a dead run. Returns None when the
        backend has no compaction of its own — callers must treat that as "not
        supported" and leave the session alone.
        """
        ...

    def takeover_command(self, workspace: Path, session_uuid: str) -> str | None:
        """Return the interactive resume command for an existing session, or None.

        Returns the bare CLI invocation (e.g. `claude --resume <uuid>`); callers
        compose the full `cd <workspace> && <cmd>` one-liner. None signals that
        no session has been created yet for this workspace + uuid.
        """
        ...

    def session_log_path(self, workspace: Path, session_uuid: str) -> Path | None:
        """Return the live JSONL path appended to as the session runs, or None.

        Used to tail per-turn events. None signals
        either no session yet, or the backend doesn't expose a streamable log.
        """
        ...

    async def list_skills(self) -> list[tuple[str, str]]:
        """Return the backend's skills as (name, description) for the picker.

        Description is "" when unavailable, and the list is empty when the
        backend can't enumerate. Uncached and may spawn the CLI or read files;
        callers should go through `cached_skills()` for the TTL disk cache.
        """
        ...


@dataclass(frozen=True)
class OllamaLauncher:
    """Wraps an agent CLI invocation in `ollama launch <agent> --model <X> --yes --`."""

    model: str

    def prefix(self, agent_name: str) -> list[str]:
        return ["ollama", "launch", agent_name, "--model", self.model, "--yes", "--"]


# Skill list changes only when plugins/prompts change, and probing spawns the
# CLI (~0.8s), so cache it with a TTL (default 1h). Set <= 0 to disable the
# cache and probe every query.
DEFAULT_SKILLS_CACHE_TTL = 3600.0


def skills_cache_ttl() -> float:
    """The skill-cache TTL, read per call rather than bound at import.

    It used to be a module constant, which could not see a value `load_dotenv()`
    put in the environment after this module was imported, and cannot see a
    config-file edit at all. A junk value falls back to the default: this is a
    latency optimisation, not something worth refusing to start over.
    """
    raw = settings.get("SKILLS_CACHE_TTL_SECONDS").strip()
    if not raw:
        return DEFAULT_SKILLS_CACHE_TTL
    try:
        return float(raw)
    except ValueError:
        logger.warning(
            "SKILLS_CACHE_TTL_SECONDS=%r is not a number; using %.0fs",
            raw,
            DEFAULT_SKILLS_CACHE_TTL,
        )
        return DEFAULT_SKILLS_CACHE_TTL


_skills_mem: dict[str, tuple[float, list[tuple[str, str]]]] = {}
_skills_cache_lock = asyncio.Lock()


async def cached_skills(
    backend: AgentBackend, *, force: bool = False
) -> list[tuple[str, str]]:
    """Return `backend.list_skills()` behind a TTL cache shared by all queries.

    Two layers, both TTL-governed by `skills_cache_ttl()`: an in-memory entry (so
    per-keystroke picker queries don't touch disk) and a JSON file under
    DATA_DIR/cache (so a picker opened before startup warm finishes is still
    instant rather than paying the cold CLI probe). A single lock collapses
    concurrent misses into one recompute.

    `force=True` skips both cache layers and re-probes, then overwrites them.
    Startup warm uses it so a daemon restart always picks up newly
    installed/updated skills (the cache alone would otherwise mask changes for
    up to the TTL, even across restarts).
    """
    ttl = skills_cache_ttl()
    if ttl <= 0:  # cache disabled: probe every query
        return await backend.list_skills()
    key = settings.get("AGENT_BACKEND", "claude").lower()
    path = DATA_DIR / "cache" / f"skills-{key}.json"
    now = time.time()
    if not force:
        entry = _skills_mem.get(key)
        if entry and now - entry[0] < ttl:
            return entry[1]
    async with _skills_cache_lock:
        if not force:
            entry = _skills_mem.get(key)
            if entry and time.time() - entry[0] < ttl:
                return entry[1]
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                stamp = float(data["cached_at"])
                if time.time() - stamp < ttl:
                    skills = [(str(n), str(d)) for n, d in data["skills"]]
                    _skills_mem[key] = (stamp, skills)
                    return skills
            except (OSError, ValueError, KeyError, TypeError):
                pass
        skills = await backend.list_skills()
        stamp = time.time()
        _skills_mem[key] = (stamp, skills)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps({"cached_at": stamp, "skills": [list(s) for s in skills]}),
                encoding="utf-8",
            )
        except OSError as exc:
            logger.warning("skills cache: write failed: %s", exc)
        return skills


# --------------------------------------------------------------------------
# Agent profiles
# --------------------------------------------------------------------------
# A profile answers "which agent, which model, how hard" once, so the factory,
# the session key, and both argv builders read one resolved value instead of
# re-deriving it from settings three times over. It also makes a per-entry
# override safe: the answer travels as an argument, so two jobs interleaved in
# one process cannot read each other's.

_BACKENDS = ("claude", "codex", "stub")
_MODES = ("native", "ollama", "pty")


@dataclass(frozen=True)
class AgentProfile:
    """A fully resolved agent configuration.

    Every field is already routed. Under `ollama` mode the model and the effort
    come from the `ollama:` block, and a backend reading `self.model` no longer
    has to know that.
    """

    backend: str
    mode: str
    model: str
    effort: str
    ollama_context_window: int | None = None
    ollama_cache_ttl_s: int | None = None
    account: str | None = None
    account_pool: tuple[str, ...] = ()
    account_base: tuple[str, str] | None = None
    overrides: tuple[tuple[str, str], ...] = ()

    @property
    def key(self) -> str:
        """Canonical `backend:mode:model`, folded into session UUID seeds.

        This is a wire format, not a label. It seeds `uuid5`, so changing the
        string restarts every live session that used the old one. That is why
        codex substitutes `default` for an empty model and claude does not: the
        asymmetry predates this type, and preserving it is what keeps sessions
        written by an earlier build resolvable.
        """
        model = self.model or ("default" if self.backend == "codex" else "")
        return f"{self.backend}:{self.mode}:{model}"


# The fields one conversation may pin from chat, named once. The command
# grammar, the file a daemon stores them in, and `apply_override` all have to
# agree about these, and a key that is not here must never reach `replace`: a
# stored file is edited by hand at least once, and `replace` would raise on the
# typo, taking down the turn that read it.
OVERRIDABLE_FIELDS = ("model", "effort")


def apply_override(profile: AgentProfile, overrides: Mapping[str, str]) -> AgentProfile:
    """`profile` with what one conversation pinned, or `profile` unchanged.

    Applied to the *resolved* profile rather than to the settings, which is the
    whole reason this is safe: the resolver has already routed each field out of
    the right block for the mode, so a pinned value lands in the same field a
    configured one would. Under ollama that means the shared ollama keys, and
    nothing downstream has to know which block answered.

    An unknown key is dropped rather than raising, for the reason
    `OVERRIDABLE_FIELDS` gives.
    """
    pinned = {
        key: value for key, value in overrides.items() if key in OVERRIDABLE_FIELDS
    }
    return (
        replace(profile, **pinned, overrides=tuple(sorted(pinned.items())))
        if pinned
        else profile
    )


def profile_names() -> list[str]:
    """Every defined profile name. Empty when none are configured."""
    table = settings.operator("agent").get("profiles")
    return sorted(str(name) for name in table) if isinstance(table, dict) else []


def _profile_overlay(name: str) -> dict[str, object]:
    """One named block out of `agent.profiles`. Raises when it does not exist.

    A missing profile is a config error, not a reason to fall back to the
    global settings: falling back would run the entry on the expensive model it
    was explicitly moved off, and nothing would say so.
    """
    table = settings.operator("agent").get("profiles")
    if not isinstance(table, dict):
        raise ValueError(
            f"agent.profiles: no profiles are defined, so {name!r} cannot resolve"
        )
    block = table.get(name)
    if block is None:
        known = ", ".join(sorted(str(k) for k in table)) or "none"
        raise ValueError(f"Unknown agent profile: {name!r} (defined: {known})")
    if not isinstance(block, dict):
        raise ValueError(
            f"agent.profiles.{name}: must be a mapping, got {type(block).__name__}"
        )
    return cast("dict[str, object]", block)


# The chat platforms whose conversations `agent.channel_profiles` can route. A
# key outside this set is refused rather than ignored: `slak:` would otherwise
# leave every channel it names on the global model with nothing said.
CHANNEL_PROFILE_PLATFORMS = ("slack", "telegram")


def _channel_profile_routes() -> dict[str, dict[str, object]]:
    """`agent.channel_profiles` with its shape checked and its rows unchecked.

    Raises ValueError on a structural defect: the table or a platform's entry
    is not a mapping, or a platform key is unknown. Those fail every lookup, on
    every platform, since there is no telling which channels a misspelt or
    malformed platform entry meant to move. A row naming a missing profile is
    left for `_checked_row`, so it fails only its own channel.
    """
    raw = settings.operator("agent").get("channel_profiles")
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(
            "agent.channel_profiles: must be a mapping of platform to "
            f"{{channel id: profile name}}, got {type(raw).__name__}"
        )
    table: dict[str, dict[str, object]] = {}
    for platform, channels in raw.items():
        if platform not in CHANNEL_PROFILE_PLATFORMS:
            raise ValueError(
                f"agent.channel_profiles: unknown platform {platform!r} "
                f"(supported: {', '.join(CHANNEL_PROFILE_PLATFORMS)})"
            )
        if channels is None:
            continue
        if not isinstance(channels, dict):
            raise ValueError(
                f"agent.channel_profiles.{platform}: must be a mapping of channel "
                f"id to profile name, got {type(channels).__name__}"
            )
        # Compared as text, as `accounts._subject_rule` does: YAML reads an
        # unquoted Telegram chat id as an int, the frontend hands back a str.
        table[str(platform)] = {str(k): v for k, v in channels.items()}
    return table


def _checked_row(platform: str, channel: str, name: object, known: list[str]) -> str:
    """One row's profile name, or ValueError naming the row."""
    where = f"agent.channel_profiles.{platform}.{channel}"
    if not isinstance(name, str) or not name:
        raise ValueError(f"{where}: must name a profile, got {name!r}")
    if name not in known:
        defined = ", ".join(known) or "none"
        raise ValueError(
            f"{where}: unknown profile {name!r} (defined in agent.profiles: {defined})"
        )
    return name


def validate_channel_profiles() -> None:
    """Refuse a malformed `agent.channel_profiles`, every row. Raises ValueError.

    Preflight runs this, so neither the chat daemon nor the jobs worker starts
    with a bad row anywhere.
    """
    known = profile_names()
    for platform, rows in _channel_profile_routes().items():
        for channel, name in rows.items():
            _checked_row(platform, channel, name, known)


def channel_profile(platform: str, channel: str) -> str | None:
    """The profile `agent.channel_profiles` assigns this conversation, or None.

    None means "run on the global configuration", and is returned when nothing
    maps this channel, including when the frontend cannot name the channel
    (`""`). A row naming a profile that does not exist raises instead, for the
    reason `_profile_overlay` gives: falling back would put the channel on the
    model it was explicitly moved off, silently. Only this channel's row is
    checked, because the file is re-read per turn and an edit made while the
    daemon runs never passes through preflight: a typo in one row must fail
    that channel, not every chat on the platform.

    Why this is not `routing.<platform>.channels` in `accounts.py`, which already
    maps a channel to something: that table selects an ACCOUNT, and using it here
    would cost three things. Configuring any account or route switches every
    chat into account mode (`accounts.apply_profile` clears the daemon default
    and a selection file is persisted per session); an account carries a model
    but no effort; and a Claude account with no `home` runs without the
    daemon's CLAUDE_CONFIG_DIR (`sandbox` drops it), so the operator's own
    config directory is lost. A named agent profile carries
    model and effort and changes nothing else.

    Session identity: a chat session's uuid is seeded from the chat id and its
    `/new` state alone (`Orchestrator.session_uuid`); `AgentProfile.key` seeds
    only job and cron sessions. So mapping a channel that already has threads
    does NOT restart them: their next turn continues the same session on the
    new profile, as a global configuration edit would.
    """
    if not channel:
        return None
    rows = _channel_profile_routes().get(platform, {})
    if channel not in rows:
        return None
    return _checked_row(platform, channel, rows[channel], profile_names())


def _overlay_str(block: object, key: str, where: str, fallback: str) -> str:
    """`block[key]` when the profile sets it, else the global value.

    The profile beats the environment on purpose. The env-beats-file rule in
    `settings` protects a daemon-wide default from a `config.yaml` nobody
    edited; a profile is neither daemon-wide nor a default, and an operator who
    names one on an entry means it.
    """
    if not isinstance(block, Mapping):
        return fallback
    value = block.get(key)
    if value is None:
        return fallback
    if not isinstance(value, str):
        raise ValueError(f"{where}.{key}: must be a string, got {type(value).__name__}")
    return value


def resolve_profile(name: str | None = None) -> AgentProfile:
    """Resolve the agent configuration, optionally overlaid with a named profile.

    `None` reproduces the global configuration exactly, so every caller that
    does not care about profiles keeps today's behaviour.

    Raises ValueError on an unknown profile, backend, or mode, and on an ollama
    mode with no model -- the same misconfigurations `get_backend` has always
    refused, now refused once instead of in each consumer.
    """
    overlay: dict[str, object] = _profile_overlay(name) if name else {}
    # Only ever interpolated into an error, and only a profile can produce one:
    # with no overlay every lookup falls through to the global value.
    where = f"agent.profiles.{name}" if name else "agent"

    backend = _overlay_str(
        overlay, "backend", where, settings.get("AGENT_BACKEND", "claude")
    ).lower()
    if backend not in _BACKENDS:
        raise ValueError(
            f"Unknown AGENT_BACKEND: {backend!r} (supported: claude, codex, stub)"
        )

    if backend == "stub":
        # Production gate: scripted replies must never serve real traffic
        # because a test config was copied. Explicit COTF_ALLOW_STUB=1, or
        # running under pytest, is required.
        from claude_on_the_fly.backends.stub import stub_allowed

        if not stub_allowed():
            raise ValueError(
                "agent.backend=stub is refused outside tests: set "
                "COTF_ALLOW_STUB=1 to opt in explicitly, or choose a real "
                "backend (claude, codex)"
            )
        # The stub has no CLI, no mode, and no account: native only, and a
        # non-native mode is a config error rather than a silent ignore.
        stub_block = overlay.get("stub")
        stub_mode = _overlay_str(
            stub_block, "mode", f"{where}.stub", settings.get("STUB_MODE", "native")
        ).lower()
        if stub_mode != "native":
            raise ValueError(f"Unknown STUB_MODE: {stub_mode!r} (supported: native)")
        return AgentProfile(
            backend="stub",
            mode="native",
            model=_overlay_str(
                stub_block, "model", f"{where}.stub", settings.get("STUB_MODEL", "stub")
            ).strip()
            or "stub",
            effort="",
        )

    block = overlay.get(backend)
    mode = _overlay_str(
        block,
        "mode",
        f"{where}.{backend}",
        settings.get(f"{backend.upper()}_MODE", "native"),
    ).lower()
    if mode not in _MODES:
        raise ValueError(
            f"Unknown {backend.upper()}_MODE: {mode!r} (supported: native, ollama, pty)"
        )

    if mode != "ollama":
        return AgentProfile(
            backend=backend,
            mode=mode,
            model=_overlay_str(
                block,
                "model",
                f"{where}.{backend}",
                settings.get(f"{backend.upper()}_MODEL"),
            ).strip(),
            effort=_overlay_str(
                block,
                "effort",
                f"{where}.{backend}",
                settings.get(f"{backend.upper()}_EFFORT"),
            ).strip(),
        )

    ollama = overlay.get("ollama")
    model = _overlay_str(
        ollama, "model", f"{where}.ollama", settings.get("OLLAMA_MODEL")
    ).strip()
    if not model:
        raise ValueError(
            f"{backend.upper()}_MODE=ollama requires OLLAMA_MODEL to be set"
        )
    return AgentProfile(
        backend=backend,
        mode=mode,
        model=model,
        effort=_overlay_str(
            ollama, "effort", f"{where}.ollama", settings.get("OLLAMA_EFFORT")
        ).strip(),
        ollama_context_window=_ollama_context_window(
            _overlay_str(
                ollama,
                "context_window",
                f"{where}.ollama",
                settings.get("OLLAMA_CONTEXT_WINDOW"),
            )
        ),
        ollama_cache_ttl_s=_ollama_cache_ttl_s(
            _overlay_str(
                ollama,
                "cache_ttl_min",
                f"{where}.ollama",
                settings.get("OLLAMA_CACHE_TTL_MIN"),
            )
        ),
    )


def get_backend(profile: AgentProfile | None = None) -> AgentBackend:
    """Build the backend for `profile`, or for the global `agent:` config.

    Raises ValueError on misconfiguration, via `resolve_profile`.
    """
    from claude_on_the_fly import accounts

    base = profile if profile is not None else resolve_profile()
    if base.backend == "stub":
        # Gate here as well as in resolve_profile/StubBackend: a profile
        # built by hand and passed in never went through resolve_profile.
        # No account, no credential, no CLI: account routing must never
        # demand a profile for a backend that cannot spend anything.
        from claude_on_the_fly.backends.stub import require_stub_allowed

        require_stub_allowed()
        return _build_stub_backend(base)
    resolved = accounts.resolve_profile(base)
    if resolved.backend == "claude":
        return _build_claude_backend(resolved)
    return _build_codex_backend(resolved)


def argv_for_log(argv: list[str], cap: int = 60) -> str:
    """Render an argv for a debug line: every token kept, long ones elided.

    Capping the *list* was the old approach and it hid the whole command. Under
    a jail the wrapper comes first, so `argv[:4]` on a macOS seatbelt spawn was
    `sandbox-exec -f <profile> -D` and the 33 tokens after it -- the binary,
    `--model`, `--effort` -- never appeared. A model-switching bug is exactly
    when someone reads this line, and it answered nothing.

    Capping each *token* keeps the shape of the command instead. The cap is not
    cosmetic: `--system-prompt` carries the whole system prompt as one argument,
    tens of thousands of characters, and that is what the original truncation
    was really protecting the log from. Eliding by token keeps it out while
    still naming the flag it belongs to.
    """
    return " ".join(
        token if len(token) <= cap else f"{token[:cap]}...[{len(token)} chars]"
        for token in argv
    )


def resolve_session_log(workspace: Path, session_uuid: str) -> Path | None:
    """Locate a job's session JSONL across every backend, not just the current
    one.

    The process viewing the log (the TUI) isn't necessarily configured for the
    backend that ran the job: the daemon may run codex while the dashboard's
    shell is claude:native. Each backend stores logs in its own tree, and session
    UUIDs are seeded per backend, so a given (workspace, uuid) exists in exactly
    one store — the first hit is unambiguous. Each backend's session_log_path
    only depends on its store location, so the bare constructor is enough.

    Codex is tried last on purpose: claude resolves with a single path stat, but
    codex's no-mapping fallback scans the rollout tree, so we only pay for it
    when the cheap backend misses (a real codex session, or none yet).
    """
    from claude_on_the_fly.backends.claude import ClaudeBackend
    from claude_on_the_fly.backends.codex import CodexBackend
    from claude_on_the_fly.backends.stub import StubBackend

    for build in (StubBackend, ClaudeBackend, CodexBackend):
        try:
            # StubBackend construction is gated (refused outside tests
            # without COTF_ALLOW_STUB=1); that refusal just means no stub
            # session log is visible to this process, not an error.
            path = build().session_log_path(workspace, session_uuid)
        except Exception:
            continue
        if path is not None:
            return path
    return None


def current_backend_key(profile: AgentProfile | None = None) -> str:
    """Canonical `backend:mode:model` string for `profile`, or for the global config.

    Folded into session UUID seeds so each (backend, mode, model) combo gets
    its own session JSONL. Switching between e.g. claude-native and
    claude-via-ollama no longer poisons the saved session -- the new combo
    starts a fresh thread and picks up prior context via the cross-backend
    handoff path in `transcript`. A job that names a profile gets the same
    treatment, which is why changing an entry's model restarts its transcript.

    Raises ValueError on the same misconfigurations as `get_backend()` so
    callers fail loudly instead of silently colliding sessions.
    """
    return (profile if profile is not None else resolve_profile()).key


def _ollama_context_window(raw: str) -> int | None:
    """Parse the operator-declared context window for ollama mode.

    None for unset or unusable values, which leaves ollama reporting no reading
    at all — the behaviour before this setting existed. A junk value disables
    the reading rather than taking the daemon down, and is logged so a typo does
    not look like a silently working setting.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        window = int(raw)
    except ValueError:
        logger.warning(
            "OLLAMA_CONTEXT_WINDOW=%r is not a number, ollama reports no context",
            raw,
        )
        return None
    if window <= 0:
        logger.warning(
            "OLLAMA_CONTEXT_WINDOW=%d is not positive, ollama reports no context",
            window,
        )
        return None
    return window


def _ollama_cache_ttl_s(raw: str) -> int | None:
    """Parse the operator-declared cache lifetime for ollama mode, in seconds.

    Ollama's cloud cache is implicit and documents no lifetime, so the engine
    cannot know one; unset leaves ollama chats out of idle compaction, as they
    were before this setting existed. A junk value does the same and is logged.
    """
    raw = raw.strip()
    if not raw:
        return None
    try:
        minutes = int(raw)
    except ValueError:
        logger.warning("OLLAMA_CACHE_TTL_MIN=%r is not a number, ignoring it", raw)
        return None
    if minutes <= 0:
        logger.warning("OLLAMA_CACHE_TTL_MIN=%d is not positive, ignoring it", minutes)
        return None
    return minutes * 60


def _build_claude_backend(profile: AgentProfile) -> AgentBackend:
    from claude_on_the_fly.backends.claude import ClaudeBackend

    if profile.mode == "ollama":
        # No `model`: the launcher already pins it, and passing it too would put
        # `--model` on the claude argv that ollama is wrapping.
        return ClaudeBackend(
            launcher=OllamaLauncher(model=profile.model),
            ollama_context_window=profile.ollama_context_window,
            effort=profile.effort,
        )
    return ClaudeBackend(
        pty=profile.mode == "pty", model=profile.model, effort=profile.effort
    )


def _build_stub_backend(profile: AgentProfile) -> AgentBackend:
    from claude_on_the_fly.backends.stub import StubBackend

    return StubBackend(model=profile.model)


def _build_codex_backend(profile: AgentProfile) -> AgentBackend:
    from claude_on_the_fly.backends.codex import CodexBackend

    if profile.mode == "ollama":
        return CodexBackend(
            launcher=OllamaLauncher(model=profile.model), effort=profile.effort
        )
    return CodexBackend(
        pty=profile.mode == "pty", model=profile.model, effort=profile.effort
    )


_TURN_SEMAPHORES: dict[int, asyncio.Semaphore] = {}


def _turn_limit() -> int | None:
    """Configured concurrent-turn cap. Unset = unlimited (legacy).

    An explicit limit <= 0 is an error, not a synonym for unlimited: a typo
    that silently removes the cap is how a daemon ends up hosting unbounded
    concurrent CLIs. Omit the key for unlimited.
    """
    raw = settings.get("COTF_MAX_CONCURRENT_TURNS", "").strip()
    if not raw:
        return None
    try:
        limit = int(raw)
    except ValueError:
        raise settings.SettingsError(
            f"limits.max_concurrent_turns must be an integer, got {raw!r}"
        ) from None
    if limit <= 0:
        raise settings.SettingsError(
            f"limits.max_concurrent_turns must be a positive integer, got "
            f"{limit}; omit the key for unlimited concurrency"
        )
    return limit


def _turn_semaphore(limit: int | None = None) -> asyncio.Semaphore | None:
    """This process's share of the concurrent-turn cap (P2-4).

    The semaphore alone was the whole cap, which made the limit per-daemon:
    chat daemon + jobs worker + a second daemon each allowed `limit` turns.
    It is now the first of two layers -- it keeps in-process queue order --
    and `_acquire_turn_slot` takes a cross-process slot from
    `limits.CrossProcessLimiter` underneath it, which is the layer that
    actually bounds the machine-wide total.
    """
    if limit is None:
        limit = _turn_limit()
        if limit is None:
            return None
    if limit not in _TURN_SEMAPHORES:
        _TURN_SEMAPHORES[limit] = asyncio.Semaphore(limit)
    return _TURN_SEMAPHORES[limit]


@dataclass
class _TurnSlot:
    """A held turn slot: the in-process semaphore plus the shared lease."""

    semaphore: asyncio.Semaphore
    lease: limits.SlotLease

    async def release(self) -> None:
        # Shared lease first, so the freed capacity is visible to other
        # processes before a local waiter wakes and queues for it. A lease
        # release failure (corrupt shared state) must not mask the turn's
        # own result or error, and the semaphore is released either way.
        try:
            await self.lease.release_async()
        except limits.LimitsError:
            logger.exception(
                "could not release the shared turn-limit slot; it stays "
                "recorded until this process exits or the state is fixed"
            )
        finally:
            self.semaphore.release()


def _validate_timeout(timeout: float | None, where: str) -> float | None:
    """A timeout must be finite and positive when given.

    `inf`/`nan`/negative values used to flow into wait_for and backend
    deadlines, where nan compares false against everything and a negative
    value behaves as already-expired in some paths and unlimited in others.
    None stays allowed: it is the documented "no caller deadline" shape.
    """
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not math.isfinite(timeout) or timeout <= 0:
        raise settings.SettingsError(
            f"{where} must be a finite positive number of seconds, got {timeout!r}"
        )
    return float(timeout)


async def _acquire_turn_slot(timeout: float | None) -> _TurnSlot | None:
    """Take a concurrency slot, waiting at most `timeout` in the queue.

    An unbounded queue wait meant a turn could sit behind the semaphore
    forever -- past its own timeout, which only starts once it runs. The
    queue cap equals the turn timeout (DEFAULT_TIMEOUT when the caller set
    no deadline), and it budgets both layers together: first this process's
    semaphore, then the cross-process slot shared with the jobs worker and
    any sibling daemon (see `limits`). Unset limit = no slot, no state
    file, legacy unlimited behaviour. Corrupt shared state raises
    `limits.LimitsError` -- the turn is refused rather than run uncapped.
    """
    limit = _turn_limit()
    if limit is None:
        return None
    semaphore = _turn_semaphore(limit)
    assert semaphore is not None
    wait = timeout if timeout is not None else DEFAULT_TIMEOUT
    loop = asyncio.get_running_loop()
    deadline = loop.time() + wait

    def queue_timeout() -> TimeoutError:
        return TimeoutError(
            f"turn waited {wait:.0f}s for a concurrency slot "
            "(limits.max_concurrent_turns) and gave up"
        )

    try:
        await asyncio.wait_for(
            semaphore.acquire(), timeout=max(0.0, deadline - loop.time())
        )
    except TimeoutError:
        raise queue_timeout() from None
    # DATA_DIR is read at call time, not captured: frontends and tests
    # redirect the module global, and the shared state must follow it.
    limiter = limits.CrossProcessLimiter(
        limit, state_dir=limits.default_state_dir(DATA_DIR)
    )
    try:
        lease = await limiter.acquire_async(timeout=max(0.0, deadline - loop.time()))
    except limits.LimitsTimeoutError:
        semaphore.release()
        raise queue_timeout() from None
    except BaseException:
        # Corrupt state (LimitsError) or cancellation: the local slot goes
        # back either way. acquire_async itself guarantees a cancelled
        # waiter leaks no shared slot.
        semaphore.release()
        raise
    return _TurnSlot(semaphore=semaphore, lease=lease)


async def run(
    workspace: Path,
    session_uuid: str,
    prompt: str,
    platform: str,
    user_name: str = "unknown",
    channel_context: str = "dm",
    timeout: float | None = DEFAULT_TIMEOUT,
    nudge_prompt: str | None = None,
    profile: AgentProfile | None = None,
    facts: dict[str, str] | None = None,
) -> Response:
    if timeout is None:
        raw_timeout = settings.get("COTF_TURN_TIMEOUT_SECONDS", "").strip()
        if raw_timeout:
            try:
                timeout = float(raw_timeout)
            except ValueError:
                raise settings.SettingsError(
                    f"limits.turn_timeout_seconds must be a number, got {raw_timeout!r}"
                ) from None
    timeout = _validate_timeout(timeout, "limits.turn_timeout_seconds")
    slot = await _acquire_turn_slot(timeout)
    try:
        return await _run_inner(
            workspace,
            session_uuid,
            prompt,
            platform,
            user_name,
            channel_context,
            timeout,
            nudge_prompt,
            profile,
            facts,
        )
    finally:
        if slot is not None:
            await slot.release()


async def _run_inner(
    workspace: Path,
    session_uuid: str,
    prompt: str,
    platform: str,
    user_name: str = "unknown",
    channel_context: str = "dm",
    timeout: float | None = DEFAULT_TIMEOUT,
    nudge_prompt: str | None = None,
    profile: AgentProfile | None = None,
    facts: dict[str, str] | None = None,
) -> Response:
    from claude_on_the_fly import account_fallback, accounts

    original = profile if profile is not None else resolve_profile()
    if original.backend == "stub":
        return await get_backend(original).run(
            workspace,
            session_uuid,
            prompt,
            platform,
            user_name=user_name,
            channel_context=channel_context,
            timeout=timeout,
            nudge_prompt=nudge_prompt,
            facts=facts,
        )
    resolved = accounts.resolve_profile(original)
    if original.account is None:
        saved = accounts.saved_selection(platform, session_uuid, original.backend)
        if resolved.account_pool or (saved is not None and saved.pool):
            chosen = saved or accounts.selection(
                platform, session_uuid, original.backend, "", "", persist=True
            )
            resolved = replace(
                accounts.apply_profile(original, chosen.account),
                account_pool=chosen.pool,
            )

    async def invoke(
        candidate: AgentProfile, attempt_prompt: str, remaining: float | None
    ) -> Response:
        account = accounts.for_profile(candidate)
        with accounts.use(account, mode=candidate.mode):
            accounts.prepare(workspace)
            return await get_backend(candidate).run(
                workspace,
                session_uuid,
                attempt_prompt,
                platform,
                user_name=user_name,
                channel_context=channel_context,
                timeout=remaining,
                nudge_prompt=nudge_prompt if attempt_prompt == prompt else None,
                facts=facts,
            )

    return await account_fallback.run(
        resolved, workspace, session_uuid, prompt, platform, invoke, timeout
    )


async def compact(
    workspace: Path,
    session_uuid: str,
    timeout: float | None = DEFAULT_TIMEOUT,
    profile: AgentProfile | None = None,
) -> Compaction | None:
    """Compact a session's history. None when the backend doesn't support it.

    Takes the profile because a compaction that ran under different settings
    than the turn it compacts would summarize with a model the conversation
    never used.
    """
    from claude_on_the_fly import accounts

    timeout = _validate_timeout(timeout, "compact timeout")
    # Compaction is a model turn too: it takes a concurrency slot (with the
    # same queue cap) instead of running beside the cap, and the timeout is
    # enforced here as a backstop even if a backend ignores its deadline.
    slot = await _acquire_turn_slot(timeout if timeout is not None else COMPACT_TIMEOUT)
    try:
        base = profile if profile is not None else resolve_profile()
        if base.backend == "stub":
            compacting = get_backend(base).compact(
                workspace, session_uuid, timeout=timeout
            )
        else:
            resolved = accounts.resolve_profile(base)
            account = accounts.for_profile(resolved)
            with accounts.use(account, mode=resolved.mode):
                accounts.prepare(workspace)
                backend = get_backend(resolved)
                compactor = getattr(backend, "compact", None)
                if compactor is None:
                    return None
                compacting = compactor(workspace, session_uuid, timeout=timeout)
                if timeout is not None:
                    return await asyncio.wait_for(compacting, timeout=timeout)
                return await compacting
        if timeout is not None:
            return await asyncio.wait_for(compacting, timeout=timeout)
        return await compacting
    finally:
        if slot is not None:
            await slot.release()

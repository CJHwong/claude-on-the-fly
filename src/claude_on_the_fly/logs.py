"""Log file naming, handlers, and retention for ~/.claude-on-the-fly/logs/.

One file per (role, host, day): `logs/<role>-<host>-<date>.log`. Three things
here exist because a single `<platform>.log` written by every process on every
machine is the worst possible shape for this directory:

- **The filename carries role + host + day**, so no two writers share a path. A
  file syncer cannot merge concurrent appends to one file: it keeps one version
  and drops the other beside it as `NAME.sync-conflict-<date>-<device>.log`.
- **A day rolls over by opening the next file, never by renaming.** A
  `TimedRotatingFileHandler` renames `slack.log` -> `slack.log.2026-07-24`,
  which to a syncer is two whole multi-megabyte files changing at once. A
  rolled file here is never written again.
- **No console handler when stderr is not a terminal.** `supervisor.spawn`
  redirects a daemon's stdout/stderr into `<role>.stdout`, so a console handler
  duplicated the entire log into a second file — 18 MB of pure copy for the
  slack daemon, and a second file to conflict over. Real pre-logging crash
  output (an import-time traceback) still lands there.

`role` is which process wrote it: `slack` / `telegram` / `cron` / `jobs` /
`cron`, plus `cron-<entry>` for a cron entry's own output.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import logging
import os
import re
import socket
import stat
import sys
import time
from collections import deque
from datetime import date, timedelta
from pathlib import Path

from claude_on_the_fly import agent, settings

_FMT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
# Long enough that a daemon which misbehaved a few weeks ago can still be read
# back. Matches the window finished job workspaces keep, so an operator has one
# number in mind rather than two.
DEFAULT_KEEP_DAYS = 30

# How much of a redacted string survives when content logging is enabled.
CONTENT_PREVIEW_CHARS = 80

# --- Total-size bounds (D07) -------------------------------------------------
# Age retention alone does not bound disk: one flooding daemon can write
# gigabytes inside a single day, well inside the keep window. Three caps
# close that, all in this layer so every daemon inherits them:
# - one file rolls to the next numbered segment at MAX_LOG_FILE_BYTES
#   (segment 0 keeps the legacy `<role>-<host>-<date>.log` name, later
#   segments are `<role>-<host>-<date>.<n>.log`; still open-next, never
#   rename, so the syncer argument in the module docstring holds);
# - `prune` enforces MAX_LOG_TOTAL_BYTES across the whole directory,
#   oldest first, even when age pruning is disabled (keep_days=0);
# - the handler coalesces repeats of the same record inside
#   COALESCE_WINDOW_S and truncates any single record, so a tight error
#   loop or one giant DEBUG dump cannot fill a segment by itself.
MAX_LOG_FILE_BYTES = 50 * 1024 * 1024
MAX_LOG_TOTAL_BYTES = 500 * 1024 * 1024
MAX_LOG_RECORD_CHARS = 64 * 1024
COALESCE_WINDOW_S = 60.0
# Every Nth repeat of a coalesced record is let through with a count, so a
# flood stays visible (and countable) without writing every copy.
COALESCE_EMIT_EVERY = 100
# Bound on distinct records tracked for coalescing; past it the oldest
# entry is forgotten (its next repeat simply logs again).
_COALESCE_TRACKED_MAX = 1024
# redact_argv token-count cap: per-token clipping alone still lets an argv
# of a million short tokens write a multi-megabyte audit line.
REDACT_ARGV_MAX_TOKENS = 64

logger = logging.getLogger(__name__)

# Private-by-default modes for everything under DATA_DIR. The tree holds
# credentials (.env), transcripts, heartbeats naming pids, and logs that
# may carry a leaked token for the retention window; group/other access
# is never part of the design (every reader runs as the operator).
PRIVATE_DIR_MODE = 0o700
PRIVATE_FILE_MODE = 0o600
# Bound on the startup subtree walk, so a pathological tree cannot turn
# daemon start into an unbounded scan. Past it we warn and stop; the
# directories nearest the root -- state, logs, panes -- are visited
# first because the walk is breadth-first.
_TIGHTEN_MAX_DIRS = 20_000


def disable_core_dumps() -> None:
    """RLIMIT_CORE=0 for this process (and the children it spawns).

    A daemon holding bot tokens and API keys in memory must not leave a
    core file behind when it crashes: the dump is the whole address
    space, credentials included, in a directory nobody audits. Called
    at every daemon entry point and from `configure`, so no route in
    forgets it. Best-effort: a platform without resource limits (or a
    hard limit already below zero, which does not exist) is not a
    reason to refuse to start.
    """
    try:
        import resource

        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except Exception:
        pass


def ensure_private_dir(path: Path) -> Path:
    """Create `path` (and parents) and tighten it to 0700.

    An existing directory with group/other bits is chmodded and the
    tightening is logged: silently leaving a world-readable state dir
    is the leak, and silently changing modes is the surprise, so it is
    neither. A symlink is followed only to tighten its target -- the
    operator may legitimately point DATA_DIR through one -- and that
    is logged too. Failures warn rather than raise: retention and
    logging must not take a daemon down, and the caller that needs the
    directory will fail on its own write if it is truly unusable.
    """
    try:
        path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    except OSError as exc:
        logger.warning("logs: cannot create private directory %s: %s", path, exc)
        return path
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return path
    if path.is_symlink():
        logger.warning("logs: %s is a symlink; tightening its target to 0700", path)
    if mode & 0o077:
        try:
            path.chmod(PRIVATE_DIR_MODE)
            logger.warning(
                "logs: tightened %s from %04o to 0700 (DATA_DIR holds "
                "credentials and transcripts)",
                path,
                mode,
            )
        except OSError as exc:
            logger.warning(
                "logs: %s is mode %04o and cannot be tightened to 0700: %s",
                path,
                mode,
                exc,
            )
    return path


def tighten_private_tree(root: Path) -> int:
    """Chmod every directory under `root` to 0700; return how many changed.

    Breadth-first, never following a symlinked directory (a link inside
    a workspace points wherever the agent chose; chmodding through it
    would tighten a tree that is not ours). Symlinks are counted and
    warned about once, not per link. This is the DATA_DIR subtree
    sweep `configure` runs at startup: directories created before this
    rule, or by a tool with a loose umask, do not stay readable just
    because nobody revisited them.
    """
    if not root.is_dir():
        return 0
    ensure_private_dir(root)
    changed = 0
    symlinks = 0
    visited = 0
    queue: deque[Path] = deque([root])
    while queue:
        current = queue.popleft()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_symlink():
                    if entry.is_dir():
                        symlinks += 1
                    continue
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except OSError:
                continue
            visited += 1
            if visited > _TIGHTEN_MAX_DIRS:
                logger.warning(
                    "logs: DATA_DIR subtree tightening stopped after %d "
                    "directories under %s; deeper directories were not checked",
                    _TIGHTEN_MAX_DIRS,
                    root,
                )
                queue.clear()
                break
            child = Path(entry.path)
            try:
                mode = stat.S_IMODE(entry.stat(follow_symlinks=False).st_mode)
            except OSError:
                continue
            if mode & 0o077:
                try:
                    child.chmod(PRIVATE_DIR_MODE)
                    changed += 1
                except OSError as exc:
                    logger.warning(
                        "logs: cannot tighten %s (mode %04o) to 0700: %s",
                        child,
                        mode,
                        exc,
                    )
            queue.append(child)
    if changed:
        logger.warning(
            "logs: tightened %d director%s under %s to 0700",
            changed,
            "y" if changed == 1 else "ies",
            root,
        )
    if symlinks:
        logger.warning(
            "logs: %d symlinked director%s under %s left alone (not followed)",
            symlinks,
            "y" if symlinks == 1 else "ies",
            root,
        )
    return changed


def open_private_append(path: Path):
    """Append-mode text handle for a private file, refusing a symlink.

    O_NOFOLLOW so a planted link at a log/state path cannot redirect
    the daemon's writes into a file of the planter's choosing, and
    fchmod 0600 so an existing loose-mode file is tightened on the
    descriptor actually being written, not by a racy path chmod.
    Raises OSError like open(); callers decide what a failure costs.
    The parent is the caller's to create (`ensure_private_dir`), so a
    missing directory stays the error it always was.
    """
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
    except OSError:
        os.close(fd)
        raise
    return os.fdopen(fd, "a", encoding="utf-8")


def write_private_text(path: Path, text: str) -> None:
    """Write `text` to `path` at 0600, refusing to follow a symlink."""
    ensure_private_dir(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, PRIVATE_FILE_MODE)
    try:
        os.fchmod(fd, PRIVATE_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(text)
    finally:
        if fd >= 0:
            os.close(fd)


def log_content() -> bool:
    """True when the log is already verbose enough for message text to belong.

    Tied to the level rather than its own switch, because DEBUG already carries
    content by several routes that no redaction helper controls: `raw slack
    event` dumps the whole event including `text`, and slack_bolt logs full
    request and response payloads. A separate knob implied you could run at DEBUG
    without content in the file, which was never true.

    So the rule is the level: at DEBUG the file has everything and should not be
    treated as shareable; at INFO and above, prompts and agent replies are
    reduced to their shape. That matters because these files live in a directory
    shaped for a file syncer (see the module docstring), so anything written here
    should be assumed to leave the machine and to sit there for the retention
    window.

    Reads the root logger, which is where `configure` puts LOG_LEVEL.
    """
    return logging.getLogger().isEnabledFor(logging.DEBUG)


def redact(text: str | None) -> str:
    """A loggable stand-in for message text.

    With content logging off this is shape only: length and nothing else, which
    is what actually gets diagnosed from (empty message, unexpectedly huge
    prompt, truncation). With it on, the first CONTENT_PREVIEW_CHARS characters,
    matching what these call sites logged before this existed.
    """
    if not text:
        return "<empty>"
    if log_content():
        # Mask before slicing: a token starting inside the preview and
        # running past it must be masked whole, not shown up to the
        # cut. The scan slice is bounded so a huge prompt is not
        # regex-scanned end to end for an 80-char preview.
        from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls

        scan = text[: CONTENT_PREVIEW_CHARS + 8192]
        return mask_secrets(strip_controls(scan))[0][:CONTENT_PREVIEW_CHARS]
    return f"<{len(text)} chars redacted>"


_SENSITIVE_ARGV_FLAGS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "passphrase",
        "token",
        "api-key",
        "api_key",
        "apikey",
        "secret",
        "client-secret",
        "access-token",
        "auth-token",
        "authorization",
        "cookie",
        "credential",
        "credentials",
        "private-key",
    }
)


def redact_argv(
    argv: list[str],
    *,
    max_token: int = 48,
    max_tokens: int = REDACT_ARGV_MAX_TOKENS,
) -> list[str]:
    """Argv with over-long elements clipped, so prose cannot ride along.

    The argv of a brokered command is a real audit record and stays at WARNING
    regardless: which subcommand, which flags, which repo. What does not belong
    is the payload of `--body`, `--message`, or a heredoc, which can be a whole
    comment the agent wrote. Clipping by length rather than by flag name keeps
    this from becoming another enumerate-the-bad list that a new flag walks past.

    The token *count* is capped too (D07), including at DEBUG: per-token
    clipping alone lets a million short tokens write a multi-megabyte line.
    The tail collapses to one `<+N more tokens>` marker so the audit record
    still says how much was dropped.
    """
    capped = list(argv[:max_tokens])
    dropped = len(argv) - len(capped)
    # Secret shapes are masked at every level, DEBUG included: clipping
    # by length alone left a short token whole and the first 48 chars
    # of a long one. A sensitive flag's following value is masked
    # whole whatever its shape (`--password hunter2` has none).
    from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls

    masked: list[str] = []
    mask_next = False
    for token in capped:
        if mask_next:
            masked.append("***")
            mask_next = False
            continue
        masked.append(mask_secrets(strip_controls(token))[0])
        flag = token.split("=", 1)[0].lower().lstrip("-")
        if "=" not in token and flag in _SENSITIVE_ARGV_FLAGS:
            mask_next = True
    if log_content():
        out = masked
    else:
        out = [
            token
            if len(token) <= max_token
            else f"{token[:max_token]}…<+{len(token) - max_token}>"
            for token in masked
        ]
    if dropped > 0:
        out.append(f"<+{dropped} more tokens>")
    return out


# `<role>-<host>-<YYYY-MM-DD>` plus an optional `.<segment>` size-rotation
# suffix (D07; segment 0 is written without one). Parsed from the right: the
# day always has two dashes and the host tag never has any (see `host_tag`),
# so a role containing dashes ("cron-my-entry") still resolves unambiguously.
_NAME_RE = re.compile(
    r"^(?P<role>.+)-(?P<host>[^-]+)-(?P<day>\d{4}-\d{2}-\d{2})"
    r"(?:\.(?P<segment>\d+))?$"
)
_HOST_UNSAFE = re.compile(r"[^A-Za-z0-9_]")


def host_tag() -> str:
    """Short identifier for this machine. `COTF_HOST_TAG` overrides.

    Dashes collapse to underscores so `<role>-<host>-<date>` stays parseable
    from the right even when the role itself contains dashes.
    """
    raw = settings.get("COTF_HOST_TAG") or socket.gethostname().split(".")[0]
    tag = _HOST_UNSAFE.sub("_", raw.replace("-", "_")).strip("_")
    return tag or "unknown"


def log_dir() -> Path:
    """`~/.claude-on-the-fly/logs`, read through the agent module every call.

    `agent.DATA_DIR` binds `Path.home()` at import time, so tests redirect it by
    patching that attribute; a module-level constant here would freeze it.
    """
    return agent.DATA_DIR / "logs"


def log_name(
    role: str,
    *,
    day: date | None = None,
    suffix: str = ".log",
    segment: int = 0,
) -> str:
    """Filename this process should write for `role` on `day` (default today).

    Segment 0 is the legacy name; a size rollover (D07) opens segment 1, 2, …
    as `<role>-<host>-<date>.<segment>.log` and never renames the full one.
    """
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", role):
        raise ValueError(f"log role {role!r} is not a safe name")
    if suffix not in (".log", ".stdout"):
        raise ValueError(f"log suffix {suffix!r} is not supported")
    stamp = (day or date.today()).isoformat()
    seg = f".{segment}" if segment > 0 else ""
    return f"{role}-{host_tag()}-{stamp}{seg}{suffix}"


def log_file(
    role: str,
    *,
    day: date | None = None,
    suffix: str = ".log",
    directory: Path | None = None,
    segment: int = 0,
) -> Path:
    """Path this process should write for `role`.

    `directory` lets a caller that owns its own `LOG_DIR` constant pass it in,
    so that module stays the single place its own path is redirected.
    """
    return (directory or log_dir()) / log_name(
        role, day=day, suffix=suffix, segment=segment
    )


def parse_log_name(path: Path) -> tuple[str, str, str] | None:
    """`(role, host, day)` for a file following the scheme, else None.

    Anything that does not match is left alone by retention, so a legacy
    `slack.log` or an operator's own file is never deleted.
    """
    if path.suffix not in (".log", ".stdout"):
        return None
    match = _NAME_RE.match(path.stem)
    if match is None:
        return None
    return match.group("role"), match.group("host"), match.group("day")


def log_segment(path: Path) -> int:
    """Size-rotation segment of a scheme file (0 for the legacy name)."""
    if path.suffix not in (".log", ".stdout"):
        return 0
    match = _NAME_RE.match(path.stem)
    if match is None or match.group("segment") is None:
        return 0
    return int(match.group("segment"))


def find_log(role: str, *, directory: Path | None = None) -> Path:
    """Newest log for `role`, for a reader that wants to tail it.

    Prefers this host's files, since that is what a live local daemon writes,
    and falls back to any host so a synced-in log from another machine is still
    readable. When nothing has been written yet this returns the path the
    daemon *would* write today, so a caller can name the file it is waiting on
    rather than handling None.
    """
    root = directory or log_dir()
    fallback = root / log_name(role)
    if not root.is_dir():
        return fallback
    mine: list[tuple[str, int, Path]] = []
    theirs: list[tuple[str, int, Path]] = []
    this_host = host_tag()
    for path in root.iterdir():
        if path.is_symlink():
            continue
        parsed = parse_log_name(path)
        if parsed is None or parsed[0] != role or path.suffix != ".log":
            continue
        # Newest day, then newest size-rotation segment within that day:
        # after a rollover the live writer is in the highest segment.
        (mine if parsed[1] == this_host else theirs).append(
            (parsed[2], log_segment(path), path)
        )
    for group in (mine, theirs):
        if group:
            return max(group)[2]
    return fallback


class DailyRoleFileHandler(logging.FileHandler):
    """Appends to `log_file(role)`, reopening when the date changes.

    Unlike the stdlib's timed handler this never renames: the date is in the
    filename, so a rollover is just the next `open()`. Delay-opens so a
    short-lived process that logs nothing leaves no file behind.

    Size rollover (D07): once the current segment reaches
    `MAX_LOG_FILE_BYTES` the next record opens segment+1 the same way, and
    `prune` runs so the directory total cap is enforced during a flood, not
    only at the next daemon start. On (re)start the handler resumes at the
    highest existing segment for today rather than appending to a segment
    an earlier incarnation already filled.

    Repeat coalescing (D07): the same record (level, logger, message)
    repeated inside `COALESCE_WINDOW_S` is written once; every
    `COALESCE_EMIT_EVERY`-th repeat goes through with a count suffix, and
    the first occurrence after the window logs again (with the suppressed
    count when there was one). A single record longer than
    `MAX_LOG_RECORD_CHARS` is truncated with a marker. Both operate on a
    copy, so other handlers still see the original record.
    """

    def __init__(
        self,
        role: str,
        *,
        max_file_bytes: int = MAX_LOG_FILE_BYTES,
        coalesce_window_s: float = COALESCE_WINDOW_S,
    ) -> None:
        self._role = role
        self._day = date.today()
        self._max_file_bytes = max(1, max_file_bytes)
        self._coalesce_window_s = coalesce_window_s
        # key -> [window_start_monotonic, repeats_suppressed]
        self._coalesced: dict[bytes, list[float]] = {}
        self._segment = self._resume_segment(self._day)
        self._segment_bytes = self._existing_bytes(self._day, self._segment)
        super().__init__(
            log_file(role, day=self._day, segment=self._segment),
            encoding="utf-8",
            delay=True,
        )

    def _resume_segment(self, day: date) -> int:
        """Highest segment already on disk for (role, this host, day)."""
        root = log_dir()
        if not root.is_dir():
            return 0
        prefix = f"{self._role}-{host_tag()}-{day.isoformat()}"
        best = 0
        try:
            entries = list(root.iterdir())
        except OSError:
            return 0
        for path in entries:
            if path.is_symlink():
                continue
            if path.suffix != ".log" or not path.name.startswith(prefix):
                continue
            parsed = parse_log_name(path)
            if parsed is not None and parsed[0] == self._role:
                best = max(best, log_segment(path))
        return best

    def _existing_bytes(self, day: date, segment: int) -> int:
        path = log_file(self._role, day=day, segment=segment)
        if path.is_symlink():
            return 0
        try:
            return path.stat().st_size
        except OSError:
            return 0

    def _open(self):  # type: ignore[override]
        """Open the log file 0600, refusing a planted symlink.

        FileHandler._open follows links and inherits the umask mode;
        a log path is predictable (role-host-date), so both are the
        leak/redirect this layer exists to prevent. fchmod on the
        descriptor tightens an existing loose file in place.
        """
        ensure_private_dir(Path(self.baseFilename).parent)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self.baseFilename, flags, PRIVATE_FILE_MODE)
        try:
            os.fchmod(fd, PRIVATE_FILE_MODE)
        except OSError:
            os.close(fd)
            raise
        return os.fdopen(fd, self.mode, encoding=self.encoding, errors=self.errors)

    def _switch_to(self, day: date, segment: int) -> None:
        self.close()
        self._day = day
        self._segment = segment
        self.baseFilename = str(log_file(self._role, day=day, segment=segment))
        self._segment_bytes = self._existing_bytes(day, segment)

    def _coalesce(self, record: logging.LogRecord) -> logging.LogRecord | None:
        """The record to write, a counted copy, or None to suppress a repeat."""
        try:
            message = record.getMessage()
        except Exception:
            return record  # unformattable: logging's own error path owns it
        if len(message) > MAX_LOG_RECORD_CHARS:
            record = copy.copy(record)
            dropped = len(message) - MAX_LOG_RECORD_CHARS
            record.msg = f"{message[:MAX_LOG_RECORD_CHARS]}…<truncated {dropped} chars>"
            record.args = ()
            message = record.msg
        if self._coalesce_window_s <= 0:
            return record
        exc_name = (
            record.exc_info[0].__name__
            if record.exc_info and record.exc_info[0] is not None
            else ""
        )
        key = hashlib.blake2b(
            f"{record.levelno}\0{record.name}\0{exc_name}\0{message}".encode(
                "utf-8", errors="replace"
            ),
            digest_size=16,
        ).digest()
        now = time.monotonic()
        entry = self._coalesced.get(key)
        if entry is None or now - entry[0] >= self._coalesce_window_s:
            suppressed = int(entry[1]) if entry is not None else 0
            if len(self._coalesced) >= _COALESCE_TRACKED_MAX:
                oldest = min(self._coalesced, key=lambda k: self._coalesced[k][0])
                del self._coalesced[oldest]
            self._coalesced[key] = [now, 0]
            if suppressed:
                record = copy.copy(record)
                record.msg = (
                    f"{message} (repeated {suppressed} more time(s) "
                    f"in the previous {self._coalesce_window_s:.0f}s, coalesced)"
                )
                record.args = ()
            return record
        entry[1] += 1
        repeats = int(entry[1])
        if repeats % COALESCE_EMIT_EVERY != 0:
            return None
        counted = copy.copy(record)
        counted.msg = (
            f"{message} (repeated {repeats} time(s) in "
            f"{self._coalesce_window_s:.0f}s, coalescing)"
        )
        counted.args = ()
        return counted

    def emit(self, record: logging.LogRecord) -> None:
        today = date.today()
        if today != self._day:
            self._switch_to(today, self._resume_segment(today))
        elif self._segment_bytes >= self._max_file_bytes:
            self._switch_to(today, self._segment + 1)
            # A rollover means this daemon is writing fast; enforce the
            # directory total now instead of waiting for a restart that a
            # flooding daemon may never do. Best-effort, like all pruning.
            with contextlib.suppress(Exception):
                prune()
        to_write = self._coalesce(record)
        if to_write is None:
            return
        try:
            super().emit(to_write)
        except OSError:
            # A refused open (planted symlink, full disk) must not
            # raise into the daemon code that happened to log: the
            # logging module's own error path reports it, and the
            # next record retries the open.
            self.handleError(to_write)
        # Approximate accounting (formatted length, not exact bytes): the
        # cap is a flood bound, not an audit number, and stat-ing the file
        # on every record would tax the hot path it protects.
        try:
            self._segment_bytes += len(to_write.getMessage()) + 64
        except Exception:
            self._segment_bytes += 64


def configure(
    role: str,
    *,
    console: bool | None = None,
    level: str | None = None,
    prune_old: bool = True,
) -> None:
    """Wire the root logger to this (role, host, day) file, plus a console
    stream when stderr is a terminal.

    `console=None` auto-detects: a terminal gets the stream, a redirect-to-file
    does not, so a supervised daemon writes its log exactly once. Pass False
    explicitly when a TUI is about to take over the terminal.

    Existing handlers are replaced, so this is safe to call after an earlier
    `basicConfig` and produces the same result either way.
    """
    disable_core_dumps()
    ensure_private_dir(agent.DATA_DIR)
    ensure_private_dir(log_dir())
    resolved = (level or os.environ.get("LOG_LEVEL") or "INFO").upper()

    root = logging.getLogger()
    root.setLevel(getattr(logging, resolved, logging.INFO))
    for handler in list(root.handlers):
        root.removeHandler(handler)

    if console is None:
        console = sys.stderr is not None and sys.stderr.isatty()
    # Backstop secret masking on every record (P1-5): call sites that
    # remembered logs.redact are already safe; this covers the rest.
    from claude_on_the_fly.output_sanitize import SanitizingLogFilter

    if console:
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter(_FMT))
        stream.addFilter(SanitizingLogFilter())
        root.addHandler(stream)

    daily = DailyRoleFileHandler(role)
    daily.setFormatter(logging.Formatter(_FMT))
    daily.addFilter(SanitizingLogFilter())
    root.addHandler(daily)

    # After handlers exist, so the tightening warnings land in the log
    # they describe. The whole DATA_DIR subtree, not just logs/: state,
    # panes, workspaces and memory hold the same class of material.
    with contextlib.suppress(Exception):
        tighten_private_tree(agent.DATA_DIR)
    if prune_old:
        prune()


def keep_days() -> int:
    """Retention window in days (`COTF_LOG_KEEP_DAYS`).

    0 disables the age bound; the total-size cap in `prune` still applies.
    """
    raw = settings.get("COTF_LOG_KEEP_DAYS")
    if not raw:
        return DEFAULT_KEEP_DAYS
    try:
        return max(0, int(raw))
    except ValueError:
        return DEFAULT_KEEP_DAYS


def prune(
    *,
    days: int | None = None,
    directory: Path | None = None,
    max_total_bytes: int = MAX_LOG_TOTAL_BYTES,
) -> list[Path]:
    """Delete logs past the retention window or over the total cap.

    Prunes **every** host's old files, not just this one's — the point is to
    bound the directory, and a delete replicates like any other change. Only
    files matching the naming scheme are touched. Errors are ignored: retention
    must never take a daemon down.

    Two bounds (D07): age (`days`; 0 disables the age bound only) and total
    size (`max_total_bytes`, oldest first by day/segment/mtime). The size
    bound applies even with `days=0`: opting out of age pruning is not
    opting into an unbounded directory. `max_total_bytes<=0` disables the
    size bound explicitly.

    One exception: the **newest `.stdout` per (role, host) is never pruned**,
    however old or large. A capture is opened once at spawn and backs the
    daemon's inherited stderr for its whole life, which can outlast the
    window; unlinking it reclaims nothing until the process exits and
    destroys the one thing the file is for (a fatal traceback). The newest
    `.log` segment per (role, host) is likewise spared by the size bound —
    it is the file a live daemon is appending to — while its older segments
    are exactly what a flood leaves behind and go first.
    """
    window = keep_days() if days is None else days
    root = directory or log_dir()
    if not root.is_dir():
        return []
    named = [
        (path, parsed)
        for path in root.iterdir()
        if not path.is_symlink()
        and path.is_file()
        and (parsed := parse_log_name(path)) is not None
    ]
    held = _held_captures(named)
    removed: list[Path] = []
    remaining: list[tuple[Path, tuple[str, str, str]]] = []
    cutoff = (date.today() - timedelta(days=window)).isoformat() if window > 0 else None
    for path, parsed in named:
        if cutoff is not None and parsed[2] < cutoff and path not in held:
            try:
                path.unlink()
            except OSError:
                remaining.append((path, parsed))
                continue
            removed.append(path)
        else:
            remaining.append((path, parsed))
    if max_total_bytes > 0:
        removed.extend(_prune_over_total(remaining, held, max_total_bytes))
    return removed


def _prune_over_total(
    named: list[tuple[Path, tuple[str, str, str]]],
    held: set[Path],
    max_total_bytes: int,
) -> list[Path]:
    """Oldest-first deletion until scheme files fit `max_total_bytes`."""
    sized: list[tuple[str, int, float, Path, int]] = []
    total = 0
    newest_log: dict[tuple[str, str], tuple[str, int, Path]] = {}
    for path, (role, host, day) in named:
        try:
            stat = path.lstat()
        except OSError:
            continue
        segment = log_segment(path)
        sized.append((day, segment, stat.st_mtime, path, stat.st_size))
        total += stat.st_size
        if path.suffix == ".log":
            key = (role, host)
            candidate = (day, segment, path)
            if key not in newest_log or candidate[:2] > newest_log[key][:2]:
                newest_log[key] = candidate
    if total <= max_total_bytes:
        return []
    spared = held | {path for _day, _seg, path in newest_log.values()}
    removed: list[Path] = []
    for _day, _segment, _mtime, path, size in sorted(sized):
        if total <= max_total_bytes:
            break
        if path in spared:
            continue
        try:
            path.unlink()
        except OSError:
            continue
        total -= size
        removed.append(path)
    return removed


def _held_captures(named: list[tuple[Path, tuple[str, str, str]]]) -> set[Path]:
    """The `.stdout` captures a still-running daemon may still own.

    A newer capture for the same (role, host) would mean a newer spawn, so the
    newest is the only one a live daemon can be holding. That needs no liveness
    check, which keeps retention off the heartbeat files.
    """
    newest: dict[tuple[str, str], tuple[str, Path]] = {}
    for path, (role, host, day) in named:
        if path.suffix != ".stdout":
            continue
        key = (role, host)
        if key not in newest or day > newest[key][0]:
            newest[key] = (day, path)
    return {path for _, path in newest.values()}

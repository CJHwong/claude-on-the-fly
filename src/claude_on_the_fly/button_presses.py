"""Tap provenance: a durable record of every counted suggestion-button press.

The Slack frontend appends one JSON line per counted press to the press ledger,
`DATA_DIR/state/slack.button-presses.jsonl`, before the press is dispatched. The
ledger does two jobs:

- It is the durable half of "one press, one message": a press whose
  `(channel, message_ts, block_id)` is already in the ledger is a duplicate, also
  after a restart has emptied the in-memory spent set.
- It is evidence a reader outside this process can check: who pressed which
  button on which message, as Slack's `block_actions` payload told us.

Beside it, the frontend writes a start-up marker naming the process that is
recording (its pid and the OS's own start time for it, read with `ps`), so a reader can tell the
ledger belongs to the bridge that is running now and not to one that was rolled
back. Nothing here reads configuration: the feature has no setting.

Retention: once the file passes `LEDGER_ROTATE_BYTES`, the newest complete lines
that fit in `LEDGER_KEEP_BYTES` (always at least the newest one) are kept in a
fresh file, and the whole old file becomes the one backup `<name>.1`, replacing
any earlier backup. Only the live file is read for duplicates, so a press older
than the kept lines can count again if its menu is still live; a retired menu
has no buttons left to press, so that needs a retire that failed thousands of
presses earlier. Rotation needs hard links: any OSError while removing a stale
temporary backup name or linking the file to it (a filesystem without hard links
is the expected cause) turns rotation off for the rest of the process, and the
file then grows past the limit until a restart.

A press that was refused or only partly handled leaves one structured log line
(`drop_line`), one reason per line, so another tool can find and explain it.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import subprocess
import unicodedata
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

LEDGER_NAME = "slack.button-presses.jsonl"
MARKER_NAME = "slack.button-presses.marker.json"
LEDGER_VERSION = 1
MARKER_VERSION = 1

DROP_REASONS = (
    "duplicate",
    "ledger-write-failed",
    "retire-failed",
    "refused-by-hook",
)

# A press line is about 520 bytes, so the limit is about 16,000 presses and the
# kept half about 8,000; loading a full file at the first press after a restart
# reads and parses all of it once.
LEDGER_ROTATE_BYTES = 8 * 1024 * 1024
LEDGER_KEEP_BYTES = LEDGER_ROTATE_BYTES // 2

Key = tuple[str, str, str]

# Brackets would let one drop-line field end early.
_FIELD_UNSAFE = re.compile(r"[\[\]]")


def _write_all(fd: int, data: bytes) -> None:
    """Write all of `data`, finishing short writes."""
    while data:
        written = os.write(fd, data)
        if written <= 0:
            raise OSError("press ledger: write made no progress")
        data = data[written:]


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class PressLedger:
    """The append-only press ledger at one path.

    Keys are read from the file once, on first use, and then kept in step with
    every append this process makes; a press recorded by a previous process is
    therefore still a duplicate.
    """

    def __init__(
        self,
        path: Path,
        *,
        rotate_bytes: int = LEDGER_ROTATE_BYTES,
        keep_bytes: int = LEDGER_KEEP_BYTES,
    ) -> None:
        self.path = path
        self.rotate_bytes = rotate_bytes
        self.keep_bytes = keep_bytes
        self._keys: set[Key] | None = None
        # True while the last read of the file failed: duplicate protection is
        # then off, and the caller is expected to stop vouching for the ledger.
        self.read_failed = False
        # Set once a hard link to the backup name has failed: retrying would
        # fail the same way on every append past the limit.
        self._rotation_off = False

    @property
    def backup(self) -> Path:
        return self.path.with_name(self.path.name + ".1")

    def _open(self) -> int:
        """Open for read and append, creating it 0600. The caller tightens an
        existing looser file with `os.fchmod`: the mode here applies only on
        create."""
        return os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)

    def ensure(self) -> None:
        """Prove the ledger can be appended to, creating it empty if absent.

        Opened exactly as `append` opens it (read and append; it reads the last
        byte to close a torn tail), never truncated: a ledger that exists but
        cannot be used that way (read-only, write-only, wrong owner) fails
        here, at start, rather than at the first press. A ledger already past
        the size limit is rotated here, so the first press does not load it.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = self._open()
        try:
            os.fchmod(fd, 0o600)
            os.fsync(fd)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        _fsync_dir(self.path.parent)
        if size > self.rotate_bytes:
            self._rotate()

    def _parse(self, raw: bytes) -> set[Key]:
        """Every key in `raw`, skipping (and counting, logged once) lines that
        do not decode as UTF-8 or are not a press."""
        keys: set[Key] = set()
        skipped = 0
        # Lines end at "\n" only. `splitlines()` would also split on U+2028,
        # U+2029 and U+0085, which a line written by another tool may hold raw.
        # Each line is decoded on its own, so one bad byte costs one line.
        for line in raw.split(b"\n"):
            if not line:
                continue
            try:
                row = json.loads(line.decode("utf-8"))
                keys.add((row["channel"], row["message_ts"], row["block_id"]))
            # RecursionError: a long run of "[" nests past the parser's limit.
            except (ValueError, TypeError, KeyError, RecursionError):
                skipped += 1
        if skipped:
            logger.warning(
                "press ledger: skipped %d malformed line(s) in %s", skipped, self.path
            )
        return keys

    def _load(self) -> set[Key] | None:
        """Every key in the file, or None when it cannot be read now."""
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            self.read_failed = False
            return set()
        except OSError as exc:
            # Read as empty, loudly, and not remembered: the next call reads
            # again. A press meanwhile may count twice, which the reader
            # downstream sees as two ledger lines for one key.
            logger.warning("press ledger: cannot read %s: %s", self.path, exc)
            self.read_failed = True
            return None
        self.read_failed = False
        return self._parse(raw)

    def has(self, key: Key) -> bool:
        """Whether `key` was recorded. False also when the file cannot be read;
        `read_failed` then says so."""
        if self._keys is None:
            self._keys = self._load()
        return self._keys is not None and key in self._keys

    def _rotate(self) -> None:
        """Keep the newest lines in a fresh file; the old file becomes `.1`.

        At every instant the live path names a complete ledger: the old file is
        hard-linked to the backup name first, and only then does the trimmed
        copy, already written and fsynced under a temporary name, replace the
        live path. A failure anywhere leaves the live file as it was (logged),
        and the press that triggered it stays recorded.
        """
        if self._rotation_off:
            return
        temporary = self.path.with_name(f".{self.path.name}.tmp")
        backup_temporary = self.path.with_name(f".{self.backup.name}.tmp")
        # The link comes first, so a filesystem without hard links costs one
        # failed call here and never a written and fsynced copy. Any OSError
        # here (removing a stale temporary name, or the link itself) turns
        # rotation off for the rest of this process, and the size bound with it.
        try:
            backup_temporary.unlink(missing_ok=True)
            os.link(self.path, backup_temporary)
        except OSError as exc:
            self._rotation_off = True
            logger.warning(
                "press ledger: cannot rotate %s: cannot hard-link it to the backup "
                "name: %s; rotation is off for this process, so the ledger grows "
                "past its limit until a restart",
                self.path,
                exc,
            )
            return
        try:
            raw = self.path.read_bytes()
            # Complete lines only: a torn tail stays in the backup.
            lines = raw.split(b"\n")[:-1]
            kept: list[bytes] = []
            total = 0
            for line in reversed(lines):
                if kept and total + len(line) + 1 > self.keep_bytes:
                    break
                kept.append(line)
                total += len(line) + 1
            data = b"".join(line + b"\n" for line in reversed(kept))
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                os.fchmod(fd, 0o600)
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            # If the last replace below fails, the backup is a second name for
            # the live file and grows with it until the next rotation; nothing
            # is lost either way.
            os.replace(backup_temporary, self.backup)
            # When `.1` already is a name of the live file (that same failure,
            # or a crash between the two replaces), POSIX makes the replace a
            # no-op and the temporary name would stay as a hidden full copy.
            backup_temporary.unlink(missing_ok=True)
            os.replace(temporary, self.path)
        except OSError as exc:
            logger.warning("press ledger: cannot rotate %s: %s", self.path, exc)
            for leftover in (temporary, backup_temporary):
                with contextlib.suppress(OSError):
                    leftover.unlink(missing_ok=True)
            return
        # Both renames have landed, so the rotation is done whatever happens
        # here: a failed directory fsync only means a power loss could undo it.
        try:
            _fsync_dir(self.path.parent)
        except OSError as exc:
            logger.warning(
                "press ledger: rotated %s, but the directory fsync failed: %s",
                self.path,
                exc,
            )
        logger.info(
            "press ledger: rotated %s at %d bytes, kept %d line(s)",
            self.path,
            len(raw),
            len(kept),
        )
        # This process now sees what a restart would see, read from the file it
        # just wrote.
        self._keys = self._parse(data)
        self.read_failed = False

    def append(self, record: dict) -> None:
        """Append one press as one JSON line and fsync it.

        Raises ValueError for a record without `action_ts` (a reader orders a
        press after the message it answers by that field) and OSError when the
        write fails; in both cases no key is recorded.
        """
        if not record.get("action_ts"):
            raise ValueError("press has no action_ts")
        # ASCII only, so no character in a label can end a line for any reader.
        data = (json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n").encode()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = self._open()
        try:
            os.fchmod(fd, 0o600)
            size = os.fstat(fd).st_size
            # A torn tail from an earlier failed write would otherwise glue this
            # line onto it, and both would be skipped on load.
            if size and os.pread(fd, 1, size - 1) != b"\n":
                data = b"\n" + data
            _write_all(fd, data)
            # Unlike event_dedupe.py, which skips fsync because every event is on
            # the hot path and a lost tail only re-runs a message, this fsyncs
            # every append: presses are rare human taps, and each line is
            # evidence a reader outside this process relies on.
            os.fsync(fd)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
        if self._keys is None:
            self._keys = self._load()
        if self._keys is not None:
            self._keys.add(
                (record["channel"], record["message_ts"], record["block_id"])
            )
        if size > self.rotate_bytes:
            self._rotate()


_ISO_SECONDS = "%Y-%m-%dT%H:%M:%SZ"


class StartTimeError(OSError):
    """`ps` could not give this process's start time, so no marker is written."""


def process_started_at(pid: int) -> str:
    """The OS's start time for `pid`, UTC, to the second, as `ps` reports it.

    Depends on the `ps` binary on PATH. Read with `ps -o lstart=` under
    `TZ=UTC0` and `LC_ALL=C`, so a reader that asks `ps` the same way gets the
    same string for the same process. Raises StartTimeError (an OSError) when it cannot be read or
    parsed (no `ps` included); the caller then writes no marker, while presses
    are still recorded in the ledger.
    """
    env = {**os.environ, "TZ": "UTC0", "LC_ALL": "C"}
    try:
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
            env=env,
        ).stdout.strip()
        started = datetime.strptime(out, "%a %b %d %H:%M:%S %Y")
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise StartTimeError(f"cannot read the start time of pid {pid}: {exc}") from exc
    return started.strftime(_ISO_SECONDS)


def write_marker(path: Path, *, ledger_name: str) -> None:
    """Write the start-up marker for this process, replacing any older one whole.

    `process_started_at` is the OS's start time for this pid (see
    `process_started_at`), so a reader compares it with what the OS reports for
    the pid now: a pid reused by another process, or a bridge restarted since,
    does not match. Raises OSError, and writes nothing, when the start time
    cannot be read.
    """
    pid = os.getpid()
    marker = {
        "v": MARKER_VERSION,
        "pid": pid,
        "process_started_at": process_started_at(pid),
        "written_at": datetime.now(UTC).strftime(_ISO_SECONDS),
        "ledger": ledger_name,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        json.dump(marker, handle, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
    _fsync_dir(path.parent)


def _field(value: str) -> str:
    """One drop-line field: no bracket, and no control, format or separator
    character (U+2028 and its kin included) that a reader could split on."""
    if not value:
        return "-"
    cleaned = "".join(
        "_" if unicodedata.category(ch)[0] in "CZ" and ch != " " else ch for ch in value
    )
    return _FIELD_UNSAFE.sub("_", cleaned)


def withdraw_marker(path: Path) -> None:
    """Remove the start-up marker, so readers stop trusting this ledger."""
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.error("press ledger: cannot remove marker %s: %s", path, exc)


def drop_line(
    reason: str,
    *,
    channel: str,
    message_ts: str,
    block_id: str,
    action_ts: str,
    user: str,
) -> str:
    """The one log line a press that was refused or only partly handled
    leaves, one reason each."""
    if reason not in DROP_REASONS:
        raise ValueError(f"unknown drop reason: {reason}")
    return (
        f"(button {reason}) [channel: {_field(channel)}] "
        f"[menu-ts: {_field(message_ts)}] [block-id: {_field(block_id)}] "
        f"[action-ts: {_field(action_ts)}] [user: {_field(user)}]"
    )

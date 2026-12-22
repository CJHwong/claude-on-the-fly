"""Per-key memory of what a producer has already tried.

A polling producer re-derives the same work on every fire, and the queue only
knows what is outstanding *right now*. Two questions therefore have no answer in
the queue:

- "this key failed, how long should I wait before trying again?" Without an
  answer, a key whose runs fail keeps being re-enqueued at the poll interval, so
  a revoked credential or a rate limit turns into a tight retry loop.
- "this key has run three times and nothing about it changed, is it stuck?"
  Without an answer, an item the agent cannot advance is worked forever, because
  the query that produced it keeps producing it.

So each key gets one small file recording its fingerprint, how many fires it has
had since that fingerprint last moved, and its failure streak.

The fingerprint is a hash of the item the producer emitted. That is a deliberate
generalization of the timestamp comparison this replaces: it needs no `updated`
field from the source and works for any producer, at the cost of putting the
burden on the emitted object. **A producer must emit a field that moves when the
work moves** — the agent commenting on a ticket has to change what the poller
emits for that ticket, or the fingerprint will not notice progress and the key
parks after `max_fires`.

Layout, one file per key, mirroring the queue's root:

    <root>/keys/<entry>__<item>.json

Writes are tmp-then-`os.replace`, so a reader never sees half a record and a
crash mid-write leaves the previous one intact.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import logging
import os
import tempfile
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from claude_on_the_fly.jobs.keys import safe_segment, split_key

logger = logging.getLogger(__name__)

# First retry waits this long, then doubles. Same shape and base as the daemon
# this replaces, so a failing key backs off on a familiar curve.
BASE_BACKOFF_S = 10.0
DEFAULT_MAX_BACKOFF_S = 300.0
# Fires against an unchanged fingerprint before a key is parked. Matches the
# `max_no_progress_turns` default it stands in for.
DEFAULT_MAX_FIRES = 3
# Total-fire ceiling inside one window, fingerprint changes included (D12).
# The per-fingerprint counter resets whenever the item moves, so a producer
# emitting a volatile field (a timestamp, a view count) renewed the key
# forever: every poll was "progress". This second counter is NOT reset by a
# fingerprint change; it only rolls over when its window expires, so a
# legitimately long-lived key keeps working at a bounded rate instead of
# parking permanently.
DEFAULT_MAX_TOTAL_FIRES = 50
DEFAULT_TOTAL_WINDOW_S = 24 * 60 * 60.0
# Retention for the key files themselves (D12): a producer minting distinct
# keys forever otherwise grows `keys/` without bound. Pruned at store
# construction (daemon startup) and by explicit `prune()` calls.
KEY_STATE_KEEP_S = 90 * 24 * 60 * 60.0
KEY_STATE_MAX_FILES = 10_000


def _clamped_count(value: Any) -> int:
    """A non-negative counter from disk; junk or negative reads as 0.

    A negative `fires_since_change` would need that many extra fires to
    reach the parking cap, and a huge one is not a count a producer made.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return min(max(0, value), 1_000_000)


def _clamped_time(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return 0.0
    number = float(value)
    return number if number == number and abs(number) != float("inf") else 0.0


@dataclass
class KeyState:
    """What one key has done so far. Absent file means a fresh key."""

    fingerprint: str = ""
    fires_since_change: int = 0
    failures: int = 0
    last_failed_at: float = 0.0
    extras: dict[str, Any] = field(default_factory=dict)
    # Total fires in the current window (D12). Deliberately separate from
    # `fires_since_change`: a fingerprint change does not reset these.
    total_fires: int = 0
    window_started_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "fires_since_change": self.fires_since_change,
            "failures": self.failures,
            "last_failed_at": self.last_failed_at,
            "extras": self.extras,
            "total_fires": self.total_fires,
            "window_started_at": self.window_started_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> KeyState:
        return cls(
            fingerprint=str(raw.get("fingerprint") or ""),
            fires_since_change=_clamped_count(raw.get("fires_since_change")),
            failures=_clamped_count(raw.get("failures")),
            last_failed_at=_clamped_time(raw.get("last_failed_at")),
            extras=dict(raw.get("extras") or {}),
            total_fires=_clamped_count(raw.get("total_fires")),
            window_started_at=_clamped_time(raw.get("window_started_at")),
        )


def fingerprint(item: dict[str, Any]) -> str:
    """A stable hash of the item a producer emitted.

    `sort_keys` so a producer that reorders its JSON does not read as progress,
    and `default=str` so an unexpected non-JSON value degrades to something
    hashable instead of raising in the middle of a fire.
    """
    encoded = json.dumps(item, sort_keys=True, default=str).encode()
    return hashlib.blake2b(encoded, digest_size=16).hexdigest()


def backoff_s(failures: int, max_backoff_s: float = DEFAULT_MAX_BACKOFF_S) -> float:
    """Seconds to wait after `failures` consecutive failures, capped."""
    if failures <= 0:
        return 0.0
    return min(BASE_BACKOFF_S * (2 ** (failures - 1)), max_backoff_s)


class KeyStateStore:
    """Reads and writes the per-key files under `root`."""

    def __init__(self, root: Path) -> None:
        self._dir = root / "keys"
        # Startup retention (D12): both construction sites are daemon
        # startups, so this is the sweep cadence. Best-effort — a prune
        # failure must not stop the producer from firing.
        try:
            self.prune()
        except OSError as exc:
            logger.warning("jobs: key-state prune failed: %s", exc)

    def prune(
        self,
        *,
        max_age_s: float = KEY_STATE_KEEP_S,
        max_files: int = KEY_STATE_MAX_FILES,
        now: float | None = None,
    ) -> list[Path]:
        """Delete key files past the age window, then oldest over the cap.

        Age is by file mtime, which every fire/outcome refreshes, so an
        active key is never pruned. Returns what went.
        """
        if not self._dir.is_dir():
            return []
        clock = time.time() if now is None else now
        # Identity (device, inode, mtime) is pinned at scan time and
        # re-verified before each unlink: a key file refreshed (or
        # replaced) between the scan and the prune is a live key,
        # not the stale one the scan judged. lstat, so a planted
        # symlink's age is the link's, not its target's.
        entries: list[tuple[float, Path, tuple[int, int, int]]] = []
        for path in self._dir.glob("*.json"):
            try:
                info = path.lstat()
            except OSError:
                continue
            entries.append(
                (info.st_mtime, path, (info.st_dev, info.st_ino, info.st_mtime_ns))
            )
        entries.sort(key=lambda item: item[0])
        removed: list[Path] = []
        survivors: list[tuple[float, Path, tuple[int, int, int]]] = []

        def unlink_if_same(path: Path, identity: tuple[int, int, int]) -> bool:
            try:
                info = path.lstat()
            except OSError:
                return False
            if (info.st_dev, info.st_ino, info.st_mtime_ns) != identity:
                return False
            try:
                path.unlink()
            except OSError:
                return False
            return True

        for mtime, path, identity in entries:
            if (
                max_age_s > 0
                and clock - mtime > max_age_s
                and unlink_if_same(path, identity)
            ):
                removed.append(path)
                continue
            survivors.append((mtime, path, identity))
        if max_files > 0:
            for _mtime, path, identity in survivors[
                : max(0, len(survivors) - max_files)
            ]:
                if unlink_if_same(path, identity):
                    removed.append(path)
        return removed

    @property
    def dir(self) -> Path:
        return self._dir

    def _path(self, key: str) -> Path:
        entry, item = split_key(key)
        return self._dir / f"{safe_segment(entry)}__{safe_segment(item)}.json"

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Exclusive flock over one key-state read-modify-write.

        record_fire/record_outcome/update are load-modify-save
        sequences run by the cron daemon, the jobs worker, and any
        second daemon; unlocked, concurrent fires lose increments
        (the parking/backoff counters the store exists for) and a
        should_skip -> record_fire pair lets two processes both
        admit the same key. One lock for the store: the critical
        sections are single small files.
        """
        self._dir.mkdir(parents=True, exist_ok=True)
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._dir / ".lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def load(self, key: str) -> KeyState:
        """This key's record, or a fresh one when it is missing or unreadable.

        A corrupt record reads as fresh rather than raising: the cost is one
        unnecessary run, and the alternative is a producer that cannot fire at all
        until somebody deletes a file by hand.
        """
        return self._load_unlocked(key)

    def _load_unlocked(self, key: str) -> KeyState:
        path = self._path(key)
        try:
            flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
            fd = os.open(path, flags)
            try:
                chunks = []
                while chunk := os.read(fd, 1024 * 1024):
                    chunks.append(chunk)
                raw = b"".join(chunks).decode("utf-8")
            finally:
                os.close(fd)
            return KeyState.from_dict(json.loads(raw))
        except FileNotFoundError:
            return KeyState()
        except (OSError, ValueError, TypeError) as exc:
            logger.warning(
                "jobs: key state for %s unreadable (%s); treating as fresh", key, exc
            )
            return KeyState()

    def save(self, key: str, state: KeyState) -> None:
        with self._locked():
            self._save_unlocked(key, state)

    def _save_unlocked(self, key: str, state: KeyState) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        # Unique mkstemp staging (O_EXCL): the predictable
        # "<key>.json.tmp" name let a planted symlink redirect the
        # write, and two writers shared one staging file.
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=self._dir
        )
        tmp = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(json.dumps(state.to_dict(), indent=2, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def update(self, key: str, mutate: Callable[[KeyState], None]) -> KeyState:
        """Load, mutate, and save one key under the store lock.

        For callers that used to load-modify-save by hand (cron's
        schedule record): the sequence is atomic against record_fire
        and record_outcome in other processes. `mutate` must not
        call back into the store.
        """
        with self._locked():
            state = self._load_unlocked(key)
            mutate(state)
            self._save_unlocked(key, state)
            return state

    def should_skip(
        self,
        key: str,
        item_fingerprint: str,
        *,
        max_fires: int = DEFAULT_MAX_FIRES,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        max_total_fires: int = DEFAULT_MAX_TOTAL_FIRES,
        total_window_s: float = DEFAULT_TOTAL_WINDOW_S,
        now: float | None = None,
    ) -> str | None:
        """Why this key should not be enqueued now, or None to go ahead.

        Returns a reason string rather than a bool so the caller can log *which*
        gate held the key back: a silent skip is indistinguishable from a producer
        that found nothing, which is the hardest kind of "why did this never run"
        to answer.
        """
        return self._should_skip_unlocked(
            key,
            item_fingerprint,
            max_fires=max_fires,
            max_backoff_s=max_backoff_s,
            max_total_fires=max_total_fires,
            total_window_s=total_window_s,
            now=now,
        )

    def _should_skip_unlocked(
        self,
        key: str,
        item_fingerprint: str,
        *,
        max_fires: int = DEFAULT_MAX_FIRES,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        max_total_fires: int = DEFAULT_MAX_TOTAL_FIRES,
        total_window_s: float = DEFAULT_TOTAL_WINDOW_S,
        now: float | None = None,
    ) -> str | None:
        state = self._load_unlocked(key)
        moved = state.fingerprint != item_fingerprint
        clock = time.time() if now is None else now

        # Total-fire ceiling first, and regardless of `moved` (D12): a
        # fingerprint that changes every poll must not renew the key past
        # the window budget. It resumes when the window rolls over.
        if (
            max_total_fires > 0
            and total_window_s > 0
            and state.window_started_at > 0
            and clock - state.window_started_at < total_window_s
            and state.total_fires >= max_total_fires
        ):
            return (
                f"parked after {state.total_fires} total fire(s) in "
                f"{total_window_s:.0f}s (fingerprint changes included); "
                "will resume when the window rolls over"
            )

        if state.failures > 0 and not moved:
            wait = backoff_s(state.failures, max_backoff_s)
            elapsed = clock - state.last_failed_at
            if elapsed < wait:
                return (
                    f"backing off after {state.failures} failure(s): "
                    f"{wait - elapsed:.0f}s left"
                )

        if not moved and max_fires > 0 and state.fires_since_change >= max_fires:
            return (
                f"parked after {state.fires_since_change} fire(s) with no change; "
                "will resume when the item changes"
            )
        return None

    def record_fire(
        self,
        key: str,
        item_fingerprint: str,
        *,
        now: float | None = None,
        total_window_s: float = DEFAULT_TOTAL_WINDOW_S,
    ) -> KeyState:
        """Note that this key was just enqueued.

        A changed fingerprint resets the no-progress count and the failure
        streak: the work moved, so neither describes it any more. That reset
        is what unparks a key without anyone intervening. It does NOT reset
        the total-fire window counter (D12) — that is the whole point of
        having two counters — which only rolls over when its window expires.
        """
        with self._locked():
            return self._record_fire_unlocked(
                key, item_fingerprint, now=now, total_window_s=total_window_s
            )

    def _record_fire_unlocked(
        self,
        key: str,
        item_fingerprint: str,
        *,
        now: float | None = None,
        total_window_s: float = DEFAULT_TOTAL_WINDOW_S,
    ) -> KeyState:
        state = self._load_unlocked(key)
        if state.fingerprint != item_fingerprint:
            state.fingerprint = item_fingerprint
            state.fires_since_change = 0
            state.failures = 0
            state.last_failed_at = 0.0
        state.fires_since_change += 1
        clock = time.time() if now is None else now
        if (
            state.window_started_at <= 0
            or total_window_s <= 0
            or clock - state.window_started_at >= total_window_s
        ):
            state.window_started_at = clock
            state.total_fires = 0
        state.total_fires += 1
        self._save_unlocked(key, state)
        return state

    def try_record_fire(
        self,
        key: str,
        item_fingerprint: str,
        *,
        max_fires: int = DEFAULT_MAX_FIRES,
        max_backoff_s: float = DEFAULT_MAX_BACKOFF_S,
        max_total_fires: int = DEFAULT_MAX_TOTAL_FIRES,
        total_window_s: float = DEFAULT_TOTAL_WINDOW_S,
        now: float | None = None,
    ) -> str | None:
        """Atomically claim one fire: skip-reason, or None if recorded.

        should_skip and record_fire as one locked step. Split, two
        daemons could both pass the skip check against the same
        counters and both enqueue -- the parking cap and the
        one-shot guard both read state the other was about to move.
        The caller enqueues only on None; a fire recorded here whose
        enqueue then fails still counts, which is the fail-closed
        direction for a cap.
        """
        with self._locked():
            reason = self._should_skip_unlocked(
                key,
                item_fingerprint,
                max_fires=max_fires,
                max_backoff_s=max_backoff_s,
                max_total_fires=max_total_fires,
                total_window_s=total_window_s,
                now=now,
            )
            if reason is not None:
                return reason
            self._record_fire_unlocked(
                key, item_fingerprint, now=now, total_window_s=total_window_s
            )
            return None

    def record_outcome(
        self, key: str, *, ok: bool, now: float | None = None
    ) -> KeyState:
        """Fold a finished run's success or failure into the key's record."""
        with self._locked():
            state = self._load_unlocked(key)
            if ok:
                state.failures = 0
                state.last_failed_at = 0.0
            else:
                state.failures += 1
                state.last_failed_at = time.time() if now is None else now
            self._save_unlocked(key, state)
            return state


class KeyStateOutcomeRecorder:
    """`OutcomeRecorder` over a `KeyStateStore`.

    Separate from the store so the store keeps its plain string-keyed API and the
    worker-facing shape lives in one small adapter. This is what closes the loop
    the producer cannot close alone: the producer records *attempts* at enqueue
    time, and this records *outcomes* when the worker finishes, which is the half
    the backoff in `should_skip` reads.
    """

    def __init__(self, store: KeyStateStore) -> None:
        self._store = store

    def record(self, job: Any, result: Any) -> None:
        """Fold this job's outcome into its key. Unkeyed jobs have no producer.

        Never raises, per the port: this runs after the result is durable but
        before it is delivered, so a failure here must not cost the reply.
        """
        key = getattr(job, "key", None)
        if not key:
            return
        try:
            self._store.record_outcome(key, ok=bool(result.ok))
        except OSError as exc:
            logger.warning("jobs: could not record outcome for %s: %s", key, exc)

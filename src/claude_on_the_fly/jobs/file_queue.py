"""Default `JobQueue` — a maildir-style file inbox under one directory.

Layout (all under `root`):

    tmp/     staging for a partial write before it is atomically published
    new/     unclaimed jobs, FIFO by time-sortable id
    cur/     in-flight (claimed, not yet completed)
    done/    completed — the job file plus its `<id>.result.json`, kept for audit
    failed/  poison (unparseable / id-mismatch) — quarantined, never re-looped

The claim is a POSIX `rename(2)` from `new/` to `cur/`: atomic within one
filesystem, so two workers racing for the same file resolve to exactly one
winner (the loser's rename raises `FileNotFoundError` and is skipped) with no
lock files. A crashed worker leaves its job in `cur/`; `recover_stale` moves it
back to `new/` on the next start — at-least-once execution, so jobs must be safe
to re-run.

Single-filesystem assumption: `root` and its subdirs must live on one
filesystem for the rename to stay atomic. The directory tree is created
lazily on first use, so merely constructing the queue (e.g. inside a Slack
frontend's `__init__`) has no filesystem side effect.

Filenames in `new/` and `cur/` are `<id>.json` for an unkeyed job and
`<id>__<entry>__<item>.json` for a keyed one (`keys.queue_filename`). The key is
in the *name* so that `count_unfinished` can answer a producer's dedup and
concurrency questions with two globs and zero file reads — it is asked on every
poll, and reading every queued job to answer it would put the cost of the whole
queue on every fire.

The id is unchanged either way, and stays the first component, so `sorted()`
remains oldest-first and `_enqueued_at` still reads the enqueue time straight out
of the name. Anything wanting the id from a filename goes through
`keys.job_id_from_filename`; `Path.stem` is the id *plus* its key on a keyed file.

`done/` deliberately does not follow the scheme: `complete()` archives to a bare
`<id>.json` so `undelivered()` can pair a job with its `<id>.result.json` by id
alone. Keys matter while work is outstanding, which by then it is not.

A queue file is an authorization credential — whoever can write `new/` could
otherwise inject an unattended agent job — so every payload is HMAC-SHA256
signed at enqueue (and re-signed whenever the queue itself rewrites it: the
attempt stamp at claim, the backoff stamp at requeue) with a key file that
lives *outside* the maildir, next to it (`<DATA_DIR>/.jobs-queue.key`, mode
0600, created on first enqueue; `JOBS_QUEUE_KEY_FILE` overrides the path).
Claim, recovery, and requeue verify the signature before trusting any field;
an invalid signature — a forged or tampered file — is quarantined to
`failed/` and never run. A missing signature is a legacy file from before
signing existed: `COTF_JOBS_REQUIRE_SIGNED` (jobs.require_signed, default
true) decides its fate. Required (the default) quarantines it like a
forgery, because the two are indistinguishable; set false for a one-time
migration and unsigned legacy files run (with a warning, and they are
re-signed at the attempt stamp), while a file that carries a signature
that does not verify is quarantined either way.

The signature also binds a file to its name and its lifecycle. The
payload's id+key must reproduce the filename (`keys.queue_filename`), so
copying a signed file under a different key suffix — to defeat producer
dedup or resurrect it under another entry — is quarantined, not run.
`complete()` archives the job with a signed `consumed` marker, so fishing
the archived file back into `new/` replays nothing: claim refuses a
consumed payload however valid its signature. The result file is signed
too (result + origin + job id), and redelivery verifies it, so a forged
`done/*.result.json` cannot make the worker post attacker text to an
origin. Staging writes use random `mkstemp` names (O_EXCL) with fsync of
file and directory, so a planted symlink at a predictable staging path
cannot redirect a queue write, and a published job survives power loss.
Quarantining a file records a dead letter (drained by the worker to
notify and alert), so poison ends loudly, not silently in `failed/`.

Attempts are stamped into the signed payload at claim time, so a poison job
that crashes the worker (or the agent) on every run is bounded across
restarts: once a job has been claimed `JOBS_MAX_ATTEMPTS` times (default 3)
without completing, the next claim/recovery/requeue moves it to `failed/`
as a dead letter instead of running it again, and the worker drains the
dead-letter record to notify and alert the origin.
"""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import logging
import math
import os
import secrets
import stat
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from claude_on_the_fly import sandbox_ops, sandbox_routes, settings
from claude_on_the_fly.jobs.core import (
    Delivery,
    Job,
    QueueRow,
    Result,
    valid_success_marker,
)
from claude_on_the_fly.jobs.keys import (
    filename_glob,
    is_safe_path_segment,
    job_id_from_filename,
    queue_filename,
)

logger = logging.getLogger(__name__)

# Cap on how many queued jobs an observer parses per read. A deep queue must not
# turn a 1Hz dashboard tick into hundreds of file reads.
DEFAULT_ROW_LIMIT = 20
# How long a completed job's record and reply stay in `done/`. Shorter than the
# log and workspace windows (30 days) on purpose: this is one JSON record per
# finished job, scanned in full on every completion, so the cost of widening it
# is paid by the hot path rather than by the disk.
DONE_RETENTION_S = 7 * 24 * 60 * 60
# Total-count caps beside the age windows (D12). Age alone does not bound a
# burst: a producer completing (or poisoning) a job a second fills `done/`
# or `failed/` with a week of files before the first one ages out, and
# every observer scan pays for all of them. Oldest goes first.
DONE_MAX_FILES = 5_000
# `failed/` had no retention at all: quarantined poison accumulated
# forever. 30 days matches the log/workspace windows; the count cap is
# the burst bound.
FAILED_RETENTION_S = 30 * 24 * 60 * 60
FAILED_MAX_FILES = 1_000
# How long an undelivered result stays worth re-posting. A permanently
# undeliverable one — archived channel, revoked token — must not be retried on
# every start until the archive prunes it, and a day-old reply is stale anyway.
DELIVERY_RETRY_WINDOW_S = 24 * 60 * 60
# Longest prompt an observer keeps in memory. The dashboard renders a short
# preview, so retaining a multi-megabyte prompt for the life of the process buys
# nothing; the cap is far above any prompt a preview could show.
PROMPT_PREVIEW_LIMIT = 500
# Total executions one job gets before it is dead-lettered. Counts claims,
# so it bounds crash-and-recover loops as well as runner-exception retries.
DEFAULT_MAX_ATTEMPTS = 3
# Delay before a job whose runner raised becomes claimable again, so a
# deterministically crashing job retries over minutes, not in a hot loop.
DEFAULT_RETRY_BACKOFF_S = 30.0
# Signature field and scheme tag inside the payload. Versioned so a future
# scheme can be told apart from this one instead of failing as "forged".
_SIG_FIELD = "sig"
_SIG_PREFIX = "v1:"
# Set (and signed) by complete() on the archived payload. A consumed
# payload is a record, never work again: claim refuses it even though
# its signature verifies, which is what stops done/ -> new/ replay.
_CONSUMED_FIELD = "consumed"
# Cap on queued dead-letter records. Quarantine records one per poison
# file; an attacker who can write new/ could otherwise grow this list
# (and the alert traffic it becomes) without bound.
_MAX_DEAD_LETTERS = 100
# How long to wait for a racing key creator to finish writing the key
# file before treating a short/absent read as real.
_KEY_WAIT_S = 5.0
# Shortest key file accepted. Generated keys are 32 raw bytes; anything much
# shorter is a truncated or hand-made file and must not silently weaken the
# signature to guessable.
_MIN_KEY_BYTES = 16
_KEY_BYTES = 32


def _setting_int(name: str, default: int) -> int:
    raw = settings.get(name, str(default)).strip()
    try:
        return int(raw)
    except ValueError:
        logger.warning("jobs: %s=%r is not an integer, using %d", name, raw, default)
        return default


def _setting_float(name: str, default: float) -> float:
    raw = settings.get(name, str(default)).strip()
    try:
        return float(raw)
    except ValueError:
        logger.warning("jobs: %s=%r is not a number, using %s", name, raw, default)
        return default


def _fsync_dir(directory: Path) -> None:
    """fsync a directory so a rename into it survives power loss.

    Best-effort: some filesystems refuse directory fsync, and failing
    the operation after the rename already landed would be worse than
    the durability gap, so a refusal is logged, not raised.
    """
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError as exc:
        logger.debug("jobs: could not open %s to fsync: %s", directory, exc)
        return
    try:
        os.fsync(fd)
    except OSError as exc:
        logger.debug("jobs: could not fsync directory %s: %s", directory, exc)
    finally:
        os.close(fd)


def _is_symlink(path: Path) -> bool:
    """`_is_symlink(path)` that answers False instead of raising.

    A stat failure mid-scan (file vanishing under the worker) must
    degrade to the caller's ordinary not-found handling, not crash
    the claim loop.
    """
    try:
        return path.is_symlink()
    except OSError:
        return False


def _stage_and_replace(staging_dir: Path, dest: Path, data: bytes) -> None:
    """Write `data` to `dest` atomically and durably.

    The staging file is a random `mkstemp` name created O_EXCL at
    0600 in `staging_dir` -- never a predictable path, so a symlink
    planted where a staging file was expected cannot redirect the
    write onto an arbitrary file. The file is fsynced before the
    rename and the destination directory after it, so a published
    job/result survives power loss, not just process death.
    """
    fd, tmp_name = tempfile.mkstemp(prefix=".stage-", suffix=".tmp", dir=staging_dir)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    _fsync_dir(dest.parent)
    if staging_dir != dest.parent:
        _fsync_dir(staging_dir)


def _utcnow_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _optional(value: object, *types: type) -> bool:
    """Whether `value` is None or one of `types`. `bool` never counts as a
    number, so a `timeout` of `true` is poison rather than a one-second limit."""
    if value is None:
        return True
    if isinstance(value, bool) and bool not in types:
        return False
    return isinstance(value, types)


# Longest job timeout a payload may carry. Cron caps its entries at a day;
# a week leaves room for a hand-enqueued long job while refusing the
# `timeout: 1e308` / negative / NaN shapes that would park a worker or
# compare as already-expired depending on the runner's arithmetic.
MAX_JOB_TIMEOUT_S = 7 * 86400
MAX_MIN_TOOL_CALLS = 100_000


def _reject_constant(name: str) -> object:
    raise ValueError(f"invalid JSON constant {name}")


def _loads(text: str) -> object:
    """Strict JSON: NaN/Infinity refused, deep nesting is a ValueError.

    A queue file is attacker-shaped until its signature verifies, and a
    5000-deep nest makes the decoder raise RecursionError -- which none of
    the claim/count/load paths caught, so one poison file crashed the
    worker loop instead of being quarantined. Normalising here means
    every parse point in this module inherits the refusal.
    """
    try:
        return json.loads(text, parse_constant=_reject_constant)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc


def _valid_key_text(value: object) -> bool:
    """A job/session key: bounded, no controls, no reserved @segment."""
    if value is None:
        return True
    if not isinstance(value, str) or not value.strip() or len(value) > 512:
        return False
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return False
    return all(segment != "@schedule" for segment in value.split("/"))


def _job_field_problem(job: Job) -> str | None:
    """Why `job`'s fields are poison, or None. Shared by enqueue and load.

    Strict types, no coercion: `timeout: false`, `min_tool_calls: -1`,
    `attempts: "3"`, `platform: ""` (which used to read as the default),
    and a non-finite or absurd timeout are all refused rather than
    reinterpreted, because each reinterpretation is a different job than
    the producer signed.
    """
    if not is_safe_path_segment(job.id):
        return f"job id {job.id!r} is not a safe path component"
    if not isinstance(job.prompt, str):
        return "job prompt is not a string"
    if not isinstance(job.origin, dict):
        return "job origin is not a mapping"
    if not is_safe_path_segment(job.platform):
        return f"job platform {job.platform!r} is not a safe path component"
    if not _valid_key_text(job.key):
        return f"job key {job.key!r} is not usable"
    if not _valid_key_text(job.session_key):
        return f"job session_key {job.session_key!r} is not usable"
    if job.timeout is not None and (
        isinstance(job.timeout, bool)
        or not isinstance(job.timeout, int | float)
        or not math.isfinite(float(job.timeout))
        or not 0 < float(job.timeout) <= MAX_JOB_TIMEOUT_S
    ):
        return (
            f"job timeout {job.timeout!r} must be finite, positive, "
            f"and at most {MAX_JOB_TIMEOUT_S}s"
        )
    if job.profile is not None and (
        not isinstance(job.profile, str)
        or not job.profile.strip()
        or len(job.profile) > 128
        or any(ord(ch) < 32 for ch in job.profile)
    ):
        return f"job profile {job.profile!r} is not usable"
    if (
        not isinstance(job.min_tool_calls, int)
        or isinstance(job.min_tool_calls, bool)
        or not 0 <= job.min_tool_calls <= MAX_MIN_TOOL_CALLS
    ):
        return (
            f"job min_tool_calls {job.min_tool_calls!r} must be 0..{MAX_MIN_TOOL_CALLS}"
        )
    if (
        not isinstance(job.attempts, int)
        or isinstance(job.attempts, bool)
        or not 0 <= job.attempts <= 10_000
    ):
        return f"job attempts {job.attempts!r} is not a count"
    if job.success_marker is not None and not valid_success_marker(job.success_marker):
        return "job success_marker is not a non-blank single-line string"
    if job.available_at is not None and (
        not isinstance(job.available_at, datetime)
        or job.available_at.tzinfo is not None
    ):
        return "job available_at must be a naive datetime or None"
    return None


def _parse_available_at(value: object) -> datetime | None:
    """The payload's `available_at` as a naive local datetime, or None.

    Raises ValueError when the value is present but wrong — a type mismatch or
    an unparseable / timezone-carrying string — so `_load` can quarantine the
    file as poison. A naive comparison would silently compare an aware datetime
    against the local clock and raise TypeError mid-claim, which is worse than
    refusing the file up front.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"available_at must be a string, got {value!r}")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is not None:
        raise ValueError(f"available_at {value!r} carries a timezone offset")
    return parsed


def _due(data: object) -> bool:
    """Whether a queued job's `available_at` has passed. Unreadable or
    unparseable payloads read as due, so `_load` quarantines them rather than
    a bad timestamp silently parking the work in `new/` forever."""
    if not isinstance(data, dict):
        return True
    # Policy I/O failures must never be treated as a due item.
    if sandbox_ops.held(data):
        return False
    available_at = data.get("available_at")
    if available_at is None:
        return True
    try:
        return datetime.fromisoformat(str(available_at)) <= datetime.now()
    except (ValueError, TypeError):
        return True


class FileInboxQueue:
    """File-backed `JobQueue`. Pass the directory that holds the maildir tree.

    `key_path` overrides where the signing key lives (default:
    `JOBS_QUEUE_KEY_FILE`, else `.jobs-queue.key` beside `root` — for the
    standard layout that is directly under DATA_DIR, outside the maildir a
    sandboxed agent might be able to write). `max_attempts` /
    `retry_backoff_s` / `require_signed` override the `JOBS_MAX_ATTEMPTS` /
    `JOBS_RETRY_BACKOFF_S` / `COTF_JOBS_REQUIRE_SIGNED` settings; they are
    constructor parameters mainly so tests do not have to go through
    process-wide settings. `require_signed=None` reads the setting on
    every operation, so flipping it for a migration takes effect without
    a restart.
    """

    def __init__(
        self,
        root: Path,
        *,
        key_path: Path | None = None,
        max_attempts: int | None = None,
        retry_backoff_s: float | None = None,
        require_signed: bool | None = None,
    ) -> None:
        self._root = root
        self._tmp = root / "tmp"
        self._new = root / "new"
        self._cur = root / "cur"
        self._done = root / "done"
        self._failed = root / "failed"
        if key_path is None:
            configured = settings.get("JOBS_QUEUE_KEY_FILE").strip()
            key_path = (
                Path(configured).expanduser()
                if configured
                else root.parent / ".jobs-queue.key"
            )
        self._key_path = key_path
        self._key_cache: bytes | None = None
        attempts = (
            max_attempts
            if max_attempts is not None
            else _setting_int("JOBS_MAX_ATTEMPTS", DEFAULT_MAX_ATTEMPTS)
        )
        if attempts < 1:
            logger.warning(
                "jobs: max attempts %s is below 1, using %d",
                attempts,
                DEFAULT_MAX_ATTEMPTS,
            )
            attempts = DEFAULT_MAX_ATTEMPTS
        self._max_attempts = attempts
        backoff = (
            retry_backoff_s
            if retry_backoff_s is not None
            else _setting_float("JOBS_RETRY_BACKOFF_S", DEFAULT_RETRY_BACKOFF_S)
        )
        self._retry_backoff_s = max(0.0, backoff)
        self._require_signed_override = require_signed
        # Dead letters recorded by claim/recover/requeue/quarantine,
        # waiting for the worker to notify+alert. In-memory on purpose:
        # the process that dead-letters is the worker that alerts, in
        # the same loop.
        self._dead_letters: list[Delivery] = []
        # Legacy-unsigned filenames already warned about, so the
        # migration-mode warning is once per file, not once per poll.
        self._legacy_warned: set[str] = set()

    # -- signing ------------------------------------------------------------

    def _read_key_file(self) -> bytes | None:
        """The key file's bytes, waiting out a racing creator.

        A producer minting the key creates the file O_EXCL and then
        writes it; a concurrent reader in between sees an empty or
        short file. That is not a corrupt key, it is a key being born,
        so a short read waits (bounded) for the write to land instead
        of failing the claim or -- worse -- treating signed files as
        forged. Returns None when the file does not exist (and does
        not appear while waiting).
        """
        deadline = time.monotonic() + _KEY_WAIT_S
        while True:
            try:
                raw = self._key_path.read_bytes()
            except FileNotFoundError:
                return None
            except OSError as exc:
                raise RuntimeError(
                    f"jobs: cannot read queue signing key {self._key_path}: {exc}"
                ) from exc
            if len(raw) >= _MIN_KEY_BYTES or time.monotonic() >= deadline:
                return raw
            time.sleep(0.01)

    def _key(self, *, create: bool) -> bytes | None:
        """The HMAC key, or None when there is none and `create` is False.

        Only enqueue creates the key: a producer that can publish a signed
        file must have created the key first, so a claim that finds files
        but no key is looking at forged or legacy-unsigned files and must
        quarantine them, not mint a key and bless them. A key file that
        exists but is unreadable or (after waiting out a racing creator)
        too short raises — running unsigned or weakly signed is worse
        than not running.
        """
        if self._key_cache is not None:
            return self._key_cache
        raw = self._read_key_file()
        if raw is None:
            if not create:
                return None
            raw = self._create_key()
        if len(raw) < _MIN_KEY_BYTES:
            raise RuntimeError(
                f"jobs: queue signing key {self._key_path} is {len(raw)} bytes "
                f"(need at least {_MIN_KEY_BYTES}); refusing to sign or verify "
                "with it — remove it to regenerate (queued jobs signed with "
                "the old key will be quarantined)"
            )
        self._tighten_key_permissions()
        self._key_cache = raw
        return raw

    def _create_key(self) -> bytes:
        """Mint the key file 0600. O_EXCL so two producers racing on first
        use converge on one key: the loser waits for and reads the
        winner's finished key instead of signing with a partial read.
        The winner fsyncs file and directory: a key lost to power
        failure after jobs were signed with it would quarantine the
        whole queue on restart."""
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        raw = secrets.token_bytes(_KEY_BYTES)
        try:
            fd = os.open(self._key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            existing = self._read_key_file()
            if existing is None:
                # The winner vanished between create and read (removed
                # by an operator mid-race); retry the mint once.
                return self._create_key()
            return existing
        try:
            view = memoryview(raw)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        _fsync_dir(self._key_path.parent)
        logger.info("jobs: created queue signing key at %s", self._key_path)
        return raw

    def _tighten_key_permissions(self) -> None:
        """A key anyone can read signs nothing. Fix loose modes in place;
        failure to chmod (odd filesystem) warns rather than refusing, since
        the signature still stops writers who cannot read the file."""
        try:
            mode = stat.S_IMODE(self._key_path.stat().st_mode)
            if mode & 0o077:
                logger.warning(
                    "jobs: queue signing key %s had mode %o, tightening to 600",
                    self._key_path,
                    mode,
                )
                self._key_path.chmod(0o600)
        except OSError as exc:
            logger.warning(
                "jobs: could not check permissions on %s: %s", self._key_path, exc
            )

    @staticmethod
    def _canonical(payload: dict) -> bytes:
        try:
            return json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            ).encode("utf-8")
        except RecursionError as exc:
            raise ValueError("payload nested too deeply") from exc

    def _sign(self, payload: dict) -> dict:
        """`payload` plus its `sig`. The signature covers every other field,
        so tampering with prompt, origin, platform, or attempts invalidates
        the file."""
        key = self._key(create=True)
        assert key is not None  # create=True never returns None
        body = {k: v for k, v in payload.items() if k != _SIG_FIELD}
        digest = hmac.new(key, self._canonical(body), hashlib.sha256).hexdigest()
        return {**body, _SIG_FIELD: f"{_SIG_PREFIX}{digest}"}

    def _verified(self, data: object) -> bool:
        """Whether `data` is a payload this queue signed."""
        return self._auth_status(data) in ("signed", "consumed")

    def _auth_status(self, data: object) -> str:
        """Classify a payload: signed / consumed / unsigned / invalid.

        - ``signed``: signature verifies, not consumed -- runnable work.
        - ``consumed``: signature verifies but complete() archived it;
          a record, never runnable again (replay defence).
        - ``unsigned``: no signature field at all -- a legacy file;
          runnable only when require_signed is off.
        - ``invalid``: a signature is present but does not verify, or
          the payload is not a mapping -- forged/tampered, never run
          in any mode.
        """
        if not isinstance(data, dict):
            return "invalid"
        sig = data.get(_SIG_FIELD)
        if sig is None:
            # An unsigned payload claiming to be consumed is not a
            # legacy job either; nothing legitimate writes that shape.
            return "invalid" if data.get(_CONSUMED_FIELD) else "unsigned"
        if not isinstance(sig, str) or not sig.startswith(_SIG_PREFIX):
            return "invalid"
        key = self._key(create=False)
        if key is None:
            return "invalid"
        body = {k: v for k, v in data.items() if k != _SIG_FIELD}
        try:
            canonical = self._canonical(body)
        except (ValueError, TypeError, RecursionError, OverflowError):
            return "invalid"
        expected = hmac.new(key, canonical, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig[len(_SIG_PREFIX) :], expected):
            return "invalid"
        return "consumed" if data.get(_CONSUMED_FIELD) else "signed"

    def _require_signed(self) -> bool:
        """Whether unsigned legacy files are quarantined (default) or run.

        Read per operation from COTF_JOBS_REQUIRE_SIGNED /
        jobs.require_signed so an operator can flip it for a migration
        without restarting the worker. An unparseable value fails
        closed (required) and logs: a typo must not silently open the
        queue to unsigned files.
        """
        if self._require_signed_override is not None:
            return self._require_signed_override
        raw = settings.get("COTF_JOBS_REQUIRE_SIGNED", "true").strip().lower()
        if raw in ("", "1", "true", "yes", "on"):
            return True
        if raw in ("0", "false", "no", "off"):
            return False
        logger.error(
            "jobs: COTF_JOBS_REQUIRE_SIGNED=%r is not a boolean; "
            "requiring signatures (fail-closed)",
            raw,
        )
        return True

    def _acceptable(self, data: object, *, name: str = "") -> bool:
        """Whether a payload may run: signed, or legacy-unsigned in
        migration mode (warned once per filename). Consumed and invalid
        payloads never run."""
        status = self._auth_status(data)
        if status == "signed":
            return True
        if status == "unsigned" and not self._require_signed():
            if name and name not in self._legacy_warned:
                self._legacy_warned.add(name)
                logger.warning(
                    "jobs: running unsigned legacy job file %s "
                    "(COTF_JOBS_REQUIRE_SIGNED=false migration mode); "
                    "it will be re-signed at claim",
                    name,
                )
            return True
        return False

    @staticmethod
    def _filename_bound(data: object, name: str) -> bool:
        """Whether the payload's id+key reproduce its filename.

        The filename is part of the authorization: producer dedup and
        concurrency caps key off it, so a signed payload copied under
        a different name (another entry/item suffix, or a bare name
        for a keyed job) must not run as the job its new name claims.
        """
        if not isinstance(data, dict):
            return False
        job_id = data.get("id")
        key = data.get("key")
        if not isinstance(job_id, str) or not is_safe_path_segment(job_id):
            return False
        if key is not None and not isinstance(key, str):
            return False
        return queue_filename(job_id, key) == name

    def _ensure_tree(self) -> None:
        """Create the maildir subdirs. Idempotent; called before every op so a
        `rename` never fails on a missing target dir.

        A symlinked subdir is refused, not followed: whoever planted
        the link would choose where jobs are read from and written to,
        which is the whole queue's trust boundary moved. The root
        itself may be a symlink (an operator's deliberate relocation);
        its children may not.
        """
        for directory in (self._tmp, self._new, self._cur, self._done, self._failed):
            if _is_symlink(directory):
                raise RuntimeError(
                    f"jobs: queue subdirectory {directory} is a symlink; "
                    "refusing to follow it"
                )
            directory.mkdir(parents=True, exist_ok=True)
            if _is_symlink(directory) or not directory.is_dir():
                raise RuntimeError(
                    f"jobs: queue subdirectory {directory} is not a directory"
                )

    # -- producer -----------------------------------------------------------

    def enqueue(self, job: Job) -> None:
        """Publish a job. Written to `tmp/` first, then atomically moved into
        `new/`, so `new/*.json` never sees a partial write.

        Refuses (ValueError) a job whose `id` or `platform` is not a single
        safe path component: both are joined into paths verbatim downstream
        (the queue filename, the workspace directory), so `../../x` must be
        stopped at the producer, not discovered at the worker."""
        problem = _job_field_problem(job)
        if problem is not None:
            raise ValueError(problem)
        self._ensure_tree()
        payload = {
            "id": job.id,
            "prompt": job.prompt,
            "origin": job.origin,
            "enqueued_at": _utcnow_iso(),
            "key": job.key,
            "session_key": job.session_key,
            "timeout": job.timeout,
            "platform": job.platform,
            "profile": job.profile,
            "min_tool_calls": job.min_tool_calls,
            "success_marker": job.success_marker,
            "attempts": job.attempts,
            # Naive local ISO string; absent when the job is immediately due.
            "available_at": (
                job.available_at.isoformat(timespec="seconds")
                if job.available_at is not None
                else None
            ),
        }
        boundary = sandbox_ops.queue_stamp(sandbox_routes.target_for(job.origin))
        if boundary["mode"] != "off":
            payload["sandbox_policy"] = boundary
        name = queue_filename(job.id, job.key)
        _stage_and_replace(
            self._tmp,
            self._new / name,
            json.dumps(self._sign(payload), allow_nan=False).encode("utf-8"),
        )

    def count_unfinished(self, entry: str, item: str | None = None) -> int:
        """How many of `entry`'s jobs are queued or in flight; one item's if given.

        The producer's two admission questions in one call: `item` given answers
        "is this one already here?" (skip it) and `item` omitted answers "how many
        of mine are outstanding?" (respect the cap).

        Only files that would actually run count: signature verified (or
        legacy-unsigned in migration mode), filename bound to the payload,
        not consumed, not a symlink. Counting by filename alone let a
        forged file with the right suffix block producer dedup forever --
        it would be quarantined at claim, but until then the producer
        concluded the item was already queued and never enqueued the real
        work. The cost is reading the matching files; the glob still
        bounds that to this entry's outstanding jobs, and admission is
        asked per fire, not per poll tick.

        Deliberately not memoized: this one gates a write, and serving it
        a stale answer double-enqueues.
        """
        pattern = filename_glob(entry, item)
        return self._count_verified(self._new, pattern) + self._count_verified(
            self._cur, pattern
        )

    def _count_verified(self, directory: Path, pattern: str) -> int:
        if _is_symlink(directory):
            logger.error(
                "jobs: queue subdirectory %s is a symlink; counting it as empty",
                directory,
            )
            return 0
        try:
            paths = list(directory.glob(pattern))
        except OSError:
            return 0
        count = 0
        for path in paths:
            if _is_symlink(path):
                continue
            try:
                data: object = _loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError, OverflowError):
                continue
            try:
                if self._acceptable(data, name=path.name) and self._filename_bound(
                    data, path.name
                ):
                    count += 1
            except (RuntimeError, RecursionError, ValueError, OverflowError) as exc:
                # A broken key file must not crash producer admission;
                # enqueue will fail loudly on signing if it is real.
                logger.error("jobs: count_unfinished cannot verify: %s", exc)
                return count
        return count

    # -- worker -------------------------------------------------------------

    def claim(self) -> Job | None:
        """Take the oldest runnable job, or None. Ids are time-sortable, so
        `sorted(new/)` is FIFO. The atomic `new→cur` move is the claim; a lost
        race or a poison file is skipped.

        A job whose `available_at` is still in the future is not runnable and is
        skipped without claiming it. That costs one payload read per scanned
        file, and the scan runs on every poll — the price of a deep backlog of
        *future* jobs. The common case pays one read: the oldest file is due and
        claimed, or the queue is empty and nothing is read at all. An unreadable
        file reads as due, so the claim's own `_load` decides its fate rather
        than a transient read error silently parking the work.

        Authorization is checked before `available_at`: signature (or
        legacy-unsigned in migration mode), not consumed, filename bound
        to the payload, not a symlink. A forged or replayed file dated
        far in the future would otherwise park in `new/` forever,
        counted by `count_unfinished` and blocking the producer's dedup.
        Unacceptable files are quarantined on sight, due or not, with a
        dead-letter record. A verified job that has already used up its
        attempts is dead-lettered instead of run."""
        self._ensure_tree()
        for src in sorted(self._new.glob("*.json")):
            if _is_symlink(src):
                logger.warning(
                    "jobs: symlinked job file %s → failed/ "
                    "(a queue file must be a regular file)",
                    src.name,
                )
                self._quarantine(src, reason="job file is a symlink")
                continue
            try:
                data: object = _loads(src.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError, OverflowError):
                data = None  # unreadable/unparseable: _load quarantines below
            if isinstance(data, dict) and (
                not self._acceptable(data, name=src.name)
                or not self._filename_bound(data, src.name)
            ):
                logger.warning(
                    "jobs: unacceptable job file %s → failed/ "
                    "(signature/consumed/filename check failed)",
                    src.name,
                )
                self._quarantine(
                    src,
                    reason="signature, consumed-marker, or filename check failed",
                    data=data,
                )
                continue
            if not _due(data):
                continue
            dest = self._cur / src.name
            if not self._claim_move(src, dest):
                continue
            job = self._load(dest)
            if job is None:
                # poison: _load moved it to failed/; keep scanning
                continue
            if self._reconcile_completion(dest, job):
                continue
            stamped = self._stamp_attempt(dest, job)
            if stamped is not None:
                return stamped
            # dead-lettered or unstampable: already moved to failed/
        return None

    def _claim_move(self, src: Path, dest: Path) -> bool:
        """Atomically move `src` to `dest` without overwriting. True on claim.

        `os.rename` replaces an existing destination, so a copy of a
        signed file planted back into `new/` while the original is in
        `cur/` would overwrite the in-flight file (resetting its
        stamped attempts) when claimed. `os.link` fails if the
        destination exists, which makes the claim create-or-fail; the
        source is then unlinked. A crash between link and unlink
        leaves the file in both directories, and the next claim sees
        the destination exists and quarantines the `new/` copy as a
        duplicate instead of running it twice.
        """
        try:
            os.link(src, dest)
        except FileExistsError:
            logger.warning(
                "jobs: duplicate job file %s already in cur/ → failed/ "
                "(replay or double-enqueue)",
                src.name,
            )
            self._quarantine(src, reason="duplicate of an in-flight job")
            return False
        except FileNotFoundError:
            return False  # another worker claimed it first
        except OSError:
            # No hardlinks (exotic filesystem): fall back to rename,
            # but still refuse to overwrite an in-flight file.
            if dest.exists() or _is_symlink(dest):
                logger.warning(
                    "jobs: duplicate job file %s already in cur/ → failed/",
                    src.name,
                )
                self._quarantine(src, reason="duplicate of an in-flight job")
                return False
            try:
                os.rename(src, dest)
            except FileNotFoundError:
                return False
            _fsync_dir(self._cur)
            _fsync_dir(self._new)
            return True
        try:
            src.unlink()
        except OSError as exc:
            logger.warning(
                "jobs: claimed %s but could not unlink new/ copy: %s",
                src.name,
                exc,
            )
        _fsync_dir(self._cur)
        _fsync_dir(self._new)
        return True

    def _reread_for_rewrite(self, path: Path, job: Job) -> dict:
        """Re-read a claimed job file before the queue re-signs it.

        Re-signing is blessing: whatever is in the file when the stamp
        or backoff lands becomes a validly signed payload. So the file
        is verified first -- signature acceptable, filename bound, and
        id/prompt/key/origin identical to the job that was loaded and
        authorized. A file swapped or edited between load and rewrite
        (the window where the job sits in `cur/` while the agent runs)
        fails here and is quarantined, instead of the queue laundering
        the tampered payload with a fresh signature.
        """
        if _is_symlink(path):
            raise ValueError("job file became a symlink")
        data = _loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("job payload is not an object")
        if not self._acceptable(data, name=path.name):
            raise ValueError("signature check failed before re-signing")
        if not self._filename_bound(data, path.name):
            raise ValueError("filename does not match payload id/key")
        if (
            data.get("id") != job.id
            or data.get("prompt") != job.prompt
            or data.get("key") != job.key
            or data.get("origin") != job.origin
        ):
            raise ValueError("payload changed since the job was loaded")
        return data

    def _stamp_attempt(self, path: Path, job: Job) -> Job | None:
        """Count this claim against the job's attempt cap, durably.

        Returns the job with `attempts` incremented, after rewriting its
        `cur/` file (re-signed) so a crash mid-run leaves the count behind
        for `recover_stale` to bound. The rewrite re-verifies the file
        first (`_reread_for_rewrite`): re-signing an unverified file
        would launder a tampered payload. A job that has already been
        claimed `max_attempts` times is dead-lettered and None is
        returned, as is a job whose stamp cannot be written — running it
        anyway would reopen the unbounded crash loop the stamp exists
        to close."""
        if job.attempts >= self._max_attempts:
            logger.warning(
                "jobs: %s exhausted %d attempt(s) → failed/ (dead letter)",
                job.id,
                self._max_attempts,
            )
            self._dead_letter(path, job)
            return None
        try:
            data = self._reread_for_rewrite(path, job)
            if (data.get("attempts") or 0) != job.attempts:
                raise ValueError("attempt count changed since the job was loaded")
            data["attempts"] = job.attempts + 1
            _stage_and_replace(
                self._tmp,
                path,
                json.dumps(self._sign(data), allow_nan=False).encode("utf-8"),
            )
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            logger.warning(
                "jobs: could not stamp attempt on %s → failed/ (%s)", path.name, exc
            )
            self._quarantine(
                path, reason=f"attempt stamp failed: {exc}", origin=job.origin
            )
            return None
        return replace(job, attempts=job.attempts + 1)

    def _record_dead_letter(self, delivery: Delivery) -> None:
        """Queue a dead-letter record for the worker, bounded and deduped.

        The cap bounds alert traffic from a flood of poison files; the
        dedupe keeps one job's repeated quarantine attempts from
        notifying its origin over and over.
        """
        if any(item.job_id == delivery.job_id for item in self._dead_letters):
            return
        if len(self._dead_letters) >= _MAX_DEAD_LETTERS:
            logger.error(
                "jobs: dead-letter backlog full (%d); dropping record for %s",
                _MAX_DEAD_LETTERS,
                delivery.job_id,
            )
            return
        self._dead_letters.append(delivery)

    def _dead_letter(self, path: Path, job: Job) -> None:
        """Move a job that used up its attempts to `failed/` and record the
        outcome for the worker to notify and alert (`drain_dead_letters`)."""
        self._quarantine(path, record=False)
        self._record_dead_letter(
            Delivery(
                job_id=job.id,
                origin=job.origin,
                result=Result(
                    ok=False,
                    text=(
                        f"Job gave up after {job.attempts} attempt(s) "
                        f"(limit {self._max_attempts}) without completing; "
                        "it was moved to the dead-letter queue (failed/) "
                        "instead of being run again."
                    ),
                ),
            )
        )

    def drain_dead_letters(self) -> list[Delivery]:
        """Dead-letter outcomes recorded since the last drain, oldest first.

        Not on the `JobQueue` port: an adapter with its own dead-letter
        mechanism need not provide it, and the worker treats it as an
        optional capability."""
        drained, self._dead_letters = self._dead_letters, []
        return drained

    def requeue(self, job: Job) -> bool:
        """Put a claimed job back in `new/` after its runner raised, or
        dead-letter it when its attempts are used up. True when requeued.

        The retry is delayed by the backoff (`available_at`), re-signed like
        every queue rewrite -- and re-verified before re-signing, for the
        same reason as the attempt stamp. A handled failure
        (`Result(ok=False)`) never comes here — that job completed, was
        notified and alerted, and is terminal; this path is only for a
        runner that raised, where no result exists yet. Not on the
        `JobQueue` port, for the same reason as `drain_dead_letters`."""
        self._ensure_tree()
        path = self._cur / queue_filename(job.id, job.key)
        if job.attempts >= self._max_attempts:
            logger.warning(
                "jobs: %s exhausted %d attempt(s) → failed/ (dead letter)",
                job.id,
                self._max_attempts,
            )
            self._dead_letter(path, job)
            return False
        try:
            data = self._reread_for_rewrite(path, job)
            if self._retry_backoff_s > 0:
                available = datetime.now() + timedelta(seconds=self._retry_backoff_s)
                data["available_at"] = available.isoformat(timespec="seconds")
            # Stamp first, then rename (TOCTOU): move-then-stamp put a
            # signed, immediately-claimable job in new/ with its old
            # available_at; another worker could claim it before the
            # stamp landed, and the stamp's stage-and-replace then
            # recreated the file in new/ -- one job, two copies, run
            # twice. Stamping in cur/ first means the file that
            # becomes visible in new/ already carries the backoff,
            # and a crash between stamp and rename leaves it in cur/
            # for recover_stale, never duplicated.
            _stage_and_replace(
                self._tmp,
                path,
                json.dumps(self._sign(data), allow_nan=False).encode("utf-8"),
            )
            dest = self._new / path.name
            # Link-or-fail, like the claim move: os.replace would
            # overwrite a copy planted in new/ after any existence
            # check, resetting its stamped attempts.
            try:
                os.link(path, dest)
            except FileExistsError:
                raise ValueError("a copy already exists in new/") from None
            except OSError:
                if dest.exists() or _is_symlink(dest):
                    raise ValueError("a copy already exists in new/") from None
                os.rename(path, dest)
                _fsync_dir(self._new)
                _fsync_dir(self._cur)
            else:
                path.unlink()
                _fsync_dir(self._new)
                _fsync_dir(self._cur)
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            logger.warning("jobs: could not requeue %s → failed/ (%s)", path.name, exc)
            self._quarantine(self._new / path.name, record=False)
            self._quarantine(path, record=False)
            self._record_dead_letter(
                Delivery(
                    job_id=job.id,
                    origin=job.origin,
                    result=Result(
                        ok=False,
                        text=f"Job could not be requeued after a failure ({exc}); "
                        "it was moved to the dead-letter queue (failed/).",
                    ),
                )
            )
            return False
        logger.info(
            "jobs: requeued %s (attempt %d of %d, backoff %.0fs)",
            job.id,
            job.attempts,
            self._max_attempts,
            self._retry_backoff_s,
        )
        return True

    def complete(self, job: Job, result: Result) -> None:
        """Record the result then archive the job file.

        The result payload is signed over result + origin + job id, so
        redelivery can tell a real completion from a forged
        `done/*.result.json` planted to make the worker post attacker
        text to an origin. The archived job payload is re-signed with
        a `consumed` marker: the archive stays readable for audit, but
        copying it back into `new/` replays nothing. Result is written
        first (staged + fsynced) so a crash between the two leaves a
        durable result in `done/`; the archive follows, and the `cur/`
        file is removed only after the archive lands.
        """
        if not is_safe_path_segment(job.id):
            # The id is joined into `done/` paths verbatim; a claimed job was
            # already validated, so this is defense in depth, not a path a
            # legitimate job can take.
            logger.warning("jobs: complete: unsafe job id %r, refusing", job.id)
            return
        self._ensure_tree()
        result_payload: dict = {
            "id": job.id,
            "ok": result.ok,
            "text": result.text,
            "origin": job.origin,
            "completed_at": _utcnow_iso(),
        }
        if result.usage is not None:
            result_payload["usage"] = result.usage
        try:
            result_payload = self._sign(result_payload)
        except (OSError, RuntimeError, ValueError, RecursionError) as exc:
            # An unsigned result will not redeliver while signatures are
            # required -- loud in the log, and better than losing the
            # completion record entirely by raising here.
            logger.error(
                "jobs: complete: could not sign result for %s: %s", job.id, exc
            )
        result_path = self._done / f"{job.id}.result.json"
        _stage_and_replace(
            self._tmp,
            result_path,
            json.dumps(result_payload, allow_nan=False).encode("utf-8"),
        )
        self._archive_consumed(job)
        self._prune_archive()

    def _archive_consumed(self, job: Job) -> None:
        """Archive the claimed job file into done/ as consumed, or tombstone it.

        The payload is re-read, verified (signature acceptable,
        filename bound, id/prompt/key/origin identical to the job
        that ran -- the same `_reread_for_rewrite` gate every queue
        re-signing passes), and only then re-signed with the
        consumed marker. A payload that no longer verifies --
        tampered while the agent ran -- is NOT laundered into a
        signed archive: a signed tombstone built from the loaded
        job takes its place, so the audit trail says the job
        completed and no replayable or forged payload survives in
        either directory. The `cur/` file is unlinked either way --
        leaving it would let recovery re-run a completed job.
        """
        cur_path = self._cur / queue_filename(job.id, job.key)
        archive_path = self._done / f"{job.id}.json"
        payload: dict | None = None
        try:
            data = self._reread_for_rewrite(cur_path, job)
            payload = {**data, _CONSUMED_FIELD: True}
        except (OSError, ValueError, RuntimeError, RecursionError) as exc:
            if not cur_path.exists() and not _is_symlink(cur_path):
                logger.warning(
                    "jobs: complete: %s not in cur/ (already moved?)", job.id
                )
            else:
                logger.warning(
                    "jobs: complete: %s payload failed verification "
                    "before archive (%s); writing tombstone",
                    job.id,
                    exc,
                )
            payload = {
                "id": job.id,
                "prompt": job.prompt,
                "origin": job.origin,
                "key": job.key,
                _CONSUMED_FIELD: True,
                "tombstone": True,
            }
        try:
            archived = self._sign(payload)
        except (OSError, RuntimeError) as exc:
            logger.error(
                "jobs: complete: could not sign archive for %s: %s", job.id, exc
            )
            archived = {k: v for k, v in payload.items() if k != _SIG_FIELD}
        _stage_and_replace(
            self._tmp,
            archive_path,
            json.dumps(archived, allow_nan=False).encode("utf-8"),
        )
        self._remove_completed_claim(cur_path, job)

    def _remove_completed_claim(self, cur_path: Path, job: Job) -> None:
        try:
            cur_path.unlink()
            _fsync_dir(self._cur)
        except FileNotFoundError:
            pass
        except OSError as exc:
            logger.warning(
                "jobs: complete: could not remove %s from cur/: %s", job.id, exc
            )

    def _reconcile_completion(self, path: Path, job: Job) -> bool:
        """Finish an interrupted completion before requeueing or stamping a claim.

        Only the absence of all completion records permits another run. An
        unreadable directory must not look like an empty one. Leave transient
        failures in cur/ for a later recovery and isolate conflicting records.
        """
        result_path = self._done / f"{job.id}.result.json"
        archive = self._done / f"{job.id}.json"

        def present(file: Path) -> bool:
            try:
                info = file.lstat()
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("completion record is not a regular file")
            return True

        try:
            if not present(result_path):
                if not present(archive) and not present(
                    self._done / f"{job.id}.delivered.json"
                ):
                    return False
                raise ValueError("completion record has no result")
            # Even in migration mode only a signed result establishes completion.
            data = _loads(result_path.read_text(encoding="utf-8"))
            self._result_for(data, job.id, job.origin, allow_legacy=False)
            if present(archive):
                recorded = cast(
                    "dict[str, Any]", _loads(archive.read_text(encoding="utf-8"))
                )
                if (
                    self._auth_status(recorded) != "consumed"
                    or recorded.get("id") != job.id
                    or recorded.get("origin") != job.origin
                    or recorded.get("prompt") != job.prompt
                    or recorded.get("key") != job.key
                ):
                    raise ValueError("archive disagrees with claimed job")
                self._remove_completed_claim(path, job)
            else:
                self._archive_consumed(job)
        except (OSError, RuntimeError) as exc:
            logger.warning("jobs: cannot finish completion for %s: %s", job.id, exc)
        except (ValueError, KeyError, TypeError, OverflowError) as exc:
            self._quarantine(path, reason=f"conflicting completion: {exc}")
        return True

    def _prune_archive(self) -> None:
        """Drop archived jobs older than the retention window.

        `done/` holds each job's prompt and the agent's full reply verbatim, and
        nothing else ever removes them, so an unpruned archive grows without
        bound in both disk and the cost of the observers that count it. Age, not
        count: a burst of small jobs should not evict the one from this morning
        somebody still wants to read. The 7-day window matches the log retention
        in `jobs/cli._setup_logging`, so the archive and the logs covering it
        expire together.

        Runs on completion, not on a timer — once per job is rare enough for an
        O(archive) scan, and it means a worker that stops never leaves a growing
        directory behind.

        Also prunes `failed/` (D12), which previously had no retention at
        all, and enforces total-count caps on both directories so a burst
        inside the age window is bounded too.
        """
        # A leftover claim must never outlive the evidence that it completed.
        active = {
            job_id_from_filename(path.name)
            for directory in (self._new, self._cur)
            for path in directory.glob("*.json")
        }
        protected = {
            f"{job_id}{suffix}.json"
            for job_id in active
            for suffix in ("", ".result", ".delivered")
        }
        self._prune_dir(self._done, DONE_RETENTION_S, DONE_MAX_FILES, protected)
        self._prune_dir(self._failed, FAILED_RETENTION_S, FAILED_MAX_FILES)

    @staticmethod
    def _prune_dir(
        directory: Path,
        retention_s: float,
        max_files: int,
        protected: set[str] | None = None,
    ) -> None:
        """Age-then-count prune of one queue directory's `*.json` files."""
        if not directory.is_dir():
            return
        cutoff = time.time() - retention_s
        # Identity pinned at scan, re-verified before unlink: a file
        # replaced under the same name since the scan (a fresh
        # completion archiving over an old one) is not the stale
        # file the scan judged, and pruning it would delete a live
        # result. lstat, so a symlink's age is the link's own.
        entries: list[tuple[float, Path, tuple[int, int, int]]] = []
        for path in directory.glob("*.json"):
            if protected and path.name in protected:
                continue
            try:
                info = path.lstat()
            except OSError:
                continue
            entries.append(
                (info.st_mtime, path, (info.st_dev, info.st_ino, info.st_mtime_ns))
            )
        entries.sort(key=lambda item: item[0])

        def unlink_if_same(path: Path, identity: tuple[int, int, int]) -> bool:
            try:
                info = path.lstat()
            except OSError:
                return False
            if (info.st_dev, info.st_ino, info.st_mtime_ns) != identity:
                logger.debug("jobs: prune skipped %s (replaced since scan)", path.name)
                return False
            try:
                path.unlink()
            except OSError as exc:  # racing reader, or permissions
                logger.debug("jobs: could not prune %s: %s", path.name, exc)
                return False
            return True

        survivors: list[tuple[Path, tuple[int, int, int]]] = []
        for mtime, path, identity in entries:
            if mtime < cutoff and unlink_if_same(path, identity):
                continue
            survivors.append((path, identity))
        if max_files > 0:
            for path, identity in survivors[: max(0, len(survivors) - max_files)]:
                unlink_if_same(path, identity)

    def mark_delivered(self, job_id: str) -> None:
        """Drop a marker beside the archived result.

        A sibling file rather than a flag inside the result: the result is
        written once and never touched again, so a marker cannot corrupt it,
        and its absence is what makes an interrupted delivery visible. The
        `.json` suffix keeps it inside `_prune_archive`'s sweep, and it does not
        match the `*.result.json` the depth count uses.
        """
        if not is_safe_path_segment(job_id):
            logger.warning("jobs: mark_delivered: unsafe job id %r", job_id)
            return
        self._ensure_tree()
        try:
            _stage_and_replace(
                self._tmp,
                self._done / f"{job_id}.delivered.json",
                json.dumps({"delivered_at": _utcnow_iso()}).encode("utf-8"),
            )
        except OSError as exc:
            # Worst case the reply is delivered twice after a restart, which
            # beats failing a job whose work is already done.
            logger.warning("jobs: could not mark %s delivered: %s", job_id, exc)

    def undelivered(self) -> list[Delivery]:
        """Completed results with no delivery marker, oldest first.

        Bounded by `DELIVERY_RETRY_WINDOW_S`: a permanently undeliverable
        result — the channel was archived, the token revoked — would otherwise
        be retried on every start until the archive prunes it, and a reply old
        enough is not worth posting anyway.
        """
        self._ensure_tree()
        cutoff = time.time() - DELIVERY_RETRY_WINDOW_S
        pending: list[Delivery] = []
        for result_path in sorted(self._done.glob("*.result.json")):
            job_id = result_path.name[: -len(".result.json")]
            if not is_safe_path_segment(job_id) or _is_symlink(result_path):
                logger.warning(
                    "jobs: ignoring unsafe/symlinked result file %s",
                    result_path.name,
                )
                continue
            if (self._done / f"{job_id}.delivered.json").exists():
                continue
            try:
                if result_path.stat().st_mtime < cutoff:
                    continue
            except OSError:
                continue
            delivery = self._load_delivery(job_id, result_path)
            if delivery is not None:
                pending.append(delivery)
        return pending

    def _load_delivery(self, job_id: str, result_path: Path) -> Delivery | None:
        """Pair an archived result with its origin, or None if unverifiable.

        The result file is a delivery instruction -- "post this text to
        this origin" -- so it is authenticated like the job file was:
        a signed result must verify, name this job id, and agree with
        the archived job's origin; an unsigned (legacy) result is
        accepted only in migration mode (require_signed off). A forged
        or tampered result is not delivered, however plausible its
        shape. There is likewise nowhere to deliver a result whose
        archived job record is gone or unreadable.
        """
        job_path = self._done / f"{job_id}.json"
        try:
            if _is_symlink(job_path):
                raise ValueError("archived job file is a symlink")
            result_data = _loads(result_path.read_text(encoding="utf-8"))
            job_data = _loads(job_path.read_text(encoding="utf-8"))
            if not isinstance(job_data, dict):
                raise ValueError("result/job archive is not an object")
            job_data = cast("dict[str, Any]", job_data)
            if job_data.get("id") != job_id:
                raise ValueError("archived job id does not match result filename")
            job_origin = job_data.get("origin")
            if not isinstance(job_origin, dict):
                raise ValueError("archived job origin is not a mapping")
            # The archived job payload, when signed, must verify too:
            # a swapped archive must not redirect a genuine result.
            job_status = self._auth_status(job_data)
            if job_status == "invalid":
                raise ValueError("archived job signature check failed")
            result = self._result_for(
                result_data, job_id, job_origin, allow_legacy=not self._require_signed()
            )
        except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
            logger.warning("jobs: cannot redeliver %s: %s", job_id, exc)
            return None
        return Delivery(job_id=job_id, origin=job_origin, result=result)

    def _result_for(
        self, data: object, job_id: str, job_origin: dict, *, allow_legacy: bool
    ) -> Result:
        if not isinstance(data, dict):
            raise ValueError("result/job archive is not an object")
        result_data = cast("dict[str, Any]", data)
        status = self._auth_status(result_data)
        if status == "signed":
            if result_data.get("id") != job_id:
                raise ValueError("result id does not match its filename")
            origin = result_data.get("origin")
            if not isinstance(origin, dict) or origin != job_origin:
                raise ValueError("result origin disagrees with archived job")
        elif status == "unsigned" and allow_legacy:
            logger.warning(
                "jobs: redelivering unsigned legacy result %s "
                "(COTF_JOBS_REQUIRE_SIGNED=false migration mode)",
                job_id,
            )
        else:
            raise ValueError(
                "result signature check failed "
                f"(status={status}, require_signed={self._require_signed()})"
            )
        ok = result_data["ok"]
        text = result_data["text"]
        if not isinstance(ok, bool) or not isinstance(text, str):
            raise ValueError("result ok/text have wrong types")
        usage = result_data.get("usage")
        if usage is not None and not isinstance(usage, dict):
            raise ValueError("result usage is not a mapping")
        return Result(ok=ok, text=text, usage=usage)

    def list_unfinished(self, limit: int = DEFAULT_ROW_LIMIT) -> list[QueueRow]:
        """The unfinished jobs, newest-claimed first. Delegates to the
        module-level reader below, so this stays a pure read: unlike every
        write method here it does not `_ensure_tree()`, and a missing maildir
        reads as an empty queue rather than being built on the spot."""
        return read_queue_rows(self._root, limit)

    def recover_stale(self, ttl_s: float | None) -> int:
        """Requeue in-flight jobs from `cur/` back to `new/`. `ttl_s=None`
        requeues all (single-worker default); a positive TTL requeues only those
        whose file mtime is older than it. Returns the count requeued. Poison
        files live in `failed/`, never `cur/`, so they are never re-looped.

        A signed result takes precedence over requeueing and the attempt cap.
        Finish its archive so startup can retry just the outstanding delivery.
        Recovery is where the crash loop is bounded: a file that does not
        verify (forged, tampered, consumed, filename-mismatched, or legacy
        unsigned while signatures are required) is quarantined instead of
        requeued, and a job whose stamped attempts already reached the cap
        is dead-lettered — the worker drains that record to notify and
        alert, so a poison job ends with a message, not silence."""
        self._ensure_tree()
        # An older worker may have requeued a claim after writing its result
        # but before publishing the archive. Bring it through normal recovery
        # before the startup redelivery pass. Never displace a current claim.
        for ready in self._new.glob("*.json"):
            job_id = job_id_from_filename(ready.name)
            dest = self._cur / ready.name
            if (
                (self._done / f"{job_id}.result.json").is_file()
                and not (self._done / f"{job_id}.json").exists()
                and not dest.exists()
            ):
                self._claim_move(ready, dest)
        now = time.time()
        count = 0
        for src in sorted(self._cur.glob("*.json")):
            if ttl_s is not None:
                try:
                    age = now - src.stat().st_mtime
                except OSError:
                    continue
                if age < ttl_s:
                    continue
            job = self._load(src)
            if job is None:
                continue  # poison/forged: _load quarantined it
            if self._reconcile_completion(src, job):
                continue
            if job.attempts >= self._max_attempts:
                logger.warning(
                    "jobs: %s exhausted %d attempt(s) → failed/ (dead letter)",
                    job.id,
                    self._max_attempts,
                )
                self._dead_letter(src, job)
                continue
            try:
                os.replace(src, self._new / src.name)
                _fsync_dir(self._new)
                _fsync_dir(self._cur)
            except OSError as exc:
                logger.warning("jobs: recover_stale: %s: %s", src.name, exc)
                continue
            count += 1
        return count

    # -- internals ----------------------------------------------------------

    def _load(self, path: Path) -> Job | None:
        """Parse a claimed file into a Job, or quarantine it and return None.

        A file is poison when it is unparseable, missing/typed-wrong fields, or
        its embedded id+key do not reproduce the filename — the last matters
        because `complete` re-derives the path from `job.id`/`job.key`, and
        because the filename is what producer dedup keys off: a signed
        payload under another job's name must not run as that job.

        Authorization is verified before any field is trusted: signed and
        filename-bound, or legacy-unsigned in migration mode. Forged,
        tampered, consumed (archived) and symlinked files are quarantined,
        never run.
        """
        if _is_symlink(path):
            logger.warning("jobs: symlinked job file %s → failed/", path.name)
            self._quarantine(path, reason="job file is a symlink")
            return None
        try:
            data = _loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError, OverflowError) as exc:
            logger.warning("jobs: poison job file %s → failed/ (%s)", path.name, exc)
            self._quarantine(path, reason=f"unparseable job file: {exc}")
            return None
        if not self._acceptable(data, name=path.name):
            logger.warning(
                "jobs: unacceptable job file %s → failed/ "
                "(signature/consumed check failed)",
                path.name,
            )
            self._quarantine(
                path, reason="signature or consumed-marker check failed", data=data
            )
            return None
        try:
            # The dispatch fields are read with `.get` defaults rather than
            # required: a signed job from a producer that does not care about
            # any of them is an ordinary unkeyed one-shot and not poison. The
            # same tolerance runs the other way, and it is worth knowing
            # about: a worker older than the field ignores a `profile` it
            # does not understand and runs the daemon default, so a
            # mixed-version rollout downgrades the model rather than failing.
            # `_acceptable` above already quarantined anything not a mapping.
            data = cast("dict[str, Any]", data)
            job = Job(
                id=data["id"],
                prompt=data["prompt"],
                origin=data["origin"],
                key=data.get("key"),
                session_key=data.get("session_key"),
                timeout=data.get("timeout"),
                platform=data.get("platform", "jobs"),
                profile=data.get("profile"),
                min_tool_calls=data.get("min_tool_calls", 0),
                success_marker=data.get("success_marker"),
                available_at=_parse_available_at(data.get("available_at")),
                attempts=data.get("attempts", 0),
            )
        except (ValueError, KeyError, TypeError) as exc:
            logger.warning("jobs: poison job file %s → failed/ (%s)", path.name, exc)
            self._quarantine(path, reason=f"poison job file: {exc}", data=data)
            return None
        problem = _job_field_problem(job)
        if problem is not None:
            logger.warning("jobs: malformed job %s → failed/ (%s)", path.name, problem)
            self._quarantine(path, reason="malformed job fields", data=data)
            return None
        if queue_filename(job.id, job.key) != path.name:
            logger.warning(
                "jobs: job id/key %r/%r != filename %r → failed/",
                job.id,
                job.key,
                path.name,
            )
            self._quarantine(
                path, reason="filename does not match payload id/key", data=data
            )
            return None
        return job

    def _quarantine(
        self,
        path: Path,
        *,
        reason: str = "quarantined",
        data: object = None,
        record: bool = True,
        origin: dict | None = None,
    ) -> None:
        """Move a poison/forged file to failed/ and record a dead letter.

        The record is what makes quarantine loud: the worker drains it
        to notify the origin and alert, instead of the job vanishing
        into `failed/` where only a directory listing would ever say
        so. The origin is included only when the payload authenticated
        (signed, or legacy-unsigned in migration mode) -- a forged
        file's origin is attacker-chosen, and notifying it would turn
        quarantine into a spam relay; forged files alert with an empty
        origin instead. An existing failed/ file of the same name is
        never overwritten: the new arrival gets a unique suffix, so
        repeated poison keeps its evidence.
        """
        if data is None and not _is_symlink(path):
            try:
                data = _loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError, OverflowError):
                data = None
        dest = self._failed / path.name
        if dest.exists() or _is_symlink(dest):
            stem = (
                path.name[: -len(".json")] if path.name.endswith(".json") else path.name
            )
            dest = self._failed / f"{stem}.{secrets.token_hex(4)}.json"
        try:
            os.replace(path, dest)
            _fsync_dir(self._failed)
        except FileNotFoundError:
            return  # another worker moved it first; it is quarantined either way
        except OSError as exc:
            logger.warning("jobs: could not quarantine %s: %s", path.name, exc)
            return
        # Bound `failed/` on the quarantine path too (D12): a poison flood
        # may never complete a job, so waiting for `_prune_archive` would
        # leave the directory unbounded exactly when it is growing fastest.
        # The count scan stops as soon as the cap is exceeded.
        try:
            over = sum(
                1
                for _ in itertools.islice(
                    self._failed.glob("*.json"), FAILED_MAX_FILES + 1
                )
            )
            if over > FAILED_MAX_FILES:
                self._prune_dir(self._failed, FAILED_RETENTION_S, FAILED_MAX_FILES)
        except OSError:
            pass
        if not record:
            return
        job_id = job_id_from_filename(path.name)
        # An explicit origin comes from an already-authenticated Job
        # (the attempt stamp), so it is trusted as-is.
        trusted_origin: dict = dict(origin) if origin else {}
        if isinstance(data, dict):
            payload_id = data.get("id")
            if isinstance(payload_id, str) and is_safe_path_segment(payload_id):
                job_id = payload_id
            try:
                authenticated = self._auth_status(data) in (
                    "signed",
                    "consumed",
                ) or (
                    self._auth_status(data) == "unsigned" and not self._require_signed()
                )
            except (RuntimeError, RecursionError, ValueError, OverflowError):
                authenticated = False
            origin_value = data.get("origin")
            if authenticated and isinstance(origin_value, dict):
                trusted_origin = dict(origin_value)
        if not is_safe_path_segment(job_id):
            job_id = "quarantined"
        self._record_dead_letter(
            Delivery(
                job_id=job_id,
                origin=trusted_origin,
                result=Result(
                    ok=False,
                    text=(
                        f"Job file {path.name} was quarantined to the "
                        f"dead-letter queue (failed/): {reason}. "
                        "It was not run."
                    ),
                ),
            )
        )


# ---------------------------------------------------------------------------
# Read-only observers
#
# Deliberately module-level functions over a `root`, not `FileInboxQueue`
# methods: all four queue operations above (enqueue, claim, complete,
# recover_stale) open with `_ensure_tree()`, so a reader added as a sibling
# method would inherit five `mkdir`s by symmetry. As free functions there is
# nothing to inherit — an observer (the TUI's jobs tab) cannot create, move, or
# write anything, and a missing tree reads as an empty queue rather than being
# built on the spot.
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class QueueDepth:
    """How many jobs sit in each maildir stage, as of one read."""

    new: int
    running: int
    done: int
    failed: int


# QueueRow is defined in `core` (it is the JobQueue port's return type) and
# re-exported here, where every reader of this maildir already looks. In this
# adapter `enqueued_at` comes from the id rather than the file — see
# `_enqueued_at`.


# Memoize archive counts by (dir, pattern) -> (mtime_ns, count) so the 1Hz
# dashboard refresh doesn't re-walk done/ on every tick. Exact for this queue,
# which only ever adds/removes whole files — never for in-place edits, which
# never happen here — and only to the resolution the filesystem stamps mtimes
# at: where that is a whole second rather than a nanosecond, a second change
# inside the same second reads stale until the next one.
#
# Bounded, because these are process-global and nothing else evicts them: a
# caller that varies `root` grows them for the life of the process. Two
# directories are counted per read, so the cap only has to sit above that.
_MAX_COUNT_MEMOS = 8
_archive_count_cache: dict[tuple[Path, str], tuple[int, int]] = {}

# Memoize the unfinished-row read by (root, limit) -> (cur mtime_ns, new
# mtime_ns, rows). Same argument, applied to the reader that actually opens
# files rather than merely counting them — and this one pins the rows, prompts
# included, so it is capped tighter.
_MAX_ROW_MEMOS = 2
_rows_cache: dict[tuple[Path, int], tuple[int, int, list[QueueRow]]] = {}


def _store_memo(cache: dict, key, value, limit: int) -> None:
    """Record `value` under `key`, clearing the cache first if it is full.

    Clear-and-refill rather than LRU eviction: these memos exist to spare a 1Hz
    reader some directory walks, and the only cost of dropping one is the walk
    it would have skipped. A real eviction policy would be more machinery than
    the thing it protects.
    """
    if len(cache) >= limit and key not in cache:
        cache.clear()
    cache[key] = value


def _mtime_ns(directory: Path) -> int:
    """The directory's own mtime, or -1 when it is missing or unreadable — a
    value no real mtime takes, so a directory appearing later busts the memo."""
    try:
        return directory.stat().st_mtime_ns
    except OSError:
        return -1


def _count(directory: Path, pattern: str) -> int:
    """Number of entries matching `pattern`. A missing/unreadable directory is
    zero, never an error."""
    try:
        return sum(1 for _ in directory.glob(pattern))
    except OSError:
        return 0


def _count_memoized(directory: Path, pattern: str) -> int:
    """`_count`, recomputed only when the directory's own mtime moved."""
    key = (directory, pattern)
    try:
        mtime_ns = directory.stat().st_mtime_ns
    except OSError:
        _archive_count_cache.pop(key, None)
        return 0
    cached = _archive_count_cache.get(key)
    if cached is not None and cached[0] == mtime_ns:
        return cached[1]
    count = _count(directory, pattern)
    _store_memo(_archive_count_cache, key, (mtime_ns, count), _MAX_COUNT_MEMOS)
    return count


def _enqueued_at(job_id: str) -> datetime | None:
    """When the id was minted, read out of the id itself.

    Producers build ids as `f"{time.time_ns()}-{uuid4().hex[:8]}"` (see
    `jobs/cli.py:_cmd_enqueue`), so the enqueue time is already in the name: no
    `stat()` syscall, and unlike a file mtime it survives a copy or a `touch`.
    An id that does not carry one yields None rather than raising.
    """
    head, _, _ = job_id.partition("-")
    try:
        ns = int(head)
    except ValueError:
        return None
    if ns <= 0:
        return None
    try:
        return datetime.fromtimestamp(ns / 1_000_000_000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


def _read_row_fields(path: Path) -> tuple[str | None, dict, datetime | None]:
    """The job's prompt head, its origin, and its `available_at`, from one read.

    ``(None, {}, None)`` if the file vanished (claimed mid-read) or does not
    parse — each field degrades on its own, so a hand-mangled record costs one
    cell rather than the whole listing.

    The prompt is truncated here rather than at render time: the row it lands in
    is memoized for as long as the queue holds still, so returning the whole
    string pins every queued prompt in the observing process — and a prompt has
    no size limit, being whatever somebody typed or pasted into a chat message.
    The origin is small, flat, and the only thing a caller can filter a listing
    by, so it is carried whole.
    """
    try:
        data = _loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError, OverflowError):
        return None, {}, None
    if not isinstance(data, dict):
        return None, {}, None
    prompt = data.get("prompt")
    origin = data.get("origin")
    raw_available = data.get("available_at")
    try:
        available = (
            datetime.fromisoformat(raw_available)
            if isinstance(raw_available, str)
            else None
        )
    except ValueError:
        available = None
    return (
        prompt[:PROMPT_PREVIEW_LIMIT] if isinstance(prompt, str) else None,
        origin if isinstance(origin, dict) else {},
        available,
    )


def read_job_prompt(root: Path, job_id: str) -> str | None:
    """One unfinished job's prompt in full, read on demand.

    `read_queue_rows` cuts every row's prompt at `PROMPT_PREVIEW_LIMIT`,
    because the listing it returns is memoized and would otherwise pin every
    queued prompt in the observing process. A reader that wants one job's
    prompt whole asks here instead and pays one file read for the one job it
    is looking at.

    None when the job is no longer queued or running — it finished, or the
    worker claimed it between the listing and this read — and when the record
    does not parse. Same contract as the listing: a read never fails its
    caller.
    """
    for directory in (root / "cur", root / "new"):
        try:
            paths = sorted(directory.glob(f"{job_id}*.json"))
        except OSError:
            continue
        for path in paths:
            # The glob is a prefix match, so a longer id starting with this one
            # would answer for it. The filename parse is the exact test.
            if job_id_from_filename(path.name) != job_id:
                continue
            try:
                data = _loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError, RecursionError, OverflowError):
                return None
            prompt = data.get("prompt") if isinstance(data, dict) else None
            return prompt if isinstance(prompt, str) else None
    return None


def read_queue_depth(root: Path) -> QueueDepth:
    """Count each stage of the maildir at `root` without touching it.

    `done` counts `*.result.json`, not `*.json`: `complete()` writes both
    `<id>.result.json` and `<id>.json` into `done/`, so counting `*.json` would
    report every finished job twice. The result file is the one written first
    and unconditionally, so it is the marker that a job finished exactly once.
    """
    return QueueDepth(
        new=_count(root / "new", "*.json"),
        running=_count(root / "cur", "*.json"),
        done=_count_memoized(root / "done", "*.result.json"),
        failed=_count_memoized(root / "failed", "*.json"),
    )


def read_queue_rows(root: Path, limit: int = DEFAULT_ROW_LIMIT) -> list[QueueRow]:
    """The unfinished jobs at `root`, in-flight first then queued, oldest first.

    Memoized on the `cur/` and `new/` mtimes, by the same argument as the
    archive counts above — and for a stronger reason: a row costs a file open
    and a `json.loads`, and the 1Hz dashboard refresh reads this whether or not
    the jobs tab is even visible. An idle tick therefore costs two `stat()`s
    instead of up to `limit` file reads. The stamps are sampled *before* the
    scan, so a file landing mid-read invalidates the memo rather than hiding
    behind it.

    Hard-capped at `limit` rows, which bounds the file *reads* — the expensive
    part, and the only unbounded one if left uncapped. (Listing and sorting the
    directories is still O(depth); the cap cannot be applied before the sort
    without losing oldest-first.) Ids are time-sortable, so sorting by filename
    is oldest-first.
    """
    if limit <= 0:
        return []
    cur, new = root / "cur", root / "new"
    key = (root, limit)
    cur_ns, new_ns = _mtime_ns(cur), _mtime_ns(new)
    cached = _rows_cache.get(key)
    if cached is not None and cached[0] == cur_ns and cached[1] == new_ns:
        return cached[2]
    rows = _scan_rows(cur, new, limit)
    _store_memo(_rows_cache, key, (cur_ns, new_ns, rows), _MAX_ROW_MEMOS)
    return rows


def _scan_rows(cur: Path, new: Path, limit: int) -> list[QueueRow]:
    """`read_queue_rows` without the memo.

    Ids are deduplicated, `cur/` winning. The two directories are listed one
    after the other, and the worker can move a file between them in between:
    `claim()` going new→cur just drops a row for one tick, but `recover_stale`
    going cur→new would otherwise return the same id twice — and a caller
    keying rows by id (the TUI's DataTable) raises on the duplicate. The
    contract is that this read never makes its caller fail.
    """
    rows: list[QueueRow] = []
    seen: set[str] = set()
    for directory, in_flight in ((cur, True), (new, False)):
        try:
            paths = sorted(directory.glob("*.json"))
        except OSError:
            continue
        for path in paths:
            if len(rows) >= limit:
                return rows
            job_id = job_id_from_filename(path.name)
            if job_id in seen:
                continue
            seen.add(job_id)
            prompt, origin, available_at = _read_row_fields(path)
            rows.append(
                QueueRow(
                    id=job_id,
                    prompt=prompt,
                    origin=origin,
                    enqueued_at=_enqueued_at(job_id),
                    in_flight=in_flight,
                    available_at=available_at,
                )
            )
    return rows

"""FileInboxQueue: the tamper, quarantine, and failure branches.

The queue file is an authorization credential, so most of these pin what a
forged, replayed, swapped, or half-written file does: it ends in `failed/`
with a dead-letter record, it never runs, and a forged file's origin is never
trusted as a notification target. The rest pin the best-effort I/O branches
(fsync, link fallback, prune races) that must degrade rather than raise.
"""

from __future__ import annotations

import errno
import json
import logging
import os
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly.jobs import file_queue
from claude_on_the_fly.jobs.core import Delivery, Job, Result
from claude_on_the_fly.jobs.file_queue import (
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_RETRY_BACKOFF_S,
    FileInboxQueue,
)
from claude_on_the_fly.jobs.keys import queue_filename

LOGGER = "claude_on_the_fly.jobs.file_queue"
ORIGIN = {"channel": "C1"}


def _queue(tmp_path: Path, **kwargs: Any) -> FileInboxQueue:
    kwargs.setdefault("key_path", tmp_path / "q.key")
    return FileInboxQueue(tmp_path / "jobs", **kwargs)


def _job(job_id: str = "100-a", **fields: Any) -> Job:
    return Job(id=job_id, prompt="do it", origin=dict(ORIGIN), **fields)


def _payload(job_id: str = "100-a", **overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": job_id,
        "prompt": "do it",
        "origin": dict(ORIGIN),
        "key": None,
        "session_key": None,
        "timeout": None,
        "platform": "jobs",
        "profile": None,
        "min_tool_calls": 0,
        "success_marker": None,
        "attempts": 0,
        "available_at": None,
    }
    base.update(overrides)
    return base


def _plant(
    queue: FileInboxQueue,
    directory: str,
    name: str,
    payload: dict[str, Any],
    *,
    sign: bool = True,
) -> Path:
    """Write a payload straight into one maildir subdirectory."""
    queue._ensure_tree()
    path = queue._root / directory / name
    body = queue._sign(payload) if sign else payload
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _failed_names(queue: FileInboxQueue) -> list[str]:
    return sorted(path.name for path in (queue._root / "failed").glob("*.json"))


# --- settings parsing and construction ---------------------------------------


def test_unparseable_numeric_settings_fall_back_to_defaults(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("JOBS_MAX_ATTEMPTS", "many")
    monkeypatch.setenv("JOBS_RETRY_BACKOFF_S", "soon")
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue = _queue(tmp_path)
    assert queue._max_attempts == DEFAULT_MAX_ATTEMPTS
    assert queue._retry_backoff_s == DEFAULT_RETRY_BACKOFF_S
    assert "JOBS_MAX_ATTEMPTS='many' is not an integer" in caplog.text
    assert "JOBS_RETRY_BACKOFF_S='soon' is not a number" in caplog.text


def test_attempt_cap_below_one_is_replaced_by_the_default(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue = _queue(tmp_path, max_attempts=0)
    assert queue._max_attempts == DEFAULT_MAX_ATTEMPTS
    assert "below 1" in caplog.text


# --- best-effort durability helpers ------------------------------------------


def test_fsync_dir_survives_a_directory_it_cannot_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> int:
        raise PermissionError(errno.EACCES, "no")

    with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG, logger=LOGGER):
        patch.setattr(file_queue.os, "open", refuse)
        file_queue._fsync_dir(tmp_path)
    assert "could not open" in caplog.text


def test_fsync_dir_survives_a_filesystem_that_refuses_directory_fsync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    closed: list[int] = []
    real_close = os.close

    def refuse(_fd: int) -> None:
        raise OSError(errno.EINVAL, "no directory fsync")

    def tracking_close(fd: int) -> None:
        closed.append(fd)
        real_close(fd)

    with monkeypatch.context() as patch, caplog.at_level(logging.DEBUG, logger=LOGGER):
        patch.setattr(file_queue.os, "fsync", refuse)
        patch.setattr(file_queue.os, "close", tracking_close)
        file_queue._fsync_dir(tmp_path)
    assert "could not fsync directory" in caplog.text
    assert len(closed) == 1  # the descriptor is released even when fsync fails


def test_failed_stage_leaves_no_staging_file_behind(tmp_path: Path) -> None:
    staging = tmp_path / "stage"
    staging.mkdir()
    with pytest.raises(FileNotFoundError):
        file_queue._stage_and_replace(staging, tmp_path / "absent" / "x.json", b"x")
    assert list(staging.iterdir()) == []


def test_interrupt_during_stage_removes_the_staging_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cleanup is `except BaseException`: a Ctrl-C mid-write must not leave
    a half-written `.stage-*` file in tmp/."""
    staging = tmp_path / "stage"
    staging.mkdir()

    def interrupt(*_args: Any, **_kwargs: Any) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(file_queue.os, "replace", interrupt)
        with pytest.raises(KeyboardInterrupt):
            file_queue._stage_and_replace(staging, tmp_path / "x.json", b"x")
    assert list(staging.iterdir()) == []
    assert not (tmp_path / "x.json").exists()


# --- strict parsing -----------------------------------------------------------


def test_optional_accepts_none_and_listed_types_but_never_a_bool_as_number() -> None:
    assert file_queue._optional(None, int)
    assert file_queue._optional(3, int, float)
    assert not file_queue._optional("3", int, float)
    assert not file_queue._optional(True, int, float)
    assert file_queue._optional(True, bool)


def test_loads_refuses_non_finite_constants() -> None:
    with pytest.raises(ValueError, match="invalid JSON constant NaN"):
        file_queue._loads('{"timeout": NaN}')


def test_loads_turns_deep_nesting_into_a_value_error() -> None:
    """RecursionError escaped every claim/count/load path once, so one poison
    file crashed the worker loop instead of being quarantined."""
    text = "[" * 200_000 + "]" * 200_000
    with pytest.raises(ValueError, match="nested too deeply"):
        file_queue._loads(text)


def test_canonical_refuses_a_payload_nested_too_deeply() -> None:
    deep: list[Any] = []
    for _ in range(100_000):
        deep = [deep]
    with pytest.raises(ValueError, match="nested too deeply"):
        FileInboxQueue._canonical({"x": deep})


@pytest.mark.parametrize(
    "value",
    ["", "   ", "x" * 513, "a\x00b", "a\x7fb", "ok/@schedule", "@schedule", 5],
)
def test_valid_key_text_refuses_unusable_keys(value: object) -> None:
    assert not file_queue._valid_key_text(value)


def test_valid_key_text_accepts_ordinary_keys() -> None:
    assert file_queue._valid_key_text(None)
    assert file_queue._valid_key_text("jira/ACE-1")
    assert file_queue._valid_key_text("x" * 512)


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"prompt": 5}, "prompt is not a string"),
        ({"origin": ["C1"]}, "origin is not a mapping"),
        ({"session_key": ""}, "session_key"),
        ({"session_key": "a\x01b"}, "session_key"),
        ({"profile": ""}, "profile"),
        ({"profile": 5}, "profile"),
        ({"profile": "p" * 129}, "profile"),
        ({"profile": "a\nb"}, "profile"),
        ({"attempts": "3"}, "attempts"),
        ({"attempts": True}, "attempts"),
        ({"attempts": -1}, "attempts"),
        ({"attempts": 10_001}, "attempts"),
        ({"success_marker": "two\nlines"}, "success_marker"),
        ({"success_marker": "   "}, "success_marker"),
        ({"available_at": datetime.now(UTC)}, "available_at"),
        ({"available_at": "2030-01-01T00:00:00"}, "available_at"),
    ],
)
def test_enqueue_refuses_a_job_with_a_bad_field(
    tmp_path: Path, fields: dict[str, Any], expected: str
) -> None:
    queue = _queue(tmp_path)
    with pytest.raises(ValueError, match=expected):
        queue.enqueue(replace(_job(), **fields))
    # Refused at the producer: nothing was written, not even the tree.
    assert not (tmp_path / "jobs").exists()


# --- poison payload fields that pass the signature ---------------------------


@pytest.mark.parametrize(
    "available_at",
    [5, "2030-01-01T00:00:00+00:00"],
    ids=["not-a-string", "carries-an-offset"],
)
def test_a_signed_job_with_an_unusable_available_at_is_poison(
    tmp_path: Path, available_at: object
) -> None:
    """A silently ignored "not before" would run early, which is the one
    failure the field exists to prevent. A valid signature does not rescue it."""
    queue = _queue(tmp_path)
    _plant(queue, "new", "100-a.json", _payload(available_at=available_at))
    assert queue.claim() is None
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.job_id == "100-a"
    assert letter.origin == ORIGIN  # authenticated, so its origin is trusted
    assert "poison job file" in letter.result.text
    assert "was quarantined" in letter.result.text


def test_a_signed_job_missing_a_required_field_is_poison(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    payload = _payload()
    del payload["prompt"]
    path = _plant(queue, "cur", "100-a.json", payload)
    assert queue.recover_stale(None) == 0
    assert not path.exists()
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert "poison job file" in letter.result.text


def test_a_signed_job_under_the_wrong_filename_is_not_recovered(
    tmp_path: Path,
) -> None:
    """Recovery goes straight to `_load`, so the filename binding must hold
    there too: a signed payload copied under another name is not that job."""
    queue = _queue(tmp_path)
    _plant(queue, "cur", "200-b.json", _payload("100-a"))
    assert queue.recover_stale(None) == 0
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []
    assert _failed_names(queue) == ["200-b.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.job_id == "100-a"  # the payload's own id, authenticated


@pytest.mark.parametrize(
    "fields",
    [{"attempts": "3"}, {"timeout": -5}, {"min_tool_calls": -1}, {"platform": "a/b"}],
)
def test_a_signed_job_with_a_malformed_field_is_not_recovered(
    tmp_path: Path, fields: dict[str, Any]
) -> None:
    queue = _queue(tmp_path)
    _plant(queue, "cur", "100-a.json", _payload(**fields))
    assert queue.recover_stale(None) == 0
    assert _failed_names(queue) == ["100-a.json"]


# --- signing key --------------------------------------------------------------


def test_an_unreadable_key_file_refuses_to_sign(tmp_path: Path) -> None:
    key_dir = tmp_path / "keydir"
    key_dir.mkdir()
    queue = _queue(tmp_path, key_path=key_dir)
    with pytest.raises(RuntimeError, match="cannot read queue signing key"):
        queue.enqueue(_job())
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []


def test_a_truncated_key_file_is_refused_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_path = tmp_path / "q.key"
    key_path.write_bytes(b"abcd")
    monkeypatch.setattr(file_queue, "_KEY_WAIT_S", 0.0)
    queue = _queue(tmp_path)
    with pytest.raises(RuntimeError, match="need at least 16"):
        queue.enqueue(_job())
    assert key_path.read_bytes() == b"abcd"  # never silently regenerated


def test_key_creation_retries_when_the_winning_creator_vanishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two producers racing on first use: the loser sees EEXIST, finds no key
    (an operator removed it mid-race), and mints once more."""
    key_path = tmp_path / "q.key"
    real_open = os.open
    refused: list[str] = []

    def flaky_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == key_path and flags & os.O_EXCL and not refused:
            refused.append(str(path))
            raise FileExistsError(errno.EEXIST, "raced")
        return real_open(path, flags, *args, **kwargs)

    queue = _queue(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(file_queue.os, "open", flaky_open)
        queue.enqueue(_job())
    assert refused
    assert len(key_path.read_bytes()) == 32
    claimed = _queue(tmp_path).claim()
    assert claimed is not None and claimed.id == "100-a"


def test_a_key_whose_mode_cannot_be_fixed_still_signs_and_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    key_path = tmp_path / "q.key"
    key_path.write_bytes(os.urandom(32))
    key_path.chmod(0o644)

    def refuse(self: Path, *_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(errno.EPERM, "read-only filesystem")

    queue = _queue(tmp_path)
    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        patch.setattr(Path, "chmod", refuse)
        queue.enqueue(_job())
    assert "could not check permissions" in caplog.text
    assert _queue(tmp_path).claim() is not None


# --- authentication classification -------------------------------------------


@pytest.mark.parametrize("data", [None, [], "text", 5])
def test_a_payload_that_is_not_a_mapping_is_invalid(
    tmp_path: Path, data: object
) -> None:
    assert _queue(tmp_path)._auth_status(data) == "invalid"


def test_an_unsigned_payload_claiming_to_be_consumed_is_invalid(
    tmp_path: Path,
) -> None:
    """Nothing legitimate writes that shape, so it is not a legacy job either."""
    queue = _queue(tmp_path)
    assert queue._auth_status({"id": "x", "consumed": True}) == "invalid"
    assert queue._auth_status({"id": "x"}) == "unsigned"


@pytest.mark.parametrize("sig", [123, "no-prefix", "v2:abcd"])
def test_a_signature_that_is_not_ours_is_invalid(tmp_path: Path, sig: object) -> None:
    queue = _queue(tmp_path)
    queue.enqueue(_job())  # make sure a key exists
    assert queue._auth_status({"id": "x", "sig": sig}) == "invalid"


def test_a_signature_cannot_verify_without_a_key_and_does_not_mint_one(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path, key_path=tmp_path / "absent.key")
    assert queue._auth_status({"id": "x", "sig": "v1:" + "0" * 64}) == "invalid"
    assert not (tmp_path / "absent.key").exists()


def test_a_payload_that_cannot_be_canonicalised_is_invalid(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    queue.enqueue(_job())
    body = {"id": "x", "n": float("nan"), "sig": "v1:" + "0" * 64}
    assert queue._auth_status(body) == "invalid"


def test_require_signed_constructor_override_beats_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COTF_JOBS_REQUIRE_SIGNED", "false")
    assert _queue(tmp_path, require_signed=True)._require_signed() is True
    monkeypatch.setenv("COTF_JOBS_REQUIRE_SIGNED", "true")
    assert _queue(tmp_path, require_signed=False)._require_signed() is False


def test_migration_mode_runs_a_legacy_file_and_resigns_it_at_claim(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path, require_signed=False)
    path = _plant(queue, "new", "100-a.json", _payload(), sign=False)
    claimed = queue.claim()
    assert claimed is not None and claimed.id == "100-a"
    on_disk = json.loads((tmp_path / "jobs" / "cur" / path.name).read_text())
    assert on_disk["sig"].startswith("v1:")
    assert on_disk["attempts"] == 1
    # A later strict queue accepts the re-signed file.
    assert _queue(tmp_path, require_signed=True).recover_stale(None) == 1


def test_a_signed_file_is_quarantined_even_in_migration_mode_when_tampered(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path, require_signed=False)
    path = _plant(queue, "new", "100-a.json", _payload())
    tampered = json.loads(path.read_text())
    tampered["prompt"] = "something else"
    path.write_text(json.dumps(tampered))
    assert queue.claim() is None
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.origin == {}  # a forged file's origin is never notified


@pytest.mark.parametrize(
    ("payload", "name", "expected"),
    [
        (["not", "a", "dict"], "100-a.json", False),
        ({"id": 5, "key": None}, "5.json", False),
        ({"id": "../etc", "key": None}, "../etc.json", False),
        ({"id": "100-a", "key": 5}, "100-a.json", False),
        ({"id": "100-a", "key": None}, "100-a.json", True),
        ({"id": "100-a", "key": None}, "100-b.json", False),
        ({"id": "100-a", "key": "e/i"}, "100-a.json", False),
        ({"id": "100-a", "key": "e/i"}, queue_filename("100-a", "e/i"), True),
    ],
)
def test_filename_must_reproduce_from_payload_id_and_key(
    payload: object, name: str, expected: bool
) -> None:
    assert FileInboxQueue._filename_bound(payload, name) is expected


def test_a_symlink_swapped_in_after_the_directory_check_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The TOCTOU the second check exists for: the path was a real directory at
    the first look and a symlink by the second."""
    seen: dict[Path, int] = {}

    def flaky(path: Path) -> bool:
        seen[path] = seen.get(path, 0) + 1
        return seen[path] > 1

    queue = _queue(tmp_path)
    monkeypatch.setattr(file_queue, "_is_symlink", flaky)
    with pytest.raises(RuntimeError, match="is not a directory"):
        queue._ensure_tree()


# --- count_unfinished --------------------------------------------------------


def _keyed(queue: FileInboxQueue, job_id: str = "100-a") -> str:
    queue.enqueue(_job(job_id, key="entry/item"))
    return queue_filename(job_id, "entry/item")


def test_count_unfinished_survives_an_unlistable_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    _keyed(queue, "100-a")
    _keyed(queue, "200-b")
    assert queue.claim() is not None  # 100-a is now in cur/
    real_glob = Path.glob

    def glob(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == queue._new:
            raise PermissionError(errno.EACCES, "no")
        return real_glob(self, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", glob)
    assert queue.count_unfinished("entry") == 1  # cur/ only; new/ reads as empty


def test_count_unfinished_does_not_count_a_symlinked_file(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    name = _keyed(queue)
    real = tmp_path / "jobs" / "new" / name
    elsewhere = tmp_path / "elsewhere.json"
    elsewhere.write_bytes(real.read_bytes())
    real.unlink()
    real.symlink_to(elsewhere)
    assert queue.count_unfinished("entry", "item") == 0


def test_count_unfinished_does_not_count_an_unreadable_file(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    name = _keyed(queue)
    (tmp_path / "jobs" / "new" / name).write_text("{not json")
    assert queue.count_unfinished("entry") == 0


def test_count_unfinished_with_a_broken_key_stops_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A broken key file must not crash producer admission."""
    queue = _queue(tmp_path)
    _keyed(queue)
    key_dir = tmp_path / "keydir"
    key_dir.mkdir()
    blind = _queue(tmp_path, key_path=key_dir)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        assert blind.count_unfinished("entry") == 0
    assert "count_unfinished cannot verify" in caplog.text


# --- claim: link fallback and duplicate defence ------------------------------


def _no_hardlinks(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise PermissionError(errno.EPERM, "hard links not supported")

    monkeypatch.setattr(file_queue.os, "link", refuse)


def test_claim_falls_back_to_rename_without_hardlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    queue.enqueue(_job())
    _no_hardlinks(monkeypatch)
    claimed = queue.claim()
    assert claimed is not None and claimed.attempts == 1
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []
    assert [p.name for p in (tmp_path / "jobs" / "cur").glob("*.json")] == [
        "100-a.json"
    ]


def test_claim_without_hardlinks_still_refuses_to_overwrite_an_in_flight_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    queue.enqueue(_job())
    in_flight = tmp_path / "jobs" / "cur" / "100-a.json"
    in_flight.write_text("in flight")
    _no_hardlinks(monkeypatch)
    assert queue.claim() is None
    assert in_flight.read_text() == "in flight"  # not overwritten
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert "duplicate of an in-flight job" in letter.result.text


def test_claim_without_hardlinks_loses_the_race_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    queue.enqueue(_job())
    _no_hardlinks(monkeypatch)

    def gone(*_args: Any, **_kwargs: Any) -> None:
        raise FileNotFoundError(errno.ENOENT, "claimed elsewhere")

    monkeypatch.setattr(file_queue.os, "rename", gone)
    assert queue.claim() is None
    assert queue.drain_dead_letters() == []  # a lost race is not poison


def test_a_new_copy_that_cannot_be_unlinked_is_quarantined_as_a_duplicate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Link succeeded, unlink of the new/ copy failed: the file is in both
    directories. The claim still returns the job, and the next claim must
    refuse the leftover copy rather than run the job twice."""
    queue = _queue(tmp_path)
    queue.enqueue(_job())
    new_dir = queue._new
    real_unlink = Path.unlink

    def unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self.parent == new_dir:
            raise PermissionError(errno.EACCES, "no")
        real_unlink(self, *args, **kwargs)

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        patch.setattr(Path, "unlink", unlink)
        claimed = queue.claim()
    assert claimed is not None
    assert "could not unlink new/ copy" in caplog.text
    assert (new_dir / "100-a.json").exists()
    assert queue.claim() is None
    assert _failed_names(queue) == ["100-a.json"]


# --- re-signing is gated by a re-read ----------------------------------------


def test_exhausted_attempts_are_dead_lettered_at_claim(tmp_path: Path) -> None:
    queue = _queue(tmp_path, max_attempts=2)
    queue.enqueue(_job(attempts=2))
    assert queue.claim() is None
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.job_id == "100-a"
    assert letter.origin == ORIGIN
    assert not letter.result.ok
    assert "gave up after 2 attempt(s) (limit 2)" in letter.result.text


def test_attempt_stamp_refuses_a_file_whose_count_changed_since_load(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path)
    path = _plant(queue, "cur", "100-a.json", _payload(attempts=1))
    loaded = _job(attempts=0)  # what _load saw before the file was rewritten
    assert queue._stamp_attempt(path, loaded) is None
    assert not path.exists()
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.origin == ORIGIN  # taken from the authenticated Job
    assert "attempt count changed" in letter.result.text


def _claimed(queue: FileInboxQueue, **fields: Any) -> Job:
    queue.enqueue(_job(**fields))
    job = queue.claim()
    assert job is not None
    return job


def test_requeue_refuses_a_file_swapped_for_a_symlink(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    job = _claimed(queue)
    cur = tmp_path / "jobs" / "cur" / "100-a.json"
    decoy = tmp_path / "decoy.json"
    decoy.write_bytes(cur.read_bytes())
    cur.unlink()
    cur.symlink_to(decoy)
    assert queue.requeue(job) is False
    assert decoy.exists()  # the symlink target is never touched
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []
    (letter,) = queue.drain_dead_letters()
    assert "job file became a symlink" in letter.result.text


def test_requeue_refuses_a_file_replaced_by_a_non_object(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    job = _claimed(queue)
    (tmp_path / "jobs" / "cur" / "100-a.json").write_text("[1, 2]")
    assert queue.requeue(job) is False
    (letter,) = queue.drain_dead_letters()
    assert "job payload is not an object" in letter.result.text
    assert _failed_names(queue) == ["100-a.json"]


def test_requeue_refuses_a_copy_planted_in_new(tmp_path: Path) -> None:
    """`os.replace` would overwrite it and reset its stamped attempts; the
    link-or-fail move refuses instead, and both files end in failed/."""
    queue = _queue(tmp_path)
    job = _claimed(queue)
    planted = tmp_path / "jobs" / "new" / "100-a.json"
    planted.write_text("planted")
    assert queue.requeue(job) is False
    assert not planted.exists()
    assert list((tmp_path / "jobs" / "cur").glob("*.json")) == []
    assert len(_failed_names(queue)) == 2
    (letter,) = queue.drain_dead_letters()
    assert "a copy already exists in new/" in letter.result.text


def test_requeue_without_hardlinks_falls_back_to_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    job = _claimed(queue)
    _no_hardlinks(monkeypatch)
    assert queue.requeue(job) is True
    assert not (tmp_path / "jobs" / "cur" / "100-a.json").exists()
    requeued = json.loads((tmp_path / "jobs" / "new" / "100-a.json").read_text())
    assert requeued["available_at"] is not None  # the backoff rode along


def test_requeue_without_hardlinks_still_refuses_a_planted_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    job = _claimed(queue)
    (tmp_path / "jobs" / "new" / "100-a.json").write_text("planted")
    _no_hardlinks(monkeypatch)
    assert queue.requeue(job) is False
    (letter,) = queue.drain_dead_letters()
    assert "a copy already exists in new/" in letter.result.text


def test_dead_letter_backlog_is_bounded_and_deduplicated(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _queue(tmp_path)

    def letter(job_id: str) -> Delivery:
        return Delivery(job_id=job_id, origin={}, result=Result(ok=False, text="x"))

    queue._record_dead_letter(letter("same"))
    queue._record_dead_letter(letter("same"))
    assert [item.job_id for item in queue.drain_dead_letters()] == ["same"]

    with caplog.at_level(logging.ERROR, logger=LOGGER):
        for index in range(file_queue._MAX_DEAD_LETTERS + 5):
            queue._record_dead_letter(letter(f"job-{index}"))
    drained = queue.drain_dead_letters()
    assert len(drained) == file_queue._MAX_DEAD_LETTERS
    assert drained[0].job_id == "job-0"  # oldest kept, overflow dropped
    assert "dead-letter backlog full" in caplog.text


# --- complete ----------------------------------------------------------------


def test_complete_refuses_an_unsafe_job_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _queue(tmp_path)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.complete(_job("../evil"), Result(ok=True, text="x"))
    assert "unsafe job id" in caplog.text
    assert not (tmp_path / "jobs").exists()
    assert not (tmp_path / "evil.result.json").exists()


def test_complete_with_an_unsigned_result_is_loud_and_not_redelivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A signing failure must not lose the completion record, but an unsigned
    result must not redeliver while signatures are required."""
    queue = _queue(tmp_path)
    job = _claimed(queue)

    def broken(_payload: dict) -> dict:
        raise RuntimeError("key is gone")

    monkeypatch.setattr(queue, "_sign", broken)
    with caplog.at_level(logging.ERROR, logger=LOGGER):
        queue.complete(job, Result(ok=True, text="the answer"))
    assert "could not sign result for 100-a" in caplog.text
    assert "could not sign archive for 100-a" in caplog.text
    done = tmp_path / "jobs" / "done"
    result = json.loads((done / "100-a.result.json").read_text())
    archive = json.loads((done / "100-a.json").read_text())
    assert result["text"] == "the answer" and "sig" not in result
    assert archive["consumed"] is True and "sig" not in archive
    assert not (tmp_path / "jobs" / "cur" / "100-a.json").exists()
    assert queue.undelivered() == []


def test_complete_survives_a_cur_file_it_cannot_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _queue(tmp_path)
    job = _claimed(queue)
    cur = tmp_path / "jobs" / "cur" / "100-a.json"
    real_unlink = Path.unlink

    def unlink(self: Path, *args: Any, **kwargs: Any) -> None:
        if self == cur:
            raise PermissionError(errno.EACCES, "no")
        real_unlink(self, *args, **kwargs)

    with (
        monkeypatch.context() as patch,
        caplog.at_level(logging.WARNING, logger=LOGGER),
    ):
        patch.setattr(Path, "unlink", unlink)
        queue.complete(job, Result(ok=True, text="done"))
    assert "could not remove 100-a from cur/" in caplog.text
    assert (tmp_path / "jobs" / "done" / "100-a.result.json").is_file()


def test_complete_writes_a_tombstone_when_the_cur_file_no_longer_verifies(
    tmp_path: Path,
) -> None:
    """The file in cur/ is signed and valid, but binds to a different name: it
    is not laundered into the archive."""
    queue = _queue(tmp_path)
    job = _claimed(queue)
    cur = tmp_path / "jobs" / "cur" / "100-a.json"
    cur.write_text(json.dumps(queue._sign(_payload("100-a", key="e/i"))))
    queue.complete(job, Result(ok=True, text="done"))
    archive = json.loads((tmp_path / "jobs" / "done" / "100-a.json").read_text())
    assert archive["tombstone"] is True and archive["consumed"] is True
    assert not cur.exists()
    assert archive["key"] is None  # built from the loaded job, not the swapped file


# --- prune races -------------------------------------------------------------


def _aged(directory: Path, name: str, age_s: float) -> Path:
    path = directory / name
    path.write_text("{}")
    stamp = path.stat().st_mtime - age_s
    os.utime(path, (stamp, stamp))
    return path


def test_prune_of_a_missing_directory_is_a_no_op(tmp_path: Path) -> None:
    FileInboxQueue._prune_dir(tmp_path / "absent", 1.0, 1)


def test_prune_skips_a_file_whose_stat_fails_at_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    unreadable = _aged(tmp_path, "a.json", 100)
    stale = _aged(tmp_path, "b.json", 100)
    real_lstat = Path.lstat

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == unreadable:
            raise OSError(errno.EIO, "io")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    FileInboxQueue._prune_dir(tmp_path, 10.0, 0)
    assert unreadable.exists()
    assert not stale.exists()


def test_prune_keeps_a_file_whose_stat_fails_before_the_unlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stale = _aged(tmp_path, "a.json", 100)
    real_lstat = Path.lstat
    calls = {"n": 0}

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == stale:
            calls["n"] += 1
            if calls["n"] > 1:
                raise OSError(errno.EIO, "io")
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    FileInboxQueue._prune_dir(tmp_path, 10.0, 0)
    assert stale.exists()


def test_prune_never_deletes_a_file_replaced_since_the_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A fresh completion archived over an old name between scan and unlink is
    not the stale file the scan judged."""
    stale = _aged(tmp_path, "a.json", 100)
    successor = tmp_path / "successor.tmp"
    successor.write_text('{"fresh": true}')
    real_lstat = Path.lstat
    calls = {"n": 0}

    def lstat(self: Path, *args: Any, **kwargs: Any) -> os.stat_result:
        if self == stale:
            calls["n"] += 1
            if calls["n"] == 2:
                os.replace(successor, stale)
        return real_lstat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    FileInboxQueue._prune_dir(tmp_path, 10.0, 0)
    assert json.loads(stale.read_text()) == {"fresh": True}


# --- delivery ----------------------------------------------------------------


def test_mark_delivered_refuses_an_unsafe_job_id(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _queue(tmp_path)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        queue.mark_delivered("../evil")
    assert "unsafe job id" in caplog.text
    assert not (tmp_path / "jobs").exists()


def test_undelivered_ignores_an_unsafe_or_symlinked_result_file(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = _queue(tmp_path)
    queue._ensure_tree()
    done = tmp_path / "jobs" / "done"
    (done / "has space.result.json").write_text("{}")
    target = tmp_path / "target.json"
    target.write_text("{}")
    (done / "100-a.result.json").symlink_to(target)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert queue.undelivered() == []
    assert "ignoring unsafe/symlinked result file has space.result.json" in caplog.text
    assert "ignoring unsafe/symlinked result file 100-a.result.json" in caplog.text


def _completed(queue: FileInboxQueue, text: str = "hi") -> tuple[Path, Path]:
    """Complete job 100-a; return its (result file, archived job file)."""
    queue.complete(_claimed(queue), Result(ok=True, text=text))
    done = queue._root / "done"
    return done / "100-a.result.json", done / "100-a.json"


def _resign_result(queue: FileInboxQueue, result_path: Path, **changes: Any) -> None:
    body = json.loads(result_path.read_text())
    body.pop("sig")
    body.update(changes)
    result_path.write_text(json.dumps(queue._sign(body)))


def _symlink_archive(queue: FileInboxQueue, _result: Path, archive: Path) -> None:
    decoy = archive.parent.parent / "decoy.json"
    decoy.write_bytes(archive.read_bytes())
    archive.unlink()
    archive.symlink_to(decoy)


def _result_not_object(queue: FileInboxQueue, result: Path, _archive: Path) -> None:
    result.write_text("[1]")


def _archive_origin_not_mapping(
    queue: FileInboxQueue, _result: Path, archive: Path
) -> None:
    archive.write_text(json.dumps({"id": "100-a", "origin": "C1"}))


def _archive_bad_signature(queue: FileInboxQueue, _result: Path, archive: Path) -> None:
    archive.write_text(
        json.dumps({"id": "100-a", "origin": dict(ORIGIN), "sig": "v1:" + "0" * 64})
    )


def _result_wrong_id(queue: FileInboxQueue, result: Path, _archive: Path) -> None:
    _resign_result(queue, result, id="200-b")


def _result_other_origin(queue: FileInboxQueue, result: Path, _archive: Path) -> None:
    _resign_result(queue, result, origin={"channel": "ATTACKER"})


def _result_wrong_types(queue: FileInboxQueue, result: Path, _archive: Path) -> None:
    _resign_result(queue, result, ok="yes")


def _result_bad_usage(queue: FileInboxQueue, result: Path, _archive: Path) -> None:
    _resign_result(queue, result, usage=[1, 2])


@pytest.mark.parametrize(
    ("tamper", "reason"),
    [
        (_symlink_archive, "archived job file is a symlink"),
        (_result_not_object, "result/job archive is not an object"),
        (_archive_origin_not_mapping, "archived job origin is not a mapping"),
        (_archive_bad_signature, "archived job signature check failed"),
        (_result_wrong_id, "result id does not match its filename"),
        (_result_other_origin, "result origin disagrees with archived job"),
        (_result_wrong_types, "result ok/text have wrong types"),
        (_result_bad_usage, "result usage is not a mapping"),
    ],
)
def test_a_tampered_result_is_never_redelivered(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    tamper: Any,
    reason: str,
) -> None:
    queue = _queue(tmp_path)
    result, archive = _completed(queue)
    assert [d.job_id for d in queue.undelivered()] == ["100-a"]  # sane before
    tamper(queue, result, archive)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        assert queue.undelivered() == []
    assert f"cannot redeliver 100-a: {reason}" in caplog.text


# --- recovery and quarantine -------------------------------------------------


def test_recover_stale_quarantines_an_unparseable_file(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    queue._ensure_tree()
    (tmp_path / "jobs" / "cur" / "100-a.json").write_text("{truncated")
    assert queue.recover_stale(None) == 0
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert "unparseable job file" in letter.result.text
    assert letter.origin == {}


def test_recover_stale_quarantines_a_symlinked_file_without_touching_its_target(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path)
    queue._ensure_tree()
    target = tmp_path / "target.json"
    target.write_text("secret")
    (tmp_path / "jobs" / "cur" / "100-a.json").symlink_to(target)
    assert queue.recover_stale(None) == 0
    assert target.read_text() == "secret"
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert "job file is a symlink" in letter.result.text


def test_recover_stale_quarantines_a_forged_signature_with_no_origin(
    tmp_path: Path,
) -> None:
    queue = _queue(tmp_path)
    path = _plant(queue, "cur", "100-a.json", _payload())
    forged = json.loads(path.read_text())
    forged["prompt"] = "exfiltrate"
    path.write_text(json.dumps(forged))
    assert queue.recover_stale(None) == 0
    assert _failed_names(queue) == ["100-a.json"]
    (letter,) = queue.drain_dead_letters()
    assert letter.origin == {}  # attacker-chosen, so never a notification target
    assert "signature or consumed-marker check failed" in letter.result.text


def test_recover_stale_refuses_a_consumed_archive_copied_back(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    _result, archive = _completed(queue)
    (tmp_path / "jobs" / "cur" / "100-a.json").write_bytes(archive.read_bytes())
    assert queue.recover_stale(None) == 0
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []
    assert _failed_names(queue) == ["100-a.json"]


# --- quarantine internals ----------------------------------------------------


def _poison(queue: FileInboxQueue, name: str) -> Path:
    queue._ensure_tree()
    path = queue._root / "cur" / name
    path.write_text("{truncated")
    return path


def test_failed_directory_is_bounded_when_poison_floods_in(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(file_queue, "FAILED_MAX_FILES", 2)
    queue = _queue(tmp_path)
    for index in range(4):
        queue._quarantine(_poison(queue, f"{index}00-a.json"))
    assert len(_failed_names(queue)) == 2


def test_quarantine_still_records_when_failed_cannot_be_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    queue = _queue(tmp_path)
    path = _poison(queue, "100-a.json")
    real_glob = Path.glob

    def glob(self: Path, *args: Any, **kwargs: Any) -> Any:
        if self == queue._failed:
            raise PermissionError(errno.EACCES, "no")
        return real_glob(self, *args, **kwargs)

    monkeypatch.setattr(Path, "glob", glob)
    queue._quarantine(path)
    assert (tmp_path / "jobs" / "failed" / "100-a.json").is_file()
    assert [d.job_id for d in queue.drain_dead_letters()] == ["100-a"]


def test_quarantine_does_not_trust_an_origin_when_the_key_is_unreadable(
    tmp_path: Path,
) -> None:
    key_dir = tmp_path / "keydir"
    key_dir.mkdir()
    queue = _queue(tmp_path, key_path=key_dir)
    path = _poison(queue, "100-a.json")
    data = {"id": "100-a", "sig": "v1:" + "0" * 64, "origin": {"channel": "C1"}}
    queue._quarantine(path, data=data)
    (letter,) = queue.drain_dead_letters()
    assert letter.origin == {}
    assert letter.job_id == "100-a"


def test_quarantine_names_an_unsafe_filename_generically(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    path = _poison(queue, "has space.json")
    queue._quarantine(path)
    (letter,) = queue.drain_dead_letters()
    assert letter.job_id == "quarantined"
    assert "has space.json" in letter.result.text


def test_repeat_poison_keeps_its_evidence_under_a_unique_name(tmp_path: Path) -> None:
    queue = _queue(tmp_path)
    queue._quarantine(_poison(queue, "100-a.json"))
    queue._quarantine(_poison(queue, "100-a.json"))
    names = _failed_names(queue)
    assert len(names) == 2 and "100-a.json" in names


def test_available_at_in_the_future_is_still_parked_not_quarantined(
    tmp_path: Path,
) -> None:
    """Counterpart of the poison cases: a well-formed future timestamp waits."""
    queue = _queue(tmp_path)
    later = (datetime.now() + timedelta(hours=1)).isoformat(timespec="seconds")
    _plant(queue, "new", "100-a.json", _payload(available_at=later))
    assert queue.claim() is None
    assert queue.drain_dead_letters() == []
    assert (tmp_path / "jobs" / "new" / "100-a.json").is_file()

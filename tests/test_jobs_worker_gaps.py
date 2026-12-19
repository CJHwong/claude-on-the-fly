"""run_once: a dead-letter alert that fails, and a queue that cannot requeue."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly.jobs.core import Delivery, Job, QueueRow, Result
from claude_on_the_fly.jobs.file_queue import FileInboxQueue
from claude_on_the_fly.jobs.worker import run_once

ORIGIN = {"channel": "C1", "thread_ts": "1.0"}


class _Runner:
    def __init__(self, error: Exception | None = None) -> None:
        self._error = error

    async def run(self, job: Job) -> Result:
        if self._error is not None:
            raise self._error
        return Result(ok=True, text="ran")


class _Notifier:
    def __init__(self) -> None:
        self.calls: list[tuple[dict, Result]] = []

    async def notify(self, origin: dict, result: Result) -> None:
        self.calls.append((origin, result))


class _DeadAlertSink:
    async def alert(
        self, origin: dict[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        raise RuntimeError("alert channel down")


class _QueueWithoutRequeue:
    """Implements only the port: no `requeue`, no `drain_dead_letters`."""

    def __init__(self, job: Job) -> None:
        self._job: Job | None = job
        self.completed: list[Job] = []

    def claim(self) -> Job | None:
        job, self._job = self._job, None
        return job

    def complete(self, job: Job, result: Result) -> None:
        self.completed.append(job)

    def mark_delivered(self, job_id: str) -> None:
        pass

    def undelivered(self) -> list[Delivery]:
        return []

    def enqueue(self, job: Job) -> None:
        raise NotImplementedError

    def count_unfinished(self, entry: str, item: str | None = None) -> int:
        return 0

    def list_unfinished(self, limit: int) -> list[QueueRow]:
        return []

    def recover_stale(self, ttl_s: float | None) -> int:
        return 0


async def test_a_dead_letter_whose_alert_fails_is_still_delivered_and_logged(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    queue = FileInboxQueue(
        tmp_path / "jobs", key_path=tmp_path / "q.key", max_attempts=1
    )
    queue.enqueue(Job(id="100-a", prompt="p", origin=dict(ORIGIN), attempts=1))
    notifier = _Notifier()
    with caplog.at_level(logging.ERROR, logger="claude_on_the_fly.jobs.worker"):
        handled = await run_once(
            queue, _Runner(), notifier, alert_sink=_DeadAlertSink()
        )
    assert handled is False  # the claim found no runnable work
    assert "could not alert dead letter 100-a" in caplog.text
    ((origin, result),) = notifier.calls
    assert origin == ORIGIN
    assert not result.ok and "gave up after 1 attempt(s)" in result.text


async def test_a_runner_failure_propagates_when_the_queue_cannot_requeue() -> None:
    """Without a requeue capability the old contract stands: the job is left in
    cur/ for recovery at the next start, and the error is not swallowed."""
    queue = _QueueWithoutRequeue(Job(id="100-a", prompt="p", origin=dict(ORIGIN)))
    notifier = _Notifier()
    with pytest.raises(RuntimeError, match="agent exploded"):
        await run_once(queue, _Runner(RuntimeError("agent exploded")), notifier)
    assert queue.completed == []
    assert notifier.calls == []

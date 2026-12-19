"""Clean core for background jobs — data types and ports, no I/O SDK.

A `Job` is a unit of work carrying an opaque `origin` (the core never reads it;
adapters at the edge do). A `Result` is the outcome of running one. The four
ports — `JobQueue`, `AgentRunner`, `Notifier`, `OutcomeRecorder` — are the only
surfaces the worker loop depends on, so any adapter (a file queue, a broker, a real or fake runner)
can be swapped in without touching the use-case.

Imports: standard library only. No chat / DB / network / LLM / filesystem
client, no `agent`, no Slack. Vendor vocabulary (channel ids, thread
timestamps) lives inside `origin` and is never named here. Protocol style mirrors
`AgentBackend` in `agent.py`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol, TypeGuard, runtime_checkable


def valid_success_marker(value: object) -> TypeGuard[str]:
    """A configured marker must be a single nonblank line."""
    return (
        isinstance(value, str) and bool(value.strip()) and value.splitlines() == [value]
    )


def parse_when(text: str, now: datetime | None = None) -> datetime:
    """Parse a "no earlier than" time: absolute local, or relative to `now`.

    Absolute is an ISO 8601 local datetime ("2026-09-19 09:00", "2026-09-19",
    "2026-09-19T09:00:30" — the space form included, matching how an operator
    writes it). Relative is `<n><unit>` ("45s", "30m", "2h", "1d"), resolved
    against `now` (default: the current local time). Both produce a *naive*
    datetime: every schedule in this daemon is naive local, so an offset-aware
    value is refused rather than silently compared against the wrong clock.
    Raises ValueError with the offending text for anything else.
    """
    cleaned = text.strip()
    if not cleaned:
        raise ValueError("empty time (expected ISO local datetime or <n><unit>)")
    relative = re.fullmatch(r"(\d+)\s*([smhd])", cleaned)
    if relative is not None:
        amount, unit = int(relative.group(1)), relative.group(2)
        if amount == 0:
            raise ValueError(f"a relative time of {cleaned!r} is zero")
        seconds = {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        base = now if now is not None else datetime.now()
        return base + timedelta(seconds=amount * seconds)
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(
            f"cannot parse time {text!r} (expected ISO local datetime "
            "like '2026-09-19 09:00', or relative like '30m')"
        ) from exc
    if parsed.tzinfo is not None:
        raise ValueError(
            f"time {text!r} carries a timezone offset; write it in local time"
        )
    return parsed


@dataclass(frozen=True)
class Job:
    """One unit of background work.

    `origin` is opaque routing context the producer attaches and the notifier
    reads back on completion; the core, the queue, and the worker pass it
    through untouched. It must stay JSON-serializable so a file-backed queue can
    round-trip it (the default producer builds a flat ``{str: str}``).

    `key` and `session_key` are deliberately separate, because dedup identity
    and transcript identity are different questions. A cron entry firing hourly
    wants at most one job outstanding (`key` = the entry), but each fire should
    start clean (`session_key` = None), which it does by getting its own workspace
    and session uuid, not by anything being deleted. A ticket polled off a tracker
    wants both
    (`key` = `session_key` = the ticket), so turn 2 resumes turn 1 rather than
    re-reading the world from nothing. Collapsing them into one field would make
    the hourly job resume forever and grow its context without bound.

    `timeout` of None means "whatever the runner was configured with", not "no
    limit" — a producer cannot express unlimited, and `JOBS_TIMEOUT` is where
    that lives.

    `platform` selects the agent's format hint and handoff behavior. It rides on
    the job rather than being read out of `origin` so that `origin` stays
    something only the notifier interprets.

    `profile` names an `agent.profiles` block, or None for the daemon's global
    agent config. It rides on the job for the same reason `timeout` does: the
    worker runs several jobs as concurrent tasks in one process, so anything
    that varies per job has to travel as a value rather than be read from
    process-wide state at the moment it is needed.
    """

    id: str
    prompt: str
    origin: dict[str, Any]
    key: str | None = None
    session_key: str | None = None
    timeout: float | None = None
    platform: str = "jobs"
    profile: str | None = None
    # How many tool calls this run has to make to count as a success. 0 means no
    # floor, which is every job that does not ask for one. It rides on the job
    # for the reason `timeout` does: the worker runs several jobs concurrently in
    # one process, so a per-job setting has to travel as a value.
    min_tool_calls: int = 0
    # Earliest claim time, in naive local time. None means "now". It rides on the
    # job for the reason `timeout` does: the queue is durable across worker
    # restarts, so the run-no-earlier-than moment has to travel with the work
    # rather than live in one process's memory.
    available_at: datetime | None = None
    success_marker: str | None = None
    # How many times this job has been claimed for execution, counting the
    # claim that produced this value. It rides on the job (and in the queue
    # payload) so a poison job that crashes every run is bounded across
    # worker restarts, not just within one process: the queue stamps it at
    # claim time and dead-letters the job once it would exceed the cap.
    attempts: int = 0


@dataclass(frozen=True)
class Result:
    """Outcome of running a job. `ok` is False for a handled failure; `text` is
    the agent's reply on success or the error summary on failure.

    `tool_calls` is how many tool calls the run made. A runner that cannot know
    leaves it at 0, so this stays additive for every existing caller.
    """

    ok: bool
    text: str
    tool_calls: int = 0
    usage: dict[str, int | str | None] | None = None


@dataclass(frozen=True)
class QueueRow:
    """One not-yet-finished job, as a reader sees it: still queued, or claimed
    and running.

    `prompt` and `enqueued_at` are None when they could not be derived, so a
    half-written or hand-mangled record degrades one field instead of failing
    the whole read. `prompt` may be truncated — this is a listing, not the job.
    `origin` is the same opaque dict the producer attached; the core does not
    read it, but a caller that speaks the producer's vocabulary can (the Slack
    frontend filters a listing down to the channel that asked).

    `available_at` is None unless the payload carries one: a queued row that is
    waiting for its earliest claim time. `enqueued_at` (from the id) and
    `available_at` (from the payload) are deliberately separate — one is when
    the work was handed over, the other when it may start.
    """

    id: str
    prompt: str | None
    origin: dict[str, Any]
    enqueued_at: datetime | None
    in_flight: bool
    available_at: datetime | None = None


@dataclass(frozen=True)
class Delivery:
    """A finished job's result that has not reached its origin yet."""

    job_id: str
    origin: dict[str, Any]
    result: Result


@runtime_checkable
class JobQueue(Protocol):
    """Read-write persistence port.

    Synchronous on purpose: the default adapter is fast local-filesystem work
    (atomic renames), unit-testable without an event loop, and called from async
    code the same way `EventLog.append` is.
    """

    def enqueue(self, job: Job) -> None:
        """Durably record a new job so a later `claim` can return it."""
        ...

    def count_unfinished(self, entry: str, item: str | None = None) -> int:
        """How many jobs keyed to `entry` have not completed; one `item`'s if given.

        Admission control for a producer that polls: it re-derives the same work
        every time it fires, so it needs to know what it already handed over
        before handing it over again. `item` given is the dedup question, `item`
        omitted is the concurrency-cap question.

        Counts queued *and* in-flight, because both mean "already handed over".
        An adapter must answer from the queue's own contents rather than a
        side-record, so that a worker killed mid-job cannot leave an item looking
        permanently outstanding. Unkeyed jobs are invisible here — they have no
        entry to belong to.
        """
        ...

    def claim(self) -> Job | None:
        """Atomically take the next runnable job, or None when none is
        claimable. A claimed job is owned by this caller until `complete`."""
        ...

    def complete(self, job: Job, result: Result) -> None:
        """Mark a claimed job finished and persist its result."""
        ...

    def mark_delivered(self, job_id: str) -> None:
        """Record that this job's result reached its origin.

        Separate from `complete` because the two can fail independently: the
        work is finished and durable the moment `complete` returns, but the
        reply has not been delivered until a notifier says so.
        """
        ...

    def undelivered(self) -> list[Delivery]:
        """Completed results that were never marked delivered, oldest first.

        These are replies somebody is still waiting for: the worker was
        cancelled between finishing and posting, or the post itself failed.
        Re-notifying costs one message; re-running the job would cost another
        agent execution and repeat its side effects, which is why the result is
        kept rather than the job being requeued.

        An adapter may bound this by age — a reply old enough is not worth
        delivering, and a permanently undeliverable one must not be retried
        forever.
        """
        ...

    def list_unfinished(self, limit: int) -> list[QueueRow]:
        """Up to `limit` jobs that have not completed — in-flight first, then
        queued, oldest first within each.

        A read, not a claim: it must not create, move, or modify anything, so a
        producer can answer "what is queued?" without disturbing the worker.
        Callers use it to show a listing, so an adapter is free to return
        truncated prompts.
        """
        ...

    def recover_stale(self, ttl_s: float | None) -> int:
        """Requeue jobs claimed but never completed (a worker crashed mid-run)
        so they run again, and return how many were requeued.

        `ttl_s=None` requeues every in-flight job (the single-worker default);
        a positive TTL requeues only those idle longer than it (multi-worker).
        A broker-backed adapter with its own visibility timeout implements this
        as a no-op returning 0. It lives on the port so the worker depends only
        on ports and every adapter guarantees recovery of its own
        claimed-but-crashed jobs.
        """
        ...


@runtime_checkable
class AgentRunner(Protocol):
    """Execution port — runs a job and returns its Result. Async; the default
    adapter drives a subprocess agent.

    Takes the whole `Job` rather than its prompt: the adapter needs `session_key`
    to decide whether this run continues an earlier one, `timeout` because the
    limit is per-job rather than per-worker, and `platform` for the agent's
    format hint. It must still not read `origin` — that belongs to the notifier.
    """

    async def run(self, job: Job) -> Result: ...


@runtime_checkable
class OutcomeRecorder(Protocol):
    """Bookkeeping port — tells a producer how the work it queued turned out.

    A polling producer decides what to enqueue from its own memory of what it has
    already tried: how many times, and whether those attempts failed. It cannot
    learn the second half on its own, because the *worker* is what sees a job
    finish. Without this port that memory only ever records attempts, never
    outcomes, so a failing item is retried at the poll interval forever instead of
    backing off.

    Called once per completed job, after the result is durable. Implementations
    must not raise: the reply has not been delivered yet at that point, and losing
    it over a bookkeeping write would trade a recoverable problem for an
    unrecoverable one. A job with no `key` belongs to no producer and is ignored.
    """

    def record(self, job: Job, result: Result) -> None: ...


@runtime_checkable
class Notifier(Protocol):
    """Delivery port — posts a finished job's Result back to its `origin`.
    Async; the default adapter posts into a chat thread.

    Raises on failure rather than swallowing: returning normally is what marks
    a result delivered, so an adapter that hides a failed post turns a
    recoverable miss into a reply nobody ever receives. Whether a failure is
    worth retrying is the worker's decision, not the adapter's.
    """

    async def notify(self, origin: dict[str, Any], result: Result) -> None: ...


@runtime_checkable
class AlertSink(Protocol):
    """Delivery port for failure alerts — posts a failed job's outcome to a
    monitoring surface (a channel, a chat), not to its origin.

    Called only on `not result.ok`, after the result is durable and delivered.
    The sink decides whether this origin is alertable; the core never reads
    origin. Implementations must not raise: an alert that fails must not cost
    the reply it follows, and the worker guards the call anyway.

    `repeat` marks a failure of an entry that alerted recently; a platform
    sink replies under that alert instead of posting a new one.
    """

    async def alert(
        self, origin: dict[str, Any], result: Result, *, repeat: bool = False
    ) -> None: ...

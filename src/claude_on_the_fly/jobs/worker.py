"""The worker use-case: `claim → run → complete → notify`.

`run_once` is the single-job transaction; `run_loop` is the daemon that drains
the queue and idles between polls. Both depend only on the `JobQueue`,
`AgentRunner`, and `Notifier` ports — swapping any adapter needs no change here,
and this module imports nothing but its ports plus `asyncio`/`logging`.

Shutdown cancels the in-flight job: the supervisor SIGKILLs once its grace
expires, so a multi-minute run must be cancelled — not finished — for
`agent._exec`'s `finally` to reap the process tree in time. A cancelled job was
never completed, so it stays in `cur/` and re-runs on the next start
(at-least-once; jobs must be safe to re-run). Its origin is told, because
"re-runs on the next start" is invisible from the thread that asked.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable

from claude_on_the_fly.jobs.core import (
    AgentRunner,
    AlertSink,
    Job,
    JobQueue,
    Notifier,
    OutcomeRecorder,
    Result,
)

logger = logging.getLogger(__name__)

# How long an interrupted job's notice may take. Sized under the supervisor's
# safe grace so the message lands before the SIGKILL that ends the window.
NOTICE_BUDGET_S = 8.0


async def _deliver(
    queue: JobQueue,
    notifier: Notifier,
    job_id: str,
    origin: dict,
    result: Result,
) -> bool:
    """Post a result and mark it delivered. False if it could not be posted.

    Marking only after the notifier returns is what makes an interrupted
    delivery recoverable: the result is already durable, so an undelivered one
    can be re-posted at the next start without re-running the job. A cancel
    lands here as CancelledError, which `except Exception` deliberately does not
    catch — it leaves the result unmarked and propagates, which is both what
    shutdown needs and what redelivery needs.
    """
    try:
        await notifier.notify(origin, result)
    except Exception:
        logger.exception(
            "jobs: could not deliver %s; keeping it for redelivery at next start",
            job_id,
        )
        return False
    queue.mark_delivered(job_id)
    return True


async def _notify_interrupted(notifier: Notifier, job: Job) -> None:
    """Tell a cancelled job's origin that a restart cut its run short.

    Deliberately not a delivery: nothing is marked, because there is no result —
    the job goes back to `new/` and runs again. Shielded and time-boxed, so the
    notice survives the cancellation that triggered it without being able to hold
    the shutdown open past the supervisor's grace.
    """
    result = Result(
        ok=False,
        text=(
            "Stopped for a restart before this finished. "
            "It runs again by itself once I am back."
        ),
    )
    try:
        await asyncio.wait_for(
            asyncio.shield(notifier.notify(job.origin, result)), NOTICE_BUDGET_S
        )
    except Exception:
        logger.exception("jobs: could not tell %s's origin it was interrupted", job.id)


async def _deliver_dead_letters(
    queue: JobQueue,
    notifier: Notifier,
    alert_sink: AlertSink | None,
    *,
    skip_job_id: str | None = None,
) -> int:
    """Notify and alert jobs the queue dead-lettered (attempt cap reached).

    Optional queue capability, like `requeue`: an adapter with its own
    dead-letter mechanism need not provide `drain_dead_letters`, and its
    absence is not an error. The origin gets the failure as its reply and
    the alert sink gets it as a failure alert — a poison job must end
    loudly, not vanish into `failed/`."""
    drain = getattr(queue, "drain_dead_letters", None)
    if drain is None:
        return 0
    delivered = 0
    for delivery in drain():
        if delivery.job_id == skip_job_id:
            continue  # the caller notifies/alerts this one itself
        await _deliver(
            queue, notifier, delivery.job_id, delivery.origin, delivery.result
        )
        if alert_sink is not None:
            try:
                await alert_sink.alert(delivery.origin, delivery.result)
            except Exception:
                logger.exception(
                    "jobs: could not alert dead letter %s", delivery.job_id
                )
        delivered += 1
    return delivered


async def redeliver_pending(queue: JobQueue, notifier: Notifier) -> int:
    """Re-post results that were completed but never delivered. Returns the count.

    The reply, not the work: a job whose agent run finished has already cost
    what it costs, and re-running it would repeat every side effect it had. So
    the result is kept and only the delivery is retried.
    """
    pending = queue.undelivered()
    if not pending:
        return 0
    delivered = 0
    for delivery in pending:
        if await _deliver(
            queue, notifier, delivery.job_id, delivery.origin, delivery.result
        ):
            delivered += 1
    return delivered


async def run_once(
    queue: JobQueue,
    runner: AgentRunner,
    notifier: Notifier,
    recorder: OutcomeRecorder | None = None,
    alert_sink: AlertSink | None = None,
) -> bool:
    """Claim, run, complete, and notify one job. Returns True if a job was
    handled, False if the queue was empty."""
    job = queue.claim()
    # Claiming can dead-letter other jobs (attempt cap already reached);
    # their origins are owed the news even when this claim found no work.
    await _deliver_dead_letters(queue, notifier, alert_sink)
    if job is None:
        return False
    logger.info("jobs: running %s", job.id)
    try:
        result = await runner.run(job)
    except asyncio.CancelledError:
        # A stop cancels the run. The job survives in cur/ and re-runs at the
        # next start, but whoever asked for it sees nothing until then unless we
        # say so here.
        await _notify_interrupted(notifier, job)
        raise
    except Exception as exc:
        # A runner that raises produced no result. When the queue can
        # requeue, the job retries (bounded by the attempt cap stamped at
        # claim, with backoff) instead of sitting in cur/ until a restart
        # recovers it; once attempts are used up it is dead-lettered and
        # the failure completes, notifies, and alerts like any other.
        # Without a requeue capability the old behavior stands: propagate,
        # leaving the job in cur/ for recovery at the next start. A handled
        # failure (`Result(ok=False)`) never reaches here — it is terminal.
        requeue = getattr(queue, "requeue", None)
        if requeue is None:
            raise
        if requeue(job):
            logger.warning(
                "jobs: runner raised for %s (attempt %d); requeued: %s",
                job.id,
                job.attempts,
                exc,
            )
            return True
        result = Result(
            ok=False,
            text=(
                f"Job failed after {job.attempts} attempt(s) and was "
                f"dead-lettered: {exc}"
            ),
        )
        # The queue recorded its own dead-letter delivery for this job;
        # the completion path below notifies and alerts, so skip that one
        # rather than telling the origin twice (others still deliver).
        await _deliver_dead_letters(queue, notifier, alert_sink, skip_job_id=job.id)
    queue.complete(job, result)
    if recorder is not None:
        # Guarded even though the port forbids raising: this sits between a
        # durable result and its delivery, so a bookkeeping bug must not cost the
        # reply. Logged rather than swallowed, or a producer would back off on
        # nothing and nobody could tell why.
        try:
            recorder.record(job, result)
        except Exception:
            logger.exception("jobs: could not record the outcome of %s", job.id)
    await _deliver(queue, notifier, job.id, job.origin, result)
    if not result.ok and alert_sink is not None:
        # A heads-up, not a delivery: the reply is already out, and a failed
        # alert must not cost the job's completion. Logged rather than
        # swallowed, or a dead alert channel would go quiet without a trace.
        try:
            await alert_sink.alert(job.origin, result)
        except Exception:
            logger.exception("jobs: could not alert the failure of %s", job.id)
    logger.info("jobs: completed %s (ok=%s)", job.id, result.ok)
    return True


async def run_loop(
    queue: JobQueue,
    runner: AgentRunner,
    notifier: Notifier,
    stop_event: asyncio.Event,
    poll_interval_s: float | Callable[[], float],
    concurrency: int | Callable[[], int] = 1,
    recorder: OutcomeRecorder | None = None,
    alert_sink: AlertSink | None = None,
) -> None:
    """Drain the queue until `stop_event` is set, up to `concurrency` jobs at once.

    Busy periods drain with no sleep; a claim that finds nothing waits up to
    `poll_interval_s` on `stop_event` (interruptible) before topping up again.
    That wait happens even while other jobs are still running, and it has to:
    without it, one slot finding an empty queue would respawn instantly and spin
    on `claim()` for as long as the other slots stayed busy. One failing job never
    kills the loop. On stop, every in-flight job is cancelled so their process
    trees are reaped within the supervisor's grace.

    `concurrency=1` is the default and reproduces the single-job behavior exactly:
    one claim, one run, then either an immediate next claim or a poll wait.

    Either value may be a function, which the loop calls on every pass, so an
    edit to `jobs.concurrency` or `jobs.poll_interval_s` applies without a
    restart. The wait on running jobs is bounded by the poll interval for the
    same reason: a raised concurrency must not wait for a long job to finish.
    Lowering it cancels nothing; the running jobs finish and are not replaced.
    """
    recovered = queue.recover_stale(None)
    if recovered:
        logger.info("jobs: recovered %d stale job(s) at startup", recovered)
    # Recovery dead-letters jobs that already used up their attempts (the
    # crash-loop bound); tell their origins before claiming new work.
    dead = await _deliver_dead_letters(queue, notifier, alert_sink)
    if dead:
        logger.info("jobs: dead-lettered %d job(s) at startup", dead)

    # Before claiming anything: a reply somebody is still waiting for costs one
    # message to send, and the alternative to sending it is never sending it.
    redelivered = await redeliver_pending(queue, notifier)
    if redelivered:
        logger.info("jobs: redelivered %d undelivered result(s)", redelivered)

    # One task for the whole loop: nothing ever clears `stop_event`, so its wait
    # resolves at most once and a per-iteration task would be built and torn
    # down every poll — roughly 43k allocations a day to watch a flag that can
    # only be set once.
    stop_task = asyncio.create_task(stop_event.wait())
    running: set[asyncio.Task] = set()
    try:
        while not stop_event.is_set():
            while len(running) < _current(concurrency):
                running.add(
                    asyncio.create_task(
                        run_once(queue, runner, notifier, recorder, alert_sink)
                    )
                )

            await asyncio.wait(
                {*running, stop_task},
                timeout=_current(poll_interval_s),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if stop_event.is_set():
                # Shutdown mid-job: the `finally` cancels whatever is in flight.
                # Those jobs stay in cur/ and re-run at-least-once next start.
                logger.info(
                    "jobs: stop requested — cancelling %d in-flight job(s)",
                    len(running),
                )
                break

            finished = {task for task in running if task.done()}
            if not finished:
                # The poll timer fired with every job still running: go round
                # to read the concurrency again, without an extra wait.
                continue
            running -= finished
            if not _harvest(finished):
                # `wait` rather than `wait_for`: a timeout here must leave
                # stop_task alone, and wait_for would cancel it.
                await asyncio.wait({stop_task}, timeout=_current(poll_interval_s))
    finally:
        for task in running:
            task.cancel()
        stop_task.cancel()
        await asyncio.gather(*running, stop_task, return_exceptions=True)


def _current(value: float | Callable[[], float]) -> float:
    """A setting the loop was given as a value or as a function that reads it."""
    return value if isinstance(value, (int, float)) else value()


def _harvest(finished: set[asyncio.Task]) -> bool:
    """Whether any of `finished` actually ran a job, logging those that raised.

    A task that failed counts as no work: the queue may well be empty, and
    treating a crash as "busy" would spin the loop on whatever is breaking.
    """
    did_work = False
    for task in finished:
        try:
            did_work = task.result() or did_work
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("jobs: run_once failed (continuing)")
    return did_work

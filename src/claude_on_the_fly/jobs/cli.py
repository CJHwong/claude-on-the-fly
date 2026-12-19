"""claude-jobs entrypoint — the background-job worker's composition root.

Usage:
    claude-jobs [run]                 # run the worker daemon (default)
    claude-jobs doctor                # preflight checks for the worker
    claude-jobs enqueue <prompt>      # drop a test job (Slack-free producer)
        [--channel <id>] [--thread-ts <ts>]

This is the only place that wires the concrete adapters together: the queue
(`make_queue`), the agent runner, and the Slack notifier (with its own client,
token resolved from config). It owns the heartbeat and the SIGINT/SIGTERM →
stop-event plumbing; `run_loop` stays pure use-case.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast
from uuid import uuid4

from claude_on_the_fly import (
    agent,
    checks,
    envfile,
    extensions,
    sandbox,
    sandbox_routes,
    settings,
    tmux,
)
from claude_on_the_fly.heartbeat import (
    HeartbeatWriter,
    InstanceAlreadyClaimed,
    InstanceLockUnavailable,
    live_pid,
)
from claude_on_the_fly.jobs.agent_runner import (
    OrchestratorAgentRunner,
    sweep_run_workspaces,
)
from claude_on_the_fly.jobs.alerts import live_alert_sink
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import (
    AgentRunner,
    AlertSink,
    Job,
    JobQueue,
    Notifier,
    OutcomeRecorder,
    parse_when,
)
from claude_on_the_fly.jobs.key_state import (
    KeyStateOutcomeRecorder,
    KeyStateStore,
)
from claude_on_the_fly.jobs.notifiers import LogNotifier, RoutingNotifier
from claude_on_the_fly.jobs.orphans import LEDGER_NAME, ProcessLedger
from claude_on_the_fly.jobs.registry import make_queue
from claude_on_the_fly.jobs.slack_notifier import SlackThreadNotifier
from claude_on_the_fly.jobs.worker import run_loop
from claude_on_the_fly.preflight import check_backend, setup_daemon_logging

logger = logging.getLogger(__name__)

SUBCOMMANDS = ("run", "doctor", "enqueue")
DEFAULT_POLL_INTERVAL_S = 2.0
DEFAULT_CONCURRENCY = 1
# Matches the log retention window, so an operator holds one number for "how far
# back can I look", not two.
DEFAULT_WORKSPACE_KEEP_DAYS = 30


def _setup_logging() -> None:
    """Console plus `logs/jobs.log`, which the dashboard's jobs tab tails."""
    setup_daemon_logging("jobs")


def _env_float(name: str, default: float) -> float:
    """Read a float setting, falling back to `default` when it is unset, blank, or
    unparseable. Reads config.yaml as well as the environment."""
    raw = settings.get(name).strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default


# Bad values already warned about, as (setting, value). The worker loop reads
# its settings on every pass, so a warning per read would repeat every poll.
_WARNED: set[tuple[str, float]] = set()


def _warn_once(name: str, value: float, message: str, *args: object) -> None:
    if (name, value) in _WARNED:
        return
    _WARNED.add((name, value))
    logger.warning(message, *args)


def _poll_interval_s() -> float:
    """Seconds an idle worker waits before claiming again. Zero or less would
    spin the loop on claim(), so it falls back to the default."""
    value = _env_float("JOBS_POLL_INTERVAL_S", DEFAULT_POLL_INTERVAL_S)
    if value <= 0:
        _warn_once(
            "JOBS_POLL_INTERVAL_S",
            value,
            "JOBS_POLL_INTERVAL_S=%s is not above 0, using %s",
            value,
            DEFAULT_POLL_INTERVAL_S,
        )
        return DEFAULT_POLL_INTERVAL_S
    return value


def _concurrency() -> int:
    """How many jobs this worker runs at once, from `JOBS_CONCURRENCY`.

    Default 1, which is the behavior every install had before this existed. This
    is a property of the machine (how many agent CLIs it can host), deliberately
    separate from a producer's own cap on how much of its work may be outstanding.
    A junk or non-positive value falls back to 1 rather than refusing to start:
    the worker running slowly beats the worker not running.
    """
    value = int(_env_float("JOBS_CONCURRENCY", DEFAULT_CONCURRENCY))
    if value < 1:
        _warn_once(
            "JOBS_CONCURRENCY", value, "JOBS_CONCURRENCY=%s is below 1, using 1", value
        )
        return 1
    return value


def _workspace_keep_days() -> int:
    """How long a finished one-shot job workspace is kept, from
    `JOBS_WORKSPACE_KEEP_DAYS`. 0 or less disables the sweep and keeps them
    forever, which is a choice an operator with the disk for it may want.
    """
    return int(_env_float("JOBS_WORKSPACE_KEEP_DAYS", DEFAULT_WORKSPACE_KEEP_DAYS))


def _keyed_workspace_max() -> int:
    """How many keyed job workspaces each platform keeps, from
    `JOBS_KEYED_WORKSPACE_MAX`. 0 (the default) keeps them all: a keyed
    workspace is a job's continuity, so deleting one is an operator's choice.
    """
    return int(_env_float("JOBS_KEYED_WORKSPACE_MAX", 0))


def _timeout_s() -> float | None:
    """Per-job wall-clock limit for `agent.run`, in seconds, from `JOBS_TIMEOUT`.

    A non-positive value (`JOBS_TIMEOUT=0` or negative) means "no limit" and maps
    to `None` — `agent.run` then skips `asyncio.wait_for` and waits indefinitely.
    Unset/blank/unparseable falls back to `agent.DEFAULT_TIMEOUT`.
    """
    timeout = _env_float("JOBS_TIMEOUT", agent.DEFAULT_TIMEOUT)
    return timeout if timeout > 0 else None


def _notifier_loop_warning(
    token_var: str | None, token: str, env: Mapping[str, str]
) -> str | None:
    """Return a warning when the worker would post under the frontend's own user
    identity, else None.

    A user (`xoxp-`) token inherited from the shared `SLACK_TOKEN` makes the
    worker post job results as that user; the Slack frontend runs its own
    process with a per-process dedup set, so it re-ingests those results as new
    input — one spurious agent turn per job. A bot (`xoxb-`) token, or an
    explicit `JOBS_SLACK_TOKEN` the deployer chose, is left alone.

    But the token only ever reaches Slack for a `kind="slack"` job, and only
    the Slack frontend's job trigger (`SLACK_JOB_COMMAND`) can create one — see
    `slack.py`'s `_build_job_queue() if self._job_command else None`. An
    enqueue-only worker (cron, `claude-jobs enqueue`, a git hook) never
    produces one, so `RoutingNotifier` never calls the Slack route and the
    token kind is moot. `checks.effective_job_command` is the same gate
    `_slack_job_producer_note` already uses to report whether Slack can reach
    this worker at all, so this reuses it instead of re-deriving the answer.
    """
    if checks.effective_job_command(env) is None:
        return None
    if token_var != "JOBS_SLACK_TOKEN" and token.startswith("xoxp-"):
        return (
            "jobs notifier inherits the frontend's user token; job results post "
            "as that user and the Slack frontend can re-ingest them as new input "
            "(a spurious agent turn per job). Set JOBS_SLACK_TOKEN to a bot "
            "(xoxb-) token to avoid this."
        )
    return None


def build_components(
    token: str,
    env: Mapping[str, str],
    brokers: JobBrokers | None = None,
    hooks: extensions.Hooks | None = None,
) -> tuple[JobQueue, AgentRunner, Notifier, OutcomeRecorder, AlertSink | None]:
    """Wire the worker's adapters from config — the single construction
    point the daemon uses.

    Extracted from `_run` so a composition test can drive the SAME wiring the
    daemon does (real queue, real runner, real Slack-backed notifier), which is
    what would catch a mis-constructed notifier or a token that never reaches
    the client. Returns the ports, not the concretes, so this stays the one
    place that names the runner and the notifier; the queue concrete is named
    in `registry.py`, behind `make_queue()`. `env` is the resolved settings
    mapping the alert sink reads its targets from. `hooks` are the worker's
    `extensions.jobs` hooks when the caller already loaded and started them;
    None loads them here.
    """
    from slack_sdk.web.async_client import AsyncWebClient

    from claude_on_the_fly.cron import append_log

    queue = make_queue()
    runner = OrchestratorAgentRunner(
        data_dir=agent.DATA_DIR, timeout=_timeout_s, brokers=brokers
    )
    # One worker drains both producers, so delivery has to fan back out by where
    # the job came from: a Slack thread, or the cron entry's own log file.
    notifier = RoutingNotifier(
        {
            "slack": SlackThreadNotifier(AsyncWebClient(token=token)),
            "cron": LogNotifier(append_log),
        }
    )
    # Deployment hooks (`extensions.jobs`) wrap both once, before the worker
    # sees them. None configured returns the two unchanged.
    if hooks is None:
        hooks = _load_jobs_hooks()
    runner, notifier = hooks.wrap(runner, notifier)
    # Closes the producer's feedback loop: cron records attempts when it
    # enqueues, this records how they turned out, and its backoff reads both.
    recorder = KeyStateOutcomeRecorder(KeyStateStore(agent.DATA_DIR / "jobs"))
    # Failure alerts follow config.yaml: each alert reads the current targets,
    # so setting one applies without a restart. With none set, nothing is sent,
    # as before.
    alert_sink = live_alert_sink(cron_only=True)
    return queue, runner, notifier, recorder, alert_sink


def _load_jobs_hooks() -> extensions.Hooks:
    return extensions.load(
        extensions.JOBS, extensions.ExtensionContext(platform="jobs")
    )


def _running_jobs(runner: OrchestratorAgentRunner) -> dict:
    """The in-flight jobs for the heartbeat, shaped like the orchestrator's
    chat `running_jobs` so the dashboard normalizes both the same way."""
    now = time.monotonic()
    return {
        "running_jobs": [
            {
                "job_id": job_id,
                "key": info["key"],
                "workspace": info["workspace"],
                "uptime_s": int(now - info["started_at_monotonic"]),
                "session_uuid": info["session_uuid"],
            }
            for job_id, info in runner.in_flight.items()
        ]
    }


# How often the worker sweeps workspaces while it runs, after the startup
# sweep. Daily matches the cron retention sweep's cadence.
DAILY_SWEEP_INTERVAL_S = 86400.0


async def _daily_sweeps(
    runner: OrchestratorAgentRunner,
    stop: asyncio.Event,
    interval_s: float = DAILY_SWEEP_INTERVAL_S,
) -> None:
    """Sweep workspaces once per interval until `stop` is set.

    Each run reads `jobs.workspace_keep_days` and `jobs.keyed_workspace_max`
    afresh, so an edit applies at the next run without a restart. A worker
    that never restarts also accumulates workspaces, so the startup sweep
    alone did not bound them. The sweep asks the runner, right before each
    deletion, whether a running job holds that workspace, and skips it if so.

    It runs in a thread, as the startup sweep does. A daily run finds one day
    of output, so it is short and cannot hold up a shutdown for long.
    """

    def in_use(path: Path) -> bool:
        return any(
            Path(info["workspace"]) == path for info in list(runner.in_flight.values())
        )

    while True:
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_s)
            return
        except TimeoutError:
            pass
        try:
            retired = await asyncio.to_thread(
                sweep_run_workspaces,
                agent.DATA_DIR,
                days=_workspace_keep_days(),
                keyed_max=_keyed_workspace_max(),
                in_use=in_use,
            )
        except Exception:
            logger.exception("claude-jobs: daily workspace sweep failed")
            continue
        if retired:
            logger.info(
                "claude-jobs: retired %d finished job workspace(s) past retention",
                len(retired),
            )


def _startup_sweeps(ledger: ProcessLedger) -> tuple[int, list[Path]]:
    """Run the startup sweeps in order. Returns (orphans killed, workspaces retired).

    Blocking. Call it off the event loop. The order is the one the worker always
    had: orphaned process groups first, since `recover_stale` would otherwise
    re-run a job whose first copy is still executing.

    Panes this worker's last life left behind come second. It is the same
    startup-is-the-cadence argument, and a pane is a child of cotf's tmux server
    rather than of this worker, so the process ledger never saw it. Only
    `cotf-job-`: chat panes belong to the orchestrator, which reaps its own.

    Retention for finished one-shot workspaces comes last. The sweep is bounded
    by what one worker's lifetime accumulated, and a worker that never restarts is
    not accumulating either. It runs before the loop claims anything, so a long
    rmtree cannot compete with a running job for the disk.
    """
    killed = ledger.sweep()
    tmux.sweep(tmux.JOB_SESSION_PREFIX)
    retired = sweep_run_workspaces(
        agent.DATA_DIR, days=_workspace_keep_days(), keyed_max=_keyed_workspace_max()
    )
    return killed, retired


async def _run(token: str) -> None:
    """Wire the heartbeat + signal handlers, and drive the worker loop until
    stopped; then tear the heartbeat down."""
    settings.check_operator_settings()
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # add_signal_handler is not implemented on Windows.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    heartbeat = HeartbeatWriter("jobs")
    heartbeat.claim()
    heartbeat_task: asyncio.Task[None] | None = None
    sweep_task: asyncio.Task[None] | None = None
    ledger: ProcessLedger | None = None
    brokers: JobBrokers | None = None
    listener_attached = False
    # Loaded and started before the sandbox probes: a hook that cannot load or
    # start stops the worker before it does anything else.
    jobs_hooks = _load_jobs_hooks()
    hooks_started = False
    try:
        await jobs_hooks.start()
        hooks_started = True
        # Before anything claims a job, and after the signal handlers so the probes
        # are interruptible. This worker spawns jailed agents through `agent.run`
        # exactly as a chat turn does, and until this call existed only the chat
        # daemon proved the boundary: a jail that could not hold its denies stopped
        # Slack loudly while the worker kept draining the same queue across an
        # unverified boundary.
        #
        # Fatal, not advisory, and the fact that nobody is watching is the argument
        # *for* that rather than against it. The worker runs bypassPermissions turns
        # against whatever a producer queued, unattended, so an unproven credential
        # boundary here is worth more to an attacker than the same fault in the chat
        # daemon. A refusal is loud in the supervisor and costs nothing permanent --
        # the queue is durable, the jobs wait, and the next start replays them. The
        # opposite choice is silent and irreversible: the reads have happened.
        with sandbox_routes.use(sandbox_routes.policy().worker_mode()):
            await sandbox.verify_boundary()
            jail_verified = sandbox.mode() == "jail"

        # After the boundary is proven and before anything claims work: a job's
        # agent needs the brokers a chat turn has, or every brokered tool fails
        # and a Linux-jailed job cannot reach its model. Nobody can answer a
        # prompt for a job, so everything that would ask is refused instead.
        brokers = JobBrokers(jail_verified=jail_verified)
        await brokers.start()

        queue, runner, notifier, recorder, alert_sink = build_components(
            token, settings.environment(), brokers, jobs_hooks
        )

        # The heartbeat comes first. The starter (`supervisor.spawn`) kills a
        # daemon that has not heartbeated within DEFAULT_SPAWN_TIMEOUT_S (20s), and
        # the retention sweep below took about 70s on a real install: the worker was
        # killed mid-sweep and no follow-up ran until someone restarted it by hand.
        # The composition root knows the runner is the concrete
        # OrchestratorAgentRunner (build_components constructs it); the port type
        # only promises `run`, so the in_flight access needs the cast.
        # Read on every heartbeat: the routing and the brokers are live.
        heartbeat.sandbox = brokers.startup_status
        heartbeat.set_extra_provider(
            lambda: _running_jobs(cast(OrchestratorAgentRunner, runner))
        )
        heartbeat_task = asyncio.create_task(heartbeat.run())

        # Reap what a previous worker orphaned, before anything claims work:
        # run_loop's first act is recover_stale, and re-running a job whose earlier
        # copy is still executing is exactly what this prevents.
        ledger = ProcessLedger(agent.DATA_DIR / "jobs" / LEDGER_NAME)
        # Off the event loop. The sweeps block, and a blocked loop cannot run the
        # heartbeat task above, so starting it first would change nothing. Awaited,
        # so nothing claims a job until all three are done.
        killed, retired = await asyncio.to_thread(_startup_sweeps, ledger)
        if killed:
            logger.warning(
                "claude-jobs: reaped %d orphaned agent process group(s) from a "
                "previous run",
                killed,
            )
        agent.add_process_listener(ledger.on_process)
        listener_attached = True
        if retired:
            logger.info(
                "claude-jobs: retired %d finished job workspace(s) past retention",
                len(retired),
            )

        logger.info(
            "claude-jobs: started (poll every %.1fs, up to %d job(s) at once)",
            _poll_interval_s(),
            _concurrency(),
        )

        sweep_task = asyncio.create_task(
            _daily_sweeps(cast(OrchestratorAgentRunner, runner), stop)
        )

        # The functions, not their values: the loop reads both on every pass,
        # so an edit to config.yaml applies without a restart.
        await run_loop(
            queue,
            runner,
            notifier,
            stop,
            _poll_interval_s,
            concurrency=_concurrency,
            recorder=recorder,
            alert_sink=alert_sink,
        )
    finally:
        if sweep_task is not None:
            sweep_task.cancel()
            await asyncio.gather(sweep_task, return_exceptions=True)
        if hooks_started:
            await jobs_hooks.stop()
        if brokers is not None:
            await brokers.stop()
        if listener_attached and ledger is not None:
            agent.remove_process_listener(ledger.on_process)
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            await asyncio.gather(heartbeat_task, return_exceptions=True)
        heartbeat.remove_owned()
        heartbeat.release()
        logger.info("claude-jobs: shut down")


def _cmd_run() -> int:
    sandbox.drop_inherited_turn_env()
    _setup_logging()
    running_pid = live_pid("jobs")
    if running_pid is not None:
        # The worker is a singleton, and nothing else enforces it: only
        # supervisor.spawn checks, so `claude-jobs` typed in a shell next to a
        # supervised one would sail past. Its first act is
        # `recover_stale(None)`, which moves the in-flight job out of cur/ and
        # back into new/ — so it claims the job the live worker is still
        # executing and runs the whole prompt a second time, concurrently. The
        # requester gets two replies, any side effect happens twice, and the
        # original worker's complete() then finds its own file gone.
        sys.stderr.write(
            f"claude-jobs is already running (pid {running_pid}); refusing to "
            "start a second worker on the same queue. Stop it first, or use "
            "`claude-jobs enqueue` to add work to the running one.\n"
        )
        return 2
    check_backend()  # raises SystemExit on a misconfigured/absent agent CLI
    token_var, token = checks.resolve_jobs_token(os.environ)
    if not token:
        sys.stderr.write(
            "no Slack token for the job notifier; "
            f"set JOBS_SLACK_TOKEN or SLACK_TOKEN in {agent.DATA_DIR / '.env'}\n"
        )
        return 2
    loop_warning = _notifier_loop_warning(token_var, token, os.environ)
    if loop_warning:
        logger.warning("%s", loop_warning)
    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_run(token))
    except (
        sandbox.SandboxBoundaryError,
        sandbox.SandboxModeError,
        InstanceAlreadyClaimed,
        InstanceLockUnavailable,
    ) as exc:
        # An exit code and one line, not a traceback: this is an operator-facing
        # refusal with a remedy in its message, and it exits the same way as the
        # other two refusals above so the supervisor treats all three alike.
        # SandboxModeError is the other startup refusal: a typo'd `sandbox.mode`
        # raises it from `verify_boundary` -> `preflight`, and without this
        # catch the worker died with a traceback and exit 1 instead.
        sys.stderr.write(f"claude-jobs: {exc}\n")
        return 2
    return 0


def _cmd_doctor() -> int:
    # Posture included (J2): the worker runs unattended bypass turns, so
    # its doctor must state the boundary it runs under -- sandbox,
    # require_signed, privsep, limits -- not only whether it can start.
    # Each group is crash-captured (J11): doctor renders a broken config
    # as a red row instead of dying on it.
    try:
        env = settings.environment()
    except Exception as exc:
        sys.stdout.write(
            f"  doctor.settings          invalid  {type(exc).__name__}: {exc}\n"
        )
        return 1
    # (result, counts_toward_failure): posture rows state exposure, they
    # do not block a daemon (check_posture's contract), so a red posture
    # row warns here rather than failing the worker's doctor.
    results: list[tuple[checks.CheckResult, bool]] = []
    for group, run in (
        ("posture", lambda: checks.check_posture(env)),
        ("jobs", lambda: checks.check_frontend("jobs", env)),
        ("backend", lambda: checks.check_backend(env)),
    ):
        try:
            results += [(r, group != "posture") for r in run()]
        except Exception as exc:  # doctor renders, never crashes (J11)
            results.append(
                (
                    checks.CheckResult(
                        name=f"doctor.{group}",
                        status="invalid",
                        detail=f"{group} checks crashed: {type(exc).__name__}: {exc}",
                        fix_hint="fix the configuration named above, then re-run doctor",
                    ),
                    True,
                )
            )
    failed = 0
    warned = 0
    for r, counts_toward_failure in results:
        name = checks.display_name(r.name)
        sys.stdout.write(f"  {name:30s} {r.status:8s} {r.detail}\n")
        if r.status != "ok":
            if r.fix_hint:
                sys.stdout.write(f"    hint: {r.fix_hint}\n")
            # Advisory results are printed with their hint but do not fail the
            # run: an enqueue-only worker is a legitimate install, not an error.
            if counts_toward_failure and checks.is_blocking(r):
                failed += 1
            else:
                warned += 1
    if failed:
        sys.stdout.write(f"\n{failed} check(s) failed\n")
        return 1
    suffix = f" ({warned} warning(s))" if warned else ""
    sys.stdout.write(f"\nall checks passed{suffix}\n")
    return 0


def _cmd_enqueue(
    prompt: str,
    channel: str | None,
    thread_ts: str | None,
    at: str | None,
) -> int:
    """Drop one job into the shared queue without going through Slack — a smoke
    producer for testing the worker end to end."""
    queue = make_queue()
    job_id = f"{time.time_ns()}-{uuid4().hex[:8]}"
    origin = {"channel": channel or "", "thread_ts": thread_ts, "sender_id": "cli"}
    try:
        available_at = parse_when(at) if at is not None else None
    except ValueError as exc:
        sys.stderr.write(f"claude-jobs enqueue: {exc}\n")
        return 2
    queue.enqueue(
        Job(id=job_id, prompt=prompt, origin=origin, available_at=available_at)
    )
    when = (
        f" (not before {available_at.isoformat(timespec='seconds')})"
        if available_at
        else ""
    )
    sys.stdout.write(f"queued job {job_id}{when}\n")
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="claude-jobs",
        description="Background-job worker: claim, run, and reply into the origin thread.",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="Run the worker daemon (default)")
    sub.add_parser("doctor", help="Run the worker's preflight checks")
    enq = sub.add_parser("enqueue", help="Enqueue a test job (Slack-free producer)")
    enq.add_argument("prompt", help="The task prompt to run")
    enq.add_argument("--channel", default=None, help="Slack channel id for the reply")
    enq.add_argument("--thread-ts", default=None, help="Slack thread ts for the reply")
    enq.add_argument(
        "--at",
        default=None,
        help=(
            "Run no earlier than this local time: ISO 'YYYY-MM-DD HH:MM' "
            "(or YYYY-MM-DD), or relative like '30m', '2h', '1d'"
        ),
    )
    return parser


def _normalize_argv(argv: list[str]) -> list[str]:
    """Insert `run` when no subcommand is given (bare `claude-jobs`)."""
    if not argv:
        return ["run"]
    if argv[0] in SUBCOMMANDS or argv[0] in ("-h", "--help"):
        return argv
    return ["run", *argv]


def main() -> int:
    envfile.load_into_process()
    argv = _normalize_argv(sys.argv[1:])
    args = _build_parser().parse_args(argv)

    if args.cmd == "doctor":
        return _cmd_doctor()
    if args.cmd == "enqueue":
        return _cmd_enqueue(args.prompt, args.channel, args.thread_ts, args.at)
    return _cmd_run()


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

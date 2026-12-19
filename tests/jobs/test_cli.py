"""jobs.cli: argv normalization, enqueue producer, and config-from-env helpers."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

from claude_on_the_fly.jobs import cli


def test_normalize_argv_bare_defaults_to_run() -> None:
    assert cli._normalize_argv([]) == ["run"]


def test_normalize_argv_keeps_subcommands() -> None:
    assert cli._normalize_argv(["doctor"]) == ["doctor"]
    assert cli._normalize_argv(["enqueue", "hi"]) == ["enqueue", "hi"]
    assert cli._normalize_argv(["-h"]) == ["-h"]


def test_poll_interval_default_and_override(monkeypatch) -> None:
    monkeypatch.delenv("JOBS_POLL_INTERVAL_S", raising=False)
    assert cli._poll_interval_s() == cli.DEFAULT_POLL_INTERVAL_S
    monkeypatch.setenv("JOBS_POLL_INTERVAL_S", "0.5")
    assert cli._poll_interval_s() == 0.5
    monkeypatch.setenv("JOBS_POLL_INTERVAL_S", "notanumber")
    assert cli._poll_interval_s() == cli.DEFAULT_POLL_INTERVAL_S


def test_timeout_default_and_override(monkeypatch) -> None:
    from claude_on_the_fly import agent

    monkeypatch.delenv("JOBS_TIMEOUT", raising=False)
    assert cli._timeout_s() == agent.DEFAULT_TIMEOUT
    monkeypatch.setenv("JOBS_TIMEOUT", "120")
    assert cli._timeout_s() == 120.0


def test_timeout_non_positive_means_no_limit(monkeypatch) -> None:
    # 0 or negative JOBS_TIMEOUT = "no limit" → None, so agent.run skips wait_for
    # rather than firing an immediate/negative timeout.
    monkeypatch.setenv("JOBS_TIMEOUT", "0")
    assert cli._timeout_s() is None
    monkeypatch.setenv("JOBS_TIMEOUT", "-5")
    assert cli._timeout_s() is None


def test_enqueue_writes_job_to_queue(monkeypatch, tmp_path: Path, capsys) -> None:
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("JOBS_QUEUE_KIND", raising=False)

    rc = cli._cmd_enqueue(
        "summarize the logs", channel="C1", thread_ts="1699.5", at=None
    )
    assert rc == 0

    out = capsys.readouterr().out
    assert out.startswith("queued job ")

    new_files = list((tmp_path / "jobs" / "new").glob("*.json"))
    assert len(new_files) == 1
    payload = json.loads(new_files[0].read_text())
    assert payload["prompt"] == "summarize the logs"
    assert payload["origin"] == {
        "channel": "C1",
        "thread_ts": "1699.5",
        "sender_id": "cli",
    }


def test_resolve_jobs_token_prefers_override(monkeypatch) -> None:
    name, token = cli.checks.resolve_jobs_token(
        {"JOBS_SLACK_TOKEN": "xoxb-jobs", "SLACK_TOKEN": "xoxp-frontend"}
    )
    assert name == "JOBS_SLACK_TOKEN"
    assert token == "xoxb-jobs"


def test_resolve_jobs_token_falls_back_to_slack_token() -> None:
    name, token = cli.checks.resolve_jobs_token({"SLACK_TOKEN": "xoxp-frontend"})
    assert name == "SLACK_TOKEN"
    assert token == "xoxp-frontend"


def test_loop_warning_fires_for_inherited_user_token() -> None:
    # Inheriting a user token from SLACK_TOKEN is the loop-prone default, and
    # the Slack job trigger is on (default $job, no SLACK_JOB_COMMAND set) so
    # a kind="slack" job can actually reach this worker.
    assert cli._notifier_loop_warning("SLACK_TOKEN", "xoxp-abc", {}) is not None


def test_loop_warning_silent_for_bot_token() -> None:
    assert cli._notifier_loop_warning("SLACK_TOKEN", "xoxb-abc", {}) is None


def test_loop_warning_silent_for_explicit_override() -> None:
    # Deployer chose JOBS_SLACK_TOKEN explicitly — even a user token is their call.
    assert cli._notifier_loop_warning("JOBS_SLACK_TOKEN", "xoxp-abc", {}) is None


def test_loop_warning_silent_when_slack_producer_disabled() -> None:
    # SLACK_JOB_COMMAND="" opts out of the Slack trigger entirely (cron/enqueue-
    # only install), so no job can ever carry kind="slack" and the notifier's
    # Slack route never fires — the loop-prone token is moot.
    env = {"SLACK_JOB_COMMAND": ""}
    assert cli._notifier_loop_warning("SLACK_TOKEN", "xoxp-abc", env) is None


def test_run_refuses_to_start_beside_a_live_worker(monkeypatch, capsys) -> None:
    """The worker is a singleton and only supervisor.spawn enforced it, so a
    hand-started `claude-jobs` next to a supervised one would run
    recover_stale(None) and steal the job the live worker is executing."""
    monkeypatch.setattr(cli, "live_pid", lambda frontend: 9999)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)

    def _must_not_run(*args, **kwargs):
        raise AssertionError("started a second worker on a live queue")

    monkeypatch.setattr(cli, "check_backend", _must_not_run)
    monkeypatch.setattr(cli.asyncio, "run", _must_not_run)

    assert cli._cmd_run() == 2
    assert "already running (pid 9999)" in capsys.readouterr().err


def test_run_proceeds_when_no_worker_is_live(monkeypatch) -> None:
    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(
        cli.checks, "resolve_jobs_token", lambda env: ("JOBS_SLACK_TOKEN", "xoxb-t")
    )
    ran: list[str] = []
    monkeypatch.setattr(
        cli.asyncio, "run", lambda coro: (coro.close(), ran.append("x"))
    )

    assert cli._cmd_run() == 0
    assert ran == ["x"]


def test_concurrency_below_one_falls_back_to_one(monkeypatch, caplog) -> None:
    """A junk or non-positive value must not refuse to start: the worker running
    slowly beats the worker not running."""
    monkeypatch.setattr(cli, "_WARNED", set())
    monkeypatch.setenv("JOBS_CONCURRENCY", "0")
    with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
        assert cli._concurrency() == 1
    assert "below 1, using 1" in "\n".join(r.getMessage() for r in caplog.records)


def test_a_bad_live_value_is_warned_about_once(monkeypatch, caplog) -> None:
    """The worker loop reads these on every pass, every poll interval. One
    warning per bad value, not one every two seconds; a new bad value warns
    again."""
    monkeypatch.setattr(cli, "_WARNED", set())
    monkeypatch.setenv("JOBS_CONCURRENCY", "0")
    with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
        for _ in range(5):
            cli._concurrency()
        monkeypatch.setenv("JOBS_CONCURRENCY", "-2")
        cli._concurrency()
    warnings = [r for r in caplog.records if "below 1" in r.getMessage()]
    assert len(warnings) == 2


def test_a_poll_interval_of_zero_or_less_falls_back(monkeypatch, caplog) -> None:
    """A zero wait would spin the loop on claim(). Read live, a typo must not
    be able to do that to a running worker."""
    monkeypatch.setattr(cli, "_WARNED", set())
    for raw in ("0", "-1"):
        monkeypatch.setenv("JOBS_POLL_INTERVAL_S", raw)
        with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
            assert cli._poll_interval_s() == cli.DEFAULT_POLL_INTERVAL_S
    assert "JOBS_POLL_INTERVAL_S" in caplog.text


def test_concurrency_honours_a_sane_value(monkeypatch) -> None:
    monkeypatch.setenv("JOBS_CONCURRENCY", "4")
    assert cli._concurrency() == 4


def test_run_without_a_token_refuses_and_names_both_vars(monkeypatch, capsys) -> None:
    """The notifier is the only way a job's answer reaches anyone, so an install
    with no token would run jobs whose results go nowhere."""
    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(cli.checks, "resolve_jobs_token", lambda env: ("", ""))

    def _must_not_run(*args, **kwargs):
        raise AssertionError("started the worker with no notifier token")

    monkeypatch.setattr(cli.asyncio, "run", _must_not_run)
    assert cli._cmd_run() == 2
    err = capsys.readouterr().err
    assert "JOBS_SLACK_TOKEN" in err and "SLACK_TOKEN" in err


def test_run_warns_about_an_inherited_user_token(monkeypatch, caplog) -> None:
    # Slack's job trigger is on (default $job) so the warning's hazard is real.
    monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)
    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(
        cli.checks, "resolve_jobs_token", lambda env: ("SLACK_TOKEN", "xoxp-user")
    )
    monkeypatch.setattr(cli.asyncio, "run", lambda coro: coro.close())
    with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
        assert cli._cmd_run() == 0
    assert caplog.records, "an inherited user token deserves a warning"


def test_run_silent_when_slack_job_trigger_is_disabled(monkeypatch, caplog) -> None:
    # SLACK_JOB_COMMAND="" is an enqueue-only install (cron, a git hook,
    # `claude-jobs enqueue`); no job can carry kind="slack" so the loop-prone
    # token is moot and the worker must not warn about it on every start.
    monkeypatch.setenv("SLACK_JOB_COMMAND", "")
    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(
        cli.checks, "resolve_jobs_token", lambda env: ("SLACK_TOKEN", "xoxp-user")
    )
    monkeypatch.setattr(cli.asyncio, "run", lambda coro: coro.close())
    with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
        assert cli._cmd_run() == 0
    assert not caplog.records, "no Slack producer means no loop hazard to warn about"


class TestDoctor:
    def _result(self, name, status, detail="", fix_hint=""):
        from claude_on_the_fly.checks import CheckResult

        return CheckResult(name=name, status=status, detail=detail, fix_hint=fix_hint)

    def test_all_ok_reports_success(self, monkeypatch, capsys) -> None:
        monkeypatch.setattr(
            cli.checks, "check_frontend", lambda *_a: [self._result("token", "ok")]
        )
        monkeypatch.setattr(
            cli.checks, "check_backend", lambda *_a: [self._result("cli", "ok")]
        )
        assert cli._cmd_doctor() == 0
        assert "all checks passed" in capsys.readouterr().out

    def test_a_blocking_failure_exits_nonzero_with_its_hint(
        self, monkeypatch, capsys
    ) -> None:
        bad = self._result("token", "fail", "missing", "set JOBS_SLACK_TOKEN")
        monkeypatch.setattr(cli.checks, "check_frontend", lambda *_a: [bad])
        monkeypatch.setattr(cli.checks, "check_backend", lambda *_a: [])
        monkeypatch.setattr(cli.checks, "is_blocking", lambda _r: True)
        assert cli._cmd_doctor() == 1
        out = capsys.readouterr().out
        assert "1 check(s) failed" in out
        assert "hint: set JOBS_SLACK_TOKEN" in out

    def test_an_advisory_result_warns_without_failing(
        self, monkeypatch, capsys
    ) -> None:
        """An enqueue-only worker is a legitimate install, not an error."""
        advisory = self._result("worker", "warn", "no producer", "start one")
        monkeypatch.setattr(cli.checks, "check_frontend", lambda *_a: [advisory])
        monkeypatch.setattr(cli.checks, "check_backend", lambda *_a: [])
        monkeypatch.setattr(cli.checks, "is_blocking", lambda _r: False)
        assert cli._cmd_doctor() == 0
        out = capsys.readouterr().out
        # Doctor also renders the posture group, whose warning count is
        # host-dependent; the advisory row and the pass line are the pin.
        assert "worker" in out and "no producer" in out
        assert re.search(r"all checks passed \(\d+ warning\(s\)\)", out)


class TestMainDispatch:
    def test_doctor_is_dispatched(self, monkeypatch) -> None:
        monkeypatch.setattr(cli.envfile, "load_into_process", lambda: None)
        monkeypatch.setattr(cli.sys, "argv", ["claude-jobs", "doctor"])
        monkeypatch.setattr(cli, "_cmd_doctor", lambda: 7)
        assert cli.main() == 7

    def test_enqueue_is_dispatched_with_its_options(self, monkeypatch) -> None:
        monkeypatch.setattr(cli.envfile, "load_into_process", lambda: None)
        monkeypatch.setattr(
            cli.sys,
            "argv",
            [
                "claude-jobs",
                "enqueue",
                "do it",
                "--channel",
                "C1",
                "--thread-ts",
                "1.1",
                "--at",
                "30m",
            ],
        )
        seen: list[tuple] = []
        monkeypatch.setattr(
            cli, "_cmd_enqueue", lambda *args: (seen.append(args), 0)[1]
        )
        assert cli.main() == 0
        assert seen == [("do it", "C1", "1.1", "30m")]

    def test_a_bare_invocation_runs_the_worker(self, monkeypatch) -> None:
        monkeypatch.setattr(cli.envfile, "load_into_process", lambda: None)
        monkeypatch.setattr(cli.sys, "argv", ["claude-jobs"])
        monkeypatch.setattr(cli, "_cmd_run", lambda: 3)
        assert cli.main() == 3


class TestRunLoopWiring:
    async def test_orphans_are_reaped_before_anything_claims_work(
        self, monkeypatch, caplog, tmp_path
    ) -> None:
        """run_loop's first act is recover_stale, and re-running a job whose earlier
        copy is still executing is exactly what the sweep prevents."""
        from unittest.mock import AsyncMock, MagicMock

        ledger = MagicMock()
        ledger.sweep.return_value = 2
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )
        order: list[str] = []
        ledger.sweep.side_effect = lambda: (order.append("sweep"), 2)[1]

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        with caplog.at_level("WARNING", logger="claude_on_the_fly.jobs.cli"):
            await cli._run("xoxb-token")

        assert order == ["sweep", "run_loop"]
        assert "reaped 2 orphaned agent process group(s)" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_the_loop_gets_the_setting_readers_not_their_values(
        self, monkeypatch, tmp_path
    ) -> None:
        """jobs.concurrency, jobs.poll_interval_s and jobs.timeout are live. A
        value read once here would freeze them for the worker's whole life."""
        from unittest.mock import AsyncMock, MagicMock

        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )
        seen: dict[str, object] = {}

        async def fake_run_loop(*args, **kwargs):
            seen["poll"], seen["concurrency"] = args[4], kwargs["concurrency"]
            # Yield once, so the daily sweep task gets to start before the
            # loop returns and shutdown cancels it.
            await asyncio.sleep(0)

        async def fake_daily_sweeps(runner, stop):
            seen["daily"] = True

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        monkeypatch.setattr(cli, "_daily_sweeps", fake_daily_sweeps)
        monkeypatch.setattr(cli, "sweep_run_workspaces", lambda *_a, **_k: [])
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        await cli._run("xoxb-token")

        assert seen == {
            "poll": cli._poll_interval_s,
            "concurrency": cli._concurrency,
            "daily": True,
        }

    async def test_finished_workspaces_are_retired_before_the_loop_claims_work(
        self, monkeypatch, caplog, tmp_path
    ) -> None:
        """Retention runs at startup, not per job: an rmtree on the run path
        competes with the in-flight cancel for the supervisor's 5s grace. Before
        the loop claims anything, so it also never competes with a live job."""
        from unittest.mock import AsyncMock, MagicMock

        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )
        order: list[str] = []
        seen: dict[str, object] = {}

        def fake_sweep(data_dir, *, days, keyed_max):
            order.append("workspaces")
            seen["data_dir"], seen["days"] = data_dir, days
            seen["keyed_max"] = keyed_max
            return [tmp_path / "dead-run"]

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")

        monkeypatch.setattr(cli, "sweep_run_workspaces", fake_sweep)
        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        with caplog.at_level("INFO", logger="claude_on_the_fly.jobs.cli"):
            await cli._run("xoxb-token")

        assert order == ["workspaces", "run_loop"]
        assert seen == {"data_dir": cli.agent.DATA_DIR, "days": 30, "keyed_max": 0}
        assert "retired 1 finished job workspace(s)" in "\n".join(
            r.getMessage() for r in caplog.records
        )

    async def test_a_sweep_that_retires_nothing_stays_quiet(
        self, monkeypatch, caplog, tmp_path
    ) -> None:
        """Every restart would otherwise log a line saying nothing happened."""
        from unittest.mock import AsyncMock, MagicMock

        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )
        monkeypatch.setattr(cli, "sweep_run_workspaces", lambda *_a, **_k: [])

        async def fake_run_loop(*_args, **_kwargs):
            return None

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        with caplog.at_level("INFO", logger="claude_on_the_fly.jobs.cli"):
            await cli._run("xoxb-token")

        assert "retired" not in "\n".join(r.getMessage() for r in caplog.records)

    async def test_the_process_listener_is_removed_even_if_the_loop_raises(
        self, monkeypatch, tmp_path
    ) -> None:
        """Left registered, a dead worker's ledger keeps being handed live pids."""
        from unittest.mock import AsyncMock, MagicMock

        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )

        async def boom(*_args, **_kwargs):
            raise RuntimeError("queue vanished")

        monkeypatch.setattr(cli, "run_loop", boom)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)
        removed: list[object] = []
        monkeypatch.setattr(
            cli.agent, "remove_process_listener", lambda cb: removed.append(cb)
        )

        with pytest.raises(RuntimeError, match="queue vanished"):
            await cli._run("xoxb-token")
        assert removed == [ledger.on_process]

    async def test_the_jail_is_proven_before_anything_claims_work(
        self, monkeypatch, tmp_path
    ) -> None:
        """The worker spawns jailed agents through `agent.run`, and for a while
        only the chat daemon proved that jail holds. A boundary that could not
        hold `state/` therefore stopped Slack loudly and left this worker
        draining the same queue across it."""
        from unittest.mock import AsyncMock, MagicMock

        order: list[str] = []
        ledger = MagicMock()
        ledger.sweep.side_effect = lambda: (order.append("sweep"), 0)[1]
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (
                order.append("build"),
                (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
            )[1],
        )

        async def verify(*_args, **_kwargs):
            order.append("verify_boundary")

        monkeypatch.setattr(cli.sandbox, "verify_boundary", verify)

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        await cli._run("xoxb-token")

        assert order == ["verify_boundary", "build", "sweep", "run_loop"]

    async def test_the_brokers_start_after_the_boundary_and_stop_last(
        self, monkeypatch, tmp_path
    ) -> None:
        """A job's agent needs the brokers a chat turn has, and nothing may claim
        work before the jail is proven, so they start between the two. They reach
        the runner through build_components and stop when the worker does."""
        from unittest.mock import AsyncMock, MagicMock

        order: list[str] = []

        class FakeBrokers:
            def startup_status(self):
                return {}

            async def start(self):
                order.append("brokers.start")

            async def stop(self):
                order.append("brokers.stop")

        fake = FakeBrokers()
        monkeypatch.setattr(cli, "JobBrokers", lambda **_kw: fake)
        handed: list = []
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *args: (
                handed.append(args[2]),
                order.append("build"),
                (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
            )[2],
        )

        async def verify(*_args, **_kwargs):
            order.append("verify_boundary")

        monkeypatch.setattr(cli.sandbox, "verify_boundary", verify)
        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)

        await cli._run("xoxb-token")

        assert order == [
            "verify_boundary",
            "brokers.start",
            "build",
            "run_loop",
            "brokers.stop",
        ]
        assert handed == [fake]

    async def test_the_heartbeat_lands_while_the_startup_sweeps_are_still_running(
        self, monkeypatch, tmp_path
    ) -> None:
        """The starter kills a daemon with no heartbeat after 20s, and a real
        retention sweep took about 70s. The sweeps block, so the heartbeat can
        only be written while they run if they run off the event loop."""
        import time
        from unittest.mock import MagicMock

        from claude_on_the_fly.heartbeat import HeartbeatWriter

        real_writer = HeartbeatWriter
        state_dir = tmp_path / "state"
        heartbeat_file = state_dir / "jobs.json"
        monkeypatch.setattr(
            cli,
            "HeartbeatWriter",
            lambda role, **_kw: real_writer(role, state_dir=state_dir, interval_s=0.05),
        )
        monkeypatch.setattr(
            cli,
            "build_components",
            lambda *_a: (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None),
        )
        # Each sweep stands in for the slow one: it holds its thread for 0.3s,
        # then records whether the worker was already heartbeating.
        beating_during: dict[str, bool] = {}

        def slow(name: str, result):
            def sweep(*_args, **_kwargs):
                time.sleep(0.3)
                beating_during[name] = heartbeat_file.is_file()
                return result

            return sweep

        ledger = MagicMock()
        ledger.sweep.side_effect = slow("ledger", 0)
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)
        monkeypatch.setattr(cli.tmux, "sweep", slow("tmux", 0))
        monkeypatch.setattr(cli, "sweep_run_workspaces", slow("workspaces", []))
        order: list[str] = []

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")
            order.append("swept" if len(beating_during) == 3 else "unswept")

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)

        await cli._run("xoxb-token")

        assert beating_during == {"ledger": True, "tmux": True, "workspaces": True}
        # Moving the sweeps off the loop must not let work be claimed before
        # they finish: recover_stale would re-run a job whose first copy lives.
        assert order == ["run_loop", "swept"]


@pytest.mark.parametrize(
    "error",
    [
        cli.sandbox.SandboxBoundaryError(
            "sandbox boundary self-test failed; refusing to start autonomous work"
        ),
        cli.sandbox.SandboxModeError(
            "sandbox.mode='jial' is not one of ['off', 'env', 'jail']. "
            "Refusing to start rather than serving turns unsandboxed."
        ),
    ],
    ids=["boundary", "mode"],
)
def test_an_unproven_jail_refuses_to_start_the_worker(
    monkeypatch, capsys, error
) -> None:
    """Fatal rather than advisory, and unattended is the argument for it: the
    worker runs bypassPermissions turns against whatever a producer queued. The
    queue is durable, so a refusal costs a restart; the opposite choice cannot be
    undone once the reads have happened. Both startup refusals exit the same way:
    a typo'd `sandbox.mode` raises SandboxModeError from `verify_boundary` ->
    `preflight`, and it must not die with a traceback and exit 1."""
    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(
        cli.checks, "resolve_jobs_token", lambda env: ("JOBS_SLACK_TOKEN", "xoxb-t")
    )

    async def refuse(_token):
        raise error

    monkeypatch.setattr(cli, "_run", refuse)

    assert cli._cmd_run() == 2
    assert "refusing to start" in capsys.readouterr().err.lower()


def test_a_second_worker_refuses_without_a_traceback(monkeypatch, capsys) -> None:
    """The `live_pid` guard above misses the case that matters most here.

    A heartbeat old enough to read as dead while its process still runs sails
    past that guard and loses the lock race inside `claim()`. Before this the
    operator got a raw traceback and exit 1 for the same mistake the guard
    already knows how to explain in one line.
    """
    from claude_on_the_fly.heartbeat import InstanceAlreadyClaimed

    monkeypatch.setattr(cli, "live_pid", lambda frontend: None)
    monkeypatch.setattr(cli, "_setup_logging", lambda: None)
    monkeypatch.setattr(cli, "check_backend", lambda: None)
    monkeypatch.setattr(
        cli.checks, "resolve_jobs_token", lambda env: ("JOBS_SLACK_TOKEN", "xoxb-t")
    )

    async def refuse(_token):
        raise InstanceAlreadyClaimed("jobs", "4242")

    monkeypatch.setattr(cli, "_run", refuse)

    assert cli._cmd_run() == 2
    err = capsys.readouterr().err
    assert "claude-jobs: jobs daemon is already running" in err
    assert "Traceback" not in err


def test_normalize_argv_treats_a_bare_flag_as_run_options() -> None:
    """`claude-jobs --verbose` is somebody running the worker, not a typo'd
    subcommand."""
    assert cli._normalize_argv(["--verbose"]) == ["run", "--verbose"]


def test_setup_logging_names_the_jobs_role(monkeypatch) -> None:
    """The role picks the log filename, and a wrong one puts the worker's output in
    another daemon's file where a syncer will conflict over it."""
    seen: list[str] = []
    monkeypatch.setattr(cli, "setup_daemon_logging", lambda role: seen.append(role))
    cli._setup_logging()
    assert seen == ["jobs"]


def test_running_jobs_shapes_the_in_flight_dict() -> None:
    """The heartbeat extra mirrors the orchestrator's chat `running_jobs`
    shape, so the dashboard normalizes both sources the same way."""
    import time

    from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner

    runner = OrchestratorAgentRunner(data_dir=Path("/tmp/x"))
    runner.in_flight["1-a"] = {
        "session_uuid": "s-1",
        "workspace": "/tmp/x/workspaces/jobs/abc",
        "key": "k1",
        "started_at_monotonic": time.monotonic() - 5,
    }

    out = cli._running_jobs(runner)

    (row,) = out["running_jobs"]
    assert row == {
        "job_id": "1-a",
        "key": "k1",
        "workspace": "/tmp/x/workspaces/jobs/abc",
        "uptime_s": 5,
        "session_uuid": "s-1",
    }


def test_running_jobs_with_nothing_in_flight_is_empty() -> None:
    from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner

    runner = OrchestratorAgentRunner(data_dir=Path("/tmp/x"))
    assert cli._running_jobs(runner) == {"running_jobs": []}


async def test_the_daily_sweep_reads_the_settings_each_time(
    monkeypatch, caplog
) -> None:
    """jobs.workspace_keep_days and jobs.keyed_workspace_max are live: each
    daily run reads them, and a running job's workspace is never swept."""
    import asyncio

    calls: list[dict] = []

    def sweep(data_dir, *, days, keyed_max, in_use):
        calls.append(
            {"days": days, "keyed_max": keyed_max, "busy": in_use(Path("/w/a"))}
        )
        return [Path("/w/old")]

    monkeypatch.setattr(cli, "sweep_run_workspaces", sweep)
    values = iter(["30", "7"])
    monkeypatch.setattr(cli, "_workspace_keep_days", lambda: int(next(values)))
    monkeypatch.setenv("JOBS_KEYED_WORKSPACE_MAX", "5")

    class Runner:
        in_flight = {"j1": {"workspace": "/w/a"}}

    stop = asyncio.Event()
    with caplog.at_level("INFO", logger=cli.logger.name):
        task = asyncio.create_task(cli._daily_sweeps(Runner(), stop, interval_s=0.01))
        while len(calls) < 2:
            await asyncio.sleep(0.005)
        stop.set()
        await asyncio.wait_for(task, timeout=1.0)

    assert "retired 1 finished job workspace(s)" in caplog.text
    assert calls[:2] == [
        {"days": 30, "keyed_max": 5, "busy": True},
        {"days": 7, "keyed_max": 5, "busy": True},
    ]


async def test_the_daily_sweep_survives_a_failing_run(monkeypatch, caplog) -> None:
    """Retention must never take the worker down."""
    import asyncio

    runs = []

    def sweep(*_a, **_k):
        runs.append(1)
        raise OSError("disk gone")

    monkeypatch.setattr(cli, "sweep_run_workspaces", sweep)

    class Runner:
        in_flight: dict = {}

    stop = asyncio.Event()
    with caplog.at_level("ERROR", logger="claude_on_the_fly.jobs.cli"):
        task = asyncio.create_task(cli._daily_sweeps(Runner(), stop, interval_s=0.01))
        while len(runs) < 2:
            await asyncio.sleep(0.005)
        stop.set()
        await asyncio.wait_for(task, timeout=1.0)
    assert "daily workspace sweep failed" in caplog.text


def test_workspace_keep_days_defaults_to_thirty() -> None:
    """Matches the log retention window, so an operator holds one number for how
    far back they can look."""
    assert cli._workspace_keep_days() == 30


def test_workspace_keep_days_reads_the_setting(monkeypatch) -> None:
    monkeypatch.setenv("JOBS_WORKSPACE_KEEP_DAYS", "7")
    assert cli._workspace_keep_days() == 7


def test_keyed_workspace_max_defaults_to_off() -> None:
    """Off by default: deleting a keyed workspace deletes a job's continuity,
    so an operator opts in to the cap rather than discovering it."""
    assert cli._keyed_workspace_max() == 0


def test_keyed_workspace_max_reads_the_setting(monkeypatch) -> None:
    monkeypatch.setenv("JOBS_KEYED_WORKSPACE_MAX", "500")
    assert cli._keyed_workspace_max() == 500


def test_the_startup_sweep_passes_the_keyed_cap(monkeypatch) -> None:
    seen: dict[str, int] = {}

    def sweep(_data_dir, *, days, keyed_max):
        seen.update(days=days, keyed_max=keyed_max)
        return []

    monkeypatch.setenv("JOBS_KEYED_WORKSPACE_MAX", "7")
    monkeypatch.setattr(cli, "sweep_run_workspaces", sweep)
    monkeypatch.setattr(cli.tmux, "sweep", lambda _prefix: None)

    class Ledger:
        def sweep(self):
            return 0

    cli._startup_sweeps(Ledger())
    assert seen == {"days": 30, "keyed_max": 7}


def test_workspace_keep_days_of_zero_disables_the_sweep(monkeypatch) -> None:
    """An operator with the disk can keep every run forever."""
    monkeypatch.setenv("JOBS_WORKSPACE_KEEP_DAYS", "0")
    assert cli._workspace_keep_days() == 0


def test_workspace_keep_days_falls_back_when_unparseable(monkeypatch) -> None:
    """A typo must not delete everything by resolving to 0, nor stop the worker."""
    monkeypatch.setenv("JOBS_WORKSPACE_KEEP_DAYS", "a month")
    assert cli._workspace_keep_days() == 30


def test_enqueue_with_at_writes_available_at(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("JOBS_QUEUE_KIND", raising=False)

    rc = cli._cmd_enqueue(
        "summarize the logs", channel="C1", thread_ts=None, at="2026-09-19 09:00"
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert "not before 2026-09-19T09:00:00" in out

    (queued,) = (tmp_path / "jobs" / "new").glob("*.json")
    payload = json.loads(queued.read_text())
    assert payload["available_at"] == "2026-09-19T09:00:00"


def test_enqueue_with_relative_at_resolves_against_now(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from datetime import datetime

    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("JOBS_QUEUE_KIND", raising=False)

    before = datetime.now()
    rc = cli._cmd_enqueue("look again", channel="", thread_ts=None, at="30m")
    after = datetime.now()
    assert rc == 0
    capsys.readouterr()

    (queued,) = (tmp_path / "jobs" / "new").glob("*.json")
    payload = json.loads(queued.read_text())
    available = datetime.fromisoformat(payload["available_at"])
    assert (available - before).total_seconds() >= 29 * 60
    assert (available - after).total_seconds() <= 31 * 60


def test_enqueue_with_a_bad_at_fails_without_queueing(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.delenv("JOBS_QUEUE_KIND", raising=False)

    rc = cli._cmd_enqueue("nope", channel="", thread_ts=None, at="someday")
    assert rc == 2
    assert "cannot parse time" in capsys.readouterr().err
    assert list((tmp_path / "jobs" / "new").glob("*.json")) == []


class TestJobsHookLifecycle:
    def _wire(self, monkeypatch, tmp_path, order, *, start_error=None):
        from unittest.mock import AsyncMock, MagicMock

        from claude_on_the_fly import extensions

        class Life:
            async def on_start(self):
                order.append("start")
                if start_error:
                    raise start_error

            def on_stop(self):
                order.append("stop")

        hooks = extensions.Hooks((Life(),))
        monkeypatch.setattr(extensions, "load", lambda kind, context: hooks)
        built = []

        def build(*args):
            built.append(args[3] if len(args) > 3 else None)
            return (MagicMock(), MagicMock(), MagicMock(), MagicMock(), None)

        monkeypatch.setattr(cli, "build_components", build)
        ledger = MagicMock()
        ledger.sweep.return_value = 0
        monkeypatch.setattr(cli, "ProcessLedger", lambda _path: ledger)

        async def fake_run_loop(*_args, **_kwargs):
            order.append("run_loop")

        monkeypatch.setattr(cli, "run_loop", fake_run_loop)
        heartbeat = MagicMock()
        heartbeat.run = AsyncMock()
        heartbeat.path = tmp_path / "hb.json"
        monkeypatch.setattr(cli, "HeartbeatWriter", lambda _role, **kwargs: heartbeat)
        return hooks, built

    async def test_the_hooks_start_before_work_and_stop_after(
        self, monkeypatch, tmp_path
    ) -> None:
        order: list[str] = []
        hooks, built = self._wire(monkeypatch, tmp_path, order)
        await cli._run("xoxb-token")
        assert order == ["start", "run_loop", "stop"]
        assert built == [hooks]  # the same hooks wrap the runner they started

    async def test_a_hook_that_cannot_start_stops_the_worker(
        self, monkeypatch, tmp_path
    ) -> None:
        from claude_on_the_fly.extensions import ExtensionError

        order: list[str] = []
        self._wire(monkeypatch, tmp_path, order, start_error=RuntimeError("no db"))
        with pytest.raises(ExtensionError, match="no db"):
            await cli._run("xoxb-token")
        assert "run_loop" not in order

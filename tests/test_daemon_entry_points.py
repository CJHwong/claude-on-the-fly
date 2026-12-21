"""The three daemon `main()` functions.

These are what `claude-cron`, `claude-telegram` and `claude-slack` actually run, so
a wiring mistake here is a daemon that will not start — invisible to every other
test in the suite. The long-running part is stubbed; the argument parsing, the
config validation, and the exit codes are not.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from claude_on_the_fly import cron as cron_mod
from claude_on_the_fly import slack as slack_mod
from claude_on_the_fly import slack_manifest
from claude_on_the_fly import telegram as telegram_mod


@pytest.fixture
def no_dotenv(monkeypatch):
    """`envfile.load_into_process` imports `load_dotenv` per call, so patch the source."""
    import dotenv

    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **kw: True)


@pytest.fixture
def no_daemon_logging(monkeypatch):
    from claude_on_the_fly import preflight

    monkeypatch.setattr(preflight, "setup_daemon_logging", lambda _role: None)


class TestCronMain:
    def _config(self, tmp_path: Path) -> Path:
        path = tmp_path / "cron.yaml"
        path.write_text(
            yaml.safe_dump(
                {"entries": [{"name": "a", "cron": "* * * * *", "prompt": "x"}]}
            )
        )
        return path

    def test_a_missing_config_refuses_to_start(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        """Starting with no schedule would look like a running daemon that never
        fires, which is the hardest failure of all to notice."""
        monkeypatch.setattr(
            "sys.argv", ["claude-cron", "--config", str(tmp_path / "gone.yaml")]
        )
        with pytest.raises(SystemExit, match="config not found"):
            cron_mod.main()

    def test_a_broken_config_names_the_error(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        bad = tmp_path / "cron.yaml"
        bad.write_text("entries: [unclosed")
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(bad)])
        with pytest.raises(SystemExit, match="config error"):
            cron_mod.main()

    def test_a_good_config_starts_the_daemon_and_exits_zero(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        ran: list[str] = []

        def fake_asyncio_run(coro):
            coro.close()
            ran.append("ran")

        monkeypatch.setattr(cron_mod.asyncio, "run", fake_asyncio_run)
        assert cron_mod.main() == 0
        assert ran == ["ran"]

    def test_its_alerts_are_not_filtered_to_cron_origin(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        """The cron-origin filter is for the job worker, which also runs chat jobs.
        Behind it, the start's missed-fires alert (a daemon origin) was dropped."""
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from claude_on_the_fly.jobs import alerts, registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        built: list[dict] = []

        def fake_build(**kwargs):
            built.append(kwargs)

        monkeypatch.setattr(alerts, "live_alert_sink", fake_build)
        monkeypatch.setattr(cron_mod.asyncio, "run", lambda coro: coro.close())
        assert cron_mod.main() == 0
        assert built == [{"cron_only": False}]

    def test_a_keyboard_interrupt_is_a_clean_exit(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        """Ctrl-C on a foreground daemon is how it is normally stopped; a traceback
        there would look like a crash."""
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())

        def interrupted(coro):
            coro.close()
            raise KeyboardInterrupt

        monkeypatch.setattr(cron_mod.asyncio, "run", interrupted)
        assert cron_mod.main() == 0

    def test_a_legacy_config_is_migrated_once_and_reported(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging, capsys
    ):
        """Only on the default path: an operator who passed --config chose that file
        and must not have a different one rewritten under them."""
        monkeypatch.setattr("sys.argv", ["claude-cron"])
        config = self._config(tmp_path)
        monkeypatch.setattr(
            cron_mod, "migrate_legacy_config", lambda: "moved jobs.yaml -> cron.yaml"
        )
        monkeypatch.setattr(cron_mod, "resolve_config_path", lambda _a: config)
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        monkeypatch.setattr(cron_mod.asyncio, "run", lambda coro: coro.close())
        assert cron_mod.main() == 0
        assert "moved jobs.yaml" in capsys.readouterr().err

    def test_an_explicit_config_skips_the_migration(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        migrations: list[int] = []
        monkeypatch.setattr(
            cron_mod,
            "migrate_legacy_config",
            lambda: (migrations.append(1), None)[1],
        )
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        monkeypatch.setattr(cron_mod.asyncio, "run", lambda coro: coro.close())
        cron_mod.main()
        assert migrations == []

    def test_nothing_to_migrate_prints_nothing(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging, capsys
    ):
        monkeypatch.setattr("sys.argv", ["claude-cron"])
        config = self._config(tmp_path)
        monkeypatch.setattr(cron_mod, "migrate_legacy_config", lambda: None)
        monkeypatch.setattr(cron_mod, "resolve_config_path", lambda _a: config)
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        monkeypatch.setattr(cron_mod.asyncio, "run", lambda coro: coro.close())
        cron_mod.main()
        assert "cron:" not in capsys.readouterr().err


class TestTelegramMain:
    def test_the_preflight_result_is_what_the_frontend_is_built_from(
        self, monkeypatch, no_dotenv
    ):
        """Preflight resolves the token and the allowed user; building the frontend
        from anything else would let an unvalidated config start."""
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-telegram"])
        monkeypatch.setattr(preflight, "run_telegram", lambda: ("tok-123", 4242))
        built: list[tuple] = []
        monkeypatch.setattr(
            telegram_mod,
            "TelegramFrontend",
            lambda *, token, allowed_user_id: built.append((token, allowed_user_id)),
        )
        monkeypatch.setattr(telegram_mod.asyncio, "run", lambda coro: coro.close())
        telegram_mod.main()
        assert built == [("tok-123", 4242)]

    def test_a_failed_preflight_stops_before_the_frontend_is_built(
        self, monkeypatch, no_dotenv
    ):
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-telegram"])
        monkeypatch.setattr(
            preflight,
            "run_telegram",
            lambda: (_ for _ in ()).throw(SystemExit("TELEGRAM_BOT_TOKEN missing")),
        )
        monkeypatch.setattr(
            telegram_mod,
            "TelegramFrontend",
            lambda **_kw: pytest.fail("built a frontend from an invalid config"),
        )
        with pytest.raises(SystemExit, match="TELEGRAM_BOT_TOKEN missing"):
            telegram_mod.main()


class TestSlackMain:
    def _preflight(self):
        return "xapp-tok", "xoxb-tok", "U_SELF"

    def test_the_preflight_result_is_what_the_frontend_is_built_from(
        self, monkeypatch, no_dotenv
    ):
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-slack"])
        monkeypatch.setattr(preflight, "run_slack", self._preflight)
        built: list[dict] = []
        monkeypatch.setattr(
            slack_mod, "SlackFrontend", lambda **kwargs: built.append(kwargs)
        )
        monkeypatch.setattr(slack_mod.asyncio, "run", lambda coro: coro.close())
        slack_mod.main()
        assert built[0] == {
            "app_token": "xapp-tok",
            "token": "xoxb-tok",
            "user_id": "U_SELF",
            # Team/bot binding from auth.test. Empty team_id only reaches
            # here under security.strict_config: warn -- enforce refuses
            # to start unbound in preflight -- and the frontend then runs
            # without a team binding (it does not bind on connect).
            "bot_id": "",
            "team_id": "",
        }

    def test_the_sender_lists_are_left_unset_so_they_read_live(
        self, monkeypatch, no_dotenv
    ):
        """Passing them would pin them, and adding an allowed sender would be back to
        needing a restart."""
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-slack"])
        monkeypatch.setattr(preflight, "run_slack", self._preflight)
        built: list[dict] = []
        monkeypatch.setattr(
            slack_mod, "SlackFrontend", lambda **kwargs: built.append(kwargs)
        )
        monkeypatch.setattr(slack_mod.asyncio, "run", lambda coro: coro.close())
        slack_mod.main()
        for key in (
            "allowed_user_ids",
            "blocked_senders",
            "allowed_bot_ids",
            "silent_sender_ids",
        ):
            assert key not in built[0], key

    def test_the_manifest_flag_generates_and_exits(self, monkeypatch, no_dotenv):
        """It must not fall through into starting a daemon: the operator asked for a
        file, not a running bot."""
        from claude_on_the_fly import preflight

        monkeypatch.setattr(
            "sys.argv",
            ["claude-slack", "--manifest", "--mode", "bot", "--name", "cof"],
        )
        monkeypatch.setattr(
            preflight,
            "run_slack",
            lambda: pytest.fail("started a daemon on a --manifest run"),
        )
        seen: list[dict] = []
        monkeypatch.setattr(
            slack_manifest, "generate", lambda **kwargs: (seen.append(kwargs), 0)[1]
        )
        with pytest.raises(SystemExit) as caught:
            slack_mod.main()
        assert caught.value.code == 0
        assert seen[0]["mode"] == "bot"
        assert seen[0]["name"] == "cof"

    def test_the_manifest_flag_passes_the_command_and_output_path_through(
        self, monkeypatch, no_dotenv, tmp_path
    ):
        monkeypatch.setattr(
            "sys.argv",
            [
                "claude-slack",
                "--manifest",
                "--command",
                "/cof-hoss",
                "--out",
                str(tmp_path / "manifest.json"),
            ],
        )
        seen: list[dict] = []
        monkeypatch.setattr(
            slack_manifest, "generate", lambda **kwargs: (seen.append(kwargs), 0)[1]
        )
        with pytest.raises(SystemExit):
            slack_mod.main()
        assert seen[0]["command"] == "/cof-hoss"
        assert seen[0]["out"].endswith("manifest.json")


class TestCronRunLoop:
    """The inner coroutine main() actually runs: signal handlers, the heartbeat, and
    the teardown that removes the heartbeat file so the TUI stops calling it live."""

    def _config(self, tmp_path: Path) -> Path:
        path = tmp_path / "cron.yaml"
        path.write_text(
            yaml.safe_dump(
                {"entries": [{"name": "a", "cron": "* * * * *", "prompt": "x"}]}
            )
        )
        return path

    def _stub_daemon(self, monkeypatch):
        from unittest.mock import AsyncMock

        daemon = MagicMock()
        daemon.run = AsyncMock()
        daemon.stop = AsyncMock()
        monkeypatch.setattr(cron_mod, "CronDaemon", lambda **_kw: daemon)
        return daemon

    def _stub_heartbeat(self, monkeypatch, tmp_path):
        from unittest.mock import AsyncMock

        from claude_on_the_fly import heartbeat as heartbeat_mod

        writer = MagicMock()
        writer.run = AsyncMock()
        writer.path = tmp_path / "cron.json"
        writer.path.write_text("{}")
        writer.remove_owned.side_effect = lambda: writer.path.unlink(missing_ok=True)
        monkeypatch.setattr(
            heartbeat_mod, "HeartbeatWriter", lambda _role, **_kwargs: writer
        )
        return writer

    def test_the_daemon_runs_and_the_heartbeat_is_cleaned_up(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        """A heartbeat file left behind makes `claude-tui` report a daemon that is not
        there, and the startup guard then refuses to start a real one."""
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        daemon = self._stub_daemon(monkeypatch)
        writer = self._stub_heartbeat(monkeypatch, tmp_path)

        assert cron_mod.main() == 0
        daemon.run.assert_awaited_once()
        assert not writer.path.exists(), "the heartbeat file outlived the daemon"

    def test_an_already_removed_heartbeat_is_not_an_error(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        self._stub_daemon(monkeypatch)
        writer = self._stub_heartbeat(monkeypatch, tmp_path)
        writer.path.unlink()
        assert cron_mod.main() == 0

    def test_the_heartbeat_is_torn_down_even_when_the_daemon_raises(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging
    ):
        config = self._config(tmp_path)
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(config)])
        from unittest.mock import AsyncMock

        from claude_on_the_fly.jobs import registry

        monkeypatch.setattr(registry, "make_queue", lambda: MagicMock())
        daemon = self._stub_daemon(monkeypatch)
        daemon.run = AsyncMock(side_effect=RuntimeError("queue vanished"))
        writer = self._stub_heartbeat(monkeypatch, tmp_path)

        with pytest.raises(RuntimeError, match="queue vanished"):
            cron_mod.main()
        assert not writer.path.exists()


class TestSecondInstanceIsRefusedCleanly:
    """A duplicate daemon is an operator mistake, not a crash.

    `live_pid` cannot catch every case: a heartbeat old enough to read as dead
    while its process still runs reaches `claim()` and loses the lock race. That
    is exactly when the operator most needs a sentence instead of a traceback.
    """

    def _claimed(self, frontend: str):
        from claude_on_the_fly.heartbeat import InstanceAlreadyClaimed

        def raise_claimed(_coro):
            _coro.close()
            raise InstanceAlreadyClaimed(frontend, "4242")

        return raise_claimed

    def test_cron_prints_one_line_and_exits_two(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging, capsys
    ):
        path = tmp_path / "cron.yaml"
        path.write_text(
            yaml.safe_dump(
                {"entries": [{"name": "a", "cron": "* * * * *", "prompt": "x"}]}
            )
        )
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(path)])
        monkeypatch.setattr(cron_mod.asyncio, "run", self._claimed("cron"))

        assert cron_mod.main() == 2
        err = capsys.readouterr().err
        assert "claude-cron: cron daemon is already running" in err
        assert "Traceback" not in err

    def test_telegram_prints_one_line_and_exits_two(
        self, monkeypatch, no_dotenv, capsys
    ):
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-telegram"])
        monkeypatch.setattr(preflight, "run_telegram", lambda: ("tok-123", 4242))
        monkeypatch.setattr(telegram_mod, "TelegramFrontend", lambda **_kw: MagicMock())
        monkeypatch.setattr(telegram_mod.asyncio, "run", self._claimed("telegram"))

        with pytest.raises(SystemExit) as exc:
            telegram_mod.main()
        assert exc.value.code == 2
        assert "claude-telegram: telegram daemon is already running" in (
            capsys.readouterr().err
        )

    def test_slack_prints_one_line_and_exits_two(self, monkeypatch, no_dotenv, capsys):
        from claude_on_the_fly import preflight

        monkeypatch.setattr("sys.argv", ["claude-slack"])
        monkeypatch.setattr(
            preflight, "run_slack", lambda: ("xapp-tok", "xoxb-tok", "U_SELF")
        )
        monkeypatch.setattr(slack_mod, "SlackFrontend", lambda **_kw: MagicMock())
        monkeypatch.setattr(slack_mod.asyncio, "run", self._claimed("slack"))

        with pytest.raises(SystemExit) as exc:
            slack_mod.main()
        assert exc.value.code == 2
        assert "claude-slack: slack daemon is already running" in (
            capsys.readouterr().err
        )

    def test_an_unlockable_state_dir_refuses_the_same_way(
        self, tmp_path, monkeypatch, no_dotenv, no_daemon_logging, capsys
    ):
        from claude_on_the_fly.heartbeat import InstanceLockUnavailable

        path = tmp_path / "cron.yaml"
        path.write_text(
            yaml.safe_dump(
                {"entries": [{"name": "a", "cron": "* * * * *", "prompt": "x"}]}
            )
        )
        monkeypatch.setattr("sys.argv", ["claude-cron", "--config", str(path)])

        def raise_unlockable(_coro):
            _coro.close()
            raise InstanceLockUnavailable(
                "cron", tmp_path / "cron.instance.lock", OSError("No locks available")
            )

        monkeypatch.setattr(cron_mod.asyncio, "run", raise_unlockable)
        assert cron_mod.main() == 2
        assert "without file locking" in capsys.readouterr().err


class TestMigrateWorkspacesFlag:
    """`--migrate-workspaces` plans, prints, and only moves with `--apply`."""

    def test_slack_dry_run_prints_the_plan_and_moves_nothing(
        self, monkeypatch, no_dotenv, capsys, tmp_path
    ):
        from claude_on_the_fly import migration

        monkeypatch.setattr("sys.argv", ["claude-slack", "--migrate-workspaces"])
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
        monkeypatch.setenv("SLACK_TOKEN", "xoxb-test")
        monkeypatch.setattr(
            migration, "SlackDirectory", lambda client: lambda kind, label: "dm/U1"
        )
        old = tmp_path / "workspaces" / "slack" / "dm-hoss-1786342813-662689"
        old.mkdir(parents=True)
        with pytest.raises(SystemExit) as exit_info:
            slack_mod.main()
        assert exit_info.value.code == 0
        out = capsys.readouterr().out
        assert "dm-hoss-1786342813-662689 -> slack/dm/U1  sessions=" in out
        assert "dry run" in out
        assert old.is_dir()

    def test_slack_apply_moves(self, monkeypatch, no_dotenv, capsys, tmp_path):
        from claude_on_the_fly import migration

        monkeypatch.setattr(
            "sys.argv", ["claude-slack", "--migrate-workspaces", "--apply"]
        )
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
        monkeypatch.setenv("SLACK_TOKEN", "xoxb-test")
        monkeypatch.setattr(
            migration, "SlackDirectory", lambda client: lambda kind, label: "dm/U1"
        )
        old = tmp_path / "workspaces" / "slack" / "dm-hoss-1786342813-662689"
        old.mkdir(parents=True)
        (old / "a.txt").write_text("a")
        with pytest.raises(SystemExit) as exit_info:
            slack_mod.main()
        assert exit_info.value.code == 0
        assert "moved 1 directories" in capsys.readouterr().out
        assert (tmp_path / "workspaces" / "slack" / "dm" / "U1" / "a.txt").is_file()
        assert not old.exists()

    def test_slack_reads_the_token_from_the_data_dir_env_file(
        self, monkeypatch, no_dotenv, capsys, tmp_path
    ):
        """A hand-run CLI has no supervisor to merge `.env` in, so it merges the
        file itself; otherwise the token beside the workspaces is invisible."""
        from claude_on_the_fly import migration

        monkeypatch.setattr("sys.argv", ["claude-slack", "--migrate-workspaces"])
        monkeypatch.setattr(slack_mod, "DATA_DIR", tmp_path)
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", tmp_path)
        for name in ("SLACK_TOKEN", "SLACK_USER_TOKEN", "SLACK_BOT_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        (tmp_path / ".env").write_text("SLACK_TOKEN=xoxb-from-file\n")
        seen: list[str] = []

        def directory(client):
            seen.append(client.token)
            return lambda kind, label: None

        monkeypatch.setattr(migration, "SlackDirectory", directory)
        with pytest.raises(SystemExit) as exit_info:
            slack_mod.main()
        assert exit_info.value.code == 0
        assert seen == ["xoxb-from-file"]

    def test_slack_refuses_without_a_token(self, monkeypatch, no_dotenv, capsys):
        monkeypatch.setattr("sys.argv", ["claude-slack", "--migrate-workspaces"])
        for name in ("SLACK_TOKEN", "SLACK_USER_TOKEN", "SLACK_BOT_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        with pytest.raises(SystemExit) as exit_info:
            slack_mod.main()
        assert exit_info.value.code == 2
        assert "SLACK_TOKEN" in capsys.readouterr().err

    def test_slack_reports_a_refused_lookup_without_a_traceback(
        self, monkeypatch, no_dotenv, capsys
    ):
        from slack_sdk.errors import SlackApiError

        from claude_on_the_fly import migration

        monkeypatch.setattr("sys.argv", ["claude-slack", "--migrate-workspaces"])
        monkeypatch.setenv("SLACK_TOKEN", "xoxb-test")

        def refused(client):
            raise SlackApiError(
                "token_revoked", {"ok": False, "error": "token_revoked"}
            )

        monkeypatch.setattr(migration, "SlackDirectory", refused)
        with pytest.raises(SystemExit) as exit_info:
            slack_mod.main()
        assert exit_info.value.code == 2
        assert "token_revoked" in capsys.readouterr().err

    def test_telegram_dry_run_then_apply(
        self, monkeypatch, no_dotenv, capsys, tmp_path
    ):
        monkeypatch.setattr(telegram_mod, "DATA_DIR", tmp_path)
        old = tmp_path / "workspaces" / "telegram" / "42-20260606-120000"
        old.mkdir(parents=True)
        (old / "a.txt").write_text("a")

        monkeypatch.setattr("sys.argv", ["claude-telegram", "--migrate-workspaces"])
        with pytest.raises(SystemExit) as exit_info:
            telegram_mod.main()
        assert exit_info.value.code == 0
        assert "42-20260606-120000 -> telegram/42  sessions=" in capsys.readouterr().out
        assert old.is_dir()

        monkeypatch.setattr(
            "sys.argv", ["claude-telegram", "--migrate-workspaces", "--apply"]
        )
        with pytest.raises(SystemExit):
            telegram_mod.main()
        assert (tmp_path / "workspaces" / "telegram" / "42" / "a.txt").is_file()


class _EnvLoaded(Exception):
    """Raised in place of the env load, so a main() stops right there."""


@pytest.mark.parametrize(
    ("module", "argv"),
    [
        ("claude_on_the_fly.slack", ["claude-slack"]),
        ("claude_on_the_fly.telegram", ["claude-telegram"]),
        ("claude_on_the_fly.cron", ["claude-cron"]),
        ("claude_on_the_fly.jobs.cli", ["claude-jobs"]),
        ("claude_on_the_fly.watchdog", ["claude-watchdog"]),
    ],
)
def test_every_entry_point_loads_only_the_data_dir_env_file(monkeypatch, module, argv):
    """A bare `load_dotenv()` searched upward and read a stray `.env` in a parent
    checkout. The fence is `envfile.load_into_process`; each daemon must go
    through it, and no path may reach the searching form first."""
    import importlib

    import dotenv

    from claude_on_the_fly import envfile

    def searching_load(*args, **kwargs):
        raise AssertionError("load_dotenv called directly, bypassing envfile")

    def loaded():
        raise _EnvLoaded

    monkeypatch.setattr(dotenv, "load_dotenv", searching_load)
    monkeypatch.setattr(envfile, "load_into_process", loaded)
    monkeypatch.setattr("sys.argv", argv)
    main = importlib.import_module(module).main

    with pytest.raises(_EnvLoaded):
        main()

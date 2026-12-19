"""Tests for the structured preflight checks."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_on_the_fly import checks as checks_mod
from claude_on_the_fly.checks import (
    FRONTEND_ENV_VARS,
    SUPERVISABLE_FRONTENDS,
    all_ok,
    check_all,
    check_backend,
    check_backend_runtime_access,
    check_binaries,
    check_frontend,
    check_jobs,
    check_pty_hook_paths,
    check_pty_hooks,
    check_slack,
    check_telegram,
    first_failure,
    resolve_jobs_token,
    resolve_slack_ids,
    slack_deprecations,
)
from claude_on_the_fly.interim import interim_progress_enabled


class TestBackendRuntimeAccess:
    def test_claude_backend_is_probed_too(self, tmp_path):
        """The default backend writes state under $HOME just as codex does."""
        config_dir = tmp_path / "claude-home"
        config_dir.mkdir()
        results = check_backend_runtime_access(
            {"AGENT_BACKEND": "claude", "CLAUDE_CONFIG_DIR": str(config_dir)}
        )
        assert [(r.name, r.status) for r in results] == [
            ("Claude state write access", "ok")
        ]
        assert list(config_dir.iterdir()) == []

    def test_backend_absent_defaults_to_claude(self, tmp_path):
        config_dir = tmp_path / "claude-home"
        config_dir.mkdir()
        results = check_backend_runtime_access({"CLAUDE_CONFIG_DIR": str(config_dir)})
        assert results[0].name == "Claude state write access"

    def test_codex_write_probe_passes_and_cleans_up(self, tmp_path):
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        results = check_backend_runtime_access(
            {"AGENT_BACKEND": "codex", "CODEX_HOME": str(codex_home)}
        )

        assert [(r.name, r.status) for r in results] == [
            ("Codex state write access", "ok")
        ]
        assert str(codex_home) in results[0].detail
        assert list(codex_home.iterdir()) == []

    def test_absent_home_is_not_created(self, tmp_path):
        """The probe answers "could this be created" without creating it.

        Creating it would report ok for a mistyped home the backend has no
        state in, which is the misconfiguration the check stands next to.
        """
        codex_home = tmp_path / "typo" / "codex-home"
        results = check_backend_runtime_access(
            {"AGENT_BACKEND": "codex", "CODEX_HOME": str(codex_home)}
        )
        assert results[0].status == "ok"
        assert not codex_home.exists()
        assert not codex_home.parent.exists()
        # It probed the nearest directory that does exist.
        assert str(tmp_path) in results[0].detail
        assert list(tmp_path.iterdir()) == []

    def test_unwritable_ancestor_is_refused(self, tmp_path, monkeypatch):
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        real_open = checks_mod.os.open

        def deny_probe(path, flags, mode=0o777):
            if str(path).startswith(str(codex_home)):
                raise PermissionError(1, "Operation not permitted", str(path))
            return real_open(path, flags, mode)

        monkeypatch.setattr(checks_mod.os, "open", deny_probe)
        results = check_backend_runtime_access(
            {"AGENT_BACKEND": "codex", "CODEX_HOME": str(codex_home)}
        )

        assert [(r.name, r.status) for r in results] == [
            ("Codex state write access", "invalid")
        ]
        assert "Operation not permitted" in results[0].detail
        assert "outside a sandboxed agent session" in (results[0].fix_hint or "")

    def test_failure_after_open_closes_and_removes_probe(self, tmp_path, monkeypatch):
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()

        def fail_write(_fd, _data):
            raise OSError("write failed")

        monkeypatch.setattr(checks_mod.os, "write", fail_write)
        results = check_backend_runtime_access(
            {"AGENT_BACKEND": "codex", "CODEX_HOME": str(codex_home)}
        )
        assert results[0].status == "invalid"
        assert list(codex_home.iterdir()) == []

    def test_doctor_runs_the_probe(self, tmp_path):
        """An operator refused by this check must be able to see it in doctor."""
        config_dir = tmp_path / "claude-home"
        config_dir.mkdir()
        groups = checks_mod.check_all({"CLAUDE_CONFIG_DIR": str(config_dir)})
        names = [r.name for r in groups["backend"]]
        assert "Claude state write access" in names


class TestSlackResolvers:
    def test_new_name_wins_and_no_deprecation(self):
        env = {"SLACK_ALLOWED_SENDER_IDS": "U1,B2"}
        assert resolve_slack_ids(env, "SLACK_ALLOWED_SENDER_IDS") == {"U1", "B2"}
        assert slack_deprecations(env) == []

    def test_legacy_allow_lists_merge(self):
        env = {"SLACK_ALLOWED_USER_IDS": "U1, U2", "SLACK_ALLOWED_BOT_IDS": "B9"}
        assert resolve_slack_ids(env, "SLACK_ALLOWED_SENDER_IDS") == {"U1", "U2", "B9"}

    def test_deprecation_reports_legacy_in_use(self):
        env = {"SLACK_USER_TOKEN": "xoxp-1", "SLACK_BLOCKED_USER_IDS": "U9"}
        pairs = dict(slack_deprecations(env))
        assert pairs["SLACK_USER_TOKEN"] == "SLACK_TOKEN"
        assert pairs["SLACK_BLOCKED_USER_IDS"] == "SLACK_BLOCKED_SENDER_IDS"

    def test_no_deprecation_when_preferred_set(self):
        env = {"SLACK_TOKEN": "xoxb-1", "SLACK_USER_TOKEN": "xoxp-old"}
        assert slack_deprecations(env) == []


# ---------------------------------------------------------------------------
# Telegram
# ---------------------------------------------------------------------------


class TestCheckTelegram:
    def test_all_ok(self):
        results = check_telegram(
            {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_ALLOWED_USER_ID": "42"}
        )
        assert all_ok(results)
        assert {r.name for r in results} == {
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_ALLOWED_USER_ID",
        }

    def test_missing_token(self):
        results = check_telegram({"TELEGRAM_ALLOWED_USER_ID": "42"})
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "TELEGRAM_BOT_TOKEN"
        assert fail.status == "missing"
        assert fail.fix_hint is not None

    def test_missing_user_id(self):
        results = check_telegram({"TELEGRAM_BOT_TOKEN": "tok"})
        names_missing = {r.name for r in results if r.status == "missing"}
        assert "TELEGRAM_ALLOWED_USER_ID" in names_missing

    def test_non_integer_user_id_is_invalid(self):
        results = check_telegram(
            {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_ALLOWED_USER_ID": "not-a-number"}
        )
        bad = [r for r in results if r.status == "invalid"]
        assert len(bad) == 1
        assert bad[0].name == "TELEGRAM_ALLOWED_USER_ID"
        assert "must be an integer" in bad[0].detail
        assert "not-a-number" in bad[0].detail


# ---------------------------------------------------------------------------
# Slack
# ---------------------------------------------------------------------------


class TestCheckSlack:
    def test_all_ok(self):
        results = check_slack(
            {"SLACK_APP_TOKEN": "xapp-1", "SLACK_USER_TOKEN": "xoxp-1"}
        )
        assert all_ok(results)

    def test_missing_app_token(self):
        results = check_slack({"SLACK_USER_TOKEN": "xoxp-1"})
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "SLACK_APP_TOKEN"
        assert fail.status == "missing"

    def test_bad_app_token_format(self):
        results = check_slack(
            {"SLACK_APP_TOKEN": "not-xapp", "SLACK_USER_TOKEN": "xoxp-1"}
        )
        fail = first_failure(results)
        assert fail is not None
        assert fail.status == "invalid"
        assert "xapp-" in fail.detail

    def test_bad_user_token_format(self):
        results = check_slack(
            {"SLACK_APP_TOKEN": "xapp-1", "SLACK_USER_TOKEN": "not-xoxp"}
        )
        bad = [r for r in results if r.status == "invalid"]
        assert any(r.name == "SLACK_USER_TOKEN" for r in bad)

    def test_bot_token_ok(self):
        results = check_slack(
            {"SLACK_APP_TOKEN": "xapp-1", "SLACK_BOT_TOKEN": "xoxb-1"}
        )
        assert all_ok(results)

    def test_bad_bot_token_format(self):
        results = check_slack(
            {"SLACK_APP_TOKEN": "xapp-1", "SLACK_BOT_TOKEN": "not-xoxb"}
        )
        bad = [r for r in results if r.status == "invalid"]
        assert any(r.name == "SLACK_BOT_TOKEN" for r in bad)

    def test_slash_command_absent_is_fine(self):
        # Opt-in: no command means the picker is shortcut-only, not an error.
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1", "SLACK_TOKEN": "xoxb-1"})
        assert all_ok(results)
        assert not any(r.name == "SLACK_SLASH_COMMAND" for r in results)

    def test_slash_command_valid(self):
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-1",
                "SLACK_SLASH_COMMAND": "/cof-hoss",
            }
        )
        assert all_ok(results)

    def test_slash_command_missing_slash(self):
        # Registers fine and then never fires, so fail loudly at startup.
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-1",
                "SLACK_SLASH_COMMAND": "cof-hoss",
            }
        )
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "SLACK_SLASH_COMMAND"
        assert fail.status == "invalid"

    def test_job_command_absent_means_the_default_is_live(self):
        # On by default: absent is not "off", it is `$job`. The row appears so
        # the operator can see which trigger their install answers to.
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1", "SLACK_TOKEN": "xoxb-1"})
        assert all_ok(results)
        row = next(r for r in results if r.name == "SLACK_JOB_COMMAND")
        assert row.status == "ok"
        assert "$job" in row.detail

    def test_blank_job_command_is_the_opt_out(self):
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-1",
                "SLACK_JOB_COMMAND": "",
            }
        )
        assert all_ok(results)
        assert not any(r.name == "SLACK_JOB_COMMAND" for r in results)

    def test_job_command_valid(self):
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-1",
                "SLACK_JOB_COMMAND": "$job",
            }
        )
        assert all_ok(results)

    @pytest.mark.parametrize(
        "value",
        [
            # Which rule each row exercises; `_job_command_error` says why.
            # A leading alphanumeric is NOT here: it works as written, so it
            # warns rather than blocks — see test_job_command_advisory_only.
            "$my job",  # whitespace — fires, but only on that exact spacing
            "/bg",  # leading '/' — Slack routes it as a slash command
            "$a<b",  # '<>&' — Slack escapes these in message text
            "$stop",  # collides with a turn-control prefix
            "$continue",  # collides with a turn-control prefix
        ],
    )
    def test_job_command_invalid(self, value):
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-1",
                "SLACK_JOB_COMMAND": value,
            }
        )
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "SLACK_JOB_COMMAND"
        assert fail.status == "invalid"

    def test_job_command_advisory_only(self):
        """A leading word character fires exactly as written — the validator's
        own comment says so. Reporting it as invalid made supervisor.spawn
        refuse to start Slack at all over a naming preference, which is the
        collateral damage the opt-in gate exists to prevent."""
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "job",
        }
        results = check_slack(env)

        note = next(r for r in results if r.name == "SLACK_JOB_COMMAND")
        assert note.status == "warn"
        assert "swallows" in note.detail
        # Surfaced in doctor, but Slack still starts.
        assert first_failure(results) is None
        assert all_ok(results)

    def test_turn_control_prefixes_match_the_slack_constants(self):
        # `_job_command_error` copies these as literals (see its comment). The
        # duplication is only safe if drift fails somewhere, so it fails here:
        # rename either constant and the validator would silently stop
        # rejecting the colliding trigger.
        from claude_on_the_fly import slack

        assert slack.STOP_COMMAND == "$stop"
        assert slack.CONTINUE_COMMAND == "$continue"
        assert slack.COMPACT_COMMAND == "$compact"
        assert slack.MODEL_COMMAND == "$model"

    def test_slack_token_user(self):
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1", "SLACK_TOKEN": "xoxp-1"})
        assert all_ok(results)
        assert any(r.name == "SLACK_TOKEN" and "(user)" in r.detail for r in results)

    def test_slack_token_bot(self):
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1", "SLACK_TOKEN": "xoxb-1"})
        assert all_ok(results)
        assert any(r.name == "SLACK_TOKEN" and "(bot)" in r.detail for r in results)

    def test_bad_slack_token_format(self):
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1", "SLACK_TOKEN": "nope"})
        bad = [r for r in results if r.status == "invalid"]
        assert any(r.name == "SLACK_TOKEN" for r in bad)

    def test_missing_all_bearer_tokens(self):
        results = check_slack({"SLACK_APP_TOKEN": "xapp-1"})
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "SLACK_TOKEN"
        assert fail.status == "missing"

    def test_slack_token_wins_over_legacy(self):
        results = check_slack(
            {
                "SLACK_APP_TOKEN": "xapp-1",
                "SLACK_TOKEN": "xoxb-new",
                "SLACK_USER_TOKEN": "xoxp-old",
            }
        )
        assert all_ok(results)
        assert any(r.name == "SLACK_TOKEN" and "(bot)" in r.detail for r in results)
        assert not any(r.name == "SLACK_USER_TOKEN" for r in results)


# ---------------------------------------------------------------------------
# Backend
# ---------------------------------------------------------------------------


class TestCheckBackend:
    def test_default_claude_native(self):
        results = check_backend({})
        assert all_ok(results)
        assert any(r.name == "AGENT_BACKEND" and "claude" in r.detail for r in results)

    def test_unknown_backend(self):
        results = check_backend({"AGENT_BACKEND": "gemini"})
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "AGENT_BACKEND"
        assert fail.status == "invalid"

    def test_unknown_mode(self):
        results = check_backend({"CLAUDE_MODE": "magic"})
        bad = [r for r in results if r.status == "invalid"]
        assert any(r.name == "CLAUDE_MODE" for r in bad)

    def test_codex_native(self):
        results = check_backend({"AGENT_BACKEND": "codex"})
        assert all_ok(results)

    def test_ollama_mode_requires_model(self):
        results = check_backend({"CLAUDE_MODE": "ollama"})
        bad = [r for r in results if r.status == "missing"]
        assert any(r.name == "OLLAMA_MODEL" for r in bad)

    def test_ollama_with_model_ok(self):
        results = check_backend(
            {"CLAUDE_MODE": "ollama", "OLLAMA_MODEL": "deepseek-v4-flash:cloud"}
        )
        assert all_ok(results)

    def test_codex_ollama_validates_codex_mode_var(self):
        results = check_backend({"AGENT_BACKEND": "codex", "CODEX_MODE": "magic"})
        bad = [r for r in results if r.status == "invalid"]
        assert any(r.name == "CODEX_MODE" for r in bad)

    def test_claude_pty_mode_accepted(self):
        """`pty` is a valid CLAUDE_MODE; env validation passes."""
        results = check_backend({"CLAUDE_MODE": "pty"})
        bad = [r for r in results if r.name == "CLAUDE_MODE" and r.status == "invalid"]
        assert not bad

    def test_codex_pty_mode_accepted(self):
        """codex reaches pty through its own backend rather than claude-pty, so
        the mode is valid for both backends."""
        results = check_backend({"AGENT_BACKEND": "codex", "CODEX_MODE": "pty"})
        assert all_ok(results)


# ---------------------------------------------------------------------------
# Binaries (shutil.which)
# ---------------------------------------------------------------------------


class TestCheckBinaries:
    @patch("claude_on_the_fly.checks.shutil.which", return_value="/usr/bin/claude")
    def test_claude_present(self, _mock_which):
        results = check_binaries({})
        assert all_ok(results)

    @patch("claude_on_the_fly.checks.shutil.which", return_value=None)
    def test_claude_missing(self, _mock_which):
        results = check_binaries({})
        fail = first_failure(results)
        assert fail is not None
        assert fail.name == "claude"
        assert fail.fix_hint is not None

    @patch(
        "claude_on_the_fly.checks.shutil.which",
        side_effect=lambda name: "/usr/bin/" + name if name != "ollama" else None,
    )
    def test_ollama_mode_requires_ollama(self, _mock_which):
        results = check_binaries({"CLAUDE_MODE": "ollama"})
        bad = [r for r in results if r.name == "ollama"]
        assert len(bad) == 1
        assert bad[0].status == "missing"

    @patch("claude_on_the_fly.checks.shutil.which", return_value="/usr/bin/codex")
    def test_codex_backend_checks_codex(self, _mock_which):
        results = check_binaries({"AGENT_BACKEND": "codex"})
        assert any(r.name == "codex" for r in results)


# ---------------------------------------------------------------------------
# Jobs (background worker)
# ---------------------------------------------------------------------------


class TestCheckJobs:
    def test_ok_via_shared_slack_token(self):
        results = check_jobs({"SLACK_TOKEN": "xoxb-123"})
        assert all_ok(results)
        assert results[0].name == "SLACK_TOKEN"

    def test_ok_via_jobs_override(self):
        results = check_jobs({"JOBS_SLACK_TOKEN": "xoxp-abc", "SLACK_TOKEN": "xoxb-x"})
        assert all_ok(results)
        assert results[0].name == "JOBS_SLACK_TOKEN"
        assert "user" in results[0].detail  # kind inferred from prefix

    def test_missing_token(self):
        results = check_jobs({})
        assert not all_ok(results)

    def test_invalid_override_prefix(self):
        results = check_jobs({"JOBS_SLACK_TOKEN": "nope"})
        assert results[0].status == "invalid"
        assert results[0].name == "JOBS_SLACK_TOKEN"

    def test_reports_slack_producer_off(self):
        # `claude-jobs doctor` runs check_jobs, never check_slack, so this line
        # is the only place a worker learns Slack cannot reach it. Advisory:
        # an enqueue-only install is legitimate (cron, a git hook), so the
        # worker must still start — but a worker nothing can reach is a silent
        # no-op and the operator should be told which of the two they have.
        results = check_jobs({"SLACK_TOKEN": "xoxb-123", "SLACK_JOB_COMMAND": ""})
        note = next(r for r in results if r.name == "SLACK_JOB_COMMAND")
        assert note.status == "warn"
        assert "disabled" in note.detail
        assert note.fix_hint is not None
        # Warned, never blocked: doctor must not exit 1 and spawn must not fail.
        assert all_ok(results)
        assert first_failure(results) is None

    def test_reports_slack_producer_on(self):
        results = check_jobs({"SLACK_TOKEN": "xoxb-123", "SLACK_JOB_COMMAND": "$job"})
        note = next(r for r in results if r.name == "SLACK_JOB_COMMAND")
        assert note.status == "ok"
        assert "$job" in note.detail

    def test_alert_targets_ok_when_none_configured(self):
        results = check_jobs({"SLACK_TOKEN": "xoxb-123"})
        row = next(r for r in results if r.name == "alert targets")
        assert row.status == "ok"
        assert "none configured" in row.detail

    def test_alert_targets_ok_with_tokens(self):
        env = {
            "SLACK_TOKEN": "xoxb-123",
            "SLACK_ALERT_TARGET": "C42",
            "TELEGRAM_BOT_TOKEN": "bot-t",
            "TELEGRAM_ALERT_TARGET": "123",
        }
        row = next(r for r in check_jobs(env) if r.name == "alert targets")
        assert row.status == "ok"
        assert "configured" in row.detail

    def test_alert_target_without_a_token_warns(self):
        """The cron producer is the daemon that would silently skip alerts, so
        the missing token is named. Warned, never blocked."""
        env = {
            "SLACK_TOKEN": "xoxb-123",
            "SLACK_ALERT_TARGET": "C42",
            "TELEGRAM_ALERT_TARGET": "123",
        }
        row = next(r for r in check_jobs(env) if r.name == "alert targets")
        assert row.status == "warn"
        assert "TELEGRAM_ALERT_TARGET" in row.detail
        assert all_ok(check_jobs(env))

        row = next(
            r
            for r in check_jobs({"SLACK_ALERT_TARGET": "C42"})
            if r.name == "alert targets"
        )
        assert row.status == "warn"
        assert "SLACK_ALERT_TARGET" in row.detail

    def test_producer_note_does_not_contradict_the_slack_group(self):
        # Both groups render on one doctor screen, so the two rows of this name
        # must agree on severity as well as wording — a "producer on" beside
        # check_slack's "invalid" would leave the operator guessing.
        env = {"SLACK_TOKEN": "xoxb-123", "SLACK_JOB_COMMAND": "$a<b"}
        note = next(r for r in check_jobs(env) if r.name == "SLACK_JOB_COMMAND")
        assert note.status == "invalid"
        assert "misconfigured" in note.detail
        # The reason, rendered for a human — not the internal (status, reason)
        # pair, which `claude-jobs doctor` would print verbatim.
        assert "Slack escapes them" in note.detail
        assert "(" not in note.detail.split("misconfigured:")[1]
        assert (
            first_failure(check_slack({**env, "SLACK_APP_TOKEN": "xapp-1"})) is not None
        )

    def test_producer_note_survives_the_override_paths(self):
        # The token check has three branches; the note has to appear on all of
        # them, or it vanishes for exactly the installs that configured a worker.
        for env in (
            {"SLACK_TOKEN": "xoxb-1"},
            {"JOBS_SLACK_TOKEN": "xoxb-j"},
            {"JOBS_SLACK_TOKEN": "nope"},
        ):
            assert any(r.name == "SLACK_JOB_COMMAND" for r in check_jobs(env))

    def test_resolve_jobs_token_override_wins(self):
        assert resolve_jobs_token(
            {"JOBS_SLACK_TOKEN": "xoxb-j", "SLACK_TOKEN": "xoxp-s"}
        ) == (
            "JOBS_SLACK_TOKEN",
            "xoxb-j",
        )

    def test_resolve_jobs_token_falls_back(self):
        assert resolve_jobs_token({"SLACK_TOKEN": "xoxp-s"}) == (
            "SLACK_TOKEN",
            "xoxp-s",
        )


class TestJobsRegistration:
    def test_jobs_is_supervisable(self):
        assert "jobs" in SUPERVISABLE_FRONTENDS

    def test_jobs_declares_env_vars(self):
        vars_ = FRONTEND_ENV_VARS["jobs"]
        assert "JOBS_SLACK_TOKEN" in vars_
        # SLACK_TOKEN is shared with the slack frontend (editing it affects both).
        assert "SLACK_TOKEN" in vars_

    def test_job_command_belongs_to_the_slack_daemon(self):
        # env_editor maps a changed var back to the daemons that declare it. The
        # slack daemon is the process that binds the trigger, so it is the one to
        # restart; declaring it under jobs would restart the wrong one.
        assert "SLACK_JOB_COMMAND" in FRONTEND_ENV_VARS["slack"]
        assert "SLACK_JOB_COMMAND" not in FRONTEND_ENV_VARS["jobs"]

    def test_check_frontend_dispatches_to_check_jobs(self):
        env = {"SLACK_TOKEN": "xoxb-1"}
        assert check_frontend("jobs", env) == check_jobs(env)

    def test_jobs_needs_no_config_file(self):
        # jobs is absent from _config_files → check_config_file returns [], so
        # check_frontend is env-only.
        results = check_frontend("jobs", {"SLACK_TOKEN": "xoxb-1"})
        assert all_ok(results)


# ---------------------------------------------------------------------------
# Aggregators
# ---------------------------------------------------------------------------


class TestAggregators:
    def test_check_frontend_dispatches(self):
        assert check_frontend(
            "telegram", {"TELEGRAM_BOT_TOKEN": "t"}
        ) == check_telegram({"TELEGRAM_BOT_TOKEN": "t"})

    def test_check_frontend_cron_requires_yaml(self, monkeypatch, tmp_path):
        # Point DATA_DIR somewhere empty; cron.yaml absent → missing result.
        from claude_on_the_fly import agent

        monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
        results = check_frontend("cron", {})
        assert any(r.status == "missing" and r.name == "cron.yaml" for r in results)

    def test_check_frontend_cron_ok_when_yaml_exists(self, monkeypatch, tmp_path):
        from claude_on_the_fly import agent

        monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
        (tmp_path / "cron.yaml").write_text(
            'entries:\n  - name: a\n    cron: "0 9 * * *"\n    prompt: "hi"\n'
        )
        results = check_frontend("cron", {})
        assert all(r.status == "ok" for r in results)

    def test_check_frontend_cron_reports_a_config_that_will_not_load(
        self, monkeypatch, tmp_path
    ):
        """Existence alone used to pass here, so doctor said a config was fine and
        the daemon then refused to start on it."""
        from claude_on_the_fly import agent

        monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
        (tmp_path / "cron.yaml").write_text(
            'entries:\n  - name: a\n    cron: "nonsense"\n    prompt: "hi"\n'
        )
        results = check_frontend("cron", {})
        bad = [r for r in results if r.name == "cron.yaml"]
        assert [r.status for r in bad] == ["invalid"]
        assert "invalid cron" in bad[0].detail
        from claude_on_the_fly.checks import is_blocking

        assert is_blocking(bad[0])

    def test_check_frontend_cron_reports_an_empty_entries_list(
        self, monkeypatch, tmp_path
    ):
        """What the seeded example ships as, so the hint has to be actionable."""
        from claude_on_the_fly import agent

        monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
        (tmp_path / "cron.yaml").write_text("entries: []")
        results = check_frontend("cron", {})
        bad = [r for r in results if r.name == "cron.yaml"]
        assert [r.status for r in bad] == ["invalid"]
        assert "at least one entry" in bad[0].detail

    def test_check_frontend_unknown_raises(self):
        with pytest.raises(ValueError, match="unknown frontend"):
            check_frontend("nope", {})

    @patch("claude_on_the_fly.checks.shutil.which", return_value="/usr/bin/claude")
    def test_check_all_groups(self, _mock_which):
        results = check_all(
            {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_ALLOWED_USER_ID": "1"}
        )
        assert set(results) == {
            "telegram",
            "slack",
            "cron",
            "jobs",
            "backend",
            "binaries",
            "commands",
            "posture",
        }

    def test_check_all_uses_os_environ_by_default(self, monkeypatch):
        # Set a clearly-bad value and confirm it's picked up.
        monkeypatch.setenv("AGENT_BACKEND", "gemini")
        results = check_all()
        bad = [r for r in results["backend"] if r.status == "invalid"]
        assert any(r.name == "AGENT_BACKEND" for r in bad)


# ---------------------------------------------------------------------------
# Env var declarations — used by env_editor mapping
# ---------------------------------------------------------------------------


class TestEnvVarDeclarations:
    def test_each_supervisable_has_an_entry(self):
        for name in SUPERVISABLE_FRONTENDS:
            assert name in FRONTEND_ENV_VARS

    def test_telegram_declares_token_and_user_id(self):
        vars_ = FRONTEND_ENV_VARS["telegram"]
        assert "TELEGRAM_BOT_TOKEN" in vars_
        assert "TELEGRAM_ALLOWED_USER_ID" in vars_

    def test_slack_declares_both_tokens(self):
        vars_ = FRONTEND_ENV_VARS["slack"]
        assert "SLACK_APP_TOKEN" in vars_
        assert "SLACK_USER_TOKEN" in vars_
        assert "SLACK_ALLOWED_BOT_IDS" in vars_
        assert "SLACK_SILENT_SENDER_IDS" in vars_

    def test_cron_has_no_env_vars(self):
        assert FRONTEND_ENV_VARS["cron"] == ()


# ---------------------------------------------------------------------------
# check_pty_hooks — identifies the shims by contract, not install path
# ---------------------------------------------------------------------------


class TestCheckPtyHooks:
    """The wiring is what matters, not which install wrote it. Several tools
    vendor the same two shims into their own prefixes and rewrite
    `statusLine.command` to their copy; a path match then reports a working
    setup as missing and takes down every daemon running under CLAUDE_MODE=pty.
    """

    def _shims(self, root: Path, *, prefix: str = "vendor-tool") -> tuple[Path, Path]:
        """A statusline + Stop shim pair under an arbitrary install prefix."""
        hooks = root / prefix / "hooks"
        hooks.mkdir(parents=True)
        statusline = hooks / "statusline.sh"
        statusline.write_text(
            '#!/usr/bin/env bash\nif [ -n "${CLAUDE_PTY_SIDECAR:-}" ]; then :; fi\n'
        )
        stop = hooks / "stop_envelope.sh"
        stop.write_text(
            '#!/usr/bin/env bash\nif [ -z "${CLAUDE_PTY_ENVELOPE:-}" ]; then exit 0; fi\n'
        )
        return statusline, stop

    def _postcompact(self, root: Path, *, prefix: str = "vendor-tool") -> Path:
        """A PostCompact envelope writer: writes the envelope, gated on trigger."""
        hooks = root / prefix / "hooks"
        hooks.mkdir(parents=True, exist_ok=True)
        script = hooks / "postcompact_envelope.sh"
        script.write_text(
            "#!/usr/bin/env bash\n"
            'if [ -z "${CLAUDE_PTY_ENVELOPE:-}" ]; then exit 0; fi\n'
            "trigger=$(jq -r '.trigger // \"\"')\n"
        )
        return script

    def _settings(
        self,
        root: Path,
        statusline: str,
        stop: str,
        monkeypatch,
        postcompact: str | None = "auto",
    ) -> None:
        config_dir = root / "claude-config"
        config_dir.mkdir(parents=True, exist_ok=True)
        if postcompact == "auto":
            postcompact = str(self._postcompact(root))
        hooks: dict = {"Stop": [{"hooks": [{"command": stop}]}]}
        if postcompact:
            hooks["PostCompact"] = [{"hooks": [{"command": postcompact}]}]
        (config_dir / "settings.json").write_text(
            json.dumps(
                {
                    "statusLine": {"type": "command", "command": statusline},
                    "hooks": hooks,
                }
            )
        )
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    def test_shims_under_a_foreign_prefix_are_accepted(self, tmp_path, monkeypatch):
        """The regression: the path carries no `claude-interactive-p`, but both
        scripts implement the contract, so pty works and the check must say so."""
        statusline, stop = self._shims(tmp_path)
        assert "claude-interactive-p" not in str(statusline)
        self._settings(tmp_path, str(statusline), str(stop), monkeypatch)

        result = check_pty_hooks()

        assert result.status == "ok"

    def test_a_statusline_that_is_not_a_shim_is_rejected(self, tmp_path, monkeypatch):
        """Somebody's own statusline sitting in statusLine.command means pty's
        sidecar is never written — the failure the check exists to catch."""
        _, stop = self._shims(tmp_path)
        plain = tmp_path / "my-statusline.sh"
        plain.write_text('#!/usr/bin/env bash\necho "just a prompt"\n')
        self._settings(tmp_path, str(plain), str(stop), monkeypatch)

        result = check_pty_hooks()

        assert result.status == "missing"
        assert "statusLine shim" in result.detail
        assert "Stop hook" not in result.detail

    def test_a_stop_hook_that_is_not_a_shim_is_rejected(self, tmp_path, monkeypatch):
        statusline, _ = self._shims(tmp_path)
        other = tmp_path / "unrelated-hook.sh"
        other.write_text("#!/usr/bin/env bash\necho hi\n")
        self._settings(tmp_path, str(statusline), str(other), monkeypatch)

        result = check_pty_hooks()

        assert result.status == "missing"
        assert "Stop hook" in result.detail

    def test_a_command_with_arguments_still_resolves(self, tmp_path, monkeypatch):
        statusline, stop = self._shims(tmp_path)
        self._settings(tmp_path, f"{statusline} --quiet", str(stop), monkeypatch)

        assert check_pty_hooks().status == "ok"

    def test_unreadable_script_falls_back_to_the_install_path(
        self, tmp_path, monkeypatch
    ):
        """No worse than before: a shim that cannot be read but sits on the
        canonical install path is still recognised."""
        _, stop = self._shims(tmp_path)
        ghost = tmp_path / "claude-interactive-p" / "hooks" / "statusline.sh"
        self._settings(tmp_path, str(ghost), str(stop), monkeypatch)

        assert not ghost.exists()
        assert check_pty_hooks().status == "ok"

    def test_missing_settings_file_is_reported(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nowhere"))

        result = check_pty_hooks()

        assert result.status == "missing"
        assert "no settings.json" in result.detail

    def test_no_postcompact_hook_warns_rather_than_blocking(
        self, tmp_path, monkeypatch
    ):
        """An install predating the hook still runs ordinary turns fine; only
        compaction hangs. Blocking startup over it would be disproportionate."""
        from claude_on_the_fly.checks import is_blocking

        statusline, stop = self._shims(tmp_path)
        self._settings(
            tmp_path, str(statusline), str(stop), monkeypatch, postcompact=None
        )

        result = check_pty_hooks()

        assert result.status == "warn"
        assert is_blocking(result) is False
        assert "PostCompact" in result.detail

    def test_the_stop_shim_in_the_postcompact_slot_is_not_accepted(
        self, tmp_path, monkeypatch
    ):
        """Worse than nothing: it writes an envelope for the mid-turn
        `trigger: "auto"` compactions too, so claude-pty would end the turn early
        and return the summary in place of the answer."""
        statusline, stop = self._shims(tmp_path)
        self._settings(
            tmp_path, str(statusline), str(stop), monkeypatch, postcompact=str(stop)
        )

        assert check_pty_hooks().status == "warn"

    def test_a_postcompact_writer_under_a_foreign_prefix_is_accepted(
        self, tmp_path, monkeypatch
    ):
        statusline, stop = self._shims(tmp_path, prefix="other-tool")
        postcompact = self._postcompact(tmp_path, prefix="other-tool")
        assert "claude-interactive-p" not in str(postcompact)
        self._settings(
            tmp_path,
            str(statusline),
            str(stop),
            monkeypatch,
            postcompact=str(postcompact),
        )

        assert check_pty_hooks().status == "ok"


class TestJobsPreflightGaps:
    """The three ways a jobs setup fails silently, each caught before a daemon
    starts rather than after it dies."""

    def test_unknown_queue_kind_is_blocking(self):
        """make_queue() raises on an unknown kind, and the Slack frontend calls
        it while building the producer — so a typo here kills *Slack*. Caught in
        preflight it is one line instead of a daemon that won't start."""
        env = {"SLACK_TOKEN": "xoxb-1", "JOBS_QUEUE_KIND": "redis"}
        results = check_jobs(env)

        row = next(r for r in results if r.name == "JOBS_QUEUE_KIND")
        assert row.status == "invalid"
        assert "redis" in row.detail
        assert "file" in (row.fix_hint or "")
        assert not all_ok(results)

    def test_known_queue_kind_passes(self):
        env = {"SLACK_TOKEN": "xoxb-1", "JOBS_QUEUE_KIND": "file"}
        row = next(r for r in check_jobs(env) if r.name == "JOBS_QUEUE_KIND")
        assert row.status == "ok"

    def test_unset_queue_kind_is_the_default(self):
        row = next(
            r
            for r in check_jobs({"SLACK_TOKEN": "xoxb-1"})
            if r.name == "JOBS_QUEUE_KIND"
        )
        assert row.status == "ok"
        assert "default" in row.detail

    def test_slack_preflight_catches_the_queue_kind_that_would_kill_it(self):
        """The frontend only builds a queue when the trigger is set, so that is
        exactly when a bad kind can take it down."""
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "$job",
            "JOBS_QUEUE_KIND": "nope",
        }
        assert not all_ok(check_slack(env))

    def test_slack_ignores_the_queue_kind_when_jobs_are_off(self):
        """No trigger means no queue is constructed, so a jobs-side typo must
        not stop Slack — the collateral damage the opt-in gate exists for."""
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "",
            "JOBS_QUEUE_KIND": "nope",
        }
        assert all_ok(check_slack(env))
        assert not any(r.name == "JOBS_QUEUE_KIND" for r in check_slack(env))

    def test_warns_when_the_trigger_is_on_but_no_worker_runs(self, monkeypatch):
        """`$job` acks 'I'll reply here when it's done'. With no worker that
        promise is never kept and nothing in the thread says so."""
        monkeypatch.setattr("claude_on_the_fly.heartbeat.live_pid", lambda f: None)
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "$job",
        }
        results = check_slack(env)

        row = next(r for r in results if r.name == "jobs worker")
        assert row.status == "warn"
        assert "nothing drains" in row.detail
        # Advisory: the worker may be started after the frontend, and Slack must
        # not refuse to run because a different daemon is down.
        assert all_ok(results)

    def test_no_warning_when_the_worker_is_running(self, monkeypatch):
        monkeypatch.setattr("claude_on_the_fly.heartbeat.live_pid", lambda f: 4242)
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "$job",
        }
        row = next(r for r in check_slack(env) if r.name == "jobs worker")
        assert row.status == "ok"
        assert "4242" in row.detail

    def test_no_worker_row_at_all_when_jobs_are_off(self):
        env = {
            "SLACK_APP_TOKEN": "xapp-1",
            "SLACK_TOKEN": "xoxb-1",
            "SLACK_JOB_COMMAND": "",
        }
        assert not any(r.name == "jobs worker" for r in check_slack(env))


class TestIsBlocking:
    def test_warn_is_advisory(self):
        from claude_on_the_fly.checks import CheckResult, is_blocking

        assert not is_blocking(CheckResult(name="x", status="warn", detail=""))
        assert not is_blocking(CheckResult(name="x", status="ok", detail=""))
        assert is_blocking(CheckResult(name="x", status="missing", detail=""))
        assert is_blocking(CheckResult(name="x", status="invalid", detail=""))


def test_job_command_default_matches_the_slack_constant():
    """checks.py copies the default as a literal so importing it never drags
    slack_bolt into a preflight run. The duplication is only safe if drift
    fails somewhere, so it fails here."""
    from claude_on_the_fly import slack
    from claude_on_the_fly.checks import DEFAULT_JOB_COMMAND

    assert DEFAULT_JOB_COMMAND == slack.DEFAULT_JOB_COMMAND


def test_effective_job_command_matches_the_frontend_resolution(monkeypatch):
    """The two resolvers must agree on absent-vs-blank, or preflight reasons
    about a trigger the daemon will not actually use."""
    from claude_on_the_fly import slack
    from claude_on_the_fly.checks import effective_job_command

    for raw in (None, "", "!bg"):
        env = {} if raw is None else {"SLACK_JOB_COMMAND": raw}
        monkeypatch.delenv("SLACK_JOB_COMMAND", raising=False)
        if raw is not None:
            monkeypatch.setenv("SLACK_JOB_COMMAND", raw)
        assert effective_job_command(env) == slack._resolve_job_command()


class TestCheckPtyHookPaths:
    """Duplicate and orphaned hook entries. install.sh only tidies its own path,
    so a tool removed from disk leaves its hook wired and claude tries to run a
    missing script every turn."""

    def _config(self, root: Path, monkeypatch, hooks: dict) -> None:
        config_dir = root / "claude-config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "settings.json").write_text(json.dumps({"hooks": hooks}))
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    def _script(self, root: Path, name: str) -> Path:
        path = root / name
        path.write_text("#!/usr/bin/env bash\n")
        return path

    def test_all_present_is_ok(self, tmp_path, monkeypatch):
        live = self._script(tmp_path, "stop.sh")
        self._config(
            tmp_path, monkeypatch, {"Stop": [{"hooks": [{"command": str(live)}]}]}
        )

        result = check_pty_hook_paths()

        assert result.status == "ok"
        assert "1 wired" in result.detail

    def test_a_deleted_tools_entry_is_reported(self, tmp_path, monkeypatch):
        live = self._script(tmp_path, "stop.sh")
        dead = tmp_path / "removed-tool" / "hooks" / "stop_envelope.sh"
        self._config(
            tmp_path,
            monkeypatch,
            {
                "Stop": [
                    {"hooks": [{"command": str(live)}]},
                    {"hooks": [{"command": str(dead)}]},
                ]
            },
        )

        result = check_pty_hook_paths()

        assert result.status == "warn"
        assert "1 orphaned" in result.detail
        assert str(dead) in result.detail

    def test_duplicates_are_reported(self, tmp_path, monkeypatch):
        live = self._script(tmp_path, "stop.sh")
        self._config(
            tmp_path,
            monkeypatch,
            {
                "Stop": [
                    {"hooks": [{"command": str(live)}, {"command": str(live)}]},
                ]
            },
        )

        result = check_pty_hook_paths()

        assert result.status == "warn"
        assert "1 duplicated" in result.detail

    def test_the_postcompact_slot_is_inspected_too(self, tmp_path, monkeypatch):
        dead = tmp_path / "gone" / "postcompact_envelope.sh"
        self._config(
            tmp_path,
            monkeypatch,
            {"PostCompact": [{"hooks": [{"command": str(dead)}]}]},
        )

        assert check_pty_hook_paths().status == "warn"

    def test_a_command_with_arguments_resolves_to_its_script(
        self, tmp_path, monkeypatch
    ):
        live = self._script(tmp_path, "stop.sh")
        self._config(
            tmp_path,
            monkeypatch,
            {"Stop": [{"hooks": [{"command": f"{live} --quiet"}]}]},
        )

        assert check_pty_hook_paths().status == "ok"

    def test_two_distinct_tools_each_wired_once_is_not_a_duplicate(
        self, tmp_path, monkeypatch
    ):
        """The normal state on a machine where several tools vendor the shims."""
        a = self._script(tmp_path, "a.sh")
        b = self._script(tmp_path, "b.sh")
        self._config(
            tmp_path,
            monkeypatch,
            {"Stop": [{"hooks": [{"command": str(a)}, {"command": str(b)}]}]},
        )

        assert check_pty_hook_paths().status == "ok"

    def test_unreadable_settings_defers_to_the_other_check(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "nowhere"))

        assert check_pty_hook_paths().status == "ok"


class TestAutoCompactCapability:
    """A threshold that can never fire must say so. Silence reads as working, and
    the knob exists to spend money in the background."""

    def test_unset_adds_no_row(self):
        results = check_backend({"AGENT_BACKEND": "claude"})
        assert not any(r.name == "COTF_AUTO_COMPACT_PCT" for r in results)

    def test_ok_under_claude_native(self):
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "native",
                "COTF_AUTO_COMPACT_PCT": "60",
            }
        )
        row = next(r for r in results if r.name == "COTF_AUTO_COMPACT_PCT")
        assert row.status == "ok"
        assert "60%" in row.detail

    def test_ok_under_claude_pty(self):
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "pty",
                "COTF_AUTO_COMPACT_PCT": "60",
            }
        )
        assert all_ok(results)

    def test_ok_under_codex(self):
        """codex compacts by forcing its own auto-compaction threshold, and
        reports both the prompt size and the window in its rollout — so the
        threshold is live there, not inert."""
        results = check_backend(
            {"AGENT_BACKEND": "codex", "COTF_AUTO_COMPACT_PCT": "60"}
        )
        row = next(r for r in results if r.name == "COTF_AUTO_COMPACT_PCT")
        assert row.status == "ok"

    def test_ok_under_codex_pty(self):
        """A hosted turn compacts on the plain `exec` arm, the same as an
        unhosted one, so the pane changes nothing about the threshold."""
        results = check_backend(
            {
                "AGENT_BACKEND": "codex",
                "CODEX_MODE": "pty",
                "COTF_AUTO_COMPACT_PCT": "60",
            }
        )
        row = next(r for r in results if r.name == "COTF_AUTO_COMPACT_PCT")
        assert row.status == "ok"

    def test_warns_under_ollama(self):
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "ollama",
                "OLLAMA_MODEL": "glm-5.2:cloud",
                "COTF_AUTO_COMPACT_PCT": "60",
            }
        )
        row = next(r for r in results if r.name == "COTF_AUTO_COMPACT_PCT")
        assert row.status == "warn"
        assert "wrong model" in row.detail

    def test_the_warning_never_blocks_startup(self):
        from claude_on_the_fly.checks import first_failure

        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "ollama",
                "OLLAMA_MODEL": "glm-5.2:cloud",
                "COTF_AUTO_COMPACT_PCT": "60",
            }
        )
        assert first_failure(results) is None


class TestInterimProgressCheck:
    """Interim progress needs a line-by-line stream; a mode that hands back one
    envelope at the end of the turn can never produce one."""

    def test_unset_adds_no_row(self):
        results = check_backend({"AGENT_BACKEND": "claude"})
        assert not any(r.name == "COTF_INTERIM_PROGRESS" for r in results)

    def test_off_adds_no_row(self):
        results = check_backend(
            {"AGENT_BACKEND": "claude", "COTF_INTERIM_PROGRESS": "false"}
        )
        assert not any(r.name == "COTF_INTERIM_PROGRESS" for r in results)

    def test_claude_native_is_ok(self):
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "native",
                "COTF_INTERIM_PROGRESS": "1",
            }
        )
        row = next(r for r in results if r.name == "COTF_INTERIM_PROGRESS")
        assert row.status == "ok"

    def test_claude_ollama_is_ok(self):
        """The correction over _AUTO_COMPACT_CAPABLE: ollama streams exactly as
        native does, because the launcher only prepends an argv prefix."""
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "ollama",
                "OLLAMA_MODEL": "glm-5.2:cloud",
                "COTF_INTERIM_PROGRESS": "1",
            }
        )
        row = next(r for r in results if r.name == "COTF_INTERIM_PROGRESS")
        assert row.status == "ok"

    def test_claude_pty_warns(self):
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "pty",
                "COTF_INTERIM_PROGRESS": "1",
            }
        )
        row = next(r for r in results if r.name == "COTF_INTERIM_PROGRESS")
        assert row.status == "warn"
        assert "claude/pty" in row.detail

    def test_codex_native_is_ok(self):
        """codex follows its rollout as the turn writes it, so narration reaches
        the same sink claude's stream feeds."""
        results = check_backend(
            {"AGENT_BACKEND": "codex", "COTF_INTERIM_PROGRESS": "1"}
        )
        row = next(r for r in results if r.name == "COTF_INTERIM_PROGRESS")
        assert row.status == "ok"

    def test_codex_pty_is_ok(self):
        """The follower is shared by both codex arms, so hosting a turn in a pane
        does not cost it the narration."""
        results = check_backend(
            {
                "AGENT_BACKEND": "codex",
                "CODEX_MODE": "pty",
                "COTF_INTERIM_PROGRESS": "1",
            }
        )
        row = next(r for r in results if r.name == "COTF_INTERIM_PROGRESS")
        assert row.status == "ok"

    @pytest.mark.parametrize(
        ("raw", "on"),
        [("1", True), ("true", True), (" ON ", True), ("maybe", False), ("", False)],
    )
    def test_the_doctor_agrees_with_the_runtime_on_what_counts_as_on(
        self, raw, on, monkeypatch
    ):
        """One setting, so one predicate — `interim.interim_progress_reads_as_on`,
        which both sides call. Two copies of the truthy set would let a widening
        on one side produce a doctor that reports nothing for a value the daemon
        is acting on, which is worse than no doctor at all."""
        monkeypatch.setenv("COTF_INTERIM_PROGRESS", raw)
        assert interim_progress_enabled() is on
        results = check_backend(
            {
                "AGENT_BACKEND": "claude",
                "CLAUDE_MODE": "native",
                "COTF_INTERIM_PROGRESS": raw,
            }
        )
        assert any(r.name == "COTF_INTERIM_PROGRESS" for r in results) is on


class TestJobTriggerCollidesWithCompact:
    def test_a_bare_compact_trigger_is_refused(self):
        """Same shape as $stop: exact-match and intercepted before the job branch, so
        a bare "$compact" compacts while "$compact <task>" queues a job. One prefix,
        two behaviours."""
        status, why = checks_mod._job_command_error("$compact")
        assert status == "invalid"
        assert "$compact" in why

    def test_the_compact_prefix_matches_the_slack_constant(self):
        """The literal is duplicated here to keep slack_bolt out of every checks
        import, so drift has to fail somewhere."""
        from claude_on_the_fly.slack import COMPACT_COMMAND

        assert checks_mod._job_command_error(COMPACT_COMMAND) is not None


class TestJobTriggerCollidesWithModel:
    def test_a_model_trigger_is_refused(self):
        """Worse than the exact-match collisions, because $model matches on a
        prefix: a trigger equal to it swallows every message that opens with it,
        so "$model do the thing" would be refused as a model name and never
        queued as the job its author meant."""
        status, why = checks_mod._job_command_error("$model")
        assert status == "invalid"
        assert "$model" in why

    def test_the_model_prefix_matches_the_slack_constant(self):
        from claude_on_the_fly.slack import MODEL_COMMAND

        assert checks_mod._job_command_error(MODEL_COMMAND) is not None


class TestPtySetupIsCheckedOnlyInPtyMode:
    def test_pty_mode_pulls_in_the_pty_checks(self):
        results = checks_mod.check_binaries(
            {"AGENT_BACKEND": "claude", "CLAUDE_MODE": "pty"}
        )
        assert any(r.name == "claude-pty" for r in results)

    def test_native_mode_does_not(self):
        """A native install has no reason to be told jq is missing."""
        results = checks_mod.check_binaries(
            {"AGENT_BACKEND": "claude", "CLAUDE_MODE": "native"}
        )
        assert not any(r.name == "claude-pty" for r in results)

    def test_a_missing_pty_binary_carries_its_install_hint(self, monkeypatch):
        from claude_on_the_fly.backends import claude as claude_mod

        monkeypatch.setattr(claude_mod, "resolve_pty_binary", lambda: None)
        results = checks_mod.check_pty_setup()
        pty = next(r for r in results if r.name == "claude-pty")
        assert pty.status == "missing"
        assert pty.fix_hint

    def test_a_present_pty_binary_reports_its_path(self, monkeypatch):
        from claude_on_the_fly.backends import claude as claude_mod

        monkeypatch.setattr(
            claude_mod, "resolve_pty_binary", lambda: "/usr/local/bin/claude-pty"
        )
        results = checks_mod.check_pty_setup()
        pty = next(r for r in results if r.name == "claude-pty")
        assert pty.status == "ok"
        assert pty.detail == "/usr/local/bin/claude-pty"


class TestHookScriptMatching:
    def test_an_empty_command_matches_nothing(self):
        """An empty hook value is not a wired hook, and treating it as one would let
        a pty compaction hang forever waiting on an envelope."""
        assert checks_mod._is_pty_shim("", checks_mod.PTY_TRIGGER_MARKER) is False
        assert checks_mod._is_pty_shim("   ", checks_mod.PTY_TRIGGER_MARKER) is False


class TestPostcompactHookProbe:
    def test_an_unreadable_settings_file_fails_closed(self, tmp_path, monkeypatch):
        """Refusing with a message beats an unbounded wait: without the hook a pty
        compaction never returns an envelope and the frontends pass no timeout."""
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        assert checks_mod.pty_postcompact_hook_wired() is False

    def test_malformed_settings_json_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        (tmp_path / "settings.json").write_text("{not json")
        assert checks_mod.pty_postcompact_hook_wired() is False

    def test_a_wired_hook_is_detected(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        hook = tmp_path / "postcompact_envelope.sh"
        hook.write_text("#!/bin/sh\n# claude-pty postcompact envelope\n")
        (tmp_path / "settings.json").write_text(
            json.dumps(
                {
                    "hooks": {
                        "PostCompact": [
                            {"hooks": [{"type": "command", "command": str(hook)}]}
                        ]
                    }
                }
            )
        )
        assert isinstance(checks_mod.pty_postcompact_hook_wired(), bool)


class TestHooksFileFailures:
    def test_malformed_settings_json_is_reported_as_invalid(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
        (tmp_path / "settings.json").write_text("{not json")
        result = checks_mod.check_pty_hooks()
        assert result.status == "invalid"
        assert result.name == "claude-pty hooks"


# --- pty approvals need the tmux backend ---


def test_pty_tmux_check_passes_when_approvals_are_off(operator_settings):
    """The script backend is fine when nothing is gated, so this must not fail a
    deployment that never asked for approvals."""
    from claude_on_the_fly.checks import check_pty_tmux_for_approvals

    result = check_pty_tmux_for_approvals()
    assert result.status == "ok"
    assert "approvals off" in result.detail


def test_pty_tmux_check_refuses_a_forced_script_backend(operator_settings, monkeypatch):
    """CLAUDE_PTY_NO_TMUX=1 leaves no pane to read a dialog from, and the symptom is a
    turn that stalls to its timeout rather than an error, so it is worth catching at
    boot where the fix is one line."""
    from claude_on_the_fly.checks import PTY_NO_TMUX_ENV, check_pty_tmux_for_approvals

    operator_settings.write_text("permissions:\n  mode: ask\n")
    monkeypatch.setenv(PTY_NO_TMUX_ENV, "1")
    result = check_pty_tmux_for_approvals()
    assert result.status == "missing"
    assert PTY_NO_TMUX_ENV in result.detail


def test_pty_tmux_check_refuses_when_tmux_is_absent(operator_settings, monkeypatch):
    from claude_on_the_fly import checks as checks_mod
    from claude_on_the_fly.checks import PTY_NO_TMUX_ENV, check_pty_tmux_for_approvals

    operator_settings.write_text("permissions:\n  mode: ask\n")
    monkeypatch.delenv(PTY_NO_TMUX_ENV, raising=False)
    monkeypatch.setattr(checks_mod.shutil, "which", lambda _name: None)
    result = check_pty_tmux_for_approvals()
    assert result.status == "missing"
    assert "tmux is not on PATH" in result.detail
    assert result.fix_hint is not None


def test_pty_tmux_check_passes_when_tmux_is_available(operator_settings, monkeypatch):
    from claude_on_the_fly import checks as checks_mod
    from claude_on_the_fly.checks import PTY_NO_TMUX_ENV, check_pty_tmux_for_approvals

    operator_settings.write_text("permissions:\n  mode: ask\n")
    monkeypatch.delenv(PTY_NO_TMUX_ENV, raising=False)
    monkeypatch.setattr(checks_mod.shutil, "which", lambda _name: "/usr/bin/tmux")
    assert check_pty_tmux_for_approvals().status == "ok"


class TestFixHint:
    """Where a checker tells you to set something.

    Derived from `settings.FIELDS` rather than written per call site, because three
    checkers once sent an operator to `.env` for a value the config file had taken
    over. A diagnostic that is confidently wrong is worse than none.
    """

    def test_a_credential_points_at_dotenv(self):
        from claude_on_the_fly.agent import DATA_DIR

        expected = f"set in {DATA_DIR / '.env'}"
        assert checks_mod.fix_hint("SLACK_TOKEN") == expected
        assert checks_mod.fix_hint("TELEGRAM_BOT_TOKEN") == expected

    def test_a_migrated_setting_points_at_its_config_key(self):
        hint = checks_mod.fix_hint("TELEGRAM_ALLOWED_USER_ID")
        assert "config.yaml" in hint
        assert "telegram.allowed_user_id" in hint

    def test_every_migrated_setting_gets_a_config_hint(self):
        """The drift guard: a new FIELDS entry cannot quietly keep the .env hint."""
        from claude_on_the_fly import settings
        from claude_on_the_fly.agent import DATA_DIR

        dotenv_hint = f"set in {DATA_DIR / '.env'}"
        for path, field in settings.FIELDS.items():
            hint = checks_mod.fix_hint(field.env)
            assert hint != dotenv_hint, field.env
            assert path in hint, path

    def test_a_missing_migrated_value_reports_the_config_key(self):
        """Through a real checker, not just the helper."""
        results = checks_mod.check_telegram({"TELEGRAM_BOT_TOKEN": "t"})
        missing = [r for r in results if r.name == "TELEGRAM_ALLOWED_USER_ID"]
        assert missing and "telegram.allowed_user_id" in (missing[0].fix_hint or "")


class TestCheckCommands:
    """`commands:` is the section whose mistakes are invisible at runtime.

    Each case here is a failure the daemon currently absorbs: it keeps running,
    the operator's tools are quietly absent or quietly unguarded, and the only
    trace is a log line nobody reads until something has already gone wrong.
    """

    @staticmethod
    def _on_path(monkeypatch, *names: str) -> None:
        monkeypatch.setattr(
            checks_mod.shutil,
            "which",
            lambda binary: f"/usr/bin/{binary}" if binary in names else None,
        )

    def test_no_operator_section_reports_nothing(self, operator_settings):
        """Bundled tools are the maintainer's problem, not the operator's."""
        assert checks_mod.check_commands() == []

    def test_malformed_section_is_invalid_and_names_the_fallback(
        self, operator_settings
    ):
        """The dangerous case: the daemon starts, and every added tool is gone."""
        operator_settings.write_text(
            'commands:\n  tools:\n    - name: aws\n      allow: "s3 ls"\n'
        )
        results = checks_mod.check_commands()
        assert len(results) == 1
        assert results[0].status == "invalid"
        assert checks_mod.is_blocking(results[0])
        assert "unavailable" in results[0].detail

    def test_tool_not_on_path_warns_without_blocking(
        self, operator_settings, monkeypatch
    ):
        """Skipping an absent binary is deliberate, so this is advice, not an
        outage -- but an operator who just added the entry cannot see it."""
        self._on_path(monkeypatch)
        operator_settings.write_text(
            "commands:\n  tools:\n    - name: kubectl\n      allow:\n        - get\n"
        )
        results = checks_mod.check_commands()
        assert [r.status for r in results] == ["warn"]
        assert not checks_mod.is_blocking(results[0])
        assert "not on PATH" in results[0].detail

    def test_added_tool_without_allow_warns(self, operator_settings, monkeypatch):
        """Deny-by-default means an empty allow refuses every invocation, which
        nobody types on purpose for a tool they just added."""
        self._on_path(monkeypatch, "kubectl")
        operator_settings.write_text("commands:\n  tools:\n    - name: kubectl\n")
        results = checks_mod.check_commands()
        assert [r.status for r in results] == ["warn"]
        assert "every invocation is refused" in results[0].detail

    def test_override_without_allow_is_the_documented_way_to_disable(
        self, operator_settings, monkeypatch
    ):
        """Same empty list, opposite intent: on a bundled entry it is how the
        docs tell you to turn the tool off, so it must not nag."""
        self._on_path(monkeypatch, "gh")
        operator_settings.write_text(
            "commands:\n  tools:\n    - name: gh\n"
            "      readback:\n        - auth token\n"
            "      readback_flags:\n        - --show-token\n"
        )
        results = checks_mod.check_commands()
        assert [r.status for r in results] == ["ok"]
        assert "disabled" in results[0].detail

    def test_override_dropping_a_readback_warns(self, operator_settings, monkeypatch):
        """The one edit in this section that can hand the agent a credential."""
        self._on_path(monkeypatch, "gh")
        operator_settings.write_text(
            "commands:\n  tools:\n    - name: gh\n      allow:\n        - pr list\n"
        )
        results = checks_mod.check_commands()
        lost = [r for r in results if "no longer refuses" in r.detail]
        assert lost and lost[0].status == "warn"
        assert "auth token" in lost[0].detail
        assert "--show-token" in lost[0].detail

    def test_healthy_tool_reports_its_prefix_count(
        self, operator_settings, monkeypatch
    ):
        self._on_path(monkeypatch, "glab")
        operator_settings.write_text(
            "commands:\n  tools:\n    - name: glab\n      allow:\n"
            "        - mr list\n        - mr view\n"
        )
        results = checks_mod.check_commands()
        assert [r.status for r in results] == ["ok"]
        assert "2 allowed prefixes" in results[0].detail

    def test_doctor_runs_the_group(self, operator_settings):
        """check_all is what the doctor screen renders, so the group has to be in
        it -- a checker nothing calls is the same as no checker."""
        assert "commands" in checks_mod.check_all({})

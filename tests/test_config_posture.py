"""The config-weakening alert: what counts, and that each change alerts once."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from claude_on_the_fly import cron as cron_module
from claude_on_the_fly import settings
from claude_on_the_fly.jobs import alerts
from claude_on_the_fly.jobs.core import Result
from tests.test_cron import _RecordingAlertSink, cfg, daemon

JAIL = "sandbox: {mode: jail}\n"
OFF = "sandbox: {mode: 'off'}\n"


@pytest.fixture(autouse=True)
def _file_only(monkeypatch):
    """The host's own environment must not mask the file under test."""
    for path in settings._WEAKENING_PATHS:
        if path in settings.FIELDS:
            monkeypatch.delenv(settings.FIELDS[path].env, raising=False)


def _start(config: Path, document: str) -> None:
    """A cron daemon start: a new process, with whatever the last one left."""
    config.write_text(document)
    settings.check_operator_settings()
    settings.load_posture_record()


async def _tick(tmp_path: Path, sink) -> None:
    await daemon(tmp_path, cfg(tmp_path), alert_sink=sink)._report_weakening()


def _texts(sink: _RecordingAlertSink) -> list[str]:
    return [result.text for _origin, result in sink.calls]


# --- one alert per change ---


async def test_a_change_made_across_a_restart_alerts_once(tmp_path, operator_settings):
    sink = _RecordingAlertSink()
    _start(operator_settings, "slack: {approvers: [U1]}\n")
    for _ in range(3):
        _start(operator_settings, "slack: {approvers: [U1, U2]}\n")
        await _tick(tmp_path, sink)
    (text,) = _texts(sink)
    assert "slack.approvers: +U2" in text


async def test_a_second_change_reports_only_itself(tmp_path, operator_settings):
    sink = _RecordingAlertSink()
    _start(operator_settings, "slack: {approvers: [U1]}\n")
    for approvers in ("[U1, U2]", "[U1, U2, U3]"):
        operator_settings.write_text(f"slack: {{approvers: {approvers}}}\n")
        await _tick(tmp_path, sink)
    first, second = _texts(sink)
    assert "+U2" in first and "+U3" not in first
    assert "+U3" in second and "+U2" not in second


async def test_a_stronger_value_becomes_the_new_comparison(tmp_path, operator_settings):
    sink = _RecordingAlertSink()
    _start(operator_settings, OFF)
    for document in (JAIL, OFF):
        operator_settings.write_text(document)
        await _tick(tmp_path, sink)
    (text,) = _texts(sink)
    assert "sandbox.mode: jail -> off" in text


async def test_an_alert_that_failed_is_sent_again_even_after_a_restart(
    tmp_path, operator_settings
):
    class Down:
        async def alert(self, origin, result):
            raise RuntimeError("slack is down")

    _start(operator_settings, JAIL)
    operator_settings.write_text(OFF)
    await _tick(tmp_path, Down())
    _start(operator_settings, OFF)
    sink = _RecordingAlertSink()
    await _tick(tmp_path, sink)
    await _tick(tmp_path, sink)
    assert len(sink.calls) == 1


async def test_a_full_disk_repeats_an_alert_and_never_loses_one(
    tmp_path, operator_settings, monkeypatch, caplog
):
    _start(operator_settings, JAIL)

    def full(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr("claude_on_the_fly.logs.write_private_text", full)
    sink = _RecordingAlertSink()
    for _ in range(2):
        _start(operator_settings, OFF)
        await _tick(tmp_path, sink)
        await _tick(tmp_path, sink)
    assert len(sink.calls) == 2  # once per start, not once per tick
    assert "could not save" in caplog.text


@pytest.mark.parametrize("content", ["not json", "[]"])
def test_an_unreadable_record_is_logged_and_replaced(
    operator_settings, caplog, content
):
    _start(operator_settings, JAIL)
    settings.posture_record_path().write_text(content)
    _start(operator_settings, OFF)
    assert "cannot read" in caplog.text
    assert settings.check_weakening() == ()
    record = json.loads(settings.posture_record_path().read_text())
    assert record["sandbox.mode"] == "off"


def test_the_record_is_private(operator_settings):
    _start(operator_settings, JAIL)
    assert settings.posture_record_path().stat().st_mode & 0o777 == 0o600


async def test_an_unreadable_config_accepts_nothing(tmp_path, operator_settings):
    _start(operator_settings, JAIL)
    operator_settings.write_text("sandbox: [\n")
    sink = _RecordingAlertSink()
    await _tick(tmp_path, sink)
    operator_settings.write_text(OFF)
    await _tick(tmp_path, sink)
    assert len(sink.calls) == 1


def test_an_upgrade_that_changes_bundled_settings_is_not_an_edit(
    operator_settings, monkeypatch
):
    _start(operator_settings, "slack: {}\n")
    installed = settings.bundled

    def next_release(section):
        document = copy.deepcopy(installed(section))
        if section == "commands":
            document["tools"][0]["note"] = "changed in the next release"
            document["tools"].append({"name": "newtool"})
        if section == "egress":
            document["allow"] = [*document.get("allow", []), "new.example"]
        return document

    monkeypatch.setattr(settings, "bundled", next_release)
    _start(operator_settings, "slack: {}\n")
    assert settings.check_weakening() == ()


def test_a_field_an_older_version_did_not_watch_is_not_reported(operator_settings):
    _start(operator_settings, OFF)
    path = settings.posture_record_path()
    record = json.loads(path.read_text())
    del record["sandbox.mode"]
    path.write_text(json.dumps(record))
    settings.load_posture_record()
    assert settings.check_weakening() == ()


def test_cron_loads_the_record_before_it_starts(tmp_path, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr("sys.argv", ["cron", "--config", str(cfg(tmp_path))])
    monkeypatch.setattr(
        "claude_on_the_fly.preflight.setup_daemon_logging", lambda _role: None
    )
    monkeypatch.setattr(
        settings, "check_operator_settings", lambda: calls.append("startup")
    )
    monkeypatch.setattr(settings, "load_posture_record", lambda: calls.append("record"))

    def stop(_config):
        raise ValueError("far enough")

    monkeypatch.setattr(cron_module, "_scheduled_entries", stop)
    with pytest.raises(SystemExit, match="far enough"):
        cron_module.main()
    assert calls == ["startup", "record"]


# --- what counts as weaker ---

PROFILE = "sandbox: {mode: jail, profiles: {p: {hosts: [a.example]%s}}%s}\n"


@pytest.mark.parametrize(
    ("before", "after", "expected"),
    [
        (
            "telegram: {allowed_user_id: 1}",
            "telegram: {allowed_user_id: 2}",
            "telegram.allowed_user_id: 1 -> 2",
        ),
        (
            "slack: {alert_target: C1}",
            "slack: {}",
            "slack.alert_target: C1 -> (unset)",
        ),
        (
            "slack: {silent_senders: [B1]}",
            "slack: {silent_senders: []}",
            "slack.silent_senders: -B1",
        ),
        (
            "egress: {never_ask: [a.example]}",
            "egress: {never_ask: []}",
            "egress.never_ask: -a.example",
        ),
        (
            "egress: {allowed_ports: [443]}",
            "egress: {allowed_ports: [443, 8443]}",
            "egress.allowed_ports: +8443",
        ),
        (
            "agent: {codex: {chatgpt_via_broker: true}}",
            "agent: {codex: {chatgpt_via_broker: false}}",
            "agent.codex.chatgpt_via_broker: true -> false",
        ),
        (
            "slack: {bot_approval_expiry_days: 30}",
            "slack: {bot_approval_expiry_days: 90}",
            "slack.bot_approval_expiry_days: 30 -> 90",
        ),
        (
            "slack: {bot_approval_expiry_days: 30}",
            "slack: {}",
            "slack.bot_approval_expiry_days: 30 -> never",
        ),
        (
            "slack: {bot_policies: {B1: {mode: drop}}}",
            "slack: {bot_policies: {B1: {mode: all}}}",
            "slack.bot_policies.B1: mode drop -> all",
        ),
        (
            "slack: {bot_policies: {B1: {mode: drop}}}",
            "slack: {}",
            "slack.bot_policies.B1: policy removed",
        ),
        (
            "slack: {}",
            "slack: {bot_policies: {B1: {mode: all, allow_commands: true}}}",
            "slack.bot_policies.B1: allow_commands false -> true",
        ),
        (
            "slack: {bot_policies: {B1: {mode: selective, process_if: []}}}",
            "slack: {bot_policies: {B1: {mode: selective, process_if: "
            "[explicitly_mentions_agent]}}}",
            "slack.bot_policies.B1: rules changed",
        ),
        (
            "sandbox: {mode: jail}",
            "sandbox: {mode: jail, chat: {slack: {C1: 'off'}}}",
            "sandbox.chat.slack.C1: jail -> off",
        ),
        (
            "sandbox: {mode: 'off', scheduler: {mode: jail}}",
            "sandbox: {mode: 'off', scheduler: {}}",
            "sandbox.scheduler.mode: jail -> off",
        ),
        (
            PROFILE % ("", ", chat: {slack: {C1: {mode: jail, profile: p}}}"),
            PROFILE % ("", ", chat: {slack: {C1: jail}}"),
            "sandbox.chat.slack.C1: profile p -> (none)",
        ),
        (
            PROFILE % ("", ""),
            PROFILE % (", tools: {gh: {allow: [api]}}", ""),
            "sandbox.profiles: +p.tools.gh.allow api",
        ),
    ],
)
def test_a_weaker_value_is_named(operator_settings, before, after, expected):
    _start(operator_settings, before)
    operator_settings.write_text(after)
    assert settings.check_weakening() == (expected,)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        ("slack: {}", "slack: {alert_target: C1}"),
        ("slack: {}", "slack: {bot_policies: {B1: {mode: drop}}}"),
        (
            "slack: {bot_policies: {B1: {mode: all}}}",
            "slack: {bot_policies: {B1: {mode: selective}}}",
        ),
        (
            "slack: {}",
            "slack: {bot_policies: {B1: {mode: drop, allow_commands: true}}}",
        ),
        ("slack: {}", "slack: {bot_approval_expiry_days: 30}"),
        (
            "slack: {bot_approval_expiry_days: 30}",
            "slack: {bot_approval_expiry_days: soon}",
        ),
        ("egress: {}", "egress: {allowed_ports: [443]}"),
        (
            "sandbox: {mode: 'off', chat: {slack: {C1: env}}}",
            "sandbox: {mode: 'off', chat: {slack: {C1: jail}}}",
        ),
    ],
)
def test_a_first_or_stricter_value_is_not_reported(operator_settings, before, after):
    _start(operator_settings, before)
    operator_settings.write_text(after)
    assert settings.check_weakening() == ()


def test_a_global_mode_change_is_not_repeated_for_each_route(operator_settings):
    _start(operator_settings, "sandbox: {mode: jail, chat: {slack: {C1: jail}}}")
    operator_settings.write_text("sandbox: {mode: 'off', chat: {slack: {C1: jail}}}")
    assert settings.check_weakening() == ("sandbox.mode: jail -> off",)


def test_an_edited_value_cannot_put_slack_markup_in_the_alert(operator_settings):
    _start(operator_settings, "egress: {allow: []}")
    operator_settings.write_text('egress: {allow: ["<!channel>\\nx", "<>"]}')
    assert set(settings.check_weakening()) == {
        "egress.allow: +!channelx",
        "egress.allow: +(unprintable)",
    }


# --- where the alert goes ---


class _Post:
    def __init__(self, sent: list[str], channel: str) -> None:
        self.sent, self.channel = sent, channel

    async def alert(self, origin, result, *, repeat=False):
        self.sent.append(f"{self.channel} repeat={repeat}")


@pytest.fixture
def posts(monkeypatch) -> list[str]:
    sent: list[str] = []

    def build(env, _cron_only):
        channel = env.get("SLACK_ALERT_TARGET", "")
        return _Post(sent, channel) if channel else None

    monkeypatch.setattr(alerts, "_platform_sinks", build)
    return sent


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        ("slack: {alert_target: C2}", ["C2 repeat=False", "C1 repeat=False"]),
        ("slack: {}", ["C1 repeat=False"]),
    ],
)
async def test_a_moved_alert_target_is_reported_to_the_old_one_too(
    tmp_path, operator_settings, posts, after, expected
):
    _start(operator_settings, "slack: {alert_target: C1}")
    operator_settings.write_text(after)
    await _tick(tmp_path, alerts.live_alert_sink(cron_only=False))
    assert posts == expected


async def test_a_headline_alert_is_never_a_thread_reply(posts):
    sink = alerts.live_alert_sink(
        cron_only=False, environment=lambda: {"SLACK_ALERT_TARGET": "C1"}
    )
    failed = Result(ok=False, text="x")
    for origin in ({"entry": "a", "headline": "h"}, {"entry": "a"}):
        await sink.alert(origin, failed)
        await sink.alert(origin, failed)
    assert posts == [
        "C1 repeat=False",
        "C1 repeat=False",
        "C1 repeat=False",
        "C1 repeat=True",
    ]

"""claude-jobs doctor renders a broken configuration; it never crashes on one."""

from __future__ import annotations

import pytest

from claude_on_the_fly.jobs import cli


def test_doctor_reports_settings_that_cannot_be_loaded(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken() -> dict[str, str]:
        raise ValueError("config.yaml: mapping values are not allowed here")

    monkeypatch.setattr(cli.settings, "environment", broken)
    assert cli._cmd_doctor() == 1
    out = capsys.readouterr().out
    assert "doctor.settings" in out and "invalid" in out
    assert "ValueError: config.yaml: mapping values are not allowed here" in out


def test_doctor_turns_a_crashing_check_group_into_a_failing_row(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def crash(*_args: object) -> list:
        raise RuntimeError("boom")

    monkeypatch.setattr(cli.checks, "check_posture", crash)
    monkeypatch.setattr(cli.checks, "check_frontend", lambda *_a: [])
    monkeypatch.setattr(cli.checks, "check_backend", lambda *_a: [])
    assert cli._cmd_doctor() == 1
    out = capsys.readouterr().out
    assert "posture checks crashed: RuntimeError: boom" in out
    assert "hint: fix the configuration named above, then re-run doctor" in out
    assert "1 check(s) failed" in out

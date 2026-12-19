"""Doctor posture rows: the degraded-config and odd-value branches."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_on_the_fly import checks, envfile, settings


def _posture(env, mode="ask"):
    return {r.name: r for r in checks.check_posture(env, mode)}


@pytest.fixture
def documents(monkeypatch):
    """Control the operator and bundled sections doctor reads."""
    operator: dict[str, object] = {}
    bundled: dict[str, object] = {}
    monkeypatch.setattr(settings, "operator", lambda name: operator.get(name, {}))
    monkeypatch.setattr(settings, "bundled", lambda name: bundled.get(name, {}))
    return operator, bundled


def test_posture_document_reports_an_unreadable_operator_file(monkeypatch):
    def boom(name):
        raise ValueError(f"bad {name}")

    monkeypatch.setattr(settings, "operator", boom)
    operator_doc, _bundled, error = checks._posture_document()
    assert error == "ValueError: bad security"
    assert operator_doc["sandbox"] == {}


def test_posture_document_reports_an_unreadable_bundled_file(monkeypatch):
    def boom(name):
        raise KeyError(name)

    monkeypatch.setattr(settings, "operator", lambda name: {})
    monkeypatch.setattr(settings, "bundled", boom)
    _operator, bundled_doc, error = checks._posture_document()
    assert error is not None and error.startswith("KeyError")
    assert bundled_doc["egress"] == {}


def test_posture_shows_a_red_row_when_the_operator_file_cannot_be_read(monkeypatch):
    def boom(name):
        raise ValueError("yaml broke")

    monkeypatch.setattr(settings, "operator", boom)
    results = _posture({})
    assert results["config.document"].status == "invalid"
    assert "yaml broke" in results["config.document"].detail


def test_route_modes_reads_the_global_chat_and_scheduler_overrides():
    document = {
        "sandbox": {
            "chat": {"mode": "OFF"},
            "scheduler": {"mode": False},
        }
    }
    assert checks._route_modes(document) == [
        ("sandbox.chat.mode", "off"),
        ("sandbox.scheduler.mode", "off"),
    ]


def test_route_modes_ignores_a_sandbox_section_that_is_not_a_mapping():
    assert checks._route_modes({"sandbox": "jail"}) == []


def test_truthy_egress_spelling_reads_as_gated():
    results = _posture({"COTF_SANDBOX": "jail", "COTF_SANDBOX_EGRESS": "on"})
    assert results["sandbox.egress"].status == "ok"
    assert results["sandbox.egress"].detail.startswith("gated")


def test_non_boolean_scope_sessions_is_invalid_and_reads_strict():
    results = _posture({"COTF_SANDBOX_SCOPE_SESSIONS": "banana"})
    row = results["sandbox.scope_sessions"]
    assert row.status == "invalid"
    assert "'banana' is not a boolean" in row.detail


def test_explicit_but_empty_slack_approvers_warns_that_nobody_can_approve():
    results = _posture({"SLACK_APPROVERS": ""})
    assert results["approvers"].status == "warn"
    assert "names nobody valid" in results["approvers"].detail


def test_truthy_bool_row_is_ok_without_the_default_suffix():
    results = _posture({"COTF_JOBS_REQUIRE_SIGNED": "yes"})
    row = results["jobs.require_signed"]
    assert row.status == "ok"
    assert "(the default; unset)" not in row.detail


def test_non_boolean_bool_row_is_invalid_and_fails_closed():
    results = _posture({"COTF_JOBS_REQUIRE_SIGNED": "maybe"})
    row = results["jobs.require_signed"]
    assert row.status == "invalid"
    assert "fails closed (on)" in row.detail


def test_unknown_route_mode_is_invalid(documents):
    operator, _bundled = documents
    operator["sandbox"] = {"chat": {"slack": {}, "mode": "banana"}}
    row = _posture({"COTF_SANDBOX": "jail"})["sandbox.routes_weakest"]
    assert row.status == "invalid"
    assert "'banana'" in row.detail


def test_route_overrides_no_weaker_than_the_global_mode_are_ok(documents):
    operator, _bundled = documents
    operator["sandbox"] = {"chat": {"mode": "jail"}}
    row = _posture({"COTF_SANDBOX": "jail"})["sandbox.routes_weakest"]
    assert row.status == "ok"
    assert row.detail == "weakest of 1 route override(s) is jail (sandbox.chat.mode)"


def test_unknown_sandbox_fs_is_invalid():
    row = _posture({"COTF_SANDBOX_FS": "everything"})["sandbox.fs"]
    assert row.status == "invalid"
    assert "'everything' is not deny-most or allow-reads" in row.detail


def test_egress_widening_is_listed_by_kind(documents):
    operator, bundled = documents
    bundled["egress"] = {"allow": ["api.example.com"]}
    operator["egress"] = {
        "allow": ["api.example.com", "extra.example.org"],
        "private_allow": ["10.0.0.5"],
        "never_ask": [],
    }
    row = _posture({"COTF_EGRESS_ALLOWED_PORTS": "443,8443"})["egress.allowlist"]
    assert "1 allow host(s) beyond the bundled list" in row.detail
    assert "1 private_allow entr(ies)" in row.detail
    assert "never_ask is emptied" in row.detail
    assert "allowed_ports is 443,8443" in row.detail


@pytest.mark.parametrize("mode", ["bypassPermissions", "dontAsk"])
def test_claude_mode_that_asks_nothing_is_invalid(documents, mode):
    operator, _bundled = documents
    operator["permissions"] = {"claude_mode": mode}
    row = _posture({})["permissions.claude_mode"]
    assert row.status == "invalid"
    assert row.detail.startswith(f"{mode} asks nothing")


def test_unknown_claude_mode_is_invalid(documents):
    operator, _bundled = documents
    operator["permissions"] = {"claude_mode": "yolo"}
    row = _posture({})["permissions.claude_mode"]
    assert row.status == "invalid"
    assert "'yolo' is not a known claude_mode" in row.detail


def test_limits_report_values_that_are_not_numbers():
    env = {
        "COTF_MAX_CONCURRENT_TURNS": "many",
        "COTF_TURN_TIMEOUT_SECONDS": "soon",
    }
    row = _posture(env)["limits"]
    assert "max_concurrent_turns='many' is not an integer" in row.detail
    assert "turn_timeout_seconds='soon' is not a number" in row.detail


def test_limits_report_a_timeout_that_disables_the_cap():
    env = {"COTF_MAX_CONCURRENT_TURNS": "2", "COTF_TURN_TIMEOUT_SECONDS": "0"}
    row = _posture(env)["limits"]
    assert "turn_timeout_seconds=0 disables the turn timeout" in row.detail


def test_a_crashing_permission_check_becomes_a_warning(monkeypatch):
    def boom():
        raise RuntimeError("stat failed")

    monkeypatch.setattr(settings, "permission_problems", boom)
    row = _posture({})["config.permissions"]
    assert row.status == "warn"
    assert "permission check failed: RuntimeError: stat failed" in row.detail


def test_a_symlink_that_cannot_be_probed_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(checks, "DATA_DIR", tmp_path, raising=False)
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", tmp_path)
    real = Path.is_symlink

    def flaky(self):
        if self.parent == tmp_path and self.name == ".env":
            raise OSError("stale handle")
        return real(self)

    monkeypatch.setattr(Path, "is_symlink", flaky)
    (tmp_path / "target").write_text("x")
    (tmp_path / "cron.yaml").symlink_to(tmp_path / "target")
    row = _posture({})["config.symlinks"]
    assert "cron.yaml -> " in row.detail
    assert ".env" not in row.detail


def test_a_crashing_duplicate_key_scan_hides_the_row(monkeypatch):
    def boom(path):
        raise OSError("unreadable")

    monkeypatch.setattr(envfile, "duplicate_keys", boom)
    results = _posture({})
    assert "env.duplicate_keys" not in results
    assert "env.precedence" in results  # the rest of the posture still rendered


def test_duplicate_env_keys_are_named_in_a_warning_row(monkeypatch):
    monkeypatch.setattr(envfile, "duplicate_keys", lambda path: ["SLACK_BOT_TOKEN"])
    row = _posture({})["env.duplicate_keys"]
    assert row.status == "warn"
    assert "SLACK_BOT_TOKEN more than once" in row.detail
    assert row.fix_hint == "remove the stale duplicate line(s) from .env"

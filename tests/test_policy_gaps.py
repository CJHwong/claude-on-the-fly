"""Policy edges: quota shapes, legacy prefixes, `file` flags, and runtime gating."""

from __future__ import annotations

import logging

import pytest

from claude_on_the_fly import policy, settings
from claude_on_the_fly.policy import Verdict, tool_decision

# --- parsing edges ---------------------------------------------------------


@pytest.mark.parametrize("limit", ["5", True, 2.5, None])
def test_quota_mapping_limit_must_be_an_integer(limit) -> None:
    with pytest.raises(ValueError, match="quota limit must be an integer"):
        policy._quota({"limit": limit}, "entry")


@pytest.mark.parametrize("value", [5, "gh pr", 3.5, object()])
def test_legacy_words_rejects_non_lists(value) -> None:
    with pytest.raises(ValueError, match="w must be a list"):
        policy._legacy_words(value, "w")


# --- tool_decision ---------------------------------------------------------


def test_path_qualified_non_bash_program_asks() -> None:
    decision = tool_decision("/bin/cat", ["notes.txt"])
    assert decision.verdict is Verdict.ASK
    assert decision.reason == "path-qualified program"


@pytest.mark.parametrize("flag", ["-C", "--compile", "--compile=out.mgc"])
def test_file_compile_flags_are_not_read_only(flag: str) -> None:
    decision = tool_decision("Bash", f"file {flag} magic")
    assert decision.verdict is Verdict.ASK
    assert decision.reason == "file is not read-only"


def test_plain_file_invocation_stays_read_only() -> None:
    assert tool_decision("Bash", "file notes.txt").verdict is Verdict.ALLOW


# --- runtime integration ---------------------------------------------------


def _write_policy(operator_settings, monkeypatch, mode: str, body: str) -> None:
    monkeypatch.setenv("COTF_POLICY_MODE", mode)
    operator_settings.write_text(f"policy:\n  mode: {mode}\n{body}", encoding="utf-8")


def test_policy_mode_rejects_unknown_value(monkeypatch) -> None:
    monkeypatch.setenv("COTF_POLICY_MODE", "sometimes")
    with pytest.raises(settings.SettingsError, match=r"policy\.mode must be"):
        policy.policy_mode()


def test_load_operator_policy_is_empty_without_a_section(operator_settings) -> None:
    loaded = policy.load_operator_policy()
    assert loaded.entries == ()


def test_load_operator_policy_parses_the_operator_section(
    operator_settings, monkeypatch
) -> None:
    _write_policy(
        operator_settings,
        monkeypatch,
        "enforce",
        "  entries:\n    - {name: no-gh, kind: command, decision: deny, scope: gh}\n",
    )
    loaded = policy.load_operator_policy()
    assert [item.name for item in loaded.entries] == ["no-gh"]
    assert loaded.decide("command", ["gh", "pr"]).verdict is Verdict.DENY


def test_load_operator_policy_raises_on_a_malformed_section(
    operator_settings, monkeypatch
) -> None:
    _write_policy(operator_settings, monkeypatch, "enforce", "  entires: []\n")
    with pytest.raises(ValueError, match="unknown keys"):
        policy.load_operator_policy()


def test_gate_is_inert_when_mode_is_off(operator_settings, monkeypatch) -> None:
    _write_policy(
        operator_settings,
        monkeypatch,
        "off",
        "  default: deny\n",
    )
    assert policy.gate("command", ["gh", "pr"]) is None


def test_gate_ignores_a_manifest_without_entries_or_defaults(
    operator_settings, monkeypatch
) -> None:
    _write_policy(operator_settings, monkeypatch, "enforce", "  entries: []\n")
    assert policy.gate("command", ["gh", "pr"]) is None


def test_gate_observe_logs_but_does_not_refuse(
    operator_settings, monkeypatch, caplog
) -> None:
    _write_policy(operator_settings, monkeypatch, "observe", "  default: deny\n")
    with caplog.at_level(logging.WARNING, logger=policy.logger.name):
        assert policy.gate("command", ["gh", "pr"]) is None
    assert "policy (observe): command" in caplog.text
    assert "would be" in caplog.text


def test_gate_enforce_returns_the_refusal(operator_settings, monkeypatch) -> None:
    _write_policy(operator_settings, monkeypatch, "enforce", "  default: deny\n")
    decision = policy.gate("command", ["gh", "pr"])
    assert decision is not None
    assert decision.verdict is Verdict.DENY


def test_visible_names_untouched_outside_enforce(
    operator_settings, monkeypatch
) -> None:
    _write_policy(operator_settings, monkeypatch, "observe", "  default: deny\n")
    assert policy.visible_names(["gh", "aws"]) == ["gh", "aws"]


def test_visible_names_untouched_for_a_manifest_without_entries_or_defaults(
    operator_settings, monkeypatch
) -> None:
    _write_policy(operator_settings, monkeypatch, "enforce", "  entries: []\n")
    assert policy.visible_names(["gh", "aws"]) == ["gh", "aws"]


def test_visible_names_hides_every_name_under_a_declared_per_kind_deny(
    operator_settings, monkeypatch
) -> None:
    _write_policy(
        operator_settings,
        monkeypatch,
        "enforce",
        "  defaults:\n    tool: deny\n    command: deny\n",
    )
    assert policy.visible_names(["gh", "aws"], kind="tool") == []


def test_visible_names_keeps_names_when_the_declared_deny_is_another_kind(
    operator_settings, monkeypatch
) -> None:
    _write_policy(
        operator_settings,
        monkeypatch,
        "enforce",
        "  defaults:\n    host: deny\n",
    )
    assert policy.visible_names(["gh"], kind="tool") == ["gh"]

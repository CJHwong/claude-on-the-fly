"""sandbox_macos: the loopback setting reader."""

from __future__ import annotations

from claude_on_the_fly import sandbox_macos


def test_the_macos_reader_treats_a_null_value_as_off_and_a_typo_as_on(
    monkeypatch, operator_settings
):
    monkeypatch.delenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", raising=False)
    operator_settings.write_text("sandbox:\n  broker_only_loopback: ~\n")
    assert sandbox_macos.broker_only_loopback() is False
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "ture")
    assert sandbox_macos.broker_only_loopback() is True

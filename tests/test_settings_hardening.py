"""P0-1/P0-5: broken security config fails closed; new installs start gated."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_on_the_fly import settings


@pytest.fixture()
def operator_file(monkeypatch, tmp_path: Path) -> Path:
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    return tmp_path / "config.yaml"


def test_unparseable_config_refuses_in_enforce(operator_file: Path) -> None:
    operator_file.write_text("permissions: [unclosed\n", encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        settings.operator("permissions")
    with pytest.raises(settings.SettingsError):
        settings.check_operator_settings()


def test_unparseable_config_degrades_in_warn(operator_file: Path, monkeypatch) -> None:
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    operator_file.write_text("permissions: [unclosed\n", encoding="utf-8")
    assert settings.operator("permissions") == {}


def test_security_section_type_error_refuses(operator_file: Path) -> None:
    operator_file.write_text("permissions: just-a-string\n", encoding="utf-8")
    with pytest.raises(settings.SettingsError):
        settings.operator("permissions")


def test_cosmetic_section_type_error_degrades(operator_file: Path) -> None:
    operator_file.write_text("suggestions: just-a-string\n", encoding="utf-8")
    assert settings.operator("suggestions") == {}


def test_invalid_strict_config_value_refuses(monkeypatch) -> None:
    monkeypatch.setenv("COTF_STRICT_CONFIG", "maybe")
    with pytest.raises(settings.SettingsError):
        settings.strict_config()


def test_new_install_seed_is_gated(operator_file: Path) -> None:
    seeded = settings.seed_operator_settings()
    assert seeded == operator_file
    text = operator_file.read_text(encoding="utf-8")
    assert 'mode: "ask"' in text
    assert 'mode: "env"' in text
    # Seeding never overwrites an existing operator file.
    operator_file.write_text('permissions:\n  mode: "off"\n', encoding="utf-8")
    assert settings.seed_operator_settings() is None
    assert 'mode: "off"' in operator_file.read_text(encoding="utf-8")

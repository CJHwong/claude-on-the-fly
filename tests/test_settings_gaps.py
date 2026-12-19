"""Settings loader: hostile YAML, unusable values, seeding races, posture warnings."""

from __future__ import annotations

import errno
import logging
import os

import pytest

from claude_on_the_fly import settings


@pytest.fixture(autouse=True)
def _clean_environment(monkeypatch):
    for name in (
        "COTF_STRICT_CONFIG",
        "COTF_SANDBOX",
        "COTF_POLICY_MODE",
        "COTF_BROKER_PRIVSEP",
        "COTF_JOBS_REQUIRE_SIGNED",
        "COTF_SANDBOX_EGRESS",
        "SLACK_ALLOWED_SENDER_IDS",
        "COTF_TAINT",
    ):
        monkeypatch.delenv(name, raising=False)


# --- _validate_yaml_numbers ----------------------------------------------------


def test_validator_refuses_a_document_nested_past_the_depth_limit():
    document: object = "leaf"
    for _ in range(settings._MAX_YAML_DEPTH + 5):
        document = [document]
    with pytest.raises(ValueError, match="nested deeper than"):
        settings._validate_yaml_numbers(document)


def test_validator_refuses_a_dict_that_contains_itself():
    loop: dict[str, object] = {}
    loop["again"] = loop
    with pytest.raises(ValueError, match="recursive anchor"):
        settings._validate_yaml_numbers(loop)


def test_validator_refuses_a_list_that_contains_itself():
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(ValueError, match="recursive anchor"):
        settings._validate_yaml_numbers(loop)


def test_a_recursive_yaml_anchor_in_a_file_is_refused(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("sandbox: &loop\n  again: *loop\n", encoding="utf-8")
    with pytest.raises(ValueError, match="recursive anchor"):
        settings.read_document(path)


# --- load_yaml_no_duplicates ---------------------------------------------------


def test_the_yaml_value_key_is_not_counted_as_a_duplicate():
    assert settings.load_yaml_no_duplicates("=: 1\n=: 2\n") == {"=": 2}


def test_a_merge_key_may_repeat_but_an_explicit_key_may_not():
    merged = settings.load_yaml_no_duplicates(
        "base: &x {k: 1}\nuse:\n  <<: *x\n  <<: *x\n"
    )
    assert merged == {"base": {"k": 1}, "use": {"k": 1}}
    with pytest.raises(ValueError, match="duplicate"):
        settings.load_yaml_no_duplicates("mode: ask\nmode: off\n")


# --- read_document --------------------------------------------------------------


def test_read_document_refuses_a_directory(tmp_path):
    with pytest.raises(ValueError, match="is not a regular file"):
        settings.read_document(tmp_path)


def test_read_document_refuses_bytes_that_are_not_utf8(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_bytes(b"sandbox:\n  mode: \xff\xfe\n")
    with pytest.raises(ValueError, match="not valid UTF-8"):
        settings.read_document(path)


# --- bundled --------------------------------------------------------------------


def test_a_missing_bundled_template_refuses_in_enforce(
    operator_settings, monkeypatch, tmp_path
):
    monkeypatch.setattr(settings, "BUNDLED_SETTINGS", tmp_path / "missing.yaml")
    with pytest.raises(settings.SettingsError, match="broken install"):
        settings.bundled("egress")


def test_a_missing_bundled_template_degrades_to_empty_in_warn(
    operator_settings, monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    monkeypatch.setattr(settings, "BUNDLED_SETTINGS", tmp_path / "missing.yaml")
    with caplog.at_level(logging.ERROR, logger=settings.logger.name):
        assert settings.bundled("egress") == {}
    assert "broken install" in caplog.text


# --- _flatten -------------------------------------------------------------------

_FIELD = settings.Field("COTF_X")


@pytest.mark.parametrize("value", [float("inf"), float("nan"), 1e30])
def test_flatten_refuses_a_float_that_is_not_finite_or_too_large(value):
    with pytest.raises(ValueError, match="not finite or is too large"):
        settings._flatten(_FIELD, value)


def test_flatten_refuses_an_integer_past_the_config_limit():
    with pytest.raises(ValueError, match="is too large"):
        settings._flatten(_FIELD, settings.MAX_CONFIG_NUMBER + 1)


@pytest.mark.parametrize("error", [OverflowError("big"), ValueError("odd")])
def test_flatten_reports_a_value_that_cannot_be_printed(error):
    class Unprintable:
        def __str__(self):
            raise error

    with pytest.raises(ValueError, match="unusable value"):
        settings._flatten(_FIELD, Unprintable())


# --- resolved -------------------------------------------------------------------


def test_an_unusable_security_setting_refuses_in_enforce(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: {a: 1}\n", encoding="utf-8")
    with pytest.raises(settings.SettingsError, match="refusing to substitute"):
        settings.resolved({})


def test_an_unusable_security_setting_is_dropped_in_warn(
    operator_settings, monkeypatch, caplog
):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    operator_settings.write_text("sandbox:\n  mode: {a: 1}\n", encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger=settings.logger.name):
        values = settings.resolved({})
    assert "COTF_SANDBOX" not in values
    assert "ignoring `sandbox.mode`" in caplog.text


# --- seeding --------------------------------------------------------------------


def test_fsync_dir_gives_up_quietly_when_the_directory_cannot_be_opened(
    tmp_path, monkeypatch
):
    def refuse(*_args, **_kwargs):
        raise PermissionError(errno.EACCES, "no")

    monkeypatch.setattr(settings.os, "open", refuse)
    assert settings._fsync_dir(tmp_path) is None


def test_fsync_dir_releases_the_descriptor_when_fsync_fails(tmp_path, monkeypatch):
    closed: list[int] = []
    real_close = os.close

    def refuse(_fd):
        raise OSError(errno.EINVAL, "no directory fsync")

    def tracking_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(settings.os, "fsync", refuse)
    monkeypatch.setattr(settings.os, "close", tracking_close)
    settings._fsync_dir(tmp_path)
    assert len(closed) == 1


def test_seed_yields_to_another_process_staging_the_same_file(operator_settings):
    operator_settings.parent.mkdir(exist_ok=True)
    stage = operator_settings.with_name(f".{operator_settings.name}.seed-{os.getpid()}")
    stage.write_text("someone else is writing this")
    assert settings.seed_operator_settings() is None
    assert not operator_settings.exists()
    assert stage.read_text() == "someone else is writing this"


def test_seed_yields_when_the_file_appears_before_the_publish(
    operator_settings, monkeypatch
):
    def lose_the_race(src, dst):
        raise FileExistsError(errno.EEXIST, "exists")

    monkeypatch.setattr(settings.os, "link", lose_the_race)
    assert settings.seed_operator_settings() is None
    assert not operator_settings.exists()
    leftovers = [p for p in operator_settings.parent.iterdir() if "seed" in p.name]
    assert leftovers == []  # the staged copy is cleaned up


# --- weak-posture warnings --------------------------------------------------------


def _weak_posture_warnings(document, caplog):
    with caplog.at_level(logging.WARNING, logger=settings.logger.name):
        settings._warn_weak_posture(document)
    return [
        record.getMessage()
        for record in caplog.records
        if "weak posture" in record.getMessage()
    ]


def test_every_boundary_removing_setting_gets_its_own_warning(monkeypatch, caplog):
    monkeypatch.setattr(settings, "resolved", lambda *a, **k: {})
    monkeypatch.setattr(settings, "permission_problems", lambda: [])
    document = {
        "policy": {"mode": "off"},
        "broker": {"privsep": "legacy"},
        "jobs": {"require_signed": False},
        "security": {"strict_config": "warn"},
        "slack": {"allowed_senders": "U1, *"},
        "sandbox": {"egress": "open"},
    }
    messages = _weak_posture_warnings(document, caplog)
    for expected in (
        "policy.mode is off",
        "broker.privsep is legacy",
        "jobs.require_signed is off",
        "security.strict_config is warn",
        "slack.allowed_senders is `*`",
        "sandbox.egress is open",
    ):
        assert any(expected in message for message in messages), expected


def test_posture_warnings_survive_an_unreadable_resolved_mapping(monkeypatch, caplog):
    def boom(*_args, **_kwargs):
        raise RuntimeError("config broke")

    monkeypatch.setattr(settings, "resolved", boom)
    monkeypatch.setattr(settings, "permission_problems", lambda: [])
    messages = _weak_posture_warnings({"policy": {"mode": "off"}}, caplog)
    assert any("policy.mode is off" in message for message in messages)


def test_a_setting_left_at_the_bundled_default_raises_no_warning(monkeypatch, caplog):
    monkeypatch.setattr(settings, "resolved", lambda *a, **k: {})
    monkeypatch.setattr(settings, "permission_problems", lambda: [])
    messages = _weak_posture_warnings({}, caplog)
    assert not any("policy.mode" in m or "broker.privsep" in m for m in messages)


# --- startup check ----------------------------------------------------------------


def test_a_config_path_that_is_a_directory_refuses_in_enforce(operator_settings):
    operator_settings.mkdir()
    with pytest.raises(settings.SettingsError, match="not a regular file"):
        settings.check_operator_settings()


def test_a_config_path_that_is_a_directory_falls_back_in_warn(
    operator_settings, monkeypatch, caplog
):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    operator_settings.mkdir()
    with caplog.at_level(logging.ERROR, logger=settings.logger.name):
        settings.check_operator_settings()
    assert "bundled defaults in effect" in caplog.text

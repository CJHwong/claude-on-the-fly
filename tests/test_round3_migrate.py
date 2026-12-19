"""Round-3 J: migration/doctor hardening (J1-J18)."""

from __future__ import annotations

import json
import logging
import os
import stat

import pytest

from claude_on_the_fly import checks, claims, cron, envfile, sandbox, settings
from claude_on_the_fly.telegram import TelegramFrontend
from claude_on_the_fly.tui import env_editor
from claude_on_the_fly.turns import PendingTurn, TurnJournal


def _posture(env, mode="ask"):
    return {r.name: r for r in checks.check_posture(env, mode)}


# J1/J12/J16/J8: seeding is gated, atomic, 0600, parent 0700, symlink-safe.
def test_seed_is_gated_atomic_0600_and_parent_0700(tmp_path, monkeypatch):
    data = tmp_path / "data"
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
    seeded = settings.seed_operator_settings()
    assert seeded == data / "config.yaml"
    text = seeded.read_text()
    assert 'mode: "env"' in text  # gated seed, not the raw template's off
    assert stat.S_IMODE(seeded.stat().st_mode) == 0o600
    assert stat.S_IMODE(data.stat().st_mode) == 0o700
    assert not list(data.glob(".config.yaml.seed-*"))  # temp published+removed
    assert settings.seed_operator_settings() is None  # never overwrites


def test_seed_refuses_dangling_symlink(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    target = tmp_path / "victim.yaml"
    (data / "config.yaml").symlink_to(target)
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
    assert settings.seed_operator_settings() is None
    assert not target.exists()


def test_env_editor_seed_0600_and_symlink_safe(tmp_path):
    target = tmp_path / "sub" / "cron.yaml"
    created = env_editor.open_in_editor(
        target, seed="# t\n", runner=lambda cmd, check=False: None
    )
    assert created
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.parent.stat().st_mode) == 0o700
    victim = tmp_path / "victim"
    link = tmp_path / "link.yaml"
    link.symlink_to(victim)
    env_editor.open_in_editor(link, seed="x", runner=lambda cmd, check=False: None)
    assert not victim.exists()


# J2/J18: posture rows complete; scope_sessions absent = on.
def test_posture_rows_complete_and_defaults_truthful():
    results = _posture({})
    for name in (
        "security.strict_config",
        "security.taint",
        "security.output_sanitize",
        "policy.mode",
        "broker.privsep",
        "jobs.require_signed",
        "sandbox.strict_namespaces",
        "sandbox.routes_weakest",
        "sandbox.fs",
        "sandbox.write_paths",
        "egress.allowlist",
        "permissions.claude_mode",
        "slack.allowed_senders",
        "limits",
        "config.permissions",
        "config.symlinks",
        "env.precedence",
    ):
        assert name in results, name
    assert results["security.strict_config"].status == "ok"
    assert results["security.taint"].status == "warn"  # default warn
    assert results["policy.mode"].status == "warn"  # default observe
    assert results["broker.privsep"].status == "ok"
    assert results["jobs.require_signed"].status == "ok"
    assert results["sandbox.strict_namespaces"].status == "ok"
    # J18: absent scope_sessions is on (inert here, unjailed), not off.
    assert "inert" in results["sandbox.scope_sessions"].detail
    assert "default" in results["sandbox.scope_sessions"].detail


def test_posture_weak_values_warn():
    results = _posture(
        {
            "COTF_SANDBOX": "jail",
            "COTF_STRICT_CONFIG": "warn",
            "COTF_TAINT": "off",
            "COTF_POLICY_MODE": "off",
            "COTF_BROKER_PRIVSEP": "legacy",
            "COTF_JOBS_REQUIRE_SIGNED": "false",
            "COTF_SANDBOX_STRICT_NAMESPACES": "false",
            "COTF_SANDBOX_FS": "allow-reads",
            "COTF_SANDBOX_WRITE_PATHS": "/tmp/notes",
            "COTF_EGRESS_ALLOWED_PORTS": "443,8443",
            "SLACK_ALLOWED_SENDER_IDS": "*",
            "COTF_MAX_CONCURRENT_TURNS": "0",
            "COTF_SANDBOX_SCOPE_SESSIONS": "false",
        }
    )
    assert results["security.strict_config"].status == "warn"
    assert results["security.taint"].status == "invalid"
    assert results["policy.mode"].status == "invalid"
    assert results["broker.privsep"].status == "warn"
    assert results["jobs.require_signed"].status == "warn"
    assert results["sandbox.strict_namespaces"].status == "warn"
    assert results["sandbox.fs"].status == "warn"
    assert results["sandbox.write_paths"].status == "warn"
    assert results["egress.allowlist"].status == "warn"
    assert results["slack.allowed_senders"].status == "warn"
    assert results["limits"].status == "warn"
    assert results["sandbox.scope_sessions"].status == "warn"
    assert "off" in results["sandbox.scope_sessions"].detail


def test_posture_route_weakest_and_claude_mode(operator_settings):
    operator_settings.write_text(
        "sandbox:\n  mode: jail\n  chat:\n    slack:\n      C1: off\n"
        "permissions:\n  mode: ask\n  claude_mode: auto\n"
    )
    results = _posture({"COTF_SANDBOX": "jail"})
    assert results["sandbox.routes_weakest"].status == "invalid"
    assert "C1" in results["sandbox.routes_weakest"].detail
    assert results["permissions.claude_mode"].status == "warn"


# J3: empty security env is unset; deliberate-empty trigger stays.
def test_empty_security_env_is_unset(operator_settings, monkeypatch):
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    monkeypatch.setenv("COTF_SANDBOX", "")
    assert settings.get("COTF_SANDBOX") == "jail"
    monkeypatch.setenv("SLACK_JOB_COMMAND", "")
    assert settings.lookup("SLACK_JOB_COMMAND") == ""


# J4: duplicate .env keys + sources.
def test_duplicate_env_keys_and_sources(tmp_path, monkeypatch, caplog):
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\n# A=old\nA=2\nexport B=3\nB=4\n")
    assert envfile.duplicate_keys(env_file) == ["A", "B"]
    monkeypatch.setenv("SHELL_ONLY", "x")
    sources = envfile.value_sources(env_file)
    assert sources["A"] == ".env"
    assert sources["SHELL_ONLY"] == "shell"
    with caplog.at_level(logging.WARNING):
        envfile.merged(env_file)
    assert "more than once" in caplog.text


def test_resolved_sources_names_origin(operator_settings, monkeypatch):
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    sources = settings.resolved_sources({})
    assert sources["COTF_SANDBOX"] == "config.yaml"
    assert sources["COTF_MAX_CONCURRENT_TURNS"] == "bundled defaults"
    assert settings.resolved_sources({"COTF_SANDBOX": "env"})["COTF_SANDBOX"] == (
        "environment"
    )


# J5/J6/J7 + J8: startup warnings for weak posture and permissions.
def test_startup_warns_weak_posture_and_permissions(
    operator_settings, monkeypatch, caplog
):
    operator_settings.write_text(
        'sandbox:\n  mode: "off"\npermissions:\n  mode: "off"\n'
        'security:\n  taint: "off"\nslack:\n  allowed_senders: ["*"]\n'
    )
    os.chmod(operator_settings, 0o666)
    for name in ("COTF_SANDBOX", "COTF_TAINT", "SLACK_ALLOWED_SENDER_IDS"):
        monkeypatch.delenv(name, raising=False)
    with caplog.at_level(logging.WARNING):
        settings.check_operator_settings()
    assert "sandbox.mode is off" in caplog.text
    assert "permissions.mode is off" in caplog.text
    assert "security.taint is off" in caplog.text
    assert "allowed_senders is `*`" in caplog.text
    assert "group/world-writable" in caplog.text


# J9: link targets include .env/memory; workspace .env write-denied.
def test_link_targets_include_env_and_memory(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "env").write_text("SECRET=1")
    (data / ".env").symlink_to(outside / "env")
    (data / "memory").symlink_to(outside)
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
    targets = sandbox._data_dir_link_targets()
    assert (outside / "env") in targets
    assert outside in targets
    assert ".env" in sandbox._PROJECT_WRITE_DENIES


def test_doctor_symlink_and_permission_rows(tmp_path, monkeypatch):
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.yaml").write_text("sandbox:\n  mode: jail\n")
    os.chmod(data / "config.yaml", 0o666)
    (data / ".env").symlink_to(tmp_path / "elsewhere.env")
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
    results = _posture({"COTF_SANDBOX": "jail"})
    assert results["config.permissions"].status == "warn"
    assert results["config.symlinks"].status == "warn"
    assert ".env" in results["config.symlinks"].detail


# J10: upgrade/daemons security sections, recursive unknown keys, cron root.
def test_upgrade_daemons_security_and_recursive_unknown(operator_settings):
    assert {"upgrade", "daemons"} <= settings.SECURITY_SECTIONS
    operator_settings.write_text("upgrade:\n  comand: make\n")
    with pytest.raises(settings.SettingsError, match="comand"):
        settings.check_operator_settings()
    operator_settings.write_text("sandbox:\n  chat:\n    modee: jail\n")
    settings._DOCUMENTS.clear()
    with pytest.raises(settings.SettingsError, match="modee"):
        settings.check_operator_settings()
    operator_settings.write_text("agent:\n  claude:\n    modee: pty\n")
    settings._DOCUMENTS.clear()
    with pytest.raises(settings.SettingsError, match="modee"):
        settings.check_operator_settings()


def test_cron_root_whitelist(tmp_path):
    path = tmp_path / "cron.yaml"
    path.write_text("entires:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n")
    with pytest.raises(ValueError, match="entires"):
        cron.load_config(path)
    path.write_text(
        "entries:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n"
        "jobs:\n  - name: b\n    cron: '* * * * *'\n    prompt: y\n"
    )
    with pytest.raises(ValueError, match="both"):
        cron.load_config(path)


# J11: doctor crash capture.
def test_check_all_captures_group_crash(monkeypatch):
    def boom(env):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(checks, "check_binaries", boom)
    groups = checks.check_all({})
    assert groups["binaries"][0].name == "doctor.binaries"
    assert groups["binaries"][0].status == "invalid"
    assert "kaboom" in groups["binaries"][0].detail
    assert groups["posture"]  # other groups still ran


def test_jobs_doctor_includes_posture(monkeypatch, capsys):
    from claude_on_the_fly.jobs import cli

    monkeypatch.setattr(cli.settings, "environment", lambda: {})
    cli._cmd_doctor()
    out = capsys.readouterr().out
    assert "security.taint" in out
    assert "jobs.require_signed" in out


# J12: cron migrate lexists/O_EXCL/0600, kept original never overwritten.
def test_cron_migrate_0600_and_symlink_safe(tmp_path):
    legacy = tmp_path / "schedule.yaml"
    legacy.write_text("jobs:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n")
    target = tmp_path / "cron.yaml"
    summary = cron.migrate_legacy_config(legacy, target)
    assert summary and "migrated" in summary
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert "entries:" in target.read_text()
    # Dangling symlink target: no migration, victim untouched.
    legacy2 = tmp_path / "schedule2.yaml"
    legacy2.write_text("jobs:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n")
    victim = tmp_path / "victim.yaml"
    link = tmp_path / "cron2.yaml"
    link.symlink_to(victim)
    assert cron.migrate_legacy_config(legacy2, link) is None
    assert not victim.exists() and legacy2.exists()


# J13: claims duplicate frontmatter + field whitelist.
def test_claims_duplicate_and_unknown_frontmatter():
    raw = "---\nid: a\ntype: fact\nstatus: proposed\nstatus: active\n---\ntext\n"
    with pytest.raises(claims.ClaimError, match="duplicate"):
        claims._parse(raw, "a.md")
    raw = "---\nid: a\ntype: fact\nstatus: active\napprovd_by: op\n---\ntext\n"
    with pytest.raises(claims.ClaimError, match="approvd_by"):
        claims._parse(raw, "a.md")


# J14: telegram sessions per-entry validation + atomic 0600 save.
def test_telegram_sessions_per_entry_and_atomic(tmp_path, monkeypatch, caplog):
    sessions = tmp_path / "state" / "telegram-sessions.json"
    sessions.parent.mkdir(parents=True)
    sessions.write_text(
        json.dumps(
            {
                "42": "20260730-120000",
                "not-an-id": "20260730-120000",
                "43": "../../etc/passwd",
                "44": 12345,
            }
        )
    )
    monkeypatch.setattr("claude_on_the_fly.telegram.SESSIONS_FILE", sessions)
    frontend = object.__new__(TelegramFrontend)
    frontend._session_tokens = {}
    frontend._orchestrator = None
    with caplog.at_level(logging.WARNING):
        frontend._load_sessions()
    assert frontend._session_tokens == {42: "20260730-120000"}
    assert "dropped 3" in caplog.text
    frontend._save_sessions()
    assert stat.S_IMODE(sessions.stat().st_mode) == 0o600
    assert json.loads(sessions.read_text()) == {"42": "20260730-120000"}


# J15: journal drops are logged.
def test_journal_dropped_entries_logged(tmp_path, caplog):
    path = tmp_path / "turns.json"
    good = PendingTurn(chat_id=1, text="hi", turn_id="t1").to_dict()
    path.write_text(json.dumps([good, {"chat_id": "x"}, "junk", good]))
    journal = TurnJournal(path)
    with caplog.at_level(logging.WARNING):
        turns = journal.pending()
    assert [t.turn_id for t in turns] == ["t1"]
    assert "unusable" in caplog.text
    assert "duplicate turn_id" in caplog.text


# J17: cache stamp catches same-size/same-mtime replacement.
def test_document_cache_stamp_inode_ctime(operator_settings):
    operator_settings.write_text("sandbox:\n  mode: jail\n")
    assert settings.operator("sandbox")["mode"] == "jail"
    st = operator_settings.stat()
    replacement = operator_settings.with_name("replacement.yaml")
    replacement.write_text("sandbox:\n  mode: envv\n")  # same size
    os.utime(replacement, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(replacement, operator_settings)
    assert settings.operator("sandbox")["mode"] == "envv"

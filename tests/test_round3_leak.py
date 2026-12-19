"""Round-3 K regressions: leak, retention, and TUI surfaces.

Each test pins one place a credential or a stale pid could escape:
approval cards and their retired form, reply paths, cron entry logs,
the event audit log, log/state file modes, pid identity checks, and
retention sweeps that must neither delete aggregate conversation
trees nor follow a planted symlink.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import stat
import time
from pathlib import Path

import pytest

from claude_on_the_fly import agent, cron, heartbeat, logs, orchestrator, permissions
from claude_on_the_fly.approvals import ApprovalRequest
from claude_on_the_fly.events import EventLog
from claude_on_the_fly.jobs import orphans
from claude_on_the_fly.jobs.agent_runner import (
    prune_keyed_workspaces,
    sweep_outbox_archives,
    sweep_run_workspaces,
)
from claude_on_the_fly.output_sanitize import (
    SanitizingLogFilter,
    clean_log_text,
    mask_secrets,
)
from claude_on_the_fly.tui import supervisor

FAKE = "a1" * 24


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# --- K5: sanitize patterns ---------------------------------------------------


@pytest.mark.parametrize(
    "token",
    [
        "xapp-1-A0123-" + FAKE,
        "hf_" + FAKE,
        "glpat-" + FAKE,
        "npm_" + FAKE,
        "pypi-" + FAKE,
        "gsk_" + FAKE,
        "xai-" + FAKE,
        "dop_v1_" + "ab" * 32,
        "lin_api_" + FAKE,
        "sbp_" + "ab" * 20,
    ],
)
def test_k5_provider_token_shapes_are_masked(token: str) -> None:
    masked, redactions = mask_secrets(f"leaked {token} here")
    assert token not in masked
    assert "***" in masked
    assert redactions == 1


def test_k5_discord_cookie_query_pgp_jwt_userinfo() -> None:
    discord = "M" + "a" * 23 + "." + "b" * 6 + "." + "c" * 27
    masked, _ = mask_secrets(f"bot {discord}")
    assert discord not in masked

    masked, _ = mask_secrets("Cookie: session=abcdef123456; theme=dark")
    assert "abcdef123456" not in masked

    masked, _ = mask_secrets("https://x.test/dl?sig=abcdef123456789&page=2")
    assert "abcdef123456789" not in masked
    assert "page=2" in masked

    pgp = (
        "-----BEGIN PGP PRIVATE " + "KEY BLOCK-----\n"
        "Version: 1\n\n"
        "abcd1234efgh5678ijkl9012\n"
        "=abcd\n"
        "-----END PGP PRIVATE " + "KEY BLOCK-----\nafter"
    )
    masked, _ = mask_secrets(pgp)
    assert "abcd1234efgh" not in masked
    assert masked.endswith("after")

    jwt = "eyJ" + "a" * 12 + "==." + "b" * 12 + "==." + "c" * 12 + "=="
    masked, _ = mask_secrets(jwt)
    assert jwt not in masked

    masked, _ = mask_secrets("https://:hunter2secret@host.example/x")
    assert "hunter2secret" not in masked


@pytest.mark.parametrize(
    "text",
    [
        "secret=hunter2secret",
        "token: hunter2secret",
        "session_id=hunter2secret",
        "cookie=hunter2secret",
        "credential=hunter2secret",
        "private_key=hunter2secret",
    ],
)
def test_k5_assignment_keys_are_masked(text: str) -> None:
    masked, _ = mask_secrets(text)
    assert "hunter2secret" not in masked


def test_k5_log_filter_order_strip_mask_flatten() -> None:
    # An escape splitting the token, and a PEM block whose newlines
    # flattening would destroy: both must mask.
    split = "sk-" + "\x1b[0m" + FAKE
    assert FAKE not in clean_log_text(split)

    record = logging.LogRecord("t", logging.INFO, __file__, 1, "key %s", (split,), None)
    assert SanitizingLogFilter().filter(record)
    assert FAKE not in record.args[0]

    pem = (
        "-----BEGIN PRIVATE " + "KEY-----\n"
        "abcd1234efgh5678ijkl9012\n"
        "-----END PRIVATE " + "KEY-----"
    )
    assert "abcd1234efgh" not in clean_log_text(pem)


# --- K1: approval cards -------------------------------------------------------


def test_k1_card_detail_and_scope_mask_secrets() -> None:
    call = permissions.ToolCall(
        name="Bash",
        input={"command": f"curl -H 'Authorization: Bearer {FAKE}' https://x.test"},
    )
    request = permissions.request_for(call, Path("."), asked_by="cotf")
    assert FAKE not in request.detail
    assert FAKE not in request.scope
    # The grant subject still binds the exact call.
    assert "bash-exact:" in request.subject


def test_k1_write_payload_note_masks_secrets() -> None:
    call = permissions.ToolCall(
        name="Write",
        input={"file_path": "x.txt", "content": f"token = {FAKE}\n"},
    )
    detail = permissions.detail_for(call, asked_by="cotf")
    assert FAKE not in detail


def test_k1_retired_card_keeps_only_digest() -> None:
    from claude_on_the_fly import slack, telegram

    digest = "ab" * 32
    request = ApprovalRequest(
        kind="tool",
        subject=f"bash-exact:{digest}",
        detail="curl secret",
        ttl_seconds=60,
        origin="Bash",
        scope=f"bash:curl -H Bearer {FAKE}",
    )
    for decided in (slack._decided_text(request), telegram._decided_text(request)):
        assert FAKE not in decided
        assert "curl" not in decided
        assert digest[:12] in decided


# --- K6/K7: reply paths and public errors ------------------------------------


def test_k6_reply_masking_slack_and_telegram() -> None:
    from claude_on_the_fly import slack, telegram

    response = agent.Response(body=f"the key is sk-{FAKE}", suggestions=[f"sk-{FAKE}"])
    masked = slack._masked_response(response)
    assert FAKE not in masked.body
    assert FAKE not in masked.suggestions[0]
    assert FAKE not in telegram._masked_text(response.body)


def test_k7_public_error_masks_and_caps() -> None:
    text = orchestrator._public_error("Claude unavailable", f"bad key sk-{FAKE}")
    assert text.startswith("Claude unavailable:")
    assert FAKE not in text


def test_k6_cron_entry_log_masks_and_is_private(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cron, "LOG_DIR", tmp_path / "logs")
    cron.append_log("nightly", f"reply with sk-{FAKE}\n")
    path = cron.log_path("nightly")
    assert FAKE not in path.read_text()
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700


def test_k6_cron_drain_to_log_masks_across_chunks(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(cron, "LOG_DIR", tmp_path / "logs")

    async def run() -> None:
        stream = asyncio.StreamReader()
        stream.feed_data(b"start sk-")
        stream.feed_data(FAKE.encode())
        stream.feed_eof()
        kept, total = await cron._drain_to_log(stream, "nightly", 1024 * 1024)
        assert kept == total > 0

    asyncio.run(run())
    assert FAKE not in cron.log_path("nightly").read_text()


# --- K2/K8: retention sweeps ---------------------------------------------------


def _workspace(root: Path, *parts: str, age_days: float = 0) -> Path:
    path = root.joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    (path / "notes.md").write_text("x")
    if age_days:
        stamp = time.time() - age_days * 86400
        os.utime(path, (stamp, stamp))
    return path


def test_k2_prune_keyed_excludes_aggregate_directories(tmp_path) -> None:
    root = tmp_path / "workspaces"
    for name in ("dm", "channel", "mpim"):
        _workspace(root, "slack", name, "U123", age_days=100)
        # Age the aggregate itself: it must still never be a candidate.
        stamp = time.time() - 100 * 86400
        os.utime(root / "slack" / name, (stamp, stamp))
    for i in range(3):
        _workspace(root, "cron", f"key-{i}", age_days=10 - i)

    removed = prune_keyed_workspaces(tmp_path, max_per_platform=1)

    assert [p.name for p in removed] == ["key-0", "key-1"]
    for name in ("dm", "channel", "mpim"):
        assert (root / "slack" / name / "U123" / "notes.md").exists()


def test_k8_outbox_sweep_reaches_aggregate_depth(tmp_path) -> None:
    sent = (
        tmp_path
        / "workspaces"
        / "slack"
        / "dm"
        / "U123"
        / "outbox"
        / ".sent"
        / "20260101-000000"
    )
    sent.mkdir(parents=True)
    old = sent / "old.bin"
    old.write_bytes(b"x")
    stamp = time.time() - 90 * 86400
    os.utime(old, (stamp, stamp))

    removed = sweep_outbox_archives(tmp_path, keep_days=30)
    assert old in removed
    assert not old.exists()


def test_k8_sweep_refuses_symlinked_runs_and_stamp(tmp_path) -> None:
    outside = tmp_path / "outside"
    _workspace(outside, "victim", age_days=100)
    runs_parent = tmp_path / "workspaces" / "cron"
    runs_parent.mkdir(parents=True)
    (runs_parent / "__runs").symlink_to(outside, target_is_directory=True)
    assert sweep_run_workspaces(tmp_path, days=30) == []
    assert (outside / "victim" / "notes.md").exists()

    sent = tmp_path / "workspaces" / "slack" / "ws1" / "outbox" / ".sent"
    sent.mkdir(parents=True)
    target = tmp_path / "target.bin"
    target.write_bytes(b"keep")
    (sent / "link.bin").symlink_to(target)
    assert sweep_outbox_archives(tmp_path, keep_days=0, max_total_bytes=1) == []
    assert target.read_bytes() == b"keep"


# --- K3/K9: pid identity --------------------------------------------------------


def test_k3_orphan_basename_equality() -> None:
    assert orphans._same_command("claude", "/opt/bin/claude")
    assert not orphans._same_command("claude", "claude-evil")
    assert not orphans._same_command("claude-code", "claude")
    # Linux comm truncation is the one exception.
    assert orphans._same_command("claude-code-cli-long", "claude-code-cli")


def test_k3_orphan_sweep_verifies_start_time(tmp_path, monkeypatch) -> None:
    path = tmp_path / "worker.pids"
    start = heartbeat.process_start_time(os.getpid())
    assert start is not None
    path.write_text(
        json.dumps({"pgid": os.getpid(), "command": "claude", "start_time": 1.0}) + "\n"
    )
    ledger = orphans.ProcessLedger(path)
    monkeypatch.setattr(orphans, "_process_command", lambda _pid: "claude")
    killed: list[int] = []
    monkeypatch.setattr(orphans.os, "killpg", lambda pgid, _sig: killed.append(pgid))
    assert ledger.sweep() == 0
    assert killed == []

    path.write_text(
        json.dumps({"pgid": os.getpid(), "command": "claude", "start_time": start})
        + "\n"
    )
    assert ledger.sweep() == 1
    assert killed == [os.getpid()]
    assert _mode(path) == 0o600


def test_k3_supervisor_argv_is_structural() -> None:
    python = "/usr/bin/python3.12"
    assert supervisor._argv_is_daemon([python, "-m", "claude_on_the_fly.slack"], python)
    assert supervisor._argv_is_daemon(["/home/u/.venv/bin/claude-slack"], python)
    assert not supervisor._argv_is_daemon(["echo", "claude_on_the_fly"], "/bin/echo")
    assert not supervisor._argv_is_daemon(
        [python, "-c", "import claude_on_the_fly.slack"], python
    )
    assert not supervisor._argv_is_daemon(
        [python, "-m", "claude_on_the_fly.evil"], python
    )
    # Spoofed argv0 with a foreign executable refuses.
    assert not supervisor._argv_is_daemon(["claude-slack"], "/usr/bin/sleep")


def test_k9_pid_validation_and_frontend_whitelist(tmp_path, monkeypatch) -> None:
    assert heartbeat.valid_pid(True) is None
    assert heartbeat.valid_pid(0) is None
    assert heartbeat.valid_pid(-1) is None
    assert heartbeat.valid_pid(42) == 42

    monkeypatch.setattr(supervisor, "STATE_DIR", tmp_path)
    (tmp_path / "slack.json").write_text(json.dumps({"pid": True}))
    assert supervisor._resolve_pid("slack") is None
    (tmp_path / "slack.pid").write_text("42\n")
    (tmp_path / "slack.pid").chmod(0o644)  # independent of the runner's umask
    assert supervisor._resolve_pid("slack") == 42
    assert _mode(tmp_path / "slack.pid") != 0o600  # fixture file, untouched
    supervisor._write_pid("slack", 4242)
    assert _mode(tmp_path / "slack.pid") == 0o600

    with pytest.raises(ValueError):
        supervisor._resolve_pid("../slack")
    with pytest.raises(ValueError):
        supervisor.restart_command("slack; rm -rf /")
    with pytest.raises(ValueError):
        heartbeat.HeartbeatWriter("../slack", state_dir=tmp_path)


def test_k9_supervisor_refuses_symlinked_pid_file(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(supervisor, "STATE_DIR", tmp_path)
    target = tmp_path / "target"
    target.write_text("4242")
    (tmp_path / "slack.pid").symlink_to(target)
    assert supervisor._resolve_pid("slack") is None


# --- K4/K11: modes, core dumps ---------------------------------------------------


def test_k4_private_tree_and_log_file_modes(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.setenv("COTF_HOST_TAG", "testbox")
    nested = tmp_path / "state" / "deep"
    nested.mkdir(parents=True)
    nested.chmod(0o755)
    (tmp_path / "state").chmod(0o755)
    tmp_path.chmod(0o755)

    logs.tighten_private_tree(tmp_path)
    assert _mode(tmp_path) == 0o700
    assert _mode(tmp_path / "state") == 0o700
    assert _mode(nested) == 0o700

    handler = logs.DailyRoleFileHandler("slack")
    try:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", (), None)
        handler.emit(record)
    finally:
        handler.close()
    path = logs.log_file("slack")
    assert _mode(path) == 0o600
    assert _mode(path.parent) == 0o700


def test_k4_log_handler_refuses_symlink(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.setenv("COTF_HOST_TAG", "testbox")
    log_dir = tmp_path / "logs"
    log_dir.mkdir()
    target = tmp_path / "target.log"
    target.write_text("keep\n")
    logs.log_file("slack").symlink_to(target)

    handler = logs.DailyRoleFileHandler("slack")
    try:
        record = logging.LogRecord("t", logging.INFO, __file__, 1, "hello", (), None)
        handler.emit(record)  # logging reports the error; target untouched
    finally:
        handler.close()
    assert target.read_text() == "keep\n"


def test_k11_disable_core_dumps() -> None:
    resource = pytest.importorskip("resource")
    # No restore: an unprivileged process cannot raise a hard limit again, so
    # putting `before` back raised ValueError whenever this test ran first. The
    # daemon main() tests already leave the suite at (0, 0) the same way.
    logs.disable_core_dumps()
    assert resource.getrlimit(resource.RLIMIT_CORE) == (0, 0)


def test_k4_heartbeat_and_event_modes_and_masking(tmp_path) -> None:
    writer = heartbeat.HeartbeatWriter("slack", state_dir=tmp_path / "state")
    writer.claim()
    try:
        writer.write_once()
    finally:
        writer.release()
    assert _mode(writer.path) == 0o600
    assert _mode(writer.path.parent) == 0o700
    payload = json.loads(writer.path.read_text())
    assert payload["process_start_time"] is not None
    assert payload["process_executable"]
    assert heartbeat.live_pid("slack", state_dir=tmp_path / "state") == os.getpid()

    # A recorded identity that no longer matches is not alive.
    payload["process_start_time"] = 1.0
    writer.path.write_text(json.dumps(payload))
    assert heartbeat.live_pid("slack", state_dir=tmp_path / "state") is None

    log = EventLog(tmp_path / "state" / "events.jsonl")
    log.append(
        "worker_failed",
        source="slack",
        identifier="x",
        error=f"bad key sk-{FAKE}",
    )
    assert FAKE not in log.path.read_text()
    assert _mode(log.path) == 0o600
    assert FAKE not in json.dumps(log.tail(1))


def test_k9_heartbeat_lock_refuses_symlink(tmp_path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    target = tmp_path / "target"
    target.write_text("")
    (state / "slack.instance.lock").symlink_to(target)
    writer = heartbeat.HeartbeatWriter("slack", state_dir=state)
    with pytest.raises(OSError):
        writer.claim()


def test_k4_redact_argv_and_preview_mask() -> None:
    assert logs.redact_argv(["gh", "--password", "hunter2secret"])[-1] == "***"
    assert FAKE not in logs.redact_argv(["curl", f"sk-{FAKE}"])[-1]


# --- K9: TUI surfaces ------------------------------------------------------------


def test_k9_tui_logs_refuse_symlink(tmp_path, monkeypatch) -> None:
    from claude_on_the_fly.tui.screens import logs as logs_screen

    directory = tmp_path / "logs"
    directory.mkdir()
    (directory / "slack-host-2026-07-30.log").write_text("real\n")
    target = tmp_path / "secret.txt"
    target.write_text("secret\n")
    (directory / "evil-host-2026-07-30.log").symlink_to(target)
    monkeypatch.setattr(logs_screen, "LOG_DIR", directory)
    assert [p.name for p in logs_screen._available_logs()] == [
        "slack-host-2026-07-30.log"
    ]


def test_k9_env_editor_seed_is_private_and_diff_repr_hides_values(tmp_path) -> None:
    from claude_on_the_fly.tui import env_editor

    path = tmp_path / ".env"
    created = env_editor.open_in_editor(
        path, seed="TOKEN=x\n", runner=lambda *_a, **_k: None
    )
    assert created
    assert _mode(path) == 0o600

    diff = env_editor.diff_env({}, {"TOKEN": "hunter2secret"})
    assert "hunter2secret" not in repr(diff)

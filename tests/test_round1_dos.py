"""Round-1 DoS total-size bounds: D01, D04, D07, D09, D12, D13, D14.

Each test pins one ceiling that previously did not exist: an unset turn
limit meant unlimited, `.sent` archives and `failed/` grew forever, one
log file / reply / journal had no total bound, and a fingerprint that
changed every poll renewed a key past its parking cap.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

import pytest

from claude_on_the_fly import agent, heartbeat, limits, logs, settings, turns
from claude_on_the_fly.agent import Response
from claude_on_the_fly.heartbeat import HeartbeatWriter
from claude_on_the_fly.jobs.agent_runner import (
    prune_keyed_workspaces,
    sweep_outbox_archives,
    sweep_run_workspaces,
)
from claude_on_the_fly.jobs.file_queue import FileInboxQueue
from claude_on_the_fly.jobs.key_state import KeyStateStore, fingerprint
from claude_on_the_fly.limits import CrossProcessLimiter, resolve_turn_limit
from claude_on_the_fly.slack import _reply_messages
from claude_on_the_fly.slack_mrkdwn import MAX_REPLY_MESSAGES, truncate_reply
from claude_on_the_fly.telegram import TelegramFrontend
from claude_on_the_fly.turns import PendingTurn, TurnJournal


def _age(path: Path, *, days: float) -> None:
    stamp = time.time() - days * 86400
    os.utime(path, (stamp, stamp))


# --- D01: unset turn limit is capped, not unlimited --------------------------


def test_d01_resolve_turn_limit_defaults_to_four() -> None:
    assert resolve_turn_limit(None) == 4
    assert resolve_turn_limit("") == 4
    assert resolve_turn_limit("  ") == 4
    assert resolve_turn_limit("7") == 7
    assert resolve_turn_limit(2) == 2
    for bad in ("0", "-1", "many", 0):
        with pytest.raises(ValueError):
            resolve_turn_limit(bad)  # type: ignore[arg-type]


def test_d01_limiter_default_limit_is_four(tmp_path: Path) -> None:
    limiter = CrossProcessLimiter(state_dir=tmp_path)
    assert limiter.limit == limits.DEFAULT_MAX_CONCURRENT_TURNS == 4


def test_d01_bundled_config_seed_sets_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bundled seed merges under the operator file, so an install that
    never set the key is capped after upgrade (the migration path)."""
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)  # no operator config
    monkeypatch.delenv("COTF_MAX_CONCURRENT_TURNS", raising=False)
    assert settings.get("COTF_MAX_CONCURRENT_TURNS") == "4"
    assert agent._turn_limit() == 4


# --- D04: outbox .sent archive TTL + total cap --------------------------------


def _sent_file(
    data_dir: Path, workspace: str, stamp: str, name: str, body: bytes
) -> Path:
    path = (
        data_dir
        / "workspaces"
        / "slack"
        / workspace
        / "outbox"
        / ".sent"
        / stamp
        / name
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    return path


def test_d04_outbox_archive_ttl_and_total_cap(tmp_path: Path) -> None:
    old = _sent_file(tmp_path, "ws1", "20260101-000000", "old.bin", b"x" * 10)
    _age(old, days=31)
    big1 = _sent_file(tmp_path, "ws1", "20261201-000000", "a.bin", b"a" * 100)
    big2 = _sent_file(tmp_path, "ws2", "20261202-000000", "b.bin", b"b" * 100)
    _age(big1, days=2)
    _age(big2, days=1)
    # A symlink inside .sent is never followed or deleted through.
    target = tmp_path / "outside.bin"
    target.write_bytes(b"keep")
    link = big2.parent / "link.bin"
    link.symlink_to(target)

    removed = sweep_outbox_archives(tmp_path, keep_days=30, max_total_bytes=150)

    assert old in removed and not old.exists()  # TTL
    assert big1 in removed and not big1.exists()  # oldest over total cap
    assert big2.exists()  # newest survives within the cap
    assert target.exists() and link.is_symlink()
    assert not old.parent.exists()  # emptied stamp dir reclaimed


def test_d04_sweep_runs_from_existing_startup_entry(tmp_path: Path) -> None:
    old = _sent_file(tmp_path, "ws1", "20260101-000000", "old.bin", b"x")
    _age(old, days=90)
    # days<=0 disables the one-shot age sweep, not the total bounds.
    assert sweep_run_workspaces(tmp_path, days=0) == []
    assert not old.exists()


# --- D07: log rotation, total cap, coalescing, argv cap -----------------------


@pytest.fixture
def log_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.setenv("COTF_HOST_TAG", "testbox")
    monkeypatch.setattr(settings, "_LEGACY_WARNED", set())
    root = tmp_path / "logs"
    root.mkdir(parents=True)
    return root


def _record(message: str) -> logging.LogRecord:
    return logging.LogRecord("t", logging.INFO, __file__, 1, message, (), None)


def test_d07_size_rotation_opens_next_segment(log_root: Path) -> None:
    handler = logs.DailyRoleFileHandler("slack", max_file_bytes=200)
    handler.setFormatter(logging.Formatter("%(message)s"))
    for i in range(30):
        handler.emit(_record(f"line {i} " + "x" * 40))
    handler.close()

    segment0 = log_root / logs.log_name("slack")
    segment1 = log_root / logs.log_name("slack", segment=1)
    assert segment0.is_file() and segment1.is_file()
    assert logs.parse_log_name(segment1) == ("slack", "testbox", segment1.stem[-12:-2])
    assert logs.log_segment(segment1) == 1
    # A reader tailing the role lands on the live (highest) segment.
    assert logs.find_log("slack", directory=log_root) == max(
        log_root.glob("slack-*.log"), key=logs.log_segment
    )


def test_d07_prune_enforces_total_cap_even_with_age_disabled(
    log_root: Path,
) -> None:
    old = log_root / "slack-testbox-2026-01-01.log"
    old.write_bytes(b"x" * 1000)
    mid = log_root / "slack-testbox-2026-01-02.log"
    mid.write_bytes(b"x" * 1000)
    newest = log_root / "slack-testbox-2026-01-03.log"
    newest.write_bytes(b"x" * 1000)

    removed = logs.prune(days=0, directory=log_root, max_total_bytes=1500)

    assert old in removed and mid in removed
    assert newest.exists()  # live segment spared even though it alone fits


def test_d07_repeated_records_coalesce(log_root: Path) -> None:
    handler = logs.DailyRoleFileHandler("slack")
    handler.setFormatter(logging.Formatter("%(message)s"))
    for _ in range(250):
        handler.emit(_record("same failure"))
    handler.emit(_record("something else"))
    handler.close()

    lines = (log_root / logs.log_name("slack")).read_text().splitlines()
    # First + every-100th counted repeats (100, 200) + the distinct line.
    assert len(lines) == 4
    assert "repeated 100" in lines[1]
    assert "repeated 200" in lines[2]
    assert lines[3] == "something else"


def test_d07_single_huge_record_is_truncated(log_root: Path) -> None:
    handler = logs.DailyRoleFileHandler("slack")
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.emit(_record("y" * (logs.MAX_LOG_RECORD_CHARS + 5000)))
    handler.close()

    text = (log_root / logs.log_name("slack")).read_text()
    assert "truncated 5000 chars" in text
    assert len(text) < logs.MAX_LOG_RECORD_CHARS + 200


def test_d07_redact_argv_token_count_cap() -> None:
    argv = [f"tok{i}" for i in range(500)]
    out = logs.redact_argv(argv)
    assert len(out) == logs.REDACT_ARGV_MAX_TOKENS + 1
    assert out[-1] == f"<+{500 - logs.REDACT_ARGV_MAX_TOKENS} more tokens>"
    assert logs.redact_argv(["a", "b"]) == ["a", "b"]


# --- D09: reply total caps -----------------------------------------------------


def test_d09_slack_reply_capped_at_50_messages() -> None:
    body = "word " * 200_000  # ~1M chars
    messages = _reply_messages(body, Response(body=body))
    assert len(messages) <= MAX_REPLY_MESSAGES
    joined = "\n".join(blocks[0]["text"] for _text, blocks in messages)
    assert "reply truncated" in joined


def test_d09_slack_normal_long_reply_untouched() -> None:
    body = "hello world\n\n" * 100
    messages = _reply_messages(body, Response(body=body))
    joined = "".join(blocks[0]["text"] for _text, blocks in messages)
    assert "truncated" not in joined
    assert "hello world" in joined


async def test_d09_telegram_reply_capped_at_50_messages() -> None:
    frontend = TelegramFrontend("token", 123)
    sent: list[str] = []

    async def fake_send(chat_id: int, text: str, reply_markup: object = None) -> int:
        sent.append(text)
        return len(sent)

    frontend._send_msg = fake_send  # type: ignore[method-assign]
    await frontend._send_chunked(1, "x" * 1_000_000)
    assert len(sent) <= MAX_REPLY_MESSAGES
    assert "reply truncated" in sent[-1]


def test_d09_truncate_reply_notice_inside_cap() -> None:
    out = truncate_reply("z" * 10_000, 1000)
    assert len(out) <= 1000
    assert "reply truncated" in out
    assert truncate_reply("short", 1000) == "short"


# --- D12: jobs key-state / failed / keyed workspace / fingerprint ------------


def test_d12_fingerprint_churn_cannot_renew_past_total_cap(
    tmp_path: Path,
) -> None:
    store = KeyStateStore(tmp_path)
    now = 1_000_000.0
    for i in range(50):
        # A volatile field changes every poll: per-fingerprint parking
        # never triggers, so only the total window cap can stop this.
        print_ = fingerprint({"key": "ACE-1", "views": i})
        assert store.should_skip("jira/ACE-1", print_, now=now + i) is None
        store.record_fire("jira/ACE-1", print_, now=now + i)

    moved = fingerprint({"key": "ACE-1", "views": 999})
    reason = store.should_skip("jira/ACE-1", moved, now=now + 100)
    assert reason is not None and "total fire" in reason
    # After the window rolls over the key resumes.
    later = now + 24 * 3600 + 1
    assert store.should_skip("jira/ACE-1", moved, now=later) is None
    state = store.record_fire("jira/ACE-1", moved, now=later)
    assert state.total_fires == 1


def test_d12_key_state_prune_age_and_count(tmp_path: Path) -> None:
    store = KeyStateStore(tmp_path)
    for i in range(5):
        store.record_fire(f"jira/ACE-{i}", fingerprint({"n": i}))
    files = sorted(store.dir.glob("*.json"))
    _age(files[0], days=100)
    removed = store.prune(max_age_s=90 * 86400, max_files=2)
    assert len(removed) == 3  # 1 aged + 2 over the count cap
    assert len(list(store.dir.glob("*.json"))) == 2


def test_d12_failed_dir_ttl_and_count_cap(tmp_path: Path) -> None:
    queue = FileInboxQueue(tmp_path / "jobs")
    queue._ensure_tree()
    for i in range(6):
        path = queue._failed / f"job-{i}.json"
        path.write_text("{}", encoding="utf-8")
        _age(path, days=40 if i == 0 else 1)
    FileInboxQueue._prune_dir(queue._failed, 30 * 86400, 3)
    remaining = sorted(p.name for p in queue._failed.glob("*.json"))
    assert remaining == ["job-3.json", "job-4.json", "job-5.json"]


def test_d12_prune_archive_covers_failed(tmp_path: Path) -> None:
    queue = FileInboxQueue(tmp_path / "jobs")
    queue._ensure_tree()
    stale = queue._failed / "poison.json"
    stale.write_text("{}", encoding="utf-8")
    _age(stale, days=31)
    queue._prune_archive()
    assert not stale.exists()


def test_d12_keyed_workspace_count_cap(tmp_path: Path) -> None:
    platform = tmp_path / "workspaces" / "cron"
    for i in range(5):
        workspace = platform / f"key-{i}"
        workspace.mkdir(parents=True)
        (workspace / "notes.md").write_text("x", encoding="utf-8")
        _age(workspace, days=10 - i)
    runs = platform / "__runs" / "one-shot"
    runs.mkdir(parents=True)

    removed = prune_keyed_workspaces(tmp_path, max_per_platform=3)

    assert [p.name for p in removed] == ["key-0", "key-1"]  # least recent
    assert (platform / "key-4").exists()
    assert runs.exists()  # __runs is the age sweep's, not this cap's


# --- D13: turns journal bound + heartbeat provider timeout --------------------


def test_d13_journal_entry_cap_keeps_newest(tmp_path: Path) -> None:
    journal = TurnJournal(tmp_path / "slack.turns.json")
    entries = [
        PendingTurn(
            chat_id=1,
            text=f"turn {i}",
            turn_id=f"{i:06d}-x",
            recorded_at=1000.0,
        )
        for i in range(turns.MAX_JOURNAL_ENTRIES + 50)
    ]
    assert journal._write(entries)
    pending = journal.pending()
    assert len(pending) == turns.MAX_JOURNAL_ENTRIES
    assert pending[-1].text == f"turn {turns.MAX_JOURNAL_ENTRIES + 49}"


def test_d13_journal_byte_cap_and_oversize_read_refused(tmp_path: Path) -> None:
    journal = TurnJournal(tmp_path / "slack.turns.json")
    big = PendingTurn(
        chat_id=1,
        text="x" * (turns.MAX_JOURNAL_BYTES + 1),
        turn_id="000001-x",
        recorded_at=1000.0,
    )
    assert journal._write([big]) is False  # refused, not truncated
    assert not journal.path.exists()

    journal.path.parent.mkdir(parents=True, exist_ok=True)
    journal.path.write_bytes(b" " * (turns.MAX_JOURNAL_READ_BYTES + 1))
    assert journal.pending() == []  # refused whole, left for inspection
    assert journal.path.exists()


def test_d13_heartbeat_slow_extra_provider_does_not_block(
    tmp_path: Path,
) -> None:
    release = threading.Event()

    def slow() -> dict:
        release.wait(timeout=10)
        return {"late": True}

    writer = HeartbeatWriter(
        "telegram", state_dir=tmp_path, extra_provider=slow, extra_timeout_s=0.2
    )
    started = time.monotonic()
    writer.write_once()
    elapsed = time.monotonic() - started
    assert elapsed < 2.0  # bounded by the timeout, not the provider
    payload = json.loads((tmp_path / "telegram.json").read_text())
    assert payload["extra"] == {}  # heartbeat still lands

    # While that call is outstanding, no second call is queued.
    started = time.monotonic()
    writer.write_once()
    assert time.monotonic() - started < 1.0
    release.set()


def test_d13_heartbeat_extra_provider_still_embedded(tmp_path: Path) -> None:
    writer = HeartbeatWriter(
        "cron", state_dir=tmp_path, extra_provider=lambda: {"queue_depth": 3}
    )
    writer.write_once()
    payload = json.loads((tmp_path / "cron.json").read_text())
    assert payload["extra"] == {"queue_depth": 3}
    assert heartbeat.EXTRA_PROVIDER_TIMEOUT_S > 0


# --- D14: TUI log panes render markup literally --------------------------------


def test_d14_log_panes_declare_markup_false() -> None:
    import inspect

    from claude_on_the_fly.tui.screens import dashboard
    from claude_on_the_fly.tui.screens import logs as logs_screen

    dashboard_src = inspect.getsource(dashboard)
    log_pane = dashboard_src.split('id="log-pane"', 1)[1].split("max_lines", 1)[0]
    assert "markup=False" in log_pane
    assert "markup=False" in inspect.getsource(logs_screen)

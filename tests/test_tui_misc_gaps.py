"""TUI editor helpers and screens: the refusal and failure branches."""

# ruff: noqa: F401, F811  (fixtures imported from sibling test modules)
from __future__ import annotations

import errno
import os
import time

import pytest
from textual.widgets import RichLog

from claude_on_the_fly import settings
from claude_on_the_fly.tui import env_editor
from claude_on_the_fly.tui.screens import logs as logs_screen
from claude_on_the_fly.tui.screens.logs import LogsScreen

from .test_tui_dashboard import (
    _capture,
    _Host,
    _open,
    dash,
    isolated,
    no_suspend,
)
from .test_tui_logs_screen import _Host as LogsHost
from .test_tui_logs_screen import log_dir

# --- $EDITOR resolution ---------------------------------------------------------------


def test_an_editor_command_with_an_unbalanced_quote_falls_back_to_vi(monkeypatch):
    monkeypatch.setenv("EDITOR", 'code --wait "unterminated')
    assert env_editor._resolve_editor() == ["vi"]


def test_an_editor_command_is_split_on_whitespace(monkeypatch):
    monkeypatch.setenv("EDITOR", "code --wait")
    assert env_editor._resolve_editor() == ["code", "--wait"]


# --- seeding a file for the editor -----------------------------------------------------


def _planted_race(monkeypatch):
    """Make the exclusive create lose to a file planted after the lexists check."""
    real_open = os.open

    def planted(path, flags, *args, **kwargs):
        if flags & os.O_EXCL:
            raise FileExistsError(errno.EEXIST, "planted")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(env_editor.os, "open", planted)


def test_open_in_editor_does_not_follow_a_file_planted_during_the_seed(
    tmp_path, monkeypatch
):
    _planted_race(monkeypatch)
    target = tmp_path / "cron.yaml"
    ran: list[list[str]] = []
    created = env_editor.open_in_editor(
        target, seed="entries: []\n", runner=lambda cmd, check: ran.append(cmd)
    )
    assert created is False
    assert not target.exists()
    assert ran and ran[0][-1] == str(target)


def test_edit_and_diff_survives_a_parent_it_cannot_chmod(tmp_path, monkeypatch):
    def refuse(path, mode):
        raise PermissionError(errno.EPERM, "no")

    monkeypatch.setattr(env_editor.os, "chmod", refuse)
    env_file = tmp_path / "fresh-dir" / ".env"
    diff = env_editor.edit_and_diff(env_file, runner=lambda cmd, check: None)
    assert env_file.exists()
    assert diff.is_empty()


def test_edit_and_diff_keeps_the_diff_when_it_cannot_tighten_the_file(
    tmp_path, monkeypatch
):
    env_file = tmp_path / ".env"
    env_file.write_text("A=1\n")
    real_open = os.open

    def refuse_readonly(path, flags, *args, **kwargs):
        if not flags & (os.O_WRONLY | os.O_RDWR):
            raise PermissionError(errno.EACCES, "no")
        return real_open(path, flags, *args, **kwargs)

    def editor(cmd, check):
        env_file.write_text("A=2\n")

    # dotenv reads through the builtin open, so only the chmod probe is refused.
    monkeypatch.setattr(env_editor.os, "open", refuse_readonly)
    diff = env_editor.edit_and_diff(env_file, runner=editor)
    assert diff.changed == {"A": ("1", "2")}


# --- the logs screen -------------------------------------------------------------------


async def test_a_log_swapped_for_a_symlink_is_not_rendered(log_dir, tmp_path):
    path = log_dir / "slack-host-2026-07-30.log"
    path.write_text("line\n")
    app = LogsHost()
    async with app.run_test() as pilot:
        screen = LogsScreen()
        await app.push_screen(screen)
        await pilot.pause()
        secret = tmp_path / "secret.txt"
        secret.write_text("credential-looking text\n")
        path.unlink()
        path.symlink_to(secret)
        screen.action_refresh_now()
        await pilot.pause()
        content = app.screen.query_one("#logs-content", RichLog)
        rendered = "\n".join(
            seg.text for line in content.lines for seg in line._segments
        )
    assert "refusing to read a symlinked log file" in rendered
    assert "credential-looking text" not in rendered
    assert screen._rendered_mtime is None


async def test_a_log_swapped_for_a_symlink_is_not_tailed(
    log_dir, tmp_path, monkeypatch
):
    path = log_dir / "slack-host-2026-07-30.log"
    path.write_text("line\n")
    app = LogsHost()
    async with app.run_test() as pilot:
        screen = LogsScreen()
        await app.push_screen(screen)
        await pilot.pause()
        secret = tmp_path / "secret.txt"
        secret.write_text("credential-looking text\n")
        path.unlink()
        path.symlink_to(secret)
        time.sleep(0.01)
        renders: list[int] = []
        monkeypatch.setattr(screen, "_render_selected_full", lambda: renders.append(1))
        screen._tail_selected_if_changed()
    assert renders == []


# --- the dashboard's config editor --------------------------------------------------------


async def test_a_config_that_cannot_be_seeded_is_reported_and_not_opened(
    isolated,
    monkeypatch,
    no_suspend,
):
    opened: list[object] = []

    def refuse():
        raise OSError("read-only file system")

    monkeypatch.setattr(settings, "seed_operator_settings", refuse)
    monkeypatch.setattr(
        dash.env_editor, "open_in_editor", lambda *a, **k: opened.append(a)
    )
    app = _Host()
    async with app.run_test() as pilot:
        screen = await _open(app, pilot)
        notices = _capture(screen)
        screen._edit_sandbox_config()
        await pilot.pause()
    assert opened == []
    assert len(notices) == 1
    message, severity = notices[0]
    assert severity == "error"
    assert message == "could not seed config.yaml: read-only file system"

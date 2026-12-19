"""Daemon supervision: identity checks before a signal, private files, spawn failures."""

# ruff: noqa: F401, F811  (fixtures imported from sibling test modules)
from __future__ import annotations

import json
import logging
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from claude_on_the_fly.tui import supervisor

from .test_supervisor import isolated_state

# --- private files ----------------------------------------------------------------


def test_atomic_write_releases_the_descriptor_when_fchmod_fails(
    isolated_state,
    monkeypatch,
):
    closed: list[int] = []
    real_close = os.close

    def refuse(fd, mode):
        raise OSError("fchmod refused")

    def tracking_close(fd):
        closed.append(fd)
        real_close(fd)

    monkeypatch.setattr(supervisor.os, "fchmod", refuse)
    monkeypatch.setattr(supervisor.os, "close", tracking_close)
    target = supervisor.STATE_DIR / "telegram.pid"
    with pytest.raises(OSError, match="fchmod refused"):
        supervisor._write_private_atomic(target, "123")
    assert len(closed) == 1
    assert not target.exists()  # nothing was published


@pytest.mark.parametrize("pid", [0, -5, True, "12", None])
def test_write_pid_refuses_a_value_that_is_not_a_pid(isolated_state, pid):
    with pytest.raises(ValueError, match="pid must be a positive int"):
        supervisor._write_pid("telegram", pid)
    assert not (supervisor.STATE_DIR / "telegram.pid").exists()


@pytest.mark.parametrize("pid", [0, -1, True])
def test_a_value_that_is_not_a_pid_counts_as_exited(pid):
    assert supervisor._has_exited(pid) is True


def test_tail_file_refuses_a_symlinked_capture(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("do not show\n")
    link = tmp_path / "capture.stdout"
    link.symlink_to(secret)
    assert supervisor._tail_file(link) == ""


# --- reading a live process's argv --------------------------------------------------


def test_argv_of_an_invalid_pid_is_unknown():
    assert supervisor._process_argv(0) is None


def test_linux_argv_keeps_the_nul_boundaries(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(
        supervisor.Path,
        "read_bytes",
        lambda self: b"python\0-m\0claude_on_the_fly.slack\0",
    )
    assert supervisor._process_argv(4242) == [
        "python",
        "-m",
        "claude_on_the_fly.slack",
    ]


def test_linux_argv_is_unknown_when_proc_is_unreadable(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")

    def gone(self):
        raise FileNotFoundError("no such process")

    monkeypatch.setattr(supervisor.Path, "read_bytes", gone)
    assert supervisor._process_argv(4242) is None


def test_linux_argv_is_unknown_when_the_cmdline_is_empty(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(supervisor.Path, "read_bytes", lambda self: b"\0\0")
    assert supervisor._process_argv(4242) is None


def test_argv_is_unknown_when_the_ps_command_line_does_not_split(monkeypatch):
    from claude_on_the_fly import brokerd

    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.setattr(
        brokerd,
        "pid_identity",
        lambda pid: SimpleNamespace(cmdline='python -m "unterminated'),
    )
    assert supervisor._process_argv(4242) is None


# --- the structural daemon check ------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "executable", "expected"),
    [
        ([], "/usr/bin/python3", False),
        (["python3", "-m", "claude_on_the_fly.slack"], "/usr/bin/python3", True),
        # The executable is not a Python interpreter: argv0 was spoofed.
        (["python3", "-m", "claude_on_the_fly.slack"], "/bin/sh", False),
        # An interpreter flag that takes its own argument is skipped whole.
        (
            ["python3", "-W", "ignore", "-m", "claude_on_the_fly.slack"],
            "/usr/bin/python3",
            True,
        ),
        # Boolean flag clusters are fine; one holding c or m is refused.
        (["python3", "-uB", "-m", "claude_on_the_fly.slack"], "/usr/bin/python3", True),
        (["python3", "-uc", "print(1)"], "/usr/bin/python3", False),
        (["python3", "-um", "claude_on_the_fly.slack"], "/usr/bin/python3", False),
        # Flags and nothing after them: there is no script to judge.
        (["python3", "-u"], "/usr/bin/python3", False),
        (["python3", "-W"], "/usr/bin/python3", False),
    ],
)
def test_argv_is_daemon_shapes(argv, executable, expected):
    assert supervisor._argv_is_daemon(argv, executable) is expected


# --- identity before signalling -------------------------------------------------------


def test_recorded_identity_comes_from_the_heartbeat_naming_the_pid(
    isolated_state,
    monkeypatch,
):
    heartbeat = {
        "pid": 4242,
        "process_start_time": 1700000000.5,
        "process_executable": "/usr/bin/python3",
    }
    (supervisor.STATE_DIR / "slack.json").write_text(json.dumps(heartbeat))
    seen: list[tuple] = []

    def record(pid, start, executable):
        seen.append((pid, start, executable))
        return False

    monkeypatch.setattr(supervisor, "identity_matches", record)
    assert supervisor._recorded_identity_matches(4242) is False
    assert seen == [(4242, 1700000000.5, "/usr/bin/python3")]


def test_a_pid_no_heartbeat_names_has_no_recorded_identity_to_contradict(
    isolated_state,
):
    assert supervisor._recorded_identity_matches(4242) is True


def test_pid_is_daemon_refuses_a_non_pid():
    assert supervisor._pid_is_daemon(0) is False


def test_pid_is_daemon_refuses_a_pid_whose_start_time_no_longer_matches(
    monkeypatch, caplog
):
    monkeypatch.setattr(
        supervisor, "process_identity", lambda pid: (pid, 1.0, "/usr/bin/python3")
    )
    monkeypatch.setattr(
        supervisor,
        "_process_argv",
        lambda pid: ["python3", "-m", "claude_on_the_fly.slack"],
    )
    monkeypatch.setattr(supervisor, "_recorded_identity_matches", lambda pid: False)
    with caplog.at_level(logging.WARNING, logger=supervisor.logger.name):
        assert supervisor._pid_is_daemon(4242) is False
    assert "reused pid?" in caplog.text


# --- spawn and stop -------------------------------------------------------------------


def test_spawn_closes_the_capture_when_it_cannot_tighten_its_mode(
    isolated_state,
    monkeypatch,
):
    popen = MagicMock()
    closed: list[int] = []
    capture_fds: list[int] = []
    real_close = os.close
    real_open = os.open

    def refuse(fd, mode):
        raise OSError("fchmod refused")

    def tracking_close(fd):
        closed.append(fd)
        real_close(fd)

    def tracking_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(path).endswith(".stdout"):
            capture_fds.append(fd)
        return fd

    monkeypatch.setattr(supervisor.os, "fchmod", refuse)
    monkeypatch.setattr(supervisor.os, "close", tracking_close)
    monkeypatch.setattr(supervisor.os, "open", tracking_open)
    with pytest.raises(OSError, match="fchmod refused"):
        supervisor.spawn(
            "telegram",
            env={"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_ALLOWED_USER_ID": "1"},
            popen_factory=popen,
            wait_for_heartbeat=False,
        )
    assert len(capture_fds) == 1
    assert capture_fds[0] in closed
    popen.assert_not_called()


def test_stop_refuses_a_pid_whose_identity_cannot_be_verified(
    isolated_state,
    monkeypatch,
):
    signals: list[int] = []
    monkeypatch.setattr(supervisor, "_resolve_pid", lambda frontend: 4321)
    monkeypatch.setattr(supervisor, "_has_exited", lambda pid: False)
    monkeypatch.setattr(supervisor, "_pid_is_daemon", lambda pid: False)
    monkeypatch.setattr(supervisor.os, "kill", lambda pid, sig: signals.append(sig))
    monkeypatch.setattr(supervisor.os, "killpg", lambda pid, sig: signals.append(sig))
    with pytest.raises(RuntimeError, match="refusing to stop telegram pid=4321"):
        supervisor.stop("telegram")
    assert signals == []

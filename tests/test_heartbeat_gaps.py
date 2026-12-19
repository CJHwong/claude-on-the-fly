"""Coverage for the process-identity and claim paths of the heartbeat."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_on_the_fly import heartbeat
from claude_on_the_fly.heartbeat import HeartbeatWriter


@pytest.fixture
def fake_proc(tmp_path, monkeypatch):
    """Pretend to be Linux, with `/proc` redirected into `tmp_path/proc`."""
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    real_path = Path

    def redirected(*parts):
        path = real_path(*parts)
        text = str(path)
        if text == "/proc" or text.startswith("/proc/"):
            return real_path(str(proc_root) + text[len("/proc") :])
        return path

    monkeypatch.setattr(heartbeat, "Path", redirected)
    monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(heartbeat.os, "sysconf", lambda _name: 100)
    return proc_root


def _write_proc(
    proc_root: Path,
    pid: int,
    *,
    state: str = "S",
    ticks: str = "500",
    cmdline: bytes = b"python\0daemon\0",
    btime: str | None = "1000",
) -> None:
    pid_dir = proc_root / str(pid)
    pid_dir.mkdir(exist_ok=True)
    fields = [state] + ["0"] * 18 + [ticks]
    (pid_dir / "stat").write_text(f"{pid} (py thon) " + " ".join(fields))
    (pid_dir / "cmdline").write_bytes(cmdline)
    stat = "cpu 1 2 3\n" + (f"btime {btime}\n" if btime is not None else "")
    (proc_root / "stat").write_text(stat)


class TestProcessStartTimeLinux:
    def test_start_is_boot_time_plus_ticks_over_clock_rate(self, fake_proc):
        _write_proc(fake_proc, 4242, ticks="500", btime="1000")
        assert heartbeat.process_start_time(4242) == 1005.0

    @pytest.mark.parametrize("bad", [0, -3, True, "7", None])
    def test_an_invalid_pid_has_no_start_time(self, bad):
        assert heartbeat.process_start_time(bad) is None

    def test_a_missing_proc_entry_is_unknowable(self, fake_proc):
        assert heartbeat.process_start_time(777) is None

    def test_a_zombie_is_not_a_live_daemon(self, fake_proc):
        _write_proc(fake_proc, 4242, state="Z")
        assert heartbeat.process_start_time(4242) is None

    def test_an_empty_cmdline_is_a_kernel_thread_or_zombie(self, fake_proc):
        _write_proc(fake_proc, 4242, cmdline=b"\0\0")
        assert heartbeat.process_start_time(4242) is None

    def test_a_stat_with_nothing_after_the_name_is_unknowable(self, fake_proc):
        _write_proc(fake_proc, 4242)
        (fake_proc / "4242" / "stat").write_text("4242 (py) ")
        assert heartbeat.process_start_time(4242) is None

    def test_a_truncated_stat_is_unknowable(self, fake_proc):
        _write_proc(fake_proc, 4242)
        (fake_proc / "4242" / "stat").write_text("4242 (py) S 1 2")
        assert heartbeat.process_start_time(4242) is None

    def test_a_non_numeric_start_tick_is_unknowable(self, fake_proc):
        _write_proc(fake_proc, 4242, ticks="soon")
        assert heartbeat.process_start_time(4242) is None

    def test_no_boot_time_means_no_start_time(self, fake_proc):
        _write_proc(fake_proc, 4242, btime=None)
        assert heartbeat.process_start_time(4242) is None

    def test_an_unreadable_proc_stat_is_unknowable(self, fake_proc):
        _write_proc(fake_proc, 4242)
        (fake_proc / "stat").unlink()
        assert heartbeat.process_start_time(4242) is None


class TestProcessStartTimePs:
    def test_a_missing_ps_binary_is_unknowable(self, monkeypatch):
        def explode(*_args, **_kwargs):
            raise OSError("no ps")

        monkeypatch.setattr(heartbeat.subprocess, "run", explode)
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))
        assert heartbeat.process_start_time(4242) is None

    def test_a_ps_timeout_is_unknowable(self, monkeypatch):
        def hang(*args, **_kwargs):
            raise subprocess.TimeoutExpired(args[0], 5)

        monkeypatch.setattr(heartbeat.subprocess, "run", hang)
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))
        assert heartbeat.process_start_time(4242) is None

    def test_a_state_with_no_start_column_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(
            heartbeat.subprocess,
            "run",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="S\n"),
        )
        assert heartbeat.process_start_time(4242) is None

    def test_an_unparseable_start_column_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(
            heartbeat.subprocess,
            "run",
            lambda *_a, **_k: SimpleNamespace(returncode=0, stdout="S yesterday-ish\n"),
        )
        assert heartbeat.process_start_time(4242) is None

    def test_a_zombie_state_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))
        monkeypatch.setattr(
            heartbeat.subprocess,
            "run",
            lambda *_a, **_k: SimpleNamespace(
                returncode=0, stdout="Z Mon Jan  5 10:00:00 2026\n"
            ),
        )
        assert heartbeat.process_start_time(4242) is None


class TestProcessExecutable:
    @pytest.mark.parametrize("bad", [0, -1, True, None])
    def test_an_invalid_pid_has_no_executable(self, bad):
        assert heartbeat.process_executable(bad) is None

    def test_linux_reads_the_exe_link(self, fake_proc, monkeypatch):
        monkeypatch.setattr(
            heartbeat.os,
            "readlink",
            lambda path: "/usr/bin/python3" if str(path) == "/proc/4242/exe" else "",
        )
        assert heartbeat.process_executable(4242) == "/usr/bin/python3"

    def test_linux_without_the_link_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="linux"))

        def gone(_path):
            raise FileNotFoundError

        monkeypatch.setattr(heartbeat.os, "readlink", gone)
        assert heartbeat.process_executable(4242) is None

    def test_a_missing_ps_binary_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))

        def explode(*_args, **_kwargs):
            raise OSError("no ps")

        monkeypatch.setattr(heartbeat.subprocess, "run", explode)
        assert heartbeat.process_executable(4242) is None

    def test_a_ps_timeout_is_unknowable(self, monkeypatch):
        monkeypatch.setattr(heartbeat, "sys", SimpleNamespace(platform="darwin"))

        def hang(*args, **_kwargs):
            raise subprocess.TimeoutExpired(args[0], 5)

        monkeypatch.setattr(heartbeat.subprocess, "run", hang)
        assert heartbeat.process_executable(4242) is None


class TestIdentityMatches:
    def _identity(self, monkeypatch, value):
        monkeypatch.setattr(heartbeat, "process_identity", lambda _pid: value)

    def test_a_dead_pid_never_matches(self, monkeypatch):
        self._identity(monkeypatch, None)
        assert heartbeat.identity_matches(4242, None, None) is False

    def test_a_legacy_record_with_no_halves_matches_on_liveness(self, monkeypatch):
        self._identity(monkeypatch, (4242, None, None))
        assert heartbeat.identity_matches(4242, None, None) is True

    def test_a_recorded_start_that_cannot_be_reread_is_a_mismatch(self, monkeypatch):
        self._identity(monkeypatch, (4242, None, "/usr/bin/python3"))
        assert heartbeat.identity_matches(4242, 1000.0, None) is False

    def test_a_recycled_pid_differs_in_start_time(self, monkeypatch):
        self._identity(monkeypatch, (4242, 2000.0, "/usr/bin/python3"))
        assert heartbeat.identity_matches(4242, 1000.0, None) is False

    def test_a_bool_is_not_a_recorded_start(self, monkeypatch):
        self._identity(monkeypatch, (4242, 2000.0, None))
        assert heartbeat.identity_matches(4242, True, None) is True

    def test_a_recorded_executable_that_cannot_be_reread_is_a_mismatch(
        self, monkeypatch
    ):
        self._identity(monkeypatch, (4242, 1000.0, None))
        assert heartbeat.identity_matches(4242, None, "/usr/bin/python3") is False

    def test_two_absolute_paths_compare_by_realpath(self, monkeypatch, tmp_path):
        real = tmp_path / "python3"
        real.write_text("")
        link = tmp_path / "python"
        link.symlink_to(real)
        self._identity(monkeypatch, (4242, None, str(real)))
        assert heartbeat.identity_matches(4242, None, str(link)) is True

    def test_two_different_absolute_paths_are_a_mismatch(self, monkeypatch, tmp_path):
        a = tmp_path / "a"
        b = tmp_path / "b"
        a.write_text("")
        b.write_text("")
        self._identity(monkeypatch, (4242, None, str(a)))
        assert heartbeat.identity_matches(4242, None, str(b)) is False

    def test_a_bare_ps_name_compares_by_basename(self, monkeypatch):
        self._identity(monkeypatch, (4242, None, "python3"))
        assert heartbeat.identity_matches(4242, None, "/usr/bin/python3") is True

    def test_a_bare_ps_name_with_a_different_basename_is_a_mismatch(self, monkeypatch):
        self._identity(monkeypatch, (4242, None, "node"))
        assert heartbeat.identity_matches(4242, None, "/usr/bin/python3") is False


class TestPidAndPathGuards:
    @pytest.mark.parametrize("bad", [0, -5, True, "1", None])
    def test_process_exists_refuses_an_invalid_pid(self, bad):
        assert heartbeat.process_exists(bad) is False

    @pytest.mark.parametrize("name", ["../etc", "", ".hidden", "a/b", 7])
    def test_live_pid_refuses_an_unsafe_frontend_name(self, tmp_path, name):
        assert heartbeat.live_pid(name, state_dir=tmp_path) is None

    def test_live_pid_does_not_follow_a_symlinked_heartbeat(self, tmp_path):
        target = tmp_path / "elsewhere.json"
        target.write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "last_heartbeat": heartbeat._utcnow_iso(),
                }
            )
        )
        (tmp_path / "slack.json").symlink_to(target)
        assert heartbeat.live_pid("slack", state_dir=tmp_path) is None

    @pytest.mark.parametrize("bad", [0, -1, True])
    def test_a_writer_refuses_an_invalid_pid(self, tmp_path, bad):
        with pytest.raises(ValueError, match="pid must be a positive int"):
            HeartbeatWriter("slack", state_dir=tmp_path, pid=bad)


class TestClaimFchmodFailure:
    def test_a_failed_chmod_closes_the_lock_fd_and_raises(self, tmp_path, monkeypatch):
        opened: list[int] = []
        closed: list[int] = []
        real_open, real_close = os.open, os.close

        def spy_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def spy_close(fd):
            closed.append(fd)
            real_close(fd)

        def deny(_fd, _mode):
            raise PermissionError("no chmod")

        monkeypatch.setattr(heartbeat.os, "open", spy_open)
        monkeypatch.setattr(heartbeat.os, "close", spy_close)
        monkeypatch.setattr(heartbeat.os, "fchmod", deny)
        writer = HeartbeatWriter("slack", state_dir=tmp_path)
        with pytest.raises(PermissionError):
            writer.claim()
        lock_fd = opened[-1]
        assert lock_fd in closed
        assert writer._lock_fd is None


class TestExtraProviderLateResult:
    def test_a_late_failure_is_logged_and_a_fresh_call_is_made(self, tmp_path, caplog):
        calls: list[int] = []

        def provider():
            calls.append(1)
            return {"fresh": True}

        writer = HeartbeatWriter("slack", state_dir=tmp_path, extra_provider=provider)
        done = threading.Event()
        done.set()
        writer._extra_pending = (done, {"error": RuntimeError("late boom")})
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.heartbeat"):
            result = writer._extra()
        assert "failed late: late boom" in caplog.text
        assert result == {"fresh": True}
        assert calls == [1]

    def test_a_late_value_is_kept_as_the_last_known_extra(self, tmp_path):
        release = threading.Event()

        def provider():
            release.wait(5)
            return {"never": "seen"}

        writer = HeartbeatWriter(
            "slack", state_dir=tmp_path, extra_provider=provider, extra_timeout_s=0.05
        )
        done = threading.Event()
        done.set()
        writer._extra_pending = (done, {"value": {"queue": 9}})
        try:
            # The fresh call hangs past the budget, so the harvested value
            # is what gets written.
            assert writer._extra() == {"queue": 9}
        finally:
            release.set()


class TestWriteOnceFchmodFailure:
    def test_a_failed_chmod_closes_the_staging_fd_and_logs(
        self, tmp_path, monkeypatch, caplog
    ):
        writer = HeartbeatWriter("slack", state_dir=tmp_path)
        opened: list[int] = []
        closed: list[int] = []
        real_open, real_close = os.open, os.close

        def spy_open(*args, **kwargs):
            fd = real_open(*args, **kwargs)
            opened.append(fd)
            return fd

        def spy_close(fd):
            closed.append(fd)
            real_close(fd)

        def deny(_fd, _mode):
            raise PermissionError("no chmod")

        monkeypatch.setattr(heartbeat.os, "open", spy_open)
        monkeypatch.setattr(heartbeat.os, "close", spy_close)
        monkeypatch.setattr(heartbeat.os, "fchmod", deny)
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.heartbeat"):
            writer.write_once()
        assert "heartbeat write failed for slack" in caplog.text
        assert opened[-1] in closed
        assert not writer.path.exists()


class TestRemoveOwnedGuards:
    def test_a_symlinked_heartbeat_is_left_alone(self, tmp_path):
        writer = HeartbeatWriter("slack", state_dir=tmp_path)
        victim = tmp_path / "victim.json"
        victim.write_text(json.dumps({"instance_id": writer._instance_id}))
        writer.path.symlink_to(victim)
        writer.remove_owned()
        assert victim.exists()
        assert writer.path.is_symlink()

    def test_a_non_object_payload_is_left_alone(self, tmp_path):
        writer = HeartbeatWriter("slack", state_dir=tmp_path)
        writer.path.write_text(json.dumps([writer._instance_id]))
        writer.remove_owned()
        assert writer.path.exists()

    def test_another_writers_heartbeat_is_left_alone(self, tmp_path):
        writer = HeartbeatWriter("slack", state_dir=tmp_path)
        writer.path.write_text(json.dumps({"instance_id": "someone-else"}))
        writer.remove_owned()
        assert writer.path.exists()

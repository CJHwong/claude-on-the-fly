"""parse_sandbox branches the Linux-only live tests leave uncovered here.

The jail itself is exercised only on Linux. These tests drive the rest with
mocks or with plain local processes (no jail needed to prove the caps, the
timeout kill, cancellation and the fail-closed refusals), and every one of
them asserts what the caller is told or what the host is left with.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import signal
import sys
import time
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from claude_on_the_fly import parse_sandbox
from claude_on_the_fly.parse_sandbox import (
    ParseSandboxResult,
    ParseSandboxUnavailable,
    build_bwrap_argv,
    run_parse_sandbox,
)


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    parse_sandbox._PROBE_CACHE.clear()
    yield
    parse_sandbox._PROBE_CACHE.clear()


def _result(**overrides) -> ParseSandboxResult:
    values = dict(
        returncode=0,
        stdout=b"",
        stderr=b"",
        timed_out=False,
        stdout_truncated=False,
        stderr_truncated=False,
        sandboxed=True,
    )
    values.update(overrides)
    return ParseSandboxResult(**values)


# --- result and argument validation ---


@pytest.mark.parametrize(
    "stdout, stderr, expected",
    [
        (False, False, False),
        (True, False, True),
        (False, True, True),
        (True, True, True),
    ],
)
def test_output_truncated_is_true_when_either_stream_was_cut(stdout, stderr, expected):
    result = _result(stdout_truncated=stdout, stderr_truncated=stderr)
    assert result.output_truncated is expected


def test_argv_entries_must_be_strings_without_nul():
    with pytest.raises(ValueError, match="without NUL"):
        parse_sandbox._validate_argv(["parser", "bad\0arg"])
    with pytest.raises(ValueError, match="without NUL"):
        parse_sandbox._validate_argv(["parser", 7])  # type: ignore[list-item]


@pytest.mark.parametrize(
    "env",
    [{"": "x"}, {"A=B": "x"}, {"A\0": "x"}, {"A": "x\0"}],
    ids=["empty-key", "equals-in-key", "nul-in-key", "nul-in-value"],
)
def test_environment_entries_that_could_smuggle_a_variable_are_refused(env):
    with pytest.raises(ValueError, match="invalid environment entry"):
        parse_sandbox._validate_env(env)


def test_sensitive_roots_still_name_the_home_when_the_data_dir_cannot_load(
    monkeypatch,
):
    # A broken import must narrow nothing: the home roots stay forbidden.
    monkeypatch.setitem(sys.modules, "claude_on_the_fly.agent", types.ModuleType("x"))
    roots = parse_sandbox._sensitive_roots()
    home = Path(os.path.realpath(Path.home()))
    assert home in roots
    assert home / ".ssh" in roots
    assert home / ".claude-on-the-fly" in roots


# --- runtime prefix discovery ---


def test_runtime_paths_resolve_a_bare_program_through_path(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "opt" / "venv"
    (root / "bin").mkdir(parents=True)
    tool = root / "bin" / "parser"
    tool.write_text("#!/bin/sh\n")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: str(tool))
    monkeypatch.setenv("HOME", str(tmp_path.resolve() / "home"))
    assert parse_sandbox._runtime_paths(["parser"]) == [root]


def test_runtime_paths_grant_nothing_for_a_program_not_on_path(monkeypatch):
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: None)
    assert parse_sandbox._runtime_paths(["no-such-parser"]) == []


def test_runtime_paths_follow_a_relative_symlink_chain(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    venv_bin = base / "venv" / "bin"
    real_bin = base / "interp" / "bin"
    venv_bin.mkdir(parents=True)
    real_bin.mkdir(parents=True)
    (real_bin / "python3").write_text("")
    (venv_bin / "python3").symlink_to(real_bin / "python3")
    (venv_bin / "python").symlink_to("python3")  # relative, so joined to its parent
    monkeypatch.setenv("HOME", str(base / "home"))
    assert parse_sandbox._runtime_paths([str(venv_bin / "python")]) == [
        base / "venv",
        base / "interp",
    ]


def test_runtime_paths_stop_on_a_symlink_loop(tmp_path, monkeypatch):
    base = tmp_path.resolve()
    bin_dir = base / "loop" / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "a").symlink_to("b")
    (bin_dir / "b").symlink_to("a")
    monkeypatch.setenv("HOME", str(base / "home"))
    assert parse_sandbox._runtime_paths([str(bin_dir / "a")]) == [base / "loop"]


def test_bwrap_argv_recreates_a_merged_usr_symlink(tmp_path, monkeypatch):
    link = tmp_path / "bin"
    link.symlink_to("usr/bin")
    monkeypatch.setattr(parse_sandbox, "_SYSTEM_LINKS", ((str(link), "usr/bin"),))
    argv = build_bwrap_argv(
        ["/usr/bin/true"], input_paths=[], output_dir=tmp_path / "out"
    )
    index = argv.index("--symlink")
    assert argv[index : index + 3] == ["--symlink", "usr/bin", str(link)]


# --- the bubblewrap probe ---


class FakeProbe:
    def __init__(
        self, returncode=0, stderr=b"", raises: type[BaseException] | None = None
    ):
        self.returncode = returncode
        self._stderr = stderr
        self._raises = raises

    async def communicate(self):
        if self._raises is not None:
            raise self._raises("probe failed")
        return b"", self._stderr


def _script_probes(monkeypatch, outcomes):
    calls: list[list[str]] = []
    queue = list(outcomes)

    async def fake_exec(*argv, **_kwargs):
        calls.append(list(argv))
        outcome = queue.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    monkeypatch.setattr(parse_sandbox.asyncio, "create_subprocess_exec", fake_exec)
    return calls


async def test_probe_reports_a_working_procfs_and_caches_the_answer(monkeypatch):
    calls = _script_probes(monkeypatch, [FakeProbe(0)])
    assert await parse_sandbox._probe_bwrap("/x/bwrap") is True
    assert await parse_sandbox._probe_bwrap("/x/bwrap") is True
    assert len(calls) == 1  # the second answer came from the cache
    assert "--proc" in calls[0]


async def test_probe_degrades_to_an_empty_proc_and_says_so(monkeypatch, caplog):
    calls = _script_probes(monkeypatch, [FakeProbe(1, b"proc refused"), FakeProbe(0)])
    with caplog.at_level(logging.WARNING, logger=parse_sandbox.logger.name):
        assert await parse_sandbox._probe_bwrap("/x/bwrap") is False
    assert "--proc" in calls[0] and "--proc" not in calls[1]
    assert "empty /proc" in caplog.text


async def test_probe_reports_no_jail_when_both_shapes_fail(monkeypatch, caplog):
    _script_probes(
        monkeypatch, [FakeProbe(1, b"userns off"), FakeProbe(1, b"still off")]
    )
    with caplog.at_level(logging.WARNING, logger=parse_sandbox.logger.name):
        assert await parse_sandbox._probe_bwrap("/x/bwrap") is None
    assert "cannot start a jail here: still off" in caplog.text
    assert parse_sandbox._PROBE_CACHE["/x/bwrap"] is None


async def test_probe_treats_a_spawn_error_and_a_hang_as_no_jail(monkeypatch, caplog):
    _script_probes(
        monkeypatch,
        [OSError("exec format error"), FakeProbe(raises=TimeoutError)],
    )
    with caplog.at_level(logging.WARNING, logger=parse_sandbox.logger.name):
        assert await parse_sandbox._probe_bwrap("/x/bwrap") is None
    assert "probe failed" in caplog.text


# --- input resolution ---


def test_the_filesystem_root_is_never_an_input(tmp_path):
    with pytest.raises(ValueError, match="filesystem root"):
        parse_sandbox._resolve_inputs(["/"], tmp_path / "out")


def test_an_input_inside_another_input_adds_no_second_grant(tmp_path):
    base = tmp_path.resolve()
    (base / "in" / "sub").mkdir(parents=True)
    assert parse_sandbox._resolve_inputs(
        [base / "in", base / "in" / "sub"], base / "out"
    ) == [base / "in"]


def test_a_later_parent_input_replaces_the_narrower_grant(tmp_path):
    base = tmp_path.resolve()
    (base / "in" / "sub").mkdir(parents=True)
    (base / "other").mkdir()
    assert parse_sandbox._resolve_inputs(
        [base / "in" / "sub", base / "other", base / "in"], base / "out"
    ) == [base / "other", base / "in"]


# --- run_parse_sandbox: platform dispatch ---


async def test_linux_with_a_working_bwrap_runs_the_jailed_argv(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: "/fake/bwrap")
    probed: list[str] = []

    async def fake_probe(bwrap):
        probed.append(bwrap)
        return False

    seen: dict = {}

    async def fake_run(full_argv, **kwargs):
        seen["argv"] = full_argv
        seen["kwargs"] = kwargs
        return _result(stdout=b"jailed")

    monkeypatch.setattr(parse_sandbox, "_probe_bwrap", fake_probe)
    monkeypatch.setattr(parse_sandbox, "_run_capped", fake_run)
    output = tmp_path / "out"
    result = await run_parse_sandbox(
        ["/usr/bin/parser", "--flag"],
        output_dir=output,
        env={"LANG": "C"},
        stdin_bytes=b"in",
        timeout=3,
        max_output_bytes=10,
    )
    assert result.stdout == b"jailed"
    assert probed == ["/fake/bwrap"]
    argv = seen["argv"]
    assert argv[0] == "/fake/bwrap"
    assert argv[argv.index("--") + 1 :] == ["/usr/bin/parser", "--flag"]
    # The probe said procfs will not mount, so the jail gets an empty /proc.
    assert "--proc" not in argv
    assert argv[argv.index("--dir") + 1] == "/proc"
    kwargs = seen["kwargs"]
    assert kwargs["sandboxed"] is True
    assert kwargs["cwd"] == Path(os.path.realpath(output))
    assert kwargs["stdin_bytes"] == b"in"
    assert kwargs["timeout"] == 3 and kwargs["max_output_bytes"] == 10
    # bwrap itself gets only PATH; the child's env is rebuilt inside the jail.
    assert set(kwargs["env"]) == {"PATH"}


async def test_linux_with_a_bwrap_that_cannot_jail_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: "/fake/bwrap")

    async def no_jail(bwrap):
        return None

    ran: list[object] = []

    async def must_not_run(*args, **kwargs):
        ran.append(args)

    monkeypatch.setattr(parse_sandbox, "_probe_bwrap", no_jail)
    monkeypatch.setattr(parse_sandbox, "_run_capped", must_not_run)
    with pytest.raises(ParseSandboxUnavailable, match="cannot start a jail"):
        await run_parse_sandbox(["/usr/bin/parser"], output_dir=tmp_path / "out")
    assert ran == []


async def test_macos_without_sandbox_exec_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: None)
    marker = tmp_path / "out" / "ran"
    with pytest.raises(ParseSandboxUnavailable, match="sandbox-exec was not found"):
        await run_parse_sandbox(
            [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
            output_dir=tmp_path / "out",
        )
    assert not marker.exists()


# --- _read_capped / _kill_group ---


async def test_read_capped_keeps_the_head_and_reports_the_cut():
    stream = asyncio.StreamReader()
    stream.feed_data(b"abcdefgh")
    stream.feed_eof()
    assert await parse_sandbox._read_capped(stream, 3) == (b"abc", True)


async def test_read_capped_reports_no_cut_when_the_output_fits():
    stream = asyncio.StreamReader()
    stream.feed_data(b"abc")
    stream.feed_eof()
    assert await parse_sandbox._read_capped(stream, 3) == (b"abc", False)


@pytest.mark.parametrize("error", [ProcessLookupError, PermissionError])
def test_kill_group_falls_back_to_killing_the_child(monkeypatch, error):
    def refuse(pid, sig):
        raise error

    monkeypatch.setattr(parse_sandbox.os, "killpg", refuse)
    proc = MagicMock(pid=4242)
    parse_sandbox._kill_group(proc)
    proc.kill.assert_called_once_with()


def test_kill_group_tolerates_a_child_that_is_already_gone(monkeypatch):
    def gone(pid, sig):
        raise ProcessLookupError

    monkeypatch.setattr(parse_sandbox.os, "killpg", gone)
    proc = MagicMock(pid=4242)
    proc.kill.side_effect = ProcessLookupError
    parse_sandbox._kill_group(proc)  # must not raise
    proc.kill.assert_called_once_with()


def test_kill_group_does_not_touch_the_child_when_the_group_died(monkeypatch):
    sent: list[tuple[int, int]] = []
    monkeypatch.setattr(
        parse_sandbox.os, "killpg", lambda pid, sig: sent.append((pid, sig))
    )
    proc = MagicMock(pid=4242)
    parse_sandbox._kill_group(proc)
    assert sent == [(4242, signal.SIGKILL)]
    proc.kill.assert_not_called()


# --- _run_capped with real local processes (no jail needed) ---


def _run(argv, tmp_path, **kwargs):
    defaults = dict(
        cwd=tmp_path,
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        timeout=10.0,
        max_output_bytes=1024,
        sandboxed=False,
    )
    defaults.update(kwargs)
    return parse_sandbox._run_capped(argv, **defaults)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _gone(pid: int, seconds: float = 5.0) -> bool:
    """True once `pid` is dead or a zombie, within `seconds`.

    A group kill is delivered, not finished, when the call returns. Under a
    loaded CI runner the grandchild was still signalable for a moment after,
    so a single `kill(pid, 0)` read a killed process as alive.
    """
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        with contextlib.suppress(OSError, IndexError):
            stat = Path(f"/proc/{pid}/stat").read_text()
            if stat.rsplit(") ", 1)[1].startswith("Z"):
                return True
        await asyncio.sleep(0.05)
    return False


async def _wait_for_file(path: Path, seconds: float = 10.0) -> str:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.exists() and path.read_text():
            return path.read_text()
        await asyncio.sleep(0.02)
    raise AssertionError(f"{path} never appeared")


async def test_a_parser_over_its_deadline_is_killed_and_flagged(tmp_path, caplog):
    script = "import os,time; open('pid','w').write(str(os.getpid())); time.sleep(60)"
    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger=parse_sandbox.logger.name):
        result = await _run([sys.executable, "-c", script], tmp_path, timeout=0.5)
    assert time.monotonic() - started < 8
    assert result.timed_out is True
    assert result.returncode == -signal.SIGKILL
    assert "exceeded" in caplog.text and "killing its process group" in caplog.text
    pid = int((tmp_path / "pid").read_text())
    assert not _alive(pid)


async def test_cancelling_the_caller_kills_the_parser_and_reraises(tmp_path):
    script = "import os,time; open('pid','w').write(str(os.getpid())); time.sleep(60)"
    task = asyncio.create_task(_run([sys.executable, "-c", script], tmp_path))
    pid = int(await _wait_for_file(tmp_path / "pid"))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not _alive(pid)
    await asyncio.sleep(0)
    assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []


async def test_a_parser_that_ignores_its_stdin_does_not_hang_the_feed(tmp_path):
    result = await _run(
        [sys.executable, "-c", "print('done')"],
        tmp_path,
        stdin_bytes=b"x" * 4_000_000,
    )
    assert result.returncode == 0
    assert result.stdout == b"done\n"
    assert result.timed_out is False


async def test_a_grandchild_in_another_session_cannot_hold_the_result_open(
    tmp_path, monkeypatch
):
    """The parser exits but a grandchild it moved into a new session keeps the
    output pipes (and stdin) open, out of reach of the group kill. The caller
    still gets an answer, marked truncated on both streams, and nothing is left
    awaiting the feed."""
    real_wait = asyncio.wait

    async def quick_wait(fs, *, timeout=None, **kwargs):
        return await real_wait(fs, timeout=0.3 if timeout else None, **kwargs)

    monkeypatch.setattr(parse_sandbox.asyncio, "wait", quick_wait)
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c',"
        " 'import time; time.sleep(20)'], start_new_session=True)\n"
        "open('grandchild','w').write(str(child.pid))\n"
        "print('parent output')\n"
    )
    try:
        result = await _run(
            [sys.executable, "-c", script], tmp_path, stdin_bytes=b"x" * 4_000_000
        )
        assert result.returncode == 0
        assert result.timed_out is False
        assert result.stdout_truncated is True and result.stderr_truncated is True
        assert result.output_truncated is True
        assert result.stdout == b"" and result.stderr == b""
        await asyncio.sleep(0)
        assert [t for t in asyncio.all_tasks() if t is not asyncio.current_task()] == []
    finally:
        pid_file = tmp_path / "grandchild"
        if pid_file.exists():
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(pid_file.read_text()), signal.SIGKILL)


async def test_a_grandchild_in_the_same_group_is_killed_and_output_is_kept(tmp_path):
    script = (
        "import subprocess, sys\n"
        "child = subprocess.Popen([sys.executable, '-c',"
        " 'import time; time.sleep(20)'])\n"
        "open('grandchild','w').write(str(child.pid))\n"
        "print('parent output', flush=True)\n"
    )
    started = time.monotonic()
    result = await _run([sys.executable, "-c", script], tmp_path)
    assert time.monotonic() - started < 15
    assert result.stdout == b"parent output\n"
    assert result.returncode == 0
    assert await _gone(int((tmp_path / "grandchild").read_text()))

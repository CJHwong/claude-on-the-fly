"""parse_sandbox: argv/profile shape everywhere, real bubblewrap where it runs.

The argv and seatbelt tests are pure and run on either OS -- argv is not a
boundary, but its shape is where a widened grant would first appear. The
live tests run the real jail and are skipped, with the reason named, where
bubblewrap cannot start one; a silently-passing boundary test is the
failure mode this file exists to avoid. The macOS live tests mirror the
bubblewrap ones and run only where sandbox-exec exists (a Mac, or
scripts/verify-macos.sh, which runs the same contract as a probe);
elsewhere the seatbelt profile is shape-tested.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

import pytest

from claude_on_the_fly import parse_sandbox
from claude_on_the_fly.parse_sandbox import (
    ParseSandboxUnavailable,
    build_bwrap_argv,
    build_seatbelt_argv,
    build_seatbelt_profile,
    run_parse_sandbox,
)


@pytest.fixture(autouse=True)
def _clear_probe_cache():
    parse_sandbox._PROBE_CACHE.clear()
    yield
    parse_sandbox._PROBE_CACHE.clear()


def _pairs(argv: list[str], flag: str) -> list[tuple[str, str]]:
    return [
        (argv[i + 1], argv[i + 2]) for i, part in enumerate(argv[:-2]) if part == flag
    ]


# --- bubblewrap argv shape ---


def test_bwrap_argv_mounts_only_inputs_and_output():
    argv = build_bwrap_argv(
        ["/usr/bin/python3", "-c", "pass"],
        input_paths=["/data/in/report.pdf", "/data/in/assets"],
        output_dir="/data/out",
    )
    assert argv[0] == "bwrap"
    # Inputs read-only at their own paths, output the one writable bind.
    assert ("/data/in/report.pdf", "/data/in/report.pdf") in _pairs(argv, "--ro-bind")
    assert ("/data/in/assets", "/data/in/assets") in _pairs(argv, "--ro-bind")
    assert _pairs(argv, "--bind") == [("/data/out", "/data/out")]
    # Never the agent jail's whole-filesystem read grant.
    assert ("/", "/") not in _pairs(argv, "--ro-bind")
    assert ("/", "/") not in _pairs(argv, "--ro-bind-try")
    # Fresh root, private tmp/home, no host /run.
    assert tuple(argv[argv.index("--tmpfs") + 1 : argv.index("--tmpfs") + 2]) == ("/",)
    assert "/tmp/parse-tmp" in argv and "/home/parse" in argv
    # Scaffolding remounted read-only after the binds.
    assert argv[argv.index("--remount-ro") + 1] == "/"
    # Namespaces: no network, no host processes, no host IPC.
    for flag in ("--unshare-net", "--unshare-pid", "--unshare-ipc"):
        assert flag in argv
    assert "--die-with-parent" in argv
    assert argv[argv.index("--cap-drop") + 1] == "ALL"
    assert "--proc" in argv and "--dev" in argv
    # Cleared env, rebuilt with private HOME/TMPDIR; cwd is the output dir.
    assert "--clearenv" in argv
    setenv = _pairs(argv, "--setenv")
    assert ("HOME", "/home/parse") in setenv
    assert ("TMPDIR", "/tmp/parse-tmp") in setenv
    assert argv[argv.index("--chdir") + 1] == "/data/out"
    # The command itself is untouched, after the separator.
    assert argv[argv.index("--") + 1 :] == ["/usr/bin/python3", "-c", "pass"]


def test_bwrap_argv_grants_venv_prefix_read_only():
    argv = build_bwrap_argv(
        ["/opt/venv/bin/parser", "in.pdf"],
        input_paths=["/data/in.pdf"],
        output_dir="/data/out",
    )
    assert ("/opt/venv", "/opt/venv") in _pairs(argv, "--ro-bind-try")
    assert ("/opt/venv", "/opt/venv") not in _pairs(argv, "--bind")


def test_bwrap_argv_caller_env_cannot_reclaim_home_or_tmp():
    argv = build_bwrap_argv(
        ["/usr/bin/true"],
        input_paths=[],
        output_dir="/data/out",
        env={"HOME": "/home/operator", "TMPDIR": "/var/tmp", "PARSER_MODE": "fast"},
    )
    setenv = dict(_pairs(argv, "--setenv"))
    assert setenv["HOME"] == "/home/parse"
    assert setenv["TMPDIR"] == "/tmp/parse-tmp"
    assert setenv["PARSER_MODE"] == "fast"


def test_bwrap_argv_without_proc_leaves_an_empty_directory():
    argv = build_bwrap_argv(
        ["/usr/bin/true"], input_paths=[], output_dir="/data/out", mount_proc=False
    )
    assert "--proc" not in argv
    assert argv[argv.index("--dir") + 1] in ("/proc", "/home/parse")


# --- seatbelt profile shape (live-tested below, on a Mac) ---


def test_seatbelt_profile_shape():
    profile = build_seatbelt_profile(
        input_paths=["/data/in/report.pdf"],
        output_dir="/data/out",
        private_home="/private/tmp/cotf-parse-x/home",
        private_tmp="/private/tmp/cotf-parse-x/tmp",
        runtime_paths=["/opt/venv"],
    )
    assert "(version 1)" in profile
    assert "(deny default)" in profile
    # Input readable, output and private dirs writable, runtime readable.
    assert '(allow file-read* (literal "/data/in/report.pdf")' in profile
    assert '(allow file-read* file-write* (literal "/data/out")' in profile
    assert 'file-write* (literal "/private/tmp/cotf-parse-x/home")' in profile
    assert 'file-write* (literal "/private/tmp/cotf-parse-x/tmp")' in profile
    assert '(allow file-read* (subpath "/opt/venv"))' in profile
    # No global read allow, and the network deny is last so it wins.
    assert "(allow file-read*)" not in profile
    assert "(allow network" not in profile
    assert profile.rstrip().endswith("(deny network*)")


def test_seatbelt_profile_escapes_paths():
    profile = build_seatbelt_profile(
        input_paths=['/data/we"ird\\name.pdf'],
        output_dir="/data/out",
        private_home="/tmp/h",
        private_tmp="/tmp/t",
    )
    assert r'(literal "/data/we\"ird\\name.pdf")' in profile


def test_seatbelt_argv_shape():
    argv = build_seatbelt_argv(
        ["/usr/bin/python3", "-c", "pass"], profile_path="/tmp/parse.sb"
    )
    assert argv == [
        "sandbox-exec",
        "-f",
        "/tmp/parse.sb",
        "/usr/bin/python3",
        "-c",
        "pass",
    ]


# --- validation and fail-closed behaviour ---


@pytest.mark.parametrize(
    "kwargs",
    [
        {"argv": [], "output_dir": "out"},
        {"argv": ["/usr/bin/true"], "output_dir": "out", "timeout": 0},
        {"argv": ["/usr/bin/true"], "output_dir": "out", "max_output_bytes": -1},
    ],
)
async def test_invalid_arguments_are_refused(tmp_path, kwargs):
    kwargs["output_dir"] = tmp_path / kwargs["output_dir"]
    with pytest.raises(ValueError):
        await run_parse_sandbox(**kwargs)


async def test_missing_input_is_refused(tmp_path):
    with pytest.raises(FileNotFoundError):
        await run_parse_sandbox(
            [sys.executable, "-c", "pass"],
            input_paths=[tmp_path / "nope.pdf"],
            output_dir=tmp_path / "out",
        )


async def test_input_overlapping_output_is_refused(tmp_path):
    inside = tmp_path / "out" / "in.pdf"
    inside.parent.mkdir()
    inside.write_text("x")
    with pytest.raises(ValueError, match="overlaps"):
        await run_parse_sandbox(
            [sys.executable, "-c", "pass"],
            input_paths=[inside],
            output_dir=tmp_path / "out",
        )
    with pytest.raises(ValueError, match="overlaps"):
        await run_parse_sandbox(
            [sys.executable, "-c", "pass"],
            input_paths=[tmp_path],
            output_dir=tmp_path / "out",
        )


async def test_root_as_output_is_refused():
    with pytest.raises(ValueError, match="writable output"):
        await run_parse_sandbox(["/usr/bin/true"], output_dir="/")


async def test_missing_bwrap_fails_closed_and_runs_nothing(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: None)
    marker = tmp_path / "out" / "ran"
    with pytest.raises(ParseSandboxUnavailable, match="bubblewrap is not installed"):
        await run_parse_sandbox(
            [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('x')"],
            output_dir=tmp_path / "out",
        )
    assert not marker.exists()


async def test_allow_unsandboxed_is_explicit_and_reported(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(parse_sandbox.shutil, "which", lambda name: None)
    result = await run_parse_sandbox(
        [sys.executable, "-c", "print('bare')"],
        output_dir=tmp_path / "out",
        allow_unsandboxed=True,
    )
    assert result.returncode == 0
    assert result.stdout == b"bare\n"
    assert result.sandboxed is False


async def test_unsupported_platform_fails_closed(tmp_path, monkeypatch):
    monkeypatch.setattr(parse_sandbox, "_platform", lambda: "win32")
    with pytest.raises(ParseSandboxUnavailable, match="win32"):
        await run_parse_sandbox(["parser"], output_dir=tmp_path / "out")


# --- live bubblewrap ---


def _why_no_live_bwrap() -> str | None:
    if not sys.platform.startswith("linux"):
        return "the parse sandbox's live tests need Linux bubblewrap"
    if not shutil.which("bwrap"):
        return "bubblewrap is not installed"
    true = shutil.which("true") or "/bin/true"
    last = ""
    for proc_args in (["--proc", "/proc"], ["--dir", "/proc"]):
        probe = subprocess.run(
            [
                "bwrap",
                "--unshare-user-try",
                "--unshare-net",
                "--unshare-pid",
                "--unshare-ipc",
                "--cap-drop",
                "ALL",
                "--tmpfs",
                "/",
                "--dev",
                "/dev",
                *proc_args,
                "--ro-bind-try",
                "/usr",
                "/usr",
                "--symlink",
                "usr/bin",
                "/bin",
                # Without the loader symlink every dynamic binary is ENOENT.
                "--symlink",
                "usr/lib",
                "/lib",
                "--symlink",
                "usr/lib64",
                "/lib64",
                "--",
                true,
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if probe.returncode == 0:
            return None
        last = probe.stderr.strip()
    return f"bubblewrap cannot start a parse jail here: {last[:160]}"


_LIVE_REASON = _why_no_live_bwrap()
live_bwrap = pytest.mark.skipif(_LIVE_REASON is not None, reason=_LIVE_REASON or "")


@live_bwrap
async def test_live_reads_input_only_and_writes_output_only(tmp_path, monkeypatch):
    inputs = tmp_path / "in"
    inputs.mkdir()
    document = inputs / "report.txt"
    document.write_text("quarterly numbers")
    secret = tmp_path / "secret.txt"
    secret.write_text("do not leak")
    monkeypatch.setenv("COTF_TEST_SECRET", "hunter2")
    script = """
import os, pathlib, sys
document, secret = sys.argv[1], sys.argv[2]
print("input:", pathlib.Path(document).read_text())
print("secret readable:", os.path.exists(secret))
try:
    pathlib.Path(document).write_text("tampered")
    print("input writable: True")
except OSError:
    print("input writable: False")
try:
    pathlib.Path(secret).write_text("tampered")
    print("outside writable: True")
except OSError:
    print("outside writable: False")
pathlib.Path("parsed.txt").write_text("done")
print("home:", os.environ["HOME"])
print("tmpdir:", os.environ["TMPDIR"])
print("secret env present:", "COTF_TEST_SECRET" in os.environ)
print("cwd is output:", os.getcwd() == sys.argv[3])
"""
    output = tmp_path / "out"
    result = await run_parse_sandbox(
        [sys.executable, "-c", script, str(document), str(secret), str(output)],
        input_paths=[inputs],
        output_dir=output,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert result.sandboxed is True
    out = result.stdout.decode()
    assert "input: quarterly numbers" in out
    assert "secret readable: False" in out
    assert "input writable: False" in out
    assert "outside writable: False" in out
    assert "home: /home/parse" in out
    assert "tmpdir: /tmp/parse-tmp" in out
    assert "secret env present: False" in out
    assert "cwd is output: True" in out
    assert (output / "parsed.txt").read_text() == "done"
    assert document.read_text() == "quarterly numbers"
    assert secret.read_text() == "do not leak"


@live_bwrap
async def test_live_network_is_unreachable(tmp_path):
    script = """
import socket
for target in [("1.1.1.1", 53), ("127.0.0.1", 9)]:
    try:
        socket.create_connection(target, timeout=3)
        print(target, "connected")
    except OSError as exc:
        print(target, "blocked", exc.errno)
"""
    result = await run_parse_sandbox(
        [sys.executable, "-c", script],
        output_dir=tmp_path / "out",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
    out = result.stdout.decode()
    assert "connected" not in out
    assert out.count("blocked") == 2


@live_bwrap
async def test_live_timeout_kills_the_process_group(tmp_path):
    started = time.monotonic()
    result = await run_parse_sandbox(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        output_dir=tmp_path / "out",
        timeout=0.5,
    )
    elapsed = time.monotonic() - started
    assert result.timed_out is True
    assert result.returncode not in (0, None)
    assert elapsed < 20


@live_bwrap
async def test_live_output_is_capped_and_reported(tmp_path):
    script = """
import sys
sys.stdout.write("x" * 200000)
sys.stdout.flush()
sys.stderr.write("y" * 200000)
"""
    result = await run_parse_sandbox(
        [sys.executable, "-c", script],
        output_dir=tmp_path / "out",
        timeout=30,
        max_output_bytes=1024,
    )
    # Drained rather than pipe-blocked: the child still exits cleanly.
    assert result.returncode == 0, result.stderr[:200]
    assert result.stdout == b"x" * 1024
    assert result.stderr == b"y" * 1024
    assert result.stdout_truncated is True
    assert result.stderr_truncated is True
    assert result.output_truncated is True


@live_bwrap
async def test_live_small_output_is_not_truncated(tmp_path):
    result = await run_parse_sandbox(
        [sys.executable, "-c", "print('ok')"],
        output_dir=tmp_path / "out",
        timeout=30,
        max_output_bytes=1024,
    )
    assert result.stdout == b"ok\n"
    assert result.output_truncated is False
    assert os.path.isdir(tmp_path / "out")


# --- live seatbelt, only on a Mac -------------------------------------------
#
# Set by CI and scripts/verify-macos.sh. A skipped boundary suite reads
# exactly like a passing one, so where seatbelt is *expected* to work its
# absence is a collection error, not a skip (the test_taint_jail guard).

if os.environ.get("COTF_REQUIRE_SEATBELT") and not shutil.which("sandbox-exec"):
    raise RuntimeError("COTF_REQUIRE_SEATBELT is set but sandbox-exec is not on PATH")

live_seatbelt = pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("sandbox-exec"),
    reason="seatbelt live check needs macOS sandbox-exec; see scripts/verify-macos.sh",
)


@live_seatbelt
async def test_live_seatbelt_reads_input_only_and_writes_output_only(
    tmp_path, monkeypatch
):
    """The bubblewrap contract above, against the generated seatbelt
    profile: shape tests cannot prove sandbox-exec accepts it or that
    the kernel enforces it."""
    inputs = tmp_path / "in"
    inputs.mkdir()
    document = inputs / "report.txt"
    document.write_text("quarterly numbers")
    secret = tmp_path / "secret.txt"
    secret.write_text("do not leak")
    monkeypatch.setenv("COTF_TEST_SECRET", "hunter2")
    script = """
import os, pathlib, sys
document, secret = sys.argv[1], pathlib.Path(sys.argv[2])
print("input:", pathlib.Path(document).read_text())
try:
    secret.read_text()
    print("secret readable: True")
except OSError:
    print("secret readable: False")
try:
    pathlib.Path(document).write_text("tampered")
    print("input writable: True")
except OSError:
    print("input writable: False")
try:
    secret.with_name("planted").write_text("tampered")
    print("outside writable: True")
except OSError:
    print("outside writable: False")
pathlib.Path("parsed.txt").write_text("done")
print("home is private:", os.environ["HOME"] != sys.argv[4])
print("secret env present:", "COTF_TEST_SECRET" in os.environ)
print("cwd is output:", os.getcwd() == sys.argv[3])
"""
    output = tmp_path / "out"
    result = await run_parse_sandbox(
        [
            sys.executable,
            "-c",
            script,
            str(document),
            str(secret),
            str(output.resolve()),
            str(os.path.expanduser("~")),
        ],
        input_paths=[inputs],
        output_dir=output,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode()
    assert result.sandboxed is True
    out = result.stdout.decode()
    assert "input: quarterly numbers" in out
    assert "secret readable: False" in out
    assert "input writable: False" in out
    assert "outside writable: False" in out
    assert "home is private: True" in out
    assert "secret env present: False" in out
    assert "cwd is output: True" in out
    assert (output / "parsed.txt").read_text() == "done"
    assert document.read_text() == "quarterly numbers"
    assert secret.read_text() == "do not leak"
    assert not (tmp_path / "planted").exists()


@live_seatbelt
async def test_live_seatbelt_network_is_unreachable(tmp_path):
    """The profile's last rule is (deny network*); a loopback listener is
    the witness -- a connect let through would sit in its backlog."""
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(0.5)
    script = """
import socket, sys
try:
    socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=3)
    print("connected")
except OSError as exc:
    print("blocked", exc.errno)
"""
    try:
        result = await run_parse_sandbox(
            [sys.executable, "-c", script, str(listener.getsockname()[1])],
            output_dir=tmp_path / "out",
            timeout=30,
        )
        assert result.returncode == 0, result.stderr.decode()
        out = result.stdout.decode()
        assert "connected" not in out
        assert "blocked" in out
        with pytest.raises((socket.timeout, TimeoutError)):
            listener.accept()
    finally:
        listener.close()

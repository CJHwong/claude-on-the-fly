"""Shared pytest fixtures."""

from __future__ import annotations

# Redirect HOME before anything else runs. Module constants like
# `agent.DATA_DIR` bind `Path.home()` at import time, so the first import of the
# package freezes whatever home is current — after that, patching the
# environment redirects nothing. Any import can reach the package transitively,
# so every one of them is deliberately ordered below this block — hence the E402
# suppressions on the two that end up below the assignments. With the real home
# out of reach, no production path can resolve into the developer's live
# `~/.claude-on-the-fly/`, where a worker daemon owns the job maildir.
import atexit
import os
import shutil
import tempfile
from pathlib import Path

# An xdist worker imports this file with HOME already pointing at the
# controller's fake home, so `Path.home()` there is a scratch directory under
# TMPDIR that the jail grants. The controller passes the real home down.
_ORIGINAL_HOME = Path(os.environ.setdefault("COTF_TEST_REAL_HOME", str(Path.home())))
_TEST_HOME = tempfile.mkdtemp(prefix="cotf-test-home-")
# A dedicated scratch dir beside the fake home, not the real TMPDIR. The jail
# grants write access to TMPDIR, and `validated_tmpdir` refuses a TMPDIR that
# contains HOME; on macOS the real per-user TMPDIR is the parent of the fake
# home, so leaving TMPDIR alone would refuse every jail build in the suite.
_TEST_TMPDIR = tempfile.mkdtemp(prefix="cotf-test-tmp-")

# A daemon and its children can inherit an explicit journal root.
# HOME alone would still let a test replace live command shims.
os.environ.pop("COTF_DATA_DIR", None)
os.environ["HOME"] = _TEST_HOME
os.environ["TMPDIR"] = _TEST_TMPDIR
# Windows: Path.home() consults USERPROFILE, not HOME.
os.environ["USERPROFILE"] = _TEST_HOME
# CLAUDE_CONFIG_DIR wins over home wherever it is set, so redirecting home
# alone would leave those paths on the developer's real config directory. It is
# now always set, so the `Path.home() / ".claude"` fallback is never taken here:
# a test covering that branch has to delenv it first.
os.environ["CLAUDE_CONFIG_DIR"] = str(Path(_TEST_HOME) / ".claude")
os.environ["CODEX_HOME"] = str(Path(_TEST_HOME) / ".codex")
atexit.register(shutil.rmtree, _TEST_HOME, ignore_errors=True)
atexit.register(shutil.rmtree, _TEST_TMPDIR, ignore_errors=True)

import asyncio  # noqa: E402
import json  # noqa: E402
import operator  # noqa: E402
import subprocess  # noqa: E402
import time  # noqa: E402

import pytest  # noqa: E402

# Contain os.killpg for the whole suite.
#
# Production code reaps an agent CLI with `os.killpg(proc.pid, SIGKILL)`, which
# is correct there: those children are spawned with start_new_session=True, so
# the pid *is* a process-group id. Under test the same call receives pids that
# are not. A `MagicMock` proc is the common case, and `os.killpg` resolves it
# through `__index__`, which MagicMock answers with **1** -- so the call becomes
# `killpg(1, SIGKILL)`, a real signal aimed at a real process group.
#
# Where that lands decides whether the suite survives. On a developer macOS box
# and on a GitHub runner it is EPERM, so nothing happens and nobody notices. In
# a container whose pytest sits in the targeted group it kills the test run
# outright. A test that spawns a child without a new session can likewise hand
# over a pid whose group is pytest's own.
#
# Refusing those two shapes costs no coverage: every caller already treats an
# OSError from killpg as "the group is gone, fall back to proc.kill()", which is
# the branch these tests want to exercise anyway. A genuinely detached group --
# what tests/jobs/test_orphans.py creates on purpose -- is still signalled for
# real, because that is the behaviour under test.
_real_killpg = os.killpg


def _contained_killpg(pgid: object, sig: int) -> None:
    try:
        resolved = operator.index(pgid)
    except TypeError as exc:
        raise ProcessLookupError(
            f"test double pid {pgid!r} is not a process group"
        ) from exc
    if resolved <= 1:
        raise ProcessLookupError(f"refusing to signal process group {resolved}")
    if resolved == os.getpgrp():
        raise ProcessLookupError("refusing to signal the test runner's own group")
    return _real_killpg(resolved, sig)


os.killpg = _contained_killpg


@pytest.fixture(scope="session")
def original_home() -> Path:
    """The developer's real home, captured before the redirect above.

    A fixture rather than an importable global: importing this module from a
    test would re-execute it under a second name and run `mkdtemp()` again,
    leaking a directory and capturing the already-redirected home.
    """
    return _ORIGINAL_HOME


@pytest.fixture(autouse=True)
def isolate_jobs_dir(tmp_path, monkeypatch):
    """Keep the whole suite off the real background-job maildir.

    `snapshot()` reads `state.DEFAULT_JOBS_DIR` with no argument (the 1Hz
    dashboard refresh calls it that way), so any test that boots the TUI reads
    it — and on a dev machine a real worker owns that directory. The reads are
    read-only, but a test suite whose behavior depends on the developer's live
    queue is not hermetic. Autouse so it cannot be forgotten; returns the root,
    so a test wanting a populated queue just fills it in.
    """
    root = tmp_path / "isolated-jobs"
    monkeypatch.setattr("claude_on_the_fly.tui.state.DEFAULT_JOBS_DIR", root)
    return root


@pytest.fixture(scope="session")
def _turn_tmp_root(tmp_path_factory):
    return tmp_path_factory.mktemp("isolated-private-tmp")


@pytest.fixture(autouse=True)
def isolate_turn_tmp_root(_turn_tmp_root, monkeypatch):
    """Keep jailed-macOS-turn temp directories out of the real /private/tmp.

    `sandbox.ensure_turn_tmpdir` creates one per workspace before every macOS
    wrap. Tests drive that branch on Linux too, where /private/tmp does not
    exist, and on a Mac each run left empty `cotf-*` directories behind. The
    real-jail parity test sets the real root back, because the profiles name it.
    Outside each test's own tmp_path, because some tests list that directory.
    """
    monkeypatch.setattr("claude_on_the_fly.sandbox._TURN_TMP_ROOT", _turn_tmp_root)
    return _turn_tmp_root


@pytest.fixture(autouse=True)
def isolate_env_file(tmp_path, monkeypatch):
    """Keep the whole suite off the developer's real `.env`.

    `state._queue_kind()` reads it on every `snapshot()`, so without this a
    `JOBS_QUEUE_KIND` on the dev machine would decide what the TUI tests see.
    Returns the (initially absent) path, so a test wanting a specific setting
    just writes it.

    Both seams are redirected to the same file: `envfile.default_env_file` is
    what the readers call, `supervisor.DEFAULT_ENV_FILE` is the TUI's CLI
    default. Pointing them at different files is how a test would end up
    proving the very disagreement this suite exists to catch.
    """
    from claude_on_the_fly import envfile

    env_file = tmp_path / ".env"
    monkeypatch.setattr("claude_on_the_fly.tui.supervisor.DEFAULT_ENV_FILE", env_file)
    monkeypatch.setattr(envfile, "default_env_file", lambda: env_file)
    # Parsed-file cache is module state, keyed by (path, mtime). Clear it so a
    # path a later test happens to reuse cannot serve another test's values.
    monkeypatch.setattr(envfile, "_parsed", None)
    return env_file


@pytest.fixture(autouse=True)
def isolate_startup_settings():
    """Do not let one daemon-startup simulation pin another test's modes.

    Clearing at setup AND teardown, by rebinding rather than
    monkeypatch: `check_operator_settings` rebinds the pinning dicts
    itself, and a stray background task can pin after a test's
    monkeypatch teardown has already restored the originals.

    The operator config file in the shared fake home is snapshotted
    for the same reason: a startup simulation without the
    `operator_settings` fixture seeds it (sandbox mode env, approvals
    ask), and every later test in the worker would inherit that
    posture. The sandbox route context and COTF_SANDBOX are restored
    likewise.
    """
    from claude_on_the_fly import agent, sandbox_routes, settings

    config = agent.DATA_DIR / settings.FILENAME
    saved_config = config.read_bytes() if config.is_file() else None
    saved_env = os.environ.get("COTF_SANDBOX")
    settings._RESTART_STATE = {}
    settings._STARTUP_VALUES = {}
    settings._POSTURE = {}
    sandbox_routes._turn.set(None)
    yield
    settings._RESTART_STATE = {}
    settings._STARTUP_VALUES = {}
    settings._POSTURE = {}
    settings._DOCUMENTS = {}
    sandbox_routes._turn.set(None)
    if saved_env is None:
        os.environ.pop("COTF_SANDBOX", None)
    else:
        os.environ["COTF_SANDBOX"] = saved_env
    # os.unlink, not Path.unlink: a test may have patched the latter
    # to fail, and this restore must not become its teardown error.
    try:
        if saved_config is None:
            os.unlink(config)
        elif not config.is_file() or config.read_bytes() != saved_config:
            config.parent.mkdir(parents=True, exist_ok=True)
            config.write_bytes(saved_config)
    except FileNotFoundError:
        pass


@pytest.fixture(autouse=True)
def isolate_processed_events(tmp_path, monkeypatch):
    """Give every test its own processed-event set.

    The set is durable on purpose, so without this one test's handled ids are
    still remembered when the next one reuses the same event timestamp, and the
    second test silently skips the message it meant to ingest. Redirects
    DATA_DIR on the consuming module, the convention the orchestrator tests
    already use.
    """
    from claude_on_the_fly import slack

    monkeypatch.setattr(slack, "DATA_DIR", tmp_path / "cotf-data")


@pytest.fixture
def operator_settings(tmp_path, monkeypatch):
    """Path to a per-test operator `config.yaml`, with DATA_DIR redirected to it.

    DATA_DIR is redirected rather than the file written into the already-redirected
    home, so each test gets its own directory. The loaders read the file on every
    call by design (an operator edit takes effect on the next session, not the next
    restart), so a leftover from one test would otherwise decide another's policy.
    Returns the still-absent path; a test that wants a policy just writes it.

    The parsed-document cache and the restart baseline are module state, so both
    are cleared: a stale entry for a path a later test happens to reuse would hand
    it another test's policy, which is the exact bug the per-test directory exists
    to prevent.
    """
    from claude_on_the_fly import settings

    data = tmp_path / "cotf-data"
    data.mkdir()
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
    monkeypatch.setattr(settings, "_DOCUMENTS", {})
    monkeypatch.setattr(settings, "_RESTART_STATE", {})
    monkeypatch.setattr(settings, "_STARTUP_VALUES", {})
    monkeypatch.setattr(settings, "_POSTURE", {})
    return data / settings.FILENAME


@pytest.fixture
def scoped_sessions(monkeypatch):
    """Turn the per-thread session boundary on for one test.

    It is opt-in and off by default, so every test that asserts a store is scoped
    has to ask for it. Set through the environment variable rather than a patched
    function, so the test exercises the same resolver an operator's `config.yaml`
    goes through.
    """
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "1")


@pytest.fixture
def clear_backend_env(monkeypatch):
    """Strip backend-selection env vars so tests start from a clean slate."""
    for var in (
        "AGENT_BACKEND",
        "CLAUDE_MODE",
        "OLLAMA_MODEL",
        "CODEX_MODE",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def claude_projects_dir(tmp_path, monkeypatch):
    """Redirect claude's projects dir to a tmp_path subdir.

    Redirects `CLAUDE_CONFIG_DIR` rather than patching the resolver, so tests
    exercise the resolution itself. A fixture that stubbed the answer would go
    on passing if the resolver started reading the wrong environment again,
    which is exactly the bug it is here to keep out.
    """
    config = tmp_path / "claude-config"
    root = config / "projects"
    root.mkdir(parents=True)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    return root


@pytest.fixture
def codex_sessions_dir(tmp_path, monkeypatch):
    """Redirect codex's rollout store to a tmp_path subdir.

    Mirrors the claude fixture above by redirecting with the same environment
    variable a deployment would set, so tests exercise the resolver rather than a
    constant patched into the module. The old constant was read at import, which
    is what let the daemon and a viewer disagree about where rollouts live.

    Per-workspace homes are redirected as well: `transcript.codex_sessions_dirs`
    scans them, and without this the scan would reach the developer's real ones.
    """
    home = tmp_path / "codex-home"
    root = home / "sessions"
    root.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(home))
    monkeypatch.setattr(
        "claude_on_the_fly.codex_state.HOMES_DIR", tmp_path / "codex-homes"
    )
    return root


@pytest.fixture
def ndjson():
    """Encode a sequence of dicts as newline-delimited JSON bytes."""

    def _encode(*messages: dict) -> bytes:
        return b"\n".join(json.dumps(m).encode() for m in messages) + b"\n"

    return _encode


def _still_running(pid: int) -> bool:
    """True while `pid` can still execute an instruction.

    `os.kill(pid, 0)` answers a different question: whether the kernel still
    holds a process-table entry. A killed orphan is reparented to PID 1, and
    PID 1 decides when that entry goes away. On a developer machine, and on
    GitHub's runner, PID 1 is an init that reaps immediately, so the signal
    probe happens to agree. Inside a plain `docker run` PID 1 is whatever
    command the operator gave, usually a shell that never reaps an adopted
    child -- the entry stays in state Z forever and the signal probe keeps
    reporting a corpse as alive. Measured in this project's Linux image: the
    grandchild sits at `Z` with PPid 1 while `os.kill(pid, 0)` returns
    successfully.

    So read the state, and count a zombie as gone. `/proc` where it exists,
    `ps` otherwise, which covers macOS.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # somebody else's process, so it is certainly not a corpse

    stat = Path(f"/proc/{pid}/stat")
    if stat.exists():
        try:
            # The command name sits in parentheses and may itself hold spaces,
            # so the state is the first field after the last ')'.
            return stat.read_text().rsplit(")", 1)[1].split()[0] != "Z"
        except (OSError, IndexError):
            return False
    result = subprocess.run(
        ["ps", "-o", "state=", "-p", str(pid)], capture_output=True, text=True
    )
    state = result.stdout.strip()
    return bool(state) and not state.startswith("Z")


@pytest.fixture
def process_gone():
    """Wait for a pid to stop running, counting an unreaped zombie as gone."""

    async def _gone(pid: int, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not _still_running(pid):
                return True
            await asyncio.sleep(0.05)
        return not _still_running(pid)

    return _gone


@pytest.fixture(params=("off", "jail"))
def account_sandbox_mode(request, monkeypatch):
    """Run account simulations with and without the real platform jail."""
    if request.param == "jail":
        from tests.test_sandbox_parity import _why_not

        reason = _why_not()
        if reason is not None:
            pytest.skip(reason)
    monkeypatch.setenv("COTF_SANDBOX", request.param)
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    return request.param

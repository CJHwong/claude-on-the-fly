"""Gap coverage for the command broker: refusals, revocation, and the in-process run.

The broker runs credentialed CLIs outside the sandbox. Each test here pins either a
refusal (the command must not run) or the exact point at which a revoked token stops
output from reaching a dead turn. In-process execution (`COTF_BROKER_PRIVSEP=legacy`)
is used wherever the code under test lives in `CommandBroker._run` rather than in
brokerd; the brokerd hand-off is driven through a fake client.
"""

from __future__ import annotations

import asyncio
import logging
import time
from pathlib import Path

import pytest
from aiohttp import ClientSession

from claude_on_the_fly import commands, policy, taint
from claude_on_the_fly.commands import (
    MAX_STREAM_BYTES,
    CommandBroker,
    ShimmedTool,
)

from .test_commands import GH, start

LOG = "claude_on_the_fly.commands"


@pytest.fixture(autouse=True)
def in_process_broker(monkeypatch):
    """Run commands in this process, not through a spawned brokerd."""
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "legacy")


@pytest.fixture
def workspace(tmp_path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


async def call(
    broker: CommandBroker, payload: dict, workspace: Path, *, token: str | None = None
) -> dict:
    """POST one command under a workspace-scoped token, cwd in the workspace."""
    if token is None:
        token = broker.agent_env(workspace)[commands.TOKEN_ENV]
    body = {"cwd": str(workspace), **payload}
    async with ClientSession() as client:
        response = await client.post(
            f"http://127.0.0.1:{broker.port}/run",
            json=body,
            headers={commands.TOKEN_HEADER: token},
        )
        return {"status": response.status, **(await response.json())}


class SequencedLiveness:
    """Stand-in for `_token_live` that answers from a script and counts asks."""

    def __init__(self, answers: list[bool]) -> None:
        self._answers = list(answers)
        self.asked = 0

    def __call__(self, *_args, **_kwargs) -> bool:
        self.asked += 1
        index = min(self.asked, len(self._answers)) - 1
        return self._answers[index]


# --- configuration ---


def test_the_commands_section_refuses_an_unknown_key():
    with pytest.raises(ValueError, match="unknown key"):
        commands.parse_tools({"tools": [], "extras": 1}, source="cfg")


@pytest.mark.parametrize("bad", [0, -1, True])
def test_a_non_positive_concurrency_is_refused(tmp_path, bad):
    with pytest.raises(ValueError, match="max_concurrent must be positive"):
        CommandBroker(tmp_path / "shims", (), max_concurrent=bad)


async def test_the_broker_exposes_the_tools_it_was_given(tmp_path):
    tool = ShimmedTool(name="echo", allow=((),))
    broker, _port = await start(tmp_path, (tool,))
    try:
        assert broker.tools == (tool,)
    finally:
        await broker.stop()


# --- destination flags ---


def test_scanning_continues_past_a_double_dash():
    assert commands.refused_destination(GH, ["--", "--hostname=evil.example"]) == (
        "--hostname"
    )
    assert commands.refused_destination(GH, ["--"]) is None


# --- symlink and cwd checks ---


def test_a_symlinked_component_inside_the_root_is_caught(tmp_path):
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    (root / "link").symlink_to(root / "real")
    assert commands._has_symlink_component(root, str(root / "link" / "file")) is True
    assert commands._has_symlink_component(root, "link/file") is True
    assert commands._has_symlink_component(root, str(root / "real" / "file")) is False


def test_an_absolute_path_outside_the_root_is_not_judged(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "link").symlink_to(root)
    assert commands._has_symlink_component(root, str(outside / "link")) is False


def test_the_identity_of_a_missing_directory_is_unknown(tmp_path):
    assert commands.cwd_identity(str(tmp_path / "gone")) is None
    assert commands.cwd_identity(str(tmp_path)) is not None


def test_a_cwd_with_no_pinned_identity_never_matches(tmp_path):
    assert commands.cwd_unchanged(str(tmp_path), None) is False


def test_a_cwd_that_cannot_be_resolved_is_a_change(tmp_path, monkeypatch):
    identity = commands.cwd_identity(str(tmp_path))
    assert commands.cwd_unchanged(str(tmp_path), identity) is True

    def explode(self, strict=False):
        raise RuntimeError("symlink loop")

    monkeypatch.setattr(Path, "resolve", explode)
    assert commands.cwd_unchanged(str(tmp_path), identity) is False


def test_a_cwd_swapped_for_another_directory_is_a_change(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()
    identity = commands.cwd_identity(str(first))
    assert commands.cwd_unchanged(str(second), identity) is False


# --- reading a capped stream ---


async def test_a_stream_longer_than_the_cap_is_cut_and_flagged():
    stream = asyncio.StreamReader(limit=MAX_STREAM_BYTES * 2)
    stream.feed_data(b"x" * (MAX_STREAM_BYTES + 10))
    stream.feed_eof()
    data, capped = await commands._read_capped(stream)
    assert capped is True
    assert len(data) == MAX_STREAM_BYTES


async def test_a_short_stream_is_returned_whole_and_unflagged():
    stream = asyncio.StreamReader()
    stream.feed_data(b"short")
    stream.feed_eof()
    assert await commands._read_capped(stream) == (b"short", False)


# --- refusals: the command must not run ---


async def test_a_policy_deny_refuses_and_runs_nothing(
    tmp_path, workspace, monkeypatch, caplog
):
    monkeypatch.setattr(
        policy,
        "gate",
        lambda *a: policy.Decision(policy.Verdict.DENY, None, "test"),
    )
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "denied by policy" in out["stderr"]
    assert "policy deny" in caplog.text
    assert not (workspace / "marker").exists()


async def test_a_taint_refusal_runs_nothing(tmp_path, workspace, monkeypatch, caplog):
    monkeypatch.setattr(
        taint.TaintRegistry,
        "check_execution",
        lambda self, argv, cwd=None: "this workspace holds fetched content",
    )
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "this workspace holds fetched content" in out["stderr"]
    assert not (workspace / "marker").exists()


async def test_a_cwd_that_changes_under_the_broker_runs_nothing(
    tmp_path, workspace, monkeypatch, caplog
):
    monkeypatch.setattr(commands, "cwd_unchanged", lambda *_a: False)
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "workspace changed while this command was being checked" in out["stderr"]
    assert "cwd or path argument changed" in caplog.text
    assert not (workspace / "marker").exists()


async def test_a_path_argument_that_turns_unsafe_before_exec_runs_nothing(
    tmp_path, workspace, monkeypatch
):
    real = commands._unsafe_path_argument
    answers = iter([None, "/etc/passwd"])

    def second_look_fails(argv, cwd=None, allow_roots=()):
        verdict = next(answers)
        if verdict is None:
            return real(argv, cwd, allow_roots)
        return verdict

    monkeypatch.setattr(commands, "_unsafe_path_argument", second_look_fails)
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    try:
        out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "workspace changed" in out["stderr"]
    assert not (workspace / "marker").exists()


# --- a token revoked at each point between authentication and output ---


async def test_a_token_revoked_before_exec_runs_nothing(
    tmp_path, workspace, caplog, monkeypatch
):
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    liveness = SequencedLiveness([True, False])
    monkeypatch.setattr(broker, "_token_live", liveness)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert liveness.asked == 2
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "token revoked" in out["stderr"]
    assert "REFUSE touch (token revoked)" in caplog.text
    assert not (workspace / "marker").exists()


async def test_a_token_revoked_just_before_the_spawn_runs_nothing(
    tmp_path, workspace, monkeypatch
):
    broker, _ = await start(tmp_path, (ShimmedTool(name="touch", allow=((),)),))
    liveness = SequencedLiveness([True, True, False])
    monkeypatch.setattr(broker, "_token_live", liveness)
    try:
        out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        await broker.stop()
    assert liveness.asked == 3
    assert out["refused"] is True
    assert out["rc"] == 126
    assert not (workspace / "marker").exists()


async def test_output_is_discarded_when_the_token_dies_during_the_run(
    tmp_path, workspace, caplog, monkeypatch
):
    broker, _ = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    liveness = SequencedLiveness([True, True, True, False])
    monkeypatch.setattr(broker, "_token_live", liveness)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(
                broker,
                {"tool": "echo", "argv": ["credential-bearing-output"]},
                workspace,
            )
    finally:
        await broker.stop()
    assert liveness.asked == 4
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "credential-bearing-output" not in str(out)
    assert "finished after token revocation; discarding output" in caplog.text


async def test_a_token_revoked_while_queued_is_refused_with_403(tmp_path, workspace):
    broker, _ = await start(
        tmp_path, (ShimmedTool(name="touch", allow=((),)),), max_concurrent=1
    )
    token = broker.agent_env(workspace)[commands.TOKEN_ENV]
    try:
        await broker._run_semaphore.acquire()  # a command already running
        queued = asyncio.ensure_future(
            call(broker, {"tool": "touch", "argv": ["marker"]}, workspace, token=token)
        )
        await asyncio.sleep(0.2)
        assert not queued.done(), "the request waits for a free slot"
        broker.revoke_token(token)
        broker._run_semaphore.release()
        out = await asyncio.wait_for(queued, timeout=10)
    finally:
        await broker.stop()
    assert out["status"] == 403
    assert out["error"] == "unauthorized"
    assert not (workspace / "marker").exists()
    # The slot the queued request took was handed back, not leaked.
    assert broker._run_semaphore._value == 1


async def test_a_busy_broker_refuses_after_the_wait(tmp_path, workspace, monkeypatch):
    broker, _ = await start(
        tmp_path, (ShimmedTool(name="touch", allow=((),)),), max_concurrent=1
    )
    real_wait_for = asyncio.wait_for

    async def short_wait(awaitable, timeout=None):
        return await real_wait_for(awaitable, timeout=0.05)

    try:
        await broker._run_semaphore.acquire()
        monkeypatch.setattr(commands.asyncio, "wait_for", short_wait)
        out = await call(broker, {"tool": "touch", "argv": ["marker"]}, workspace)
    finally:
        monkeypatch.undo()
        broker._run_semaphore.release()
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "command broker is busy" in out["stderr"]
    assert not (workspace / "marker").exists()


# --- the brokerd hand-off ---


class FakeBrokerd:
    """The slice of a brokerd client the command path uses."""

    timeout = 60.0

    def __init__(self, on_run) -> None:
        self._on_run = on_run
        self.calls: list[tuple] = []

    def command_run(self, name, argv, **kwargs):
        self.calls.append((name, argv, kwargs))
        return self._on_run()


async def test_an_unreachable_brokerd_refuses_with_a_broker_error(
    tmp_path, workspace, caplog
):
    def down():
        raise ConnectionRefusedError("socket closed")

    broker, _ = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    broker._brokerd_client = FakeBrokerd(down)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(broker, {"tool": "echo", "argv": ["hi"]}, workspace)
    finally:
        broker._brokerd_client = None
        await broker.stop()
    assert out["refused"] is True
    assert out["rc"] == 127
    assert "command broker unavailable: socket closed" in out["stderr"]
    assert "brokerd command_run failed" in caplog.text


async def test_brokerd_output_is_discarded_when_the_token_dies_mid_run(
    tmp_path, workspace, caplog
):
    broker, _ = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    token = broker.agent_env(workspace)[commands.TOKEN_ENV]

    def revoked_during_the_run():
        broker.revoke_token(token)
        return {"stdout": "credential-bearing-output", "stderr": "", "rc": 0}

    fake = FakeBrokerd(revoked_during_the_run)
    broker._brokerd_client = fake
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await call(
                broker, {"tool": "echo", "argv": ["hi"]}, workspace, token=token
            )
    finally:
        broker._brokerd_client = None
        await broker.stop()
    assert len(fake.calls) == 1, "the command did reach brokerd"
    assert out["refused"] is True
    assert out["rc"] == 126
    assert "credential-bearing-output" not in str(out)
    assert "finished after token revocation; discarding output" in caplog.text


async def test_brokerd_output_is_returned_while_the_token_is_live(tmp_path, workspace):
    broker, _ = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    fake = FakeBrokerd(lambda: {"stdout": "from brokerd", "stderr": "", "rc": 0})
    broker._brokerd_client = fake
    try:
        out = await call(broker, {"tool": "echo", "argv": ["hi"]}, workspace)
    finally:
        broker._brokerd_client = None
        await broker.stop()
    assert out["stdout"] == "from brokerd"
    assert out["rc"] == 0
    assert out["refused"] is False
    name, argv, kwargs = fake.calls[0]
    assert (name, argv) == ("echo", ["hi"])
    assert Path(kwargs["cwd"]) == workspace.resolve()


# --- the in-process run ---


async def test_a_spawn_failure_is_reported_not_raised(tmp_path, workspace, monkeypatch):
    async def cannot_spawn(*_args, **_kwargs):
        raise PermissionError("exec format error")

    monkeypatch.setattr(commands.asyncio, "create_subprocess_exec", cannot_spawn)
    broker, _ = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        out = await call(broker, {"tool": "echo", "argv": ["hi"]}, workspace)
    finally:
        await broker.stop()
    assert out["rc"] == 127
    assert "cannot run echo: exec format error" in out["stderr"]


async def test_a_command_past_its_deadline_is_killed_and_reported(
    tmp_path, workspace, caplog
):
    broker, _ = await start(
        tmp_path, (ShimmedTool(name="sleep", allow=((),)),), run_timeout=0.5
    )
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await asyncio.wait_for(
                call(broker, {"tool": "sleep", "argv": ["30"]}, workspace), timeout=15
            )
    finally:
        await broker.stop()
    assert time.monotonic() - started < 10
    assert out["rc"] == 124
    assert "sleep timed out after" in out["stderr"]
    assert "timed out" in caplog.text


async def test_output_past_the_cap_ends_the_command_and_says_so(
    tmp_path, workspace, caplog
):
    broker, _ = await start(
        tmp_path, (ShimmedTool(name="yes", allow=((),)),), run_timeout=20.0
    )
    started = time.monotonic()
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            out = await asyncio.wait_for(
                call(broker, {"tool": "yes", "argv": ["x"]}, workspace), timeout=30
            )
    finally:
        await broker.stop()
    # Killed at the cap, not left to run until its deadline.
    assert time.monotonic() - started < 15
    assert 0 < len(out["stdout"]) <= MAX_STREAM_BYTES
    assert f"output truncated at {MAX_STREAM_BYTES} bytes" in out["stderr"]
    assert "output truncated at the cap" in caplog.text


async def test_a_command_that_ignores_a_large_stdin_does_not_break_the_run(
    tmp_path, workspace
):
    broker, _ = await start(tmp_path, (ShimmedTool(name="true", allow=((),)),))
    try:
        out = await call(
            broker,
            {"tool": "true", "argv": [], "stdin": "z" * (512 * 1024)},
            workspace,
        )
    finally:
        await broker.stop()
    assert out["rc"] == 0
    assert out["refused"] is False

"""Tests for the codex backend."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly.agent import NUDGE_PROMPT, OllamaLauncher, get_backend
from claude_on_the_fly.backends import codex as codex_mod
from claude_on_the_fly.backends.codex import (
    CodexBackend,
    _merge_codex_results,
    parse_codex_rollout,
    read_rollout,
)
from claude_on_the_fly.transcript import Turn


def _write_rollout(thread_id: str, home: Path) -> Path:
    """The rollout file codex would have written for `thread_id` under `home`."""
    path = (
        home / "sessions/2026/08/14" / f"rollout-2026-08-14T00-00-00-{thread_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{}\n")
    return path


def _write_mapping(workspace: Path, session_uuid: str, thread_id: str) -> Path:
    """Create a daemon-owned mapping, plus the rollout that makes it resumable.

    The backend asks whether `resume` has a rollout to land on before it passes
    one, so a mapping on its own is the dead-mapping case rather than the ordinary
    one these tests are about.
    """
    _write_rollout(thread_id, codex_mod.codex_state.home_dir(workspace))
    return codex_mod.codex_state.write_thread_id(workspace, session_uuid, thread_id)


def _session_meta(thread_id: str) -> dict:
    return {"type": "session_meta", "payload": {"session_id": thread_id}}


def _item(item_type: str, **fields) -> dict:
    """One `item_completed` event, the rollout's record of a finished item."""
    return {
        "type": "event_msg",
        "payload": {"type": "item_completed", "item": {"type": item_type, **fields}},
    }


def _tool_call(
    name: str = "exec", call_id: str = "", kind: str = "custom_tool_call"
) -> dict:
    """One `response_item` tool call, the rollout's record of what the model asked for.

    This is the same tool call `_item` reports finishing, under the model's
    `call_id` rather than the local executor's own id.
    """
    payload: dict = {"type": kind, "name": name}
    if call_id:
        payload["call_id"] = call_id
    return {"type": "response_item", "payload": payload}


def _agent_message(text: str, phase: str = "final_answer") -> dict:
    return _item("AgentMessage", content=[{"type": "Text", "text": text}], phase=phase)


def _assistant_text(text: str) -> dict:
    return {
        "type": "response_item",
        "payload": {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": text}],
        },
    }


def _task_complete(text: str = "", error: object = None) -> dict:
    record = {
        "type": "event_msg",
        "payload": {"type": "task_complete", "last_agent_message": text},
    }
    if error is not None:
        record["payload"]["error"] = error
    return record


def _token_count(**usage: int) -> dict:
    return {
        "type": "event_msg",
        "payload": {"type": "token_count", "info": {"last_token_usage": usage}},
    }


def _turn_aborted(reason: str) -> dict:
    return {
        "type": "event_msg",
        "payload": {"type": "turn_aborted", "reason": reason},
    }


def _rollout_text(*records: dict) -> str:
    return "".join(json.dumps(r) + "\n" for r in records)


# ---------------------------------------------------------------------------
# parse_codex_rollout
# ---------------------------------------------------------------------------


class TestParseCodexRollout:
    def test_no_records_returns_defaults(self):
        out = parse_codex_rollout([])
        assert out["thread_id"] is None
        assert out["body"] == ""
        assert out["usage"] == {}
        assert out["error"] is None
        assert out["tool_counts"] == {}
        assert out["completed"] is False

    def test_happy_path_captures_thread_body_usage(self):
        out = parse_codex_rollout(
            [
                _session_meta("thread-abc"),
                _item("Reasoning"),
                _agent_message("pong"),
                _token_count(
                    input_tokens=100,
                    cached_input_tokens=20,
                    cache_write_input_tokens=10,
                    output_tokens=5,
                    reasoning_output_tokens=3,
                ),
                _task_complete("pong"),
            ]
        )
        assert out["thread_id"] == "thread-abc"
        assert out["body"] == "pong"
        assert out["completed"] is True
        assert out["usage"]["input_tokens"] == 100
        assert out["usage"]["cache_write_input_tokens"] == 10
        assert out["usage"]["reasoning_output_tokens"] == 3
        assert out["error"] is None
        # Reasoning is not a tool, and neither is the agent's own message.
        assert out["tool_counts"] == {}

    def test_command_execution_counted_as_tool(self):
        out = parse_codex_rollout(
            [
                _session_meta("t1"),
                _item("CommandExecution", command="ls"),
                _item("CommandExecution", command="pwd"),
                _agent_message("done"),
                _task_complete("done"),
            ]
        )
        assert out["tool_counts"] == {"CommandExecution": 2}
        assert out["body"] == "done"

    def test_mixed_tool_types_each_counted_separately(self):
        out = parse_codex_rollout(
            [
                _item("CommandExecution"),
                _item("FileChange"),
                _item("CommandExecution"),
                _item("Reasoning"),
                _item("UserMessage"),
                _agent_message("ok"),
            ]
        )
        assert out["tool_counts"] == {"CommandExecution": 2, "FileChange": 1}

    def test_an_unknown_item_counts_as_a_tool(self):
        """Codex adds tools. A new one belongs in the footer, not silently dropped."""
        out = parse_codex_rollout([_item("SomeFutureTool")])
        assert out["tool_counts"] == {"SomeFutureTool": 1}

    def test_turn_aborted_sets_error(self):
        out = parse_codex_rollout([_session_meta("t1"), _turn_aborted("interrupted")])
        assert out["error"] == "interrupted"

    def test_task_complete_error_is_a_failure_despite_completion(self):
        out = parse_codex_rollout(
            [_task_complete("partial", {"message": "401 Unauthorized"})]
        )
        assert out["completed"] is True
        assert out["body"] == "partial"
        assert out["error"] == "401 Unauthorized"

    def test_task_complete_error_without_a_message_is_still_a_failure(self):
        out = parse_codex_rollout([_task_complete(error={})])
        assert out["error"] == "codex turn failed"

    def test_task_complete_string_error_is_preserved(self):
        out = parse_codex_rollout([_task_complete(error="model unavailable")])
        assert out["error"] == "model unavailable"

    def test_turn_aborted_without_a_reason_still_reports_an_error(self):
        out = parse_codex_rollout(
            [{"type": "event_msg", "payload": {"type": "turn_aborted"}}]
        )
        assert out["error"] == "codex turn aborted"

    def test_records_that_are_not_about_the_turn_are_ignored(self):
        """A rollout carries more than this parser needs: `world_state` and
        `turn_context` have no payload dict, and `compacted` has one that means
        nothing here."""
        out = parse_codex_rollout(
            [
                {"type": "world_state"},
                {"type": "turn_context", "payload": None},
                {"type": "compacted", "payload": {"message": "..."}},
            ]
        )
        assert out["body"] == ""
        assert out["tool_counts"] == {}

    def test_the_last_real_assistant_text_is_kept_for_a_block_only_reply(self):
        out = parse_codex_rollout(
            [
                _assistant_text("checking the tests"),
                _assistant_text('<suggestions>["a"]</suggestions>'),
                _task_complete('<suggestions>["a"]</suggestions>'),
            ]
        )
        # The suggestions block is the protocol token, not something it said.
        assert out["last_assistant_text"] == "checking the tests"

    def test_task_complete_without_a_message_does_not_clobber_the_body(self):
        out = parse_codex_rollout([_task_complete("real"), _task_complete("")])
        assert out["body"] == "real"

    # -- the two tool-call streams ------------------------------------------
    #
    # A rollout reports one tool call twice: `item_completed` says what the
    # local executor finished, `response_item` says what the model asked for.
    # The item stream drops records, so it cannot be read on its own.

    def test_a_dropped_item_is_recovered_from_the_response_item(self):
        """The false zero: real exec calls, and the item stream reported none."""
        out = parse_codex_rollout(
            [
                _session_meta("t1"),
                _tool_call(call_id="call_a"),
                _tool_call(call_id="call_b"),
                _agent_message("done"),
            ]
        )
        assert out["tool_counts"] == {"exec": 2}

    def test_both_streams_reporting_one_call_counts_it_once(self):
        """The local executor mints its own id, so the two records never join.
        Summing them would double every call both streams did report."""
        out = parse_codex_rollout(
            [
                _tool_call(call_id="call_a"),
                _item("CommandExecution", id="exec-1", command="ls"),
                _tool_call(call_id="call_b"),
                _item("CommandExecution", id="exec-2", command="pwd"),
            ]
        )
        assert out["tool_counts"] == {"CommandExecution": 2}

    def test_only_the_calls_the_item_stream_missed_are_added(self):
        out = parse_codex_rollout(
            [
                _tool_call(call_id="call_a"),
                _item("CommandExecution", id="exec-1"),
                _tool_call(call_id="call_b"),
                _tool_call(call_id="call_c"),
            ]
        )
        # One of three calls arrived as an item; the other two are the shortfall.
        assert out["tool_counts"] == {"CommandExecution": 1, "exec": 2}

    def test_more_items_than_calls_keeps_the_item_count(self):
        """One unified `exec` call starts more than one command, so the item
        stream is the larger reading here and nothing is added to it."""
        out = parse_codex_rollout(
            [
                _tool_call(call_id="call_a"),
                _item("CommandExecution", id="exec-1"),
                _item("CommandExecution", id="exec-2"),
                _item("CommandExecution", id="exec-3"),
            ]
        )
        assert out["tool_counts"] == {"CommandExecution": 3}

    def test_a_call_matched_by_id_is_not_counted_twice(self):
        """An orchestration item carries the model's `call_id` as its own id,
        so that pair joins exactly and the call adds nothing."""
        out = parse_codex_rollout(
            [
                _tool_call(name="spawn_agent", call_id="call_x", kind="function_call"),
                _item("CollabAgentToolCall", id="call_x"),
            ]
        )
        assert out["tool_counts"] == {"CollabAgentToolCall": 1}

    def test_an_id_matched_call_does_not_absorb_an_unrelated_shortfall(self):
        """The joined pair must not cover for the exec call the item stream
        dropped; the two are different calls."""
        out = parse_codex_rollout(
            [
                _tool_call(name="spawn_agent", call_id="call_x", kind="function_call"),
                _item("CollabAgentToolCall", id="call_x"),
                _tool_call(call_id="call_y"),
            ]
        )
        assert out["tool_counts"] == {"CollabAgentToolCall": 1, "exec": 1}

    def test_a_tool_call_carrying_no_call_id_still_counts(self):
        out = parse_codex_rollout([_tool_call(name="apply_patch")])
        assert out["tool_counts"] == {"apply_patch": 1}

    def test_an_unnamed_tool_call_is_counted_under_its_record_type(self):
        """A `local_shell_call` names the tool in its type, not in a `name`."""
        out = parse_codex_rollout(
            [{"type": "response_item", "payload": {"type": "local_shell_call"}}]
        )
        assert out["tool_counts"] == {"local_shell_call": 1}

    def test_a_response_item_that_is_not_a_tool_call_is_ignored(self):
        out = parse_codex_rollout(
            [
                {"type": "response_item", "payload": {"type": "function_call_output"}},
                {"type": "response_item", "payload": {"type": "reasoning"}},
            ]
        )
        assert out["tool_counts"] == {}


class TestReadRollout:
    def test_reading_starts_where_the_last_read_stopped(self, tmp_path: Path):
        """A resumed thread's rollout already holds every earlier turn."""
        path = tmp_path / "rollout.jsonl"
        path.write_text(_rollout_text(_task_complete("old turn")))
        offset = path.stat().st_size
        with path.open("a") as handle:
            handle.write(_rollout_text(_task_complete("this turn")))

        records, new_offset = read_rollout(path, offset)

        assert parse_codex_rollout(records)["body"] == "this turn"
        assert new_offset == path.stat().st_size

    def test_a_half_written_record_is_left_for_the_next_read(self, tmp_path: Path):
        """The follower polls a file codex is still writing."""
        path = tmp_path / "rollout.jsonl"
        path.write_text(_rollout_text(_task_complete("done")) + '{"type": "event_')

        records, offset = read_rollout(path, 0)

        assert len(records) == 1
        assert offset < path.stat().st_size

        # The rest of the line lands, and the next read picks it up whole.
        with path.open("a") as handle:
            handle.write('msg", "payload": {"type": "turn_aborted"}}\n')
        more, _ = read_rollout(path, offset)
        assert parse_codex_rollout(more)["error"] == "codex turn aborted"

    def test_malformed_lines_are_skipped(self, tmp_path: Path):
        path = tmp_path / "rollout.jsonl"
        path.write_text(
            _rollout_text(_session_meta("t1"))
            + "not-json\n"
            + _rollout_text(_task_complete("ok"))
        )
        records, _ = read_rollout(path, 0)
        out = parse_codex_rollout(records)
        assert out["thread_id"] == "t1"
        assert out["body"] == "ok"

    def test_a_missing_file_reads_as_nothing(self, tmp_path: Path):
        records, offset = read_rollout(tmp_path / "never-written.jsonl", 0)
        assert records == []
        assert offset == 0


# ---------------------------------------------------------------------------
# _run_codex_exec
# ---------------------------------------------------------------------------


def _exec_proc(returncode: int, stdout: bytes = b"", stderr: bytes = b""):
    proc = MagicMock()
    proc.returncode = returncode
    proc.communicate = AsyncMock(return_value=(stdout, stderr))
    return proc


async def _run_exec(
    proc,
    tmp_path: Path,
    *,
    records: tuple[dict, ...] = (),
    kill: AsyncMock | None = None,
    rollout: Path | None = None,
    interactive: list[str] | None = None,
):
    """Drive `_run_codex_exec` against a fake process and a fixture rollout.

    The rollout is what the turn is read from now, so a test states its records
    rather than a stdout stream. `rollout` lets a test own the file and append to
    it while the run is in flight.
    """
    path = rollout if rollout is not None else tmp_path / "rollout.jsonl"
    if records:
        path.write_text(_rollout_text(*records))
    with (
        patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
        patch.object(codex_mod.agent, "track_agent_process"),
        patch.object(codex_mod.agent, "_kill_process_tree", kill or AsyncMock()),
        patch.object(
            codex_mod.transcript,
            "_find_codex_rollout_by_cwd",
            lambda _cwd, **_kw: path if path.exists() else None,
        ),
    ):
        return await codex_mod._run_codex_exec(
            tmp_path,
            ["codex", "exec", "prompt"],
            timeout=None,
            interactive=interactive,
        )


def _stream(data: bytes = b"", *, eof: bool = True) -> asyncio.StreamReader:
    """A real StreamReader — `communicate_capped` isinstance-checks for one.

    `eof=False` models a codex that has written everything but never exits, so
    its stdout pipe stays open (in the wild, held by a surviving
    `codex-code-mode-host` child). Reads block there until something feeds EOF.
    """
    stream = asyncio.StreamReader()
    if data:
        stream.feed_data(data)
    if eof:
        stream.feed_eof()
    return stream


def _streamed_proc(returncode: int, stdout: asyncio.StreamReader, stderr=None):
    proc = MagicMock()
    proc.returncode = returncode
    proc.stdout = stdout
    proc.stderr = stderr if stderr is not None else _stream()
    proc.wait = AsyncMock(return_value=returncode)
    return proc


class TestRolloutFollower:
    """The turn's live view: progress out, completion noticed."""

    def _follower(self, tmp_path: Path, emit=None):
        path = tmp_path / "rollout.jsonl"
        path.write_text("")
        follower = codex_mod._RolloutFollower(tmp_path, None, emit)
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: path
        ):
            follower._drain()
        return follower, path

    def test_commentary_is_relayed_but_the_closing_reply_is_not(self, tmp_path: Path):
        """The reply is delivered as the turn's answer; relaying it would double it."""
        relayed: list[str] = []
        follower, path = self._follower(tmp_path, relayed.append)
        path.write_text(
            _rollout_text(
                _agent_message("looking at the tests now", phase="commentary"),
                _agent_message("all green", phase="final_answer"),
            )
        )
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: path
        ):
            follower._drain()

        assert relayed == ["looking at the tests now"]

    def test_task_complete_marks_the_turn_finished(self, tmp_path: Path):
        follower, path = self._follower(tmp_path)
        assert not follower.turn_completed.is_set()
        path.write_text(_rollout_text(_task_complete("done")))
        follower._drain()

        assert follower.turn_completed.is_set()

    def test_a_broken_frontend_does_not_abort_the_turn(self, tmp_path: Path):
        def explode(_text: str) -> None:
            raise RuntimeError("frontend is down")

        follower, path = self._follower(tmp_path, explode)
        path.write_text(_rollout_text(_agent_message("narration", phase="commentary")))
        follower._drain()  # must not raise

        assert follower.records

    def test_a_resumed_thread_starts_after_what_is_already_there(self, tmp_path: Path):
        path = tmp_path / "rollout.jsonl"
        path.write_text(_rollout_text(_task_complete("an earlier turn")))
        with patch.object(codex_mod.transcript, "_find_codex_rollout", lambda _t: path):
            follower = codex_mod._RolloutFollower(tmp_path, "t1", None)
        with path.open("a") as handle:
            handle.write(_rollout_text(_task_complete("this turn")))
        follower._drain()

        assert parse_codex_rollout(follower.records)["body"] == "this turn"


class TestHungCodexIsKilled:
    """codex can finish a turn and then never exit. Don't wait for it."""

    async def test_hang_after_the_turn_is_killed_and_reply_delivered(
        self, tmp_path: Path, monkeypatch, caplog
    ):
        monkeypatch.setattr(codex_mod, "POST_TURN_EXIT_GRACE", 0.05)
        monkeypatch.setattr(codex_mod, "ROLLOUT_POLL_S", 0.01)
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(
            _rollout_text(
                _session_meta("t1"),
                _agent_message("PR #804 is merged."),
                _task_complete("PR #804 is merged."),
            )
        )
        stdout = _stream(eof=False)
        stderr = _stream(eof=False)
        proc = _streamed_proc(-9, stdout, stderr)

        # The real _kill_process_tree closes the pipes, which is what lets the
        # readers finally see EOF; the fake has to do the same.
        def release(*_args):
            stdout.feed_eof()
            stderr.feed_eof()

        kill = AsyncMock(side_effect=release)

        with caplog.at_level(logging.WARNING):
            out = await asyncio.wait_for(
                _run_exec(proc, tmp_path, kill=kill, rollout=rollout), timeout=5
            )

        assert out["body"] == "PR #804 is merged."
        assert out["completed"] is True
        assert kill.await_count >= 1
        assert "silent for" in caplog.text

    async def test_no_kill_when_codex_exits_on_its_own(
        self, tmp_path: Path, monkeypatch
    ):
        monkeypatch.setattr(codex_mod, "ROLLOUT_POLL_S", 0.01)
        proc = _streamed_proc(0, _stream())
        kill = AsyncMock()
        out = await asyncio.wait_for(
            _run_exec(
                proc,
                tmp_path,
                records=(_agent_message("done"), _task_complete("done")),
                kill=kill,
            ),
            timeout=5,
        )
        assert out["body"] == "done"
        # Only the unconditional `finally` teardown, never the watchdog.
        assert kill.await_count == 1

    async def test_grace_rearms_while_output_keeps_coming(
        self, tmp_path: Path, monkeypatch
    ):
        """A second turn in one exec (auto-compaction) must not be cut short."""
        monkeypatch.setattr(codex_mod, "POST_TURN_EXIT_GRACE", 0.4)
        monkeypatch.setattr(codex_mod, "ROLLOUT_POLL_S", 0.01)
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(_rollout_text(_task_complete("first")))
        stdout = _stream(eof=False)
        proc = _streamed_proc(0, stdout)

        async def second_turn():
            # Well inside the grace, so the timer keeps re-arming.
            await asyncio.sleep(0.1)
            with rollout.open("a") as handle:
                handle.write(_rollout_text(_item("CommandExecution")))
            await asyncio.sleep(0.1)
            with rollout.open("a") as handle:
                handle.write(_rollout_text(_task_complete("second")))
            await asyncio.sleep(0.1)
            stdout.feed_eof()

        kill = AsyncMock()
        feeder = asyncio.create_task(second_turn())
        out = await asyncio.wait_for(
            _run_exec(proc, tmp_path, kill=kill, rollout=rollout), timeout=5
        )
        await feeder
        assert out["body"] == "second"
        assert kill.await_count == 1  # teardown only — the watchdog never fired


class TestRunCodexExec:
    async def test_nonzero_exit_after_completed_turn_still_returns_body(
        self, tmp_path: Path, caplog
    ):
        """codex can deadlock at exit with its reply already written; the turn is
        finished, so the reply must survive being killed."""
        proc = _exec_proc(-9, stderr=b"ERROR codex_core::tools::router: stale noise")
        with caplog.at_level(logging.WARNING):
            out = await _run_exec(
                proc,
                tmp_path,
                records=(
                    _session_meta("t1"),
                    _agent_message("PR #804 is merged."),
                    _task_complete("PR #804 is merged."),
                ),
            )
        assert out["body"] == "PR #804 is merged."
        assert out["thread_id"] == "t1"
        # The deadlock is un-root-caused upstream; stderr is the only artifact
        # that can explain a given instance, so it has to reach the log.
        assert "codex_core::tools::router" in caplog.text

    async def test_nonzero_exit_mid_turn_raises_instead_of_shipping_a_fragment(
        self, tmp_path: Path
    ):
        """A turn killed mid-work leaves an intermediate message that looks
        exactly like a final answer. Without task_complete it is not one, and
        delivering it would be a silently wrong reply."""
        proc = _exec_proc(-9, stderr=b"killed mid-turn")
        with pytest.raises(RuntimeError, match="killed mid-turn"):
            await _run_exec(
                proc,
                tmp_path,
                records=(
                    _session_meta("t1"),
                    _agent_message("Let me check the tests first"),
                ),
            )

    async def test_nonzero_exit_after_completed_turn_without_body_raises(
        self, tmp_path: Path
    ):
        """A finished turn with nothing to say is not a reply worth delivering."""
        proc = _exec_proc(-9, stderr=b"empty turn")
        with pytest.raises(RuntimeError, match="empty turn"):
            await _run_exec(proc, tmp_path, records=(_task_complete(""),))

    async def test_nonzero_exit_without_body_raises_stderr(self, tmp_path: Path):
        proc = _exec_proc(1, stderr=b"codex: command not found")
        with pytest.raises(RuntimeError, match="command not found"):
            await _run_exec(proc, tmp_path)

    async def test_nonzero_exit_without_body_or_stderr_raises_exit_code(
        self, tmp_path: Path
    ):
        proc = _exec_proc(-15)
        with pytest.raises(RuntimeError, match="Exit code -15"):
            await _run_exec(proc, tmp_path)

    async def test_turn_aborted_raises_even_with_a_body(self, tmp_path: Path):
        """An abort is terminal: a partial body must not mask it."""
        proc = _exec_proc(0)
        with pytest.raises(RuntimeError, match="context exhausted"):
            await _run_exec(
                proc,
                tmp_path,
                records=(_agent_message("partial"), _turn_aborted("context exhausted")),
            )

    async def test_turn_aborted_wins_over_stderr_on_nonzero_exit(self, tmp_path: Path):
        proc = _exec_proc(1, stderr=b"noisy teardown")
        with pytest.raises(RuntimeError, match="rate limited"):
            await _run_exec(proc, tmp_path, records=(_turn_aborted("rate limited"),))

    async def test_authentication_failure_stops_before_nudge(self, tmp_path: Path):
        proc = _exec_proc(0)
        private_detail = "401 Unauthorized: rejected private credential"
        with pytest.raises(codex_mod.agent.AgentTurnError) as raised:
            await _run_exec(
                proc,
                tmp_path,
                records=(_task_complete(error={"message": private_detail}),),
            )
        assert "private credential" not in str(raised.value)
        assert "authentication (401)" in raised.value.public_message

    async def test_access_denial_has_a_safe_message(self, tmp_path: Path):
        proc = _exec_proc(0)
        with pytest.raises(codex_mod.agent.AgentTurnError) as raised:
            await _run_exec(
                proc,
                tmp_path,
                records=(_task_complete(error={"message": "403 Forbidden"}),),
            )
        assert "access (403)" in raised.value.public_message

    async def test_clean_exit_returns_parsed(self, tmp_path: Path):
        proc = _exec_proc(0)
        out = await _run_exec(proc, tmp_path, records=(_task_complete("done"),))
        assert out["body"] == "done"

    @pytest.mark.parametrize("aborted", [False, True])
    @pytest.mark.parametrize(
        "detail",
        [
            "Selected model is at capacity. Please try a different model.",
            "SELECTED MODEL IS AT CAPACITY. private provider detail",
        ],
    )
    async def test_capacity_failure_has_an_actionable_safe_message(
        self, tmp_path: Path, aborted: bool, detail: str
    ):
        record = (
            _turn_aborted(detail)
            if aborted
            else _task_complete("partial", error={"message": detail})
        )
        with pytest.raises(codex_mod.agent.AgentTurnError) as raised:
            await _run_exec(
                _exec_proc(1),
                tmp_path,
                records=(_agent_message("partial"), record),
            )
        assert str(raised.value) == "Codex selected model is at capacity"
        assert raised.value.public_message == (
            "The selected model is at capacity, so this request stopped "
            "without a final answer. Try again shortly, or ask me to use "
            "a different model."
        )
        assert "partial" not in raised.value.public_message
        assert "private provider detail" not in raised.value.public_message


# ---------------------------------------------------------------------------
# CodexBackend.run
# ---------------------------------------------------------------------------


def _success_result(
    thread_id: str | None = "thread-1",
    body: str = "hello",
    last_assistant_text: str = "",
    input_tokens: int = 100,
    cached: int = 20,
    cache_write: int = 0,
    output_tokens: int = 10,
    reasoning_tokens: int = 5,
    tool_counts: dict | None = None,
) -> dict:
    return {
        "thread_id": thread_id,
        "body": body,
        "last_assistant_text": last_assistant_text,
        "usage": {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "cache_write_input_tokens": cache_write,
            "output_tokens": output_tokens,
            "reasoning_output_tokens": reasoning_tokens,
        },
        "error": None,
        "tool_counts": tool_counts or {},
    }


class TestCodexBackendRun:
    async def test_first_call_starts_fresh_thread_and_persists(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(thread_id="codex-thread-xyz"),
        ) as mock:
            resp = await CodexBackend().run(
                workspace, "our-session-1", "hi", "telegram"
            )

        cmd = mock.call_args[0][1]
        # No `resume` subcommand on first call.
        assert "resume" not in cmd
        # The mapping is daemon-owned and workspace-bound, not agent-writable.
        mapping = codex_mod.codex_state.mapping_path(workspace, "our-session-1")
        record = json.loads(mapping.read_text())
        assert record["thread_id"] == "codex-thread-xyz"
        assert not (workspace / ".codex_sessions").exists()
        assert resp.body == "hello"

    async def test_killed_first_turn_still_delivers_reply_and_persists_thread(
        self, tmp_path: Path
    ):
        """The whole point of the non-zero-exit path, end to end: a turn that
        finished and then died reaches the caller as an ordinary Response, its
        thread survives for the next turn, and its tokens are still counted.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(
            _rollout_text(
                _session_meta("codex-thread-killed"),
                _agent_message("PR #804 is merged."),
                _token_count(input_tokens=100, output_tokens=5),
                _task_complete("PR #804 is merged."),
            )
        )
        proc = _exec_proc(-9, stderr=b"stale teardown noise")
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
            patch.object(codex_mod.agent, "track_agent_process"),
            patch.object(codex_mod.agent, "_kill_process_tree", AsyncMock()),
            patch.object(
                codex_mod.transcript,
                "_find_codex_rollout_by_cwd",
                lambda _cwd, **_kw: rollout,
            ),
        ):
            resp = await CodexBackend().run(
                workspace, "killed-session", "hi", "telegram"
            )

        assert resp.body == "PR #804 is merged."
        # task_complete gates delivery, and the rollout's token_count keeps the
        # fallback count honest instead of billing the turn as free.
        assert resp.tokens_in == 100
        assert resp.tokens_out == 5
        mapping = codex_mod.codex_state.mapping_path(workspace, "killed-session")
        assert json.loads(mapping.read_text())["thread_id"] == "codex-thread-killed"

    async def test_second_call_resumes_persisted_thread(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        mapping = _write_mapping(workspace, "our-session-1", "existing-thread")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(thread_id="should-be-ignored"),
        ) as mock:
            await CodexBackend().run(
                workspace, "our-session-1", "follow-up", "telegram"
            )

        cmd = mock.call_args[0][1]
        # Resume subcommand present with the persisted thread id.
        assert "resume" in cmd
        idx = cmd.index("resume")
        assert cmd[idx + 1] == "existing-thread"
        # Mapping unchanged (we do not overwrite on resume).
        assert json.loads(mapping.read_text())["thread_id"] == "existing-thread"

    async def test_a_thread_with_no_rollout_left_starts_again(self, tmp_path: Path):
        """codex answers `resume` on a rollout it cannot find with "no rollout found
        for thread id", which fails the whole turn. A mapping naming a thread nothing
        can resume is dead, so it goes and the turn starts a new one -- forgetful
        rather than broken. The system prompt comes back with it, because the new
        thread has no persisted history holding it."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        codex_mod.codex_state.write_thread_id(workspace, "sess-dead", "vanished-thread")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(thread_id="a-fresh-thread"),
        ) as mock:
            await CodexBackend().run(workspace, "sess-dead", "follow-up", "telegram")

        cmd = mock.call_args[0][1]
        assert "resume" not in cmd
        assert "You are Claude" in cmd[-1] or "---" in cmd[-1]
        # The dead mapping is replaced by the thread codex actually started, so a
        # later turn resumes something that exists.
        assert (
            codex_mod.codex_state.read_thread_id(workspace, "sess-dead")
            == "a-fresh-thread"
        )

    async def test_a_rollout_left_in_the_shared_tree_is_adopted(
        self, tmp_path: Path, scoped_sessions
    ):
        """The upgrade path for the session boundary. The thread was started while
        every rollout went to the shared tree; scoping moves the home codex reads,
        so the rollout is copied across and the conversation survives the flip."""
        from claude_on_the_fly import envfile

        workspace = tmp_path / "ws"
        workspace.mkdir()
        origin = _write_rollout("older-thread", envfile.codex_home())
        codex_mod.codex_state.write_thread_id(workspace, "sess-flip", "older-thread")
        home = codex_mod.codex_state.home_dir(workspace)
        assert not any(home.glob("sessions/**/*.jsonl"))

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess-flip", "follow-up", "telegram")

        cmd = mock.call_args[0][1]
        assert cmd[cmd.index("resume") + 1] == "older-thread"
        adopted = home / "sessions/2026/08/14" / origin.name
        assert adopted.read_text() == "{}\n"
        # The original stays: the daemon reads it for token and model lookups, and
        # an operator who turns the boundary back off needs it there.
        assert origin.is_file()

    async def test_no_launcher_omits_ollama_prefix(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess", "hi", "telegram")

        cmd = mock.call_args[0][1]
        assert cmd[0] == "codex"
        assert cmd[1] == "exec"
        assert "ollama" not in cmd

    async def test_launcher_prepends_ollama_prefix(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher).run(
                workspace, "sess", "hi", "telegram"
            )

        cmd = mock.call_args[0][1]
        assert cmd[:7] == [
            "ollama",
            "launch",
            "codex",
            "--model",
            "deepseek-v4-flash:cloud",
            "--yes",
            "--",
        ]
        # The codex binary is NOT repeated after `--`; first real arg is `exec`.
        assert cmd[7] == "exec"
        assert "codex" not in cmd[7:], "redundant codex binary in launcher cmd"

    async def test_launcher_drops_codex_model_flag(self, tmp_path: Path, monkeypatch):
        """With a launcher, codex's own -m must be omitted (ollama overrides it)."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        monkeypatch.setenv("CODEX_MODEL", "o3")  # would normally inject -m o3
        launcher = OllamaLauncher(model="qwen3.6:latest")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher).run(
                workspace, "sess", "hi", "telegram"
            )

        cmd = mock.call_args[0][1]
        assert "-m" not in cmd
        assert "o3" not in cmd

    async def test_effort_config_only_under_launcher(self, tmp_path, monkeypatch):
        """OLLAMA_EFFORT belongs to the mode that swapped the model out. It must
        not leak into native argv, which has a key of its own."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        monkeypatch.setenv("OLLAMA_EFFORT", "high")
        monkeypatch.delenv("CODEX_EFFORT", raising=False)
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess", "hi", "telegram")
        assert "-c" not in mock.call_args[0][1]

    async def test_native_effort_from_the_resolved_effort(self, tmp_path):
        """A resolved effort reaches native argv, so an operator can override
        effort for cotf's own spawns without touching ~/.codex/config.toml."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(effort="xhigh").run(workspace, "sess", "hi", "telegram")
        assert 'model_reasoning_effort="xhigh"' in mock.call_args[0][1]

    async def test_native_effort_omitted_when_its_key_is_unset(
        self, tmp_path, monkeypatch
    ):
        """Unset means "inherit": no override, so codex reads
        model_reasoning_effort from the operator's own config exactly as before."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        monkeypatch.delenv("CODEX_EFFORT", raising=False)
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess", "hi", "telegram")
        assert "-c" not in mock.call_args[0][1]

    async def test_resolved_effort_reaches_argv_under_a_launcher(self, tmp_path):
        """The resolver decides which effort a launcher run uses; the backend
        passes exactly what it was handed, with no second opinion."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher, effort="high").run(
                workspace, "sess", "hi", "telegram"
            )
        assert 'model_reasoning_effort="high"' in mock.call_args[0][1]

    async def test_native_effort_level_out_of_set_skipped(self, tmp_path, caplog):
        """A typo in config.yaml warns here rather than dying in codex's own
        config parse."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(effort="enormous").run(
                workspace, "sess", "hi", "telegram"
            )
        assert "-c" not in mock.call_args[0][1]
        assert "ignoring unknown effort 'enormous'" in caplog.text

    async def test_effort_config_under_launcher(self, tmp_path):
        """Ollama mode: effort is passed as a TOML-quoted -c override."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher, effort="high").run(
                workspace, "sess", "hi", "telegram"
            )
        cmd = mock.call_args[0][1]
        assert 'model_reasoning_effort="high"' in cmd

    async def test_effort_omitted_without_setting(self, tmp_path, monkeypatch):
        """Unset OLLAMA_EFFORT → no effort override even under the launcher."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        monkeypatch.delenv("OLLAMA_EFFORT", raising=False)
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher).run(
                workspace, "sess", "hi", "telegram"
            )
        assert not any("model_reasoning_effort" in a for a in mock.call_args[0][1])

    async def test_effort_level_not_in_codex_set_skipped(self, tmp_path, caplog):
        """A level neither CLI accepts must be skipped rather than handed to
        codex's config parse, which would fail the spawn."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(launcher=launcher, effort="colossal").run(
                workspace, "sess", "hi", "telegram"
            )
        assert not any("model_reasoning_effort" in a for a in mock.call_args[0][1])
        assert "ignoring unknown effort 'colossal'" in caplog.text

    async def test_max_is_a_codex_level_and_reaches_argv(self, tmp_path, caplog):
        """`max` is in codex's own catalog, so it must survive validation.

        It used to be treated as claude-only: the warning fired, the `-c` was
        dropped, and the turn silently inherited ~/.codex/config.toml's level.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(effort="max").run(workspace, "sess", "hi", "telegram")
        assert 'model_reasoning_effort="max"' in mock.call_args[0][1]
        assert "ignoring unknown effort" not in caplog.text

    async def test_ultra_is_a_codex_level_too(self, tmp_path, caplog):
        """`ultra` sits above max for gpt-5.6-sol and gpt-5.6-terra."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(effort="ultra").run(workspace, "sess", "hi", "telegram")
        assert 'model_reasoning_effort="ultra"' in mock.call_args[0][1]
        assert "ignoring unknown effort" not in caplog.text

    async def test_native_with_codex_model_injects_m_flag(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend(model="gpt-4.1").run(workspace, "sess", "hi", "telegram")

        cmd = mock.call_args[0][1]
        m_idx = cmd.index("-m")
        assert cmd[m_idx + 1] == "gpt-4.1"

    async def test_command_includes_yolo_and_skip_git(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess", "hi", "telegram")

        cmd = mock.call_args[0][1]
        assert "--yolo" in cmd
        assert "--skip-git-repo-check" in cmd
        # No --json: it would render JSONL into the terminal the mirror shows,
        # and the rollout already carries everything it put on stdout.
        assert "--json" not in cmd

    async def test_a_lean_turn_sends_only_the_lean_prompt(
        self, tmp_path: Path, monkeypatch
    ):
        """codex has no switch for its built-in tools, so a lean turn drops only
        what cotf adds: the full system prompt and the earlier conversation."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        def no_handoff(*args, **kwargs):
            raise AssertionError("a lean turn carries no earlier conversation")

        monkeypatch.setattr(
            "claude_on_the_fly.transcript.prepend_latest_handoff", no_handoff
        )
        with (
            agent.lean_turn(),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend().run(workspace, "sess", "PING", "slack")

        assert mock.call_args[0][1][-1] == (
            f"{agent.LEAN_SYSTEM_PROMPT}\n\n---\n\nPING"
        )

    async def test_a_lean_turn_disables_the_features_this_codex_knows(
        self, tmp_path: Path, monkeypatch
    ):
        """Measured on 0.179.0: 17,550 input tokens for PONG, 11,306 with these off.
        An unknown name stops codex with "Unknown feature flag", so a name an
        upgrade removed is left out rather than passed."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        known = frozenset({"multi_agent", "goals", "shell_tool"})

        async def features(binary):
            assert binary == ["codex"]
            return known

        monkeypatch.setattr(codex_mod, "_known_features", features)
        with (
            agent.lean_turn(),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend().run(workspace, "sess", "PING", "slack")

        cmd = mock.call_args[0][1]
        disabled = [cmd[i + 1] for i, arg in enumerate(cmd) if arg == "--disable"]
        assert disabled == ["multi_agent", "goals"]

    async def test_a_normal_turn_disables_nothing(self, tmp_path: Path, monkeypatch):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        async def features(binary):
            raise AssertionError("a normal turn does not probe features")

        monkeypatch.setattr(codex_mod, "_known_features", features)
        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(workspace, "sess", "hi", "slack")

        assert "--disable" not in mock.call_args[0][1]

    async def test_a_lean_turn_under_ollama_disables_nothing(
        self, tmp_path: Path, monkeypatch
    ):
        """Local tokens cost nothing, and probing through `ollama launch` could
        start a model."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        async def features(binary):
            raise AssertionError("no probe under a launcher")

        monkeypatch.setattr(codex_mod, "_known_features", features)
        with (
            agent.lean_turn(),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend(launcher=OllamaLauncher(model="qwen")).run(
                workspace, "sess", "PING", "slack"
            )

        assert "--disable" not in mock.call_args[0][1]

    async def test_system_prompt_prepended_to_user_prompt(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ) as mock:
            await CodexBackend().run(
                workspace, "sess", "USER_TEXT_TOKEN", "telegram", "hoss", "dm"
            )

        cmd = mock.call_args[0][1]
        # Composed prompt is the last argv element.
        composed = cmd[-1]
        assert "USER_TEXT_TOKEN" in composed
        assert not composed.startswith("\n")
        assert composed.endswith("USER_TEXT_TOKEN")

    async def test_jobs_platform_skips_handoff(self, tmp_path: Path):
        """A fresh scheduler fire must not inherit the prior fire's transcript."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with (
            patch(
                "claude_on_the_fly.transcript.prepend_latest_handoff",
            ) as handoff,
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ),
        ):
            await CodexBackend().run(workspace, "sess", "hi", "jobs")
        handoff.assert_not_called()

    async def test_tokens_in_does_not_double_count_cached(self, tmp_path: Path):
        """OpenAI's `cached_input_tokens` is a subset of `input_tokens`, so
        do not sum them like we do for Anthropic's cache_read field."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(input_tokens=200, cached=300),
        ):
            resp = await CodexBackend().run(workspace, "sess", "hi", "telegram")

        # input_tokens already includes the cached portion
        assert resp.tokens_in == 200

    async def test_tokens_in_uses_session_file_delta(self, tmp_path: Path):
        """Report the counts this exec appended, not codex stdout's figure.

        Codex writes each model call's own usage into the session file, so a
        turn's cost is the sum of the records it added. Subtracting two
        `total_token_usage` snapshots undercounted input by three orders of
        magnitude and went negative whenever a turn produced less output than
        the one before it.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _write_mapping(workspace, "sess-resume", "existing-thread")

        # One record existed before the exec; the exec appended one of its own.
        # Its own record is the answer, whatever the earlier turn happened to
        # cost -- note the earlier one is larger, which is what used to render
        # a negative.
        earlier = {
            "input_tokens": 26000,
            "output_tokens": 250,
            "reasoning_output_tokens": 0,
        }
        this_turn = {
            "input_tokens": 14000,
            "cached_input_tokens": 9000,
            "output_tokens": 150,
            "reasoning_output_tokens": 0,
        }

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_usage_events",
                side_effect=[[earlier], [earlier, this_turn]],
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                # stdout reports cumulative (the bug we're fixing) — ignored when
                # session-file delta is available.
                return_value=_success_result(
                    thread_id="existing-thread", input_tokens=26000
                ),
            ),
        ):
            resp = await CodexBackend().run(
                workspace, "sess-resume", "next turn", "telegram"
            )

        assert resp.tokens_in == 14000
        assert resp.cached_input_tokens == 9000
        assert resp.tokens_out == 150

    async def test_tokens_in_falls_back_to_stdout_when_no_session_data(
        self, tmp_path: Path
    ):
        """No prior turn (fresh thread) + post-exec session file unreachable:
        fall back to stdout usage. For a fresh thread, stdout = per-turn anyway."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_usage_events",
                return_value=[],
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(input_tokens=5000, output_tokens=50),
            ),
        ):
            resp = await CodexBackend().run(workspace, "sess-fresh", "hi", "telegram")

        assert resp.tokens_in == 5000
        assert resp.tokens_out == 50 + 5  # output + reasoning default of 5

    async def test_cost_uses_cache_buckets_from_stdout_usage(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        result = _success_result(
            input_tokens=200,
            cached=80,
            cache_write=20,
            output_tokens=40,
            reasoning_tokens=60,
        )

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_model",
                return_value="gpt-test",
            ),
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_usage_events",
                return_value=[],
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=result,
            ),
            patch(
                "claude_on_the_fly.backends.codex.pricing.cost_for",
                return_value=0.42,
            ) as cost_for,
        ):
            resp = await CodexBackend().run(workspace, "sess", "hi", "telegram")

        assert resp.cost == 0.42
        assert cost_for.call_args.args == ("gpt-test", 100, 100, 80, 20)

    async def test_cost_uses_cache_deltas_from_session_totals(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _write_mapping(workspace, "sess-resume", "existing-thread")
        earlier = {
            "input_tokens": 1000,
            "cached_input_tokens": 600,
            "cache_write_input_tokens": 100,
            "output_tokens": 100,
            "reasoning_output_tokens": 20,
        }
        this_turn = {
            "input_tokens": 200,
            "cached_input_tokens": 100,
            "cache_write_input_tokens": 50,
            "output_tokens": 40,
            "reasoning_output_tokens": 15,
        }

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_model",
                return_value="gpt-test",
            ),
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_usage_events",
                side_effect=[[earlier], [earlier, this_turn]],
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(thread_id="existing-thread"),
            ),
            patch(
                "claude_on_the_fly.backends.codex.pricing.cost_for",
                return_value=0.24,
            ) as cost_for,
        ):
            resp = await CodexBackend().run(
                workspace, "sess-resume", "next turn", "telegram"
            )

        assert resp.cost == 0.24
        assert cost_for.call_args.args == ("gpt-test", 50, 55, 100, 50)

    async def test_a_quieter_turn_after_a_loud_one_is_not_negative(
        self, tmp_path: Path
    ):
        """A turn that says less than the previous one still costs what it cost.

        Measured against codex 0.150.1: `total_token_usage` carries each call's
        own figures, not a running total, so subtracting consecutive snapshots
        rendered `↓-285` in chat on two of four consecutive resumes. Nothing
        about a short reply after a long one is unusual, so this is the common
        case rather than an edge one.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _write_mapping(workspace, "sess-resume", "existing-thread")
        loud = {
            "input_tokens": 17647,
            "output_tokens": 285,
            "reasoning_output_tokens": 5,
        }
        quiet = {
            "input_tokens": 17813,
            "output_tokens": 5,
            "reasoning_output_tokens": 0,
        }

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.extract_codex_usage_events",
                side_effect=[[loud], [loud, quiet]],
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(thread_id="existing-thread"),
            ),
        ):
            resp = await CodexBackend().run(
                workspace, "sess-resume", "next turn", "telegram"
            )

        assert resp.tokens_out == 5
        assert resp.tokens_in == 17813

    async def test_response_sums_output_and_reasoning_tokens(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(output_tokens=40, reasoning_tokens=60),
        ):
            resp = await CodexBackend().run(workspace, "sess", "hi", "telegram")

        assert resp.tokens_out == 100

    async def test_response_model_uses_launcher_when_set(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        launcher = OllamaLauncher(model="deepseek-v4-flash:cloud")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ):
            resp = await CodexBackend(launcher=launcher).run(
                workspace, "sess", "hi", "telegram"
            )

        assert resp.model == "deepseek-v4-flash:cloud"

    async def test_response_cost_is_zero(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(),
        ):
            resp = await CodexBackend().run(workspace, "sess", "hi", "telegram")

        assert resp.cost == 0

    async def test_response_propagates_tool_counts(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=_success_result(
                tool_counts={"command_execution": 3, "file_change": 1}
            ),
        ):
            resp = await CodexBackend().run(workspace, "sess", "hi", "telegram")

        assert resp.tool_counts == {"command_execution": 3, "file_change": 1}
        assert resp.skill_counts == {}


class TestCodexUsageAccounting:
    def test_a_turn_costs_the_sum_of_the_calls_it_made(self):
        """One exec can fan out to several model calls, and the turn's cost is
        all of them. Reading only the last record would undercount it."""
        calls = [
            {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7},
            {"input_tokens": 250, "cached_input_tokens": 90, "output_tokens": 3},
        ]

        assert codex_mod._usage_from_events(calls) == {
            "input_tokens": 350,
            "cached_input_tokens": 130,
            "cache_write_input_tokens": 0,
            "output_tokens": 10,
            "reasoning_output_tokens": 0,
        }

    def test_a_thread_with_no_records_costs_nothing(self):
        assert codex_mod._usage_from_events([]) == dict.fromkeys(
            codex_mod._CODEX_USAGE_FIELDS, 0
        )


# ---------------------------------------------------------------------------
# _merge_codex_results + nudge retry
# ---------------------------------------------------------------------------


class TestMergeCodexResults:
    def test_body_from_second(self):
        first = _success_result(body="")
        second = _success_result(body="final answer")
        merged = _merge_codex_results(first, second)
        assert merged["body"] == "final answer"

    def test_usage_summed(self):
        first = _success_result(
            input_tokens=100,
            cached=50,
            cache_write=12,
            output_tokens=10,
            reasoning_tokens=5,
        )
        second = _success_result(
            input_tokens=200,
            cached=30,
            cache_write=7,
            output_tokens=80,
            reasoning_tokens=20,
        )
        merged = _merge_codex_results(first, second)
        assert merged["usage"]["input_tokens"] == 300
        assert merged["usage"]["cached_input_tokens"] == 80
        assert merged["usage"]["cache_write_input_tokens"] == 19
        assert merged["usage"]["output_tokens"] == 90
        assert merged["usage"]["reasoning_output_tokens"] == 25

    def test_tool_counts_merged(self):
        first = _success_result(tool_counts={"command_execution": 2})
        second = _success_result(tool_counts={"command_execution": 1, "file_change": 3})
        merged = _merge_codex_results(first, second)
        assert merged["tool_counts"] == {"command_execution": 3, "file_change": 3}

    def test_thread_id_preserved_from_first(self):
        first = _success_result(thread_id="orig")
        second = _success_result(thread_id="ignored")
        merged = _merge_codex_results(first, second)
        assert merged["thread_id"] == "orig"


class TestCodexBackendNudgeRetry:
    async def test_empty_body_triggers_nudge_retry(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(thread_id="t1", body="")
        retry = _success_result(thread_id="t1", body="real answer")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[first, retry],
        ) as mock:
            resp = await CodexBackend().run(workspace, "sess-x", "hi", "telegram")

        assert mock.await_count == 2
        # The retry must be a `resume` with the nudge prompt.
        retry_cmd = mock.call_args_list[1][0][1]
        assert "resume" in retry_cmd
        idx = retry_cmd.index("resume")
        assert retry_cmd[idx + 1] == "t1"
        assert NUDGE_PROMPT in retry_cmd
        assert resp.body == "real answer"

    async def test_a_suggestions_only_body_is_not_retried(self, tmp_path: Path):
        """A well-formed <suggestions> block means the turn reached the end of
        its instructions and chose to say nothing — an unattended router told
        not to reply. That is a completed turn, not a dead one, so it is passed
        through for the orchestrator to strip rather than nudged: the retry
        re-asks a question the turn already answered."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        only_block = _success_result(
            thread_id="t1", body='<suggestions>["x?"]</suggestions>'
        )

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[only_block],
        ) as mock:
            resp = await CodexBackend().run(
                workspace,
                "sess-x",
                "hi",
                "telegram",
                nudge_prompt="nudge with template",
            )

        assert mock.await_count == 1
        # Handed on verbatim; the orchestrator owns the placeholder.
        assert resp.body == '<suggestions>["x?"]</suggestions>'

    async def test_a_block_only_body_falls_back_to_the_last_real_text(
        self,
        tmp_path: Path,
    ):
        """A turn that ends with only a <suggestions> block did say something
        earlier: the block is the protocol token, not a reply. The last real
        text replaces it so the user sees the answer instead of the
        orchestrator's placeholder — still without a second billed turn."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        only_block = _success_result(
            thread_id="t1",
            body='<suggestions>["x?"]</suggestions>',
            last_assistant_text="the real summary",
        )

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[only_block],
        ) as mock:
            resp = await CodexBackend().run(
                workspace,
                "sess-x",
                "hi",
                "telegram",
                nudge_prompt="nudge with template",
            )

        assert mock.await_count == 1
        assert resp.body == "the real summary"

    async def test_retry_accumulates_tokens_and_tools(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(
            thread_id="t1",
            body="",
            input_tokens=100,
            cached=20,
            output_tokens=5,
            reasoning_tokens=3,
            tool_counts={"command_execution": 1},
        )
        retry = _success_result(
            thread_id="t1",
            body="done",
            input_tokens=200,
            cached=10,
            output_tokens=15,
            reasoning_tokens=4,
            tool_counts={"command_execution": 2, "file_change": 1},
        )

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[first, retry],
        ):
            resp = await CodexBackend().run(workspace, "sess-y", "hi", "telegram")

        # cached_input_tokens is a subset of input_tokens for codex (OpenAI
        # semantics), so only input_tokens contributes to tokens_in.
        assert resp.tokens_in == 100 + 200
        assert resp.tokens_out == 5 + 3 + 15 + 4
        assert resp.tool_counts == {"command_execution": 3, "file_change": 1}

    async def test_non_empty_body_does_not_retry(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(body="all good")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=first,
        ) as mock:
            resp = await CodexBackend().run(workspace, "sess-z", "hi", "telegram")

        assert mock.await_count == 1
        assert resp.body == "all good"

    async def test_model_authentication_failure_is_not_nudged(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        failure = codex_mod.agent.AgentTurnError(
            "Codex model authentication rejected (401)", "Authentication failed."
        )
        with (
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                side_effect=failure,
            ) as mock,
            pytest.raises(codex_mod.agent.AgentTurnError),
        ):
            await CodexBackend().run(workspace, "sess-auth", "hi", "telegram")

        assert mock.await_count == 1

    async def test_empty_first_with_no_thread_id_returns_no_response(
        self, tmp_path: Path
    ):
        """If we can't recover a thread_id, we can't resume — bail with default."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(thread_id=None, body="")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            return_value=first,
        ) as mock:
            resp = await CodexBackend().run(workspace, "sess-q", "hi", "telegram")

        assert mock.await_count == 1  # no retry attempted
        assert resp.body == codex_mod.agent.EMPTY_REPLY_NOTICE

    async def test_whitespace_only_body_triggers_retry(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(thread_id="t1", body="   \n  ")
        retry = _success_result(thread_id="t1", body="real")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[first, retry],
        ) as mock:
            resp = await CodexBackend().run(workspace, "sess-w", "hi", "telegram")

        assert mock.await_count == 2
        assert resp.body == "real"

    async def test_retry_also_empty_returns_no_response(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        first = _success_result(thread_id="t1", body="")
        retry = _success_result(thread_id="t1", body="")

        with patch(
            "claude_on_the_fly.backends.codex._run_codex_exec",
            new_callable=AsyncMock,
            side_effect=[first, retry],
        ):
            resp = await CodexBackend().run(workspace, "sess-v", "hi", "telegram")

        assert resp.body == codex_mod.agent.EMPTY_REPLY_NOTICE


# ---------------------------------------------------------------------------
# Cross-backend transcript handoff
# ---------------------------------------------------------------------------


class TestCodexBackendHandoff:
    async def test_fresh_thread_injects_claude_handoff(self, tmp_path: Path):
        """When no codex state exists but claude has prior turns, prepend them."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        prior_turns = [
            Turn("user", "earlier question"),
            Turn("assistant", "earlier answer"),
        ]
        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.find_latest_prior_transcript",
                return_value=(prior_turns, "claude"),
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend().run(
                workspace, "sess-handoff", "CURRENT_USER_TEXT", "telegram"
            )

        composed = mock.call_args[0][1][-1]
        assert "[Prior conversation via claude" in composed
        assert "earlier question" in composed
        assert "earlier answer" in composed
        # User's current prompt is still there, and follows the handoff.
        assert composed.endswith("CURRENT_USER_TEXT")
        # System prompt and handoff appear in the right order.
        assert composed.index("[Prior conversation via claude") < composed.index(
            "CURRENT_USER_TEXT"
        )

    async def test_existing_thread_skips_handoff(self, tmp_path: Path):
        """Don't re-forward history when we're resuming an existing codex thread.
        Also confirms the system prompt is NOT prepended on resume: codex
        already has it from the first turn's persisted history, and re-sending
        it bloats input tokens by ~4.7KB per turn for nothing."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _write_mapping(workspace, "sess-resume", "existing-thread")

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.find_latest_prior_transcript"
            ) as mock_lookup,
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend().run(
                workspace, "sess-resume", "USER_TEXT_ONLY", "telegram"
            )

        # The lookup must not even be called when resuming an existing thread.
        mock_lookup.assert_not_called()
        composed = mock.call_args[0][1][-1]
        assert "[Prior conversation via claude" not in composed
        # System-prompt content (any of the FORMAT_HINTS) must NOT be present
        # on resume — the composed prompt should be exactly the user's text.
        assert composed == "USER_TEXT_ONLY"
        assert "Memory System" not in composed
        assert "Format responses" not in composed

    async def test_no_claude_history_no_handoff(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.find_latest_prior_transcript",
                return_value=None,
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            await CodexBackend().run(workspace, "sess-clean", "msg", "telegram")

        composed = mock.call_args[0][1][-1]
        assert "[Prior conversation" not in composed

    async def test_extractor_exception_falls_through_silently(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()

        with (
            patch(
                "claude_on_the_fly.backends.codex.transcript.find_latest_prior_transcript",
                side_effect=RuntimeError("boom"),
            ),
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(),
            ) as mock,
        ):
            resp = await CodexBackend().run(workspace, "sess-broken", "msg", "telegram")

        # Backend must not blow up — user keeps getting a reply.
        assert resp.body == "hello"
        composed = mock.call_args[0][1][-1]
        assert "[Prior conversation" not in composed


# ---------------------------------------------------------------------------
# get_backend routes to CodexBackend
# ---------------------------------------------------------------------------


class TestGetBackendCodex:
    def test_native_codex(self, clear_backend_env, monkeypatch):
        monkeypatch.setenv("AGENT_BACKEND", "codex")
        backend = get_backend()
        assert isinstance(backend, CodexBackend)
        assert backend.launcher is None

    def test_codex_ollama_mode(self, clear_backend_env, monkeypatch):
        monkeypatch.setenv("AGENT_BACKEND", "codex")
        monkeypatch.setenv("CODEX_MODE", "ollama")
        monkeypatch.setenv("OLLAMA_MODEL", "deepseek-v4-flash:cloud")
        backend = get_backend()
        assert isinstance(backend, CodexBackend)
        assert backend.launcher == OllamaLauncher(model="deepseek-v4-flash:cloud")

    def test_codex_ollama_without_model_raises(self, clear_backend_env, monkeypatch):
        monkeypatch.setenv("AGENT_BACKEND", "codex")
        monkeypatch.setenv("CODEX_MODE", "ollama")
        with pytest.raises(ValueError, match="OLLAMA_MODEL"):
            get_backend()

    def test_unknown_codex_mode_raises(self, clear_backend_env, monkeypatch):
        monkeypatch.setenv("AGENT_BACKEND", "codex")
        monkeypatch.setenv("CODEX_MODE", "voodoo")
        with pytest.raises(ValueError, match="voodoo"):
            get_backend()


class TestCodexBackendTakeoverCommand:
    def test_returns_resume_command_when_thread_mapping_exists(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "ws"
        session_uuid = "deadbeef-1234"
        thread_id = "thread-abc-xyz"
        _write_mapping(workspace, session_uuid, thread_id)

        cmd = CodexBackend().takeover_command(workspace, session_uuid)
        assert cmd == f"codex resume {thread_id}"

    def test_returns_none_when_no_mapping_file(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        assert CodexBackend().takeover_command(workspace, "missing-uuid") is None

    def test_returns_none_when_mapping_file_empty(self, tmp_path: Path) -> None:
        workspace = tmp_path / "ws"
        assert CodexBackend().takeover_command(workspace, "empty-uuid") is None


class TestCodexBackendSessionLogPath:
    def test_always_returns_none_for_now(self, tmp_path: Path) -> None:
        """Codex format isn't wired through the watch formatter — explicitly None."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        assert CodexBackend().session_log_path(workspace, "any-uuid") is None


class TestCodexSessionLogPath:
    """session_log_path maps our session_uuid -> codex thread id -> rollout."""

    def test_resolves_via_thread_mapping(self, codex_sessions_dir, tmp_path) -> None:
        ws = tmp_path / "ws"
        ws.mkdir()
        _write_mapping(ws, "our-uuid", "threadabc")
        rollout = codex_sessions_dir / "rollout-2026-06-06T10-00-00-threadabc.jsonl"
        rollout.write_text('{"id":"threadabc"}\n')

        assert CodexBackend().session_log_path(ws, "our-uuid") == rollout

    def test_none_without_mapping(self, codex_sessions_dir, tmp_path) -> None:
        assert CodexBackend().session_log_path(tmp_path / "ws", "missing") is None

    def test_none_when_mapping_empty(self, codex_sessions_dir, tmp_path) -> None:
        ws = tmp_path / "ws"
        assert CodexBackend().session_log_path(ws, "our-uuid") is None

    def test_resolves_live_by_cwd_before_mapping_written(
        self, codex_sessions_dir, tmp_path
    ) -> None:
        # First turn still running: no uuid->thread mapping yet, but codex is
        # writing a rollout that records the workspace cwd. Resolve via that so
        # the watch can tail live instead of waiting for the turn to finish.
        ws = tmp_path / "ws"
        day = codex_sessions_dir / "2026" / "06" / "06"
        day.mkdir(parents=True)
        rollout = day / "rollout-2026-06-06T10-00-00-threadlive.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(ws)}}) + "\n"
        )
        assert CodexBackend().session_log_path(ws, "uuid-no-mapping") == rollout

    def test_ignores_stale_rollout_for_cwd(self, codex_sessions_dir, tmp_path) -> None:
        # A rollout for this cwd but not recently written is a *past* session,
        # not the live one — don't resurface it as the live target.
        import os
        import time

        ws = tmp_path / "ws"
        day = codex_sessions_dir / "2026" / "06" / "06"
        day.mkdir(parents=True)
        rollout = day / "rollout-old-threadstale.jsonl"
        rollout.write_text(
            json.dumps({"type": "session_meta", "payload": {"cwd": str(ws)}}) + "\n"
        )
        old = time.time() - 3600
        os.utime(rollout, (old, old))
        assert CodexBackend().session_log_path(ws, "uuid-no-mapping") is None


# ---------------------------------------------------------------------------
# Custom-prompt expansion (codex exec doesn't expand /name itself)
# ---------------------------------------------------------------------------


class TestExpandCodexPrompt:
    def _prompt(self, tmp_path, name, body):
        prompts = tmp_path / "prompts"
        prompts.mkdir(exist_ok=True)
        (prompts / f"{name}.md").write_text(body)

    def test_non_slash_prompt_unchanged(self):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        assert _expand_codex_prompt("just a message") == "just a message"

    def test_unknown_prompt_unchanged(self, tmp_path, monkeypatch):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        assert _expand_codex_prompt("/nope") == "/nope"

    @pytest.mark.parametrize("invocation", ["absolute", "traversal"])
    def test_prompt_name_cannot_escape_prompt_directory(
        self, tmp_path, monkeypatch, invocation
    ):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        prompts = tmp_path / "prompts"
        prompts.mkdir()
        outside = tmp_path / "outside.md"
        outside.write_text("HOST_SECRET")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))

        if invocation == "absolute":
            prompt = "/" + str(outside.with_suffix(""))
        else:
            prompt = "/prompts/../outside"

        assert _expand_codex_prompt(prompt) == prompt

    def test_expands_body_strips_frontmatter_and_named_args(
        self, tmp_path, monkeypatch
    ):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        self._prompt(
            tmp_path,
            "draftpr",
            "---\ndescription: draft a PR\n---\nPR titled $PR_TITLE for $ARGUMENTS",
        )
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        out = _expand_codex_prompt('/draftpr FILES="a b" PR_TITLE="Add hero"')
        assert out == 'PR titled Add hero for FILES="a b" PR_TITLE="Add hero"'

    def test_positional_args_and_escape(self, tmp_path, monkeypatch):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        self._prompt(tmp_path, "greet", "Hi $1, you owe $$5. Rest: $2")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        assert (
            _expand_codex_prompt("/greet alice bob")
            == "Hi alice, you owe $5. Rest: bob"
        )

    def test_namespaced_invocation(self, tmp_path, monkeypatch):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        self._prompt(tmp_path, "x", "BODY")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        assert _expand_codex_prompt("/prompts:x") == "BODY"

    def test_missing_placeholders_become_empty(self, tmp_path, monkeypatch):
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        self._prompt(tmp_path, "p", "[$3][$NOPE]")
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        assert _expand_codex_prompt("/p only") == "[][]"


# ---------------------------------------------------------------------------
# Compaction
# ---------------------------------------------------------------------------


class TestCodexCompact:
    """Codex has no compaction *command* we can send: `thread/compact/start` is
    app-server only, and `/compact` typed as a prompt is acknowledged
    ("Context compacted.") while changing nothing — measured 45,730 → 46,357.
    What works is forcing codex's own pre-turn threshold via `-c`, then stopping
    codex once the compacted history is on disk and before the model runs.
    """

    def _wire(self, tmp_path: Path, *records: dict) -> Path:
        _write_mapping(tmp_path, "sid", "thread-1")
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(_rollout_text(_session_meta("thread-1"), *records))
        return rollout

    def _patches(self, rollout: Path | None, run_exec, tokens=(45_000, 258_400)):
        return (
            patch.object(
                codex_mod.transcript, "_find_codex_rollout", return_value=rollout
            ),
            patch.object(
                codex_mod.transcript, "extract_codex_prompt_tokens", return_value=tokens
            ),
            patch.object(codex_mod, "_run_codex_exec", run_exec),
            patch.object(codex_mod, "COMPACT_POLL_S", 0.01),
        )

    async def _compact(self, tmp_path, rollout, run_exec, **kwargs):
        first, second, third, fourth = self._patches(rollout, run_exec, **kwargs)
        with first, second, third, fourth:
            return await codex_mod.CodexBackend().compact(tmp_path, "sid")

    async def test_no_thread_yet_is_not_reported_as_unsupported(self, tmp_path):
        outcome = await codex_mod.CodexBackend().compact(tmp_path, "sid")
        assert outcome is not None, "None would claim codex cannot compact at all"
        assert outcome.ok is False
        assert "no session" in outcome.error

    async def test_a_missing_rollout_is_a_failure(self, tmp_path):
        _write_mapping(tmp_path, "sid", "thread-1")
        outcome = await self._compact(tmp_path, None, AsyncMock())
        assert outcome is not None and outcome.ok is False
        assert "rollout" in outcome.error

    async def test_stops_codex_once_the_compacted_history_is_written(self, tmp_path):
        """The rollout is written in stages, the way codex writes it. The run is
        cancelled at `turn_context`, before the trigger reaches the model, and
        the cancel is what reaps codex's process group."""
        rollout = self._wire(tmp_path, _task_complete("older turn"))
        cancelled = asyncio.Event()
        seen: dict = {}

        async def codex(_workspace, argv, **_kwargs):
            seen["argv"] = argv
            stages = (
                {"type": "compacted", "payload": {}},
                {"type": "event_msg", "payload": {"type": "token_count"}},
                {"type": "turn_context", "payload": {}},
            )
            try:
                for record in stages:
                    await asyncio.sleep(0.02)
                    with rollout.open("a") as handle:
                        handle.write(json.dumps(record) + "\n")
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        outcome = await self._compact(tmp_path, rollout, codex)

        assert cancelled.is_set()
        assert outcome is not None and outcome.ok is True
        assert outcome.pre_tokens == 45_000
        assert outcome.conversation_tokens_after is None
        argv = seen["argv"]
        assert f"model_auto_compact_token_limit={codex_mod.COMPACT_TOKEN_LIMIT}" in argv
        assert argv[-3:] == ["resume", "thread-1", codex_mod.COMPACT_TRIGGER_PROMPT]
        assert "/compact" not in argv

    async def test_a_run_that_never_compacts_is_stopped_before_the_model(
        self, tmp_path
    ):
        """If codex skips the compaction (the provider ignores the lowered limit,
        or the compaction fails), the next record is still the turn's
        `turn_context`. Stopping there keeps the trigger prompt away from the
        model, where it would otherwise run a whole turn in the chat's session."""
        rollout = self._wire(tmp_path, _task_complete("older turn"))
        cancelled = asyncio.Event()

        async def codex(_workspace, _argv, **_kwargs):
            try:
                await asyncio.sleep(0.02)
                with rollout.open("a") as handle:
                    handle.write(json.dumps({"type": "turn_context", "payload": {}}))
                    handle.write("\n")
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        outcome = await asyncio.wait_for(
            self._compact(tmp_path, rollout, codex), timeout=5
        )

        assert cancelled.is_set()
        assert outcome is not None and outcome.ok is False
        assert outcome.error == "codex did not compact the thread"

    async def test_an_older_compaction_in_the_thread_does_not_count(self, tmp_path):
        """Only records written after the run starts are this compaction's."""
        rollout = self._wire(
            tmp_path,
            {"type": "compacted", "payload": {}},
            {"type": "turn_context", "payload": {}},
        )
        outcome = await self._compact(
            tmp_path, rollout, AsyncMock(return_value={"body": "hi"})
        )
        assert outcome is not None and outcome.ok is False
        assert outcome.error == "codex did not compact the thread"
        assert outcome.pre_tokens == 45_000, "a failure keeps the count"

    async def test_a_run_that_compacted_and_exited_on_its_own_is_success(
        self, tmp_path
    ):
        rollout = self._wire(tmp_path)

        async def codex(*_args, **_kwargs):
            with rollout.open("a") as handle:
                handle.write(json.dumps({"type": "compacted", "payload": {}}) + "\n")
            return {}

        outcome = await self._compact(tmp_path, rollout, codex)
        assert outcome is not None and outcome.ok is True

    async def test_a_codex_error_propagates_to_the_turn_handler(self, tmp_path):
        """The error text is codex's stderr. Raising lets `_process` post its
        public message and record the failure, instead of the chat reading the
        raw narration as a compaction result."""
        rollout = self._wire(tmp_path)
        with pytest.raises(RuntimeError, match="Exit code 2"):
            await self._compact(
                tmp_path, rollout, AsyncMock(side_effect=RuntimeError("Exit code 2"))
            )

    async def test_an_error_after_the_compacted_record_is_still_success(self, tmp_path):
        rollout = self._wire(tmp_path)

        async def codex(*_args, **_kwargs):
            with rollout.open("a") as handle:
                handle.write(json.dumps({"type": "compacted", "payload": {}}) + "\n")
            raise RuntimeError("Exit code 1")

        outcome = await self._compact(tmp_path, rollout, codex)
        assert outcome is not None and outcome.ok is True

    async def test_no_timeout_from_the_frontend_gets_the_compaction_cap(self, tmp_path):
        """The chat frontends pass None, which means no deadline downstream; an
        unattended compaction that never settles would hold the chat."""
        rollout = self._wire(tmp_path)
        run_exec = AsyncMock(return_value={})
        first, second, third, fourth = self._patches(rollout, run_exec)
        with first, second, third, fourth:
            await codex_mod.CodexBackend().compact(tmp_path, "sid", timeout=None)
        assert run_exec.await_args.kwargs["timeout"] == agent.COMPACT_TIMEOUT

    async def test_unreadable_usage_does_not_block_the_compaction(self, tmp_path):
        """The count is only for the report; the `compacted` record decides."""
        rollout = self._wire(tmp_path)

        async def codex(*_args, **_kwargs):
            with rollout.open("a") as handle:
                handle.write(json.dumps({"type": "compacted", "payload": {}}) + "\n")
            return {}

        outcome = await self._compact(tmp_path, rollout, codex, tokens=None)
        assert outcome is not None and outcome.ok is True
        assert outcome.pre_tokens == 0

    async def test_cancelling_the_compaction_cancels_codex(self, tmp_path):
        """$stop cancels the caller; codex must not keep running behind it."""
        rollout = self._wire(tmp_path)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def codex(*_args, **_kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        first, second, third, fourth = self._patches(rollout, codex)
        with first, second, third, fourth:
            task = asyncio.create_task(
                codex_mod.CodexBackend().compact(tmp_path, "sid")
            )
            await started.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert cancelled.is_set()


# ---------------------------------------------------------------------------
# The exec wrapper
# ---------------------------------------------------------------------------


class TestCodexExec:
    """Everything the CLI can do wrong has to become a RuntimeError carrying the
    most specific detail available, because that string is what the user reads."""

    def _proc(self, stdout: bytes, stderr: bytes = b"", rc: int = 0):
        from unittest.mock import MagicMock

        proc = MagicMock()
        proc.returncode = rc
        proc.communicate = AsyncMock(return_value=(stdout, stderr))
        return proc

    async def _run(self, proc, *, records: tuple[dict, ...] = (), **kwargs):
        rollout = Path(tempfile.mkdtemp(prefix="cotf-rollout-")) / "rollout.jsonl"
        rollout.write_text(_rollout_text(*records))
        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch.object(codex_mod.agent, "_kill_process_tree", new_callable=AsyncMock),
            patch.object(
                codex_mod.transcript,
                "_find_codex_rollout_by_cwd",
                lambda _cwd, **_kw: rollout,
            ),
        ):
            return await codex_mod._run_codex_exec(
                Path("/tmp"), ["codex"], kwargs.get("timeout")
            )

    async def test_a_clean_run_returns_the_parsed_turn(self) -> None:
        parsed = await self._run(
            self._proc(b""),
            records=(_session_meta("t-1"), _task_complete("hi")),
        )
        assert parsed["thread_id"] == "t-1"
        assert parsed["body"] == "hi"

    async def test_a_timeout_names_the_limit(self) -> None:
        from unittest.mock import MagicMock

        proc = MagicMock()
        proc.returncode = None

        async def never(*_args, **_kwargs):
            import asyncio

            await asyncio.Event().wait()

        proc.communicate = never
        with pytest.raises(RuntimeError, match=r"timed out after 0\.01s"):
            await self._run(proc, timeout=0.01)

    async def test_cancellation_reaps_the_process_group(self) -> None:
        """Frontends cancel a live turn to implement $stop, and codex spawns tool
        subprocesses that must die with it rather than orphaning."""
        import asyncio
        from unittest.mock import MagicMock

        started = asyncio.Event()

        async def never_finishes():
            started.set()
            await asyncio.Event().wait()

        proc = MagicMock()
        proc.returncode = None
        proc.communicate = never_finishes

        with (
            patch("asyncio.create_subprocess_exec", return_value=proc),
            patch.object(
                codex_mod.agent, "_kill_process_tree", new_callable=AsyncMock
            ) as kill,
        ):
            task = asyncio.create_task(
                codex_mod._run_codex_exec(Path("/tmp"), ["codex"], None)
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        kill.assert_awaited_once_with(proc)

    async def test_a_turn_failure_wins_over_the_exit_code(self) -> None:
        """codex records the real reason in `turn_aborted`; the exit code is just
        a number, so the rollout's reason is the better error."""
        with pytest.raises(RuntimeError, match="model refused"):
            await self._run(
                self._proc(b"", b"exit 1 noise", rc=1),
                records=(_turn_aborted("model refused"),),
            )

    async def test_stderr_is_used_when_the_stream_says_nothing(self) -> None:
        with pytest.raises(RuntimeError, match="command not found"):
            await self._run(self._proc(b"", b"command not found: codex", rc=127))

    async def test_a_bare_exit_code_is_reported_when_nothing_else_is_available(
        self,
    ) -> None:
        with pytest.raises(RuntimeError, match="Exit code 3"):
            await self._run(self._proc(b"", b"", rc=3))

    async def test_a_turn_failure_on_a_zero_exit_still_raises(self) -> None:
        """codex can exit 0 having failed the turn, so the rollout has to be
        checked even on a clean exit or the user gets an empty reply and no
        reason."""
        with pytest.raises(RuntimeError, match="context overflow"):
            await self._run(
                self._proc(b"", rc=0), records=(_turn_aborted("context overflow"),)
            )


# ---------------------------------------------------------------------------
# Prompt expansion edge cases
# ---------------------------------------------------------------------------


class TestExpandCodexPromptFailures:
    def test_a_symlinked_prompt_pointing_outside_is_not_expanded(
        self, tmp_path, monkeypatch
    ):
        """The name has no slash and the file exists, so only comparing the
        *resolved* parent catches it. A link is how you escape a directory
        without a traversal sequence in the name."""
        from claude_on_the_fly.backends.codex import _expand_codex_prompt

        prompts = tmp_path / "prompts"
        prompts.mkdir()
        outside = tmp_path / "outside.md"
        outside.write_text("HOST_SECRET")
        (prompts / "sneaky.md").symlink_to(outside)
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))

        assert _expand_codex_prompt("/sneaky") == "/sneaky"

    def test_an_unresolvable_prompt_path_is_left_alone(
        self, tmp_path, monkeypatch, caplog
    ):
        """The traversal guard resolves both sides to compare them. If that
        resolution itself fails, the name cannot be proven to stay inside the
        prompts directory, so the text passes through unexpanded."""
        from claude_on_the_fly.backends import codex as codex_module

        monkeypatch.setenv("CODEX_HOME", str(tmp_path))

        def boom(self, *args, **kwargs):
            raise OSError("too many levels of symbolic links")

        monkeypatch.setattr(codex_module.Path, "resolve", boom)
        with caplog.at_level("WARNING"):
            assert codex_module._expand_codex_prompt("/review") == "/review"
        assert "cannot resolve prompt review" in caplog.text

    def test_a_template_that_cannot_be_read_leaves_the_prompt_alone(
        self, tmp_path, monkeypatch, caplog
    ):
        """Better to send the user's literal text than to swallow the turn."""
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        template = prompts / "review.md"
        template.write_text("---\n---\nReview $ARGUMENTS")

        def read_fails(self, *_args, **_kwargs):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "read_text", read_fails)
        with caplog.at_level("WARNING", logger="claude_on_the_fly.backends.codex"):
            assert codex_mod._expand_codex_prompt("/review diff") == "/review diff"
        assert "cannot read" in "\n".join(r.getMessage() for r in caplog.records)

    def test_a_bare_slash_is_not_a_command(self, tmp_path, monkeypatch):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        assert codex_mod._expand_codex_prompt("/ something") == "/ something"

    def test_unbalanced_quotes_fall_back_to_a_plain_split(self, tmp_path, monkeypatch):
        """shlex raises on an unterminated quote, and a user typing one mid-sentence
        should not lose the turn over it."""
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "ask.md").write_text("Q: $1")
        assert codex_mod._expand_codex_prompt("/ask what's \"up") == "Q: what's"


# ---------------------------------------------------------------------------
# Prompt listing failures
# ---------------------------------------------------------------------------


class TestCodexListSkillsFailures:
    async def test_an_unreadable_prompts_dir_yields_nothing(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        (tmp_path / "prompts").mkdir()

        def glob_fails(self, _pattern):
            raise OSError("permission denied")

        monkeypatch.setattr(Path, "glob", glob_fails)
        with caplog.at_level("WARNING", logger="claude_on_the_fly.backends.codex"):
            assert await CodexBackend().list_skills() == []
        assert "cannot read" in "\n".join(r.getMessage() for r in caplog.records)

    async def test_a_prompt_file_that_cannot_be_read_keeps_its_name(
        self, tmp_path, monkeypatch
    ):
        """The name is what the picker needs; the description is a nicety."""
        monkeypatch.setenv("CODEX_HOME", str(tmp_path))
        prompts = tmp_path / "prompts"
        prompts.mkdir()
        (prompts / "review.md").write_text("---\ndescription: Review it\n---\n")
        real_read = Path.read_text

        def read_fails(self, *args, **kwargs):
            if self.name == "review.md":
                raise OSError("permission denied")
            return real_read(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_fails)
        assert await CodexBackend().list_skills() == [("review", "")]


def test_blank_lines_in_the_rollout_are_skipped(tmp_path: Path):
    """Treating a blank line as a parse failure would log a warning per turn."""
    path = tmp_path / "rollout.jsonl"
    path.write_text(
        "\n"
        + _rollout_text(_session_meta("t-1"))
        + "\n   \n"
        + _rollout_text(_task_complete("hi"))
        + "\n"
    )
    parsed = parse_codex_rollout(read_rollout(path, 0)[0])
    assert parsed["thread_id"] == "t-1"
    assert parsed["body"] == "hi"
    assert parsed["error"] is None


class TestCodexContextReading:
    """The absolutes the auto-compact gate thresholds on. Codex reports them in the
    rollout rather than on stdout, so the reading is a second lookup and can be
    absent."""

    async def test_a_rollout_reading_reaches_the_response(self, tmp_path: Path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with (
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(thread_id="t-1"),
            ),
            patch.object(
                codex_mod.transcript,
                "extract_codex_prompt_tokens",
                return_value=(650_000, 1_000_000),
            ),
        ):
            resp = await CodexBackend().run(workspace, "s-1", "hi", "telegram")
        assert resp.context_tokens == 650_000
        assert resp.context_window_size == 1_000_000

    async def test_no_rollout_yet_leaves_the_reading_unset(self, tmp_path: Path):
        """None reads downstream as "no reading" rather than as an empty context, so
        a first turn cannot make a large session look small."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with (
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(thread_id="t-1"),
            ),
            patch.object(
                codex_mod.transcript, "extract_codex_prompt_tokens", return_value=None
            ),
        ):
            resp = await CodexBackend().run(workspace, "s-1", "hi", "telegram")
        assert resp.context_tokens is None
        assert resp.context_window_size is None

    async def test_a_window_of_zero_is_not_a_reading(self, tmp_path: Path):
        """Dividing by it would raise, and reporting 0 would read as a full window."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        with (
            patch(
                "claude_on_the_fly.backends.codex._run_codex_exec",
                new_callable=AsyncMock,
                return_value=_success_result(thread_id="t-1"),
            ),
            patch.object(
                codex_mod.transcript,
                "extract_codex_prompt_tokens",
                return_value=(100, 0),
            ),
        ):
            resp = await CodexBackend().run(workspace, "s-1", "hi", "telegram")
        assert resp.context_tokens is None


def test_the_agents_own_items_are_not_counted_as_tools():
    """Reasoning, the user's message and the agent's own reply are things the turn
    did, not tools it called. Counting one put a phantom tool in the footer."""
    out = parse_codex_rollout(
        [
            _item("Reasoning"),
            _item("UserMessage"),
            _item("ContextCompaction"),
            _agent_message("done"),
            _item("CommandExecution", command="ls"),
        ]
    )
    assert out["tool_counts"] == {"CommandExecution": 1}


class TestCodexHomeReachesEverySpawn:
    """Rollouts only land in the per-thread home if the child is actually told
    about it, and the chat frontend is not the only caller."""

    async def test_the_spawn_is_told_its_per_thread_codex_home(self, tmp_path):
        """Set on the child rather than published as a session override, because
        the jobs and cron daemons never open a session. A codex turn there would
        otherwise write its rollout into the shared tree the jail no longer grants,
        and then be refused the read back on resume."""
        proc = _exec_proc(0, b"")
        captured: dict = {}

        async def capture(*args, **kwargs):
            captured.update(kwargs)
            return proc

        with (
            patch("asyncio.create_subprocess_exec", capture),
            patch.object(codex_mod.agent, "track_agent_process"),
            patch.object(codex_mod.agent, "_kill_process_tree", AsyncMock()),
        ):
            await codex_mod._run_codex_exec(tmp_path, ["codex", "exec"], timeout=None)
        expected = codex_mod.codex_state.home_dir(tmp_path)
        assert captured["env"]["CODEX_HOME"] == str(expected)
        # And it exists, because on Linux the jail mounts it and an absent mount
        # source takes the whole turn down.
        assert (expected / "sessions").is_dir()


class TestCodexInAPane:
    """The hosted arm runs the interactive TUI, which never exits on its own."""

    @pytest.fixture(autouse=True)
    def _own_socket(self, monkeypatch):
        """A shallow panes root, held for the whole test.

        The socket address is global now rather than carried on the Pane, so
        patching it only while the pane is built left `alive` and `capture`
        addressing the real one. Shallow because pytest's own tmp_path spends the
        104-byte `sun_path` budget before tmux appends anything.
        """
        from claude_on_the_fly import tmux as tmux_mod

        root = Path(tempfile.mkdtemp(prefix="cotf-t-", dir="/tmp"))
        monkeypatch.setattr(tmux_mod, "panes_root", lambda: root)
        yield root
        shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def _pane(tmp_path: Path):
        from claude_on_the_fly import tmux as tmux_mod

        return tmux_mod.pane_for("cotf-job-panearm")

    @staticmethod
    def _follower(tmp_path: Path):
        return codex_mod._RolloutFollower(tmp_path, None, None)

    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
    async def test_the_turn_ends_when_the_rollout_says_so_not_when_the_tui_exits(
        self, tmp_path: Path
    ):
        """An interactive codex returns to its prompt and waits. Waiting for it to
        exit would spend the whole timeout on a finished turn."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        follower = self._follower(tmp_path)
        try:
            # Stands in for the TUI: draws, then sits there like codex does.
            task = asyncio.create_task(
                codex_mod._run_codex_in_pane(
                    pane,
                    ["/bin/sh", "-c", "echo TUI-IS-DRAWING; sleep 60"],
                    tmp_path,
                    {**os.environ, **pane.env},
                    follower,
                    timeout=30,
                )
            )
            await asyncio.sleep(2)
            assert tmux_mod.alive(pane) is True
            grid = tmux_mod.capture(pane) or ""
            assert "TUI-IS-DRAWING" in grid

            follower.turn_completed.set()
            returncode, detail = await asyncio.wait_for(task, timeout=10)
        finally:
            tmux_mod.kill(pane)

        assert returncode == 0
        assert detail == ""

    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
    async def test_a_tui_that_dies_before_finishing_reports_what_it_printed(
        self, tmp_path: Path
    ):
        """No exit code to read, so the tap is the only account of why."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        try:
            returncode, detail = await codex_mod._run_codex_in_pane(
                pane,
                ["/bin/sh", "-c", "echo boom-detail; exit 7"],
                tmp_path,
                {**os.environ, **pane.env},
                self._follower(tmp_path),
                timeout=30,
            )
        finally:
            tmux_mod.kill(pane)

        assert returncode == -1
        assert "boom-detail" in detail

    @pytest.mark.parametrize("recover_probe", [False, True])
    async def test_a_missed_pane_probe_does_not_discard_a_finishing_turn(
        self, tmp_path: Path, monkeypatch, recover_probe: bool
    ):
        """A failed has-session can precede the durable completion record."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        follower = self._follower(tmp_path)
        probes = 0
        drains = 0
        killed = []

        def alive(_pane):
            nonlocal probes
            probes += 1
            # Landing succeeds, then one liveness probe fails. Some failures
            # recover; others race the rollout writer after the pane exits.
            return probes == 1 or (recover_probe and probes > 2)

        def drain():
            nonlocal drains
            drains += 1
            if drains >= 3:
                follower.records.append(_task_complete("finished once"))
                follower.turn_completed.set()

        async def tick(_delay):
            # The real follower keeps reading while the pane probe retries.
            drain()

        ok = MagicMock()
        ok.returncode = 0
        ok.communicate = AsyncMock(return_value=(b"", b""))
        ok.wait = AsyncMock(return_value=0)
        monkeypatch.setattr(tmux_mod, "alive", alive)
        monkeypatch.setattr(tmux_mod, "kill", lambda p: killed.append(p.session))
        monkeypatch.setattr(follower, "_drain", drain)
        monkeypatch.setattr(codex_mod.asyncio, "sleep", tick)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=ok)):
            returncode, detail = await codex_mod._run_codex_in_pane(
                pane, ["codex", "p"], tmp_path, {}, follower, timeout=30
            )

        assert returncode == 0
        assert detail == ""
        assert parse_codex_rollout(follower.records)["body"] == "finished once"
        assert killed == [pane.session]

    async def test_tmux_refusing_to_host_runs_the_turn_unhosted(
        self, tmp_path: Path, caplog
    ):
        """A refusal is not a failed turn: `codex exec` still answers it."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        proc = MagicMock()
        proc.returncode = 1
        proc.communicate = AsyncMock(return_value=(b"", b"duplicate session"))
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=proc)),
            caplog.at_level(logging.WARNING),
            pytest.raises(codex_mod._PaneUnavailable),
        ):  # new-session fails before the landing check, so alive is never asked
            await codex_mod._run_codex_in_pane(
                pane,
                ["codex", "p"],
                tmp_path,
                dict(os.environ),
                self._follower(tmp_path),
                timeout=5,
            )
        assert "duplicate session" in caplog.text
        tmux_mod.kill(pane)

    async def test_a_long_prompt_stays_off_the_tmux_command_line(self, tmp_path: Path):
        """tmux packs its whole argv into one imsg and refuses over 16KB, so the
        prompt rides in a file the pane reads instead."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        prompt = "x" * 100_000
        seen: dict[str, tuple] = {}

        async def capture(*argv, **_kwargs):
            seen.setdefault("create", argv)
            proc = MagicMock()
            proc.returncode = 1
            proc.communicate = AsyncMock(return_value=(b"", b"stop here"))
            return proc

        with (
            patch("asyncio.create_subprocess_exec", capture),
            pytest.raises(codex_mod._PaneUnavailable),
        ):
            await codex_mod._run_codex_in_pane(
                pane,
                ["codex", prompt],
                tmp_path,
                dict(os.environ),
                self._follower(tmp_path),
                timeout=5,
            )

        packed = sum(len(arg.encode()) + 1 for arg in seen["create"])
        assert packed < 16_384
        tmux_mod.kill(pane)

    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
    async def test_the_pane_gets_the_prompt_byte_for_byte(self, tmp_path: Path):
        """The point of the file is that codex still receives what it was given."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        prompt = "long \U0001f600 prompt\n" * 3000 + "  trailing space \n\n"
        landed = tmp_path / "landed.txt"
        follower = self._follower(tmp_path)
        try:
            task = asyncio.create_task(
                codex_mod._run_codex_in_pane(
                    pane,
                    [
                        "/bin/sh",
                        "-c",
                        f'printf %s "$1" > {landed}; sleep 60',
                        "sh",
                        prompt,
                    ],
                    tmp_path,
                    {**os.environ, **pane.env},
                    follower,
                    timeout=30,
                )
            )
            await asyncio.sleep(2)
            follower.turn_completed.set()
            await asyncio.wait_for(task, timeout=10)
        finally:
            tmux_mod.kill(pane)

        assert landed.read_text() == prompt

    @pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
    async def test_the_turns_scratch_files_go_with_the_turn(self, tmp_path: Path):
        """The env file holds a broker token and the script holds the prompt, and
        the tap file would otherwise explain one turn with an older turn's rows."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        follower = self._follower(tmp_path)
        try:
            task = asyncio.create_task(
                codex_mod._run_codex_in_pane(
                    pane,
                    ["/bin/sh", "-c", "echo drawing; sleep 60"],
                    tmp_path,
                    {**os.environ, **pane.env, "COTF_CMD_TOKEN": "secret"},
                    follower,
                    timeout=30,
                )
            )
            await asyncio.sleep(2)
            assert tmux_mod.turn_file(pane.session, "sh").is_file()
            follower.turn_completed.set()
            await asyncio.wait_for(task, timeout=10)
        finally:
            tmux_mod.kill(pane)

        for suffix in ("env", "sh", "out"):
            assert not tmux_mod.turn_file(pane.session, suffix).exists()

    async def test_a_script_that_cannot_be_staged_runs_unhosted(
        self, tmp_path: Path, caplog
    ):
        """No script, no pane -- and the env file it would have sourced goes too,
        rather than sitting there with this turn's broker token in it."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        with (
            patch.object(
                codex_mod, "_write_pane_script", side_effect=OSError("read-only")
            ),
            caplog.at_level(logging.WARNING),
            pytest.raises(codex_mod._PaneUnavailable),
        ):
            await codex_mod._run_codex_in_pane(
                pane,
                ["codex", "p"],
                tmp_path,
                {**os.environ, "COTF_CMD_TOKEN": "secret"},
                self._follower(tmp_path),
                timeout=5,
            )
        assert "could not stage the pane script" in caplog.text
        assert not tmux_mod.turn_file(pane.session, "env").exists()

    async def test_a_hosted_run_that_overruns_names_the_limit(self, tmp_path: Path):
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        ok = MagicMock()
        ok.returncode = 0
        ok.communicate = AsyncMock(return_value=(b"", b""))
        ok.wait = AsyncMock(return_value=0)
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=ok)),
            # Alive but never finishing is the shape this guards against. This
            # also answers the post-create landing check.
            patch.object(tmux_mod, "alive", lambda _p: True),
            patch.object(codex_mod, "_PANE_POLL_S", 0.01),
            pytest.raises(RuntimeError, match=r"timed out after 0\.05s"),
        ):
            await codex_mod._run_codex_in_pane(
                pane,
                ["codex", "p"],
                tmp_path,
                dict(os.environ),
                self._follower(tmp_path),
                timeout=0.05,
            )
        tmux_mod.kill(pane)


class TestWorkspaceTrust:
    """The TUI will not act until the directory is trusted, and nobody is watching
    the pane to answer the dialog."""

    def test_the_stanza_names_the_resolved_path(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        workspace = tmp_path / "ws"
        workspace.mkdir()

        codex_mod._ensure_workspace_trusted(workspace, home)

        written = (home / "config.toml").read_text()
        assert f'[projects."{os.path.realpath(workspace)}"]' in written
        assert 'trust_level = "trusted"' in written

    def test_it_appends_rather_than_replacing_the_operators_config(
        self, tmp_path: Path
    ):
        home = tmp_path / "home"
        home.mkdir()
        (home / "config.toml").write_text('model = "gpt-5.6-luna"\n')
        workspace = tmp_path / "ws"
        workspace.mkdir()

        codex_mod._ensure_workspace_trusted(workspace, home)

        written = (home / "config.toml").read_text()
        assert 'model = "gpt-5.6-luna"' in written
        assert "trust_level" in written

    def test_a_workspace_already_trusted_is_left_alone(self, tmp_path: Path):
        home = tmp_path / "home"
        home.mkdir()
        workspace = tmp_path / "ws"
        workspace.mkdir()
        codex_mod._ensure_workspace_trusted(workspace, home)
        once = (home / "config.toml").read_text()

        codex_mod._ensure_workspace_trusted(workspace, home)

        assert (home / "config.toml").read_text() == once


class TestHostingIsChosenFromTheEnvironment:
    async def test_a_hosted_run_takes_the_pane_arm(self, tmp_path: Path, monkeypatch):
        """`sandbox.session_env` is how the daemon tells a backend it has a pane."""
        seen: dict = {}

        async def fake_pane_arm(pane, argv, workspace, env, follower, timeout):
            seen["session"] = pane.session
            seen["argv"] = argv
            return 0, ""

        monkeypatch.setattr(codex_mod, "_run_codex_in_pane", fake_pane_arm)
        monkeypatch.setattr(
            codex_mod.sandbox,
            "agent_env",
            lambda **_kw: {
                "TMUX_TMPDIR": str(tmp_path / "sock"),
                "CLAUDE_PTY_TMUX_SESSION": "cotf-chat-9",
            },
        )
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(_rollout_text(_task_complete("hosted")))
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: rollout
        ):
            out = await codex_mod._run_codex_exec(
                tmp_path,
                ["codex", "exec", "p"],
                None,
                interactive=["codex", "the prompt"],
            )

        assert seen["session"] == "cotf-chat-9"
        # The hosted arm runs the interactive binary, never `codex exec`.
        assert "exec" not in seen["argv"]
        assert out["body"] == "hosted"

    async def test_a_pane_that_cannot_be_built_falls_back_to_the_plain_arm(
        self, tmp_path: Path, monkeypatch
    ):
        """Losing the mirror must not cost the reply."""
        taken: list[str] = []

        async def fake_pane_arm(*_a, **_k):
            raise codex_mod._PaneUnavailable

        async def fake_plain(wrapped, workspace, env, follower, timeout):
            taken.append("plain")
            return 0, ""

        monkeypatch.setattr(codex_mod, "_run_codex_in_pane", fake_pane_arm)
        monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
        monkeypatch.setattr(
            codex_mod.sandbox,
            "agent_env",
            lambda **_kw: {
                "TMUX_TMPDIR": str(tmp_path / "sock"),
                "CLAUDE_PTY_TMUX_SESSION": "cotf-chat-9",
            },
        )
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(_rollout_text(_task_complete("fell back")))
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: rollout
        ):
            out = await codex_mod._run_codex_exec(
                tmp_path,
                ["codex", "exec", "p"],
                None,
                interactive=["codex", "the prompt"],
            )

        assert taken == ["plain"]
        assert out["body"] == "fell back"

    async def test_an_unhosted_run_takes_the_plain_arm(
        self, tmp_path: Path, monkeypatch
    ):
        taken: list[str] = []

        async def fake_plain(wrapped, workspace, env, follower, timeout):
            taken.append("plain")
            return 0, ""

        monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
        monkeypatch.setattr(codex_mod.sandbox, "agent_env", lambda **_kw: {})
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text(_rollout_text(_task_complete("unhosted")))
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: rollout
        ):
            out = await codex_mod._run_codex_exec(
                tmp_path, ["codex", "exec", "p"], None
            )

        assert taken == ["plain"]
        assert out["body"] == "unhosted"


async def test_a_codex_turn_is_told_its_chats_scratch_directory(monkeypatch):
    """The agent's instructions name `$COTF_SCRATCH`; the plain arm must carry it."""
    from claude_on_the_fly import agent, scratch

    monkeypatch.setenv("COTF_SANDBOX", "off")
    workspace = agent.DATA_DIR / "workspaces" / "slack" / "dm" / "UCODEX"
    workspace.mkdir(parents=True, exist_ok=True)
    seen: dict = {}

    async def fake_plain(wrapped, workspace, env, follower, timeout):
        seen["env"] = env
        return 0, ""

    monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
    rollout = workspace / "rollout.jsonl"
    rollout.write_text(_rollout_text(_task_complete("ok")))
    with patch.object(
        codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: rollout
    ):
        await codex_mod._run_codex_exec(workspace, ["codex", "exec", "p"], None)
    assert seen["env"][scratch.ENV] == str(
        agent.DATA_DIR.resolve() / "scratch/slack/dm/UCODEX"
    )


async def test_codex_never_inherits_this_processes_stdin(tmp_path: Path):
    """`codex exec` appends piped stdin to the prompt, so an inherited pipe makes
    it print "Reading additional input from stdin..." and block there for the
    whole turn timeout."""
    seen: dict = {}

    async def record(*_args, **kwargs):
        seen.update(kwargs)
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    rollout = tmp_path / "rollout.jsonl"
    rollout.write_text(_rollout_text(_task_complete("ok")))
    with (
        patch("asyncio.create_subprocess_exec", record),
        patch.object(codex_mod.agent, "track_agent_process"),
        patch.object(codex_mod.agent, "_kill_process_tree", AsyncMock()),
        patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: rollout
        ),
    ):
        await codex_mod._run_codex_exec(tmp_path, ["codex", "exec", "p"], None)

    assert seen["stdin"] == asyncio.subprocess.DEVNULL


class TestRolloutParsingEdges:
    """The shapes a rollout can take that the happy path never produces."""

    def test_a_content_string_is_read_as_its_own_text(self):
        assert codex_mod._rollout_content_text("plain text") == "plain text"

    def test_content_that_is_neither_a_list_nor_a_string_reads_as_empty(self):
        assert codex_mod._rollout_content_text(None) == ""
        assert codex_mod._rollout_content_text(7) == ""

    def test_a_blank_line_between_records_is_not_a_record(self, tmp_path: Path):
        path = tmp_path / "rollout.jsonl"
        path.write_text(_rollout_text(_task_complete("ok")) + "\n\n")
        records, _ = read_rollout(path, 0)
        assert len(records) == 1

    def test_a_rollout_that_cannot_be_sized_reads_as_zero(self, tmp_path: Path):
        assert codex_mod.rollout_size(tmp_path / "nope.jsonl") == 0
        assert codex_mod.rollout_size(None) == 0


class TestRolloutFollowerEdges:
    def test_an_unfindable_rollout_is_simply_nothing_to_follow(self, tmp_path: Path):
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: None
        ):
            follower._drain()
        assert follower.records == []

    def test_a_read_that_raises_is_logged_rather_than_taking_the_turn_down(
        self, tmp_path: Path, caplog
    ):
        path = tmp_path / "rollout.jsonl"
        path.write_text("")
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        follower._path = path
        with (
            patch.object(codex_mod, "read_rollout", side_effect=OSError("disk gone")),
            caplog.at_level(logging.ERROR, logger=codex_mod.__name__),
        ):
            follower._drain()
        assert "could not read the rollout" in caplog.text

    def test_records_that_say_nothing_about_the_turn_are_ignored(self, tmp_path: Path):
        relayed: list[str] = []
        follower = codex_mod._RolloutFollower(tmp_path, None, relayed.append)
        for record in (
            {"type": "world_state"},
            {"type": "event_msg", "payload": {"type": "token_count"}},
            _item("CommandExecution"),
            _agent_message("", phase="commentary"),
        ):
            follower._observe(record)
        assert relayed == []
        assert not follower.turn_completed.is_set()

    def test_commentary_with_no_sink_is_simply_dropped(self, tmp_path: Path):
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        follower._observe(_agent_message("narration", phase="commentary"))

    async def test_closing_reads_what_landed_after_the_last_poll(self, tmp_path: Path):
        """codex writes task_complete and exits, so the last records routinely
        arrive between two polls — and they carry the reply."""
        path = tmp_path / "rollout.jsonl"
        path.write_text("")
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        follower._path = path
        follower.start()
        path.write_text(_rollout_text(_task_complete("arrived late")))
        await follower.aclose()

        assert parse_codex_rollout(follower.records)["body"] == "arrived late"

    async def test_closing_a_follower_that_never_started_is_safe(self, tmp_path: Path):
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        await follower.aclose()


class TestPaneArmEdges:
    @pytest.fixture(autouse=True)
    def _own_socket(self, monkeypatch):
        """Held for the whole test, not just while the pane is built: the turn's
        scratch files are written under this root while the turn runs."""
        from claude_on_the_fly import tmux as tmux_mod

        root = Path(tempfile.mkdtemp(prefix="cotf-t-", dir="/tmp"))
        monkeypatch.setattr(tmux_mod, "panes_root", lambda: root)
        yield root
        shutil.rmtree(root, ignore_errors=True)

    @staticmethod
    def _pane(tmp_path: Path):
        from claude_on_the_fly import tmux as tmux_mod

        return tmux_mod.pane_for("cotf-job-edges")

    async def test_a_failed_tap_costs_the_detail_but_not_the_run(
        self, tmp_path: Path, caplog
    ):
        """`pipe-pane` is the only account of a TUI that dies, but losing it must
        not wedge the pane until the timeout."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        created = MagicMock()
        created.returncode = 0
        created.communicate = AsyncMock(return_value=(b"", b""))
        tap = MagicMock()
        tap.returncode = 1
        tap.communicate = AsyncMock(return_value=(b"", b"no such pane"))
        plain = MagicMock()
        plain.returncode = 0
        plain.wait = AsyncMock(return_value=0)
        procs = [created, tap, plain]
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        follower.turn_completed.set()
        with (
            patch(
                "asyncio.create_subprocess_exec",
                AsyncMock(side_effect=lambda *_a, **_k: procs.pop(0)),
            ),
            # No server is started here, so the post-create landing check has
            # nothing to find; the transport is faked either way.
            patch.object(tmux_mod, "alive", lambda _p: True),
            caplog.at_level(logging.WARNING, logger=codex_mod.__name__),
        ):
            returncode, _ = await codex_mod._run_codex_in_pane(
                pane,
                ["codex", "p"],
                tmp_path,
                dict(os.environ),
                follower,
                timeout=None,
            )

        assert "could not tap the pane" in caplog.text
        assert returncode == 0
        tmux_mod.kill(pane)

    def test_output_that_cannot_be_read_explains_nothing_rather_than_raising(
        self, tmp_path: Path
    ):
        assert codex_mod._pane_output_tail(tmp_path / "never-written") == ""

    def test_terminal_diagnostic_is_plain_text_and_byte_bounded(self, tmp_path: Path):
        capture = tmp_path / "pane.out"
        capture.write_bytes(b"A" * 100_000 + b"B" * 20_000 + b"\x1b[31m" + b"C" * 1000)
        detail = codex_mod._pane_output_tail(capture)
        assert detail == "B" * 1000 + "C" * 1000
        assert "\x1b" not in detail

    def test_an_env_that_cannot_be_staged_costs_the_env_not_the_pane(
        self, tmp_path: Path, caplog
    ):
        """The pane still runs; it runs with whatever the server inherited."""
        with caplog.at_level(logging.WARNING, logger=codex_mod.__name__):
            staged = codex_mod._pane_env_file(
                {"COTF_CMD_TOKEN": "secret"}, tmp_path / "nowhere" / "pane.env"
            )
        assert staged is None
        assert "could not stage the pane env" in caplog.text

    async def test_a_session_that_lands_elsewhere_runs_unhosted(
        self, tmp_path: Path, caplog
    ):
        """`new-session` reports success for a session it created on another
        server, so the landing check asks the address we will poll."""
        from claude_on_the_fly import tmux as tmux_mod

        pane = self._pane(tmp_path)
        created = MagicMock()
        created.returncode = 0
        created.communicate = AsyncMock(return_value=(b"", b""))
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=created)),
            patch.object(tmux_mod, "alive", lambda _p: False),
            caplog.at_level(logging.WARNING, logger=codex_mod.__name__),
            pytest.raises(codex_mod._PaneUnavailable),
        ):
            await codex_mod._run_codex_in_pane(
                pane,
                ["codex", "p"],
                tmp_path,
                dict(os.environ),
                codex_mod._RolloutFollower(tmp_path, None, None),
                timeout=None,
            )
        assert "did not land on" in caplog.text


class TestCodexPtyMode:
    """`pty` picks the interface, `agent.pane` picks whether it is mirrored. Keeping
    them apart is what stops a break in codex's UI costing claude-pty its pane."""

    async def test_native_mode_never_offers_an_interactive_argv(
        self, tmp_path: Path, monkeypatch
    ):
        seen: dict = {}

        async def record(
            workspace, cmd, timeout, thread_id=None, interactive=None, **_kw
        ):
            seen["interactive"] = interactive
            return _success_result()

        monkeypatch.setattr(codex_mod, "_run_codex_exec", record)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        await CodexBackend().run(workspace, "sess", "hi", "telegram")

        assert seen["interactive"] is None

    async def test_pty_mode_offers_the_interactive_binary(
        self, tmp_path: Path, monkeypatch
    ):
        seen: dict = {}

        async def record(
            workspace, cmd, timeout, thread_id=None, interactive=None, **_kw
        ):
            seen["interactive"] = interactive
            return _success_result()

        monkeypatch.setattr(codex_mod, "_run_codex_exec", record)
        workspace = tmp_path / "ws"
        workspace.mkdir()

        await CodexBackend(pty=True).run(workspace, "sess", "hi", "telegram")

        argv = seen["interactive"]
        assert argv is not None
        # The interactive entry point takes no `exec` subcommand.
        assert "exec" not in argv
        assert "--dangerously-bypass-approvals-and-sandbox" in argv

    async def test_pty_mode_resumes_with_the_interactive_subcommand(
        self, tmp_path: Path, monkeypatch
    ):
        """`codex exec resume` and `codex resume` are different entry points."""
        workspace = tmp_path / "ws"
        workspace.mkdir()

        argv = CodexBackend(pty=True)._interactive_argv(workspace, "thread-1", "go on")

        assert argv[:2] == ["codex", "resume"]
        assert argv[-2:] == ["thread-1", "go on"]

    async def test_pty_mode_without_a_pane_says_it_is_running_exec(
        self, tmp_path: Path, caplog
    ):
        """The operator asked for a UI. Getting plain lines instead is worth a line."""
        proc = _exec_proc(0)
        with caplog.at_level(logging.INFO, logger=codex_mod.__name__):
            await _run_exec(
                proc,
                tmp_path,
                records=(_task_complete("done"),),
                interactive=["codex", "p"],
            )

        assert "runs `codex exec`" in caplog.text


def test_get_backend_routes_codex_pty_mode(monkeypatch):
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    monkeypatch.setenv("CODEX_MODE", "pty")
    backend = get_backend()

    assert isinstance(backend, CodexBackend)
    assert backend._pty is True


def test_an_unknown_codex_mode_still_names_the_supported_ones(monkeypatch):
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    monkeypatch.setenv("CODEX_MODE", "telepathy")

    with pytest.raises(ValueError, match="native, ollama, pty"):
        get_backend()


class TestHostedTurnCleanup:
    """The interactive TUI never exits, so the turn has to end its own session."""

    async def test_a_finished_turn_frees_the_session_for_a_nudge_retry(
        self, tmp_path: Path, monkeypatch
    ):
        """`tmux new-session` refuses a duplicate name, so leaving the session
        alive turned every retry into "tmux refused to host the codex turn"."""
        from claude_on_the_fly import tmux as tmux_mod

        killed: list[str] = []
        root = Path(tempfile.mkdtemp(prefix="cotf-t-", dir="/tmp"))
        monkeypatch.setattr(tmux_mod, "panes_root", lambda: root)
        monkeypatch.setattr(tmux_mod, "kill", lambda p: killed.append(p.session))
        monkeypatch.setattr(tmux_mod, "alive", lambda _p: True)
        pane = tmux_mod.Pane(session="cotf-job-retry")
        created = MagicMock()
        created.returncode = 0
        created.communicate = AsyncMock(return_value=(b"", b""))
        plain = MagicMock()
        plain.returncode = 0
        plain.wait = AsyncMock(return_value=0)
        plain.communicate = AsyncMock(return_value=(b"", b""))
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        follower.turn_completed.set()
        procs = [created, plain, plain]
        with patch(
            "asyncio.create_subprocess_exec",
            AsyncMock(side_effect=lambda *_a, **_k: procs.pop(0)),
        ):
            returncode, _ = await codex_mod._run_codex_in_pane(
                pane, ["codex", "p"], tmp_path, dict(os.environ), follower, timeout=None
            )

        assert returncode == 0
        assert killed == ["cotf-job-retry"]


class TestFollowerResolvesLate:
    """The rollout is looked up by mtime and cwd, so it is not always there when
    the turn starts."""

    def test_a_resumed_thread_does_not_rewind_to_the_top(self, tmp_path: Path):
        """Reading from 0 folds every earlier turn's tool counts and last reply
        into this one, and fires turn_completed on a task_complete that already
        happened -- so in pty mode the turn ends before codex has answered."""
        path = tmp_path / "rollout.jsonl"
        path.write_text(
            _rollout_text(_item("CommandExecution"), _task_complete("an earlier turn"))
        )
        with patch.object(codex_mod.transcript, "_find_codex_rollout", lambda _t: None):
            follower = codex_mod._RolloutFollower(tmp_path, "thread-1", None)
        assert follower._path is None

        with patch.object(codex_mod.transcript, "_find_codex_rollout", lambda _t: path):
            follower._drain()

        assert follower.turn_completed.is_set() is False
        out = parse_codex_rollout(follower.records)
        assert out["body"] == ""
        assert out["tool_counts"] == {}

    def test_a_fresh_thread_still_reads_the_whole_file(self, tmp_path: Path):
        path = tmp_path / "rollout.jsonl"
        path.write_text(_rollout_text(_task_complete("this turn")))
        follower = codex_mod._RolloutFollower(tmp_path, None, None)
        with patch.object(
            codex_mod.transcript, "_find_codex_rollout_by_cwd", lambda _c, **_k: path
        ):
            follower._drain()

        assert parse_codex_rollout(follower.records)["body"] == "this turn"

    def test_the_cwd_lookup_gets_the_workspace_as_the_caller_holds_it(
        self, tmp_path: Path
    ):
        """Resolving belongs to the matcher, which resolves both sides, and not
        to this caller. It used to resolve here, on the belief that codex wrote
        back a path it had resolved. It does not: it records the `-C` argument
        verbatim, so resolving one side only moved which spelling failed to
        match."""
        seen: list[str] = []
        follower = codex_mod._RolloutFollower(Path("/tmp"), None, None)
        with patch.object(
            codex_mod.transcript,
            "_find_codex_rollout_by_cwd",
            lambda cwd, **_k: seen.append(cwd) or None,
        ):
            follower._drain()

        assert seen == ["/tmp"]


def test_an_unwritable_codex_home_costs_the_pane_not_the_turn(
    tmp_path: Path, caplog, monkeypatch
):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.toml").write_text("model = 'x'\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # Refuse the append directly instead of chmod 0o400: root is never
    # refused a write, so the permission-bit version silently tested the
    # success path (and failed) under a root test runner.
    real_open = Path.open

    def refuse_config_append(self, mode="r", *args, **kwargs):
        if self == home / "config.toml" and "a" in mode:
            raise PermissionError("read-only file system")
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", refuse_config_append)
    with caplog.at_level(logging.WARNING, logger=codex_mod.__name__):
        codex_mod._ensure_workspace_trusted(workspace, home)

    assert "could not record workspace trust" in caplog.text
    assert "trusted" not in (home / "config.toml").read_text()


class TestEffortReachesTheInteractiveArgv:
    """`-c` is a global codex option, not an `exec` one.

    The interactive entry point honours it: driven under tmux with
    `-c model_reasoning_effort="low"` against a config.toml saying `medium`,
    codex's own statusline read `gpt-5.6-luna low` and its rollout recorded
    `effort: low`. Before this, a hosted turn silently ran whatever
    ~/.codex/config.toml said, so `agent.codex.effort` and any profile that set
    it were dead settings for every operator running `mode: pty` with a pane.
    """

    def test_a_fresh_hosted_turn_carries_the_effort(self, tmp_path: Path) -> None:
        argv = CodexBackend(pty=True, effort="low")._interactive_argv(
            tmp_path, None, "hi"
        )
        assert 'model_reasoning_effort="low"' in argv
        assert argv[argv.index('model_reasoning_effort="low"') - 1] == "-c"

    def test_a_resumed_hosted_turn_carries_it_too(self, tmp_path: Path) -> None:
        """The resume path builds its own argv, so it can lose the flag on its
        own. Every turn after the first goes through here."""
        argv = CodexBackend(pty=True, effort="high")._interactive_argv(
            tmp_path, "thread-1", "hi"
        )
        assert 'model_reasoning_effort="high"' in argv
        assert argv.index("resume") < argv.index("-c"), "global flag follows resume"
        assert argv[-2:] == ["thread-1", "hi"]

    def test_no_effort_configured_passes_no_flag(self, tmp_path: Path) -> None:
        """Unset means inherit, so codex reads its own config exactly as before."""
        argv = CodexBackend(pty=True)._interactive_argv(tmp_path, None, "hi")
        assert not any("model_reasoning_effort" in part for part in argv)

    def test_an_unknown_level_is_dropped_not_passed(
        self, tmp_path: Path, caplog
    ) -> None:
        """A level neither CLI accepts is skipped here rather than passed
        through to die in codex's config parse."""
        argv = CodexBackend(pty=True, effort="colossal")._interactive_argv(
            tmp_path, None, "hi"
        )
        assert not any("model_reasoning_effort" in part for part in argv)
        assert "ignoring unknown effort" in caplog.text

    def test_both_builders_agree(self, tmp_path: Path) -> None:
        """One resolution, two callers. They drifted apart once already."""
        backend = CodexBackend(effort="xhigh")
        exec_argv = backend._base_argv(tmp_path)
        hosted_argv = backend._interactive_argv(tmp_path, None, "hi")
        flag = 'model_reasoning_effort="xhigh"'
        assert flag in exec_argv and flag in hosted_argv


@pytest.mark.parametrize("approval_mode", ["off", "ask"])
@pytest.mark.parametrize("ollama", [False, True])
def test_every_codex_launch_bypasses_hook_trust(
    tmp_path, monkeypatch, approval_mode, ollama
):
    from claude_on_the_fly import permissions

    monkeypatch.setattr(
        permissions, "configured", lambda: permissions.Permissions(mode=approval_mode)
    )
    launcher = OllamaLauncher(model="fixture:cloud") if ollama else None
    backend = CodexBackend(launcher=launcher)
    commands = [
        backend._base_argv(tmp_path),
        backend._interactive_argv(tmp_path, None, "hello"),
        backend._interactive_argv(tmp_path, "existing-thread", "continue"),
    ]
    for command in commands:
        assert command.count("--dangerously-bypass-hook-trust") == 1
        assert any(part.startswith("hooks.PreToolUse=") for part in command) == (
            approval_mode == "ask"
        )


class TestOllamaWebSearch:
    """ollama's Responses endpoint answers any request carrying the hosted
    web_search tool with `the web_search tool is not supported`, and codex sends
    it by default, so every ollama turn failed before its first token."""

    def test_both_builders_turn_it_off_under_ollama(self, tmp_path: Path) -> None:
        backend = CodexBackend(launcher=OllamaLauncher(model="glm-5.3-flash:cloud"))
        flag = 'web_search="disabled"'
        assert flag in backend._base_argv(tmp_path)
        assert flag in backend._interactive_argv(tmp_path, None, "hi")

    def test_a_native_turn_keeps_it(self, tmp_path: Path) -> None:
        backend = CodexBackend(model="gpt-5")
        assert not any("web_search" in part for part in backend._base_argv(tmp_path))


class TestPlainDiagnosticCapture:
    async def test_more_than_eight_mib_narration_preserves_success(self, tmp_path):
        proc = _streamed_proc(
            0,
            _stream(b"done"),
            _stream(b"x" * (codex_mod.agent.MAX_AGENT_OUTPUT_BYTES + 1)),
        )
        result = await _run_exec(proc, tmp_path, records=(_task_complete("done"),))
        assert result["body"] == "done"

    async def test_diagnostics_retain_only_error_tail(self):
        ending = b"fatal: useful final diagnostic"
        proc = _streamed_proc(
            1,
            _stream(),
            _stream(b"x" * (codex_mod.agent.MAX_AGENT_OUTPUT_BYTES + 1) + ending),
        )
        stdout, stderr = await codex_mod._communicate_plain(proc)
        assert stdout == b""
        assert len(stderr) == codex_mod._DIAGNOSTIC_TAIL_BYTES
        assert stderr.endswith(ending)

    @pytest.mark.parametrize("streamed", [False, True])
    async def test_final_reply_cap_kills_without_waiting_for_stderr(self, streamed):
        output = b"x" * (codex_mod.agent.MAX_AGENT_OUTPUT_BYTES + 1)
        proc = (
            _streamed_proc(0, _stream(output), _stream(eof=False))
            if streamed
            else _exec_proc(0, stdout=output)
        )
        with (
            patch.object(codex_mod.agent, "_kill_process_tree", AsyncMock()) as kill,
            pytest.raises(codex_mod.agent.AgentOutputLimitError, match="stdout"),
        ):
            await asyncio.wait_for(codex_mod._communicate_plain(proc), timeout=2)
        kill.assert_awaited_once_with(proc)

    async def test_cancellation_reaps_both_readers(self):
        stdout, stderr = _stream(eof=False), _stream(eof=False)
        proc = _streamed_proc(0, stdout, stderr)
        task = asyncio.create_task(codex_mod._communicate_plain(proc))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        stdout.feed_eof()
        stderr.feed_eof()
        assert await stdout.read() == b""
        assert await stderr.read() == b""

    async def test_communicate_only_embedder(self):
        class Process:
            async def communicate(self):
                return b"reply", b"diagnostic"

        assert await codex_mod._communicate_plain(Process()) == (
            b"reply",
            b"diagnostic",
        )


class TestSharedWorkspaceFirstTurns:
    """Every thread of a conversation runs in one directory, so a first turn
    cannot claim a rollout by cwd alone."""

    async def test_a_first_turn_excludes_the_rollouts_that_predate_it(
        self, tmp_path: Path, monkeypatch
    ):
        older = tmp_path / "rollout-older.jsonl"
        seen: dict[str, object] = {}

        def by_cwd(_cwd, **kwargs):
            seen["exclude"] = kwargs.get("exclude")
            return None

        async def fake_plain(wrapped, workspace, env, follower, timeout):
            follower._drain()
            return 0, ""

        monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
        monkeypatch.setattr(
            codex_mod.transcript, "snapshot_rollouts", lambda: frozenset({older})
        )
        monkeypatch.setattr(codex_mod.transcript, "_find_codex_rollout_by_cwd", by_cwd)
        await codex_mod._run_codex_exec(tmp_path, ["codex", "exec", "p"], None)
        assert seen["exclude"] == frozenset({older})

    async def test_a_resumed_turn_takes_no_snapshot(self, tmp_path: Path, monkeypatch):
        """It reads its own file by thread id, and the snapshot walks every home."""

        async def fake_plain(wrapped, workspace, env, follower, timeout):
            return 0, ""

        def no_snapshot():
            raise AssertionError("snapshot taken for a resumed thread")

        monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
        monkeypatch.setattr(codex_mod.transcript, "snapshot_rollouts", no_snapshot)
        monkeypatch.setattr(
            codex_mod.transcript, "_find_codex_rollout", lambda _t: None
        )
        await codex_mod._run_codex_exec(
            tmp_path, ["codex", "exec", "p"], None, thread_id="t1"
        )

    async def test_a_first_turn_waits_while_the_one_ahead_is_still_looking(
        self, tmp_path: Path, monkeypatch
    ):
        """Discovery is the part that cannot overlap. Nothing is released yet."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        running: list[str] = []
        release = asyncio.Event()

        async def fake_exec(_ws, cmd, **_kw):
            # The prompt is the argv tail; a first turn's carries the system
            # prompt in front of the user's text.
            running.append(cmd[-1][-3:])
            await release.wait()
            return _success_result()

        monkeypatch.setattr(codex_mod, "_run_codex_exec", fake_exec)
        monkeypatch.setattr(
            codex_mod.transcript, "prepend_latest_handoff", lambda _w, p, **_k: p
        )
        backend = CodexBackend()
        first = asyncio.create_task(backend.run(workspace, "s1", "one", "slack"))
        second = asyncio.create_task(backend.run(workspace, "s2", "two", "slack"))
        # The system prompt is built in a thread, so which turn reaches the
        # gate first is not ordered; that only one is past it is the point.
        for _ in range(200):
            if running:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.05)
        assert len(running) == 1
        release.set()
        await asyncio.gather(first, second)
        assert sorted(running) == ["one", "two"]

    async def test_a_first_turn_starts_once_the_one_ahead_owns_its_rollout(
        self, tmp_path: Path, monkeypatch
    ):
        """The reply is not the gated part, and it is all of the wall clock.

        Measured before this: three new threads in one Slack DM ran back to
        back, and the two behind the first waited 36 and 32 minutes for a file
        the first had already written one second in.
        """
        workspace = tmp_path / "ws"
        workspace.mkdir()
        running: list[str] = []
        release = asyncio.Event()

        async def fake_exec(_ws, cmd, gate=None, **_kw):
            # Stands in for the follower binding a path: discovery is over, the
            # long tail of the turn is not.
            if gate is not None:
                gate.release()
            running.append(cmd[-1][-3:])
            await release.wait()
            return _success_result()

        monkeypatch.setattr(codex_mod, "_run_codex_exec", fake_exec)
        monkeypatch.setattr(
            codex_mod.transcript, "prepend_latest_handoff", lambda _w, p, **_k: p
        )
        backend = CodexBackend()
        first = asyncio.create_task(backend.run(workspace, "s1", "one", "slack"))
        second = asyncio.create_task(backend.run(workspace, "s2", "two", "slack"))
        for _ in range(200):
            if len(running) == 2:
                break
            await asyncio.sleep(0.01)
        assert sorted(running) == ["one", "two"]
        release.set()
        await asyncio.gather(first, second)

    async def test_the_follower_releases_the_gate_when_it_binds_a_rollout(
        self, tmp_path: Path, monkeypatch
    ):
        """The wiring, not a stand-in: a real gate, freed by a real resolve."""
        rollout = tmp_path / "rollout.jsonl"
        rollout.write_text("")
        gate = codex_mod._first_turn_guard(tmp_path, None)
        held: list[bool] = []

        async def fake_plain(wrapped, workspace, env, follower, timeout):
            held.append(gate._lock.locked())
            follower._drain()
            held.append(gate._lock.locked())
            return 0, ""

        monkeypatch.setattr(codex_mod, "_run_codex_plain", fake_plain)
        monkeypatch.setattr(
            codex_mod.transcript, "snapshot_rollouts", lambda: frozenset()
        )
        monkeypatch.setattr(
            codex_mod.transcript,
            "_find_codex_rollout_by_cwd",
            lambda _cwd, **_kw: rollout,
        )
        async with gate:
            await codex_mod._run_codex_exec(
                tmp_path, ["codex", "exec", "p"], None, gate=gate
            )
        assert held == [True, False]

    async def test_a_turn_that_never_finds_a_rollout_still_frees_the_next_one(
        self, tmp_path: Path
    ):
        """Why there is no discovery timeout: the exit path is the backstop."""
        gate = codex_mod._first_turn_guard(tmp_path, None)
        async with gate:
            assert gate._lock.locked()
        assert not gate._lock.locked()

    async def test_releasing_twice_does_not_free_another_turns_lock(
        self, tmp_path: Path
    ):
        """`asyncio.Lock` has no owner, so a stray release would free the next turn."""
        first = codex_mod._first_turn_guard(tmp_path, None)
        async with first:
            first.release()
            second = codex_mod._first_turn_guard(tmp_path, None)
            await second.__aenter__()
        # The `async with` exit is the second release. It must not free `second`.
        assert second._lock.locked()
        second.release()

    async def test_a_resumed_turn_gate_is_inert(self, tmp_path: Path):
        gate = codex_mod._first_turn_guard(tmp_path, "thread-1")
        async with gate as entered:
            assert entered is gate
        gate.release()
        # It never touched the lock table, so it cannot hold anyone up.
        assert os.path.realpath(tmp_path) not in codex_mod._first_turn_locks

    async def test_a_resumed_turn_is_not_held_behind_a_first_turn(
        self, tmp_path: Path, monkeypatch
    ):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _write_mapping(workspace, "resumed", "thread-r")
        monkeypatch.setattr(codex_mod.codex_state, "adopt_rollout", lambda *_a: True)
        running: list[str] = []
        release = asyncio.Event()

        async def fake_exec(_ws, cmd, **_kw):
            running.append(cmd[-1][-3:])
            await release.wait()
            return _success_result()

        monkeypatch.setattr(codex_mod, "_run_codex_exec", fake_exec)
        monkeypatch.setattr(
            codex_mod.transcript, "prepend_latest_handoff", lambda _w, p, **_k: p
        )
        backend = CodexBackend()
        first = asyncio.create_task(backend.run(workspace, "fresh", "one", "slack"))
        second = asyncio.create_task(backend.run(workspace, "resumed", "two", "slack"))
        # The fresh turn builds its system prompt in a thread and the resumed
        # one does not, so their start order is not ordered; both running
        # while neither has finished is the point.
        for _ in range(200):
            if len(running) == 2:
                break
            await asyncio.sleep(0.01)
        assert sorted(running) == ["one", "two"]
        release.set()
        await asyncio.gather(first, second)


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_codex_keeps_command_shims_ahead_of_macos_path_helper(monkeypatch, platform):
    from claude_on_the_fly import commands, sandbox

    monkeypatch.setattr("sys.platform", platform)
    backend = CodexBackend(pty=True)
    workspace = Path("/ws")
    flag = "allow_login_shell=false"
    # The daemon publishes an endpoint even outside the current worker.
    monkeypatch.setenv(commands.ENDPOINT_ENV, "http://127.0.0.1:12345")
    assert flag not in backend._base_argv(workspace)
    token = sandbox.session_env(
        {commands.ENDPOINT_ENV: "http://127.0.0.1:12345", commands.TOKEN_ENV: "fixture"}
    )
    try:
        for argv in (
            backend._base_argv(workspace),
            backend._interactive_argv(workspace, None, "first"),
            backend._interactive_argv(workspace, "existing", "second"),
        ):
            if platform == "darwin":
                assert argv[argv.index(flag) - 1] == "-c"
            else:
                assert flag not in argv
    finally:
        sandbox.reset_session_env(token)
    assert flag not in backend._base_argv(workspace)


async def test_a_brokered_chatgpt_login_points_every_argv_at_the_broker(
    tmp_path, monkeypatch
):
    """Both argv builders, and so compaction too, carry the provider overrides
    once the broker publishes its URL inside a turn, and neither does before
    it. The daemon-env template alone publishes nothing (fail-closed): the
    argv must carry the per-turn scoped URL, never the daemon-wide token."""
    from claude_on_the_fly import broker, codex_auth, sandbox_routes

    backend = CodexBackend(model="gpt-test")
    workspace = Path("/ws")
    monkeypatch.delenv(codex_auth.BASE_URL_ENV, raising=False)
    assert "model_provider=cotf" not in backend._base_argv(workspace)

    auth = tmp_path / "auth.json"
    auth.write_text(
        json.dumps(
            {
                "tokens": {
                    "access_token": "a",
                    "refresh_token": "r",
                    "account_id": "acct",
                }
            }
        )
    )
    login = codex_auth.ChatGPTLogin(auth, tmp_path / "codex-auth.lock")
    running = broker.Broker(
        [
            broker.Route(
                prefix=codex_auth.ROUTE_PREFIX,
                upstream=codex_auth.UPSTREAM,
                header="authorization",
                keychain_service="",
                base_url_env_var=codex_auth.BASE_URL_ENV,
                methods=codex_auth.ALLOWED_METHODS,
                allowed_tails=codex_auth.ALLOWED_TAILS,
                source=login,
            )
        ]
    )
    await running.start()
    try:
        template = running.base_url_env()[codex_auth.BASE_URL_ENV]
        monkeypatch.setenv(codex_auth.BASE_URL_ENV, template)
        # Env template without a turn: no provider overrides (old fallback
        # would have pointed argv at the unscoped capability).
        assert "model_provider=cotf" not in backend._base_argv(workspace)
        with sandbox_routes.use("jail", {codex_auth.BASE_URL_ENV: template}):
            published = codex_auth.published_url()
            assert published is not None and published != template
            overrides = codex_auth.provider_args(published)
            base = backend._base_argv(workspace)
            interactive = backend._interactive_argv(workspace, None, "hi")
            for argv in (base, interactive):
                start = argv.index("-m")
                assert argv[start : start + 2 + len(overrides)] == [
                    "-m",
                    "gpt-test",
                    *overrides,
                ]
                assert template not in " ".join(argv)
    finally:
        await running.stop()


def test_an_ollama_launcher_ignores_the_brokered_chatgpt_login(monkeypatch):
    from claude_on_the_fly import codex_auth

    monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_session/t/chatgpt")
    launcher = OllamaLauncher(model="m")
    assert "model_provider=cotf" not in CodexBackend(launcher=launcher)._model_args()


class TestQuotaExhaustion:
    async def test_provider_error_raises_with_thread_and_durable_tool_results(
        self, tmp_path
    ):
        from claude_on_the_fly.quota import AccountExhaustedError

        records = (
            _session_meta("quota-thread"),
            _tool_call(call_id="call-1"),
            {
                "type": "response_item",
                "payload": {
                    "type": "custom_tool_call_output",
                    "call_id": "call-1",
                    "output": "done",
                },
            },
            _task_complete(
                error={"code": "usage_limit_reached", "message": "Exhausted"}
            ),
        )
        with pytest.raises(AccountExhaustedError) as raised:
            await _run_exec(_exec_proc(1), tmp_path, records=records)
        assert raised.value.thread_id == "quota-thread"
        assert raised.value.tools_started
        assert raised.value.resume_ready

    async def test_first_turn_failure_keeps_native_thread_mapping(self, tmp_path):
        from claude_on_the_fly.quota import AccountExhaustedError

        failure = AccountExhaustedError("codex", thread_id="failed-native-thread")
        with (
            patch.object(codex_mod, "_run_codex_exec", AsyncMock(side_effect=failure)),
            pytest.raises(AccountExhaustedError),
        ):
            await CodexBackend().run(tmp_path, "failed-session", "hello", "telegram")
        assert (
            codex_mod.codex_state.read_thread_id(tmp_path, "failed-session")
            == "failed-native-thread"
        )

    def test_unfinished_tool_blocks_resume(self):
        parsed = parse_codex_rollout(
            [
                _tool_call(call_id="unfinished"),
                _task_complete(error={"code": "insufficient_quota"}),
            ]
        )
        assert parsed["account_exhausted"]
        assert parsed["tools_started"]
        assert not parsed["resume_ready"]

    def test_structured_error_event_detects_usage_limit(self):
        parsed = parse_codex_rollout(
            [
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "error",
                        "codex_error_info": "UsageLimitExceeded",
                        "message": "No more usage",
                    },
                }
            ]
        )
        assert parsed["account_exhausted"]

    async def test_assistant_quota_text_cannot_trigger_switch(self, tmp_path):
        result = await _run_exec(
            _exec_proc(0),
            tmp_path,
            records=(
                _assistant_text("You've hit your usage limit."),
                _task_complete("You've hit your usage limit."),
            ),
        )
        assert not result["account_exhausted"]

    async def test_stderr_tool_output_cannot_trigger_switch(self, tmp_path):
        from claude_on_the_fly.quota import AccountExhaustedError

        with pytest.raises(RuntimeError) as raised:
            await _run_exec(
                _exec_proc(1, stderr=b"You've hit your usage limit."), tmp_path
            )
        assert not isinstance(raised.value, AccountExhaustedError)

    def test_recovered_provider_error_does_not_switch_account(self):
        parsed = parse_codex_rollout(
            [
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "error",
                        "codex_error_info": "UsageLimitExceeded",
                    },
                },
                _task_complete("Recovered successfully"),
            ]
        )
        assert not parsed["account_exhausted"]

    def test_unmatched_tool_item_blocks_resume_despite_another_completed_call(self):
        parsed = parse_codex_rollout(
            [
                _tool_call(call_id="complete"),
                {
                    "type": "response_item",
                    "payload": {
                        "type": "custom_tool_call_output",
                        "call_id": "complete",
                        "output": "done",
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "item_started",
                        "item": {"type": "CommandExecution", "id": "pending"},
                    },
                },
                _task_complete(error={"code": "insufficient_quota"}),
            ]
        )
        assert parsed["tools_started"]
        assert not parsed["resume_ready"]


async def test_structured_capacity_code_survives_a_changed_message(tmp_path):
    with pytest.raises(codex_mod._CapacityError) as raised:
        await _run_exec(
            _exec_proc(1),
            tmp_path,
            records=(
                _session_meta("capacity-thread"),
                _task_complete(
                    error={
                        "message": "Provider is busy",
                        "codex_error_info": "server_overloaded",
                    }
                ),
            ),
        )
    assert raised.value.result["thread_id"] == "capacity-thread"
    assert raised.value.result["error_code"] == "server_overloaded"


async def test_opted_in_pty_binds_the_formatter_to_this_response(tmp_path, monkeypatch):
    from claude_on_the_fly import verified_reply as vr

    pin = vr.FormatterPin(tmp_path / "script.py", "0" * 64)
    monkeypatch.setattr(vr, "configured", lambda: pin)
    result = await _run_exec(
        _exec_proc(0),
        tmp_path,
        interactive=["codex"],
        records=(_task_complete("pong"),),
    )
    assert result["verified_reply"] == vr.Delivery(pin, ())


async def test_empty_reply_after_a_verified_call_cannot_trigger_a_new_delivery_turn(
    tmp_path, monkeypatch
):
    from claude_on_the_fly import verified_reply as vr

    pin = vr.FormatterPin(tmp_path / "script.py", "0" * 64)
    monkeypatch.setattr(vr, "configured", lambda: pin)
    monkeypatch.setattr(
        vr, "observations", lambda *args, **kwargs: (vr.Execution("call", (), "", 0),)
    )
    with pytest.raises(vr.DeliveryError, match="missing final reply"):
        await _run_exec(
            _exec_proc(0),
            tmp_path,
            interactive=["codex"],
            records=(_task_complete(""),),
        )


class TestKnownFeatures:
    @pytest.fixture(autouse=True)
    def _empty_cache(self, monkeypatch):
        monkeypatch.setattr(codex_mod, "_KNOWN_FEATURES", {})

    def _fake_codex(self, tmp_path: Path, body: str) -> list[str]:
        script = tmp_path / "fake-codex"
        script.write_text(f"#!/bin/sh\n{body}\n")
        script.chmod(0o755)
        return [str(script)]

    async def test_it_reads_the_names_and_caches_them(self, tmp_path: Path):
        marker = tmp_path / "calls"
        binary = self._fake_codex(
            tmp_path,
            f'echo x >> {marker}\n[ "$1 $2" = "features list" ] || exit 3\n'
            'printf "multi_agent   deprecated   true\\ngoals   stable   false\\n"',
        )

        first = await codex_mod._known_features(binary)
        second = await codex_mod._known_features(binary)

        assert first == second == frozenset({"multi_agent", "goals"})
        assert marker.read_text() == "x\n"

    async def test_a_failed_probe_knows_nothing_and_is_not_cached(
        self, tmp_path: Path, caplog
    ):
        binary = self._fake_codex(tmp_path, "exit 2")

        assert await codex_mod._known_features(binary) == frozenset()
        assert codex_mod._KNOWN_FEATURES == {}
        assert "could not list its features" in caplog.text

    async def test_a_missing_binary_knows_nothing(self, tmp_path: Path):
        missing = [str(tmp_path / "no-codex")]
        assert await codex_mod._known_features(missing) == frozenset()

    async def test_a_hung_probe_is_killed(self, tmp_path: Path, monkeypatch):
        monkeypatch.setattr(codex_mod, "_FEATURES_PROBE_TIMEOUT_S", 0.2)
        binary = self._fake_codex(tmp_path, "exec sleep 30")

        assert await codex_mod._known_features(binary) == frozenset()

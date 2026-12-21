"""Tests for the output-shape half of cli_contract.py.

Samples come from `RECORDED_SAMPLES`, which cites the parsers and
existing fixtures each shape was built from; drift cases mutate those
samples one field at a time so each failure names exactly the break a
CLI upgrade would cause. Live probes run against a fake runner — the
real binaries are the nightly job's job, not the unit suite's.
"""

# cotf-cli-fixture: claude@2.1.220
# cotf-cli-fixture: codex@0.166.0

from __future__ import annotations

import json
import logging
import subprocess
from unittest.mock import patch

import pytest

from claude_on_the_fly import cli_contract, preflight
from claude_on_the_fly.agent import AgentProfile
from claude_on_the_fly.cli_contract import (
    RECORDED_SAMPLES,
    SHAPE_SPECS,
    ContractDrift,
    ShapeCheckResult,
    check_live_shapes,
    check_recorded_shapes,
    check_shape_sample,
    main,
    parse_shape_sample,
)


def _records(cli: str, shape: str) -> list[dict]:
    return [json.loads(line) for line in RECORDED_SAMPLES[(cli, shape)].splitlines()]


def _text(records: list[dict]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def _drift(cli: str, shape: str, text: str, **kwargs) -> ContractDrift:
    with pytest.raises(ContractDrift) as caught:
        parse_shape_sample(cli, shape, text, **kwargs)
    return caught.value


def _problems(cli: str, shape: str, text: str, **kwargs) -> str:
    return "\n".join(_drift(cli, shape, text, **kwargs).problems)


# ---------------------------------------------------------------------------
# The spec table itself
# ---------------------------------------------------------------------------


class TestShapeSpecs:
    def test_every_spec_cites_its_reader(self):
        for spec in SHAPE_SPECS.values():
            assert spec.source, f"{spec.cli}/{spec.name} has no source"
            for event in spec.events:
                assert event.source, f"{spec.cli}/{spec.name} {event.key}"

    def test_required_events_are_contracted_events(self):
        for spec in SHAPE_SPECS.values():
            assert spec.required_events <= set(spec.event_specs)

    def test_recorded_samples_have_specs_and_vice_versa_for_model_shapes(self):
        for cli, shape in RECORDED_SAMPLES:
            assert (cli, shape) in SHAPE_SPECS
        # Help/version shapes are live-only by design: a recorded help
        # page would only ever agree with itself.
        recorded = set(RECORDED_SAMPLES)
        assert ("claude", "help") not in recorded
        assert ("codex", "exec-help") not in recorded
        assert ("ollama", "version") not in recorded

    def test_unknown_cli_and_shape_raise(self):
        with pytest.raises(ValueError, match="unknown CLI"):
            parse_shape_sample("gemini", "stream-json", "{}")
        with pytest.raises(ValueError, match="unknown shape"):
            parse_shape_sample("claude", "nope", "{}")


class TestRecordedSamples:
    def test_all_recorded_samples_pass_strict(self):
        results = check_recorded_shapes()
        assert results
        assert all(result.ok for result in results), [
            (r.cli, r.shape, r.problems) for r in results if not r.ok
        ]
        assert all(result.source == "recorded" for result in results)

    def test_recorded_filter_by_cli(self):
        results = check_recorded_shapes(("ollama",))
        assert [(r.cli, r.shape) for r in results] == [("ollama", "list")]

    def test_claude_stream_counts(self):
        parsed = parse_shape_sample(
            "claude",
            "stream-json",
            RECORDED_SAMPLES[("claude", "stream-json")],
            strict_unknown=True,
        )
        assert parsed.counts["result"] == 1
        assert parsed.counts["assistant"] == 2
        assert parsed.unknown_events == ()

    def test_codex_rollout_counts(self):
        parsed = parse_shape_sample(
            "codex",
            "rollout-jsonl",
            RECORDED_SAMPLES[("codex", "rollout-jsonl")],
            strict_unknown=True,
        )
        assert parsed.counts["event_msg:task_complete"] == 1
        assert parsed.counts["session_meta"] == 1


# ---------------------------------------------------------------------------
# Claude stream-json drift
# ---------------------------------------------------------------------------


class TestClaudeStreamDrift:
    def test_missing_result_field(self):
        records = _records("claude", "stream-json")
        del records[-1]["result"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'result' expected str, got missing" in problems

    def test_usage_field_retyped(self):
        records = _records("claude", "stream-json")
        records[-1]["usage"]["input_tokens"] = "2700"
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'usage.input_tokens' expected int, got str '2700'" in problems

    def test_bool_is_not_an_int(self):
        records = _records("claude", "stream-json")
        records[-1]["duration_ms"] = True
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'duration_ms' expected int, got bool True" in problems

    def test_renamed_result_event_fails(self):
        records = _records("claude", "stream-json")
        records[-1]["type"] = "outcome"
        problems = _problems("claude", "stream-json", _text(records))
        assert "expected at least one 'result' event, got none" in problems
        assert "outcome" in problems  # the rename is named, not hidden

    def test_renamed_assistant_event_fails(self):
        records = _records("claude", "stream-json")
        for record in records:
            if record["type"] == "assistant":
                record["type"] = "model"
        problems = _problems("claude", "stream-json", _text(records))
        assert "expected at least one 'assistant' event" in problems

    def test_unknown_event_is_reported_not_dropped(self):
        records = _records("claude", "stream-json")
        records.append({"type": "rate_limit_event"})
        parsed = parse_shape_sample("claude", "stream-json", _text(records))
        assert parsed.unknown_events == ("rate_limit_event",)

    def test_unknown_event_is_drift_under_strict(self):
        records = _records("claude", "stream-json")
        records.append({"type": "rate_limit_event"})
        problems = _problems(
            "claude", "stream-json", _text(records), strict_unknown=True
        )
        assert "unknown event 'rate_limit_event'" in problems

    def test_unknown_system_subtype_is_not_masked_by_prefix(self):
        records = _records("claude", "stream-json")
        records.append({"type": "system", "subtype": "api_retry"})
        parsed = parse_shape_sample("claude", "stream-json", _text(records))
        assert parsed.unknown_events == ("system:api_retry",)

    @pytest.mark.parametrize("text", ["", "   \n\n"])
    def test_empty_output_fails(self, text):
        problems = _problems("claude", "stream-json", text)
        assert "got empty output" in problems

    def test_non_json_line_fails(self):
        text = RECORDED_SAMPLES[("claude", "stream-json")] + "not json\n"
        problems = _problems("claude", "stream-json", text)
        assert "expected one JSON object per line, got invalid JSON" in problems

    def test_json_array_line_fails(self):
        problems = _problems("claude", "stream-json", "[1, 2]\n")
        assert "expected a JSON object, got list" in problems

    def test_missing_type_fails(self):
        records = _records("claude", "stream-json")
        del records[0]["type"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'type' expected str, got missing" in problems
        assert "system:init" in problems  # required event now absent too

    def test_init_plugin_without_path_fails(self):
        records = _records("claude", "stream-json")
        del records[0]["plugins"][0]["path"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'plugins[0].path' expected str, got missing" in problems

    def test_init_skills_retyped(self):
        records = _records("claude", "stream-json")
        records[0]["skills"] = "cq"
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'skills' expected list, got str 'cq'" in problems

    def test_text_block_without_text_fails(self):
        records = _records("claude", "stream-json")
        del records[1]["message"]["content"][0]["text"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "content[0]" in problems and "'text'" in problems

    def test_tool_use_block_without_input_fails(self):
        records = _records("claude", "stream-json")
        del records[2]["message"]["content"][0]["input"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "'input'" in problems and "expected dict" in problems

    def test_block_without_type_fails(self):
        records = _records("claude", "stream-json")
        del records[1]["message"]["content"][0]["type"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "content[0].type' expected str, got missing" in problems

    def test_unknown_block_type_reported_and_strict_fails(self):
        records = _records("claude", "stream-json")
        records[1]["message"]["content"][0] = {"type": "server_tool_use"}
        parsed = parse_shape_sample("claude", "stream-json", _text(records))
        assert "assistant block:server_tool_use" in parsed.unknown_events
        problems = _problems(
            "claude", "stream-json", _text(records), strict_unknown=True
        )
        assert "assistant block:server_tool_use" in problems

    def test_assistant_usage_missing_field_fails(self):
        records = _records("claude", "stream-json")
        del records[1]["message"]["usage"]["cache_read_input_tokens"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "cache_read_input_tokens" in problems

    def test_message_retyped_reports_once_not_per_descendant(self):
        records = _records("claude", "stream-json")
        records[1]["message"] = "hello"
        drift = _drift("claude", "stream-json", _text(records))
        message_problems = [p for p in drift.problems if "'message" in p]
        assert len(message_problems) == 1
        assert "expected dict, got str 'hello'" in message_problems[0]

    def test_model_usage_empty_fails(self):
        records = _records("claude", "stream-json")
        records[-1]["modelUsage"] = {}
        problems = _problems("claude", "stream-json", _text(records))
        assert "modelUsage" in problems and "non-empty" in problems

    def test_model_usage_window_missing_fails(self):
        records = _records("claude", "stream-json")
        del records[-1]["modelUsage"]["claude-sonnet-5"]["contextWindow"]
        problems = _problems("claude", "stream-json", _text(records))
        assert "modelUsage.claude-sonnet-5.contextWindow" in problems

    def test_compact_result_retyped_fails(self):
        records = _records("claude", "stream-json")
        records[5]["compact_result"] = 0
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'compact_result' expected str, got int 0" in problems

    def test_drift_carries_all_problems(self):
        records = _records("claude", "stream-json")
        del records[-1]["result"]
        del records[-1]["total_cost_usd"]
        drift = _drift("claude", "stream-json", _text(records))
        assert len(drift.problems) >= 2
        assert drift.cli == "claude" and drift.shape == "stream-json"
        assert "claude/stream-json output shape drift" in str(drift)


class TestClaudeSessionDrift:
    def test_compact_metadata_missing_pre_tokens(self):
        records = _records("claude", "session-jsonl")
        del records[1]["compactMetadata"]["preTokens"]
        problems = _problems("claude", "session-jsonl", _text(records))
        assert "field 'compactMetadata.preTokens' expected int" in problems

    def test_renamed_compact_boundary_fails(self):
        records = _records("claude", "session-jsonl")
        records[1]["subtype"] = "compaction_boundary"
        problems = _problems("claude", "session-jsonl", _text(records))
        assert "expected at least one 'system:compact_boundary' event" in problems


# ---------------------------------------------------------------------------
# Codex rollout drift
# ---------------------------------------------------------------------------


class TestCodexRolloutDrift:
    def test_missing_session_id(self):
        records = _records("codex", "rollout-jsonl")
        del records[0]["payload"]["session_id"]
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "field 'payload.session_id' expected str, got missing" in problems

    def test_payload_retyped(self):
        records = _records("codex", "rollout-jsonl")
        records[0]["payload"] = "thread-abc"
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "field 'payload' expected dict, got str 'thread-abc'" in problems

    def test_token_count_usage_field_missing(self):
        records = _records("codex", "rollout-jsonl")
        del records[7]["payload"]["info"]["last_token_usage"]["reasoning_output_tokens"]
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "last_token_usage.reasoning_output_tokens" in problems

    def test_token_count_usage_field_retyped(self):
        records = _records("codex", "rollout-jsonl")
        records[7]["payload"]["info"]["last_token_usage"]["input_tokens"] = 1.5
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "expected int, got float 1.5" in problems

    def test_renamed_task_complete_fails(self):
        records = _records("codex", "rollout-jsonl")
        records[-1]["payload"]["type"] = "task_completed"
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "expected at least one 'event_msg:task_complete' event" in problems
        assert "event_msg:task_completed" in problems

    def test_last_agent_message_retyped(self):
        records = _records("codex", "rollout-jsonl")
        records[-1]["payload"]["last_agent_message"] = {"text": "pong"}
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "field 'payload.last_agent_message' expected str" in problems

    def test_task_complete_error_message_retyped(self):
        records = _records("codex", "rollout-jsonl")
        records[-1]["payload"]["error"] = {"message": 401}
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "payload.error" in problems and "'message'" in problems

    def test_agent_message_item_without_phase_fails(self):
        records = _records("codex", "rollout-jsonl")
        del records[6]["payload"]["item"]["phase"]
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "'phase'" in problems

    def test_agent_message_item_content_text_missing(self):
        records = _records("codex", "rollout-jsonl")
        del records[6]["payload"]["item"]["content"][0]["text"]
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "content[0].text" in problems

    def test_unknown_item_type_is_vocabulary_not_drift(self):
        # backends/codex.py counts an unknown item type as a tool on
        # purpose; the contract reports it but must not fail on it,
        # even strict — strictness is about events, not item types.
        records = _records("codex", "rollout-jsonl")
        records[5]["payload"]["item"]["type"] = "BrowserUse"
        parsed = parse_shape_sample(
            "codex", "rollout-jsonl", _text(records), strict_unknown=True
        )
        assert "item:BrowserUse" in parsed.unknown_events

    def test_unknown_event_msg_subtype_reported_and_strict_fails(self):
        records = _records("codex", "rollout-jsonl")
        records.append({"type": "event_msg", "payload": {"type": "exec_command_begin"}})
        parsed = parse_shape_sample("codex", "rollout-jsonl", _text(records))
        assert "event_msg:exec_command_begin" in parsed.unknown_events
        problems = _problems(
            "codex", "rollout-jsonl", _text(records), strict_unknown=True
        )
        assert "unknown event 'event_msg:exec_command_begin'" in problems

    def test_function_call_without_name_fails(self):
        records = _records("codex", "rollout-jsonl")
        del records[3]["payload"]["name"]
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "field 'payload.name' expected str, got missing" in problems

    def test_turn_context_without_model_fails(self):
        records = _records("codex", "rollout-jsonl")
        records[1]["payload"] = {}
        problems = _problems("codex", "rollout-jsonl", _text(records))
        assert "field 'payload.model' expected str, got missing" in problems

    def test_empty_rollout_fails(self):
        problems = _problems("codex", "rollout-jsonl", "")
        assert "got empty output" in problems


# ---------------------------------------------------------------------------
# Ollama list / help / version text shapes
# ---------------------------------------------------------------------------


class TestOllamaListShape:
    def test_header_only_is_a_valid_empty_table(self):
        parsed = parse_shape_sample(
            "ollama", "list", "NAME    ID    SIZE    MODIFIED\n"
        )
        assert parsed.counts == {"models": 0}

    def test_header_without_modified_column_passes(self):
        # tests/test_model_command.py's OLLAMA_LIST shape.
        parsed = parse_shape_sample(
            "ollama",
            "list",
            "NAME            ID      SIZE\nqwen3:8b        111     4GB\n",
        )
        assert parsed.counts == {"models": 1}

    def test_renamed_header_column_fails(self):
        problems = _problems(
            "ollama", "list", "MODEL    ID    SIZE\nqwen3:8b    111    4GB\n"
        )
        assert "expected table header starting 'NAME'" in problems

    def test_warning_line_before_header_fails(self):
        # The readers skip line 1 unconditionally: a warning there
        # would make the header a "model" and eat the first real row.
        problems = _problems(
            "ollama",
            "list",
            "Warning: could not connect\nNAME    ID    SIZE\nqwen3:8b    1    4GB\n",
        )
        assert "line 1" in problems

    def test_short_row_fails(self):
        problems = _problems("ollama", "list", "NAME    ID    SIZE\nqwen3:8b\n")
        assert "line 2" in problems and "NAME/ID/SIZE" in problems

    def test_empty_output_fails(self):
        assert "got empty output" in _problems("ollama", "list", "")


class TestHelpShape:
    def test_missing_flag_fails_by_name(self):
        problems = _problems(
            "claude",
            "help",
            "Usage: claude --output-format --verbose --permission-mode "
            "--model --resume\n",
        )
        assert "expected --help text to contain '--effort'" in problems

    def test_longer_flag_does_not_satisfy_a_token(self):
        problems = _problems(
            "codex",
            "exec-help",
            "resume --skip-git-repo-check --dangerously-bypass-hook-trust "
            "--model-provider --cd\n",
        )
        assert "contain '--model'" in problems

    def test_empty_help_fails(self):
        assert "got empty output" in _problems("ollama", "help", "  \n")

    def test_ollama_help_without_launch_fails(self):
        problems = _problems("ollama", "help", "Commands:\n  list  List models\n")
        assert "contain 'launch'" in problems


class TestVersionShape:
    @pytest.mark.parametrize(
        ("cli", "text"),
        [
            ("claude", "version 2.1.220"),
            ("codex", "0.163.0"),
            ("ollama", "ollama 0.9.0"),
            ("claude", ""),
        ],
    )
    def test_unparseable_version_is_drift(self, cli, text):
        problems = _problems(cli, "version", text)
        assert "expected a --version line shaped like" in problems


# ---------------------------------------------------------------------------
# Live probes (fake runner)
# ---------------------------------------------------------------------------


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


def _runner(answers: dict[tuple[str, ...], subprocess.CompletedProcess]):
    def run(argv, **kwargs):
        return answers[tuple(argv)]

    return run


_CLAUDE_HELP = (
    "Usage: claude [options]\n  --output-format <format>\n  --verbose\n"
    "  --permission-mode <mode>\n  --model <model>\n  --resume [id]\n"
    "  --effort <level>\n"
)
_CODEX_HELP = (
    "Commands:\n  exec  Run non-interactively\n  resume  Resume a session\n"
    "Options:\n  --dangerously-bypass-approvals-and-sandbox\n"
    "  --dangerously-bypass-hook-trust\n  -m, --model <MODEL>\n  -C, --cd <DIR>\n"
)
_CODEX_EXEC_HELP = (
    "Commands:\n  resume  Resume a session\nOptions:\n"
    "  --skip-git-repo-check\n  --dangerously-bypass-hook-trust\n"
    "  -m, --model <MODEL>\n  -C, --cd <DIR>\n"
)
_OLLAMA_HELP = "Commands:\n  launch  Launch an integration\n  list  List models\n"


class TestLiveShapes:
    def test_missing_cli_is_unavailable_not_drift(self):
        results = check_live_shapes("claude", which=lambda name: None)
        assert len(results) == 1
        assert results[0].status == "unavailable"
        assert "not found on PATH" in results[0].detail

    def test_claude_live_ok(self):
        answers = {
            ("claude", "--version"): _completed(stdout="2.1.220 (Claude Code)\n"),
            ("claude", "--help"): _completed(stdout=_CLAUDE_HELP),
        }
        results = check_live_shapes(
            "claude", runner=_runner(answers), which=lambda name: "/bin/claude"
        )
        assert [r.status for r in results] == ["ok", "ok"]
        assert all(r.source == "live" for r in results)

    def test_codex_live_ok_including_exec_help(self):
        answers = {
            ("codex", "--version"): _completed(stdout="codex-cli 0.166.0\n"),
            ("codex", "--help"): _completed(stdout=_CODEX_HELP),
            ("codex", "exec", "--help"): _completed(stdout=_CODEX_EXEC_HELP),
        }
        results = check_live_shapes(
            "codex", runner=_runner(answers), which=lambda name: "/bin/codex"
        )
        assert [r.shape for r in results] == ["version", "help", "exec-help"]
        assert all(r.ok for r in results)

    def test_ollama_live_ok_including_list(self):
        answers = {
            ("ollama", "--version"): _completed(stdout="ollama version is 0.9.0\n"),
            ("ollama", "--help"): _completed(stdout=_OLLAMA_HELP),
            ("ollama", "list"): _completed(stdout=RECORDED_SAMPLES[("ollama", "list")]),
        }
        results = check_live_shapes(
            "ollama", runner=_runner(answers), which=lambda name: "/bin/ollama"
        )
        assert all(r.ok for r in results)

    def test_out_of_range_version_is_drift_live(self):
        answers = {
            ("codex", "--version"): _completed(stdout="codex-cli 0.999.0\n"),
            ("codex", "--help"): _completed(stdout=_CODEX_HELP),
            ("codex", "exec", "--help"): _completed(stdout=_CODEX_EXEC_HELP),
        }
        results = check_live_shapes(
            "codex", runner=_runner(answers), which=lambda name: "/bin/codex"
        )
        assert results[0].status == "drift"
        assert "newer than the newest verified" in results[0].problems[0]

    def test_out_of_range_version_can_be_left_to_the_caller(self):
        # Preflight already warns on the range; the shape probe must
        # not double-report it there.
        answers = {
            ("codex", "--version"): _completed(stdout="codex-cli 0.999.0\n"),
            ("codex", "--help"): _completed(stdout=_CODEX_HELP),
            ("codex", "exec", "--help"): _completed(stdout=_CODEX_EXEC_HELP),
        }
        results = check_live_shapes(
            "codex",
            runner=_runner(answers),
            which=lambda name: "/bin/codex",
            include_version_range=False,
        )
        assert all(r.ok for r in results)

    def test_help_missing_a_flag_is_drift_live(self):
        answers = {
            ("claude", "--version"): _completed(stdout="2.1.220 (Claude Code)\n"),
            ("claude", "--help"): _completed(stdout="Usage: claude\n"),
        }
        results = check_live_shapes(
            "claude", runner=_runner(answers), which=lambda name: "/bin/claude"
        )
        assert results[1].status == "drift"
        assert "--output-format" in results[1].problems[0]

    def test_help_nonzero_exit_is_drift_live(self):
        answers = {
            ("claude", "--version"): _completed(stdout="2.1.220 (Claude Code)\n"),
            ("claude", "--help"): _completed(stderr="boom", returncode=2),
        }
        results = check_live_shapes(
            "claude", runner=_runner(answers), which=lambda name: "/bin/claude"
        )
        assert results[1].status == "drift"
        assert (
            "expected `claude --help` to exit 0, got exit 2" in results[1].problems[0]
        )

    def test_ollama_list_server_down_is_unavailable_not_drift(self):
        answers = {
            ("ollama", "--version"): _completed(stdout="ollama version is 0.9.0\n"),
            ("ollama", "--help"): _completed(stdout=_OLLAMA_HELP),
            ("ollama", "list"): _completed(
                stderr="Error: could not connect to ollama server", returncode=1
            ),
        }
        results = check_live_shapes(
            "ollama", runner=_runner(answers), which=lambda name: "/bin/ollama"
        )
        assert results[-1].status == "unavailable"
        assert "table shape not probed" in results[-1].detail

    def test_ollama_list_can_be_excluded(self):
        answers = {
            ("ollama", "--version"): _completed(stdout="ollama version is 0.9.0\n"),
            ("ollama", "--help"): _completed(stdout=_OLLAMA_HELP),
        }
        results = check_live_shapes(
            "ollama",
            runner=_runner(answers),
            which=lambda name: "/bin/ollama",
            include_list=False,
        )
        assert [r.shape for r in results] == ["version", "help"]

    def test_probe_timeout_is_unavailable(self):
        def run(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, 15)

        results = check_live_shapes(
            "claude", runner=run, which=lambda name: "/bin/claude"
        )
        assert all(r.status == "unavailable" for r in results)
        assert "expected `claude --version` to run" in results[0].problems[0]

    def test_unknown_cli_raises(self):
        with pytest.raises(ValueError, match="unknown CLI"):
            check_live_shapes("gemini")


# ---------------------------------------------------------------------------
# CLI entry point and preflight wiring
# ---------------------------------------------------------------------------


class TestMain:
    def test_recorded_only_passes(self, capsys):
        assert main(["check-shapes"]) == 0
        out = capsys.readouterr().out
        assert "ok claude/stream-json (recorded)" in out
        assert "ok codex/rollout-jsonl (recorded)" in out

    def test_cli_filter(self, capsys):
        assert main(["check-shapes", "--cli", "ollama"]) == 0
        out = capsys.readouterr().out
        assert "ollama/list" in out and "claude/" not in out

    def test_unavailable_live_is_a_printed_skip(self, capsys):
        unavailable = ShapeCheckResult(
            cli="claude",
            shape="live",
            source="live",
            status="unavailable",
            detail="claude not found on PATH; live shapes not probed",
        )
        with patch.object(cli_contract, "check_shapes", return_value=[unavailable]):
            assert main(["check-shapes", "--live"]) == 0
        out = capsys.readouterr().out
        assert "SKIP claude/live (live)" in out
        # The honest limit is printed, not buried in a docstring.
        assert "recorded" in out and "authenticated" in out

    def test_require_live_fails_on_unavailable(self, capsys):
        unavailable = ShapeCheckResult(
            cli="ollama",
            shape="list",
            source="live",
            status="unavailable",
            detail="table shape not probed (server down?)",
        )
        with patch.object(cli_contract, "check_shapes", return_value=[unavailable]):
            assert main(["check-shapes", "--require-live"]) == 1
        assert "SKIP ollama/list" in capsys.readouterr().out

    def test_drift_fails(self, capsys):
        drift = ShapeCheckResult(
            cli="codex",
            shape="exec-help",
            source="live",
            status="drift",
            problems=("expected --help text to contain '--cd'",),
        )
        with patch.object(cli_contract, "check_shapes", return_value=[drift]):
            assert main(["check-shapes", "--live"]) == 1
        captured = capsys.readouterr()
        assert "DRIFT codex/exec-help (live)" in captured.out
        assert "shape contract failed" in captured.err


class TestPreflightWiring:
    def test_shape_drift_warns_and_never_blocks(self, caplog):
        drift = ShapeCheckResult(
            cli="claude",
            shape="help",
            source="live",
            status="drift",
            problems=("expected --help text to contain '--effort'",),
        )
        profile = AgentProfile(backend="claude", mode="native", model="", effort="")
        with (
            patch.object(
                cli_contract, "check_live_shapes", return_value=[drift]
            ) as probe,
            patch.object(preflight, "check_claude_cli") as mode_check,
            caplog.at_level(logging.WARNING, logger="claude_on_the_fly.preflight"),
        ):
            preflight._check_agent_cli(profile)  # must not raise
        mode_check.assert_called_once()
        probe.assert_called_once_with(
            "claude", include_version_range=False, include_list=False
        )
        assert "cli shape contract: claude/help drifted" in caplog.text
        assert "--effort" in caplog.text

    def test_ollama_mode_probes_the_launcher_too(self):
        profile = AgentProfile(backend="codex", mode="ollama", model="", effort="")
        with (
            patch.object(cli_contract, "check_live_shapes", return_value=[]) as probe,
            patch.object(preflight, "check_ollama_mode") as mode_check,
        ):
            preflight._check_agent_cli(profile)
        mode_check.assert_called_once_with("codex")
        assert [call.args[0] for call in probe.call_args_list] == ["codex", "ollama"]

    def test_shape_probe_failure_never_blocks_startup(self):
        profile = AgentProfile(backend="claude", mode="native", model="", effort="")
        with (
            patch.object(
                cli_contract,
                "check_live_shapes",
                side_effect=RuntimeError("probe exploded"),
            ),
            patch.object(preflight, "check_claude_cli") as mode_check,
        ):
            preflight._check_agent_cli(profile)  # must not raise
        mode_check.assert_called_once()


class TestCheckShapeSample:
    def test_drift_becomes_a_verdict(self):
        result = check_shape_sample("ollama", "list", "")
        assert result.status == "drift"
        assert result.problems and not result.ok


class TestDescribeAndConditionals:
    def test_null_and_dict_actuals_are_named(self):
        records = _records("claude", "stream-json")
        records[5]["compact_result"] = None
        records[-1]["result"] = {"text": "done"}
        problems = _problems("claude", "stream-json", _text(records))
        assert "field 'compact_result' expected str, got null" in problems
        assert "field 'result' expected str, got dict (keys: text)" in problems

    def test_non_dict_block_and_thinking_block(self):
        records = _records("claude", "stream-json")
        records[1]["message"]["content"] = ["just text", {"type": "thinking"}]
        problems = _problems("claude", "stream-json", _text(records))
        assert "content[0]' expected dict, got str 'just text'" in problems
        assert "'thinking'" in problems

    def test_check_shapes_live_appends_probes(self):
        live = ShapeCheckResult(
            cli="codex", shape="help", source="live", status="ok", detail="fine"
        )
        with patch.object(
            cli_contract, "check_live_shapes", return_value=[live]
        ) as probe:
            results = cli_contract.check_shapes(("codex",), live=True)
        probe.assert_called_once_with("codex")
        assert results[-1] is live
        assert results[0].source == "recorded"

    def test_main_prints_unknown_events(self, capsys):
        result = ShapeCheckResult(
            cli="claude",
            shape="stream-json",
            source="recorded",
            status="ok",
            detail="7 lines",
            unknown_events=("rate_limit_event",),
        )
        with patch.object(cli_contract, "check_shapes", return_value=[result]):
            assert main(["check-shapes"]) == 0
        assert "unknown events: rate_limit_event" in capsys.readouterr().out


def test_a_raw_line_separator_inside_a_string_is_not_a_line_break():
    # JSON allows U+2028 and U+0085 unescaped, and codex writes them raw: a
    # real 0.179.0 rollout on Avery (2026-12-21) carried two. str.splitlines()
    # breaks a line there, so a well-formed record read as invalid JSON.
    records = _records("codex", "rollout-jsonl")
    records[0]["payload"]["note"] = "before\u2028after\x85end"
    text = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
    assert "\u2028" in text
    parse_shape_sample("codex", "rollout-jsonl", text, strict_unknown=True)

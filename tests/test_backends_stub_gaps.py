"""Gap tests for the scripted stub backend: scenario errors, history and delay."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly.backends import stub
from claude_on_the_fly.backends.stub import StubBackend


@pytest.fixture(autouse=True)
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    root = tmp_path / "data"
    root.mkdir()
    monkeypatch.setattr(agent, "DATA_DIR", root)
    return root


def scenario_backend(root: Path, text: str) -> StubBackend:
    path = root / "scenario.yaml"
    path.write_text(text, encoding="utf-8")
    return StubBackend(scenario_path=path)


async def reply(backend: StubBackend, tmp_path: Path, prompt: str = "hi") -> str:
    response = await backend.run(tmp_path / "ws", "s", prompt, "slack")
    return response.body


# -- numeric coercion ------------------------------------------------------------


def test_safe_float_turns_garbage_into_zero() -> None:
    assert stub._safe_float("not a number") == 0.0
    assert stub._safe_float("1.5") == 1.5
    assert stub._safe_float(float("inf")) == 0.0
    assert stub._safe_float(["x"]) == 0.0
    assert stub._safe_float(True) == 0.0


async def test_garbage_cost_in_a_scenario_does_not_crash_the_turn(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(
        data_dir, "default:\n  reply: ok\n  cost: lots\n  duration: [1]\n"
    )
    response = await backend.run(tmp_path / "ws", "s", "hi", "slack")
    assert (response.body, response.cost, response.duration) == ("ok", 0.0, 0.0)


# -- scenario file resolution ------------------------------------------------------


async def test_config_named_scenario_resolves_against_the_data_dir(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, tmp_path: Path
) -> None:
    (data_dir / "scripts").mkdir()
    (data_dir / "scripts" / "reply.yaml").write_text(
        "default:\n  reply: from config\n", encoding="utf-8"
    )
    monkeypatch.setenv("COTF_STUB_SCENARIO", "scripts/reply.yaml")

    assert await reply(StubBackend(), tmp_path) == "from config"


async def test_scenario_file_vanishing_after_construction_is_reported(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(data_dir, "default:\n  reply: ok\n")
    (data_dir / "scenario.yaml").unlink()

    with pytest.raises(ValueError, match="stub scenario unreadable"):
        await reply(backend, tmp_path)


async def test_invalid_yaml_scenario_is_reported(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(data_dir, "default: [unclosed\n")
    with pytest.raises(ValueError, match="not valid YAML"):
        await reply(backend, tmp_path)


async def test_empty_scenario_falls_back_to_echo(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(data_dir, "")
    assert await reply(backend, tmp_path, "ping") == "[stub] ping"


async def test_scenario_must_be_a_mapping(data_dir: Path, tmp_path: Path) -> None:
    backend = scenario_backend(data_dir, "- just\n- a list\n")
    with pytest.raises(ValueError, match="must be a mapping"):
        await reply(backend, tmp_path)


# -- rule selection ----------------------------------------------------------------


async def test_rules_must_be_a_list(data_dir: Path, tmp_path: Path) -> None:
    backend = scenario_backend(data_dir, "rules: {match: x}\n")
    with pytest.raises(ValueError, match="rules must be a list"):
        await reply(backend, tmp_path)


async def test_each_rule_must_be_a_mapping(data_dir: Path, tmp_path: Path) -> None:
    backend = scenario_backend(data_dir, "rules:\n  - just a string\n")
    with pytest.raises(ValueError, match="rule must be a mapping"):
        await reply(backend, tmp_path)


async def test_default_must_be_a_mapping(data_dir: Path, tmp_path: Path) -> None:
    backend = scenario_backend(data_dir, "default: nope\n")
    with pytest.raises(ValueError, match="default must be a mapping"):
        await reply(backend, tmp_path)


async def test_turn_regex_and_criteria_less_rules_are_skipped(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(
        data_dir,
        """
default:
  reply: fallback
rules:
  - turn: 2
    reply: second turn only
  - match_regex: "^deploy \\\\d+$"
    reply: numbered deploy
  - reply: no criteria so never matches
""",
    )
    # Turn 1: the turn-2 rule is skipped, the regex misses, the bare rule is
    # ignored, so the default answers.
    assert await reply(backend, tmp_path, "deploy now") == "fallback"
    # Turn 2 of the same session picks the turn rule.
    assert await reply(backend, tmp_path, "deploy 7") == "second turn only"
    # A fresh session reaches the regex rule.
    other = await backend.run(tmp_path / "ws", "fresh", "deploy 7", "slack")
    assert other.body == "numbered deploy"


# -- session store -----------------------------------------------------------------


async def test_history_skips_blank_corrupt_and_non_object_lines(
    tmp_path: Path,
) -> None:
    backend = StubBackend()
    workspace = tmp_path / "ws"
    log = workspace / ".cotf-stub" / "sessions" / "s.jsonl"
    log.parent.mkdir(parents=True)
    log.write_text(
        "\n".join(
            [
                "",
                "{this is not json",
                "[1, 2]",
                json.dumps({"role": "user", "turn": 1}),
                json.dumps({"role": "assistant", "turn": 1, "tokens": 10}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    response = await backend.run(
        workspace, "s", "next [[stub:reply=turn {turn}]]", "slack"
    )

    assert response.body == "turn 2"
    assert response.context_tokens > 10


def test_session_path_refuses_a_symlinked_session_dir(tmp_path: Path) -> None:
    backend = StubBackend()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (workspace / ".cotf-stub").symlink_to(tmp_path / "elsewhere")

    with pytest.raises(ValueError, match="crosses a symlink"):
        backend._session_path(workspace, "s")
    assert backend.session_log_path(workspace, "s") is None


def test_session_path_refuses_a_resolved_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    backend = StubBackend()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "s.jsonl":
            return Path("/somewhere/else/s.jsonl")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(ValueError, match="escapes the workspace"):
        backend._session_path(workspace, "s")


def test_append_refuses_symlinked_file_and_directory(tmp_path: Path) -> None:
    backend = StubBackend()
    target = tmp_path / "target.jsonl"
    target.write_text("")
    linked_file = tmp_path / "sessions" / "linked.jsonl"
    linked_file.parent.mkdir()
    linked_file.symlink_to(target)
    with pytest.raises(ValueError, match="crosses a symlink"):
        backend._append(linked_file, {"role": "user"})
    assert target.read_text() == ""

    real_dir = tmp_path / "real"
    real_dir.mkdir()
    linked_dir = tmp_path / "linked-dir"
    linked_dir.symlink_to(real_dir)
    with pytest.raises(ValueError, match="crosses a symlink"):
        backend._append(linked_dir / "s.jsonl", {"role": "user"})
    assert list(real_dir.iterdir()) == []


# -- directives and delays ---------------------------------------------------------


async def test_progress_directive_reaches_the_sink(tmp_path: Path) -> None:
    seen: list[str] = []
    token = agent.set_progress_sink(seen.append)
    try:
        await StubBackend().run(
            tmp_path, "s", "go [[stub:progress=halfway there]]", "slack"
        )
    finally:
        agent.reset_progress_sink(token)
    assert seen == ["halfway there"]


async def test_empty_tool_directive_parts_are_ignored(tmp_path: Path) -> None:
    response = await StubBackend().run(
        tmp_path, "s", "go [[stub:tools=Bash:2,, Read ,]]", "slack"
    )
    assert response.tool_counts == {"Bash": 2, "Read": 1}


async def test_unknown_error_kind_is_refused_before_any_output(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown stub error kind: 'bogus'"):
        await StubBackend().run(tmp_path, "s", "x [[stub:error=bogus]]", "slack")
    assert not (tmp_path / ".cotf-stub").exists()


@pytest.mark.parametrize("delay", ["soon", "-3", ".nan", ".inf"])
async def test_unusable_scripted_delay_means_no_delay(
    data_dir: Path, tmp_path: Path, delay: str
) -> None:
    backend = scenario_backend(
        data_dir, f"default:\n  reply: ok\n  delay_seconds: {delay}\n"
    )
    # A timeout of 0 would fire immediately if the delay had been honoured.
    response = await backend.run(tmp_path / "ws", "s", "hi", "slack", timeout=0)
    assert response.body == "ok"


async def test_scripted_delay_past_the_timeout_times_out(
    data_dir: Path, tmp_path: Path
) -> None:
    backend = scenario_backend(data_dir, "default:\n  reply: ok\n  delay_seconds: 30\n")

    with pytest.raises(TimeoutError, match="scripted delay"):
        await backend.run(tmp_path / "ws", "s", "hi", "slack", timeout=0.01)
    # The turn never started, so nothing was recorded for it.
    assert not (tmp_path / "ws" / ".cotf-stub").exists()


# -- skills ------------------------------------------------------------------------


async def test_skills_accept_mapping_items_and_drop_nameless_ones(
    data_dir: Path,
) -> None:
    backend = scenario_backend(
        data_dir,
        """
skills:
  - {name: deploy, description: Ships it}
  - {name: bare}
  - {description: nameless}
  - [listed]
""",
    )
    assert await backend.list_skills() == [
        ("deploy", "Ships it"),
        ("bare", ""),
        ("listed", ""),
    ]


async def test_without_scripted_skills_one_default_skill_is_offered(
    data_dir: Path,
) -> None:
    backend = scenario_backend(data_dir, "default:\n  reply: ok\n")
    assert await backend.list_skills() == [
        ("stub-echo", "Scripted stub skill (test only)")
    ]

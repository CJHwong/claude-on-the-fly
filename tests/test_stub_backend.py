"""Stub backend contract: deterministic, scriptable, no API/CLI/network."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly.backends.stub import StubBackend
from claude_on_the_fly.quota import AccountExhaustedError


async def test_echo_and_session_continuity(tmp_path: Path) -> None:
    backend = StubBackend(clock=lambda: 1000.0)
    first = await backend.run(tmp_path, "s1", "hello", "slack", user_name="u")
    second = await backend.run(tmp_path, "s1", "again", "slack")
    assert first.body == "[stub] hello"
    assert second.body == "[stub] again"
    assert second.context_tokens > first.context_tokens
    log = backend.session_log_path(tmp_path, "s1")
    assert log is not None and log.exists()
    roles = [json.loads(line)["role"] for line in log.read_text().splitlines()]
    assert roles == ["user", "assistant", "user", "assistant"]
    assert backend.takeover_command(tmp_path, "s1") is None


async def test_deterministic_same_input_same_output(tmp_path: Path) -> None:
    a = StubBackend(clock=lambda: 1.0)
    b = StubBackend(clock=lambda: 1.0)
    ra = await a.run(tmp_path / "a", "s", "ping", "slack")
    rb = await b.run(tmp_path / "b", "s", "ping", "slack")
    assert (ra.body, ra.tokens_in, ra.tokens_out, ra.cost) == (
        rb.body,
        rb.tokens_in,
        rb.tokens_out,
        rb.cost,
    )


async def test_scenario_rules_and_fields(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    scenario = tmp_path / "scenario.yaml"
    scenario.write_text(
        """
default:
  reply: "default {turn}"
rules:
  - match: deploy
    reply: "deployed for {user_name}"
    tool_counts: {Bash: 2, Read: 1}
    tokens_in: 100
    tokens_out: 50
    cost: 0.25
    suggestions: ["next"]
    progress: ["working on it"]
skills:
  - [deploy-skill, "Deploys things"]
""",
        encoding="utf-8",
    )
    backend = StubBackend(scenario_path=scenario)
    seen: list[str] = []
    token = agent.set_progress_sink(seen.append)
    try:
        response = await backend.run(
            tmp_path / "ws", "s", "please deploy", "slack", user_name="op"
        )
    finally:
        agent.reset_progress_sink(token)
    assert response.body == "deployed for op"
    assert response.tool_counts == {"Bash": 2, "Read": 1}
    assert (response.tokens_in, response.tokens_out, response.cost) == (100, 50, 0.25)
    assert response.suggestions == ["next"]
    assert seen == ["working on it"]
    assert await backend.list_skills() == [("deploy-skill", "Deploys things")]
    other = await backend.run(tmp_path / "ws", "s", "hi", "slack")
    assert other.body == "default 2"


async def test_inline_directives(tmp_path: Path) -> None:
    backend = StubBackend()
    response = await backend.run(
        tmp_path, "s", "do it [[stub:reply=done]] [[stub:tools=Bash:3]]", "cron"
    )
    assert response.body == "done"
    assert response.tool_counts == {"Bash": 3}


@pytest.mark.parametrize(
    ("kind", "exc"),
    [
        ("timeout", TimeoutError),
        ("quota", AccountExhaustedError),
        ("quota_partial", AccountExhaustedError),
        ("auth", agent.AgentTurnError),
        ("partial", agent.AgentTurnError),
    ],
)
async def test_error_injection(tmp_path: Path, kind: str, exc: type) -> None:
    backend = StubBackend()
    with pytest.raises(exc):
        await backend.run(tmp_path, "s", f"x [[stub:error={kind}]]", "slack")


async def test_quota_partial_flags(tmp_path: Path) -> None:
    backend = StubBackend()
    with pytest.raises(AccountExhaustedError) as caught:
        await backend.run(tmp_path, "s", "x [[stub:error=quota_partial]]", "slack")
    assert caught.value.tools_started and caught.value.resume_ready
    with pytest.raises(AccountExhaustedError) as caught2:
        await backend.run(
            tmp_path, "s", "x [[stub:error=quota_partial_incomplete]]", "slack"
        )
    assert caught2.value.tools_started and not caught2.value.resume_ready


async def test_empty_reply_and_compact(tmp_path: Path) -> None:
    backend = StubBackend()
    empty = await backend.run(tmp_path, "s", "x [[stub:error=empty]]", "slack")
    assert empty.body == ""
    compaction = await backend.compact(tmp_path, "s")
    assert compaction is not None and compaction.ok
    missing = await backend.compact(tmp_path, "nope")
    assert missing is not None and not missing.ok


async def test_agent_run_via_config(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("AGENT_BACKEND", "stub")
    profile = agent.resolve_profile()
    assert (profile.backend, profile.mode, profile.model) == ("stub", "native", "stub")
    assert agent.current_backend_key() == "stub:native:stub"
    response = await agent.run(tmp_path, "s", "hello", "telegram")
    assert response.body == "[stub] hello"
    assert agent.resolve_session_log(tmp_path, "s") is not None


def test_stub_mode_rejected(monkeypatch) -> None:
    monkeypatch.setenv("AGENT_BACKEND", "stub")
    monkeypatch.setenv("STUB_MODE", "pty")
    with pytest.raises(ValueError, match="STUB_MODE"):
        agent.resolve_profile()


async def test_scenario_path_escape_refused(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("COTF_STUB_SCENARIO", "../outside.yaml")
    backend = StubBackend()
    with pytest.raises(ValueError, match="data dir"):
        await backend.run(tmp_path, "s", "hi", "slack")


async def test_unsafe_session_uuid_refused(tmp_path: Path) -> None:
    backend = StubBackend()
    with pytest.raises(ValueError, match="unsafe session"):
        await backend.run(tmp_path, "../escape", "hi", "slack")
    assert backend.session_log_path(tmp_path, "../escape") is None


async def test_attachments_stay_in_workspace(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    (tmp_path / "out.txt").write_text("x", encoding="utf-8")
    scenario = tmp_path / "s.yaml"
    scenario.write_text(
        "default:\n  reply: ok\n  attachments: [out.txt, ../secret.txt]\n",
        encoding="utf-8",
    )
    backend = StubBackend(scenario_path=scenario)
    response = await backend.run(tmp_path, "s", "hi", "slack")
    assert [p.name for p in response.attachments] == ["out.txt"]


async def test_jobs_evaluation_via_stub(monkeypatch, tmp_path: Path) -> None:
    """jobs min_tool_calls/success_marker exercised end-to-end via stub."""
    from claude_on_the_fly.jobs.agent_runner import _evaluate_response
    from claude_on_the_fly.jobs.core import Job

    monkeypatch.setenv("AGENT_BACKEND", "stub")
    job = Job(id="j", prompt="work", origin={}, min_tool_calls=2, success_marker="DONE")
    good = await agent.run(
        tmp_path, "j1", "work [[stub:reply=DONE]] [[stub:tools=Bash:2]]", "cron"
    )
    assert _evaluate_response(job, good).ok
    lazy = await agent.run(tmp_path, "j2", "work [[stub:reply=DONE]]", "cron")
    assert not _evaluate_response(job, lazy).ok
    unmarked = await agent.run(
        tmp_path, "j3", "work [[stub:reply=nope]] [[stub:tools=Bash:2]]", "cron"
    )
    assert not _evaluate_response(job, unmarked).ok

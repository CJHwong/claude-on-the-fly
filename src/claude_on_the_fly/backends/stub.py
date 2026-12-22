"""Deterministic stub agent backend: no agent API, no CLI, no network.

Selected with ``agent.backend: stub`` (or ``AGENT_BACKEND=stub``). It exists
so the whole daemon -- orchestrator, jobs, approvals plumbing, footer,
compaction, account-fallback shapes -- can be exercised in tests and local
development without Claude Code, Codex, Ollama, or any credential.

Behaviour is scriptable two ways, both deterministic:

- A scenario file (YAML or JSON) named by ``agent.stub.scenario`` /
  ``COTF_STUB_SCENARIO``, resolved inside the data dir. Shape::

      default:
        reply: "hello {user_name}, turn {turn}"
        tool_counts: {Bash: 1}
      rules:
        - match: "deploy"          # substring, or match_regex
          reply: "deployed"
        - match_regex: "^fail"
          error: quota             # timeout|quota|quota_partial|
                                   # quota_partial_incomplete|auth|empty|partial
      skills: [[stub-echo, "Echo skill"]]

  A rule may set any of: reply, error, tool_counts, skill_counts,
  tokens_in, tokens_out, cost, duration, model, suggestions, progress
  (list of interim narration lines), attachments (workspace-relative
  paths), delay_seconds.

- Inline prompt directives for ad-hoc tests, e.g. ``[[stub:error=quota]]``
  or ``[[stub:reply=done]]`` / ``[[stub:tools=Bash:2,Read:1]]``. Directives
  are stripped from the echoed prompt. They only exist in stub mode, which
  is itself the opt-in; a production deployment must never select stub.

Sessions persist as JSONL under ``<workspace>/.cotf-stub/sessions/`` so
``session_log_path`` (TUI tail) and history accumulation behave like a real
backend's store. Writes stay inside the workspace. The stub never spawns a
process and never touches the network, so it cannot become a way around
the sandbox or approvals: it runs where a real backend runs and can do
strictly less.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from claude_on_the_fly import settings
from claude_on_the_fly.quota import AccountExhaustedError

logger = logging.getLogger(__name__)

_SESSION_DIR = ".cotf-stub/sessions"
_SAFE_UUID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_DIRECTIVE_RE = re.compile(r"\[\[stub:([a-z_]+)=([^\]]*)\]\]")
_ERRORS = frozenset(
    {
        "timeout",
        "quota",
        "quota_partial",
        "quota_partial_incomplete",
        "auth",
        "empty",
        "partial",
    }
)
_CONTEXT_WINDOW = 200_000
# A scripted delay is for exercising timeout paths, not for wedging a turn:
# cap it well under any real turn timeout.
_MAX_DELAY_SECONDS = 60.0


def _safe_int(value: object, default: int = 0) -> int:
    """int() that cannot crash a turn on a corrupt history/scenario value."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return default
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_float(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return 0.0
    try:
        result = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return result if math.isfinite(result) else 0.0


def stub_allowed() -> bool:
    """Whether selecting the stub backend is permitted in this process.

    Production gate: the stub must be opted into explicitly with
    COTF_ALLOW_STUB=1, or be running under pytest (the test suite selects
    it via AGENT_BACKEND=stub without the env var). Anything else -- a
    production config typo or a copied test config -- refuses.

    The pytest branch requires BOTH signals: a non-empty
    PYTEST_CURRENT_TEST (pytest sets it per-test; an empty or inherited
    value in a daemon environment proves nothing) and pytest actually
    imported in this process. Either alone is forgeable by a copied
    environment; together they mean a test runner is really driving.
    """
    if os.environ.get("COTF_ALLOW_STUB", "").strip() in ("1", "true", "yes"):
        return True
    return bool(os.environ.get("PYTEST_CURRENT_TEST", "").strip()) and (
        "pytest" in sys.modules
    )


def require_stub_allowed() -> None:
    """Raise unless `stub_allowed()`. The gate every construction path hits."""
    if not stub_allowed():
        raise ValueError(
            "agent.backend=stub is refused outside tests: set "
            "COTF_ALLOW_STUB=1 to opt in explicitly, or choose a real "
            "backend (claude, codex)"
        )


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)


class StubBackend:
    """Scriptable, deterministic AgentBackend. Test/development only."""

    def __init__(
        self,
        model: str = "",
        scenario_path: Path | None = None,
        clock: Any = None,
    ) -> None:
        # Gate at construction, not only in resolve_profile: a caller that
        # builds an AgentProfile by hand and passes it to get_backend, or
        # imports StubBackend directly, must hit the same refusal. This is
        # the lowest layer every path funnels through.
        require_stub_allowed()
        self.model = model or "stub"
        self._scenario_path = (
            self._contained_scenario_path(scenario_path)
            if scenario_path is not None
            else None
        )
        self._clock = clock or time.time
        logger.error(
            "stub agent backend active: replies are scripted, no model is "
            "called. Never select agent.backend=stub in production; "
            "selection requires COTF_ALLOW_STUB=1 outside tests."
        )

    # -- scenario loading -------------------------------------------------

    @staticmethod
    def _contained_scenario_path(candidate: Path) -> Path:
        """Resolve a scenario path and refuse escapes from allowed roots.

        Allowed roots: the data dir (where operator config points) and --
        only while pytest is imported in this process -- the system temp
        dir, where tests write scenario fixtures. The temp allowance is
        pytest-gated so a production process cannot be pointed at a
        world-writable path, and so a hostile TMPDIR cannot widen the
        roots outside a test run. A relative path
        resolves against the data dir, never the process cwd. Resolution
        happens before the containment check, so a symlink inside an
        allowed root pointing out of it is refused by its target.
        """
        from claude_on_the_fly.agent import DATA_DIR

        path = Path(candidate).expanduser()
        if not path.is_absolute():
            path = DATA_DIR / path
        resolved = path.resolve()
        roots = [DATA_DIR.resolve()]
        if "pytest" in sys.modules:
            roots.append(Path(tempfile.gettempdir()).resolve())
        if not any(resolved.is_relative_to(root) for root in roots):
            raise ValueError(
                "stub scenario must stay inside the data dir "
                f"(or the system temp dir for tests): {candidate!r}"
            )
        return resolved

    def _scenario_file(self) -> Path | None:
        if self._scenario_path is not None:
            # Re-check at read time: the file (or a path component) could
            # have been swapped for an escaping symlink after construction.
            return self._contained_scenario_path(self._scenario_path)
        raw = settings.get("COTF_STUB_SCENARIO").strip()
        if not raw:
            return None
        # Config-named scenarios get the strict root only: the temp-dir
        # allowance exists for programmatic test fixtures, and a config
        # value pointing into a world-writable temp dir would let any
        # local writer script the replies.
        from claude_on_the_fly.agent import DATA_DIR

        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = DATA_DIR / candidate
        resolved = candidate.resolve()
        if not resolved.is_relative_to(DATA_DIR.resolve()):
            raise ValueError(
                f"agent.stub.scenario must stay inside the data dir: {raw!r}"
            )
        return resolved

    def _load_scenario(self) -> dict[str, Any]:
        path = self._scenario_file()
        if path is None:
            return {}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise ValueError(f"stub scenario unreadable: {path}: {exc}") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValueError(f"stub scenario is not valid YAML: {path}: {exc}") from exc
        if data is None:
            return {}
        if not isinstance(data, dict):
            raise ValueError(f"stub scenario must be a mapping: {path}")
        return data

    def _pick_rule(self, scenario: dict[str, Any], prompt: str, turn: int) -> dict:
        rules = scenario.get("rules") or []
        if not isinstance(rules, list):
            raise ValueError("stub scenario rules must be a list")
        for rule in rules:
            if not isinstance(rule, dict):
                raise ValueError("stub scenario rule must be a mapping")
            if "turn" in rule and _safe_int(rule["turn"], -1) != turn:
                continue
            match = rule.get("match")
            if match is not None and str(match) not in prompt:
                continue
            pattern = rule.get("match_regex")
            if pattern is not None and not re.search(str(pattern), prompt):
                continue
            if match is None and pattern is None and "turn" not in rule:
                continue
            return rule
        default = scenario.get("default") or {}
        if not isinstance(default, dict):
            raise ValueError("stub scenario default must be a mapping")
        return default

    # -- session store ------------------------------------------------------

    def _session_path(self, workspace: Path, session_uuid: str) -> Path:
        if not _SAFE_UUID.match(session_uuid) or ".." in session_uuid:
            raise ValueError(f"unsafe session uuid: {session_uuid!r}")
        root = Path(workspace).resolve()
        path = root / _SESSION_DIR / f"{session_uuid}.jsonl"
        # Refuse any symlink component between the workspace and the session
        # file: a planted `.cotf-stub -> /elsewhere` link would turn stub
        # history writes into writes outside the workspace. Containment of
        # the resolved path is checked too, for links above the workspace
        # spelling itself.
        current = root
        for part in (*Path(_SESSION_DIR).parts, f"{session_uuid}.jsonl"):
            current = current / part
            if current.is_symlink():
                raise ValueError(f"stub session path crosses a symlink: {current}")
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"stub session path escapes the workspace: {path}")
        return path

    def _read_history(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        events = []
        # split("\n"), not splitlines(): the writer terminates records
        # with "\n" only, and splitlines also breaks on U+2028/U+2029
        # inside a JSON string, shredding that record into two
        # unparseable halves and losing the turn from history.
        for line in path.read_text(encoding="utf-8").split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.append(event)
        return events

    def _append(self, path: Path, event: dict) -> None:
        if path.is_symlink() or path.parent.is_symlink():
            raise ValueError(f"stub session path crosses a symlink: {path}")
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(event, ensure_ascii=False) + "\n")

    # -- AgentBackend protocol ---------------------------------------------

    async def run(
        self,
        workspace: Path,
        session_uuid: str,
        prompt: str,
        platform: str,
        user_name: str = "unknown",
        channel_context: str = "dm",
        timeout: float | None = None,
        nudge_prompt: str | None = None,
        facts: dict[str, str] | None = None,
    ) -> Any:
        from claude_on_the_fly.agent import AgentTurnError, Response, progress_sink

        started = self._clock()
        directives = dict(_DIRECTIVE_RE.findall(prompt))
        clean_prompt = _DIRECTIVE_RE.sub("", prompt).strip()
        path = self._session_path(workspace, session_uuid)
        history = self._read_history(path)
        turn = sum(1 for e in history if e.get("role") == "user") + 1

        scenario = self._load_scenario()
        rule = dict(self._pick_rule(scenario, clean_prompt, turn))
        # Inline directives win over the scenario: they are the per-test
        # override a caller writes into the prompt itself.
        if "reply" in directives:
            rule["reply"] = directives["reply"]
        if "error" in directives:
            rule["error"] = directives["error"]
        if "tools" in directives:
            rule["tool_counts"] = _parse_tool_counts(directives["tools"])
        if "progress" in directives:
            rule["progress"] = [directives["progress"]]

        error = str(rule.get("error") or "")
        if error and error not in _ERRORS:
            raise ValueError(f"unknown stub error kind: {error!r}")

        try:
            delay = float(rule.get("delay_seconds") or 0)
        except (TypeError, ValueError):
            delay = 0.0
        if not math.isfinite(delay) or delay < 0:
            delay = 0.0
        delay = min(delay, _MAX_DELAY_SECONDS)
        if delay > 0:
            if timeout is not None and delay > timeout:
                await asyncio.sleep(timeout)
                raise TimeoutError("stub turn timed out (scripted delay)")
            await asyncio.sleep(delay)

        self._append(
            path,
            {
                "role": "user",
                "turn": turn,
                "platform": platform,
                "user_name": user_name,
                "channel_context": channel_context,
                "prompt": clean_prompt,
                "ts": started,
            },
        )

        sink = progress_sink()
        if sink is not None:
            for line in rule.get("progress") or []:
                sink(str(line))

        tool_counts = {
            str(k): _safe_int(v) for k, v in (rule.get("tool_counts") or {}).items()
        }
        if tool_counts or error in {
            "partial",
            "quota_partial",
            "quota_partial_incomplete",
        }:
            self._append(
                path,
                {
                    "role": "tool",
                    "turn": turn,
                    "tool_counts": tool_counts,
                    "ts": started,
                },
            )

        if error == "timeout":
            raise TimeoutError("stub turn timed out (scripted)")
        if error.startswith("quota"):
            raise AccountExhaustedError(
                "stub",
                tools_started=error != "quota",
                resume_ready=error == "quota_partial",
            )
        if error == "auth":
            raise AgentTurnError(
                "stub: scripted authentication failure",
                "The stub backend was scripted to fail authentication.",
            )
        if error == "partial":
            raise AgentTurnError(
                "stub: scripted failure after partial work",
                "The stub backend was scripted to fail after partial work.",
            )

        template = str(rule.get("reply") or "[stub] {prompt}")
        body = (
            ""
            if error == "empty"
            else _render(
                template,
                prompt=clean_prompt,
                turn=turn,
                history_count=len(history),
                session_uuid=session_uuid,
                user_name=user_name,
                platform=platform,
            )
        )
        tokens_in = _safe_int(
            rule.get("tokens_in"), _estimate_tokens(clean_prompt)
        ) or _estimate_tokens(clean_prompt)
        tokens_out = _safe_int(
            rule.get("tokens_out"), _estimate_tokens(body)
        ) or _estimate_tokens(body)
        context_tokens = (
            sum(
                _safe_int(e.get("tokens", 0))
                for e in history
                if e.get("role") == "assistant"
            )
            + tokens_in
            + tokens_out
        )
        self._append(
            path,
            {
                "role": "assistant",
                "turn": turn,
                "body": body,
                "tokens": tokens_in + tokens_out,
                "ts": started,
            },
        )
        return Response(
            body=body,
            attachments=_attachments(workspace, rule.get("attachments") or []),
            cost=_safe_float(rule.get("cost")),
            duration=_safe_float(rule.get("duration")),
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=str(rule.get("model") or self.model),
            tool_counts=tool_counts,
            skill_counts={
                str(k): _safe_int(v)
                for k, v in (rule.get("skill_counts") or {}).items()
            },
            suggestions=[str(s) for s in (rule.get("suggestions") or [])],
            context_tokens=context_tokens,
            context_window_size=_CONTEXT_WINDOW,
        )

    async def compact(
        self,
        workspace: Path,
        session_uuid: str,
        timeout: float | None = None,
    ) -> Any:
        from claude_on_the_fly.agent import Compaction

        path = self._session_path(workspace, session_uuid)
        history = self._read_history(path)
        if not history:
            return Compaction(ok=False, error="Nothing to compact.")
        pre = sum(_safe_int(e.get("tokens", 0)) for e in history)
        after = max(1, pre // 4)
        self._append(
            path,
            {
                "role": "compaction",
                "pre_tokens": pre,
                "conversation_tokens_after": after,
                "ts": self._clock(),
            },
        )
        return Compaction(
            ok=True, pre_tokens=pre, conversation_tokens_after=after, duration=0
        )

    def takeover_command(self, workspace: Path, session_uuid: str) -> str | None:
        # No interactive CLI exists to resume into; None is the honest
        # answer the protocol defines for that case.
        return None

    def session_log_path(self, workspace: Path, session_uuid: str) -> Path | None:
        try:
            path = self._session_path(workspace, session_uuid)
        except ValueError:
            return None
        return path if path.exists() else None

    async def list_skills(self) -> list[tuple[str, str]]:
        scenario = self._load_scenario()
        skills = scenario.get("skills")
        if isinstance(skills, list):
            out = []
            for item in skills:
                if isinstance(item, (list, tuple)) and item:
                    out.append((str(item[0]), str(item[1]) if len(item) > 1 else ""))
                elif isinstance(item, dict) and item.get("name"):
                    out.append((str(item["name"]), str(item.get("description", ""))))
            return out
        return [("stub-echo", "Scripted stub skill (test only)")]


def _parse_tool_counts(raw: str) -> dict[str, int]:
    counts: dict[str, int] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, _, count = part.partition(":")
        counts[name.strip()] = _safe_int(count.strip(), 1) if count.strip() else 1
    return counts


def _render(template: str, **values: Any) -> str:
    out = template
    for key, value in values.items():
        out = out.replace("{" + key + "}", str(value))
    return out


def _attachments(workspace: Path, raw: Any) -> list[Path]:
    out: list[Path] = []
    root = workspace.resolve()
    for item in raw:
        candidate = (workspace / str(item)).resolve()
        # Attachments are workspace-relative by contract; an escaping path
        # is dropped rather than followed, same posture as the outbox.
        if candidate.is_relative_to(root) and candidate.is_file():
            out.append(candidate)
    return out

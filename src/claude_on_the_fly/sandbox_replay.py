"""Read-only compatibility estimate for one trusted workspace or cron definition."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import replace
from pathlib import Path

from claude_on_the_fly import (
    agent,
    audit,
    commands,
    envfile,
    sandbox_ops,
    sandbox_routes,
)
from claude_on_the_fly.jobs.keys import safe_segment

# Only literal strings in common Code Mode call shapes. Never run JS, resolve
# shell variables or substitute values from other turns.
LITERAL = re.compile(
    r"""(?:\bcmd["']?\s*:\s*|\beval\(\s*load\([^)]*\)\s*\)\s*\(\s*|\b(?:run|sh|shell|exec|cmd|bash)\(\s*)(["'\x60])((?:\\.|(?!\1)[^\\]){1,40000})\1""",
    re.DOTALL,
)


def scripts(item):
    name = item.get("name")
    raw = item.get("input", item.get("arguments", ""))
    if not isinstance(raw, str):
        return
    if name == "exec":
        for match in LITERAL.finditer(raw[:120000]):
            yield re.sub(
                r"""\\([n"'\x60])""", lambda m: "\n" if m[1] == "n" else m[1], match[2]
            )
    elif name in {"exec_command", "shell", "shell_command"}:
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        if isinstance(obj, dict):
            cmd = obj.get("cmd", obj.get("command"))
            if isinstance(cmd, list) and len(cmd) >= 3 and cmd[-2] in {"-c", "-lc"}:
                cmd = cmd[-1]
            if isinstance(cmd, str):
                yield cmd


def workspaces(target: sandbox_ops.Target) -> set[Path]:
    kind, key = target
    root = agent.DATA_DIR / "workspaces"
    if kind == "slack":
        return {root / kind / k / key for k in ("channel", "mpim", "dm")}
    if kind == "telegram":
        return {root / kind / key}
    # Truncated keys and '_' are ambiguous. Use the queue's own origin.
    paths = {root / "scheduler" / key}
    for path in (agent.DATA_DIR / "jobs" / "done").glob("*.json"):
        if path.is_symlink() or path.name.endswith((".result.json", ".delivered.json")):
            continue
        try:
            data = json.loads(path.read_bytes())
            if data["origin"].get("entry") == key and data.get("session_key"):
                paths.add(root / "cron" / safe_segment(data["session_key"]))
        except (OSError, ValueError, KeyError, AttributeError, TypeError):
            continue
    return paths


def estimate(target: sandbox_ops.Target, since: float) -> Counter:
    from claude_on_the_fly import codex_state, transcript

    tools = {t.name: t for t in commands.load_tools()}
    profile = sandbox_routes.policy().selected.get(target)
    wanted = workspaces(target)
    counts = Counter()

    def check(script, cwd):
        try:
            variables = audit.assignments_in(script)
            for call in audit.commands_in(script):
                match = audit.invocation(call, set(tools), variables)
                if not match:
                    continue
                name, how = match
                args = call.argv[1:]
                tool = tools[name]
                if how != "bare":
                    verdict = "possible shim bypass"
                elif profile and not profile.permits(tool, args):
                    verdict = "profile denied"
                else:
                    verdict = audit.verdict(
                        replace(tool, allow_paths=frozenset()) if profile else tool,
                        args,
                        cwd,
                    )
                counts[f"{name} / {verdict}"] += 1
        except ValueError:
            counts["unparsed"] += 1

    roots = {envfile.codex_home() / "sessions"}
    for ws in wanted:
        roots.add(codex_state.home_dir(ws) / "sessions")
        for file in transcript.claude_session_dir(ws).rglob("*.jsonl"):
            if not file.is_symlink() and file.stat().st_mtime >= since:
                counts["Claude transcripts"] += 1
                for _, name, body in audit._tool_uses(file):
                    if (
                        name == "Bash"
                        and isinstance(body, dict)
                        and isinstance(body.get("command"), str)
                    ):
                        check(body["command"], ws)
    for root in roots:
        for file in root.rglob("rollout-*.jsonl"):
            if file.is_symlink() or file.stat().st_mtime < since:
                continue
            try:
                with file.open("rb") as stream:
                    metadata = json.loads(stream.readline())["payload"]
                    cwd = Path(metadata["cwd"])
                    if cwd not in wanted:
                        continue
                    counts["Codex transcripts"] += 1
                    if (
                        isinstance(metadata.get("source"), dict)
                        and "subagent" in metadata["source"]
                    ):
                        counts["including subagents"] += 1
                    for line in stream:
                        if b'"response_item"' in line:
                            for script in scripts(json.loads(line)["payload"]):
                                check(script, cwd)
            except (OSError, ValueError, KeyError, AttributeError, TypeError):
                counts["unparsed files"] += 1
    return counts

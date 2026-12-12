"""Inspect a rollout without dispatching real work or opening a chat listener."""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter

from claude_on_the_fly import (
    agent,
    commands,
    cron,
    envfile,
    heartbeat,
    sandbox,
    settings,
)
from claude_on_the_fly import sandbox_ops as ops
from claude_on_the_fly import sandbox_routes as routes


def register(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="action", required=True)
    for action in ("plan", "status", "failures", "verify", "pause", "resume"):
        p = sub.add_parser(action)
        if action != "status":
            group = p.add_mutually_exclusive_group(
                required=action in ("pause", "resume")
            )
            for name in ("job", "slack", "telegram"):
                group.add_argument("--" + name, metavar="ID")
        if action in ("plan", "failures"):
            p.add_argument("--since", default="24h", help="Look back e.g. 6h or 3d")
        if action == "plan":
            p.add_argument(
                "--replay",
                action="store_true",
                help="Estimate CLI compatibility for a selected workload",
            )
        if action == "verify":
            p.add_argument(
                "--live",
                action="store_true",
                help="Run private live model and resume checks (uses quota)",
            )
            p.add_argument(
                "--aws-profile", help="Also check this named AWS account with STS"
            )
            p.add_argument(
                "--google",
                action="store_true",
                help="Also check Gmail through the protected gws adapter",
            )


def runtime(daemon: str) -> dict | None:
    state = agent.DATA_DIR / "state"
    pid = heartbeat.live_pid(daemon, state_dir=state)
    if pid is None:
        return None
    try:
        data = json.loads((state / f"{daemon}.json").read_bytes())
        if data["pid"] == pid and isinstance(data.get("sandbox"), dict):
            return data["sandbox"]
    except (ValueError, OSError, KeyError, TypeError):
        pass
    return {}


def label(entry: dict) -> str:
    return entry["mode"] + ("/" + entry["profile"] if entry.get("profile") else "")


def report(plan: bool) -> int:
    stale = []
    worker = {}
    for daemon in ops.DAEMONS:
        wanted = ops.snapshot(daemon)
        loaded = runtime(daemon)
        if daemon == "jobs" and loaded:
            worker = loaded.get("routes", {})
        state = (
            "stopped"
            if loaded is None
            else "unknown"
            if not loaded
            else "current"
            if loaded.get("id") == wanted["id"]
            else "STALE"
        )
        if state in ("unknown", "STALE"):
            stale.append(daemon)
        policy = loaded or {}
        print(
            daemon,
            state,
            "loaded",
            policy.get("id", "-")[:12],
            "candidate",
            wanted["id"][:12],
            "startup",
            policy.get("startup", "-"),
        )
        tables = policy.get("routes", {})
        for kind, entries in (wanted["routes"] if plan else tables).items():
            old = tables.get(kind, {})
            for key in sorted(entries.keys() | old.keys()):
                before = old.get(key, old.get(""))
                after = entries.get(key, entries[""])
                text = label(after)
                if plan and before and before != after:
                    text = (
                        label(before)
                        + " -> "
                        + text
                        + (" (rules changed)" if label(before) == text else "")
                    )
                print("  ", kind, key or "default", text)
    queue_counts = Counter()
    for path in (agent.DATA_DIR / "jobs" / "new").glob("*.json"):
        try:
            data = json.loads(path.read_bytes())
            origin = data["origin"]
            reason = ops.held(data)
            target = routes.target_for(origin)
            old = worker.get(target[0], {})
            before = old.get(target[1], old.get(""))
            if plan and before and before != ops.stamp(target):
                queue_counts[
                    f"{' '.join(target)} affected"
                    + (f", held ({reason})" if reason else "")
                ] += 1
            elif reason:
                queue_counts[f"{' '.join(target)} held ({reason})"] += 1
            elif "sandbox_policy" not in data:
                queue_counts["unpinned (dispatch policy applies)"] += 1
            else:
                queue_counts["matching policy"] += 1
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            queue_counts["unreadable"] += 1
    print("Pending", sum(queue_counts.values()))
    for desc, count in queue_counts.items():
        print("  ", count, desc)
    for path in ops.directory().glob("pause-*"):
        print("Paused", path.read_text().strip())
    if stale:
        print("Restart or inspect", ", ".join(stale))
    return int(bool(stale) and not plan)


def failures(target: ops.Target | None, since: float) -> None:
    counts = Counter()
    for file in ops.directory().glob("failures-*.jsonl"):
        for line in file.read_bytes().splitlines():
            try:
                when, kind, key, reason, tool, profile = json.loads(line)
                if (
                    when >= since
                    and (not target or target == (kind, key))
                    and reason in ops.HINTS
                ):
                    counts[kind, key, reason, tool, profile] += 1
            except (ValueError, TypeError):
                continue
    print("Failure signals", sum(counts.values()))
    for (kind, key, reason, tool, profile), count in counts.most_common():
        print(count, kind, key, profile, tool, reason, "—", ops.HINTS[reason])


def run(args: argparse.Namespace) -> int:
    try:
        return _run(args)
    except (ValueError, OSError, RuntimeError) as exc:
        print("Sandbox check failed —", exc, file=sys.stderr)
        return 2


def _run(args: argparse.Namespace) -> int:
    envfile.load_into_process()
    action = args.action
    target = next(
        (
            (name, getattr(args, name))
            for name in ("job", "slack", "telegram")
            if getattr(args, name, None)
        ),
        None,
    )
    if target and not re.fullmatch(r"[a-zA-Z0-9_-]+", target[1]):
        raise ValueError("Use an exact workload identifier")
    if action == "resume" and target:
        ops.switch(target).unlink(missing_ok=True)
        print("Resumed", *target)
        return 0
    if action in ("plan", "failures"):
        m = re.fullmatch(r"([1-9][0-9]*)(h|d)", args.since)
        if not m:
            raise ValueError("Use a lookback like 24h or 3d")
        since = time.time() - int(m[1]) * (3600 if m[2] == "h" else 86400)
        if action == "failures":
            failures(target, since)
            return 0
    if action == "pause" and target:
        ops.directory().mkdir(parents=True, exist_ok=True, mode=0o700)
        ops.switch(target).write_text(" ".join(target))
        print("Paused", *target, "— active runs continue, scheduled fires are skipped")
        return 0
    cfg = settings.operator_settings()
    if cfg.exists():
        doc = settings.read_document(cfg)
        if not isinstance(doc.get("sandbox", {}), dict):
            raise ValueError("sandbox requires a mapping")
        if doc.get("commands"):
            commands.parse_tools(doc["commands"], source=str(cfg))
    settings.check_operator_settings()
    sandbox.default_mode()
    sandbox.egress_mode()
    if action == "status":
        return report(False)
    entries = {}
    if routes.policy().jobs or (target and target[0] == "job"):
        entries = {
            e.name: e
            for e in cron._scheduled_entries(cron.resolve_config_path())
            if e.kind != "retention"
        }
    if target:
        if target[0] == "job" and target[1] not in entries:
            raise ValueError("Unknown scheduled job definition")
        entry = entries.get(target[1]) if target[0] == "job" else None
        if entry and entry.command:
            print(*target, "shell", label(ops.stamp(target, shell=True)), flush=True)
        if not entry or entry.has_prompt:
            print(*target, "agent", label(ops.stamp(target)), flush=True)
    if action == "verify":
        from claude_on_the_fly import sandbox_verify

        return sandbox_verify.launch(
            args,
            target,
            entries.get(target[1]) if target and target[0] == "job" else None,
        )
    report(True)
    print(
        "Unprofiled workloads share grants. Channel selection does not restrict Slack recipients."
    )
    if args.replay:
        if not target:
            raise ValueError("Select --job, --slack or --telegram for replay")
        from claude_on_the_fly import sandbox_replay

        counts = sandbox_replay.estimate(target, since)
        print(
            "CLI estimate from transcripts modified in",
            args.since,
            "— only attributable workspaces and literal calls",
        )
        for item, count in sorted(counts.items()):
            print(count, item)
        if not counts:
            print("No attributable history. Compatibility unknown.")
    return 0

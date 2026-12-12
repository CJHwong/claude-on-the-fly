"""Operator-visible policy stamps, pause switches and bounded diagnostics."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
import time
from pathlib import Path

from claude_on_the_fly import sandbox_routes as routes
from claude_on_the_fly import settings

Target = tuple[str, str]
DAEMONS = ("slack", "telegram", "cron", "jobs")
HINTS = {
    "profile": "Check sandbox.profiles tools and exact arguments",
    "command": "Check commands.tools allow, read-only and path rules",
    "exit": "Check the host CLI, login and provider scope",
    "destination": "Check profile hosts and egress rules",
    "credential": "Check profile credentials and broker method/path scope",
    "timeout": "Check hook connectivity and the workload timeout",
    "filesystem": "Check workspace and extra_paths or write_paths",
    "missing": "Check PATH, executable installation and shim resolution",
    "worker": "Inspect the turn log and success checks",
    "paused": "Resume the workload after investigation",
}
logger = logging.getLogger(__name__)


def digest(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str).encode()
    ).hexdigest()


def directory() -> Path:
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / "state" / "sandbox"


def switch(target: Target) -> Path:
    return directory() / ("pause-" + digest(target))


def paused(target: Target) -> bool:
    return switch(target).exists()


def failure(reason: str, turn: routes.Turn | None, tool: str = "") -> None:
    """Only fixed categories, operator tool names and trusted routing IDs."""
    if not turn or not turn.target:
        return
    now = int(time.time())
    doc = [now, *turn.target, reason, tool, turn.profile.name if turn.profile else ""]
    try:
        directory().mkdir(parents=True, exist_ok=True, mode=0o700)
        # Ring of UTC day buckets. Filter by timestamp on read after long gaps.
        path = directory() / f"failures-{now // 86400 % 8}.jsonl"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags, 0o600), "ab") as stream:
            if os.fstat(stream.fileno()).st_size > 2**20:
                stream.truncate(0)
            stream.write((json.dumps(doc) + "\n").encode())
    except OSError:
        logger.warning("cannot record sandbox diagnostics")


def classify(error: object) -> str:
    text = str(error).lower()
    if isinstance(error, TimeoutError) or "timed out" in text or "timeout" in text:
        return "timeout"
    if (
        isinstance(error, PermissionError)
        or "operation not permitted" in text
        or "read-only file system" in text
    ):
        return "filesystem"
    if isinstance(error, FileNotFoundError) or "command not found" in text:
        return "missing"
    return "worker"


def stamp(target: Target, *, shell: bool = False) -> dict:
    from claude_on_the_fly import sandbox

    p = routes.policy()
    kind, key = target
    if kind == "job":
        mode = (p.shell(key) or "off") if shell else p.scheduled(key)
    else:
        mode = p.chat(kind, key)
    mode = mode or sandbox.default_mode()
    profile = p.selected.get(target)
    value = {"mode": mode, "profile": profile.name if profile else ""}
    if mode != "off":
        value["rules"] = digest(
            [
                profile.raw if profile else None,
                sandbox.egress_mode(),
                settings.bundled("commands"),
                settings.startup_value("commands"),
                settings.startup_value("agent.codex.chatgpt_via_broker"),
            ]
        )
    return value


def queue_stamp(target: Target) -> dict:
    """Also pin next-turn filesystem and network settings for queued work."""
    value = stamp(target)
    if value["mode"] != "off":
        value["grants"] = digest(
            [
                {
                    key: settings.get(field.env)
                    for key, field in settings.FIELDS.items()
                    if key.startswith("sandbox.")
                    and key not in ("sandbox.mode", "sandbox.egress")
                },
                settings.operator("egress"),
            ]
        )
    return value


def snapshot(daemon: str) -> dict:
    p = routes.policy()
    tables = {}
    kinds = {"jobs": ["job", "slack"], "cron": ["job"]}.get(daemon, [daemon])
    for kind in kinds:
        keys = p.jobs if kind == "job" else p.channels.get(kind, {})
        tables[kind] = {
            key: stamp((kind, key), shell=daemon == "cron") for key in ["", *keys]
        }
    if daemon == "cron":
        # The producer also decides which boundary a queued item requires.
        tables["enqueue"] = {key: stamp(("job", key)) for key in ["", *p.jobs]}
    return {"id": digest(tables), "routes": tables}


def started(daemon: str, commands: object, credentials: object) -> dict:
    """Called only after the startup probes and listener starts have returned."""
    value = snapshot(daemon)
    layers = [group for key, group in value["routes"].items() if key != "enqueue"]
    jailed = any(rule["mode"] == "jail" for group in layers for rule in group.values())
    mechanism = (
        ("Seatbelt" if sys.platform == "darwin" else "bubblewrap")
        if jailed
        else "no jail"
    )
    value["startup"] = (
        f"{mechanism}, command broker {'on' if commands is not None else 'off'}, credential broker {'on' if credentials is not None else 'off'}"
    )
    return value


def held(data: dict) -> str:
    origin = data.get("origin")
    if not isinstance(origin, dict):
        return ""
    target = routes.target_for(origin)
    if paused(target):
        return "paused"
    if "sandbox_policy" in data and data["sandbox_policy"] != queue_stamp(target):
        return "policy changed"
    return ""

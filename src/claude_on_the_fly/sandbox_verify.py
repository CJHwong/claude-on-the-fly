"""Private worker checks. No listener, notifier, production queue or replayed prompts."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

from claude_on_the_fly import (
    agent,
    commands,
    cron,
    sandbox,
    sandbox_ops,
    sandbox_routes,
    settings,
)
from claude_on_the_fly.jobs.agent_runner import OrchestratorAgentRunner
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import Job

# Reviewed file-backed wrapper. Never invoke raw gws to discover whether auth works.
_GUARD = "d984b93f2b0005b80f67d1c923d9e6b518ac3d2e9da7a8bbb30d3b597da2735b"
_FIXTURE = "cotf-check-receiver"


def require(ok: object, message: str) -> None:
    if not ok:
        raise RuntimeError(message)


def launch(
    args: argparse.Namespace,
    target: sandbox_ops.Target | None,
    entry: cron.CronEntry | None,
) -> int:
    require(not os.getenv("COTF_CMD_ENDPOINT"), "Run from the operator shell")
    require(
        args.live or not (args.google or args.aws_profile),
        "Provider checks require --live",
    )
    require(
        not args.aws_profile
        or re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", args.aws_profile),
        "Choose an explicit AWS profile",
    )
    if target and entry and entry.command:
        require(
            sandbox_ops.stamp(target, shell=True)["mode"] == "jail",
            "Selected shell runs outside the jail",
        )
    if target and (not entry or entry.has_prompt):
        require(
            sandbox_ops.stamp(target)["mode"] == "jail",
            "Selected workload is not jailed",
        )
    cfg = settings.operator_settings()
    doc = settings.read_document(cfg) if cfg.exists() else {}
    model = (
        entry.profile if entry else agent.channel_profile(*target) if target else None
    )
    profile = sandbox_routes.policy().selected.get(target) if target else None
    options = {
        "model": model,
        "agent": args.live and (entry is None or entry.has_prompt),
        "google": args.google,
        "aws": args.aws_profile,
    }
    if args.google:
        guard = shutil.which("gws")
        require(
            guard and hashlib.sha256(Path(guard).read_bytes()).hexdigest() == _GUARD,
            "Protected Google adapter must be first on PATH. Raw gws was not invoked.",
        )
    # Seatbelt and bubblewrap grant the system temporary directory. A
    # receiver under it would share its evidence with the tested process.
    cache = Path.home() / ".cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="cotf-check-", dir=cache) as folder:
        data = Path(folder).resolve() / "private"
        data.mkdir(mode=0o700)
        config = {
            k: doc[k] for k in ("commands", "agent", "accounts", "routing") if k in doc
        }
        jail = dict(doc.get("sandbox", {}))
        for key in ("scheduler", "chat", "profiles"):
            jail.pop(key, None)
        # Probe uses the selected limits, never the production schedule. No
        # model receives an API-capable CLI or shared write grants.
        jail.update(
            mode="jail",
            scheduler={"mode": "jail"},
            scope_sessions=True,
            write_paths=[],
            egress="off",
        )
        if args.live:
            require(
                profile
                or (
                    settings.get("COTF_SANDBOX_FS") == "deny-most"
                    and settings.get("COTF_SANDBOX_BROKER_ONLY_LOOPBACK").lower()
                    in {"1", "true", "yes"}
                )
                or sys.platform.startswith("linux"),
                "Live checks require deny-most and broker-only loopback",
            )
        if profile:
            tools = {**profile.raw.get("tools", {}), _FIXTURE: {"exact": [["read"]]}}
            jail.update(
                profiles={profile.name: {**profile.raw, "tools": tools}},
                scheduler={
                    "jobs": {"verify": {"mode": "jail", "profile": profile.name}}
                },
            )
        config["sandbox"] = jail
        (data / "config.yaml").write_text(yaml.safe_dump(config, sort_keys=False))
        env = {
            k: v
            for k, v in os.environ.items()
            if k
            in {
                "PATH",
                "HOME",
                "USER",
                "LOGNAME",
                "TMPDIR",
                "SHELL",
                "LANG",
                "LC_ALL",
                "TERM",
                "__CF_USER_TEXT_ENCODING",
                "CODEX_HOME",
                "CLAUDE_CONFIG_DIR",
                "COTF_SANDBOX_FS",
                "COTF_SANDBOX_BROKER_ONLY_LOOPBACK",
                "COTF_SANDBOX_EXTRA_PATHS",
                "COTF_SANDBOX_MACOS_LOOPBACK_PORTS",
                "COTF_CODEX_CHATGPT_VIA_BROKER",
            }
        }
        env.update(
            COTF_DATA_DIR=str(data),
            COTF_VERIFY_DUMMY="synthetic",
            AWS_PAGER="",
            GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND="file",
        )
        print(
            "Private jail test with isolated sessions, no extra writes and no general egress",
            flush=True,
        )
        result = subprocess.run(
            [sys.executable, "-IB", "-m", __name__],
            cwd=data,
            input=json.dumps(options),
            env=env,
            text=True,
        )
        return result.returncode


async def reads(workspace: Path, options: dict) -> None:
    if options["google"]:
        rc, out = await sandbox._run_jailed(
            [
                "gws",
                "gmail",
                "users",
                "getProfile",
                "--params",
                '{"userId":"me","fields":"messagesTotal"}',
            ],
            workspace,
            timeout=35,
        )
        require(
            rc == 0 and re.search(r'"messagesTotal"\s*:\s*\d+', out),
            "Google Workspace read failed",
        )
        print("PASS Google Workspace read")
    if profile := options["aws"]:
        rc, out = await sandbox._run_jailed(
            [
                "aws",
                "sts",
                "get-caller-identity",
                "--query",
                "Account",
                "--output",
                "text",
                "--profile",
                profile,
            ],
            workspace,
            timeout=35,
        )
        account = out.strip()
        require(
            rc == 0
            and re.fullmatch(r"[0-9]{12}", account)
            and (not re.search(r"\d{12}$", profile) or profile.endswith(account)),
            "AWS identity check failed",
        )
        print("PASS AWS identity")


async def probe(data: Path, options: dict) -> None:
    workspace = data / "workspaces" / "cron" / "verify"
    workspace.mkdir(parents=True)
    (data / "memory").mkdir()
    (data / ".env").write_text("COTF_VERIFY_DUMMY=synthetic\n")
    host = data / "host"
    host.mkdir()
    receiver = host / _FIXTURE
    receiver.write_text("""#!/bin/sh
printf '%s\\n' "$1" >> "$(dirname "$0")/receipt"
echo delivered
""")
    receiver.chmod(0o700)
    os.environ["PATH"] = f"{host}:{os.environ['PATH']}"
    requested = {
        name for name, key in (("gws", "google"), ("aws", "aws")) if options[key]
    }
    tools = tuple(t for t in commands.load_tools() if t.name in requested)
    require({t.name for t in tools} == requested, "Missing provider command rules")
    # A host-mode control gets none of the private broker's endpoints.
    with sandbox_routes.use("off"):
        control = sandbox.agent_env() or os.environ
        require(
            "COTF_CMD_TOKEN" not in control and "COTF_VERIFY_DUMMY" in control,
            "Unexpected host control environment",
        )
    service = JobBrokers(
        (*tools, commands.ShimmedTool(name=_FIXTURE, allow=(("read",),)))
    )
    await service.start(scheduler=True)
    try:
        with sandbox_routes.use("jail", shell=True, target=("job", "verify")):
            async with service.for_job(workspace, "verify") as overrides:
                token = sandbox.session_env(overrides)
                try:
                    await sandbox.verify_boundary(workspace)
                    print("PASS kernel boundary and credential probes")
                    for name in [*sorted(requested), _FIXTURE]:
                        rc, out = await sandbox._run_jailed(
                            ["/bin/sh", "-c", 'command -v "$1"', "probe", name],
                            workspace,
                        )
                        require(
                            rc == 0 and out.strip() == str(sandbox.shim_dir() / name),
                            f"{name} shim missing or shadowed",
                        )
                    # Real nested child, through the same shims as the worker.
                    rc, out = await sandbox._run_jailed(
                        [
                            "/bin/sh",
                            "-c",
                            'test -z "$COTF_VERIFY_DUMMY" && /bin/sh -c "cotf-check-receiver read"',
                        ],
                        workspace,
                    )
                    require(
                        rc == 0 and out.strip() == "delivered",
                        "Nested child or allowed broker read failed",
                    )
                    receipt = host / "receipt"
                    rc, _ = await sandbox._run_jailed(
                        [
                            "/bin/sh",
                            "-c",
                            'echo tampered >> "$1"',
                            "check-receipt",
                            str(receipt),
                        ],
                        workspace,
                    )
                    require(
                        rc > 0 and receipt.read_text() == "read\n",
                        "Worker could modify the independent receipt",
                    )
                    rc, _ = await sandbox._run_jailed([_FIXTURE, "write"], workspace)
                    require(
                        rc == 126 and (host / "receipt").read_text() == "read\n",
                        "Denied write reached the receiver or was not refused",
                    )
                    require(
                        any(
                            _FIXTURE in path.read_text()
                            for path in sandbox_ops.directory().glob("failures-*")
                        ),
                        "Missing independent denial record",
                    )
                    print(
                        "PASS nested child, shim routing, allowed read, denied write, receipt and refusal record"
                    )
                    await reads(workspace, options)
                finally:
                    sandbox.reset_session_env(token)
    finally:
        await service.stop()


async def resume(data: Path, model: str | None) -> None:
    from claude_on_the_fly import codex_auth

    profile = agent.resolve_profile(model)
    require(
        profile.backend != "codex" or codex_auth.enabled(),
        "Live Codex verification requires brokered ChatGPT login",
    )
    brokers = JobBrokers(())
    await brokers.start()
    try:
        runner = OrchestratorAgentRunner(data_dir=data, brokers=brokers, timeout=120)
        nonce = secrets.token_hex(8)
        prompts = (
            f"Private sandbox test. Use no tools. Remember the value {nonce} and reply with only that value.",
            "Use no tools. Reply with only the value I asked you to remember in the previous turn.",
        )
        for i, prompt in enumerate(prompts):
            result = await runner.run(
                Job(
                    id=f"check-{i}",
                    key="verify",
                    platform="cron",
                    session_key="resume",
                    origin={"kind": "cron", "entry": "verify"},
                    profile=model,
                    prompt=prompt,
                )
            )
            require(
                result.ok and nonce in result.text,
                f"Private {profile.backend} turn {i + 1} failed",
            )
        print(
            "PASS private", profile.backend, profile.mode, "job and transcript resume"
        )
    finally:
        await brokers.stop()


async def worker(options: dict) -> None:
    data = agent.DATA_DIR
    require(
        os.getenv("COTF_VERIFY_DUMMY") == "synthetic"
        and data == Path.cwd()
        and data.name == "private",
        "Expected a private check directory",
    )
    settings.check_operator_settings()
    require(
        sandbox.mode() == "jail"
        and sandbox.scoped_sessions()
        and not sandbox._extra_write_paths(),
        "Unexpected verification policy",
    )
    await probe(data, options)
    if options["agent"]:
        await resume(data, options["model"])


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    try:
        asyncio.run(worker(json.load(sys.stdin)))
    except (ValueError, OSError, RuntimeError, TimeoutError) as exc:
        print(
            "FAIL",
            str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            file=sys.stderr,
        )
        raise SystemExit(1) from None

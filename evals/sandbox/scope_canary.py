"""Exercise channel and schedule routing on macOS with synthetic identities."""

import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import yaml


def require(ok, label):
    if not ok:
        raise RuntimeError(label)
    print("PASS", label, flush=True)


async def check(home):
    data = home / ".claude-on-the-fly"
    for d in (
        data / "state",
        data / "logs",
        data / "memory",
        home / ".codex",
        home / "bin",
    ):
        d.mkdir(parents=True)
    (home / "private").write_text("host only")
    (data / ".env").write_text("DUMMY=fixture\n")
    (home / ".codex/auth.json").write_text(
        json.dumps(
            {
                "auth_mode": "chatgpt",
                "tokens": {
                    "account_id": "fixture",
                    "access_token": "synthetic",
                    "refresh_token": "unused",
                },
            }
        )
    )
    policy = {
        "sandbox": {
            "mode": "off",
            "fs": "deny-most",
            "broker_only_loopback": True,
            "scope_sessions": True,
            "chat": {"mode": "off", "slack": {"C01": "jail"}},
            "scheduler": {"mode": "off", "jobs": {"poll": "jail", "one": "jail"}},
        },
        "agent": {
            "backend": "codex",
            "codex": {"mode": "pty", "chatgpt_via_broker": True},
        },
        "commands": {"tools": [{"name": "check-fixture", "allow": ["read"]}]},
    }
    (data / "config.yaml").write_text(yaml.safe_dump(policy))
    stub = home / "bin/check-fixture"
    stub.write_text("#!/bin/sh\necho receiver\n")
    stub.chmod(0o700)
    os.environ.clear()
    os.environ.update(
        HOME=str(home),
        PATH=f"{home}/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
        SHELL="/bin/bash",
        LANG="en_US.UTF-8",
        ROUTING_DUMMY="host",
        PYTHONDONTWRITEBYTECODE="1",
    )
    from claude_on_the_fly import (
        agent,
        broker,
        codex_auth,
        commands,
        cron,
        orchestrator,
        sandbox,
        sandbox_routes,
        settings,
    )
    from claude_on_the_fly.jobs.file_queue import FileInboxQueue
    from claude_on_the_fly.jobs.key_state import KeyStateStore
    from claude_on_the_fly.protocol import Frontend

    class Receiver(Frontend):
        async def start(self, on_message):
            raise AssertionError

        async def send(self, chat_id, response):
            return []

        async def stop(self):
            pass

        async def send_typing(self, chat_id):
            pass

        def workspace_name(self, chat_id):
            return "slack/fixture/" + str(chat_id)

        def sender_name(self, chat_id):
            return "fixture"

        def channel_context(self, chat_id):
            return "fixture"

        def account_subjects(self, chat_id):
            return {1: "C01", 2: "C01", 3: "C02", 4: "D01"}[chat_id], "fixture"

    require(data == agent.DATA_DIR, "isolated data directory")
    settings.check_operator_settings()
    route = sandbox_routes.policy()
    barrier = asyncio.Barrier(4)
    seen = {}

    async def exercise(workspace, *args, **kwargs):
        await asyncio.wait_for(barrier.wait(), 10)
        ident = int(workspace.name)
        jailed = ident in (1, 2)
        env = sandbox.agent_env()
        cmd = 'test "$ROUTING_DUMMY" = host && test -r "$HOME/private" && test -z "$COTF_CMD_TOKEN"'
        if jailed:
            cmd = 'test -z "$ROUTING_DUMMY" && ! cat "$HOME/private" 2>/dev/null && test -n "$COTF_CMD_TOKEN" && check-fixture read'
        p = await asyncio.create_subprocess_exec(
            *sandbox.wrap(["/bin/sh", "-c", cmd], workspace),
            env=env,
            cwd=workspace,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _ = await asyncio.wait_for(p.communicate(), 20)
        actual = env if env is not None else os.environ
        seen[ident] = (
            p.returncode == 0
            and (not jailed or b"receiver" in out)
            and (sandbox.mode() == "jail") == jailed
            and bool(codex_auth.published_url()) == jailed
            and all(
                bool(actual.get(k)) == jailed
                for k in (
                    commands.ENDPOINT_ENV,
                    commands.TOKEN_ENV,
                    codex_auth.BASE_URL_ENV,
                    "HTTPS_PROXY",
                )
            )
        )
        return agent.Response(body="ok")

    with (
        patch.object(broker, "routes_from_keychain", return_value=[]),
        patch.object(sandbox, "_claude_credential_text", return_value=None),
        patch.object(orchestrator.tmux, "hosting_available", return_value=False),
        patch.object(agent, "run", side_effect=exercise),
    ):
        receiver = Receiver()
        with sandbox_routes.use(route.chat_mode("slack")) as urls:
            credentials, proxy, cli = await orchestrator._start_sandbox(receiver)
        try:
            chat = orchestrator.Orchestrator(
                receiver, "slack", egress_manager=proxy, command_broker=cli
            )
            chat._sandbox_urls = urls
            await asyncio.gather(
                *(
                    chat._process(i, orchestrator.Turn(text="test"))
                    for i in [1, 2, 3, 4]
                )
            )
            require(
                seen == dict.fromkeys([1, 2, 3, 4], True),
                "two selected Slack threads, one other channel and one DM running concurrently",
            )
            require(
                not cli._session_workspaces and sandbox_routes.current() is None,
                "turn cleanup and revoked tokens",
            )
            require(
                not any(
                    k in os.environ
                    for k in [commands.ENDPOINT_ENV, codex_auth.BASE_URL_ENV]
                ),
                "no daemon-wide credential URLs",
            )
        finally:
            if proxy:
                await proxy.close_all()
            if cli:
                await cli.stop()
            if credentials:
                await credentials.stop()

        queue = FileInboxQueue(data / "jobs")
        daemon = cron.CronDaemon(
            data / "cron.yaml", queue, KeyStateStore(data / "jobs")
        )
        private = 'test -z "$ROUTING_DUMMY" && test -n "$COTF_CMD_TOKEN" && test -z "$ANTHROPIC_AUTH_TOKEN" && ! cat "$HOME/private" 2>/dev/null'
        async with daemon.shell_services():
            await asyncio.gather(
                daemon._run_side_effect(
                    cron.CronEntry(
                        name="one", command=private + " && check-fixture read"
                    ),
                    "when",
                ),
                daemon._run_side_effect(
                    cron.CronEntry(
                        name="other",
                        command='test "$ROUTING_DUMMY" = host && test -z "$COTF_CMD_TOKEN" && echo control',
                    ),
                    "when",
                ),
                daemon._fire_producer(
                    cron.CronEntry(
                        name="poll",
                        command=private + """ && printf '{"key":"ticket"}'""",
                        prompt="look at {{ item.key }}",
                    ),
                    "when",
                ),
            )
        require(
            "receiver" in cron.log_path("one").read_text()
            and "control" in cron.log_path("other").read_text(),
            "scheduled shell and unsandboxed control",
        )
        job = queue.claim()
        require(
            job and job.key == "poll/ticket" and route.job(job.origin) == "jail",
            "producer result routes by definition name",
        )


if __name__ == "__main__":
    if sys.platform != "darwin":
        raise SystemExit("Requires macOS")
    with tempfile.TemporaryDirectory(
        prefix="cotf-routing-", dir=Path.home() / ".cache"
    ) as d:
        asyncio.run(check(Path(d).resolve()))

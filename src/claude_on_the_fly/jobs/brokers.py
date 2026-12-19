"""The chat daemon's sandbox services, for work nobody can be asked about.

A chat turn gets a command broker token bound to its workspace, a credential
broker, an egress proxy, and on a Linux jail a relay that bridges those loopback
ports into its namespace. A job got none of them, so under a sandbox every
brokered tool failed, and under a Linux jail the job could not reach its model.

A job runs unattended, so there is nobody to answer a prompt. Every approval here
goes to `DenyAllGate`: a job touches the commands and hosts already allowed, and
anything that would have asked the operator is refused instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from collections.abc import AsyncGenerator, Mapping
from pathlib import Path

from claude_on_the_fly import (
    approvals,
    broker,
    codex_auth,
    commands,
    egress,
    sandbox,
    sandbox_ops,
    sandbox_routes,
)

logger = logging.getLogger(__name__)


def _never_asking(
    label: str = "",
    global_budget: approvals.GlobalApprovalBudget | None = None,
) -> approvals.ApprovalBroker:
    return approvals.ApprovalBroker(
        approvals.DenyAllGate(),
        policy=approvals.ApprovalPolicy(never_ask=egress.never_ask_subjects()),
        label=label,
        global_budget=global_budget,
    )


class JobBrokers:
    """Daemon-wide brokers for the jobs worker, and each job's share of them.

    The command broker and the credential broker are shared, as in the chat
    daemon: their routes are operator config, not something a job earns. The
    command token and the egress proxy are per job, so a token dies with its job
    and a job's egress refusals are logged under its own label.

    The command broker writes the same shim directory the chat daemon does. That
    is safe because a shim carries no endpoint of its own: both daemons read the
    same `commands` section and write the same files, and each spawn finds its
    daemon's endpoint in its environment.
    """

    def __init__(
        self,
        tools: tuple[commands.ShimmedTool, ...] | None = None,
        *,
        jail_verified: bool = False,
    ) -> None:
        self._tools = tools
        # sandbox.mode is live: a job's pinned mode can need services this
        # worker did not start with. `ensure` builds them, and verifies the jail
        # before the first jail job unless the start-up check already did.
        self._jail_verified = jail_verified
        self._lock = asyncio.Lock()
        self._credentials = None  # broker.Broker (legacy) or brokerd.RemoteBroker
        self._commands: commands.CommandBroker | None = None
        # One ask budget for every broker this worker builds, mirroring
        # the chat daemon. The gate denies without asking, so the budget
        # is belt to that braces: if a future gate here ever asks, the
        # operator-facing ceiling is already wired.
        self._global_budget = approvals.GlobalApprovalBudget()

        self.urls: dict[str, str] = {}

    async def start(self, *, scheduler: bool = False) -> None:
        policy = sandbox_routes.policy()
        mode = policy.shell_mode() if scheduler else policy.worker_mode()
        with sandbox_routes.use(mode, self.urls, shell=scheduler):
            await self._start()

    async def _start(self) -> None:
        if not sandbox.enabled():
            # Same as the chat daemon: the ChatGPT login is brokered on its own
            # when asked for, and nothing else starts.
            if codex_auth.enabled():
                self._credentials = await broker.start_default_broker(
                    approvals=_never_asking(global_budget=self._global_budget),
                    keychain=False,
                )
                logger.info("jobs: sandbox off, broker=on for the codex ChatGPT login")
            return
        try:
            if not sandbox_routes.is_shell():
                # Privsep: brokerd hosts credentials and executes
                # command_run; tool definitions ride along at spawn.
                self._credentials = await broker.start_default_broker(
                    approvals=_never_asking(global_budget=self._global_budget),
                    tools=self._tools,
                )
            self._commands = commands.CommandBroker(
                sandbox.shim_dir(),
                self._tools,
                brokerd_client=getattr(self._credentials, "client", None),
            )
            await self._commands.start()
        except Exception:
            logger.exception(
                "jobs: sandbox services failed to start, revoking what already started"
            )
            await self.stop()
            raise
        if sandbox_routes.current() is None:
            self._commands.publish_endpoint()
        logger.info(
            "jobs: sandbox services started (credential broker=%s, commands=%s, "
            "approvals denied without asking)",
            "on" if self._credentials else "none",
            ",".join(self._commands.shimmed) or "none",
        )

    async def ensure(self) -> None:
        """Make the services this job's pinned mode needs exist.

        Call inside the job's route scope. Raises `sandbox.SandboxUnavailable`
        when they cannot be built or the jail fails its check. Once built they
        stay up until the worker stops.
        """
        if not self._missing():
            return
        async with self._lock:
            if not self._missing():
                return
            try:
                await self._build()
            except Exception as exc:
                logger.exception(
                    "jobs: sandbox services for a %s job failed", sandbox.mode()
                )
                raise sandbox.SandboxUnavailable(str(exc)) from exc

    def _missing(self) -> bool:
        if not sandbox.enabled():
            return False
        if self._commands is None:
            return True
        return sandbox.mode() == "jail" and not self._jail_verified

    async def _build(self) -> None:
        if self._commands is None:
            # A broker started for the codex ChatGPT login alone is replaced by
            # the full set; it stays if the full set cannot be built.
            login_only, self._credentials = self._credentials, None
            try:
                await self._start()
            except Exception:
                self._credentials = login_only
                raise
            if login_only is not None:
                await login_only.stop()
        if sandbox.mode() == "jail" and not self._jail_verified:
            await sandbox.verify_boundary()
            self._jail_verified = True

    @property
    def command_broker(self) -> commands.CommandBroker | None:
        """The command broker, once built."""
        return self._commands

    def startup_status(self) -> dict:
        return sandbox_ops.started("jobs", self._commands, self._credentials)

    async def stop(self) -> None:
        self.urls.clear()
        if self._commands is not None:
            await self._commands.stop()
            self._commands = None
            os.environ.pop(commands.ENDPOINT_ENV, None)
        if self._credentials is not None:
            await self._credentials.stop()
            self._credentials = None

    @contextlib.asynccontextmanager
    async def for_job(
        self, workspace: Path, key: str, model_env: Mapping[str, str] | None = None
    ) -> AsyncGenerator[dict[str, str]]:
        """The env one job's agent needs, torn down when the job ends.

        `model_env` names the job's model server (`sandbox.model_endpoint_env`),
        so the relay bridges it along with the brokers.
        """
        command_broker = self._commands
        if not sandbox.enabled():
            yield {}
            return
        if command_broker is None:
            # `ensure` runs before this for every job; reaching here means a
            # caller skipped it. Refuse rather than spawn a sandboxed job bare.
            raise sandbox.SandboxUnavailable("job brokers were not built")
        overrides: dict[str, str] = {}
        proxy: egress.EgressProxy | None = None
        token: str | None = None
        relay: sandbox.SessionRelay | None = None
        try:
            if sandbox.egress_proxy_enabled():
                label = f"job {key}"
                tunnel_ttl, tunnel_max_bytes = egress.configured_tunnel_limits()
                proxy = egress.EgressProxy(
                    _never_asking(label, self._global_budget),
                    label=label,
                    ask=sandbox.egress_asks(),
                    tunnel_ttl_seconds=tunnel_ttl,
                    tunnel_max_bytes=tunnel_max_bytes,
                    **egress.configured_session_limits(),
                )
                await proxy.start()
                overrides.update(proxy.proxy_env())
            command_env = command_broker.agent_env(workspace)
            token = command_env[commands.TOKEN_ENV]
            overrides.update(command_env)
            overrides.update(model_env or {})
            # After the overrides are known: on a Linux jail the namespace holds
            # nothing until this bridges their ports in, the job's own egress
            # proxy among them. Inert everywhere else.
            relay = await sandbox.open_session_relay(overrides, key)
            yield overrides
        finally:
            if relay is not None:
                await relay.close()
            if token is not None:
                command_broker.revoke_token(token)
            if proxy is not None:
                # Per-turn token revocation, explicitly, before the
                # listener goes: a surviving child holding the proxy
                # env must find no valid token even in the window
                # where the port is still bound. (Jobs have no
                # permission service -- nobody to ask -- so there is
                # no approve token to revoke here; the command token
                # above and this egress token are the pair.)
                proxy.revoke_token()
                await proxy.stop()

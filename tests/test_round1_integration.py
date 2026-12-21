"""Round-1 integration regressions: the wiring between the four groups.

Each case pins a seam the group fixes left for integration: settings
defaults reaching existing installs, doctor reading the shipped
posture, cron bounds enforced while streaming, one approval budget
across brokers, per-turn token revocation through the formal egress
API, and policy allow+quota reaching the callers that count it.
"""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from aiohttp import ClientSession

from claude_on_the_fly import (
    checks,
    commands,
    cron,
    egress,
    orchestrator,
    permissions,
    policy,
    sandbox,
    sandbox_linux,
    settings,
)
from claude_on_the_fly.agent import Response
from claude_on_the_fly.approvals import (
    ApprovalBroker,
    GlobalApprovalBudget,
    RecordingGate,
)
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import Job
from claude_on_the_fly.jobs.file_queue import FileInboxQueue
from claude_on_the_fly.jobs.key_state import KeyStateStore
from claude_on_the_fly.protocol import Frontend

# --- 1/8. settings defaults and egress session-limit fields ------------------


def test_defaulted_sections_ship_real_values():
    assert "limits" in settings.DEFAULTED_SECTIONS
    assert "sandbox" in settings.DEFAULTED_SECTIONS
    assert settings.bundled("limits")["max_concurrent_turns"] == 4
    assert settings.bundled("sandbox")["broker_only_loopback"] is True


def test_egress_session_limits_read_config_yaml(operator_settings, monkeypatch):
    for name in (
        "COTF_EGRESS_SESSION_MAX_BYTES",
        "COTF_EGRESS_MAX_CONCURRENT_TUNNELS",
        "COTF_EGRESS_PREAPPROVED_TTL_SECONDS",
        "COTF_EGRESS_IDLE_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    operator_settings.write_text(
        "egress:\n"
        "  session_max_bytes: 12345\n"
        "  max_concurrent_tunnels: 7\n"
        "  preapproved_ttl_seconds: 60\n"
        "  idle_timeout_seconds: off\n"
    )
    assert egress.configured_session_limits() == {
        "session_max_bytes": 12345,
        "max_concurrent_tunnels": 7,
        "preapproved_ttl_seconds": 60.0,
        "idle_timeout_seconds": None,
    }
    # The legacy env spelling still wins over the file.
    monkeypatch.setenv("COTF_EGRESS_MAX_CONCURRENT_TUNNELS", "9")
    assert egress.configured_session_limits()["max_concurrent_tunnels"] == 9


def test_egress_session_limits_bad_value_raises_enforce(operator_settings, monkeypatch):
    monkeypatch.setenv("COTF_EGRESS_SESSION_MAX_BYTES", "-1")
    monkeypatch.delenv("COTF_STRICT_CONFIG", raising=False)
    with pytest.raises(settings.SettingsError):
        egress.configured_session_limits()


# --- 2. doctor posture --------------------------------------------------------


def _posture(env, mode="ask"):
    return {r.name: r for r in checks.check_posture(env, mode)}


def test_doctor_scope_enforce_unset_is_enforce():
    assert _posture({})["broker.scope_enforce"].status == "ok"
    assert (
        _posture({"COTF_BROKER_ROUTE_SCOPE": "warn"})["broker.scope_enforce"].status
        == "warn"
    )
    assert (
        _posture({"COTF_BROKER_ROUTE_SCOPE": "banana"})["broker.scope_enforce"].status
        == "invalid"
    )


def test_doctor_root_jail_is_invalid(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 0, raising=False)
    results = _posture({"COTF_SANDBOX": "jail"})
    assert results["sandbox.root_jail"].status == "invalid"
    assert "root" in results["sandbox.root_jail"].detail
    # Not jailed: no row.
    assert "sandbox.root_jail" not in _posture({"COTF_SANDBOX": "env"})


def test_doctor_broker_only_loopback_false_warns_on_macos(monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    results = _posture(
        {"COTF_SANDBOX": "jail", "COTF_SANDBOX_BROKER_ONLY_LOOPBACK": "false"}
    )
    assert results["sandbox.broker_only_loopback"].status == "warn"
    # Unset reads as on (bundled seed), explicit true is on: no warning.
    assert "sandbox.broker_only_loopback" not in _posture({"COTF_SANDBOX": "jail"})
    assert "sandbox.broker_only_loopback" not in _posture(
        {"COTF_SANDBOX": "jail", "COTF_SANDBOX_BROKER_ONLY_LOOPBACK": "true"}
    )


# --- 3. cron bounds -----------------------------------------------------------


def _cron_config(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "cron.yaml"
    path.write_text(text)
    return path


def test_cron_retention_defaults_on_and_zero_opts_out(tmp_path):
    entries = cron.load_config(
        _cron_config(
            tmp_path, "entries:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n"
        )
    )
    retention = [
        e
        for e in entries
        if e.kind == "retention" and e.retention_target == "workspaces"
    ]
    assert len(retention) == 1
    assert retention[0].retention_days == cron.DEFAULT_WORKSPACE_RETENTION_DAYS == 30

    entries = cron.load_config(
        _cron_config(
            tmp_path,
            "workspace_retention_days: 0\n"
            "entries:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n",
        )
    )
    assert [e.name for e in entries] == ["a", "inbox-trim", "scratch-retention"]


def test_cron_retention_name_conflict_names_the_opt_out(tmp_path):
    with pytest.raises(ValueError, match="workspace_retention_days: 0"):
        cron.load_config(
            _cron_config(
                tmp_path,
                "entries:\n"
                "  - name: workspace-retention\n"
                "    cron: '* * * * *'\n"
                "    command: date\n",
            )
        )


def test_parse_items_caps_quantity_and_coalesces_bad_lines(caplog):
    lines = [f'{{"key": "k{i}"}}' for i in range(cron.MAX_PRODUCER_ITEMS + 5)]
    lines += ["not json"] * 10
    with caplog.at_level("ERROR", logger="claude_on_the_fly.cron"):
        items = cron.parse_items("\n".join(lines), "p")
    assert len(items) == cron.MAX_PRODUCER_ITEMS
    messages = [r.getMessage() for r in caplog.records]
    assert any("excess" in m for m in messages)
    # Bad lines past the cap count as excess, not as parse errors.
    assert len(messages) <= 2


def _daemon(tmp_path: Path) -> cron.CronDaemon:
    queue = FileInboxQueue(tmp_path / "jobs")
    return cron.CronDaemon(
        tmp_path / "cron.yaml", queue, KeyStateStore(tmp_path / "jobs")
    )


async def test_producer_streaming_cap_kills_and_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(cron, "MAX_PRODUCER_BYTES", 1024)
    daemon = _daemon(tmp_path)
    out, rc = await daemon._run_command(
        "yes x | head -c 100000; echo done",
        timeout=10,
        capture=True,
        scheduled_at="when",
    )
    assert rc is None
    assert "exceeded 1024 bytes" in out


async def test_side_effect_log_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(cron, "DATA_DIR", tmp_path)
    monkeypatch.setattr(cron, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cron, "MAX_SIDE_EFFECT_LOG_BYTES", 2048)
    daemon = _daemon(tmp_path)
    await daemon._run_side_effect(
        cron.CronEntry(name="loud", command="yes x | head -c 50000", timeout=10),
        "when",
    )
    log = cron.log_path("loud").read_text(errors="replace")
    assert "output truncated: 50000 bytes total" in log
    assert len(log) < 8192


def test_append_log_block_is_capped(tmp_path, monkeypatch):
    monkeypatch.setattr(cron, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cron, "MAX_LOG_BLOCK_BYTES", 100)
    cron.append_log("entry", "x" * 5000)
    log = cron.log_path("entry").read_text()
    assert "truncated 4900 chars" in log
    assert len(log) < 200


def test_admit_checks_outstanding_before_per_item_work(tmp_path, monkeypatch):
    daemon = _daemon(tmp_path)
    entry = cron.CronEntry(
        name="p", command="true", prompt="{{ item.key }}", max_concurrent=1
    )
    # One unfinished job already outstanding for this entry.
    daemon._queue.enqueue(
        Job(id="j1", prompt="x", origin={"kind": "cron", "entry": "p"}, key="p/a")
    )
    scans = []
    real_count = daemon._queue.count_unfinished

    def counting(name, item_key=None):
        scans.append(item_key)
        return real_count(name, item_key)

    monkeypatch.setattr(daemon._queue, "count_unfinished", counting)
    daemon._admit(entry, [{"key": f"k{i}"} for i in range(50)], "when")
    # Only the entry-level outstanding check ran; no per-item scans,
    # and nothing was enqueued.
    assert scans == [None]
    assert daemon._queue.count_unfinished("p") == 1


# --- 4. orchestrator queue, budget, egress wiring -----------------------------


class _Frontend(Frontend):
    def __init__(self) -> None:
        self.sent: list[tuple[int, Response]] = []

    async def start(self, on_message):  # pragma: no cover - unused
        pass

    async def send(self, chat_id, response):
        self.sent.append((chat_id, response))
        return response.attachments

    async def send_typing(self, chat_id):
        pass

    async def notify_queued(self, chat_id, position):
        pass

    async def stop(self):
        pass

    def workspace_name(self, chat_id):
        return f"test/{chat_id}"

    def sender_name(self, chat_id):
        return f"user-{chat_id}"

    def channel_context(self, chat_id):
        return "dm"


async def test_orchestrator_queue_cap_rejects_and_coalesces(tmp_path, monkeypatch):
    monkeypatch.setattr(orchestrator, "DATA_DIR", tmp_path)
    frontend = _Frontend()
    orch = orchestrator.Orchestrator(frontend, "test")
    # A drain that never consumes, so the queue actually fills.
    orch._running[1] = asyncio.create_task(asyncio.sleep(60))
    try:
        for i in range(orchestrator.MAX_QUEUED_TURNS):
            assert await orch._enqueue(1, orchestrator.Turn(f"m{i}"))
        assert orch.queue_size(1) == orchestrator.MAX_QUEUED_TURNS
        assert orch._queues[1].maxsize == orchestrator.MAX_QUEUED_TURNS
        # The next message is refused, told, and not journaled.
        assert not await orch._enqueue(1, orchestrator.Turn("one too many"))
        assert orch.queue_size(1) == orchestrator.MAX_QUEUED_TURNS
        assert any("did not queue" in r.body for _c, r in frontend.sent)
        journaled = [e.text for e in orch._journal.pending()]
        assert "one too many" not in journaled
        # Compactions coalesce into one queued pass.
        orch._queues[2] = asyncio.Queue(maxsize=orchestrator.MAX_QUEUED_TURNS)
        orch._running[2] = asyncio.create_task(asyncio.sleep(60))
        assert await orch._enqueue(2, orchestrator.Turn("", compact=True))
        assert not await orch._enqueue(2, orchestrator.Turn("", compact=True))
        assert orch.queue_size(2) == 1
    finally:
        for task in list(orch._running.values()):
            task.cancel()
        await asyncio.gather(*orch._running.values(), return_exceptions=True)


async def test_one_global_budget_across_brokers(operator_settings, monkeypatch):
    budget = GlobalApprovalBudget(limit=5, window_seconds=60)
    frontend = _Frontend()
    egress_manager = orchestrator.SessionEgress(frontend, global_budget=budget)
    permissions_manager = orchestrator.SessionPermissions(
        frontend, "test", global_budget=budget
    )
    route_broker = orchestrator._route_approvals(frontend, budget)
    assert egress_manager._global_budget is budget
    assert permissions_manager._global_budget is budget
    assert route_broker._global_budget is budget

    # And the session egress proxy carries the configured session limits.
    monkeypatch.setenv("COTF_EGRESS_MAX_CONCURRENT_TUNNELS", "3")
    monkeypatch.setenv("COTF_EGRESS_SESSION_MAX_BYTES", "999")
    env = await egress_manager.env_for(1, "session-1")
    assert "HTTPS_PROXY" in env
    _session, proxy = egress_manager._proxies[1]
    assert proxy._max_concurrent_tunnels == 3
    assert proxy._session_max_bytes == 999
    assert proxy._approvals._global_budget is budget
    await egress_manager.close_all()


# --- 5. permissions body cap, egress token API, jobs revocation ---------------


async def test_permissions_service_caps_request_body():
    service = permissions.PermissionService(
        broker=ApprovalBroker(RecordingGate(default=True)),
        workspace=Path("/tmp/ws"),
    )
    await service.start()
    try:
        async with ClientSession() as client:
            resp = await client.post(
                f"http://127.0.0.1:{service.port}{permissions.DECIDE_PATH}",
                data=b"x" * (permissions.MAX_REQUEST_BYTES + 1),
                headers={permissions.TOKEN_HEADER: service._token},
            )
            assert resp.status == 413
    finally:
        await service.stop()
    assert permissions.MAX_REQUEST_BYTES < 1024 * 1024  # tighter than aiohttp


def test_egress_token_rotate_and_revoke_api():
    proxy = egress.EgressProxy(
        ApprovalBroker(RecordingGate(default=False)), auth_token="first"
    )
    proxy._port = 12345
    assert "first" in proxy.proxy_env()["HTTPS_PROXY"]
    proxy.rotate_token()
    rotated = proxy._auth_token
    assert rotated and rotated != "first"
    assert rotated in proxy.proxy_env()["HTTPS_PROXY"]
    proxy.revoke_token()
    assert proxy._auth_token is None
    assert not proxy._authorized({"proxy-authorization": f"Bearer {rotated}"})
    with pytest.raises(RuntimeError, match="revoked"):
        proxy.proxy_env()
    proxy.rotate_token()
    assert proxy._auth_token not in (None, rotated)


async def test_job_egress_token_revoked_at_job_end(tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "gated")
    from claude_on_the_fly import broker as broker_mod

    monkeypatch.setattr(broker_mod, "routes_from_keychain", lambda _r: {})
    revoked = []
    real_revoke = egress.EgressProxy.revoke_token

    def spy(self):
        revoked.append(self._auth_token)
        return real_revoke(self)

    monkeypatch.setattr(egress.EgressProxy, "revoke_token", spy)
    brokers = JobBrokers(tools=(commands.ShimmedTool("echo", allow=((),)),))
    await brokers.start()
    try:
        async with brokers.for_job(tmp_path, "k") as env:
            assert "HTTPS_PROXY" in env
        assert len(revoked) == 1 and revoked[0]
    finally:
        await brokers.stop()


# --- 6. policy allow+quota -----------------------------------------------------


def _policy_file(operator_settings, monkeypatch, entries: str) -> None:
    monkeypatch.setenv("COTF_POLICY_MODE", "enforce")
    operator_settings.write_text("policy:\n  mode: enforce\n  entries:\n" + entries)


def test_gate_returns_allow_with_quota(operator_settings, monkeypatch):
    _policy_file(
        operator_settings,
        monkeypatch,
        "    - name: capped-host\n"
        "      kind: host\n"
        "      decision: allow\n"
        "      scope: upstream.example\n"
        "      quota: {limit: 2, window_seconds: 60}\n"
        "    - name: plain-host\n"
        "      kind: host\n"
        "      decision: allow\n"
        "      scope: plain.example\n",
    )
    decision = policy.gate("host", "upstream.example", 443)
    assert decision is not None
    assert decision.verdict is policy.Verdict.ALLOW
    assert decision.quota is not None and decision.quota.limit == 2
    # A plain allow still returns None: nothing for the caller to do.
    assert policy.gate("host", "plain.example", 443) is None


async def test_egress_preapproved_allow_quota_is_charged(
    operator_settings, monkeypatch
):
    _policy_file(
        operator_settings,
        monkeypatch,
        "    - name: capped-host\n"
        "      kind: host\n"
        "      decision: allow\n"
        "      scope: upstream.example\n"
        "      quota: 1\n",
    )
    proxy = egress.EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"upstream.example"}),
    )

    async def resolve(host, port, *, allow_private=False):
        return "203.0.113.7"

    monkeypatch.setattr(proxy, "_resolve_public", resolve)
    first = await proxy._permitted("upstream.example", 443)
    assert first.address is not None
    second = await proxy._permitted("upstream.example", 443)
    assert second.address is None
    assert second.because == "policy quota exhausted"


async def test_command_allow_quota_is_charged(operator_settings, monkeypatch, tmp_path):
    _policy_file(
        operator_settings,
        monkeypatch,
        "    - name: capped-echo\n"
        "      kind: command\n"
        "      decision: allow\n"
        "      scope: echo\n"
        "      quota: 1\n",
    )
    tool = commands.ShimmedTool(name="echo", allow=((),))
    broker = commands.CommandBroker(tmp_path, (tool,))
    # Legacy in-process execution (no brokerd client): the frontend charges.
    broker._brokerd_client = None
    first = await broker._run(tool, ["hi"], {"cwd": str(tmp_path)}, workspace=tmp_path)
    assert first.rc == 0
    second = await broker._run(tool, ["hi"], {"cwd": str(tmp_path)}, workspace=tmp_path)
    assert second.rc == 126 and second.refused
    assert "quota" in second.stderr


# --- 7. sandbox_linux parent symlink -------------------------------------------


def test_ensure_write_deny_targets_refuses_parent_symlink(tmp_path):
    places = sandbox_linux.prepare_placeholders(tmp_path / "jail")
    workspace = tmp_path / "ws"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / ".vscode").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        sandbox_linux.ensure_write_deny_targets(
            [workspace / ".vscode" / "settings.json"], places
        )
    assert not (outside / "settings.json").exists()


def test_ensure_write_deny_targets_refuses_dangling_target_symlink(tmp_path):
    places = sandbox_linux.prepare_placeholders(tmp_path / "jail")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".mcp.json").symlink_to(tmp_path / "elsewhere.json")
    with pytest.raises(ValueError, match="symlink"):
        sandbox_linux.ensure_write_deny_targets([workspace / ".mcp.json"], places)
    assert not (tmp_path / "elsewhere.json").exists()

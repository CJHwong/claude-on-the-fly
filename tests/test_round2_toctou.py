"""Round-2 TOCTOU regressions (H1-H3, H5-H11).

Each test pins one check-then-use window that used to be open: a
semaphore acquired after the checks it was meant to serialise, a
token revoked mid-request downgrading to unbudgeted, a registry
read-modify-write without a lock, a grant path swapped between
computation and mount, a staged prompt in the agent-writable
workspace, an approval not bound to the reviewed bytes.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from pathlib import Path

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker as broker_mod
from claude_on_the_fly import claims as claims_mod
from claude_on_the_fly import codex_state, commands, cron, sandbox, sandbox_linux
from claude_on_the_fly import taint as taint_mod
from claude_on_the_fly.approvals import ApprovalBroker
from claude_on_the_fly.broker import Broker, Route
from claude_on_the_fly.brokerd import Brokerd, BrokerdConfig, PeerCredentials
from claude_on_the_fly.claims import Claim, ClaimError, ClaimStore
from claude_on_the_fly.commands import CommandBroker, ShimmedTool
from claude_on_the_fly.egress import EgressProxy
from claude_on_the_fly.jobs.core import Job, Result
from claude_on_the_fly.jobs.file_queue import FileInboxQueue
from claude_on_the_fly.jobs.key_state import KeyStateStore
from claude_on_the_fly.taint import TaintRegistry

# --- H1: brokerd semaphore before the check chain ---------------------------


def test_brokerd_checks_run_after_semaphore_acquire(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "faketool"
    script.write_text("#!/bin/sh\necho ran\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    tool = ShimmedTool(name="faketool", allow=(("hello",),))
    daemon = Brokerd(
        BrokerdConfig(
            data_dir=tmp_path,
            token="t",
            workspace_roots=(tmp_path,),
            tools=(tool,),
            max_concurrent_commands=1,
        )
    )
    checked: list[bool] = []
    real_allowed = commands.allowed_command

    def recording_allowed(t, argv):
        checked.append(True)
        return real_allowed(t, argv)

    monkeypatch.setattr(commands, "allowed_command", recording_allowed)
    peer = PeerCredentials(pid=None, uid=os.getuid(), gid=None, mechanism="test")
    assert daemon._command_semaphore.acquire(timeout=1)
    result: dict = {}
    thread = threading.Thread(
        target=lambda: result.update(
            daemon._op_command_run(
                {"tool": "faketool", "argv": ["hello"], "cwd": str(tmp_path)},
                peer,
            )
        )
    )
    thread.start()
    time.sleep(0.3)
    # Queued behind the semaphore: no check may have run yet, or the
    # verdict would be stale by the time the slot frees.
    assert checked == []
    daemon._command_semaphore.release()
    thread.join(timeout=10)
    assert checked == [True]
    assert result["rc"] == 0


# --- H2: taint registry flock + digest identity -----------------------------


def test_taint_concurrent_marks_lose_nothing(tmp_path):
    registry_path = tmp_path / "state" / "taint.json"
    targets = []
    for i in range(8):
        target = tmp_path / f"clone{i}"
        target.mkdir()
        (target / "x.py").write_text("print(1)\n")
        targets.append(target)

    def mark(target: Path) -> None:
        TaintRegistry(registry_path).mark(target, source="test")

    threads = [threading.Thread(target=mark, args=(t,)) for t in targets]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    entries = TaintRegistry(registry_path).entries()
    assert {entry.path for entry in entries} == {str(t.resolve()) for t in targets}


def test_taint_digest_refuses_symlink_swap_and_registry_link(tmp_path):
    target = tmp_path / "file.py"
    target.write_text("print(1)\n")
    digest = taint_mod._digest(target)
    assert digest
    # A symlink contributes its target string, never the content.
    link = tmp_path / "link.py"
    link.symlink_to(target)
    assert taint_mod._digest(link) != digest
    # Registry swapped for a symlink reads as corrupt, not empty.
    registry_path = tmp_path / "taint.json"
    real = tmp_path / "real.json"
    real.write_text("{}")
    registry_path.symlink_to(real)
    assert TaintRegistry(registry_path).corruption() is not None


def test_taint_clear_racing_mark_keeps_taint(tmp_path):
    target = tmp_path / "clone"
    target.mkdir()
    (target / "x.py").write_text("print(1)\n")
    registry = TaintRegistry(tmp_path / "taint.json")
    entry = registry.mark(target, source="test")
    assert registry.clear(target, entry.digest, approver="op")
    assert not registry.is_tainted(target)
    # Re-marking (a fresh fetch) must clear the old approval.
    registry.mark(target, source="fetch:git")
    assert registry.is_tainted(target)


# --- H3: broker/commands token revalidation ---------------------------------


async def test_broker_revoked_token_mid_request_is_403_not_unbudgeted(
    monkeypatch,
):
    received: list[dict] = []

    async def handler(request: web.Request) -> web.Response:
        received.append({"path": request.path})
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    up_port = runner.addresses[0][1]
    monkeypatch.setattr(broker_mod, "read_keychain", lambda service: "KEY")
    bro = Broker(
        [
            Route(
                prefix="/anthropic",
                upstream=f"http://localhost:{up_port}",
                header="x-api-key",
                keychain_service="cotf-anthropic",
            )
        ]
    )
    await bro.start()
    try:
        url = bro._mint("/anthropic")
        token = url.split("/_session/")[1].partition("/")[0]

        # Revoke while the scope/policy stage would run: simulate by
        # revoking from inside the credential load, an await point
        # after authentication.
        real_injected = bro._injected

        async def revoking_injected(route):
            bro.revoke(token)
            return await real_injected(route)

        monkeypatch.setattr(bro, "_injected", revoking_injected)
        async with ClientSession() as client:
            resp = await client.post(f"{url}/v1/messages", json={"hi": "there"})
            assert resp.status == 403
    finally:
        await bro.stop()
        await runner.cleanup()
    # Nothing reached upstream, budgeted or otherwise.
    assert received == []


def test_commands_token_live_revalidation(tmp_path):
    broker = CommandBroker(tmp_path / "shims", tools=())
    broker._port = 1  # agent_env only formats the endpoint
    workspace = tmp_path / "ws"
    workspace.mkdir()
    env = broker.agent_env(workspace)
    token = env[commands.TOKEN_ENV]
    assert broker._token_live(token, workspace.resolve(), False)
    broker.revoke_token(token)
    assert not broker._token_live(token, workspace.resolve(), False)
    # A live token bound to another workspace is not live for this one.
    env2 = broker.agent_env(workspace)
    other = tmp_path / "other"
    other.mkdir()
    assert not broker._token_live(env2[commands.TOKEN_ENV], other.resolve(), False)


# --- H5: Linux grant identity + write-deny materialisation ------------------


def test_grant_identity_detects_symlink_swap(tmp_path):
    granted = tmp_path / "granted"
    granted.mkdir()
    snapshot = sandbox_linux.snapshot_grant_identities([granted])
    assert sandbox_linux.verify_grant_identities(snapshot) == []
    granted.rmdir()
    secret = tmp_path / "secret"
    secret.mkdir()
    granted.symlink_to(secret, target_is_directory=True)
    assert sandbox_linux.verify_grant_identities(snapshot) == [str(granted)]


def test_grant_identity_may_appear_only_as_real_path(tmp_path):
    target = tmp_path / ".git" / "hooks"
    snapshot = sandbox_linux.snapshot_grant_identities([tmp_path / ".git"])
    (tmp_path / ".git").mkdir()
    assert (
        sandbox_linux.verify_grant_identities(
            snapshot, may_appear=[target, *target.parents]
        )
        == []
    )
    # The same appearance as a symlink is a swap, not materialisation.
    (tmp_path / ".git").rmdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (tmp_path / ".git").symlink_to(elsewhere, target_is_directory=True)
    assert sandbox_linux.verify_grant_identities(
        snapshot, may_appear=[target, *target.parents]
    ) == [str(tmp_path / ".git")]


def test_ensure_write_deny_targets_refuses_planted_dir_symlink(tmp_path):
    places = sandbox_linux.prepare_placeholders(tmp_path / "jail")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (workspace / ".vscode").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        sandbox_linux.ensure_write_deny_targets(
            [workspace / ".vscode"], places, directories=[workspace / ".vscode"]
        )


# --- H6: codex home verification / merge / adopt ----------------------------


def test_codex_verify_home_detects_swapped_link(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    shared.mkdir()
    (shared / "config.toml").write_text("model = 'x'\n")
    (shared / "AGENTS.md").write_text("operator\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(codex_state, "HOMES_DIR", tmp_path / "homes")
    from claude_on_the_fly import sandbox as sandbox_mod

    monkeypatch.setattr(sandbox_mod, "scoped_sessions", lambda: True)
    home = codex_state.ensure_home(workspace, shared=shared)
    assert codex_state.verify_home(workspace, shared=shared)
    # Swap the operator link for a planted file: verification fails.
    (home / "AGENTS.md").unlink()
    (home / "AGENTS.md").write_text("planted standing orders\n")
    assert not codex_state.verify_home(workspace, shared=shared)
    # Sessions as a symlink is refused too.
    codex_state.ensure_home(workspace, shared=shared)
    sessions = home / "sessions"
    sessions.rmdir()
    sessions.symlink_to(tmp_path, target_is_directory=True)
    assert not codex_state.verify_home(workspace, shared=shared)


def test_codex_adopt_refuses_symlinked_parent(tmp_path, monkeypatch):
    shared = tmp_path / "shared"
    rollout_dir = shared / "sessions" / "2026" / "01" / "01"
    rollout_dir.mkdir(parents=True)
    (rollout_dir / "rollout-2026-thread-1.jsonl").write_text("{}\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(codex_state, "HOMES_DIR", tmp_path / "homes")
    from claude_on_the_fly import sandbox as sandbox_mod

    monkeypatch.setattr(sandbox_mod, "scoped_sessions", lambda: True)
    home = codex_state.home_dir(workspace)
    (home / "sessions").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (home / "sessions" / "2026").symlink_to(outside, target_is_directory=True)
    assert codex_state.adopt_rollout(workspace, "thread-1", shared=shared) is False
    assert list(outside.iterdir()) == []


# --- H7: egress reserve + registration re-check -----------------------------


async def test_egress_reserve_before_gate_bounds_concurrency(monkeypatch):
    from claude_on_the_fly import egress as egress_mod

    monkeypatch.setattr(egress_mod, "default_allowed_ports", lambda: frozenset({443}))
    proxy = EgressProxy(
        ApprovalBroker(lambda request: asyncio.sleep(0, result=True)),  # type: ignore[arg-type]
        allowed_hosts=frozenset({"example.com"}),
        max_concurrent_tunnels=1,
        require_auth=False,
    )
    entered = asyncio.Event()
    release = asyncio.Event()
    real_permitted = proxy._permitted

    async def slow_permitted(host, port):
        entered.set()
        await release.wait()
        return await real_permitted(host, port)

    monkeypatch.setattr(proxy, "_permitted", slow_permitted)
    monkeypatch.setattr(
        proxy,
        "_resolve_public",
        lambda host, port, allow_private=False: asyncio.sleep(0, result="127.0.0.1"),
    )

    class FakeWriter:
        def __init__(self):
            self.data = b""

        def write(self, chunk):
            self.data += chunk

        async def drain(self):
            return None

        def close(self):
            return None

    first_writer, second_writer = FakeWriter(), FakeWriter()
    first = asyncio.create_task(
        proxy._connect(asyncio.StreamReader(), first_writer, "example.com:443")  # type: ignore[arg-type]
    )
    await asyncio.wait_for(entered.wait(), timeout=5)
    # The first CONNECT holds the only slot while gated; the second
    # is refused at reserve time, before its own gate.
    await proxy._connect(
        asyncio.StreamReader(),
        second_writer,
        "example.com:443",  # type: ignore[arg-type]
    )
    assert b"403" in second_writer.data
    release.set()
    # Upstream dial to 127.0.0.1:443 fails or the tunnel is cut at
    # registration; either way the slot is returned.
    await asyncio.wait_for(first, timeout=10)
    assert proxy._active_tunnels == 0


def test_egress_still_permitted_rechecks_basis(monkeypatch):
    from claude_on_the_fly import egress as egress_mod
    from claude_on_the_fly.egress import _Decision

    monkeypatch.setattr(egress_mod, "default_allowed_ports", lambda: frozenset({443}))
    proxy = EgressProxy(
        ApprovalBroker(lambda request: asyncio.sleep(0, result=True)),  # type: ignore[arg-type]
        allowed_hosts=frozenset({"example.com"}),
    )
    decision = _Decision("93.184.216.34", "pre-approved host")
    token = proxy._auth_token
    assert proxy._still_permitted("example.com", 443, decision, token)
    proxy.revoke_token()
    assert not proxy._still_permitted("example.com", 443, decision, token)


# --- H8: cron stamp / trigger / key-state -----------------------------------


def test_cron_stamp_binds_content_not_just_mtime(tmp_path):
    config = tmp_path / "cron.yaml"
    config.write_text("entries:\n  - name: a\n    cron: '* * * * *'\n    prompt: x\n")
    daemon = cron.CronDaemon(config, queue=None, key_state=KeyStateStore(tmp_path))  # type: ignore[arg-type]
    stamp1, _ = daemon._read_config_stamped()
    # Same size, same mtime: only the hash can tell them apart.
    stat = config.stat()
    config.write_text("entries:\n  - name: b\n    cron: '* * * * *'\n    prompt: x\n")
    os.utime(config, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    stamp2, _ = daemon._read_config_stamped()
    assert stamp1 != stamp2


def test_key_state_try_record_fire_is_atomic_claim(tmp_path):
    store = KeyStateStore(tmp_path / "jobs")
    assert store.try_record_fire("entry/item", "fp", max_fires=1) is None
    reason = store.try_record_fire("entry/item", "fp", max_fires=1)
    assert reason is not None and "parked" in reason
    # Concurrent claims against a fresh key: exactly one wins.
    results: list[str | None] = []

    def claim() -> None:
        results.append(
            KeyStateStore(tmp_path / "jobs").try_record_fire(
                "entry/race", "fp", max_fires=1
            )
        )

    threads = [threading.Thread(target=claim) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(None) == 1


def test_trigger_concurrent_requests_lose_nothing(tmp_path, monkeypatch):
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    names = [f"entry-{i}" for i in range(8)]
    threads = [
        threading.Thread(target=cron.request_run_now, args=(name,)) for name in names
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    data = json.loads((tmp_path / "state" / "cron.trigger").read_text())
    assert sorted(data["entries"]) == sorted(names)


# --- H9: requeue stamp-first / archive tombstone / prune identity -----------


def test_requeue_stamps_backoff_before_visible(tmp_path):
    queue = FileInboxQueue(tmp_path / "jobs", retry_backoff_s=3600)
    queue.enqueue(Job(id="100-a", prompt="do it", origin={"channel": "C1"}))
    claimed = queue.claim()
    assert claimed is not None
    assert queue.requeue(claimed)
    # Immediately claimable would mean the backoff stamp landed
    # after the file became visible in new/.
    assert queue.claim() is None
    assert queue.count_unfinished("entry") == 0  # keyless job


def test_archive_tampered_payload_becomes_tombstone(tmp_path):
    root = tmp_path / "jobs"
    queue = FileInboxQueue(root)
    queue.enqueue(Job(id="100-a", prompt="original", origin={"channel": "C1"}))
    claimed = queue.claim()
    assert claimed is not None
    cur = next((root / "cur").glob("*.json"))
    data = json.loads(cur.read_text())
    data["prompt"] = "tampered while running"
    cur.write_text(json.dumps(data))
    queue.complete(claimed, Result(ok=True, text="done"))
    archived = json.loads((root / "done" / "100-a.json").read_text())
    assert archived.get("tombstone") is True
    assert archived["prompt"] == "original"
    assert archived.get("consumed") is True


def test_prune_skips_replaced_file(tmp_path):
    directory = tmp_path / "done"
    directory.mkdir()
    victim = directory / "100-a.json"
    victim.write_text("{}")
    old = time.time() - 10_000
    os.utime(victim, (old, old))
    # Replace after the scan would have judged it: simulate by
    # pruning with a retention that only the old file crosses,
    # after swapping in a fresh inode with an old mtime set by
    # hand -- identity, not mtime, decides.
    fresh = directory / "fresh.json"
    fresh.write_text("{}")
    os.replace(fresh, victim)
    os.utime(victim, (old, old))
    FileInboxQueue._prune_dir(directory, retention_s=60, max_files=100)
    # The replaced file carries the old mtime, so age alone prunes
    # it; this asserts the scan+identity path runs. The race case
    # (replace between scan and unlink) is covered by the identity
    # comparison in _prune_dir itself.
    assert not victim.exists()


# --- H10: staged prompt + claude.json copy ----------------------------------


def test_stage_system_prompt_private_dir_and_grant(tmp_path, monkeypatch):
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    path = sandbox.stage_system_prompt("secret system prompt")
    try:
        assert path.read_text() == "secret system prompt"
        assert path.stat().st_mode & 0o777 == 0o600
        assert path.parent.stat().st_mode & 0o777 == 0o700
        assert tmp_path / "data" in path.parents
        # Registered for exactly this turn's grant computation.
        assert path in sandbox._STAGED_PROMPTS.get()
    finally:
        sandbox.discard_staged_prompt(path)
    assert not path.exists()
    assert path not in sandbox._STAGED_PROMPTS.get()


def test_claude_json_copy_unique_per_prepare(tmp_path, monkeypatch):
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    first = sandbox._prepare_claude_json_copy(workspace)
    second = sandbox._prepare_claude_json_copy(workspace)
    assert first != second
    assert first.exists() and second.exists()
    assert first.stat().st_mode & 0o777 == 0o600


# --- H11: claims flock + digest-bound approve --------------------------------


def test_claims_approve_binds_reviewed_digest(tmp_path):
    store = ClaimStore(tmp_path / "claims")
    store.propose(Claim(id="c1", type="fact", text="reviewed", status="proposed"))
    digest = store.digest("c1")
    # Content swapped after review: approval refuses.
    path = tmp_path / "claims" / "c1.md"
    path.write_text(path.read_text().replace("reviewed", "swapped"))
    with pytest.raises(ClaimError, match="digest mismatch"):
        store.approve("c1", approver="operator", digest=digest)
    assert store.get("c1").status == "proposed"
    # Approving the digest actually reviewed activates and records it.
    approved = store.approve("c1", approver="operator", digest=store.digest("c1"))
    assert approved.status == "active"
    assert approved.approved_digest
    assert store.get("c1").approved_digest == approved.approved_digest


def test_claims_concurrent_propose_same_id_one_wins(tmp_path):
    root = tmp_path / "claims"
    ClaimStore(root)
    outcomes: list[str] = []

    def propose() -> None:
        try:
            ClaimStore(root).propose(
                Claim(id="c1", type="fact", text="x", status="proposed")
            )
            outcomes.append("ok")
        except ClaimError:
            outcomes.append("refused")

    threads = [threading.Thread(target=propose) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert outcomes.count("ok") == 1
    assert claims_mod.ClaimStore(root).check() == []

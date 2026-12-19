"""Adversarial checks for the four finishing items.

Each test is a bypass attempt against brokerd frontend migration,
taint jail noexec, CLI shape contracts, or cross-process limits --
not a happy-path re-test (those live in the per-item suites).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from claude_on_the_fly import cli_contract, limits
from claude_on_the_fly.brokerd import Brokerd, BrokerdConfig, PeerCredentials

PEER = PeerCredentials(
    pid=os.getpid(), uid=os.getuid(), gid=os.getgid(), mechanism="so_peercred"
)


def _brokerd(tmp_path: Path) -> Brokerd:
    return Brokerd(BrokerdConfig(data_dir=tmp_path, token="tok"))


def _call(d: Brokerd, op: str, args: dict, token: str = "tok") -> dict:
    return d.handle({"op": op, "args": args, "token": token}, PEER)


ASK = {
    "tool_name": "Bash",
    "input": {"command": "rm -rf /tmp/finish-adversarial-target"},
    "tool_use_id": "tu-1",
    "source": "claude",
    # Grants bind to a session/workspace identity; without one brokerd
    # fails closed instead of asking.
    "session_id": "finish-adversarial-session",
    "workspace": "/tmp/finish-adversarial-ws",
}


def test_record_without_precheck_cannot_forge_grant(tmp_path):
    d = _brokerd(tmp_path)
    resp = _call(d, "approval_decide", {**ASK, "phase": "record", "granted": True})
    assert resp["result"]["behavior"] == "deny"
    # And no standing grant was minted: a later precheck still asks.
    resp = _call(d, "approval_decide", {**ASK, "phase": "precheck"})
    assert resp["result"]["behavior"] == "ask"


def test_record_nonce_is_single_use_and_bound(tmp_path):
    d = _brokerd(tmp_path)
    ask = _call(d, "approval_decide", {**ASK, "phase": "precheck"})["result"]
    assert ask["behavior"] == "ask" and ask["ask_nonce"]
    # Wrong tool_use_id with the real nonce: denied, nonce consumed.
    resp = _call(
        d,
        "approval_decide",
        {
            **ASK,
            "tool_use_id": "tu-2",
            "phase": "record",
            "granted": True,
            "ask_nonce": ask["ask_nonce"],
        },
    )
    assert resp["result"]["behavior"] == "deny"
    # Replay of the consumed nonce for the right call: still denied.
    resp = _call(
        d,
        "approval_decide",
        {**ASK, "phase": "record", "granted": True, "ask_nonce": ask["ask_nonce"]},
    )
    assert resp["result"]["behavior"] == "deny"
    # The legitimate flow still works end to end.
    ask = _call(d, "approval_decide", {**ASK, "phase": "precheck"})["result"]
    resp = _call(
        d,
        "approval_decide",
        {**ASK, "phase": "record", "granted": True, "ask_nonce": ask["ask_nonce"]},
    )
    assert resp["result"]["behavior"] == "allow"


def test_broker_mint_unknown_route_and_unknown_op_refused(tmp_path):
    d = _brokerd(tmp_path)
    resp = _call(d, "broker_mint", {"prefix": "/anthropic"})
    assert resp["ok"] is False  # nothing hosted: refuse, never mint blind
    resp = _call(d, "read_credential", {"route": "anthropic"})
    assert resp["ok"] is False
    assert resp["error"]["code"] == "unknown_op"
    resp = _call(d, "ping", {}, token="wrong")
    assert resp["ok"] is False


def test_limits_forged_holder_cannot_raise_cap(tmp_path):
    state = tmp_path / "state"
    lease = limits.CrossProcessLimiter(1, state_dir=state).try_acquire()
    assert lease is not None
    # A second participant declaring a huge limit must not widen the cap.
    assert limits.CrossProcessLimiter(99, state_dir=state).try_acquire() is None
    lease.release()
    # Releasing twice / releasing a guessed token creates no slot.
    lease.release()
    other = limits.CrossProcessLimiter(1, state_dir=state).try_acquire()
    assert other is not None
    assert limits.CrossProcessLimiter(1, state_dir=state).try_acquire() is None
    other.release()


def test_limits_corrupt_state_never_fails_open(tmp_path):
    state = tmp_path / "state"
    state.mkdir(parents=True)
    (state / "turns.json").write_text(json.dumps({"version": 1, "holders": "x"}))
    with pytest.raises(limits.LimitsError):
        limits.CrossProcessLimiter(2, state_dir=state).try_acquire()


def test_cli_shape_bool_is_not_int_and_renamed_event_fails():
    sample = cli_contract.RECORDED_SAMPLES[("claude", "stream-json")]
    lines = [json.loads(line) for line in sample.splitlines() if line.strip()]
    for event in lines:
        if event.get("type") == "result":
            event["duration_ms"] = True  # bool must not satisfy int
    drifted = "\n".join(json.dumps(e) for e in lines)
    with pytest.raises(cli_contract.ContractDrift):
        cli_contract.parse_shape_sample(
            "claude", "stream-json", drifted, strict_unknown=True
        )
    renamed = sample.replace('"type": "result"', '"type": "outcome"')
    if renamed == sample:
        renamed = sample.replace('"type":"result"', '"type":"outcome"')
    assert renamed != sample
    with pytest.raises(cli_contract.ContractDrift):
        cli_contract.parse_shape_sample(
            "claude", "stream-json", renamed, strict_unknown=True
        )


def test_taint_macos_rule_escapes_and_rejects_control_chars(tmp_path):
    from claude_on_the_fly import sandbox_macos

    evil = tmp_path / 'a"b\\c'
    rules = sandbox_macos.taint_exec_deny_rules([evil])
    assert '\\"' in rules and "\\\\" in rules
    with pytest.raises(ValueError):
        sandbox_macos.taint_exec_deny_rules([Path("/tmp/a\nb")])

"""Gap tests for approvals: bounded stores, sweeps, and fail-closed limits."""

from __future__ import annotations

import asyncio

import pytest

from claude_on_the_fly import approvals
from claude_on_the_fly.approvals import (
    ApprovalBroker,
    ApprovalRequest,
    GlobalApprovalBudget,
    GrantStore,
    QuotaTracker,
    RecordingGate,
)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class Quota:
    def __init__(self, limit: int, window_seconds: float | None = None) -> None:
        self.limit = limit
        self.window_seconds = window_seconds


def request(subject: str = "example.com:443") -> ApprovalRequest:
    return ApprovalRequest(kind="host", subject=subject, detail="d")


# --- GrantStore ---


def test_grant_store_sweeps_expired_grants_when_full(monkeypatch):
    monkeypatch.setattr(approvals, "_MAX_GRANTS", 2)
    clock = Clock()
    store = GrantStore(clock=clock)
    store.grant("a", 10)
    store.grant("b", 10)
    clock.now += 11
    store.grant("c", 10)
    assert sorted(store._expiry) == ["c"]
    assert store.allows("c") is True
    assert store.allows("a") is False


# --- GlobalApprovalBudget ---


@pytest.mark.parametrize("limit, window", [(0, 10.0), (-1, 10.0), (5, 0.0), (5, -1.0)])
def test_global_budget_rejects_non_positive_settings(limit, window):
    with pytest.raises(ValueError, match="positive"):
        GlobalApprovalBudget(limit=limit, window_seconds=window)


def test_global_budget_frees_slots_as_the_window_slides():
    clock = Clock()
    budget = GlobalApprovalBudget(limit=2, window_seconds=60.0, clock=clock)
    assert budget.try_acquire() is True
    clock.now += 30
    assert budget.try_acquire() is True
    assert budget.try_acquire() is False
    assert budget.remaining() == 0
    clock.now += 31  # first question aged out
    assert budget.remaining() == 1
    assert budget.try_acquire() is True
    assert budget.try_acquire() is False


def test_global_budget_try_acquire_drops_aged_entries():
    clock = Clock()
    budget = GlobalApprovalBudget(limit=1, window_seconds=10.0, clock=clock)
    assert budget.try_acquire() is True
    assert budget.try_acquire() is False
    clock.now += 11
    assert budget.try_acquire() is True


# --- QuotaTracker ---


def test_quota_tracker_fails_closed_when_the_key_table_is_full():
    clock = Clock()
    tracker = QuotaTracker(clock=clock, max_keys=2)
    quota = Quota(limit=5)  # lifetime quota: nothing ages out by sweep
    assert tracker.charge("a", quota) is True
    assert tracker.charge("b", quota) is True
    # A third key cannot be tracked; the call is refused, not waved through.
    assert tracker.charge("c", quota) is False
    assert "c" not in tracker._hits
    # Existing keys keep counting.
    assert tracker.charge("a", quota) is True


def test_quota_tracker_sweeps_stale_keys_to_make_room():
    clock = Clock()
    tracker = QuotaTracker(clock=clock, max_keys=2)
    quota = Quota(limit=5, window_seconds=60.0)
    assert tracker.charge("a", quota) is True
    assert tracker.charge("b", quota) is True
    clock.now += 86400.0 + 1  # both keys are now older than a day
    assert tracker.charge("c", quota) is True
    assert sorted(tracker._hits) == ["c"]


def test_quota_tracker_sweep_drops_empty_and_day_old_keys_only():
    clock = Clock()
    tracker = QuotaTracker(clock=clock)
    tracker.charge("old", Quota(limit=5, window_seconds=60.0))
    clock.now += 86400.0 + 1
    tracker.charge("fresh", Quota(limit=5, window_seconds=60.0))
    tracker._hits["empty"] = type(tracker._hits["fresh"])()
    tracker.sweep()
    assert sorted(tracker._hits) == ["fresh"]


# --- ApprovalBroker sweeps ---


def test_broker_sweep_drops_expired_cooldowns_and_idle_rate_windows():
    clock = Clock()
    gate = RecordingGate(default=False)
    broker = ApprovalBroker(gate, clock=clock)
    assert asyncio.run(broker.check(request("a:1"))) is False
    assert "host:a:1" in broker._denied_until or broker._denied_until
    assert broker._recent["host"]
    clock.now += 100000
    broker.sweep()
    assert broker._denied_until == {}
    assert "host" not in broker._recent


def test_broker_sweep_keeps_recent_questions_inside_the_window():
    clock = Clock()
    broker = ApprovalBroker(RecordingGate(default=False), clock=clock)
    asyncio.run(broker.check(request("a:1")))
    broker.sweep()
    assert len(broker._recent["host"]) == 1
    assert len(broker._denied_until) == 1


def test_check_sweeps_when_the_cooldown_table_overflows(monkeypatch):
    monkeypatch.setattr(approvals, "_MAX_DENIED", 1)
    clock = Clock()
    gate = RecordingGate(default=False)
    broker = ApprovalBroker(gate, clock=clock)
    broker._denied_until = {"x": clock.now - 1, "y": clock.now - 1}
    # Cooldown for the asked key is absent, so the overflow branch sweeps.
    assert asyncio.run(broker.check(request("new:1"))) is False
    assert "x" not in broker._denied_until and "y" not in broker._denied_until
    assert len(gate.seen) == 1


def test_a_denial_sweeps_a_full_cooldown_table_before_recording(monkeypatch):
    monkeypatch.setattr(approvals, "_MAX_DENIED", 2)
    clock = Clock()
    gate = RecordingGate(default=False)
    broker = ApprovalBroker(gate, clock=clock)
    broker._denied_until = {"x": clock.now - 1, "y": clock.now - 1}
    assert asyncio.run(broker.check(request("new:1"))) is False
    assert sorted(broker._denied_until) == ["host:new:1"]

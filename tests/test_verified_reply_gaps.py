"""Formatter reproduction: sandbox outcomes, host fallback, and the thread bound."""

from __future__ import annotations

import logging
import types

import pytest

from claude_on_the_fly import parse_sandbox
from claude_on_the_fly import verified_reply as vr

SCRIPT = b"import sys\nprint('ran', *sys.argv[1:])\n"


def _sandbox_returning(result):
    async def fake(argv, **kwargs):
        return result

    return fake


def _sandbox_raising(error):
    async def fake(argv, **kwargs):
        raise error

    return fake


def _result(**overrides):
    base = {"timed_out": False, "returncode": 0, "stdout": b"sandboxed\n"}
    base.update(overrides)
    return types.SimpleNamespace(**base)


def test_sandbox_stdout_is_returned(monkeypatch) -> None:
    monkeypatch.setattr(
        parse_sandbox, "run_parse_sandbox", _sandbox_returning(_result())
    )
    assert vr._reproduce(SCRIPT, ("--a",)) == "sandboxed\n"


@pytest.mark.parametrize("bad", [{"timed_out": True}, {"returncode": 3}])
def test_failed_sandbox_run_is_a_delivery_error(monkeypatch, bad) -> None:
    monkeypatch.setattr(
        parse_sandbox, "run_parse_sandbox", _sandbox_returning(_result(**bad))
    )
    with pytest.raises(vr.DeliveryError, match="formatter reproduction failed"):
        vr._reproduce(SCRIPT, ())


def test_unexpected_sandbox_error_is_wrapped_with_its_cause(monkeypatch) -> None:
    boom = RuntimeError("bwrap exploded")
    monkeypatch.setattr(parse_sandbox, "run_parse_sandbox", _sandbox_raising(boom))
    with pytest.raises(vr.DeliveryError, match="formatter reproduction failed") as info:
        vr._reproduce(SCRIPT, ())
    assert info.value.__cause__ is boom


def test_unavailable_sandbox_falls_back_to_host_with_warning(
    monkeypatch, caplog
) -> None:
    monkeypatch.setattr(
        parse_sandbox,
        "run_parse_sandbox",
        _sandbox_raising(parse_sandbox.ParseSandboxUnavailable("no bwrap")),
    )
    with caplog.at_level(logging.WARNING, logger=vr.logger.name):
        output = vr._reproduce(SCRIPT, ("--x", "y"))
    assert output == "ran --x y\n"
    # The daemon's log filter renders the exception through repr() when an
    # earlier test left it installed, so match the parts, not one spelling.
    assert "parse sandbox unavailable (" in caplog.text
    assert "no bwrap" in caplog.text


def test_host_fallback_failure_surfaces_to_the_caller(monkeypatch) -> None:
    monkeypatch.setattr(
        parse_sandbox,
        "run_parse_sandbox",
        _sandbox_raising(parse_sandbox.ParseSandboxUnavailable("no bwrap")),
    )
    with pytest.raises(vr.subprocess.CalledProcessError):
        vr._reproduce(b"raise SystemExit(4)\n", ())


def test_reproduction_thread_that_never_finishes_times_out(monkeypatch) -> None:
    class Stuck:
        def __init__(self, target, daemon):
            self.joined_with = None

        def start(self) -> None:
            pass

        def join(self, timeout=None) -> None:
            self.joined_with = timeout

        def is_alive(self) -> bool:
            return True

    monkeypatch.setattr(vr, "threading", types.SimpleNamespace(Thread=Stuck))
    with pytest.raises(vr.DeliveryError, match="formatter reproduction timed out"):
        vr._reproduce(SCRIPT, ())

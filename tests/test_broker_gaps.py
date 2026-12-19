"""Credential broker: revocation windows, policy asks, quotas, remote routes."""

# ruff: noqa: F401, F811  (fixtures imported from sibling test modules)
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from typing import cast

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker, policy, sandbox_routes
from claude_on_the_fly.broker import Broker, Route

from .test_round1_broker import _route, _start_broker, fake_keychain

REVOKED = "[sandbox] broker authentication required"


# --- request-body refusals ------------------------------------------------------


def test_body_refusal_rejects_json_that_does_not_parse():
    assert broker._body_refusal(b"{not json") == "request body is not parseable JSON"


def test_body_refusal_rejects_json_nested_past_the_decoder_stack():
    deep = b'{"a":' + b"[" * 100_000
    assert broker._body_refusal(deep) == "request body is not parseable JSON"


def test_body_refusal_passes_a_non_object_document_through(monkeypatch):
    monkeypatch.setattr(broker.json, "loads", lambda body: ["not", "an", "object"])
    assert broker._body_refusal(b"{}") is None


@pytest.mark.parametrize("n", [0, 17, 99, True, "2"])
def test_body_refusal_bounds_parallel_completions(n):
    body = json.dumps({"model": "m", "n": n}).encode()
    assert broker._body_refusal(body) == "n must be an integer between 1 and 16"


def test_body_refusal_accepts_parallel_completions_in_range():
    assert broker._body_refusal(b'{"n": 16}') is None


# --- per-turn token bookkeeping -------------------------------------------------


async def test_minting_drops_budgets_of_tokens_nobody_revoked(fake_keychain):
    bro, runner, _ = await _start_broker([_route()])
    try:
        bro._budgets = {f"dead-{index}": broker._TurnBudget(1) for index in range(4097)}
        token_url = bro._mint("/anthropic")
        assert token_url
        assert bro._budgets == {}
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_turn_url_refuses_an_unknown_prefix(fake_keychain):
    bro, runner, _ = await _start_broker([_route()])
    try:
        with (
            pytest.raises(ValueError, match="unknown broker route: /nope"),
            bro.turn_url("/nope"),
        ):
            raise AssertionError("entering the turn URL should have raised")
    finally:
        await bro.stop()
        await runner.cleanup()


class _NoCredentials:
    """A named profile that grants no credential on any route."""

    def credentials(self, prefix):
        return frozenset()


def _profiled_turn(urls=None):
    profile = cast("sandbox_routes.Profile", _NoCredentials())
    return sandbox_routes.Turn("jail", urls or {}, False, None, profile)


@contextlib.contextmanager
def _inside(turn):
    token = sandbox_routes._turn.set(turn)
    try:
        yield turn
    finally:
        sandbox_routes._turn.reset(token)
        turn.stack.close()


async def test_route_url_in_a_turn_refuses_a_route_the_profile_does_not_grant(
    fake_keychain,
):
    bro, runner, _ = await _start_broker([_route()])
    try:
        with (
            _inside(_profiled_turn()),
            pytest.raises(PermissionError, match="/anthropic is not granted"),
        ):
            bro.route_url("/anthropic")
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_scoped_url_withholds_a_route_the_profile_does_not_grant(fake_keychain):
    bro, runner, _ = await _start_broker([_route()])
    try:
        with _inside(_profiled_turn()):
            assert broker.scoped_url(bro._daemon_route_url("/anthropic")) is None
    finally:
        await bro.stop()
        await runner.cleanup()


class _FakeRemote:
    """The slice of brokerd.RemoteBroker that scoped_url talks to."""

    def __init__(self, route, *, mint_error: Exception | None = None):
        self._route = route
        self._mint_error = mint_error
        self.minted: list[str] = []
        self.revoked: list[str] = []

    def _match(self, path):
        return self._route if path.startswith(self._route.prefix) else None

    def mint(self, prefix):
        if self._mint_error is not None:
            raise self._mint_error
        self.minted.append(prefix)
        return f"minted-{len(self.minted)}"

    def revoke(self, value):
        self.revoked.append(value)


def _placeholder_url(port, route_path="/anthropic/"):
    from claude_on_the_fly.brokerd import PLACEHOLDER_TOKEN

    return f"http://127.0.0.1:{port}/_session/{PLACEHOLDER_TOKEN}{route_path}"


def test_remote_route_mints_and_revokes_with_the_turn(monkeypatch):
    remote = _FakeRemote(_route())
    monkeypatch.setitem(broker._remote_listeners, 4711, remote)
    turn = sandbox_routes.Turn("jail", {}, False, None, None)
    with _inside(turn):
        value = broker.scoped_url(_placeholder_url(4711))
        assert value == "minted-1"
        assert broker.scoped_url(_placeholder_url(4711)) == "minted-1"
        assert remote.revoked == []
    assert remote.revoked == ["minted-1"]


def test_remote_route_refuses_a_url_without_the_placeholder_token(monkeypatch):
    remote = _FakeRemote(_route())
    monkeypatch.setitem(broker._remote_listeners, 4711, remote)
    with _inside(sandbox_routes.Turn("jail", {}, False, None, None)):
        assert (
            broker.scoped_url("http://127.0.0.1:4711/_session/other/anthropic") is None
        )
    assert remote.minted == []


def test_remote_route_refuses_a_path_no_route_matches(monkeypatch):
    remote = _FakeRemote(_route())
    monkeypatch.setitem(broker._remote_listeners, 4711, remote)
    with _inside(sandbox_routes.Turn("jail", {}, False, None, None)):
        assert broker.scoped_url(_placeholder_url(4711, "/unmapped/")) is None
    assert remote.minted == []


def test_remote_route_refuses_a_route_the_profile_does_not_grant(monkeypatch):
    remote = _FakeRemote(_route())
    monkeypatch.setitem(broker._remote_listeners, 4711, remote)
    with _inside(_profiled_turn()):
        assert broker.scoped_url(_placeholder_url(4711)) is None
    assert remote.minted == []


def test_remote_route_logs_and_refuses_when_brokerd_cannot_mint(monkeypatch, caplog):
    remote = _FakeRemote(_route(), mint_error=OSError("socket closed"))
    monkeypatch.setitem(broker._remote_listeners, 4711, remote)
    with _inside(sandbox_routes.Turn("jail", {}, False, None, None)):
        assert broker.scoped_url(_placeholder_url(4711)) is None
    assert "brokerd mint failed for /anthropic" in caplog.text


async def test_local_listener_refuses_a_route_the_profile_does_not_grant(fake_keychain):
    bro, runner, _ = await _start_broker([_route()])
    try:
        url = bro._daemon_route_url("/anthropic")
        with _inside(_profiled_turn()):
            assert broker.scoped_url(url) is None
    finally:
        await bro.stop()
        await runner.cleanup()


# --- revocation while a request is in flight ------------------------------------


async def _post_in_turn(bro, body=b"{}"):
    """POST one model call on a fresh per-turn URL; return (status, text, url)."""
    async with ClientSession() as client:
        with bro.turn_url("/anthropic") as url:
            response = await client.post(url + "/v1/messages", data=body)
            return response.status, await response.text(), url


def _revoke_on(monkeypatch, bro, owner, name, *, result=None, after=False):
    """Replace `owner.name` so it revokes every live token when called."""
    original = getattr(owner, name)

    async def replacement(*args, **kwargs):
        if not after:
            for token in list(bro._restricted):
                bro.revoke(token)
        outcome = original(*args, **kwargs)
        if asyncio.iscoroutine(outcome):
            outcome = await outcome
        if after:
            for token in list(bro._restricted):
                bro.revoke(token)
        return outcome if result is None else result

    monkeypatch.setattr(owner, name, replacement)


async def test_token_revoked_by_the_scope_check_is_refused(fake_keychain, monkeypatch):
    bro, runner, received = await _start_broker([_route()])
    try:

        async def revoking_denial(self, *args, **kwargs):
            for token in list(self._restricted):
                self.revoke(token)

        monkeypatch.setattr(Broker, "_scope_denial", revoking_denial)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_token_revoked_while_the_policy_gate_runs_is_refused(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:

        def revoking_gate(*args):
            for token in list(bro._restricted):
                bro.revoke(token)

        monkeypatch.setattr(policy, "gate", revoking_gate)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_token_revoked_while_the_body_is_read_is_refused(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:
        _revoke_on(monkeypatch, bro, web.BaseRequest, "read", after=True)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_token_revoked_while_queued_on_the_semaphore_is_refused(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:

        @contextlib.asynccontextmanager
        async def revoking_acquire(semaphore, timeout):
            for token in list(bro._restricted):
                bro.revoke(token)
            yield

        monkeypatch.setattr(broker, "_acquire_with_timeout", revoking_acquire)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_a_turn_that_cannot_get_a_slot_gets_429(fake_keychain, monkeypatch):
    bro, runner, received = await _start_broker([_route()])
    try:

        class timing_out:
            def __init__(self, semaphore, timeout):
                pass

            async def __aenter__(self):
                raise TimeoutError

            async def __aexit__(self, *exc_info):
                return None

        monkeypatch.setattr(broker, "_acquire_with_timeout", timing_out)
        status, text, _ = await _post_in_turn(bro)
        assert status == 429
        assert text == "[sandbox] too many concurrent broker requests this turn."
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_token_revoked_before_the_response_streams_is_refused(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:
        _revoke_on(monkeypatch, bro, Broker, "_send", after=True)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert len(received) == 1  # the upstream saw it; the caller never gets it
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_token_revoked_mid_stream_truncates_the_body(fake_keychain, caplog):
    first_sent = asyncio.Event()
    may_continue = asyncio.Event()

    async def two_part(request: web.Request) -> web.StreamResponse:
        response = web.StreamResponse()
        await response.prepare(request)
        await response.write(b"first-part;")
        first_sent.set()
        await may_continue.wait()
        await response.write(b"second-part")
        await response.write_eof()
        return response

    bro, runner, _ = await _start_broker([_route()], upstream_handler=two_part)
    try:
        async with ClientSession() as client:
            with bro.turn_url("/anthropic") as url:
                response = await client.post(url + "/v1/messages", data=b"{}")
                first = await response.content.readany()
                await asyncio.wait_for(first_sent.wait(), timeout=5)
                bro.revoke(url)
                may_continue.set()
                rest = await response.content.read()
        assert first == b"first-part;"
        assert b"second-part" not in rest
        assert "response cut (token revoked)" in caplog.text
    finally:
        may_continue.set()
        await bro.stop()
        await runner.cleanup()


# --- 401 retry with a rotating credential source ---------------------------------


class _RevokingSource:
    """A source whose second look at the credential revokes the caller."""

    def __init__(self, bro_ref: dict, *, revoke_in: str):
        self._refs = bro_ref
        self._revoke_in = revoke_in
        self.calls = 0

    def _revoke(self):
        bro = self._refs["broker"]
        for token in list(bro._restricted):
            bro.revoke(token)

    async def headers(self):
        self.calls += 1
        if self.calls == 2 and self._revoke_in == "headers":
            self._revoke()
        return {"Authorization": f"Bearer t{self.calls}"}

    async def recover(self, sent):
        if self._revoke_in == "recover":
            self._revoke()
        return True


async def _source_broker(source):
    async def always_401(request: web.Request) -> web.Response:
        return web.Response(status=401, text="expired")

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", always_401)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    bro = Broker(
        [
            Route(
                prefix="/chatgpt",
                upstream=f"http://localhost:{port}",
                header="authorization",
                keychain_service="",
                source=source,
            )
        ]
    )
    await bro.start()
    return bro, runner


@pytest.mark.parametrize("revoke_in", ["recover", "headers"])
async def test_token_revoked_during_a_401_retry_is_refused(fake_keychain, revoke_in):
    refs: dict = {}
    source = _RevokingSource(refs, revoke_in=revoke_in)
    bro, runner = await _source_broker(source)
    refs["broker"] = bro
    try:
        async with ClientSession() as client:
            with bro.turn_url("/chatgpt") as url:
                response = await client.post(url + "/x", data=b"{}")
                assert (response.status, await response.text()) == (403, REVOKED)
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_scope_approval_for_a_revoked_token_authorises_nothing(
    fake_keychain, monkeypatch
):
    bro, runner, _ = await _start_broker([_route()])
    try:
        asked: list[str] = []

        async def approve(self, route, *, subject, detail):
            asked.append(subject)
            return True

        monkeypatch.setattr(Broker, "_ask_scope", approve)
        route = bro._match("/anthropic")
        denial = await bro._scope_denial(
            route, "GET", "v1/models", (), still_authorized=lambda: False
        )
        assert asked
        assert denial is not None
        assert (denial.status, denial.text) == (403, REVOKED)
    finally:
        await bro.stop()
        await runner.cleanup()


# --- unified policy on the credential route --------------------------------------


def _entry(*, decision, quota=None):
    return policy.PolicyEntry(
        name="credential-entry",
        kind="credential",
        decision=decision,
        scope=("POST", "/v1/messages"),
        quota=quota,
    )


async def test_policy_ask_that_is_declined_refuses_the_operation(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:
        entry = _entry(decision=policy.Verdict.ASK)
        monkeypatch.setattr(
            policy, "gate", lambda *a: policy.Decision(policy.Verdict.ASK, entry, "ask")
        )
        asked: list[str] = []

        async def decline(self, route, *, subject, detail):
            asked.append(subject)
            return False

        monkeypatch.setattr(Broker, "_ask_scope", decline)
        status, text, _ = await _post_in_turn(bro)
        assert status == 403
        assert "does not permit this operation" in text
        assert asked and asked[0].endswith(" (policy)")
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_policy_ask_approval_for_a_dead_turn_authorises_nothing(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:
        entry = _entry(decision=policy.Verdict.ASK)
        monkeypatch.setattr(
            policy, "gate", lambda *a: policy.Decision(policy.Verdict.ASK, entry, "ask")
        )

        async def approve_after_revoke(self, route, *, subject, detail):
            for token in list(self._restricted):
                self.revoke(token)
            return True

        monkeypatch.setattr(Broker, "_ask_scope", approve_after_revoke)
        status, text, _ = await _post_in_turn(bro)
        assert (status, text) == (403, REVOKED)
        assert received == []
    finally:
        await bro.stop()
        await runner.cleanup()


async def test_policy_quota_refuses_the_call_after_the_limit(
    fake_keychain, monkeypatch
):
    bro, runner, received = await _start_broker([_route()])
    try:
        quota = policy.Quota(limit=1)
        entry = _entry(decision=policy.Verdict.ALLOW, quota=quota)
        monkeypatch.setattr(
            policy,
            "gate",
            lambda *a: policy.Decision(policy.Verdict.ALLOW, entry, "allow", quota),
        )
        first, _, _ = await _post_in_turn(bro)
        second, text, _ = await _post_in_turn(bro)
        assert first == 200
        assert second == 429
        assert text == "[sandbox] policy quota exhausted for this route."
        assert len(received) == 1
    finally:
        await bro.stop()
        await runner.cleanup()


# --- the default broker inside a routed turn -------------------------------------


async def test_default_broker_publishes_into_a_routed_turn_not_the_process(
    monkeypatch,
):
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "legacy")
    monkeypatch.setattr(broker, "keychain_exists", lambda service: True)
    monkeypatch.setattr(broker, "read_keychain", lambda service: "REAL")
    monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
    with sandbox_routes.use("jail", {}) as urls:
        bro = await broker.start_default_broker()
        assert bro is not None
        try:
            assert (
                urls["ANTHROPIC_BASE_URL"] == bro.base_url_env()["ANTHROPIC_BASE_URL"]
            )
            assert "ANTHROPIC_BASE_URL" not in os.environ
        finally:
            await bro.stop()

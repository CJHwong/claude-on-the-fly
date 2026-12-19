"""Gap coverage for the egress proxy: refusals, bounds and registration races.

Each test pins a decision the proxy makes about outbound traffic: refuse, cut,
or allow. Handshake tests use a real loopback listener. Registration and
policy tests call the gate directly so the decision itself is what is asserted.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import cast

import pytest

from claude_on_the_fly import egress, policy, settings
from claude_on_the_fly.approvals import ApprovalBroker, RecordingGate
from claude_on_the_fly.egress import _Decision, _LiveTunnel, _TunnelBudget

from .test_egress import PROXY_TOKEN, EgressProxy, proxy_authorization
from .test_egress_hardening import pin_resolution, start_echo_server

LOG = "claude_on_the_fly.egress"


@pytest.fixture
def public_ports(monkeypatch):
    """Real port policy (443 only) under a deterministic function."""
    monkeypatch.setattr(egress, "default_allowed_ports", lambda: frozenset({443}))


def _open_proxy(**kwargs) -> EgressProxy:
    gate = kwargs.pop("gate", RecordingGate(default=True))
    return EgressProxy(ApprovalBroker(gate), **kwargs)


class FakeWriter:
    """The writer half a tunnel closes; records that it was closed."""

    def __init__(self) -> None:
        self.closed = False
        self.written = b""

    def write(self, data: bytes) -> None:
        self.written += data

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True


def as_writer(writer: FakeWriter) -> asyncio.StreamWriter:
    """The fake, typed as the stream writer a tunnel expects."""
    return cast(asyncio.StreamWriter, writer)


def live_tunnel(host: str, port: int, pair: tuple[FakeWriter, FakeWriter]):
    return _LiveTunnel(host, port, as_writer(pair[0]), as_writer(pair[1]))


# --- address and config parsing ---


def test_an_unparseable_address_is_not_public():
    assert egress._is_non_public_address("not-an-address") is False


def test_allowed_ports_section_must_be_a_mapping():
    with pytest.raises(ValueError, match="egress section must be a mapping"):
        egress._parse_ports(["8443"], source="cfg")


def test_allowed_ports_value_must_be_a_list():
    with pytest.raises(ValueError, match="allowed_ports must be a list"):
        egress._parse_ports({"allowed_ports": 8443}, source="cfg")


def test_a_malformed_operator_ports_setting_falls_back_to_443_only(
    operator_settings, caplog
):
    operator_settings.write_text("egress:\n  allowed_ports: 8443\n")
    with caplog.at_level(logging.ERROR, logger=LOG):
        ports = egress.default_allowed_ports()
    assert ports == frozenset({443})
    assert "port 443 only" in caplog.text
    assert "allowed_ports must be a list" in caplog.text


def test_tunnel_ttl_off_means_grant_aligned(operator_settings, monkeypatch):
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_TTL_SECONDS", "off")
    monkeypatch.delenv("COTF_EGRESS_TUNNEL_MAX_BYTES", raising=False)
    ttl, max_bytes = egress.configured_tunnel_limits()
    assert ttl is None
    assert max_bytes == egress.DEFAULT_TUNNEL_MAX_BYTES


def test_a_bad_tunnel_bound_keeps_the_default_under_warn(
    operator_settings, monkeypatch, caplog
):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    monkeypatch.setenv("COTF_EGRESS_TUNNEL_MAX_BYTES", "lots")
    monkeypatch.delenv("COTF_EGRESS_TUNNEL_TTL_SECONDS", raising=False)
    with caplog.at_level(logging.ERROR, logger=LOG):
        ttl, max_bytes = egress.configured_tunnel_limits()
    assert (ttl, max_bytes) == (None, egress.DEFAULT_TUNNEL_MAX_BYTES)
    assert "default tunnel bound applies" in caplog.text


def test_a_bad_session_bound_is_left_out_under_warn(
    operator_settings, monkeypatch, caplog
):
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    monkeypatch.setenv("COTF_EGRESS_IDLE_TIMEOUT_SECONDS", "soon")
    monkeypatch.setenv("COTF_EGRESS_MAX_CONCURRENT_TUNNELS", "4")
    for name in (
        "COTF_EGRESS_SESSION_MAX_BYTES",
        "COTF_EGRESS_PREAPPROVED_TTL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    with caplog.at_level(logging.ERROR, logger=LOG):
        limits = egress.configured_session_limits()
    # The malformed key is absent, so the constructor default applies; the
    # well-formed neighbour still takes effect.
    assert limits == {"max_concurrent_tunnels": 4}
    assert "default session bound applies" in caplog.text


@pytest.mark.parametrize(
    "name",
    [
        "session_max_bytes",
        "max_concurrent_tunnels",
        "preapproved_ttl_seconds",
        "idle_timeout_seconds",
    ],
)
@pytest.mark.parametrize("bad", [0, -1])
def test_constructor_refuses_a_non_positive_session_bound(name, bad):
    with pytest.raises(ValueError, match=f"{name} must be positive or None"):
        _open_proxy(**{name: bad})


# --- the request handshake ---


async def _raw_exchange(port: int, payload: bytes, *, close_write: bool = False):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(payload)
    await writer.drain()
    if close_write:
        writer.write_eof()
    try:
        return await asyncio.wait_for(reader.read(65536), timeout=5)
    finally:
        writer.close()


async def test_a_silent_client_is_dropped_without_a_response(monkeypatch):
    monkeypatch.setattr(egress, "_CONNECT_TIMEOUT_SECONDS", 0.05)
    proxy = _open_proxy()
    port = await proxy.start()
    try:
        assert await _raw_exchange(port, b"") == b""
    finally:
        await proxy.stop()


async def test_a_client_that_never_ends_its_headers_is_dropped(monkeypatch):
    monkeypatch.setattr(egress, "_CONNECT_TIMEOUT_SECONDS", 0.2)
    proxy = _open_proxy()
    port = await proxy.start()
    try:
        data = await _raw_exchange(
            port, b"CONNECT a.example:443 HTTP/1.1\r\nHost: a\r\n"
        )
        assert data == b""
    finally:
        await proxy.stop()


async def test_oversized_headers_get_431():
    proxy = _open_proxy()
    port = await proxy.start()
    try:
        filler = b"X-Pad: " + b"a" * 1000 + b"\r\n"
        data = await _raw_exchange(
            port, b"CONNECT a.example:443 HTTP/1.1\r\n" + filler * 70 + b"\r\n"
        )
        assert data.startswith(b"HTTP/1.1 431")
        assert b"request headers too large" in data
    finally:
        await proxy.stop()


async def test_too_many_headers_get_431():
    proxy = _open_proxy()
    port = await proxy.start()
    try:
        data = await _raw_exchange(
            port, b"CONNECT a.example:443 HTTP/1.1\r\n" + b"X-N: 1\r\n" * 150
        )
        assert data.startswith(b"HTTP/1.1 431")
    finally:
        await proxy.stop()


async def test_a_client_gone_mid_headers_is_dropped_quietly():
    proxy = _open_proxy()
    port = await proxy.start()
    try:
        data = await _raw_exchange(
            port, b"CONNECT a.example:443 HTTP/1.1\r\nHost: a", close_write=True
        )
        # EOF mid-line: the header block parses as terminated, so the request
        # reaches the auth gate and is refused there, not tunnelled.
        assert data.startswith(b"HTTP/1.1 407")
    finally:
        await proxy.stop()


class TestProxyAuthorization:
    async def _get(self, proxy: EgressProxy, header: str) -> bytes:
        port = await proxy.start()
        try:
            request = f"GET http://x.example/ HTTP/1.1\r\n{header}\r\n\r\n"
            return await _raw_exchange(port, request.encode())
        finally:
            await proxy.stop()

    async def test_a_proxy_that_does_not_require_auth_skips_the_check(self):
        proxy = _open_proxy(require_auth=False)
        data = await self._get(proxy, "Host: x.example")
        # Past the auth gate it is refused for its method, not its credentials.
        assert data.startswith(b"HTTP/1.1 405")

    async def test_the_same_request_is_refused_when_auth_is_required(self):
        proxy = _open_proxy(auth_token=PROXY_TOKEN)
        data = await self._get(proxy, "Host: x.example")
        assert data.startswith(b"HTTP/1.1 407")

    async def test_malformed_basic_credentials_are_refused(self):
        proxy = _open_proxy(auth_token=PROXY_TOKEN)
        data = await self._get(proxy, "Proxy-Authorization: Basic !!!not-base64!!!")
        assert data.startswith(b"HTTP/1.1 407")

    async def test_the_right_basic_credentials_pass(self):
        proxy = _open_proxy(auth_token=PROXY_TOKEN)
        data = await self._get(proxy, proxy_authorization())
        assert data.startswith(b"HTTP/1.1 405")

    async def test_a_bearer_token_is_accepted(self):
        proxy = _open_proxy(auth_token=PROXY_TOKEN)
        data = await self._get(proxy, f"Proxy-Authorization: Bearer {PROXY_TOKEN}")
        assert data.startswith(b"HTTP/1.1 405")

    async def test_a_wrong_bearer_token_is_refused(self):
        proxy = _open_proxy(auth_token=PROXY_TOKEN)
        data = await self._get(proxy, "Proxy-Authorization: Bearer wrong-token")
        assert data.startswith(b"HTTP/1.1 407")


# --- registration races ---


async def _connect_expecting_status(port: int, target: str):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        f"{proxy_authorization()}\r\n\r\n".encode()
    )
    await writer.drain()
    status = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=5)
    return status, reader, writer


async def test_policy_changing_before_registration_refuses_the_tunnel(
    monkeypatch, public_ports, caplog
):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = _open_proxy(allowed_hosts=frozenset({"upstream.example"}))
    monkeypatch.setattr(proxy, "_still_permitted", lambda *a, **k: False)
    port = await proxy.start()
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            status, reader, writer = await _connect_expecting_status(
                port, "upstream.example:443"
            )
        assert status.startswith(b"HTTP/1.1 403")
        assert "before tunnel registration" in caplog.text
        # The server closes after refusing, so EOF means its cleanup ran.
        assert await asyncio.wait_for(reader.read(), timeout=5) is not None
        writer.close()
        assert "upstream.example" not in proxy._live_tunnels
    finally:
        await proxy.stop()
        echo.close()


async def test_policy_changing_during_the_200_drain_cuts_before_any_byte(
    monkeypatch, public_ports, caplog
):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = _open_proxy(allowed_hosts=frozenset({"upstream.example"}))
    answers = iter([True, False])
    monkeypatch.setattr(proxy, "_still_permitted", lambda *a, **k: next(answers))
    port = await proxy.start()
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            status, reader, writer = await _connect_expecting_status(
                port, "upstream.example:443"
            )
            # The proxy cuts right after the 200, so under load the cut can land
            # before this write; a reset is the same "no byte crossed" outcome.
            try:
                writer.write(b"leak")
                await writer.drain()
                rest = await asyncio.wait_for(reader.read(1024), timeout=5)
            except ConnectionError:
                rest = b""
        assert status.startswith(b"HTTP/1.1 200")
        # No byte crossed: an echo upstream would have answered b"LEAK".
        assert rest == b""
        assert "cut before first byte" in caplog.text
        writer.close()
    finally:
        await proxy.stop()
        echo.close()


# --- _still_permitted ---


class TestStillPermitted:
    def _proxy(self, **kwargs) -> EgressProxy:
        kwargs.setdefault("allowed_hosts", frozenset({"example.com"}))
        kwargs.setdefault("allowed_ports", frozenset({443}))
        return _open_proxy(**kwargs)

    def _decision(self, **kwargs) -> _Decision:
        return _Decision("93.184.216.34", "pre-approved host", **kwargs)

    def test_a_never_ask_host_is_refused(self):
        proxy = self._proxy(never_ask=frozenset({"example.com"}))
        assert not proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )

    def test_a_port_removed_from_the_set_is_refused(self):
        proxy = self._proxy()
        assert proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )
        assert not proxy._still_permitted(
            "example.com", 8443, self._decision(), proxy._auth_token
        )

    def test_a_turn_profile_narrows_to_its_own_hosts_on_443(self, monkeypatch):
        proxy = self._proxy()
        other = SimpleNamespace(
            profile=SimpleNamespace(raw={"hosts": ["other.example"]})
        )
        own = SimpleNamespace(profile=SimpleNamespace(raw={"hosts": ["example.com"]}))
        monkeypatch.setattr(proxy, "_turn", other)
        assert not proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )
        monkeypatch.setattr(proxy, "_turn", own)
        assert proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )

    def test_a_policy_deny_cuts_a_decision_taken_earlier(self, monkeypatch):
        proxy = self._proxy()
        monkeypatch.setattr(
            policy,
            "gate",
            lambda *a: policy.Decision(policy.Verdict.DENY, None, "test"),
        )
        assert not proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )

    def test_a_policy_ask_removes_the_pre_approved_shortcut(self, monkeypatch):
        proxy = self._proxy()
        monkeypatch.setattr(
            policy,
            "gate",
            lambda *a: policy.Decision(policy.Verdict.ASK, None, "test"),
        )
        assert not proxy._still_permitted(
            "example.com", 443, self._decision(), proxy._auth_token
        )


# --- policy decisions ---


async def test_a_policy_deny_refuses_before_any_resolution(monkeypatch, caplog):
    echo_port, echo = await start_echo_server()
    calls = pin_resolution(monkeypatch, echo_port)
    proxy = _open_proxy(
        allowed_hosts=frozenset({"upstream.example"}),
        allowed_ports=frozenset({443}),
    )
    monkeypatch.setattr(
        policy,
        "gate",
        lambda *a: policy.Decision(policy.Verdict.DENY, None, "test"),
    )
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            decision = await proxy._permitted("upstream.example", 443)
        assert decision.address is None
        assert decision.because == "policy deny"
        assert "policy deny" in caplog.text
        assert calls == []
    finally:
        echo.close()


@pytest.mark.parametrize(
    ("tunnel_ttl", "preapproved", "expected"),
    [
        (30.0, None, 30.0),
        (30.0, 10.0, 10.0),
        (30.0, 100.0, 30.0),
        (None, 100.0, 100.0),
    ],
)
async def test_a_preapproved_tunnel_takes_the_shorter_of_the_two_ttls(
    monkeypatch, tunnel_ttl, preapproved, expected
):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = _open_proxy(
        allowed_hosts=frozenset({"upstream.example"}),
        allowed_ports=frozenset({443}),
        tunnel_ttl_seconds=tunnel_ttl,
        preapproved_ttl_seconds=preapproved,
    )
    try:
        decision = await proxy._permitted("upstream.example", 443)
        assert decision.address is not None
        assert decision.tunnel_ttl_seconds == expected
    finally:
        echo.close()


async def test_a_grant_that_expires_while_dns_answers_opens_nothing(
    monkeypatch, caplog
):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = _open_proxy(allowed_ports=frozenset({443}))
    monkeypatch.setattr(proxy._approvals, "remaining", lambda key: None)
    try:
        with caplog.at_level(logging.WARNING, logger=LOG):
            decision = await proxy._permitted("asked.example", 443)
        assert decision.address is None
        assert decision.because == "grant expired"
        assert "grant expired before tunnel opened" in caplog.text
    finally:
        echo.close()


# --- policy refresh cuts live tunnels on a removed port ---


def test_removing_a_port_cuts_its_live_tunnels_but_not_private_ones(
    monkeypatch, caplog
):
    monkeypatch.setattr(egress, "default_allowed_ports", lambda: frozenset({443, 8443}))
    proxy = _open_proxy(private_allowed_hosts=frozenset({"dev.local"}))
    doomed = (FakeWriter(), FakeWriter())
    kept = (FakeWriter(), FakeWriter())
    unaffected = (FakeWriter(), FakeWriter())
    proxy._live_tunnels = {
        "api.example": {live_tunnel("api.example", 8443, doomed)},
        "dev.local": {live_tunnel("dev.local", 8443, kept)},
        "other.example": {live_tunnel("other.example", 443, unaffected)},
    }
    proxy._allowed_ports = frozenset({443, 8443})
    monkeypatch.setattr(egress, "default_allowed_ports", lambda: frozenset({443}))
    with caplog.at_level(logging.WARNING, logger=LOG):
        proxy._refresh_policy()
    assert all(writer.closed for writer in doomed)
    assert not any(writer.closed for writer in kept)
    assert not any(writer.closed for writer in unaffected)
    assert "port removed by policy refresh" in caplog.text


# --- tunnel bounds ---


async def test_a_ttl_already_spent_closes_the_tunnel_and_says_why(caplog):
    proxy = _open_proxy()
    client, upstream = FakeWriter(), FakeWriter()
    with caplog.at_level(logging.WARNING, logger=LOG):
        await asyncio.wait_for(
            proxy._tunnel(
                asyncio.StreamReader(),
                as_writer(client),
                (asyncio.StreamReader(), as_writer(upstream)),
                ttl_seconds=0.0,
                label="api.example:443",
            ),
            timeout=5,
        )
    assert client.closed and upstream.closed
    assert "api.example:443 closed at TTL 0.000s" in caplog.text


async def test_an_idle_limit_already_spent_closes_before_waiting(caplog):
    proxy = _open_proxy(idle_timeout_seconds=1e-9)
    client, upstream = FakeWriter(), FakeWriter()
    with caplog.at_level(logging.WARNING, logger=LOG):
        await asyncio.wait_for(
            proxy._tunnel(
                asyncio.StreamReader(),
                as_writer(client),
                (asyncio.StreamReader(), as_writer(upstream)),
            ),
            timeout=5,
        )
    assert client.closed and upstream.closed
    assert "idle timeout 1e-09s" in caplog.text


async def test_an_idle_tunnel_is_closed_and_says_why(caplog):
    proxy = _open_proxy(idle_timeout_seconds=0.01)
    client, upstream = FakeWriter(), FakeWriter()
    with caplog.at_level(logging.WARNING, logger=LOG):
        await asyncio.wait_for(
            proxy._tunnel(
                asyncio.StreamReader(),
                as_writer(client),
                (asyncio.StreamReader(), as_writer(upstream)),
            ),
            timeout=5,
        )
    assert client.closed and upstream.closed
    assert "idle timeout 0.01s" in caplog.text


async def test_a_revoked_grant_cuts_the_tunnel(caplog):
    proxy = _open_proxy()
    client_reader = asyncio.StreamReader()
    client_reader.feed_eof()
    client, upstream = FakeWriter(), FakeWriter()
    with caplog.at_level(logging.WARNING, logger=LOG):
        await asyncio.wait_for(
            proxy._tunnel(
                client_reader,
                as_writer(client),
                (asyncio.StreamReader(), as_writer(upstream)),
                label="api.example:443",
                grant_key="host:api.example:443",
            ),
            timeout=5,
        )
    assert "grant revoked or expired" in caplog.text
    assert client.closed and upstream.closed


async def test_a_live_grant_keeps_the_tunnel_through_a_recheck_wakeup(
    monkeypatch, caplog
):
    proxy = _open_proxy(idle_timeout_seconds=None)
    proxy._approvals.store.grant("host:api.example:443", ttl_seconds=3600)
    client_reader, upstream_reader = asyncio.StreamReader(), asyncio.StreamReader()
    client_reader.feed_eof()
    upstream_reader.feed_eof()
    real_wait = asyncio.wait
    calls: list[int] = []

    async def wait_once_empty(pending, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            # The 30s re-check wakeup: nothing finished, nothing expired.
            return set(), set(pending)
        return await real_wait(pending, **kwargs)

    monkeypatch.setattr(egress.asyncio, "wait", wait_once_empty)
    client, upstream = FakeWriter(), FakeWriter()
    with caplog.at_level(logging.WARNING, logger=LOG):
        await asyncio.wait_for(
            proxy._tunnel(
                client_reader,
                as_writer(client),
                (upstream_reader, as_writer(upstream)),
                grant_key="host:api.example:443",
            ),
            timeout=5,
        )
    assert len(calls) >= 2
    # The wakeup did not close the tunnel by itself: both sides closed only
    # after the pipes ended, and no limit was reported.
    assert "closed at" not in caplog.text
    assert "grant revoked" not in caplog.text
    assert client.closed and upstream.closed


async def test_the_session_byte_budget_refuses_the_chunk_that_crosses_it():
    proxy = _open_proxy(session_max_bytes=10)
    budget = _TunnelBudget(None, proxy=proxy, now=0.0)
    assert budget.spend(6) is True
    assert budget.exceeded is False
    assert budget.spend(6) is False
    assert budget.exceeded is True
    assert budget.total == 12
    assert proxy._session_bytes == 12


async def test_a_second_tunnel_is_charged_to_the_same_session_budget():
    proxy = _open_proxy(session_max_bytes=10)
    first = _TunnelBudget(None, proxy=proxy, now=0.0)
    second = _TunnelBudget(None, proxy=proxy, now=0.0)
    assert first.spend(8) is True
    assert second.spend(8) is False
    assert second.exceeded is True
    assert first.exceeded is False


def test_settings_module_is_the_source_of_strictness():
    # Guard for the warn-mode tests above: they depend on this switch name.
    assert hasattr(settings, "strict_config")

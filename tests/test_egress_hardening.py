"""Hardening tests for the egress proxy.

Pins the order and bounds the proxy promises: an unapproved host is never
resolved (the DNS query name is itself an exfiltration channel), approval is
followed by resolution plus the private-address check, CONNECT is port-443
unless explicitly configured otherwise, non-public address space includes
CGNAT and friends, and tunnels die at their TTL / byte cap.
"""

from __future__ import annotations

import asyncio
import socket

import pytest

from claude_on_the_fly import egress
from claude_on_the_fly.approvals import ApprovalBroker, RecordingGate

# The pinned-token proxy and its auth header: the proxy 407s a CONNECT
# without the session token, and these tests speak CONNECT by hand.
from tests.test_egress import EgressProxy, proxy_authorization


async def start_echo_server() -> tuple[int, asyncio.Server]:
    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            while data := await reader.read(1024):
                writer.write(data.upper())
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server.sockets[0].getsockname()[1], server


def pin_resolution(monkeypatch, echo_port: int, address: str = "203.0.113.7"):
    """Resolver stub answering `address`, recording every lookup.

    The proxy's upstream connect to the pinned address is remapped to the
    local echo server, as in test_egress.pin_public_resolution.
    """
    calls: list[tuple[str, int]] = []
    loop = asyncio.get_running_loop()
    real_open_connection = asyncio.open_connection

    async def resolve(host, port, **kwargs):
        calls.append((host, port))
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    async def open_local(host, port, **kwargs):
        # Only the proxy's upstream leg (to the pinned address on the CONNECT
        # port). The test client's own leg goes to 127.0.0.1:<proxy port>,
        # which must not be remapped when the pinned address is 127.0.0.1.
        if host == address and port in (443, 8443):
            return await real_open_connection("127.0.0.1", echo_port, **kwargs)
        return await real_open_connection(host, port, **kwargs)

    monkeypatch.setattr(loop, "getaddrinfo", resolve, raising=False)
    monkeypatch.setattr(asyncio, "open_connection", open_local)
    return calls


async def connect_through(proxy_port: int, target: str, payload: bytes = b""):
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(
        f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n"
        f"{proxy_authorization()}\r\n\r\n".encode()
    )
    await writer.drain()
    status = await reader.readuntil(b"\r\n\r\n")
    body = b""
    if payload and status.startswith(b"HTTP/1.1 200"):
        writer.write(payload)
        await writer.drain()
        body = await reader.read(4096)
    elif not status.startswith(b"HTTP/1.1 200"):
        body = await reader.read(4096)
    writer.close()
    return status, body


# --- approve before resolve ---


async def test_a_declined_host_is_never_resolved(monkeypatch):
    echo_port, echo = await start_echo_server()
    calls = pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=False)
    proxy = EgressProxy(ApprovalBroker(gate))
    port = await proxy.start()
    try:
        status, _ = await connect_through(port, "secret-label.example:443")
        assert status.startswith(b"HTTP/1.1 403")
        assert len(gate.seen) == 1
        # The whole point: no DNS query for a host nobody approved, so the
        # labels cannot carry data to a resolver / authoritative server.
        assert calls == []
    finally:
        await proxy.stop()
        echo.close()


async def test_approval_is_asked_before_any_resolution(monkeypatch):
    echo_port, echo = await start_echo_server()
    calls = pin_resolution(monkeypatch, echo_port)
    calls_at_ask: list[int] = []

    class OrderGate(RecordingGate):
        async def request(self, req):
            calls_at_ask.append(len(calls))
            return await super().request(req)

    gate = OrderGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    port = await proxy.start()
    try:
        status, body = await connect_through(port, "upstream.example:443", b"ok")
        assert status.startswith(b"HTTP/1.1 200")
        assert body == b"OK"
        assert calls_at_ask == [0], "operator was asked only after DNS ran"
        assert calls == [("upstream.example", 443)]
        # The prompt cannot show an address that does not exist yet, and says so.
        assert "203.0.113.7" not in gate.seen[0].detail
        assert "not been resolved" in gate.seen[0].detail
    finally:
        await proxy.stop()
        echo.close()


@pytest.mark.parametrize("address", ["10.0.0.5", "127.0.0.1", "100.64.0.1"])
async def test_approved_host_resolving_to_private_space_is_still_refused(
    monkeypatch, address
):
    echo_port, echo = await start_echo_server()
    calls = pin_resolution(monkeypatch, echo_port, address=address)
    gate = RecordingGate(default=True)
    approvals = ApprovalBroker(gate)
    proxy = EgressProxy(approvals)
    port = await proxy.start()
    try:
        status, _ = await connect_through(port, "rebound.example:443")
        assert status.startswith(b"HTTP/1.1 403")
        assert b"no usable public address" in status
        assert len(gate.seen) == 1, "approval happens first, then the check"
        assert calls == [("rebound.example", 443)]
        # The grant minted for the name does not survive the discovery that
        # the name points inside.
        assert approvals.allows("host:rebound.example:443") is False
    finally:
        await proxy.stop()
        echo.close()


async def test_a_standing_grant_resolves_without_asking_again(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate), grant_ttl_seconds=123.0)
    first = await proxy._permitted("upstream.example", 443)
    second = await proxy._permitted("upstream.example", 443)
    assert first.because == "operator approved"
    assert second.because == "standing grant"
    assert len(gate.seen) == 1
    # Tunnel TTL aligns with the grant TTL by default, capped at the
    # grant's remaining life -- so just under 123, never over it.
    assert first.tunnel_ttl_seconds == pytest.approx(123.0, abs=1.0)
    assert second.tunnel_ttl_seconds == pytest.approx(123.0, abs=1.0)
    assert first.tunnel_ttl_seconds <= 123.0
    assert second.tunnel_ttl_seconds <= first.tunnel_ttl_seconds
    assert first.tunnel_max_bytes == egress.DEFAULT_TUNNEL_MAX_BYTES
    echo.close()


async def test_a_preapproved_host_gets_a_byte_cap_and_a_ttl(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"upstream.example"}),
    )
    decision = await proxy._permitted("upstream.example", 443)
    assert decision.because == "pre-approved host"
    # Pre-approved tunnels used to live for the whole session; they now
    # carry the default TTL so a standing grant cannot outlive policy.
    from claude_on_the_fly import egress

    assert decision.tunnel_ttl_seconds == egress.DEFAULT_PREAPPROVED_TTL_SECONDS
    assert decision.tunnel_max_bytes == egress.DEFAULT_TUNNEL_MAX_BYTES
    echo.close()


# --- port restriction ---


@pytest.mark.parametrize("target", ["unknown.example:8443", "unknown.example:22"])
async def test_a_non_443_port_is_refused_without_asking_or_resolving(
    monkeypatch, target
):
    echo_port, echo = await start_echo_server()
    calls = pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    port = await proxy.start()
    try:
        status, _ = await connect_through(port, target)
        assert status.startswith(b"HTTP/1.1 403")
        assert b"port not allowed" in status
        assert gate.seen == []
        assert calls == []
    finally:
        await proxy.stop()
        echo.close()


async def test_a_preapproved_host_does_not_get_arbitrary_ports(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"api.example"}),
    )
    port = await proxy.start()
    try:
        status, _ = await connect_through(port, "api.example:22")
        assert status.startswith(b"HTTP/1.1 403")
        assert b"port not allowed" in status
    finally:
        await proxy.stop()
        echo.close()


async def test_an_explicitly_configured_port_is_tunnelled(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate), allowed_ports=frozenset({443, 8443}))
    port = await proxy.start()
    try:
        status, body = await connect_through(port, "upstream.example:8443", b"alt")
        assert status.startswith(b"HTTP/1.1 200")
        assert body == b"ALT"
        assert gate.seen[0].subject == "upstream.example:8443"
    finally:
        await proxy.stop()
        echo.close()


async def test_private_allow_hosts_keep_their_own_port():
    """The local-service opt-in is exempt: a dev server lives on its own port."""
    echo_port, echo = await start_echo_server()
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"127.0.0.1"}),
        private_allowed_hosts=frozenset({"127.0.0.1"}),
    )
    port = await proxy.start()
    try:
        status, body = await connect_through(port, f"127.0.0.1:{echo_port}", b"dev")
        assert status.startswith(b"HTTP/1.1 200")
        assert body == b"DEV"
    finally:
        await proxy.stop()
        echo.close()


def test_allowed_ports_setting_adds_to_443(operator_settings):
    operator_settings.write_text("egress:\n  allowed_ports: [8443, 22]\n")
    assert egress.default_allowed_ports() == frozenset({443, 8443, 22})


def test_a_bad_allowed_ports_entry_is_dropped_not_fatal(operator_settings, caplog):
    operator_settings.write_text('egress:\n  allowed_ports: [8443, "https", 70000]\n')
    with caplog.at_level("ERROR", logger="claude_on_the_fly.egress"):
        assert egress.default_allowed_ports() == frozenset({443, 8443})
    assert "allowed_ports entry" in caplog.text


def test_constructor_rejects_nonsense_limits():
    broker = ApprovalBroker(RecordingGate())
    with pytest.raises(ValueError, match="allowed_ports"):
        EgressProxy(broker, allowed_ports=frozenset())
    with pytest.raises(ValueError, match="tunnel_ttl_seconds"):
        EgressProxy(broker, tunnel_ttl_seconds=0)
    with pytest.raises(ValueError, match="tunnel_max_bytes"):
        EgressProxy(broker, tunnel_max_bytes=-1)


# --- non-public address space ---


@pytest.mark.parametrize(
    "address",
    [
        "0.0.0.0",
        "0.1.2.3",  # 0.0.0.0/8
        "10.0.0.1",
        "100.64.0.1",  # CGNAT: neither is_private nor is_global
        "100.127.255.255",
        "127.0.0.1",
        "169.254.169.254",
        "172.16.0.1",
        "192.0.0.1",
        "192.0.0.9",  # global anycast, still inside 192.0.0.0/24
        "192.168.1.1",
        "198.18.0.1",  # benchmarking
        "198.19.255.255",
        "224.0.0.1",  # multicast
        "240.0.0.1",  # reserved
        "255.255.255.255",
        "::",
        "::1",
        "64:ff9b::a9fe:a9fe",  # NAT64 embedding 169.254.169.254
        "100::1",  # discard-only
        "2001::1",  # Teredo
        "2001:2::1",  # benchmarking
        "2002:7f00:1::1",  # 6to4 embedding 127.0.0.1
        "fc00::1",  # ULA
        "fd12:3456::1",
        "fe80::1",  # link-local
        "ff02::1",  # multicast (is_global in ipaddress)
        "::ffff:100.64.0.1",  # mapped CGNAT judged as IPv4
        "::ffff:127.0.0.1",
    ],
)
def test_non_public_addresses_are_refused(address):
    assert egress._is_non_public_address(address) is True


@pytest.mark.parametrize(
    "address", ["8.8.8.8", "1.1.1.1", "93.184.216.34", "2606:4700:4700::1111"]
)
def test_public_addresses_pass(address):
    assert egress._is_non_public_address(address) is False


def test_documentation_ranges_are_the_documented_exemption():
    # Not routable to anything; the suite pins resolution to 203.0.113.7.
    assert egress._is_non_public_address("203.0.113.7") is False


@pytest.mark.parametrize(
    ("address", "expected"),
    [
        ("100.64.0.1", True),  # Tailscale/CGNAT peer: the opt-in's purpose
        ("fd00::1", True),
        ("127.0.0.1", True),
        ("169.254.169.254", False),  # metadata: never, even opted in
        ("fe80::1", False),
        ("0.0.0.0", False),
        ("240.0.0.1", False),
        ("8.8.8.8", False),
    ],
)
def test_explicit_private_address_scope(address, expected):
    assert egress._explicit_private_address(address) is expected


async def test_a_cgnat_literal_is_refused_without_asking():
    gate = RecordingGate(default=True)
    proxy = EgressProxy(ApprovalBroker(gate))
    port = await proxy.start()
    try:
        status, _ = await connect_through(port, "100.64.0.1:443")
        assert status.startswith(b"HTTP/1.1 403")
        assert gate.seen == []
    finally:
        await proxy.stop()


# --- tunnel TTL and byte cap ---


async def test_an_approved_tunnel_closes_at_its_ttl(monkeypatch, caplog):
    async def greet_then_silence(reader, writer):
        writer.write(b"hi")
        await writer.drain()
        await asyncio.sleep(3600)

    quiet = await asyncio.start_server(greet_then_silence, "127.0.0.1", 0)
    quiet_port = quiet.sockets[0].getsockname()[1]
    pin_resolution(monkeypatch, quiet_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)), tunnel_ttl_seconds=0.2
    )
    port = await proxy.start()
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT upstream.example:443 HTTP/1.1\r\n"
            + proxy_authorization().encode()
            + b"\r\n\r\n"
        )
        await writer.drain()
        assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200")
        assert await reader.readexactly(2) == b"hi"
        with caplog.at_level("WARNING", logger="claude_on_the_fly.egress"):
            # The tunnel ends on its own at the TTL; the client did not close.
            assert await asyncio.wait_for(reader.read(64), timeout=5) == b""
        assert "closed at TTL" in caplog.text
        writer.close()
    finally:
        await proxy.stop()
        quiet.close()


async def test_an_approved_tunnel_closes_at_its_byte_cap(monkeypatch, caplog):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    # 8 bytes out + 8 back crosses a 10-byte combined cap on the return leg.
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)), tunnel_max_bytes=10
    )
    port = await proxy.start()
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.egress"):
            status, body = await connect_through(
                port, "upstream.example:443", b"abcdefgh"
            )
        assert status.startswith(b"HTTP/1.1 200")
        assert body != b"ABCDEFGH"
        assert "closed at byte cap" in caplog.text
    finally:
        await proxy.stop()
        echo.close()


async def test_a_preapproved_tunnel_also_has_a_byte_cap(monkeypatch, caplog):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=False)),
        allowed_hosts=frozenset({"upstream.example"}),
        tunnel_max_bytes=10,
    )
    port = await proxy.start()
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.egress"):
            status, body = await connect_through(
                port, "upstream.example:443", b"abcdefgh"
            )
        assert status.startswith(b"HTTP/1.1 200")
        assert body != b"ABCDEFGH"
        assert "closed at byte cap" in caplog.text
    finally:
        await proxy.stop()
        echo.close()


async def test_a_tunnel_under_its_limits_is_untouched(monkeypatch):
    echo_port, echo = await start_echo_server()
    pin_resolution(monkeypatch, echo_port)
    proxy = EgressProxy(
        ApprovalBroker(RecordingGate(default=True)),
        tunnel_ttl_seconds=60.0,
        tunnel_max_bytes=1024,
    )
    port = await proxy.start()
    try:
        status, body = await connect_through(port, "upstream.example:443", b"small")
        assert status.startswith(b"HTTP/1.1 200")
        assert body == b"SMALL"
    finally:
        await proxy.stop()
        echo.close()

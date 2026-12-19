"""netns_relay: the connection ceiling on the namespace end, and the argument checks.

The host end's ceiling is covered in test_netns_relay.py. The listener inside the
namespace has its own counter and its own refusal path, and a jailed agent is the
one that can open connections in a loop, so that is the end where the cap matters.
"""

from __future__ import annotations

import asyncio
import socket
import tempfile
from pathlib import Path

import pytest

from claude_on_the_fly import netns_relay


@pytest.fixture
def sockdir():
    """A short path: sun_path caps out around 104 bytes."""
    with tempfile.TemporaryDirectory(dir="/tmp") as name:
        yield Path(name)


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def test_the_host_relay_refuses_a_non_positive_ceiling(sockdir):
    with pytest.raises(ValueError, match="max_connections must be positive"):
        netns_relay.LoopbackRelay(sockdir, max_connections=0)


async def test_the_inside_listener_refuses_a_non_positive_ceiling():
    with pytest.raises(ValueError, match="max_connections must be positive"):
        await netns_relay._serve_inside({19020: "/nowhere"}, max_connections=-1)


async def test_the_inside_listener_refuses_past_its_ceiling_and_recovers(
    sockdir, caplog
):
    """One slot. The first tunnel holds it, so the second is closed with a warning
    that names the open count, and the counter is given back when the first ends."""
    held = asyncio.Event()
    release = asyncio.Event()

    async def upstream(reader, writer):
        held.set()
        await release.wait()
        writer.write(b"done")
        await writer.drain()
        writer.close()

    socket_path = sockdir / "up.sock"
    up_server = await asyncio.start_unix_server(upstream, path=str(socket_path))
    port = _free_port()
    inside = await netns_relay._serve_inside(
        {port: str(socket_path)}, max_connections=1
    )
    try:
        first_reader, first_writer = await asyncio.open_connection("127.0.0.1", port)
        await asyncio.wait_for(held.wait(), 5)

        with caplog.at_level("WARNING", logger="claude_on_the_fly.netns_relay"):
            second_reader, second_writer = await asyncio.open_connection(
                "127.0.0.1", port
            )
            # Refused: the listener closes it without ever reaching the upstream.
            assert await asyncio.wait_for(second_reader.read(16), 5) == b""
            second_writer.close()
        messages = "\n".join(r.getMessage() for r in caplog.records)
        assert "relay refusing connection (1 already open)" in messages

        # The first tunnel was not disturbed by the refusal.
        release.set()
        assert await asyncio.wait_for(first_reader.read(16), 5) == b"done"
        first_writer.close()

        # And its slot comes back: a later connection is served, not refused.
        # Poll, because the counter is released when the splice winds down.
        served = None
        for _ in range(50):
            held.clear()
            third_reader, third_writer = await asyncio.open_connection(
                "127.0.0.1", port
            )
            try:
                await asyncio.wait_for(held.wait(), 0.2)
            except TimeoutError:
                third_writer.close()
                continue
            served = await asyncio.wait_for(third_reader.read(16), 5)
            third_writer.close()
            break
        assert served == b"done"
    finally:
        release.set()
        for server in inside:
            server.close()
        up_server.close()

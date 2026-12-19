"""P1-4 credential-floor contracts: per-turn revocable route tokens,
default Anthropic sub-scope with warn/enforce, upstream validation."""

from __future__ import annotations

import dataclasses

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker, sandbox_routes
from claude_on_the_fly.broker import Broker, Route, scoped_url, validate_upstream


async def _start(app: web.Application) -> tuple[web.AppRunner, int]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    return runner, runner.addresses[0][1]


def _echo_app(record: list[dict]) -> web.Application:
    async def handler(request: web.Request) -> web.Response:
        record.append({"method": request.method, "path": request.path})
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_route("*", "/{tail:.*}", handler)
    return app


@pytest.fixture
def fake_keychain(monkeypatch):
    secrets: dict[str, str] = {}
    monkeypatch.setattr(broker, "read_keychain", lambda service: secrets[service])
    monkeypatch.delenv(broker.SCOPE_MODE_SETTING, raising=False)
    return secrets


async def _broker(fake_keychain, received, routes):
    for route in routes:
        if route.keychain_service:
            fake_keychain[route.keychain_service] = "REAL"
    up_runner, up_port = await _start(_echo_app(received))
    routes = [
        dataclasses.replace(route, upstream=f"http://localhost:{up_port}")
        for route in routes
    ]
    bro = Broker(routes)
    await bro.start()
    return bro, up_runner


def _anthropic() -> Route:
    return broker.DEFAULT_ROUTES[0]


# --- per-turn revocable tokens, every route (not only named profiles) ---


async def test_turn_token_works_in_turn_and_dies_with_it(fake_keychain):
    received: list[dict] = []
    bro, up_runner = await _broker(
        fake_keychain,
        received,
        [
            Route("/anthropic", "https://api.anthropic.com", "x-api-key", "cotf-a"),
            Route("/other", "https://example.com", "x-api-key", "cotf-b"),
        ],
    )
    try:
        daemon_url = bro.route_url("/anthropic")
        with sandbox_routes.use("jail", {"ANTHROPIC_BASE_URL": daemon_url}):
            turn_url = scoped_url(daemon_url)
            assert turn_url is not None and turn_url != daemon_url
            assert bro._token not in turn_url
            # route_url inside a turn mints the same per-turn shape.
            assert bro._token not in bro.route_url("/anthropic")
            async with ClientSession() as client:
                ok = await client.post(turn_url + "/v1/messages", json={})
                assert ok.status == 200
                # Bound to one route: swapping the prefix selects nothing.
                swapped = turn_url.replace("/anthropic", "/other")
                denied = await client.post(swapped + "/v1/messages", json={})
                assert denied.status == 403
        # Turn over: the leaked URL is dead.
        async with ClientSession() as client:
            dead = await client.post(turn_url + "/v1/messages", json={})
            assert dead.status == 403
        assert [r["path"] for r in received] == ["/v1/messages"]
    finally:
        await bro.stop()
        await up_runner.cleanup()


async def test_turn_url_context_manager_and_revoke_api(fake_keychain):
    received: list[dict] = []
    bro, up_runner = await _broker(
        fake_keychain,
        received,
        [Route("/anthropic", "https://api.anthropic.com", "x-api-key", "cotf-a")],
    )
    try:
        async with ClientSession() as client:
            with bro.turn_url("/anthropic") as url:
                assert (await client.post(url + "/v1/messages", json={})).status == 200
            assert (await client.post(url + "/v1/messages", json={})).status == 403
            with bro.turn_url("/anthropic") as url2:
                assert url2 != url
                assert bro.revoke(url2) is True
                assert bro.revoke(url2) is False
                assert (await client.post(url2 + "/v1/messages", json={})).status == 403
    finally:
        await bro.stop()
        await up_runner.cleanup()


# --- default Anthropic sub-scope ---


def test_default_anthropic_route_is_sub_scoped():
    route = _anthropic()
    assert route.operations == frozenset(
        {"POST v1/messages", "POST v1/messages/count_tokens"}
    )
    assert route.allowed_query_keys == frozenset({"beta"})
    # No per-route warn posture: unset scope mode enforces. Warn is an
    # explicit operator opt-in, never a shipped default.
    assert route.scope_mode == ""
    assert broker._scope_mode(route) == "enforce"


async def test_anthropic_scope_enforced_when_operator_flips_it(
    fake_keychain, monkeypatch
):
    monkeypatch.setenv(broker.SCOPE_MODE_SETTING, "enforce")
    received: list[dict] = []
    bro, up_runner = await _broker(fake_keychain, received, [_anthropic()])
    try:
        base = bro.route_url("/anthropic")
        async with ClientSession() as client:
            cases = [
                ("POST", "/v1/messages?beta=true", 200),
                ("POST", "/v1/messages/count_tokens", 200),
                ("GET", "/v1/messages", 403),
                ("POST", "/v1/admin", 403),
                ("POST", "/v1/messages?evil=1", 403),
                ("GET", "/v1/models", 403),
            ]
            for method, tail, want in cases:
                resp = await client.request(method, base + tail, json={})
                assert resp.status == want, (method, tail)
        assert [r["path"] for r in received] == [
            "/v1/messages",
            "/v1/messages/count_tokens",
        ]
    finally:
        await bro.stop()
        await up_runner.cleanup()


async def test_anthropic_scope_warns_only_when_operator_opts_in(
    fake_keychain, caplog, monkeypatch
):
    monkeypatch.setenv(broker.SCOPE_MODE_SETTING, "warn")
    received: list[dict] = []
    bro, up_runner = await _broker(fake_keychain, received, [_anthropic()])
    try:
        base = bro.route_url("/anthropic")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.broker"):
            async with ClientSession() as client:
                resp = await client.get(base + "/v1/models?evil=1")
                assert resp.status == 200
        assert "route scope warn: would deny" in caplog.text
        assert "evil" in caplog.text  # key named, value never logged
    finally:
        await bro.stop()
        await up_runner.cleanup()


async def test_operations_are_pairs_not_a_cross_product(fake_keychain):
    received: list[dict] = []
    route = Route(
        "/scoped",
        "https://example.com",
        "x-api-key",
        "cotf-s",
        methods=frozenset({"GET", "POST"}),
        allowed_tails=frozenset({"a", "b"}),
        operations=frozenset({"POST a", "GET b"}),
    )
    bro, up_runner = await _broker(fake_keychain, received, [route])
    try:
        base = bro.route_url("/scoped")
        async with ClientSession() as client:
            assert (await client.post(base + "/a", json={})).status == 200
            assert (await client.get(base + "/b")).status == 200
            assert (await client.get(base + "/a")).status == 403
            assert (await client.post(base + "/b", json={})).status == 403
    finally:
        await bro.stop()
        await up_runner.cleanup()


async def test_unrecognised_scope_mode_enforces(fake_keychain, monkeypatch):
    monkeypatch.setenv(broker.SCOPE_MODE_SETTING, "banana")
    received: list[dict] = []
    bro, up_runner = await _broker(fake_keychain, received, [_anthropic()])
    try:
        base = bro.route_url("/anthropic")
        async with ClientSession() as client:
            assert (await client.get(base + "/v1/models")).status == 403
    finally:
        await bro.stop()
        await up_runner.cleanup()


# --- upstream validation ---


@pytest.mark.parametrize(
    "upstream",
    [
        "http://api.anthropic.com",
        "ftp://api.anthropic.com",
        "https://user:pass@api.anthropic.com",
        "https://",
    ],
)
def test_non_https_or_dirty_upstream_rejected(upstream):
    with pytest.raises(ValueError):
        Broker([Route("/x", upstream, "x-api-key", "cotf-x")])


def test_http_loopback_upstream_is_the_one_exception():
    Broker([Route("/x", "http://localhost:9999", "x-api-key", "cotf-x")])


@pytest.mark.parametrize(
    "upstream",
    ["https://10.0.0.5", "https://192.168.1.1", "https://169.254.169.254"],
)
def test_private_literal_upstream_rejected(upstream):
    with pytest.raises(ValueError, match="blocked range"):
        Broker([Route("/x", upstream, "x-api-key", "cotf-x")])


def test_upstream_resolving_to_private_is_rejected():
    with pytest.raises(ValueError, match="resolves to"):
        validate_upstream(
            "/x", "https://sneaky.example", resolve=lambda host: ["10.1.2.3"]
        )
    validate_upstream(
        "/x", "https://api.anthropic.com", resolve=lambda host: ["160.79.104.10"]
    )


async def test_guarded_resolver_refuses_private_answers():
    resolver = broker._GuardedResolver()

    class Stub:
        def __init__(self, host):
            self.host = host

        async def resolve(self, host, port=0, family=0):
            return [{"host": self.host}]

        async def close(self):
            pass

    resolver._inner = Stub("169.254.169.254")
    with pytest.raises(OSError, match="blocked"):
        await resolver.resolve("sneaky.example", 443)
    resolver._inner = Stub("127.0.0.1")
    # A loopback name resolving to loopback is its purpose, not a rebind.
    assert await resolver.resolve("localhost", 9999) == [{"host": "127.0.0.1"}]
    await resolver.close()

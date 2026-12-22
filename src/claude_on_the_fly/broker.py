"""Credential-injecting reverse proxy so the agent never holds an API key.

The agent's sandbox can reach exactly one network endpoint: this broker on
loopback. It speaks plain HTTP to the broker; the broker holds the real keys
(read from the macOS keychain), injects them on the broker->upstream leg, and
forwards over HTTPS. A hijacked agent cannot exfiltrate a key it never received,
and any request that doesn't match an allowlisted route is refused, so the agent
can reach nothing else.

Design notes live in docs/agent/broker.md. The threat model and the
reference architectures this follows (Anthropic's session-token MITM proxy,
strands-agents per-URL injection) are summarized there.
"""

from __future__ import annotations

import asyncio
import contextlib
import hmac
import ipaddress
import json
import logging
import os
import secrets
import socket
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol
from urllib.parse import urlsplit

from aiohttp import ClientResponse, ClientSession, ClientTimeout, TCPConnector, web
from aiohttp.abc import AbstractAccessLogger, AbstractResolver
from aiohttp.resolver import DefaultResolver

from claude_on_the_fly import sandbox_ops, sandbox_routes, settings
from claude_on_the_fly.approvals import ApprovalBroker, ApprovalRequest, QuotaTracker

logger = logging.getLogger(__name__)

# Caller-supplied auth headers stripped before forwarding: the broker injects
# its own credential, and an attacker-embedded key (e.g. from a poisoned file)
# must never reach upstream. Matched case-insensitively.
_STRIP_REQUEST_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "x-api-key",
        "anthropic-api-key",
        "openai-api-key",
        "api-key",
        "x-goog-api-key",
    }
)

# RFC 7230 6.1 hop-by-hop headers, plus framing headers the stream layer owns.
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
        "host",
        "content-length",
    }
)

# The request encodings aiohttp unpacks before the body is read here. Forwarding the
# label with an unpacked body makes the upstream refuse it (GitHub answers 400).
_UNPACKED_ENCODINGS = frozenset({"gzip", "deflate", "br", "zstd"})

# Non-public literal ranges live in egress._NON_PUBLIC_NETS and are shared
# via blocked_host below, so the broker and the CONNECT proxy cannot drift
# apart on CGNAT/NAT64/reserved space. Routes are operator-controlled, so
# this is a config-time sanity guard plus a DNS-rebinding check, not an
# agent-exploitable SSRF surface (the agent cannot name an arbitrary upstream).

_CHUNK = 64 * 1024

# Largest request body the broker will relay. aiohttp's own default is 1 MiB,
# which is far below what this proxy actually carries: a long conversation, a
# pasted file, or an image attachment pushes a single /v1/messages POST past it,
# and the agent then gets a 413 from its own credential proxy with no way to tell
# that apart from an upstream rejection. Sized to Anthropic's documented 32 MB
# request limit with headroom, and kept explicit rather than unlimited because
# `_handle` buffers the body in memory before forwarding.
_MAX_BODY_BYTES = 64 * 1024 * 1024
_SESSION_PREFIX = "/_session/"

# Per-turn broker budgets (D02/B4). A per-turn token is a capability with
# a lifetime; these bound what one turn can spend through it even when
# every request is individually in scope: request count, aggregate
# request+response bytes, and concurrent in-flight requests. Generous
# against measured turns (hundreds of model calls, tens of MiB) and
# finite against a hijacked loop. The daemon-internal token is not
# budgeted: it never reaches a turn, and budgeting it would make the
# daemon's own lifetime the limit.
DEFAULT_MAX_REQUESTS_PER_TURN = 1000
DEFAULT_MAX_BYTES_PER_TURN = 512 * 1024 * 1024
DEFAULT_MAX_CONCURRENT_PER_TURN = 8
# One response, however the turn budget stands. A streamed model answer
# is orders of magnitude below this; the cap stops a route being used
# as an unbounded download channel into the sandbox.
DEFAULT_MAX_RESPONSE_BYTES = 256 * 1024 * 1024
# Upstream connection pool bounds, set explicitly rather than inherited
# from aiohttp defaults (100 total, unlimited per host).
DEFAULT_CONNECTOR_LIMIT = 32
DEFAULT_CONNECTOR_LIMIT_PER_HOST = 16
# Output-token ceiling read from the request body. Above every current
# model's output limit (the 128k class), so no legitimate call is
# refused; a body asking for more is refused, not clamped -- silently
# rewriting max_tokens would change the call's semantics and billing
# shape without the caller knowing. A body that does not parse as JSON
# is NOT refused here: the broker is not the upstream's validator, and
# non-JSON routes exist; upstream rejects what it cannot read.
MAX_OUTPUT_TOKENS = 262144
_MAX_MODEL_CHARS = 128
_TOKEN_FIELDS = ("max_tokens", "max_completion_tokens", "max_output_tokens")


def _body_refusal(body: bytes) -> str | None:
    """Why this JSON body is refused before forwarding, or None.

    Only the fields that price the call are read: `model` must be a
    short string when present, an output-token field must be a
    positive integer at or under MAX_OUTPUT_TOKENS, and `n` (parallel
    completions) is capped. Anything unparseable passes through --
    see MAX_OUTPUT_TOKENS for why parse failure is not a refusal.
    """
    if not body or body.lstrip()[:1] != b"{":
        return None
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError, OverflowError):
        # A body nested thousands deep is not a model call; refusing it
        # beats crashing the handler on the decoder's stack.
        return "request body is not parseable JSON"
    if not isinstance(parsed, dict):
        return None
    model = parsed.get("model")
    if model is not None and (
        not isinstance(model, str) or len(model) > _MAX_MODEL_CHARS
    ):
        return "model must be a short string"
    for field in _TOKEN_FIELDS:
        value = parsed.get(field)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            return f"{field} must be a positive integer"
        if value > MAX_OUTPUT_TOKENS:
            return f"{field}={value} exceeds the broker ceiling {MAX_OUTPUT_TOKENS}"
    n = parsed.get("n")
    if n is not None and (
        isinstance(n, bool) or not isinstance(n, int) or not 1 <= n <= 16
    ):
        return "n must be an integer between 1 and 16"
    return None


@contextlib.asynccontextmanager
async def _acquire_with_timeout(semaphore: asyncio.Semaphore, timeout: float):
    """Acquire `semaphore` or raise TimeoutError; release on exit.

    A plain `async with semaphore` queues without bound: a turn that
    fires a thousand concurrent calls pins a thousand handler tasks
    waiting. Timing out turns the excess into a 429 the caller sees.
    """
    await asyncio.wait_for(semaphore.acquire(), timeout=timeout)
    try:
        yield
    finally:
        semaphore.release()


class _TurnBudget:
    """What one per-turn token has spent: requests, bytes, concurrency."""

    def __init__(self, max_concurrent: int) -> None:
        self.requests = 0
        self.bytes = 0
        self.semaphore = asyncio.Semaphore(max_concurrent)

    def charge_request(
        self, body_bytes: int, *, max_requests: int, max_bytes: int
    ) -> bool:
        if self.requests + 1 > max_requests or self.bytes + body_bytes > max_bytes:
            return False
        self.requests += 1
        self.bytes += body_bytes
        return True

    def charge_response(self, count: int, *, max_bytes: int) -> bool:
        self.bytes += count
        return self.bytes <= max_bytes


def _redacted(path: str) -> str:
    """The path with its session token cut out, valid or not."""
    if not path.startswith(_SESSION_PREFIX):
        return path
    _, separator, route_tail = path[len(_SESSION_PREFIX) :].partition("/")
    return f"{_SESSION_PREFIX}<redacted>{separator}{route_tail}"


class _RedactingAccessLogger(AbstractAccessLogger):
    """aiohttp's access log line, minus the token.

    The token is the loopback capability every brokered call carries in its
    path, so the default line would write it to the daemon log on each request.
    """

    def log(
        self, request: web.BaseRequest, response: web.StreamResponse, time: float
    ) -> None:
        self.logger.info(
            '%s "%s %s" %d %.3fs',
            request.remote,
            request.method,
            _redacted(request.path_qs),
            response.status,
            time,
        )


class HeaderSource(Protocol):
    """A credential read per request instead of once from the keychain.

    For a credential another process can rotate while the broker runs, such as
    codex's ChatGPT login (`codex_auth.ChatGPTLogin`).
    """

    async def headers(self) -> dict[str, str]:
        """The headers to inject on this request."""
        ...

    async def recover(self, sent: Mapping[str, str]) -> bool:
        """After an upstream 401: True when a retry would carry new headers."""
        ...


@dataclass(frozen=True)
class Route:
    """One allowlisted upstream the agent may reach, keyed by path prefix.

    The agent calls ``http://127.0.0.1:<port><prefix>/...``; the broker forwards
    to ``<upstream>/...`` with ``header: <value_prefix><keychain value>`` added.
    Example (Anthropic): prefix="/anthropic", upstream="https://api.anthropic.com",
    header="x-api-key", keychain_service="cotf-anthropic". OpenAI-style uses
    header="authorization", value_prefix="Bearer ".
    """

    prefix: str
    upstream: str
    header: str
    keychain_service: str
    value_prefix: str = ""
    # Env var the agent's SDK reads to find this provider, e.g.
    # "ANTHROPIC_BASE_URL". Published by the broker pointing at itself.
    base_url_env_var: str = ""
    # Optional sub-scoping. Both empty = today's behavior (any method, any
    # path under the prefix). Set to narrow a delegated credential: methods is
    # the allowed HTTP verbs; allowed_tails is the exact path tails (path minus
    # prefix, e.g. "v1/messages") the route may reach. Exact strings, not
    # patterns, so a typo can never silently reopen the prefix.
    methods: frozenset[str] = frozenset()
    allowed_tails: frozenset[str] = frozenset()
    # Exact "METHOD tail" pairs (the named-profile credentials shape). When
    # set this supersedes the methods x allowed_tails cross product, which
    # would otherwise grant combinations nobody measured (GET on a POST-only
    # tail). Empty = fall back to methods/allowed_tails.
    operations: frozenset[str] = frozenset()
    # Query keys the route may carry. None = unrestricted (legacy routes);
    # an empty set means no query string at all. Keys only: values are the
    # caller's business and may hold secrets, so they never enter a log line
    # or an approval card.
    allowed_query_keys: frozenset[str] | None = None
    # Per-route scope posture when the operator set nothing globally:
    # "" = enforce (the shipped posture for every default route),
    # "warn" = log scope misses and let them through. Warn is a
    # migration opt-in an operator selects explicitly
    # (broker.scope_enforce: warn), never a default a route ships with.
    scope_mode: str = ""
    # Set to read the credential per request instead of from the keychain;
    # `header`, `value_prefix` and `keychain_service` are then unused.
    source: HeaderSource | None = None
    # Account routes need separate capabilities. A turn must not select another
    # account by changing the path in its published URL.
    isolated: bool = False
    # Set when exact tails cannot name the allowed calls: (method, tail, query)
    # -> allowed. A refusal is final. Nobody is asked and warn mode does not apply.
    permits: Callable[[str, str, Sequence[tuple[str, str]]], bool] | None = None
    # Response bytes for one call and for one turn. None = the broker's own limits.
    max_response_bytes: int | None = None

    @property
    def label(self) -> str:
        """Where the credential comes from, for logs. Never the value."""
        return self.keychain_service or f"{self.prefix} source"


def has_keychain() -> bool:
    """Whether this host has a macOS login keychain to consult.

    `security` ships with macOS and nowhere else, so on Linux `subprocess`
    raises FileNotFoundError naming a binary the operator has never heard of.
    That took the whole daemon down at startup for any Linux deployment that
    turned the sandbox on, because `routes_from_keychain` runs before anything
    is serving.

    The guard lives here rather than at each call site. It was already written
    once, inline, in `sandbox._claude_oauth_from_keychain`, and the identical
    crash survived one function call away in the broker's own startup path.
    A second copy is how that happens again.

    There is no keychain on Linux, so "no item" is the honest answer rather
    than an error: the operator provisions credentials another way, and the
    broker starts with whatever routes it has.
    """
    return sys.platform == "darwin"


def read_keychain(service: str) -> str:
    """Read a generic-password value from the macOS keychain. Never logged.

    Raises KeyError if the item is absent so misconfiguration fails loudly at
    broker start rather than on the first agent request.
    """
    if not has_keychain():
        raise KeyError(f"no keychain on this platform: service={service!r}")
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", service, "-w"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        raise KeyError(f"keychain item not found: service={service!r}")
    return proc.stdout.rstrip("\n")


def keychain_exists(service: str) -> bool:
    """True if a generic-password item exists, without reading its value."""
    if not has_keychain():
        return False
    proc = subprocess.run(
        ["security", "find-generic-password", "-s", service],
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0


def blocked_host(host: str) -> bool:
    """True if host is a literal IP in non-public space. Hostnames pass.

    Public because egress.py applies the same judgement to CONNECT targets.
    The judgement itself is egress's `_is_non_public_address`, shared rather
    than mirrored: this module's own CIDR list covered loopback/RFC1918/
    link-local but not CGNAT (100.64/10, Tailscale), NAT64/Teredo/6to4
    embeddings of private IPv4, benchmarking or reserved space, so a route
    upstream -- or a DNS answer -- in those ranges received the injected
    credential while the CONNECT proxy refused the same address. One list,
    one answer. Imported lazily: egress imports this module's
    `blocked_host` at resolve time, and a top-level cycle helps nobody.
    """
    from claude_on_the_fly.egress import _is_non_public_address, ip_literal

    literal = ip_literal(host)
    return literal is not None and _is_non_public_address(literal)


def _loopback_host(host: str) -> bool:
    """True for a name or literal that can only mean this machine.

    Exact `localhost` only. A `*.localhost` subdomain is not exempt from
    the resolution check: resolvers disagree about it (some wildcard it to
    loopback, some answer from DNS), so exempting it let a name the
    operator never vetted as local receive the credential at whatever
    address it resolved to.
    """
    lowered = host.rstrip(".").lower()
    if lowered == "localhost":
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    addr = getattr(addr, "ipv4_mapped", None) or addr
    return addr.is_loopback


def _resolved_blocked(host: str, addresses: Iterable[str]) -> str | None:
    """First resolved address inside a blocked range, or None.

    Same judgement shape as the egress proxy's resolve-then-pin check
    (egress._resolve_public), kept as a small local helper so the broker does
    not import the proxy: a public name answering with a private, loopback or
    metadata address is refused even though the literal hostname passed
    `blocked_host`. The exact name `localhost` is exempt because resolving
    to loopback is its whole point (an operator-run local upstream);
    `*.localhost` subdomains are not (see `_loopback_host`), and literal
    loopback upstreams stay blocked at construction by `blocked_host`.
    """
    if _loopback_host(host):
        return None
    for address in addresses:
        if blocked_host(address):
            return address
    return None


def validate_upstream(prefix: str, upstream: str, *, resolve=None) -> None:
    """Refuse an upstream the broker must never inject a credential into.

    Scheme must be https: the injected key travels on this leg, so plain
    http to a remote host would put it on the wire in cleartext. The one
    exception is http to a loopback name, where the leg never leaves the
    machine (operator-run local providers, and the test upstreams). Userinfo
    is refused because it makes the real host easy to misread in a route
    table. `resolve`, when given, maps a hostname to its addresses so the
    resolved-private check can run at construction; production instead
    checks at connect time via `_GuardedResolver`, which also covers DNS
    answers that change after startup (rebinding).
    """
    parsed = urlsplit(upstream)
    host = parsed.hostname or ""
    if blocked_host(host):
        raise ValueError(
            f"route {prefix!r} upstream host {host!r} is in a blocked range"
        )
    if not host or parsed.username or parsed.password:
        raise ValueError(f"route {prefix!r} upstream {upstream!r} has no clean host")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and _loopback_host(host)
    ):
        raise ValueError(
            f"route {prefix!r} upstream must use https (got {parsed.scheme!r}); "
            "the broker injects a credential on that leg"
        )
    if resolve is not None:
        bad = _resolved_blocked(host, resolve(host))
        if bad is not None:
            raise ValueError(
                f"route {prefix!r} upstream host {host!r} resolves to "
                f"{bad!r}, which is in a blocked range"
            )


class _GuardedResolver(AbstractResolver):
    """Default DNS, refusing answers inside a blocked range.

    Construction-time checks see only the literal hostname; a name that
    resolves (or rebinds) to a private/metadata address would otherwise
    receive the injected credential. Checking the resolver's answer pins
    the judgement to the addresses aiohttp is about to connect to.
    """

    def __init__(self) -> None:
        self._inner = DefaultResolver()

    async def resolve(self, host: str, port: int = 0, family=socket.AF_INET):
        entries = await self._inner.resolve(host, port, family)  # ty: ignore[invalid-argument-type]
        bad = _resolved_blocked(host, [entry["host"] for entry in entries])
        if bad is not None:
            raise OSError(
                f"broker upstream {host!r} resolves to blocked address {bad!r}"
            )
        return entries

    async def close(self) -> None:
        await self._inner.close()


SCOPE_MODE_SETTING = "COTF_BROKER_ROUTE_SCOPE"


def _scope_mode(route: Route) -> str:
    """warn|enforce for one route's sub-scope.

    An explicit operator setting wins for every route -- `warn` is an
    opt-in the operator writes down, never a shipped default; otherwise
    the route's own posture; otherwise enforce, so every scoped route
    (Anthropic included) is a hard boundary out of the box. An unrecognised
    value enforces: a typo must not silently widen a credential.
    """
    raw = settings.get(SCOPE_MODE_SETTING) or os.environ.get(SCOPE_MODE_SETTING, "")
    mode = raw.strip().lower()
    if mode in ("warn", "enforce"):
        return mode
    if mode:
        logger.error(
            "broker: %s=%r is not warn|enforce; enforcing route scope",
            SCOPE_MODE_SETTING,
            raw,
        )
        return "enforce"
    return route.scope_mode if route.scope_mode in ("warn", "enforce") else "enforce"


def _scope_subject(
    route: Route, method: str, tail: str, query_keys: Iterable[str]
) -> str:
    """Grant identity for one route-scope widening: the whole combination.

    Method, tail, and the *complete* query-key set, together. The old
    per-dimension subjects let approval compose across calls: approve
    `GET` on one tail and the method grant covered GET on every tail;
    approve a path for one method and it covered every method; approve a
    bad query key on one tail and it travelled. A grant here covers
    exactly this tuple and nothing it can be combined with.
    """
    keys = ",".join(sorted(set(query_keys)))
    return f"{route.prefix} {method} {tail} ?{keys}"


def _scope_misses(
    route: Route, method: str, tail: str, query_keys: Iterable[str]
) -> list[tuple[str, str, str]]:
    """(dimension, subject, detail) for each way a call leaves the scope.

    Every miss carries the same combined subject (`_scope_subject`), so
    `_scope_denial` asks once for the tuple, not once per dimension with
    three separately reusable grants.
    """
    query_keys = list(query_keys)
    subject = _scope_subject(route, method, tail, query_keys)
    reuse = (
        " Approving grants exactly this combination -- this method, this "
        "path, and this set of query keys -- reusable until the grant "
        "expires. It does not cover any other method, path, or query-key "
        "set. The request body and the query *values* are not shown and "
        "are not bound by the grant: a later call with the same method, "
        "path, and query keys but a different body or different query "
        "values will reuse it without asking again."
    )
    misses: list[tuple[str, str, str]] = []
    if route.operations:
        if f"{method} {tail}" not in route.operations:
            misses.append(
                (
                    "operation",
                    subject,
                    f"The sandboxed agent tried {method} {tail!r} on broker "
                    f"route {route.prefix}, which is scoped to "
                    f"{sorted(route.operations)}. Approving lets it make that "
                    "call with the route's injected credential." + reuse,
                )
            )
    else:
        if route.methods and method not in route.methods:
            misses.append(
                (
                    "method",
                    subject,
                    f"The sandboxed agent tried {method} {tail!r} on broker "
                    f"route {route.prefix}, which is scoped to methods "
                    f"{sorted(route.methods)}. Approving lets it use {method} "
                    "on this path with the route's injected credential." + reuse,
                )
            )
        if route.allowed_tails and tail not in route.allowed_tails:
            misses.append(
                (
                    "path",
                    subject,
                    f"The sandboxed agent tried {method} {tail!r} on broker "
                    f"route {route.prefix}, which is scoped to "
                    f"{sorted(route.allowed_tails)}. Approving lets it call "
                    "that path with this method and the route's injected "
                    "credential." + reuse,
                )
            )
    if route.allowed_query_keys is not None:
        bad = sorted(set(query_keys) - route.allowed_query_keys)
        if bad:
            misses.append(
                (
                    "query",
                    subject,
                    f"The sandboxed agent sent {method} {tail!r} with query "
                    f"key(s) {bad} on broker route {route.prefix}, which "
                    f"allows only {sorted(route.allowed_query_keys)}. "
                    "Approving lets it send those keys on this method and "
                    "path with the route's injected credential." + reuse,
                )
            )
    return misses


def _forward_request_headers(
    headers, injected: Iterable[str] = (), expected: Iterable[str] = ()
) -> dict[str, str]:
    """Copy request headers minus hop-by-hop and any caller-supplied auth.

    A header the broker injects is dropped too, whatever its case. Headers go
    upstream as a plain dict, so a caller's `chatgpt-account-id` beside the
    broker's `ChatGPT-Account-Id` would otherwise travel as two headers.

    `expected` names auth headers the caller sends legitimately, logged at DEBUG
    when stripped instead of WARNING.
    """
    replaced = {name.lower() for name in injected}
    kept = {
        key: value
        for key, value in headers.items()
        if key.lower() not in _HOP_BY_HOP
        and key.lower() not in _STRIP_REQUEST_HEADERS
        and key.lower() not in replaced
        and not (
            key.lower() == "content-encoding"
            and value.strip().lower() in _UNPACKED_ENCODINGS
        )
    }
    # Names only, never values. A stripped auth header means the agent sent a
    # credential of its own, which is either a misconfigured SDK or a key an
    # injected payload planted, and both are worth seeing. Logged at WARNING for
    # that reason rather than folded into the debug stream.
    stripped = [key for key in headers if key.lower() in _STRIP_REQUEST_HEADERS]
    quiet = {name.lower() for name in expected}
    loud = [key for key in stripped if key.lower() not in quiet]
    if loud:
        logger.warning(
            "broker: stripped caller-supplied auth header(s) %s before forwarding",
            loud,
        )
    if len(loud) < len(stripped):
        logger.debug(
            "broker: replaced the caller's own %s",
            [key for key in stripped if key.lower() in quiet],
        )
    return kept


def _forward_response_headers(headers) -> dict[str, str]:
    """Copy upstream response headers minus framing/hop-by-hop ones."""
    return {
        key: value for key, value in headers.items() if key.lower() not in _HOP_BY_HOP
    }


_listeners: dict[int, Broker] = {}
# brokerd-hosted brokers (privsep): port -> brokerd.RemoteBroker. The
# frontend holds only placeholder templates for these; scoped_url
# mints the real per-turn token over the brokerd socket.
# RemoteBroker handles (brokerd.py); typed loosely to avoid a cycle.
_remote_listeners: dict[int, Any] = {}


def scoped_url(url: str) -> str | None:
    """Replace a daemon capability with a revocable, single-route turn token.

    Every route, not only named-profile ones: a turn receives a token bound
    to one route prefix and revoked when the turn's ExitStack closes, so a
    leaked URL dies with the turn instead of living as long as the daemon.
    A named profile additionally requires the route in its credentials, and
    an ungranted route yields None (omit it from the turn's environment).
    Outside a turn this returns None, never the daemon-internal URL: a
    caller that forgot the turn boundary gets no capability at all rather
    than the daemon-wide token, which is the fail-closed direction for a
    function whose whole job is narrowing what a turn receives. The
    daemon-internal template stays available to the daemon itself via
    `Broker.base_url_env` / `Broker.route_url`, which never publish it
    into an agent environment directly.
    """
    turn = sandbox_routes.turn()
    if not turn:
        return None
    if url in turn.scoped_urls:
        return turn.scoped_urls[url]
    parsed = urlsplit(url)
    remote = _remote_listeners.get(parsed.port or 0)
    if remote is not None:
        # Placeholder template for a brokerd-hosted route: mint the
        # per-turn token in brokerd and revoke it when the turn ends.
        from claude_on_the_fly.brokerd import PLACEHOLDER_TOKEN

        if not parsed.path.startswith(f"{_SESSION_PREFIX}{PLACEHOLDER_TOKEN}/"):
            return None
        route_path = parsed.path[len(_SESSION_PREFIX) + len(PLACEHOLDER_TOKEN) :]
        route = remote._match(route_path)  # type: ignore[attr-defined]
        if route is None:
            return None
        if turn.profile and not turn.profile.credentials(route.prefix):
            return None
        try:
            value = remote.mint(route.prefix)  # type: ignore[attr-defined]
        except Exception:
            logger.exception("broker: brokerd mint failed for %s", route.prefix)
            return None
        turn.stack.callback(remote.revoke, value)  # type: ignore[attr-defined]
        turn.scoped_urls[url] = value
        return value
    listener = _listeners.get(parsed.port or 0)
    if listener is None:
        return None
    route_path = listener._authorized_path(parsed.path)
    route = listener._match(route_path) if route_path else None
    if route is None:
        return None
    if turn.profile and not turn.profile.credentials(route.prefix):
        return None
    value = listener._mint(route.prefix, turn)
    turn.scoped_urls[url] = value
    return value


class Broker:
    """Loopback reverse proxy that injects keychain-backed credentials.

    Lifecycle: ``start()`` binds a loopback TCP port (0 = OS-assigned), loads
    every route's credential into memory once, and returns the bound port.
    ``stop()`` tears the listener down and clears creds from memory. Revocation
    of the whole capability is just ``stop()``.
    """

    def __init__(
        self,
        routes: list[Route],
        approvals: ApprovalBroker | None = None,
        *,
        max_requests_per_turn: int = DEFAULT_MAX_REQUESTS_PER_TURN,
        max_bytes_per_turn: int = DEFAULT_MAX_BYTES_PER_TURN,
        max_concurrent_per_turn: int = DEFAULT_MAX_CONCURRENT_PER_TURN,
        max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES,
        connector_limit: int = DEFAULT_CONNECTOR_LIMIT,
        connector_limit_per_host: int = DEFAULT_CONNECTOR_LIMIT_PER_HOST,
    ) -> None:
        for name, value in (
            ("max_requests_per_turn", max_requests_per_turn),
            ("max_bytes_per_turn", max_bytes_per_turn),
            ("max_concurrent_per_turn", max_concurrent_per_turn),
            ("max_response_bytes", max_response_bytes),
            ("connector_limit", connector_limit),
            ("connector_limit_per_host", connector_limit_per_host),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        self._max_requests_per_turn = max_requests_per_turn
        self._max_bytes_per_turn = max_bytes_per_turn
        self._max_concurrent_per_turn = max_concurrent_per_turn
        self._max_response_bytes = max_response_bytes
        self._connector_limit = connector_limit
        self._connector_limit_per_host = connector_limit_per_host
        self._budgets: dict[str, _TurnBudget] = {}
        self._quota = QuotaTracker()
        if not routes:
            raise ValueError("Broker needs at least one route")
        for route in routes:
            validate_upstream(route.prefix, route.upstream)
        # Longest prefix first so /anthropic/v1 wins over /anthropic.
        self._routes = sorted(routes, key=lambda r: len(r.prefix), reverse=True)
        self._creds: dict[str, str] = {}
        self._session: ClientSession | None = None
        self._runner: web.AppRunner | None = None
        self._port: int | None = None
        # When present, a method/path scope miss becomes an operator question
        # instead of a flat 403. None keeps the original deny-only behavior.
        self._approvals = approvals
        # The route is on loopback, but loopback is not authentication. A
        # random path capability keeps an unrelated local process that merely
        # discovers the port from invoking a credentialed upstream request.
        # This daemon-wide token (and the per-account ones) is daemon-internal
        # only: anything handed to a turn is re-minted per turn by
        # `scoped_url`/`turn_url` and revoked when the turn ends.
        self._restricted: dict[str, tuple[str, sandbox_routes.Turn | None]] = {}
        self._token = secrets.token_urlsafe(32)
        self._route_tokens = {
            route.prefix: secrets.token_urlsafe(32)
            for route in routes
            if route.isolated
        }

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("broker not started")
        return self._port

    def base_url_env(self) -> dict[str, str]:
        """Env overrides pointing each provider SDK at this broker.

        This is the daemon-internal template, minted once at startup and
        reused as the source every turn scopes from: publishing it into an
        agent environment as-is would hand the turn the daemon-wide token.
        The per-turn form comes from `scoped_url` at the moment a turn's
        environment is built (sandbox_routes.urls), or `route_url` /
        `turn_url` inside the turn. The unscoped loopback root is never a
        usable route.
        """
        return {
            route.base_url_env_var: self._daemon_route_url(route.prefix)
            for route in self._routes
            if route.base_url_env_var
        }

    def _daemon_route_url(self, prefix: str) -> str:
        token = self._route_tokens.get(prefix, self._token)
        return f"http://127.0.0.1:{self.port}{_SESSION_PREFIX}{token}{prefix}"

    def route_url(self, prefix: str) -> str:
        """Return the capability URL for one configured route.

        Inside a turn this is a per-turn revocable token bound to the route.
        Outside one it is the daemon-internal template, for daemon-internal
        bookkeeping only (the account-URL registry scopes it per turn via
        `scoped_url` before any agent sees it); `scoped_url` itself refuses
        outside a turn, so this template cannot leak through that door.
        """
        if not any(route.prefix == prefix for route in self._routes):
            raise ValueError(f"unknown broker route: {prefix}")
        template = self._daemon_route_url(prefix)
        if sandbox_routes.turn() is None:
            return template
        url = scoped_url(template)
        if url is None:
            raise PermissionError(f"broker route {prefix} is not granted to this turn")
        return url

    def _mint(self, prefix: str, turn: sandbox_routes.Turn | None = None) -> str:
        """A fresh single-route token, revoked with `turn` when given."""
        token = secrets.token_urlsafe(32)
        self._restricted[token] = (prefix, turn)
        if len(self._budgets) > 4096:
            # Budgets for tokens nobody revoked (a crashed frontend):
            # drop the ones whose token is no longer live.
            self._budgets = {
                t: b for t, b in self._budgets.items() if t in self._restricted
            }
        if turn is not None:
            turn.stack.callback(self._forget_token, token)
        return f"http://127.0.0.1:{self.port}{_SESSION_PREFIX}{token}{prefix}"

    def revoke(self, url_or_token: str) -> bool:
        """Revoke a per-turn token (or its URL) now. True if it was live."""
        token = url_or_token
        if _SESSION_PREFIX in url_or_token:
            token = (
                urlsplit(url_or_token).path[len(_SESSION_PREFIX) :].partition("/")[0]
            )
        live = self._restricted.pop(token, None) is not None
        self._budgets.pop(token, None)
        return live

    def _forget_token(self, token: str) -> None:
        self._restricted.pop(token, None)
        self._budgets.pop(token, None)

    @contextlib.contextmanager
    def turn_url(self, prefix: str) -> Iterator[str]:
        """Yield a per-turn URL for `prefix`; the token dies on exit.

        The explicit form of `scoped_url` for callers that own the turn
        boundary themselves instead of running inside `sandbox_routes.use`.
        """
        if not any(route.prefix == prefix for route in self._routes):
            raise ValueError(f"unknown broker route: {prefix}")
        url = self._mint(prefix, sandbox_routes.turn())
        try:
            yield url
        finally:
            self.revoke(url)

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        for route in self._routes:
            if route.source is None:
                self._creds[route.keychain_service] = read_keychain(
                    route.keychain_service
                )
        # auto_decompress=False keeps this byte-transparent. aiohttp decompresses
        # by default, which combined with forwarding the upstream's
        # `Content-Encoding: gzip` handed every client a decompressed body still
        # labelled compressed; they all failed with a zlib error. Passing the
        # bytes through untouched keeps the header truthful and skips a
        # decompress/recompress round trip a proxy has no reason to do.
        self._session = ClientSession(
            timeout=ClientTimeout(total=None),
            auto_decompress=False,
            connector=TCPConnector(
                resolver=_GuardedResolver(),
                limit=self._connector_limit,
                limit_per_host=self._connector_limit_per_host,
            ),
        )
        app = web.Application(client_max_size=_MAX_BODY_BYTES)
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log_class=_RedactingAccessLogger)
        await self._runner.setup()
        site = web.TCPSite(self._runner, host, port)
        await site.start()
        self._port = self._runner.addresses[0][1]
        _listeners[self.port] = self
        logger.info(
            "broker: listening on %s:%d with %d route(s)",
            host,
            self._port,
            len(self._routes),
        )
        return self._port

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._creds.clear()
        self._restricted.clear()
        self._budgets.clear()
        _listeners.pop(self._port or 0, None)
        self._port = None

    def _match(self, path: str) -> Route | None:
        for route in self._routes:
            if path == route.prefix or path.startswith(route.prefix + "/"):
                return route
        return None

    def add_route(self, route: Route) -> None:
        """Insert a route into the live table and load its credential.

        Lets an operator widen the broker without a restart. Ordering is
        re-established on insert because _match relies on longest-prefix-first.
        """
        validate_upstream(route.prefix, route.upstream)
        if route.source is None:
            self._creds[route.keychain_service] = read_keychain(route.keychain_service)
        if route.isolated:
            self._route_tokens[route.prefix] = secrets.token_urlsafe(32)
        self._routes = sorted(
            [*self._routes, route], key=lambda r: len(r.prefix), reverse=True
        )
        logger.warning("broker: route %s added at runtime", route.prefix)

    async def _scope_denial(
        self,
        route: Route,
        method: str,
        tail: str,
        query_keys: Iterable[str] = (),
        still_authorized: Callable[[], bool] | None = None,
    ) -> web.StreamResponse | None:
        """None if the call is within the route's scope, else a 403 to return.

        Scope only ever narrows: an unscoped dimension means "no
        restriction", so an unscoped route behaves exactly as it did before
        scoping existed. In warn mode a miss is logged (this log is the
        measured list a later enforce flip is based on) and let through
        without asking; in enforce mode a miss becomes an operator question
        when an approval broker is wired in, and a 403 when it is declined
        or no gate exists.
        """
        misses = _scope_misses(route, method, tail, query_keys)
        if not misses:
            return None
        if _scope_mode(route) == "warn":
            for dimension, subject, _detail in misses:
                logger.warning(
                    "broker: route scope warn: would deny %s (%s) on %s; "
                    "set %s=enforce to enforce",
                    subject,
                    dimension,
                    route.prefix,
                    SCOPE_MODE_SETTING,
                )
            return None
        for dimension, subject, detail in misses:
            granted = await self._ask_scope(route, subject=subject, detail=detail)
            # The ask awaited the operator; the turn token may have
            # been revoked meanwhile. An approval granted to a dead
            # turn authorises nothing.
            if still_authorized is not None and not still_authorized():
                return web.Response(
                    status=403,
                    text="[sandbox] broker authentication required",
                )
            if not granted:
                return web.Response(status=403, text=self._scope_body(dimension))
        return None

    async def _ask_scope(self, route: Route, *, subject: str, detail: str) -> bool:
        """Ask the operator to widen one route's scope. False without a gate."""
        if self._approvals is None:
            logger.warning("broker: deny %s (no approval channel)", subject)
            return False
        return await self._approvals.check(
            ApprovalRequest(kind="route-scope", subject=subject, detail=detail)
        )

    @staticmethod
    def _scope_body(dimension: str) -> str:
        """403 body for a declined scope widening.

        Deliberately does not say "retrying will not help": with an approval
        channel attached a retry after the operator grants it *does* succeed,
        and telling the agent otherwise would suppress the one useful action.
        """
        return (
            f"[sandbox] egress policy: this route does not permit this {dimension}. "
            "An operator was asked and did not approve it. Do not loop on this. "
            "Tell the user exactly what you need and why, then continue with "
            "whatever you can still do; if they approve, a later retry succeeds."
        )

    def _authorized_path(self, path: str) -> str | None:
        """Strip the bearer path capability, or return None when absent/bad."""
        if not path.startswith(_SESSION_PREFIX):
            return None
        rest = path[len(_SESSION_PREFIX) :]
        token, separator, route_tail = rest.partition("/")
        if not separator or not token:
            return None
        route_path = "/" + route_tail
        route = self._match(route_path)
        if token in self._restricted:
            prefix, _ = self._restricted[token]
            return route_path if route and route.prefix == prefix else None
        required = self._token
        if route is not None and route.isolated:
            required = self._route_tokens[route.prefix]
        if not hmac.compare_digest(
            token.encode("utf-8", "backslashreplace"),
            required.encode("utf-8", "backslashreplace"),
        ):
            return None
        return route_path

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        route_path = self._authorized_path(request.path)
        if route_path is None:
            logger.warning("broker: deny unauthenticated loopback request")
            return web.Response(
                status=403, text="[sandbox] broker authentication required"
            )
        route = self._match(route_path)
        if route is None:
            logger.warning(
                "broker: deny %s %s (no matching route)", request.method, route_path
            )
            return web.Response(
                status=403,
                text=(
                    "[sandbox] egress policy: no allowlisted broker route for this "
                    "path. The broker only serves providers it holds a credential "
                    "for, and it cannot infer a host from an unmapped prefix, so "
                    "retrying this path will not help. For an ordinary HTTPS host, "
                    "use a normal https:// request instead: those go through the "
                    "egress proxy, which can ask the operator to approve the host "
                    "on the spot. If you genuinely need a new credentialed "
                    "provider, tell the user the operator must add a broker route."
                ),
            )

        tail = route_path[len(route.prefix) :].lstrip("/")
        capability = request.path[len(_SESSION_PREFIX) :].partition("/")[0]
        # Whether this call arrived on a per-turn token, pinned now.
        # Re-asking `capability in self._restricted` after an await
        # was the downgrade: a token revoked while the operator was
        # being asked (or the body read, or the semaphore queued)
        # read as "daemon token" -- unbudgeted, unprofiled -- and the
        # request forwarded anyway. Every await below revalidates,
        # and revocation is a 403, never a downgrade.
        was_restricted = capability in self._restricted

        def still_authorized() -> bool:
            if was_restricted:
                entry = self._restricted.get(capability)
                return entry is not None and entry[0] == route.prefix
            return self._authorized_path(request.path) == route_path

        def revoked() -> web.Response:
            logger.warning(
                "broker: deny %s %s (token revoked mid-request)",
                request.method,
                route_path,
            )
            return web.Response(
                status=403, text="[sandbox] broker authentication required"
            )

        if capability in self._restricted:
            prefix, turn = self._restricted[capability]
            # Never offer to widen a profile. Check both gates before
            # fetching the credential, including when the upstream has a
            # broader scope. Warn mode does not apply inside a profile.
            if (
                turn is not None
                and turn.profile
                and (
                    f"{request.method} {tail}" not in turn.profile.credentials(prefix)
                    or _scope_misses(route, request.method, tail, request.query.keys())
                )
            ):
                sandbox_ops.failure("credential", turn)
                return web.Response(
                    status=403, text="[sandbox] credential operation denied"
                )
        if route.permits is not None and not route.permits(
            request.method, tail, list(request.query.items())
        ):
            logger.warning(
                "broker: deny %s %s (not permitted)", request.method, route_path
            )
            return web.Response(
                status=403,
                text=(
                    "[sandbox] this broker route does not permit that call. "
                    "Retrying will not help; tell the user which repository or "
                    "address you needed."
                ),
            )
        denial = await self._scope_denial(
            route,
            request.method,
            tail,
            request.query.keys(),
            still_authorized=still_authorized,
        )
        if denial is not None:
            return denial
        if not still_authorized():
            return revoked()
        # Unified policy (credential kind) can only narrow the route
        # scope above: deny refuses, ask goes to the operator, and a
        # quota on the deciding entry is counted here, per request --
        # the caller-side counting policy.Quota documents. An allow
        # entry's quota reaches here as an allow Decision (policy.gate
        # returns it for exactly this charge) and falls through the
        # deny/ask branches below to the quota charge.
        from claude_on_the_fly.policy import Verdict, gate

        policy_decision = gate("credential", request.method, route_path)
        if policy_decision is not None and policy_decision.entry is None:
            # The per-kind default (credential: deny) models the legacy
            # posture; it is not an operator declaration about this
            # route. Honouring it would refuse every model call the
            # moment any policy manifest exists. Only an explicit
            # entry narrows the route scope.
            policy_decision = None
        if policy_decision is not None and policy_decision.verdict is Verdict.DENY:
            logger.warning(
                "broker: deny %s %s (policy deny)", request.method, route_path
            )
            return web.Response(status=403, text="[sandbox] denied by policy.")
        if policy_decision is not None and policy_decision.verdict is Verdict.ASK:
            granted = await self._ask_scope(
                route,
                subject=_scope_subject(
                    route, request.method, tail, request.query.keys()
                )
                + " (policy)",
                detail=(
                    f"Policy asks before the sandboxed agent may call "
                    f"{request.method} {tail!r} on broker route {route.prefix} "
                    "with the route's injected credential. Approving grants "
                    "exactly this method, path, and query-key set, reusable "
                    "until expiry; the body and query values are not shown "
                    "and not bound, so a later call differing only in those "
                    "reuses the grant."
                ),
            )
            if not still_authorized():
                return revoked()
            if not granted:
                return web.Response(status=403, text=self._scope_body("operation"))
        if policy_decision is not None and policy_decision.quota is not None:
            quota_key = (
                policy_decision.entry.name
                if policy_decision.entry is not None
                else f"credential:{request.method} {route_path}"
            )
            if not self._quota.charge(quota_key, policy_decision.quota):
                logger.warning(
                    "broker: deny %s %s (policy quota exhausted)",
                    request.method,
                    route_path,
                )
                return web.Response(
                    status=429, text="[sandbox] policy quota exhausted for this route."
                )

        url = route.upstream.rstrip("/") + "/" + tail
        if not still_authorized():
            return revoked()
        try:
            injected = await self._injected(route)
        except Exception:
            # The message names the route, not the credential. A traceback here
            # comes from reading a file or a token endpoint, never from a value.
            logger.exception("broker: cannot load the credential for %s", route.prefix)
            return web.Response(
                status=502,
                text=(
                    "[sandbox] broker could not load the credential for this route. "
                    "Retrying will not help; tell the user the operator must check "
                    "the daemon log."
                ),
            )
        # codex with the jail off still reads its own login and sends that
        # Authorization on its side calls: 15 WARNINGs a turn for a header the
        # source replaces anyway. A keychain route keeps the WARNING, because no
        # client of one holds a credential of its own.
        headers = _forward_request_headers(
            request.headers,
            injected,
            expected=injected if route.source is not None else (),
        )
        headers.update(injected)
        if not still_authorized():
            return revoked()
        body = await request.read()
        if not still_authorized():
            return revoked()
        refusal = _body_refusal(body)
        if refusal is not None:
            logger.warning(
                "broker: deny %s %s (body: %s)", request.method, route_path, refusal
            )
            return web.Response(
                status=400, text=f"[sandbox] broker refused body: {refusal}"
            )
        # Per-turn budget: only a minted per-turn token is budgeted (the
        # daemon token never reaches a turn). Charged before forwarding
        # so a refused request spends nothing upstream.
        budget: _TurnBudget | None = None
        if was_restricted:
            budget = self._budgets.setdefault(
                capability, _TurnBudget(self._max_concurrent_per_turn)
            )
            if not budget.charge_request(
                len(body),
                max_requests=self._max_requests_per_turn,
                max_bytes=route.max_response_bytes or self._max_bytes_per_turn,
            ):
                logger.warning(
                    "broker: deny %s %s (per-turn budget: %d requests, %d bytes)",
                    request.method,
                    route_path,
                    budget.requests,
                    budget.bytes,
                )
                return web.Response(
                    status=429,
                    text=(
                        "[sandbox] this turn's broker budget is exhausted "
                        "(request count or aggregate bytes). Stop and tell "
                        "the user; retrying in this turn will not help."
                    ),
                )

        # Header *names* and the injection target, so a "why is upstream 401"
        # question can be answered without the value ever being written down.
        logger.debug(
            "broker: %s -> %s, injecting %s from %s, forwarding headers %s, %d B body",
            route_path,
            url,
            sorted(injected),
            route.label,
            sorted(headers),
            len(body),
        )

        stack = contextlib.AsyncExitStack()
        if budget is not None:
            try:
                await stack.enter_async_context(
                    _acquire_with_timeout(budget.semaphore, 60.0)
                )
            except TimeoutError:
                await stack.aclose()
                logger.warning(
                    "broker: deny %s %s (per-turn concurrency limit)",
                    request.method,
                    route_path,
                )
                return web.Response(
                    status=429,
                    text="[sandbox] too many concurrent broker requests this turn.",
                )
        try:
            if not still_authorized():
                return revoked()
            assert self._session is not None
            upstream = await self._send(request, url, headers, body)
            # One retry, with whatever the source now holds. The body was buffered
            # above, so the retry sends the same request.
            if (
                upstream.status == 401
                and route.source is not None
                and await route.source.recover(injected)
            ):
                upstream.release()
                if not still_authorized():
                    return revoked()
                injected = await route.source.headers()
                headers.update(injected)
                if not still_authorized():
                    return revoked()
                logger.info("broker: %s got 401, retrying once", route.prefix)
                upstream = await self._send(request, url, headers, body)
            try:
                if not still_authorized():
                    return revoked()
                logger.info(
                    "broker: allow %s %s%s [%s] -> %d",
                    request.method,
                    urlsplit(route.upstream).hostname,
                    route_path,
                    route.label,
                    upstream.status,
                )
                response = web.StreamResponse(
                    status=upstream.status,
                    headers=_forward_response_headers(upstream.headers),
                )
                try:
                    await response.prepare(request)
                except ConnectionResetError:
                    logger.debug(
                        "broker: %s closed by the caller before the response started",
                        route.prefix,
                    )
                    return response
                try:
                    sent = 0
                    response_limit = (
                        route.max_response_bytes or self._max_response_bytes
                    )
                    turn_limit = route.max_response_bytes or self._max_bytes_per_turn
                    async for chunk in upstream.content.iter_chunked(_CHUNK):
                        if not still_authorized():
                            # Revoked mid-stream: stop forwarding. The
                            # status already went out, so the caller
                            # sees a truncated body, as with the caps.
                            logger.warning(
                                "broker: %s response cut (token revoked)",
                                route.prefix,
                            )
                            break
                        sent += len(chunk)
                        if sent > response_limit or (
                            budget is not None
                            and not budget.charge_response(
                                len(chunk), max_bytes=turn_limit
                            )
                        ):
                            # Over a byte cap mid-stream: stop forwarding.
                            # The status/headers already went out, so the
                            # caller sees a truncated body -- logged here,
                            # because silently truncating looks like an
                            # upstream fault to whoever reviews the turn.
                            logger.warning(
                                "broker: %s response cut at %d bytes (cap)",
                                route.prefix,
                                sent,
                            )
                            break
                        await response.write(chunk)
                    await response.write_eof()
                except ConnectionResetError:
                    # The caller hung up. codex does this on every streamed model call,
                    # after the last event and before the chunked terminator, so the
                    # answer was already delivered. aiohttp would log it as an
                    # unhandled error with a traceback.
                    logger.debug(
                        "broker: %s closed by the caller mid-stream", route.prefix
                    )
                return response
            finally:
                upstream.release()
        finally:
            await stack.aclose()

    async def _injected(self, route: Route) -> dict[str, str]:
        """The credential headers for one request on `route`."""
        if route.source is not None:
            return await route.source.headers()
        return {route.header: route.value_prefix + self._creds[route.keychain_service]}

    async def _send(
        self, request: web.Request, url: str, headers: dict[str, str], body: bytes
    ) -> ClientResponse:
        assert self._session is not None
        # allow_redirects=False: never follow a redirect, so we never re-inject
        # the credential onto a redirected request (the strands rule).
        return await self._session.request(
            request.method,
            url,
            headers=headers,
            params=request.query,
            data=body,
            allow_redirects=False,
        )


# Provider routes the daemon offers by default. Extend with OpenAI / OpenRouter
# / etc. by adding Route entries; each activates only if its keychain item
# exists. Anthropic backs the default `claude` backend.
DEFAULT_ROUTES: list[Route] = [
    Route(
        prefix="/anthropic",
        upstream="https://api.anthropic.com",
        header="x-api-key",
        keychain_service="cotf-anthropic",
        base_url_env_var="ANTHROPIC_BASE_URL",
        # Measured Claude Code calls (docs/reference/config-yaml.md profile
        # example): message creation and token counting, nothing else. The
        # SDK appends ?beta=true to message calls, hence the one query key.
        # Enforced by default, new installs included: the measured list is
        # the boundary, and an unmeasured SDK call is an operator question
        # (or a 403 where no approval channel exists), not a silent pass.
        # `broker.scope_enforce: warn` (COTF_BROKER_ROUTE_SCOPE=warn) is
        # the explicit opt-in migration posture that only logs misses.
        methods=frozenset({"POST"}),
        allowed_tails=frozenset({"v1/messages", "v1/messages/count_tokens"}),
        operations=frozenset({"POST v1/messages", "POST v1/messages/count_tokens"}),
        allowed_query_keys=frozenset({"beta"}),
    ),
    # Delegate another provider by appending a Route and provisioning its
    # keychain item (`security add-generic-password -s cotf-<name> -w <key>`).
    # It stays inert until the item exists (routes_from_keychain filters it).
    # Narrow the grant with methods=/allowed_tails=, e.g. a read-only, single-
    # endpoint route:
    #   Route(prefix="/openai", upstream="https://api.openai.com",
    #         header="authorization", value_prefix="Bearer ",
    #         keychain_service="cotf-openai", base_url_env_var="OPENAI_BASE_URL",
    #         methods=frozenset({"POST"}),
    #         allowed_tails=frozenset({"v1/chat/completions"}))
]


def routes_from_keychain(routes: list[Route]) -> list[Route]:
    """Keep only routes whose keychain item is present, so the broker starts
    with whatever credentials are provisioned rather than failing on an absent
    one."""
    live: list[Route] = []
    for route in routes:
        if keychain_exists(route.keychain_service):
            live.append(route)
        else:
            logger.info(
                "broker: skipping route %s (keychain item %r absent)",
                route.prefix,
                route.keychain_service,
            )
    return live


async def start_default_broker(
    approvals: ApprovalBroker | None = None,
    *,
    keychain: bool = True,
    tools: Any = None,
):
    """Start the credential broker and publish its route templates.

    Privsep (default, broker.privsep=enforce): spawn brokerd, which
    hosts the HTTP broker with the keychain/codex/env credentials in
    its own process; this frontend gets a brokerd.RemoteBroker holding
    placeholder templates and a client token, and its broker
    credential env is scrubbed. `tools` (command definitions) ride
    along so the same brokerd executes command_run. The returned
    handle is never None in privsep mode -- command execution and
    approval grants need the client even with no credential routes.
    Route-scope widening asks nobody in privsep mode: brokerd has no
    operator channel, so a scope miss fails closed instead of asking
    through `approvals`.

    Legacy (broker.privsep=legacy, explicit opt-out): the broker runs
    in this process holding every credential, as before, with a
    startup WARNING. Returns None when no route is provisioned.

    The codex ChatGPT route joins when the operator turned it on.
    With `keychain=False` it is the only keychain-class route: a
    daemon without a sandbox brokers the ChatGPT login and nothing
    else, because publishing ANTHROPIC_BASE_URL there would move
    every claude turn onto the broker as a side effect. (Env-key
    routes in brokerd follow the same rule via keychain=False
    suppressing only keychain routes; see brokerd._hosted_routes.)
    """
    import asyncio

    from claude_on_the_fly import brokerd, codex_auth, git_route

    if brokerd.privsep_mode() == "enforce":
        import functools

        remote = await asyncio.to_thread(
            functools.partial(
                brokerd.spawn_brokerd,
                keychain=keychain,
                codex=codex_auth.enabled(),
                tools=tools,
            )
        )
        if sandbox_routes.current() is None:
            os.environ.update(remote.base_url_env())
        else:
            sandbox_routes.urls().update(remote.base_url_env())
        codex_auth.publish_account_urls(remote)
        logger.info(
            "broker: privsep via brokerd pid=%s routes=%s",
            remote.pid,
            [route.prefix for route in remote._routes] or "none",
        )
        return remote
    brokerd.warn_legacy_once()
    routes = routes_from_keychain(DEFAULT_ROUTES) if keychain else []
    if keychain:
        routes.extend(git_route.routes())
    if codex_auth.enabled():
        routes.append(codex_auth.route())
        routes.extend(codex_auth.account_routes())
    if not routes:
        logger.warning("broker: no provisioned routes found; not starting")
        return None
    broker = Broker(routes, approvals=approvals)
    await broker.start()
    # Routed daemons can serve an unjailed turn concurrently. Its inherited
    # environment must contain none of the sandbox's capability URLs.
    if sandbox_routes.current() is None:
        os.environ.update(broker.base_url_env())
    else:
        sandbox_routes.urls().update(broker.base_url_env())
    codex_auth.publish_account_urls(broker)
    logger.info("broker: started with %d route(s)", len(routes))
    return broker

"""CONNECT-gating egress proxy: the agent's only route to the internet.

The credential broker (broker.py) covers hosts we hold a key for, addressed by
path prefix. That shape cannot gate anything else, because the agent never names
a host: it asks for a prefix, and an unmapped prefix carries no information about
where the agent wanted to go. So `git`, `pip`, `curl`, and `gh` have nothing to
talk to under the jail, which denies all non-loopback egress.

This module closes that gap. The agent gets `HTTPS_PROXY` pointed here, so every
outbound connection arrives as a cleartext `CONNECT host:port` line naming its
destination. That name is the thing we can gate on, and an unknown host becomes
an operator question (see approvals.py) rather than a failed run.

**No TLS interception.** Gating a host needs only the CONNECT line; reading the
body would need a private CA, a synthesized leaf cert per host, and every client
in the sandbox trusting it. That buys credential injection, which the broker
already does for the hosts that need it, at the cost of a CA the agent could be
tricked into trusting and a trust-store problem for any Go binary on macOS
(Go reads the system store and ignores SSL_CERT_FILE). So this proxy blind-pipes
bytes after the gate: it learns *where*, never *what*.

Consequence worth stating plainly: an approved host is a covert channel. This
bounds which hosts the agent can reach, and nothing about what it sends there.

Hardening notes. A host that is not already allowed is put to the operator
*before* any DNS lookup: resolving first would hand the agent a DNS exfiltration
channel (the query name itself leaves the machine) for hosts nobody approved.
Resolution, and the private-address/SSRF check on its answer, happen only after
approval, and a private answer is still refused. CONNECT is limited to port 443
unless the operator explicitly configures more ports (``egress.allowed_ports``);
hosts on ``egress.private_allow`` are exempt, because reaching a local service
on its own port is the point of that opt-in. Every tunnel carries a byte cap,
and a tunnel opened under an operator grant also carries a TTL aligned with the
grant, so neither outlives the decision that opened it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import ipaddress
import logging
import re
import secrets
import socket
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TypedDict, cast

from claude_on_the_fly import sandbox_ops, sandbox_routes, settings
from claude_on_the_fly.approvals import ApprovalBroker, ApprovalRequest, QuotaTracker

logger = logging.getLogger(__name__)

# Strict DNS hostname grammar. Every byte outside this set is refused, which
# forecloses a family of parser-differential attacks in one check rather than
# blocklisting each: a NUL truncates in libc getaddrinfo but not in Python
# str comparisons, percent-encoding decodes inconsistently between the client
# and this gate, and CR/LF smuggles headers. Non-punycode IDNs are rejected as
# a documented consequence. IP literals go through `ip_literal` instead, which
# admits only what `ipaddress` parses and refuses a zone id, the one IPv6 form
# that would bring `%` back.
_DNS_SAFE_HOST = re.compile(r"\A[A-Za-z0-9.\-]+\Z")

# Entries already reported as dropped. The lists are re-read on every CONNECT,
# so without this one typo logs an ERROR per request.
_DROPPED_REPORTED: set[str] = set()

# Address space a tunnel must never reach, spelled out rather than delegated to
# `ipaddress`'s `is_private`/`is_global` alone, because neither covers the list:
# CGNAT (100.64.0.0/10) is neither private nor global, 192.0.0.9 is global, IPv6
# multicast is global, and the NAT64 well-known prefix is global while embedding
# an IPv4 address that may be link-local metadata space. The explicit nets pin
# the policy; `_is_non_public_address` additionally refuses anything that is not
# `is_global`, so ranges IANA marks non-global later fail closed too.
_NON_PUBLIC_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "0.0.0.0/8",  # "this host": a connect reaches the local machine
        "10.0.0.0/8",
        "100.64.0.0/10",  # CGNAT / shared address space (incl. Tailscale)
        "127.0.0.0/8",
        "169.254.0.0/16",  # link-local, incl. cloud metadata
        "172.16.0.0/12",
        "192.0.0.0/24",  # IETF special registry (incl. global 192.0.0.9/.10)
        "192.168.0.0/16",
        "198.18.0.0/15",  # benchmarking
        "224.0.0.0/4",  # multicast
        "240.0.0.0/4",  # reserved, incl. 255.255.255.255
        "::/128",  # unspecified
        "::1/128",  # loopback
        "64:ff9b::/96",  # NAT64 well-known prefix: embeds an IPv4 address
        "64:ff9b:1::/48",  # local-use NAT64, same embedding
        "100::/64",  # discard-only
        "2001::/32",  # Teredo: embeds an IPv4 address
        "2001:2::/48",  # benchmarking
        "2001:20::/28",  # ORCHIDv2 (and deprecated ORCHID under 2001::/23)
        "2002::/16",  # 6to4: embeds an IPv4 address
        "fc00::/7",  # unique-local
        "fe80::/10",  # link-local
        "ff00::/8",  # multicast
    )
)

# Documentation ranges (RFC 5737 / RFC 3849). `ipaddress` reports them private
# and non-global, but they are not routable to anything, so refusing them buys
# no SSRF protection -- and the test-suite pins resolution to 203.0.113.7 as its
# stand-in public address. Exempted explicitly so the exemption is a decision,
# not an accident of which ranges the list above remembered.
_DOCUMENTATION_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "2001:db8::/32")
)

# Private space an explicit `egress.private_allow` entry may reach. Narrower
# than `_NON_PUBLIC_NETS` on purpose: the opt-in is for a known local service
# (LAN, loopback, a Tailscale/CGNAT peer, a ULA host), never for link-local
# metadata space, multicast, the unspecified address, or reserved space.
_EXPLICIT_PRIVATE_NETS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "::1/128",
        "fc00::/7",
    )
)


def _unmapped(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """`address` parsed, with an IPv4-mapped IPv6 form judged as its IPv4 self.

    `::ffff:127.0.0.1` is 127.0.0.1 to the kernel, but an IPv6Address is never
    inside an IPv4 network, so without this every range has a second spelling
    that passes (the same reason `broker.blocked_host` unwraps).
    """
    try:
        parsed = ipaddress.ip_address(address)
    except ValueError:
        return None
    return getattr(parsed, "ipv4_mapped", None) or parsed


def _is_non_public_address(address: str) -> bool:
    """True if `address` must not be tunnelled to without a private opt-in.

    An unparseable string is not an address at all and returns False; callers
    only pass resolver answers and IP literals here, both already parsed once.
    """
    parsed = _unmapped(address)
    if parsed is None:
        return False
    if any(parsed in net for net in _DOCUMENTATION_NETS):
        return False
    if any(parsed in net for net in _NON_PUBLIC_NETS):
        return True
    # Belt over the explicit list: multicast is `is_global` in `ipaddress`,
    # and CGNAT-style ranges are neither private nor global. Anything IANA
    # does not call globally reachable is refused unless listed above.
    return parsed.is_multicast or not parsed.is_global


def ip_literal(host: str) -> str | None:
    """`host` as a canonical IPv4 or IPv6 literal, or None if it is not one.

    Brackets are accepted and dropped, since that is how an IPv6 literal is
    written in a URL or a CONNECT target. A zone id (`fe80::1%eth0`) is refused:
    `ipaddress` parses it, but `%` is exactly the byte the hostname grammar
    exists to keep out.
    """
    text = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    if "%" in text:
        return None
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return None


def canonical_host(host: str) -> str:
    """A hostname in the one form every policy lookup uses.

    Lowercased, and the root's trailing dot dropped. `metadata.google.internal.`
    and `metadata.google.internal` are the same name to a resolver, but every
    lookup here is an exact set membership test, so the dotted form skipped the
    never-ask tier and was downgraded into an operator prompt instead. Nothing
    reached the metadata service either way -- `_resolve_public` refuses the
    169.254/16 answer, and link-local is excluded from `private_allow` -- so what
    leaked was the offer itself, on the one tier that exists never to be offered.

    Applied to the CONNECT host and to every configured set, because a
    normalisation on one side of a comparison is the bug in a new place.
    """
    lowered = host.strip().lower().rstrip(".")
    return ip_literal(lowered) or lowered


def is_valid_host(host: str) -> bool:
    """True for a DNS-safe name or a plain IP literal. See `ip_literal`."""
    return is_dns_safe_host(host) or ip_literal(host) is not None


def parse_hosts(
    section: object, key: str, *, source: str, strict_types: bool = False
) -> frozenset[str]:
    """One host list out of an `egress:` section, canonical.

    Hosts are validated here rather than at CONNECT time so a typo is an ERROR
    naming the file and the entry, not a silently dead entry that turns into an
    approval prompt months later for a host the operator believes they already
    allowed. Only that entry is dropped, as `sandbox.extra_paths` drops one: the
    whole list used to go, taking every good entry beside the typo with it. A
    section that is not a mapping, or a key that is not a list, still raises,
    because then there is no entry to keep.
    """
    if not isinstance(section, Mapping):
        raise ValueError(f"{source}: the egress section must be a mapping")
    section = cast(Mapping[str, object], section)
    value = section.get(key)
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise ValueError(f"{source}: egress.{key} must be a list")
    hosts = set()
    for item in value:
        if strict_types and not isinstance(item, str):
            # For never_ask a non-string entry is a type error in the tier
            # that must never silently shrink, not a typo to drop.
            raise ValueError(
                f"{source}: egress.{key} entries must be strings, got {item!r}"
            )
        host = canonical_host(str(item))
        if not is_valid_host(host):
            message = (
                f"{source}: egress.{key} entry {item!r} is not a hostname or IP "
                "address; dropped, the other entries still apply"
            )
            if message not in _DROPPED_REPORTED:
                _DROPPED_REPORTED.add(message)
                logger.error("egress: %s", message)
            continue
        hosts.add(host)
    return frozenset(hosts)


def _egress_hosts(key: str) -> frozenset[str]:
    """Bundled hosts for `key`, unioned with the operator's own.

    Union, never a subtraction, and that matters most for `never_ask`: the bundled
    entries are the cloud metadata endpoints, which hand instance credentials to
    anything that can reach them. Letting a config edit remove one would make the
    only unconditional refusal in the system optional.

    A malformed operator section falls back to bundled-only and logs at ERROR,
    matching `commands.load_tools`: the operator loses their additions, loudly,
    rather than the whole policy silently emptying. The exception is
    `never_ask`: a type error there (not a mapping, not a list, a non-string
    entry) under `security.strict_config: enforce` raises `SettingsError`,
    because falling back would silently drop the operator's own never-ask
    additions from the one tier that is never offered to a tap.
    """
    bundled = parse_hosts(
        settings.bundled("egress"), key, source=str(settings.BUNDLED_SETTINGS)
    )
    section = settings.operator("egress")
    if not section:
        return bundled
    path = settings.operator_settings()
    try:
        return bundled | parse_hosts(
            section, key, source=str(path), strict_types=key == "never_ask"
        )
    except ValueError as exc:
        if key == "never_ask" and settings.strict_config() == "enforce":
            raise settings.SettingsError(
                f"egress: egress.never_ask in {path} is unusable ({exc}); "
                "refusing to drop the operator's never-ask additions. Fix "
                "the block, or set security.strict_config: warn to degrade "
                "to the bundled list instead."
            ) from exc
        logger.error(
            "egress: ignoring egress.%s from %s (%s); bundled hosts only",
            key,
            path,
            exc,
        )
        return bundled


def default_allowed_hosts() -> frozenset[str]:
    """Hosts always tunnelled without asking, from `egress.allow`.

    The bundled criterion is narrow on purpose: a host earns a place only if a
    supported backend cannot function at all without it, so the model APIs and
    nothing else. Gating those would stop every fresh deployment on an approval
    for the agent's own LLM call. Package registries, github.com, and telemetry
    are deliberately absent because each is a real decision an operator makes.
    """
    return _egress_hosts("allow")


def default_private_hosts() -> frozenset[str]:
    """Hosts explicitly allowed to resolve to private/loopback addresses.

    This is separate from ``egress.allow`` so adding a hostname to the normal
    allowlist cannot accidentally turn DNS into an SSRF route. Local development
    services need an explicit second opt-in.
    """
    return _egress_hosts("private_allow")


# Metadata endpoints refused without asking, compiled in as well as
# listed in the bundled config: the config union already cannot remove
# a bundled entry, and this copy means even a damaged bundled template
# cannot re-open one. `fd00:ec2::254` is the AWS IMDS IPv6 address --
# unique-local space, so the non-public check would refuse the literal
# anyway, but as a *name* in an approval subject (or a resolver answer
# spelled this way) it must never reach an operator card.
_BUILTIN_NEVER_ASK = frozenset(
    {
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "metadata",
        "fd00:ec2::254",
        "169.254.169.254",
        "169.254.170.2",
        "100.100.100.200",
    }
)


def default_never_ask() -> frozenset[str]:
    """Hosts refused without asking, from `egress.never_ask`.

    IP-literal metadata addresses are also refused by the non-public
    address check; naming them here keeps them out of approval
    subjects on every path, not only the CONNECT gate.
    """
    return _egress_hosts("never_ask") | _BUILTIN_NEVER_ASK


def never_ask_subjects() -> frozenset[str]:
    """`default_never_ask()` as ApprovalPolicy subject patterns.

    An ApprovalRequest subject for a host is "<host>:<port>", so handing the bare
    hostnames to `ApprovalPolicy(never_ask=...)` matched nothing at all and the
    policy tier was silently dead. `ApprovalPolicy.refuses` treats a trailing "*"
    as a prefix match, so the port-suffixed form is what actually refuses.

    The EgressProxy checks the never-ask set itself before it ever reaches the
    broker, so this is the defense-in-depth copy: it is what stops any *other*
    requester (or a proxy wired without a never-ask set) from offering a metadata
    endpoint to an operator.
    """
    return frozenset(f"{host}:*" for host in default_never_ask())


# DNS-over-HTTPS resolvers. Approving one hands the agent a DNS channel
# inside an approved TLS tunnel: it can resolve (and, via query names,
# exfiltrate to) arbitrary names without another prompt, bypassing the
# resolve-after-approval rule this module exists for. Not never-ask --
# a DoH resolver is a legitimate tool -- but the approval card must say
# what approving it means (see the detail text in `_permitted`).
DOH_HOSTS = frozenset(
    {
        "dns.google",
        "dns.google.com",
        "cloudflare-dns.com",
        "mozilla.cloudflare-dns.com",
        "one.one.one.one",
        "dns.quad9.net",
        "doh.opendns.com",
        "dns.nextdns.io",
        "doh.mullvad.net",
        "dns.adguard-dns.com",
        "dns.alidns.com",
        "doh.pub",
        "dns.twnic.tw",
        "dns.hinet.net",
    }
)


def is_doh_host(host: str) -> bool:
    """True for a known DoH resolver, or a `doh.`-labelled name."""
    lowered = canonical_host(host)
    return lowered in DOH_HOSTS or lowered.startswith("doh.") or ".doh." in lowered


#: The one port a CONNECT may use without further configuration. The proxy
#: exists to tunnel HTTPS; every other port (22 for git-over-ssh, 8443, a
#: database wire protocol) is a separate decision the operator makes explicitly.
DEFAULT_ALLOWED_PORTS = frozenset({443})


def _parse_ports(section: object, *, source: str) -> frozenset[int]:
    """`egress.allowed_ports` out of one section, validated entry by entry.

    Like `parse_hosts`, a bad entry is dropped loudly and the rest still apply;
    a section/key of the wrong shape raises for the caller to fall back on.
    """
    if not isinstance(section, Mapping):
        raise ValueError(f"{source}: the egress section must be a mapping")
    section = cast(Mapping[str, object], section)
    value = section.get("allowed_ports")
    if value is None:
        return frozenset()
    if not isinstance(value, list):
        raise ValueError(f"{source}: egress.allowed_ports must be a list")
    ports = set()
    for item in value:
        # bool is an int subclass; `true` in the list is a typo, not port 1.
        if (
            isinstance(item, bool)
            or not isinstance(item, int)
            or not 1 <= item <= 65535
        ):
            message = (
                f"{source}: egress.allowed_ports entry {item!r} is not a port "
                "number; dropped, the other entries still apply"
            )
            if message not in _DROPPED_REPORTED:
                _DROPPED_REPORTED.add(message)
                logger.error("egress: %s", message)
            continue
        ports.add(item)
    return frozenset(ports)


def default_allowed_ports() -> frozenset[int]:
    """Ports a CONNECT may use, from `egress.allowed_ports` plus 443.

    The configured list *adds to* 443 rather than replacing it: the setting
    exists to open an extra port (``allowed_ports: [8443]``), and making it
    silently close HTTPS would break every existing deployment that adds one.
    A malformed operator section falls back to 443-only, loudly -- the failure
    mode is a refused CONNECT, never an opened port.
    """
    ports = set(DEFAULT_ALLOWED_PORTS)
    ports |= _parse_ports(
        settings.bundled("egress"), source=str(settings.BUNDLED_SETTINGS)
    )
    section = settings.operator("egress")
    if section:
        path = settings.operator_settings()
        try:
            ports |= _parse_ports(section, source=str(path))
        except ValueError as exc:
            logger.error(
                "egress: ignoring egress.allowed_ports from %s (%s); port 443 only",
                path,
                exc,
            )
    return frozenset(ports)


def configured_tunnel_limits() -> tuple[float | None, int | None]:
    """(`tunnel_ttl_seconds`, `tunnel_max_bytes`) from operator config.

    Reads `egress.tunnel_ttl_seconds` / `egress.tunnel_max_bytes` (env
    spellings COTF_EGRESS_TUNNEL_TTL_SECONDS / COTF_EGRESS_TUNNEL_MAX_BYTES)
    through the settings layer, so the file and the environment agree with
    every other migrated setting. Unset keeps the constructor defaults
    (grant-aligned TTL, DEFAULT_TUNNEL_MAX_BYTES). `0`, `off` or `none`
    disables the byte cap; for the TTL it means grant-aligned, because a
    grant tunnel's life may not exceed the grant that opened it. A malformed or negative value is a
    security setting the daemon cannot honour: under strict enforce it
    raises, under warn it logs and keeps the default bound.
    """
    ttl: float | None = None
    max_bytes: int | None = DEFAULT_TUNNEL_MAX_BYTES
    for env_name, is_ttl in (
        ("COTF_EGRESS_TUNNEL_TTL_SECONDS", True),
        ("COTF_EGRESS_TUNNEL_MAX_BYTES", False),
    ):
        raw = settings.lookup(env_name)
        if raw is None or not raw.strip():
            continue
        text = raw.strip().lower()
        if text in ("0", "off", "none"):
            if is_ttl:
                ttl = None
            else:
                max_bytes = None
            continue
        try:
            value = float(text) if is_ttl else int(text)
            if value <= 0:
                raise ValueError("must be positive")
        except ValueError as exc:
            if settings.strict_config() == "enforce":
                raise settings.SettingsError(
                    f"egress: {env_name}={raw!r} is not a positive number "
                    f"({exc}); refusing to guess a tunnel bound. Fix it, or "
                    "set security.strict_config: warn to keep the default."
                ) from exc
            logger.error(
                "egress: ignoring %s=%r (%s); default tunnel bound applies",
                env_name,
                raw,
                exc,
            )
            continue
        if is_ttl:
            ttl = float(value)
        else:
            max_bytes = int(value)
    return ttl, max_bytes


class SessionLimits(TypedDict, total=False):
    """`EgressProxy` session-bound kwargs, for splatting into the ctor."""

    session_max_bytes: int | None
    max_concurrent_tunnels: int | None
    preapproved_ttl_seconds: float | None
    idle_timeout_seconds: float | None


def configured_session_limits() -> SessionLimits:
    """Session-level egress bounds from operator config, for wiring.

    Keys match `EgressProxy` constructor parameters, so callers splat the
    result into the constructor. Reads `egress.session_max_bytes`,
    `egress.max_concurrent_tunnels`, `egress.preapproved_ttl_seconds` and
    `egress.idle_timeout_seconds` through the settings layer (legacy
    COTF_EGRESS_* env spellings still win). Unset keys are absent
    (constructor defaults apply); `0`/`off`/`none` disables a bound
    explicitly. A malformed value is a security setting the daemon
    cannot honour: strict enforce raises, warn logs and keeps the
    default bound -- the same contract as `configured_tunnel_limits`.
    """
    limits: dict[str, float | int | None] = {}
    for env_name, key, is_float in (
        ("COTF_EGRESS_SESSION_MAX_BYTES", "session_max_bytes", False),
        ("COTF_EGRESS_MAX_CONCURRENT_TUNNELS", "max_concurrent_tunnels", False),
        ("COTF_EGRESS_PREAPPROVED_TTL_SECONDS", "preapproved_ttl_seconds", True),
        ("COTF_EGRESS_IDLE_TIMEOUT_SECONDS", "idle_timeout_seconds", True),
    ):
        raw = settings.lookup(env_name)
        if raw is None or not raw.strip():
            continue
        text = raw.strip().lower()
        if text in ("0", "off", "none"):
            limits[key] = None
            continue
        try:
            value = float(text) if is_float else int(text)
            if value <= 0:
                raise ValueError("must be positive")
        except ValueError as exc:
            if settings.strict_config() == "enforce":
                raise settings.SettingsError(
                    f"egress: {env_name}={raw!r} is not a positive number "
                    f"({exc}); refusing to guess a session bound. Fix it, or "
                    "set security.strict_config: warn to keep the default."
                ) from exc
            logger.error(
                "egress: ignoring %s=%r (%s); default session bound applies",
                env_name,
                raw,
                exc,
            )
            continue
        limits[key] = value
    return cast(SessionLimits, limits)


_MAX_REQUEST_LINE = 8192
_CHUNK = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 30.0

#: Per-tunnel byte cap (both directions combined) when the caller does not set
#: one. A cap does not stop exfiltration -- a standing grant can open another
#: tunnel -- but it bounds one covert channel, forces reconnects that show up
#: in the log as fresh CONNECTs, and stops a single approved host from being
#: drained or filled without limit. 1 GiB is above ordinary API/package
#: traffic; operators moving multi-GB artifacts raise or disable it
#: (`tunnel_max_bytes=None`).
DEFAULT_TUNNEL_MAX_BYTES = 1024 * 1024 * 1024

#: Aggregate bytes (both directions, every tunnel) one session proxy
#: will carry before refusing new CONNECTs. The per-tunnel cap alone
#: is reset by reconnecting; this is the session-level bound a standing
#: grant cannot outrun. 4 GiB is above a heavy session's package/API
#: traffic; `session_max_bytes=None` disables it.
DEFAULT_SESSION_MAX_BYTES = 4 * 1024 * 1024 * 1024
#: Tunnels open at once per session. Bounds handler tasks/sockets a
#: connect flood can pin; ordinary clients hold a handful.
DEFAULT_MAX_CONCURRENT_TUNNELS = 64
#: Lifetime of a pre-approved (or ungated) tunnel. These used to have
#: no TTL at all -- a tunnel opened in the first minute carried data
#: for the session's whole life, past any policy edit that removed the
#: host (policy refresh now also cuts live tunnels; the TTL is the
#: bound that needs no edit to fire). One hour is above a model stream;
#: a client that needs longer reconnects, which re-runs the gate.
DEFAULT_PREAPPROVED_TTL_SECONDS = 3600.0
#: A tunnel with no byte in either direction for this long is closed.
#: Bounds idle pins and half-open tunnels; keepalive traffic resets it.
DEFAULT_IDLE_TIMEOUT_SECONDS = 900.0


@dataclass(frozen=True)
class _Refusal:
    """What a refused CONNECT tells the agent. Two texts, because they differ in
    reach.

    **No client surfaces a CONNECT response body.** Verified against curl, httpx,
    and stdlib urllib: each reports the status line and discards everything after
    it (`curl: (56) CONNECT tunnel failed, response 403`). So a body alone reaches
    nobody, which is why the elaborate one this module used to send was invisible
    regardless of what it said.

    The *reason phrase* does get through, on all three, and httpx and urllib put it
    straight into the exception text an agent reads:

        ProxyError | 403 Forbidden by egress policy: host permanently blocked...

    So `hint` is the reason phrase and carries the part that must arrive. It opens
    with "Forbidden" so the status line still reads correctly, and contains "egress
    policy" so it matches the tag the sandbox guidance teaches the agent to look
    for. `body` keeps the full instruction for a raw reader and a packet capture;
    it costs one write and is the only place there is room to say *why*.

    Neither text ever interpolates the requested host. They are module constants,
    so no agent-controlled bytes reach the status line, where a CR/LF would be
    header injection.

    Length is not a constraint at this size: a 204-character phrase arrived intact
    on all three clients.
    """

    hint: str
    body: str


# One per cause, and each tells the agent something different to *do* — that is
# the only reason to have more than one.
_DENIED = _Refusal(
    "Forbidden by egress policy: host not approved, an operator declined it",
    "[sandbox] egress policy: this host is not approved for this session. "
    "An operator was asked and did not approve it. This is policy, not an "
    "outage. If it is genuinely required, tell the user which host you need "
    "and why, and let them approve it.",
)
_NEVER_ASK = _Refusal(
    "Forbidden by egress policy: host permanently blocked, cannot be approved",
    "[sandbox] egress policy: this host is permanently blocked and cannot be "
    "approved. Do not retry and do not look for another route to it; tell the "
    "user what you were trying to do instead.",
)
_MALFORMED_HOST = _Refusal(
    "Forbidden by egress policy: not a valid hostname, check the URL you built",
    "[sandbox] egress policy: that is not a valid hostname, so it was refused "
    "without being looked up. This is a problem with the request rather than a "
    "policy block: check the URL you built. IPv6 literals and non-ASCII domain "
    "names are not supported here.",
)
_PORT_NOT_ALLOWED = _Refusal(
    "Forbidden by egress policy: port not allowed, only HTTPS (443) is tunnelled",
    "[sandbox] egress policy: that port is not tunnelled. This proxy carries "
    "HTTPS on port 443 unless the operator explicitly configures additional "
    "ports, and no operator prompt can approve another port. Retry over "
    "https:// on 443, or tell the user which port you need and why.",
)
_NO_PUBLIC_ADDRESS = _Refusal(
    "Forbidden by egress policy: no usable public address, retrying will not help",
    "[sandbox] egress policy: that host does not resolve to a usable public "
    "address — either the lookup failed, or it points into private address space, "
    "which is refused so a sandboxed agent cannot reach services on the host "
    "machine, even for a host an operator approved by name. Retrying will not "
    "change it. Say what you were trying to reach.",
)

# Stands in for "this decision is not a refusal". A sentinel rather than `None` so
# the field is never optional: with `_Refusal | None`, every use site had to narrow
# a type the class already guarantees, and the obvious guard (`if refusal is not
# None`) stopped narrowing `address` for the allow path.
_ALLOWED = _Refusal("", "")

# Not a CONNECT, so this one is an ordinary HTTP response and its body does reach
# the client. No hint needed.
_BUDGET_EXCEEDED = _Refusal(
    "Forbidden by egress policy: session egress budget exhausted",
    "[sandbox] egress policy: this session's aggregate egress byte "
    "budget is exhausted, so no new tunnels will open. This is policy, "
    "not an outage. Tell the user; a new session resets the budget.",
)
_TOO_MANY_TUNNELS = _Refusal(
    "Forbidden by egress policy: too many concurrent tunnels",
    "[sandbox] egress policy: too many tunnels are already open in "
    "this session. Close some connections and retry.",
)
_QUOTA_EXCEEDED = _Refusal(
    "Forbidden by egress policy: policy quota exhausted for this host",
    "[sandbox] egress policy: the policy quota for this host is "
    "exhausted. Tell the user; retrying will not help until the "
    "quota window passes.",
)

_PLAIN_HTTP_BODY = (
    "[sandbox] egress policy: this proxy only tunnels HTTPS via CONNECT. "
    "Retry the same request over https://."
)


@dataclass(frozen=True)
class _Decision:
    """One gate outcome, the reason for it, and what the agent is told.

    `because` exists for the log. "allow" alone cannot be reviewed: a pre-approved
    host, a standing grant, and a decision an operator just made are three
    different facts about a run, and only one of them means a human was in the loop.

    The agent-facing `refusal` lives here rather than at the refusal site, because
    that split *was* a bug: the site that knew why a host was refused was not the
    site that chose the message, so every 403 claimed an operator had declined —
    for never-ask hosts and unresolvable names alike, which no operator is ever
    offered. An agent told a human said no will reasonably retry or look for
    another route, which is the behaviour these messages exist to prevent.
    """

    address: str | None
    because: str
    refusal: _Refusal = _ALLOWED
    # Tunnel limits decided alongside the gate decision, so `_connect` cannot
    # open a tunnel whose lifetime nobody chose. `tunnel_ttl_seconds` is set
    # for operator-grant tunnels (aligned with the grant) and for
    # pre-approved/ungated tunnels (the pre-approved TTL: a standing
    # decision still does not authorise an immortal tunnel). None means
    # "no limit of this kind" and is now an explicit opt-out.
    tunnel_ttl_seconds: float | None = None
    tunnel_max_bytes: int | None = None
    # Grant-store key for operator-grant tunnels, so `_tunnel` can cut
    # the tunnel if the grant is revoked while it is open, not only
    # when its TTL (aligned at open) eventually fires.
    grant_key: str | None = None

    def __post_init__(self) -> None:
        # Belt to the docstring's braces: a refusal with nothing to say would send
        # a bare 403, which is the same "no information" failure in a new shape.
        # Cheaper to make impossible than to review for.
        if self.address is None and self.refusal is _ALLOWED:
            raise ValueError("a refusal must carry what the agent is shown")


# One inet_aton-style numeric label: decimal, or 0x-prefixed hex. A host
# whose every label is numeric ("2130706433", "0x7f000001", "0177.0.0.1",
# "127.1", "0x7f.0.0.1") is an IP address in a spelling `ipaddress`
# refuses but libc resolvers accept -- judged as a hostname it would be
# offered to the operator as an innocent name and then resolved by
# getaddrinfo to loopback/metadata space. Refused before approval, so
# it is never a question. A canonical dotted quad is not a hostname
# either; `ip_literal` admits it and the non-public check judges it.
_NUMERIC_LABEL = re.compile(r"\A(?:0[xX][0-9a-fA-F]+|[0-9]+)\Z")


def is_dns_safe_host(host: str) -> bool:
    """True if `host` is a DNS name this proxy will consider.

    Beyond the character set (`_DNS_SAFE_HOST`): total length and label
    length within DNS limits, no empty label, no label starting or
    ending with a hyphen, no all-numeric final label (a TLD is never
    numeric; `example.123` and `127.1` are address spellings, not
    names), and no all-numeric host in any inet_aton spelling (see
    `_NUMERIC_LABEL`). Callers pass the canonical form (lowercased,
    root dot dropped); a trailing dot here is an empty final label.
    """
    if not host or len(host) > 253 or _DNS_SAFE_HOST.match(host) is None:
        return False
    labels = host.split(".")
    if all(_NUMERIC_LABEL.match(label) for label in labels):
        # The one numeric spelling that is safe: a canonical dotted
        # quad, which every parser reads as the same address (and
        # which the non-public check then judges). Hex/octal/short
        # forms are refused above by falling through to False.
        return ip_literal(host) == host and len(labels) == 4
    if _NUMERIC_LABEL.match(labels[-1]):
        return False
    return all(
        1 <= len(label) <= 63 and not label.startswith("-") and not label.endswith("-")
        for label in labels
    )


def _explicit_private_address(address: str) -> bool:
    """Whether an address is private space a `private_allow` entry may reach.

    Deliberately an explicit net list, not `is_private`: that flag also covers
    the unspecified address, benchmarking and documentation ranges, and (in
    some Python versions) ranges nobody opted into. Link-local metadata space
    is absent from the list, so no spelling of it is admitted. CGNAT is
    present: a Tailscale peer is exactly the local service this opt-in exists
    for, and it is neither `is_private` nor `is_global`.
    """
    parsed = _unmapped(address)
    if parsed is None:
        return False
    return any(parsed in net for net in _EXPLICIT_PRIVATE_NETS)


def parse_connect_target(target: str) -> tuple[str, int] | None:
    """Split a CONNECT target into (host, port), or None if malformed.

    A CONNECT target is always authority-form (`host:port`) per RFC 7231. The
    port is mandatory in practice and required here, because defaulting it would
    let a caller widen a grant scoped to one port.

    An IPv6 literal must be bracketed (`[::1]:443`), as RFC 3986 writes it.
    Unbracketed, `::1:443` has no one reading of where the port starts.
    """
    if target.startswith("["):
        literal, bracket, rest = target.partition("]")
        host = ip_literal(f"{literal}]") if bracket else None
        separator, port_text = rest[:1], rest[1:]
        if host is None or ":" not in host or separator != ":":
            return None
    else:
        host, separator, port_text = target.rpartition(":")
        if ":" in host:
            return None
    # Port grammar, strictly: ASCII decimal, 1-5 digits, no leading
    # zero. `str.isdigit` alone admits Unicode digits ("٤٤٣", "²") that
    # int() then reads differently or refuses, and a leading zero is
    # octal to some parsers -- every spelling disagreement between this
    # gate and a downstream parser is a port the operator never saw.
    if (
        not separator
        or not host
        or not port_text
        or len(port_text) > 5
        or not port_text.isascii()
        or not port_text.isdecimal()
        or (len(port_text) > 1 and port_text.startswith("0"))
    ):
        return None
    port = int(port_text)
    if not 1 <= port <= 65535:
        return None
    return host, port


@dataclass(eq=False)
class _LiveTunnel:
    """One open tunnel, registered by host so policy can cut it."""

    host: str
    port: int
    client_writer: asyncio.StreamWriter
    upstream_writer: asyncio.StreamWriter

    def close(self) -> None:
        for writer in (self.client_writer, self.upstream_writer):
            with contextlib.suppress(ConnectionError, OSError):
                writer.close()


class EgressProxy:
    """Loopback CONNECT proxy that gates each destination host.

    Lifecycle mirrors Broker: `start()` binds a loopback port (0 for an
    OS-assigned one) and returns it; `stop()` tears the listener down. Killing
    the proxy revokes every route out of the sandbox at once.
    """

    def __init__(
        self,
        approvals: ApprovalBroker,
        *,
        allowed_hosts: frozenset[str] = frozenset(),
        never_ask: frozenset[str] | None = None,
        private_allowed_hosts: frozenset[str] = frozenset(),
        grant_ttl_seconds: float = 3600.0,
        label: str = "",
        ask: bool = True,
        allowed_ports: frozenset[int] | None = None,
        tunnel_ttl_seconds: float | None = None,
        tunnel_max_bytes: int | None = DEFAULT_TUNNEL_MAX_BYTES,
        auth_token: str | None = None,
        require_auth: bool = True,
        session_max_bytes: int | None = DEFAULT_SESSION_MAX_BYTES,
        max_concurrent_tunnels: int | None = DEFAULT_MAX_CONCURRENT_TUNNELS,
        preapproved_ttl_seconds: float | None = DEFAULT_PREAPPROVED_TTL_SECONDS,
        idle_timeout_seconds: float | None = DEFAULT_IDLE_TIMEOUT_SECONDS,
    ) -> None:
        # `allowed_ports=None` reads `egress.allowed_ports` (plus 443) per
        # CONNECT, like the host lists; an explicit set is the exact policy
        # and is not re-read, mirroring an explicit `never_ask`.
        # `tunnel_ttl_seconds=None` aligns an operator-grant tunnel's life
        # with the grant TTL; a value overrides it for every grant tunnel.
        # `tunnel_max_bytes=None` disables the byte cap.
        if tunnel_ttl_seconds is not None and tunnel_ttl_seconds <= 0:
            raise ValueError("tunnel_ttl_seconds must be positive or None")
        if tunnel_max_bytes is not None and tunnel_max_bytes <= 0:
            raise ValueError("tunnel_max_bytes must be positive or None")
        for _name, _value in (
            ("session_max_bytes", session_max_bytes),
            ("max_concurrent_tunnels", max_concurrent_tunnels),
            ("preapproved_ttl_seconds", preapproved_ttl_seconds),
            ("idle_timeout_seconds", idle_timeout_seconds),
        ):
            if _value is not None and _value <= 0:
                raise ValueError(f"{_name} must be positive or None")
        self._session_max_bytes = session_max_bytes
        self._max_concurrent_tunnels = max_concurrent_tunnels
        self._preapproved_ttl = preapproved_ttl_seconds
        self._idle_timeout = idle_timeout_seconds
        # Aggregate session accounting and the live-tunnel registry.
        # The registry is what lets a policy refresh / grant revoke cut
        # a tunnel that is already open, instead of only refusing the
        # next CONNECT to that host.
        self._session_bytes = 0
        self._active_tunnels = 0
        self._live_tunnels: dict[str, set[_LiveTunnel]] = {}
        self._quota = QuotaTracker()
        if allowed_ports is not None and (
            not allowed_ports
            or any(
                isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 65535
                for p in allowed_ports
            )
        ):
            raise ValueError("allowed_ports must be a non-empty set of port numbers")
        self._front_loaded_ports = allowed_ports
        self._allowed_ports = (
            default_allowed_ports() if allowed_ports is None else allowed_ports
        )
        self._tunnel_ttl = tunnel_ttl_seconds
        self._tunnel_max_bytes = tunnel_max_bytes
        # Per-session proxy credential. The port is loopback, but loopback
        # is shared: without this, any same-host process -- another
        # session's agent above all -- that finds the port borrows this
        # session's pre-approved hosts and standing grants, and its CONNECTs
        # are attributed to this conversation. The token rides in the
        # proxy URL's userinfo (`proxy_env`), which every standard client
        # (curl, git, pip/uv, Go, reqwest, httpx) turns into a
        # Proxy-Authorization header on CONNECT. `require_auth=False` is
        # for tests and embedders that authenticate the caller some other
        # way; production wiring leaves it on.
        self._auth_token: str | None = auth_token or secrets.token_urlsafe(32)
        self._require_auth = require_auth
        self._approvals = approvals
        # False under `sandbox.egress: open`: tunnel any public host without
        # asking. Only the allowlist step goes -- a malformed name, a never-ask
        # metadata endpoint and a private or loopback address are refused the
        # same way, because those are not questions the operator was answering.
        # Passed in rather than read here so this module stays free of a sandbox
        # import, and because the value is startup-fixed while the host lists it
        # sits beside are re-read per CONNECT.
        self._ask = ask
        # Which session this proxy serves. Proxies are per-session, so this is
        # the only thing that attributes a CONNECT to a conversation: the
        # protocol carries a hostname and nothing else, and two chats reaching
        # the same host are otherwise indistinguishable in the log.
        self._label = label
        # Pre-approved hosts skip the operator entirely: `egress.allow` from the
        # settings file (the model APIs, plus whatever the operator added) unioned
        # with anything the caller front-loaded.
        self._front_loaded_allowed = frozenset(
            canonical_host(host) for host in allowed_hosts
        )
        # `allowed_hosts` is deliberately NOT folded in here. Answering the
        # allowlist question is not answering the SSRF one: `egress.allow` says
        # the operator is willing to talk to a name, while reaching a private or
        # loopback address behind that name is what `egress.private_allow` is
        # for. Unioning them made every ordinary allowlist entry a rebinding
        # exception, which is the opposite of what `_permitted`, the shipped
        # `config.yaml` comment and this feature's own commit message all
        # promise. Measured: with `localtest.me` (a public name that resolves to
        # 127.0.0.1) on `allow` alone, the CONNECT was permitted and dialled
        # loopback; off it, the same name is refused "no usable public address".
        self._front_loaded_private = frozenset(
            canonical_host(host) for host in private_allowed_hosts
        )
        self._allowed = self._front_loaded_allowed | default_allowed_hosts()
        # None rather than a frozenset default so the settings file is read per
        # instance instead of once at import, which is what lets an operator edit
        # take effect on the next session rather than on the next daemon restart.
        self._uses_default_never_ask = never_ask is None
        self._front_loaded_never_ask = frozenset(
            canonical_host(host) for host in (never_ask or ())
        )
        self._never_ask = (
            default_never_ask() if never_ask is None else self._front_loaded_never_ask
        )
        self._private_allowed = self._front_loaded_private | default_private_hosts()
        self._turn = sandbox_routes.turn()
        self._ttl = grant_ttl_seconds
        self._server: asyncio.Server | None = None
        self._port: int | None = None
        # In-flight tunnel handlers, held so stop() can cancel them. A tunnel
        # blocks until *both* directions EOF, and a client that stops reading
        # while its upstream stays quiet never reaches that, so
        # Server.wait_closed() (which joins handler tasks on 3.12+) would hang
        # shutdown indefinitely. Also a strong-reference set: asyncio only
        # weak-refs handler tasks, so without this a tunnel can be collected
        # mid-copy.
        self._handlers: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("egress proxy not started")
        return self._port

    @property
    def _tag(self) -> str:
        """Log prefix identifying which session's proxy this is."""
        return f"egress[{self._label}]" if self._label else "egress"

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        self._server = await asyncio.start_server(self._handle, host, port)
        self._port = self._server.sockets[0].getsockname()[1]
        logger.info(
            "%s: CONNECT proxy on %s:%d (%d pre-approved host(s))",
            self._tag,
            host,
            self._port,
            len(self._allowed),
        )
        # The allowlist decides which hosts never reach the operator, so it is
        # the first thing to check when a host was tunnelled without a prompt.
        logger.debug("%s: pre-approved hosts %s", self._tag, sorted(self._allowed))
        logger.debug("%s: never-ask hosts %s", self._tag, sorted(self._never_ask))
        return self._port

    async def stop(self) -> None:
        """Stop listening and tear down every open tunnel. Idempotent.

        Cancelling in-flight handlers first is what makes this terminate: an
        open tunnel has no deadline of its own, so joining them would hang.
        Revoking egress is more urgent than draining it politely.
        """
        if self._server is None:
            return
        self._server.close()
        for task in list(self._handlers):
            task.cancel()
        if self._handlers:
            await asyncio.gather(*self._handlers, return_exceptions=True)
        self._handlers.clear()
        await self._server.wait_closed()
        self._server = None
        self._port = None

    def rotate_token(self) -> None:
        """Mint a fresh per-turn token; the previous turn's stops working.

        Called by the session layer at turn start (the new value reaches
        the spawn through `proxy_env`) and paired with `revoke_token` at
        turn end, so a token leaked into a transcript, a file, or a
        surviving child cannot borrow this session's grants between
        turns. The proxy, its port and its grant store survive; only
        the credential rotates.
        """
        self._auth_token = secrets.token_urlsafe(32)

    def revoke_token(self) -> None:
        """Invalidate the current token without issuing a usable one.

        Between turns there is no valid token at all: `_authorized`
        refuses everything and `proxy_env` raises rather than publish
        a dead credential. `rotate_token` at the next turn start is
        the only way back to a usable token.
        """
        self._auth_token = None

    def proxy_env(self) -> dict[str, str]:
        """Proxy env vars pointing every HTTP client in the sandbox at us.

        NO_PROXY exempts loopback, which is not optional. Agents run local helper
        processes and poll them over plain HTTP: codex stands up an app-server and
        hits `http://127.0.0.1:<port>/health` in a loop. Without this those calls
        arrive here as non-CONNECT requests, get a 405, and the agent fails to
        start while the log fills with denials.

        This is not a hole in the egress policy. Which loopback ports the agent
        may reach is decided by the seatbelt (see COTF_SANDBOX_BROKER_ONLY_LOOPBACK),
        not by whether traffic detours through this proxy, and a proxy that
        tunnelled loopback would only be laundering connections the kernel is
        already ruling on.

        The URL carries this session's proxy token as userinfo. It is a
        credential for this proxy only, worthless anywhere else, and it dies
        with the session; hand the env to the spawn, never log it.
        """
        if self._auth_token is None:
            raise RuntimeError(
                "egress proxy token is revoked (between turns); "
                "rotate_token() at turn start before publishing env"
            )
        url = f"http://cotf:{self._auth_token}@127.0.0.1:{self.port}"
        no_proxy = "localhost,127.0.0.1,::1"
        return {
            "HTTP_PROXY": url,
            "HTTPS_PROXY": url,
            "http_proxy": url,
            "https_proxy": url,
            "NO_PROXY": no_proxy,
            "no_proxy": no_proxy,
        }

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._handlers.add(task)
            task.add_done_callback(self._handlers.discard)
        try:
            await self._serve(reader, writer)
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except Exception:
            logger.exception("%s: connection handler failed", self._tag)
        finally:
            writer.close()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            request_line = await asyncio.wait_for(
                reader.readline(), timeout=_CONNECT_TIMEOUT_SECONDS
            )
        except ValueError:
            # A StreamReader raises rather than returning once its buffer limit is
            # passed, so a request line over the stream limit never reached the
            # length check below: it surfaced as an unhandled exception in
            # _handle, with no response written to the client at all.
            await self._refuse(writer, 414, "request line too long")
            return
        except TimeoutError:
            # A connection that never finishes its request line is a pin,
            # not a client. Close it without a word.
            return
        if not request_line:
            return
        if len(request_line) > _MAX_REQUEST_LINE:
            await self._refuse(writer, 414, "request line too long")
            return
        parts = request_line.decode("latin-1").split()
        if len(parts) < 2:
            await self._refuse(writer, 400, "malformed request line")
            return
        method, target = parts[0].upper(), parts[1]
        try:
            headers = await asyncio.wait_for(
                self._drain_headers(reader), timeout=_CONNECT_TIMEOUT_SECONDS
            )
        except (TimeoutError, ValueError):
            return
        if headers is None:
            await self._refuse(writer, 431, "request headers too large")
            return
        # Auth before method and before policy: an unauthenticated caller
        # learns nothing about what this session may reach, and cannot spend
        # an operator prompt or a DNS lookup by naming a host.
        if not self._authorized(headers):
            logger.warning(
                "%s: refuse %s %s (missing or wrong proxy token)",
                self._tag,
                method,
                target,
            )
            await self._refuse(
                writer,
                407,
                "[sandbox] egress policy: proxy authentication required. "
                "Use the HTTPS_PROXY value this session was given, "
                "credentials included.",
                hint="Proxy Authentication Required by egress policy",
            )
            return
        if method != "CONNECT":
            logger.warning("%s: deny %s %s (not CONNECT)", self._tag, method, target)
            await self._refuse(writer, 405, _PLAIN_HTTP_BODY)
            return
        logger.debug("%s: CONNECT %s received", self._tag, target)
        await self._connect(reader, writer, target)

    @staticmethod
    async def _drain_headers(
        reader: asyncio.StreamReader,
    ) -> dict[str, str] | None:
        """Consume the request's headers up to the blank line; return them.

        Nothing here is forwarded upstream (the tunnel carries TLS), but
        Proxy-Authorization is read from here, so the headers are parsed --
        bounded in count and total size, because an unbounded header block
        is a memory pin a same-host prober should not get for free. None
        means the block was over a bound or never terminated.
        """
        headers: dict[str, str] = {}
        total = 0
        for _ in range(100):
            line = await reader.readline()
            total += len(line)
            if total > 64 * 1024:
                return None
            if line in (b"\r\n", b"\n", b""):
                return headers
            name, separator, value = line.decode("latin-1").partition(":")
            if separator:
                headers[name.strip().lower()] = value.strip()
        return None

    def _authorized(self, headers: dict[str, str]) -> bool:
        """True when the CONNECT carries this session's proxy token.

        Basic (what URL userinfo becomes) or Bearer, compared in constant
        time over bytes. The supplied value is never logged.
        """
        if not self._require_auth:
            return True
        if self._auth_token is None:
            return False
        supplied = headers.get("proxy-authorization", "")
        scheme, _, credential = supplied.partition(" ")
        candidate = ""
        if scheme.lower() == "basic" and credential:
            try:
                decoded = base64.b64decode(credential, validate=True).decode(
                    "utf-8", "replace"
                )
            except ValueError:
                return False
            user, _, password = decoded.partition(":")
            candidate = password or user
        elif scheme.lower() == "bearer":
            candidate = credential.strip()
        return bool(candidate) and hmac.compare_digest(
            candidate.encode("utf-8", "backslashreplace"),
            self._auth_token.encode("utf-8", "backslashreplace"),
        )

    async def _connect(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        target: str,
    ) -> None:
        """Gate `target`, then splice the client to it on approval."""
        parsed = parse_connect_target(target)
        if parsed is None:
            await self._refuse(writer, 400, f"malformed CONNECT target {target!r}")
            return
        host, port = parsed
        # Reserve the concurrency slot BEFORE the gate (TOCTOU): the
        # gate awaits an operator prompt and DNS, so checking the
        # count, awaiting, and only then incrementing let N
        # concurrent CONNECTs all pass the check against the same
        # count and open N tunnels past the cap. A connect flood
        # still spends neither a prompt nor a lookup per excess
        # tunnel: the refusal happens here, before _permitted.
        if (
            self._max_concurrent_tunnels is not None
            and self._active_tunnels >= self._max_concurrent_tunnels
        ):
            logger.warning(
                "%s: refuse %s:%d (%d tunnels already open)",
                self._tag,
                host,
                port,
                self._active_tunnels,
            )
            await self._refuse(
                writer, 403, _TOO_MANY_TUNNELS.body, hint=_TOO_MANY_TUNNELS.hint
            )
            return
        self._active_tunnels += 1
        # The token this CONNECT authenticated with. Rotation or
        # revocation while the gate/dial awaited must not open a
        # tunnel for a dead turn; _serve_tunnel re-checks it at
        # registration time.
        auth_token = self._auth_token
        try:
            decision = await self._permitted(host, port)
            if decision.address is None:
                sandbox_ops.failure("destination", self._turn)
                await self._refuse(
                    writer, 403, decision.refusal.body, hint=decision.refusal.hint
                )
                return
            target = decision.address
            try:
                upstream = await asyncio.wait_for(
                    asyncio.open_connection(target, port),
                    timeout=_CONNECT_TIMEOUT_SECONDS,
                )
            except (TimeoutError, OSError) as exc:
                logger.warning(
                    "%s: upstream %s:%d unreachable: %s", self._tag, host, port, exc
                )
                await self._refuse(writer, 502, f"cannot reach {host}:{port}")
                return
            await self._serve_tunnel(
                reader,
                writer,
                upstream,
                host,
                port,
                target,
                decision,
                auth_token=auth_token,
            )
        finally:
            self._active_tunnels -= 1

    def _still_permitted(
        self, host: str, port: int, decision: _Decision, auth_token: str | None
    ) -> bool:
        """Re-run the policy half of the gate at tunnel registration.

        Between _permitted and registration the gate awaited (prompt,
        DNS, dial): the operator may have removed the host, revoked
        the grant, or rotated the proxy token, and close_tunnels_for
        cannot cut a tunnel that is not registered yet. This is the
        synchronous re-check that closes that window -- never-ask,
        port, unified policy, and the decision's own basis (standing
        grant still live, or host still pre-approved / ungated).
        """
        if self._require_auth and (
            auth_token is None or self._auth_token != auth_token
        ):
            return False
        self._refresh_policy()
        lowered = canonical_host(host)
        if lowered in self._never_ask:
            return False
        private_ok = lowered in self._private_allowed
        if not private_ok and port not in self._allowed_ports:
            return False
        if (
            self._turn
            and self._turn.profile
            and (port != 443 or lowered not in self._turn.profile.raw.get("hosts", []))
        ):
            return False
        from claude_on_the_fly.policy import Verdict, gate

        policy_decision = gate("host", lowered, port)
        if policy_decision is not None and policy_decision.verdict is Verdict.DENY:
            return False
        if decision.grant_key is not None:
            return self._approvals.allows(decision.grant_key)
        if policy_decision is not None and policy_decision.verdict is Verdict.ASK:
            # Policy now asks: the pre-approved shortcut this decision
            # rode in on no longer exists.
            return False
        return lowered in self._allowed or not self._ask

    async def _serve_tunnel(
        self,
        reader,
        writer,
        upstream,
        host,
        port,
        target,
        decision,
        auth_token: str | None = None,
    ):
        # Register BEFORE the 200 and its drain await, and re-run
        # policy at registration: a revoke/refresh landing while the
        # dial or drain awaited previously found no live tunnel to
        # cut and the tunnel opened anyway under the stale decision.
        live = _LiveTunnel(
            host=canonical_host(host),
            port=port,
            client_writer=writer,
            upstream_writer=upstream[1],
        )
        self._live_tunnels.setdefault(live.host, set()).add(live)
        try:
            if not self._still_permitted(host, port, decision, auth_token):
                logger.warning(
                    "%s: refuse %s:%d (policy/token changed before tunnel "
                    "registration)",
                    self._tag,
                    host,
                    port,
                )
                upstream[1].close()
                await self._refuse(writer, 403, _DENIED.body, hint=_DENIED.hint)
                return
            # `because` is the part that matters when reviewing a run: a host
            # that was pre-approved, one an operator granted earlier, and one
            # an operator just approved are three different facts, and the old
            # line conflated all three into "allow".
            logger.info(
                "%s: allow CONNECT %s:%d via %s (%s)",
                self._tag,
                host,
                port,
                target,
                decision.because,
            )
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            if not self._still_permitted(host, port, decision, auth_token):
                # Revoked during the drain: the 200 already went out,
                # but no byte crosses. Close both sides.
                logger.warning(
                    "%s: tunnel %s:%d cut before first byte (policy/token "
                    "changed during registration)",
                    self._tag,
                    host,
                    port,
                )
                upstream[1].close()
                writer.close()
                return
            await self._tunnel(
                reader,
                writer,
                upstream,
                ttl_seconds=decision.tunnel_ttl_seconds,
                max_bytes=decision.tunnel_max_bytes,
                label=f"{host}:{port} via {target} ({decision.because})",
                grant_key=decision.grant_key,
            )
        finally:
            tunnels = self._live_tunnels.get(live.host)
            if tunnels is not None:
                tunnels.discard(live)
                if not tunnels:
                    del self._live_tunnels[live.host]

    def close_tunnels_for(self, host: str, *, reason: str = "policy") -> int:
        """Cut every open tunnel to `host` now; return how many.

        The registry half of revocation: refusing the next CONNECT is
        not revoking a tunnel that is already carrying data.
        """
        tunnels = list(self._live_tunnels.get(canonical_host(host), ()))
        for tunnel in tunnels:
            tunnel.close()
        if tunnels:
            logger.warning(
                "%s: closed %d live tunnel(s) to %s (%s)",
                self._tag,
                len(tunnels),
                canonical_host(host),
                reason,
            )
        return len(tunnels)

    def revoke_host(self, host: str, port: int | None = None) -> int:
        """Revoke standing grants for `host` and cut its live tunnels.

        The interface a frontend/operator action calls: grant state and
        open tunnels die together. Returns tunnels closed.
        """
        lowered = canonical_host(host)
        for key in self._approvals.store.active():
            if key.startswith(f"host:{lowered}:") and (
                port is None or key == f"host:{lowered}:{port}"
            ):
                self._approvals.store.revoke(key)
        return self.close_tunnels_for(lowered, reason="grant revoked")

    async def _permitted(self, host: str, port: int) -> _Decision:
        """Where to connect and why, or a refusal carrying its reason.

        Order is the security property. Malformed, never-ask and disallowed-port
        targets are refused from the CONNECT line alone. A pre-approved host, an
        ungated proxy, and a host under a standing grant may resolve at once --
        the operator's decision already exists. Any other host is put to the
        operator *before* DNS: resolving first would leak the query name to a
        resolver (and to whoever controls the name's authoritative server) for
        a host nobody approved, which is a complete exfiltration channel in the
        labels alone. Only after approval is the name resolved, pinned, and
        checked: a private/non-public answer is still refused, and the grant
        just minted is revoked, because the operator approved a name, not the
        internal address it turned out to point at. Private answers require
        the separate ``egress.private_allow`` opt-in; ``egress.allow`` alone is
        never an SSRF exception. Policy is refreshed here so edits revoke
        stale live decisions on the next CONNECT.
        """
        self._refresh_policy()
        # Canonical before any lookup: an exact match against a set is the shape
        # of every decision below, so `metadata.google.internal.` must not be a
        # different name from `metadata.google.internal`.
        lowered = canonical_host(host)
        if not is_valid_host(lowered):
            logger.warning("%s: refuse %r (host is not DNS-safe)", self._tag, host)
            return _Decision(None, "host is not DNS-safe", _MALFORMED_HOST)
        if (
            self._turn
            and self._turn.profile
            and (port != 443 or lowered not in self._turn.profile.raw.get("hosts", []))
        ):
            return _Decision(None, "sandbox profile", _NEVER_ASK)
        if lowered in self._never_ask:
            logger.warning("%s: refuse %s:%d (never-ask policy)", self._tag, host, port)
            return _Decision(None, "never-ask policy", _NEVER_ASK)
        if (
            self._session_max_bytes is not None
            and self._session_bytes >= self._session_max_bytes
        ):
            logger.warning(
                "%s: refuse %s:%d (session byte budget %d exhausted)",
                self._tag,
                host,
                port,
                self._session_max_bytes,
            )
            return _Decision(None, "session byte budget exhausted", _BUDGET_EXCEEDED)
        private_ok = lowered in self._private_allowed
        # Port gate before approval and before DNS, so a disallowed port is
        # neither an operator prompt nor a resolver query. `private_allow`
        # hosts are exempt: that opt-in names a local service, which lives on
        # its own port by definition. A standing grant does not exempt a port
        # the operator has since removed from the configured set.
        if not private_ok and port not in self._allowed_ports:
            logger.warning(
                "%s: refuse %s:%d (port not in allowed set %s)",
                self._tag,
                host,
                port,
                sorted(self._allowed_ports),
            )
            return _Decision(None, "port not allowed", _PORT_NOT_ALLOWED)
        # An IP literal needs no DNS, so its SSRF judgement can -- and must --
        # happen without offering it to the operator: a metadata literal is
        # never a question, exactly as before. A public literal still goes
        # through approval below when it is not pre-approved.
        literal = ip_literal(lowered)
        if (
            literal is not None
            and _is_non_public_address(literal)
            and not (private_ok and _explicit_private_address(literal))
        ):
            logger.warning(
                "%s: refuse %s:%d (non-public address literal)",
                self._tag,
                host,
                port,
            )
            return _Decision(None, "no usable public address", _NO_PUBLIC_ADDRESS)
        # Unified policy (P1-6) can only narrow: deny refuses outright, ask
        # removes the pre-approved shortcut so the operator is consulted.
        from claude_on_the_fly.policy import Verdict, gate

        policy_decision = gate("host", lowered, port)
        if policy_decision is not None and policy_decision.verdict is Verdict.DENY:
            logger.warning("%s: refuse %s:%d (policy deny)", self._tag, host, port)
            return _Decision(None, "policy deny", _NEVER_ASK)
        policy_asks = (
            policy_decision is not None and policy_decision.verdict is Verdict.ASK
        )
        if (lowered in self._allowed or not self._ask) and not policy_asks:
            pinned = await self._resolve_public(lowered, port, allow_private=private_ok)
            if pinned is None:
                return _Decision(None, "no usable public address", _NO_PUBLIC_ADDRESS)
            # An allow entry's quota reaches here as an allow Decision
            # (policy.gate); charge it per tunnel like the granted path
            # below, or a quota on a pre-approved host would never count.
            if not self._charge_policy_quota(policy_decision, f"{lowered}:{port}"):
                logger.warning(
                    "%s: refuse %s:%d (policy quota exhausted)",
                    self._tag,
                    host,
                    port,
                )
                return _Decision(None, "policy quota exhausted", _QUOTA_EXCEEDED)
            because = (
                "pre-approved host" if lowered in self._allowed else "ungated egress"
            )
            ttl = self._preapproved_ttl
            if self._tunnel_ttl is not None:
                ttl = self._tunnel_ttl if ttl is None else min(ttl, self._tunnel_ttl)
            return _Decision(
                pinned,
                because,
                tunnel_ttl_seconds=ttl,
                tunnel_max_bytes=self._tunnel_max_bytes,
            )
        subject = f"{lowered}:{port}"
        # Asked before deciding so the log distinguishes a standing grant from a
        # fresh operator decision; check() itself cannot report which it was.
        already = self._approvals.allows(f"host:{subject}")
        granted = await self._approvals.check(
            ApprovalRequest(
                kind="host",
                subject=subject,
                detail=(
                    f"The sandboxed agent wants a TLS tunnel to {lowered} on "
                    f"port {port}. The name has not been resolved yet, so no "
                    f"address can be shown: approving lets it exchange any "
                    f"data with that host for the grant's lifetime, the "
                    f"contents are not inspected, and the tunnel is still "
                    f"refused afterwards if the name resolves to a private or "
                    f"non-public address."
                    + (
                        " WARNING: this is a DNS-over-HTTPS resolver. "
                        "Approving it gives the agent a DNS channel inside "
                        "this tunnel: it can resolve arbitrary names (and "
                        "encode data in query names) without another "
                        "prompt, bypassing per-host approval."
                        if is_doh_host(lowered)
                        else ""
                    )
                ),
                ttl_seconds=self._ttl,
            )
        )
        if not granted:
            # No resolution has happened for this host: a decline leaks
            # nothing to a resolver.
            return _Decision(None, "operator declined or gate denied", _DENIED)
        pinned = await self._resolve_public(lowered, port, allow_private=private_ok)
        if pinned is None:
            if not already:
                # The operator approved a name that points somewhere they
                # were never shown. Do not leave a live grant behind for a
                # later, differently-answering lookup to ride on.
                self._approvals.store.revoke(f"host:{subject}")
            return _Decision(None, "no usable public address", _NO_PUBLIC_ADDRESS)
        # The tunnel may not outlive the grant that opened it. A configured
        # tunnel TTL longer than the grant's remaining life (a standing
        # grant near expiry, above all) is capped at that remainder; a
        # grant already spent by the time DNS answered opens nothing.
        remaining = self._approvals.remaining(f"host:{subject}")
        if remaining is None:
            # Granted a moment ago and already gone: the grant expired (or
            # was revoked) while DNS answered. Opening the tunnel anyway
            # would give it a lifetime nobody authorised.
            logger.warning(
                "%s: refuse %s:%d (grant expired before tunnel opened)",
                self._tag,
                host,
                port,
            )
            return _Decision(None, "grant expired", _DENIED)
        # Policy quota, counted per tunnel at the caller (see
        # approvals.QuotaTracker). Charged only once the tunnel will
        # actually open, so a declined prompt spends no quota.
        if not self._charge_policy_quota(policy_decision, subject):
            logger.warning(
                "%s: refuse %s:%d (policy quota exhausted)", self._tag, host, port
            )
            return _Decision(None, "policy quota exhausted", _QUOTA_EXCEEDED)
        ttl = self._tunnel_ttl if self._tunnel_ttl is not None else self._ttl
        ttl = min(ttl, remaining)
        return _Decision(
            pinned,
            "standing grant" if already else "operator approved",
            tunnel_ttl_seconds=ttl,
            tunnel_max_bytes=self._tunnel_max_bytes,
            grant_key=f"host:{subject}",
        )

    def _charge_policy_quota(self, decision: object, subject: str) -> bool:
        """Charge one tunnel against the decision's quota; True to proceed.

        No decision or no quota always proceeds and records nothing.
        The key is the deciding entry's name, so every host an entry
        covers shares its quota; a default-decided quota keys by host.
        """
        quota = getattr(decision, "quota", None)
        if decision is None or quota is None:
            return True
        entry = getattr(decision, "entry", None)
        key = entry.name if entry is not None else f"host:{subject}"
        return self._quota.charge(key, quota)

    def _refresh_policy(self) -> None:
        """Reload host policy and revoke grants invalidated by the edit."""
        allowed = self._front_loaded_allowed | default_allowed_hosts()
        never_ask = (
            self._front_loaded_never_ask | default_never_ask()
            if self._uses_default_never_ask
            else self._front_loaded_never_ask
        )
        private_allowed = self._front_loaded_private | default_private_hosts()
        removed = (self._allowed - allowed) | (never_ask - self._never_ask)
        removed |= self._private_allowed - private_allowed
        for key in self._approvals.store.active():
            if any(key.startswith(f"host:{host}:") for host in removed):
                self._approvals.store.revoke(key)
        self._allowed = allowed
        self._never_ask = never_ask
        self._private_allowed = private_allowed
        removed_ports: frozenset[int] = frozenset()
        if self._front_loaded_ports is None:
            ports = default_allowed_ports()
            removed_ports = self._allowed_ports - ports
            self._allowed_ports = ports
        # An edit that removes a host/port revokes what is already
        # open, not only the next CONNECT: a tunnel opened under the
        # old policy otherwise carries data until its TTL, which for a
        # pre-approved host was the session's whole life.
        for host in removed:
            self.close_tunnels_for(host, reason="policy refresh")
        if removed_ports:
            for host, tunnels in list(self._live_tunnels.items()):
                for tunnel in list(tunnels):
                    if tunnel.port in removed_ports and host not in private_allowed:
                        tunnel.close()
                        logger.warning(
                            "%s: closed live tunnel to %s:%d (port removed "
                            "by policy refresh)",
                            self._tag,
                            host,
                            tunnel.port,
                        )

    async def _resolve_public(
        self, host: str, port: int, *, allow_private: bool = False
    ) -> str | None:
        """Resolve `host` and return one validated, pinned address, else None.

        Two jobs beyond rejecting private space. First, `blocked_host` only
        inspects IP *literals*, so a hostname pointing into private space (a
        DNS-rebinding setup, or just `localhost`) would otherwise walk straight
        past it and reach a service on the parent's loopback.

        Second, the returned address is what the caller connects to, instead of
        letting `open_connection` perform its own second lookup. Check-then-use
        across two resolutions is the rebinding window itself: an attacker
        controlling DNS could answer publicly here and privately there. Every
        address is validated even after one passes, so a mixed public/private
        answer fails closed. Cert validation is unaffected because the client
        does its own TLS through the tunnel against the name it asked for.
        """
        # Deferred to avoid a module cycle: broker imports approvals, and this
        # module is imported from the same wiring point as broker.
        from claude_on_the_fly.broker import blocked_host

        try:
            infos = await asyncio.get_running_loop().getaddrinfo(
                host, port, type=socket.SOCK_STREAM
            )
        except OSError as exc:
            # Fail closed: deferring to the connect would reintroduce the
            # second, unvalidated lookup this method exists to prevent.
            logger.warning(
                "%s: refuse %s:%d (DNS failed: %s)", self._tag, host, port, exc
            )
            return None
        addresses = [str(info[4][0]).split("%", 1)[0] for info in infos]
        # Every address, not just the pinned one: a mixed public/private answer
        # is what a rebinding attempt looks like, and the refusal below names
        # only the first offender.
        logger.debug("%s: %s resolved to %s", self._tag, host, addresses)
        pinned: str | None = None
        for address in addresses:
            # `_is_non_public_address` is the wider list (CGNAT, 192.0.0.0/24,
            # benchmarking, reserved, NAT64/Teredo/6to4 embeddings, multicast);
            # `blocked_host` stays as the broker's own judgement so the two
            # policy paths cannot drift apart on the ranges they share.
            if (blocked_host(address) or _is_non_public_address(address)) and not (
                allow_private and _explicit_private_address(address)
            ):
                logger.warning(
                    "%s: refuse %s:%d (resolves to non-public %s)",
                    self._tag,
                    host,
                    port,
                    address,
                )
                return None
            if pinned is None:
                pinned = address
        if pinned is None:
            logger.warning(
                "%s: refuse %s:%d (no usable address)", self._tag, host, port
            )
        return pinned

    @staticmethod
    async def _refuse(
        writer: asyncio.StreamWriter, status: int, message: str, hint: str = ""
    ) -> None:
        """Write a refusal. `hint` replaces the reason phrase when given.

        Only the CONNECT gate passes one, and it has to: a client discards a CONNECT
        response body, so the reason phrase is the sole channel to the agent (see
        `_Refusal`). Every other status here answers an ordinary HTTP request, whose
        body the client does read, so they keep the plain phrase.
        """
        reason = hint or {
            400: "Bad Request",
            403: "Forbidden",
            405: "Method Not Allowed",
            407: "Proxy Authentication Required",
            414: "URI Too Long",
            431: "Request Header Fields Too Large",
            502: "Bad Gateway",
        }.get(status, "Forbidden")
        body = message.encode()
        authenticate = (
            'Proxy-Authenticate: Basic realm="cotf-egress"\r\n' if status == 407 else ""
        )
        writer.write(
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Length: {len(body)}\r\n"
            "Content-Type: text/plain\r\n"
            f"{authenticate}"
            "Connection: close\r\n\r\n".encode()
            + body
        )
        # The peer that triggered the refusal may already be gone; there is
        # nothing left to tell it.
        with contextlib.suppress(ConnectionResetError, BrokenPipeError):
            await writer.drain()

    async def _tunnel(
        self,
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream: tuple[asyncio.StreamReader, asyncio.StreamWriter],
        *,
        ttl_seconds: float | None = None,
        max_bytes: int | None = None,
        label: str = "",
        grant_key: str | None = None,
    ) -> None:
        """Copy bytes both ways until a side closes or a limit ends it.

        Limits: TTL (grant-aligned or pre-approved), per-tunnel byte
        cap, the session aggregate byte budget, idle timeout, and --
        for grant tunnels -- the grant still being live, re-checked at
        least every 30s so a revoke cuts an open tunnel instead of
        waiting for its TTL. Every limit closing the tunnel is logged
        with the byte count, because a silent truncation looks like a
        network fault to whoever reviews the run.
        """
        upstream_reader, upstream_writer = upstream
        loop = asyncio.get_running_loop()
        budget = _TunnelBudget(max_bytes, proxy=self, now=loop.time())
        pipes = [
            asyncio.ensure_future(self._pipe(client_reader, upstream_writer, budget)),
            asyncio.ensure_future(self._pipe(upstream_reader, client_writer, budget)),
        ]
        deadline = None if ttl_seconds is None else loop.time() + ttl_seconds
        pending: set[asyncio.Task[None]] = set(pipes)
        try:
            while pending:
                now = loop.time()
                waits = []
                if deadline is not None:
                    waits.append(deadline - now)
                if self._idle_timeout is not None:
                    waits.append(budget.last_activity + self._idle_timeout - now)
                if grant_key is not None:
                    waits.append(30.0)
                timeout = min(waits) if waits else None
                if timeout is not None and timeout <= 0:
                    # A deadline already passed before waiting: say which.
                    if deadline is not None and now >= deadline:
                        reason = f"TTL {ttl_seconds:.3f}s"
                    else:
                        reason = f"idle timeout {self._idle_timeout}s"
                    logger.warning(
                        "%s: tunnel %s closed at %s (%d byte(s) counted)",
                        self._tag,
                        label or "unlabelled",
                        reason,
                        budget.total,
                    )
                    break
                # FIRST_COMPLETED, not all: a half-close (one direction EOF,
                # the other still delivering) must keep the tunnel, but a
                # budget breach in either direction must end it now rather
                # than wait for the idle direction or the TTL.
                done, pending = await asyncio.wait(
                    pending, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
                )
                if budget.exceeded:
                    logger.warning(
                        "%s: tunnel %s closed at byte cap %s (%d byte(s) counted, "
                        "session %d)",
                        self._tag,
                        label or "unlabelled",
                        max_bytes,
                        budget.total,
                        self._session_bytes,
                    )
                    break
                if grant_key is not None and not self._approvals.allows(grant_key):
                    logger.warning(
                        "%s: tunnel %s closed (grant revoked or expired, "
                        "%d byte(s) counted)",
                        self._tag,
                        label or "unlabelled",
                        budget.total,
                    )
                    break
                if not done:
                    now = loop.time()
                    if deadline is not None and now >= deadline:
                        reason = f"TTL {ttl_seconds:.3f}s"
                    elif (
                        self._idle_timeout is not None
                        and now - budget.last_activity >= self._idle_timeout
                    ):
                        reason = f"idle timeout {self._idle_timeout}s"
                    else:
                        continue  # grant re-check wakeup; nothing expired
                    logger.warning(
                        "%s: tunnel %s closed at %s (%d byte(s) counted)",
                        self._tag,
                        label or "unlabelled",
                        reason,
                        budget.total,
                    )
                    break
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for task in pipes:
                task.cancel()
            upstream_writer.close()
            client_writer.close()

    @staticmethod
    async def _pipe(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        budget: _TunnelBudget | None = None,
    ) -> None:
        try:
            while True:
                chunk = await reader.read(_CHUNK)
                if not chunk:
                    break
                if budget is not None and not budget.spend(len(chunk)):
                    # Over the cap: forward nothing of this chunk and close
                    # our write side so the peer sees the tunnel end rather
                    # than a stall. The sibling pipe ends when `_tunnel`
                    # cancels it; closing here also unblocks a peer waiting
                    # to read.
                    with contextlib.suppress(OSError):
                        writer.close()
                    break
                writer.write(chunk)
                await writer.drain()
        except (ConnectionResetError, BrokenPipeError, OSError):
            pass


class _TunnelBudget:
    """Shared byte counter for both directions of one tunnel.

    Combined, not per-direction: the cap bounds what crosses the tunnel, and
    a per-direction cap would double it for the common request/response shape
    while still bounding neither. Single-threaded asyncio increments need no
    lock; the two pipes only interleave at awaits, and `spend` has none.

    Also charges the proxy's session aggregate and stamps activity for
    the idle timeout, so all three bounds see the same bytes.
    """

    def __init__(
        self,
        max_bytes: int | None,
        *,
        proxy: EgressProxy | None = None,
        now: float = 0.0,
    ) -> None:
        self._max_bytes = max_bytes
        self._proxy = proxy
        self.total = 0
        self.exceeded = False
        self.last_activity = now

    def spend(self, count: int) -> bool:
        """Account `count` bytes; False when they would cross a cap."""
        self.total += count
        if self._proxy is not None:
            self._proxy._session_bytes += count
            self.last_activity = asyncio.get_running_loop().time()
            if (
                self._proxy._session_max_bytes is not None
                and self._proxy._session_bytes > self._proxy._session_max_bytes
            ):
                self.exceeded = True
                return False
        if self._max_bytes is not None and self.total > self._max_bytes:
            self.exceeded = True
            return False
        return True

"""One declarative policy manifest for commands, hosts, credentials, tools.

Today four separate mechanisms answer "may the agent do this", each with its
own shape: the command broker's per-tool argv-prefix allowlist plus readback
refusals (`commands.py`), the egress proxy's allow / never-ask host sets
(`egress.py`), the credential broker's route scopes and sandbox-profile
`METHOD tail` lists (`broker.py`, `sandbox_profiles.py`), and the permission
filter's read-only program list (`permissions.py`). This module is the single
shape all four convert into, so a profile overlay, an audit log, or a future
manifest file has one thing to reason about instead of four.

This module is deliberately dependency-free within the package: it imports
nothing from `commands`, `egress`, `broker`, or `permissions`, because those
modules are the ones that will import it when the wiring lands. The small
argv-reading helpers below therefore mirror `commands.py` semantics rather
than calling them, and `tests/test_policy.py` pins the two implementations to
identical decisions over generated argv and host cases. If the legacy
semantics change, that test is what notices. `read_requests` is the one
exception: a leaf that imports nothing, so both can call it.

The model:

- A `PolicyEntry` is one declarative rule: a `name`, a `kind`
  (`command` | `host` | `credential` | `tool`), a `decision`
  (`allow` | `ask` | `deny`), a `scope` whose shape depends on the kind, and
  an optional `quota`.
- `Policy.decide(kind, subject...)` returns a `Decision`. Among matching
  entries deny wins over ask, ask wins over allow. No match falls back to the
  per-kind default, which is configurable between `ask` and `deny` (the
  legacy postures differ per kind: an unlisted command is denied outright,
  an unlisted host is put to the operator).
- `Policy.overlay(entries)` layers a profile's entries over a base policy.
  An overlay may only narrow: `allow -> ask`, `allow -> deny`, and
  `ask -> deny` are legal; anything that would widen any covered subject
  raises `ValueError` at construction time rather than at decision time.
- `from_legacy(...)` converts the existing config shapes into an equivalent
  `Policy`. `parse_policy_block(...)` parses a future `policy:` YAML section
  (already loaded into a dict) into the same shape, raising on any malformed
  entry: a policy file that quietly means something else is worse than one
  that refuses to load.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import shlex
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from claude_on_the_fly.read_requests import (
    hides_a_write,
    is_graphql_query,
    is_listed_write,
)

logger = logging.getLogger(__name__)

__all__ = [
    "KINDS",
    "READONLY_GIT_SUBCOMMANDS",
    "READONLY_PROGRAMS",
    "READONLY_TOOLS",
    "Decision",
    "Policy",
    "PolicyEntry",
    "Quota",
    "Verdict",
    "apply_overlay",
    "from_legacy",
    "is_sensitive_path",
    "parse_policy_block",
    "tool_decision",
    "worth_asking",
]

KINDS = ("command", "host", "credential", "tool")


class Verdict(StrEnum):
    """What a policy entry, or a whole policy, says about one subject."""

    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"

    @property
    def permissiveness(self) -> int:
        """Rank for narrowing comparisons: deny < ask < allow."""
        return _PERMISSIVENESS[self]


_PERMISSIVENESS = {Verdict.DENY: 0, Verdict.ASK: 1, Verdict.ALLOW: 2}


def _verdict(value: object, where: str) -> Verdict:
    if isinstance(value, Verdict):
        return value
    if isinstance(value, str):
        try:
            return Verdict(value.strip().lower())
        except ValueError:
            pass
    raise ValueError(
        f"{where}: decision must be one of {[v.value for v in Verdict]}, got {value!r}"
    )


@dataclass(frozen=True)
class Quota:
    """A usage bound carried by an entry, enforced by the caller.

    The policy engine decides and reports the quota; counting calls is the
    caller's job, because only the caller knows what one call costs (a tunnel,
    a brokered command, a credentialed request). `window_seconds=None` means
    the limit is over the entry's whole lifetime (a session, a turn) rather
    than a rolling window.
    """

    limit: int
    window_seconds: float | None = None

    def __post_init__(self) -> None:
        if isinstance(self.limit, bool) or not isinstance(self.limit, int):
            raise ValueError(f"quota limit must be an integer, got {self.limit!r}")
        if self.limit <= 0:
            raise ValueError(f"quota limit must be positive, got {self.limit!r}")
        if self.window_seconds is not None and self.window_seconds <= 0:
            raise ValueError(
                f"quota window_seconds must be positive, got {self.window_seconds!r}"
            )


def _quota(value: object, where: str) -> Quota | None:
    if value is None or isinstance(value, Quota):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Quota(value)
    if isinstance(value, Mapping):
        unknown = set(value) - {"limit", "window_seconds"}
        if unknown:
            raise ValueError(f"{where}: unknown quota keys {sorted(map(str, unknown))}")
        if "limit" not in value:
            raise ValueError(f"{where}: quota mapping needs a limit")
        window = value.get("window_seconds")
        if window is not None and (
            isinstance(window, bool) or not isinstance(window, int | float)
        ):
            raise ValueError(f"{where}: quota window_seconds must be a number")
        limit = dict(value).get("limit")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError(f"{where}: quota limit must be an integer")
        return Quota(limit, None if window is None else float(window))
    raise ValueError(f"{where}: quota must be an integer or a mapping, got {value!r}")


# ---------------------------------------------------------------------------
# Scope shapes, one per kind.
#
#   command     argv prefix tuple including the program: ("gh", "pr", "view").
#               A two-element scope whose second element is a flag,
#               ("gh", "--show-token"), matches any invocation carrying that
#               flag; that is how a legacy `readback_flags` refusal is spelled.
#   host        "host" (any port), "host:port" (that port only), or "*".
#   credential  "METHOD path" where path is route prefix plus tail, e.g.
#               "POST /anthropic/v1/messages". Method may be "*"; a path
#               ending in "/*" matches everything under that prefix.
#   tool        the tool name, or "*".
# ---------------------------------------------------------------------------

_HOST_PORT = re.compile(r"\A(?P<host>.+):(?P<port>[0-9]+)\Z")


def _canonical_host(host: str) -> str:
    """Mirror of `egress.canonical_host`: lowercase, root dot dropped, IP
    literals in canonical form, so one name cannot have two policy spellings.
    """
    lowered = host.strip().lower().rstrip(".")
    text = (
        lowered[1:-1] if lowered.startswith("[") and lowered.endswith("]") else lowered
    )
    if "%" not in text:
        try:
            return str(ipaddress.ip_address(text))
        except ValueError:
            pass
    return lowered


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _host_scope(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: host scope must be a non-empty string")
    text = value.strip()
    if text == "*":
        return text
    match = _HOST_PORT.match(text)
    # An unbracketed IPv6 literal contains colons but is not host:port; only
    # split when what precedes the last colon is not itself an IP literal
    # fragment. Bracketed form "[::1]:443" splits cleanly.
    if match and (":" not in match.group("host") or match.group("host").endswith("]")):
        host = _canonical_host(match.group("host"))
        port = int(match.group("port"))
        if not host or not 1 <= port <= 65535:
            raise ValueError(f"{where}: host scope {value!r} has a bad port")
        return f"{host}:{port}"
    host = _canonical_host(text)
    # Exact names only, mirroring egress: no wildcard or suffix matching, so
    # a scope cannot quietly cover hosts nobody listed.
    if not host or not (re.fullmatch(r"[A-Za-z0-9.\-]+", host) or _is_ip_literal(host)):
        raise ValueError(f"{where}: host scope {value!r} is not a host name")
    return host


def _split_host_scope(scope: str) -> tuple[str, int | None]:
    if scope == "*":
        return scope, None
    host, separator, port = scope.rpartition(":")
    if separator and host and port.isdigit():
        # "::1:443" is host ::1 on port 443; "::1" is just the host. The
        # split is real only when what precedes the last colon is a plain
        # hostname or a complete IP literal.
        if ":" not in host:
            return host, int(port)
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            return host, int(port)
    return scope, None


def _command_scope(value: object, where: str) -> tuple[str, ...]:
    if isinstance(value, str):
        parts = tuple(value.split())
    elif isinstance(value, Sequence):
        parts = tuple(str(part) for part in value)
    else:
        raise ValueError(
            f"{where}: command scope must be an argv prefix list or string"
        )
    if not parts or any(not part or any(c.isspace() for c in part) for part in parts):
        raise ValueError(f"{where}: command scope {value!r} has an empty word")
    if len(parts) > 2 and parts[1].startswith("-"):
        raise ValueError(
            f"{where}: a flag command scope is exactly (program, flag), got {value!r}"
        )
    return parts


def _credential_scope(value: object, where: str) -> str:
    if isinstance(value, Sequence) and not isinstance(value, str):
        parts = [str(part) for part in value]
        if len(parts) != 2:
            raise ValueError(
                f"{where}: credential scope is (method, path), got {value!r}"
            )
        method, path = parts
    elif isinstance(value, str):
        pieces = value.strip().split(None, 1)
        if len(pieces) != 2:
            raise ValueError(
                f"{where}: credential scope is 'METHOD path', got {value!r}"
            )
        method, path = pieces
    else:
        raise ValueError(f"{where}: credential scope must be 'METHOD path'")
    method = method.strip().upper()
    path = path.strip()
    if method != "*" and not re.fullmatch(r"[A-Z]+", method):
        raise ValueError(f"{where}: credential method {method!r} is not a verb")
    if not path.startswith("/"):
        path = "/" + path
    if any(char.isspace() for char in path) or ".." in path.split("/"):
        raise ValueError(f"{where}: credential path {path!r} is not a clean path")
    return f"{method} {path}"


def _tool_scope(value: object, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: tool scope must be a non-empty tool name")
    name = value.strip()
    if any(char.isspace() for char in name):
        raise ValueError(f"{where}: tool scope {value!r} contains whitespace")
    return name


_SCOPE_PARSERS = {
    "command": _command_scope,
    "host": _host_scope,
    "credential": _credential_scope,
    "tool": _tool_scope,
}


@dataclass(frozen=True)
class PolicyEntry:
    """One declarative rule.

    :param name: stable identifier for logs and audit; unique within a policy.
    :param kind: `command`, `host`, `credential`, or `tool`.
    :param decision: `allow`, `ask`, or `deny` (a `Verdict` or its string).
    :param scope: the kind's scope shape; see the scope table above. Strings
        are accepted where a tuple is canonical (`"gh pr view"`).
    :param quota: optional usage bound reported with a matching decision.
    :param read_only: command entries only. The entry matches only when the
        invocation asks the server to read (legacy `allow_read_only`): an
        explicit `--method`/`-X` decides, otherwise a parameter flag counts
        as a write. This is the one legacy condition a bare prefix cannot
        spell, so it rides on the entry rather than in the scope.
    :param api_writes: with `read_only`, the writes that still match (legacy
        `allow_api_writes`). Set by `from_legacy` only; a manifest cannot.
    """

    name: str
    kind: str
    decision: Verdict
    scope: Any
    quota: Quota | None = None
    read_only: bool = False
    api_writes: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        where = f"policy entry {self.name!r}"
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("a policy entry needs a non-empty name")
        if self.kind not in KINDS:
            raise ValueError(f"{where}: kind must be one of {list(KINDS)}")
        object.__setattr__(self, "decision", _verdict(self.decision, where))
        object.__setattr__(self, "scope", _SCOPE_PARSERS[self.kind](self.scope, where))
        object.__setattr__(self, "quota", _quota(self.quota, where))
        if self.read_only and self.kind != "command":
            raise ValueError(f"{where}: read_only applies to command entries only")


@dataclass(frozen=True)
class Decision:
    """The outcome of `Policy.decide`: a verdict and why.

    `entry` is the entry that decided it, or None when the per-kind default
    (or a structural gate such as the egress port set) decided. `quota` is
    the tightest quota among matching entries, so an overlay that adds a
    quota cannot be undone by the base entry it narrows still matching.
    """

    verdict: Verdict
    entry: PolicyEntry | None = None
    reason: str = ""
    quota: Quota | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is Verdict.ALLOW

    @property
    def denied(self) -> bool:
        return self.verdict is Verdict.DENY

    @property
    def asks(self) -> bool:
        return self.verdict is Verdict.ASK

    def __eq__(self, other: object) -> bool:
        if isinstance(other, Decision):
            return (
                self.verdict == other.verdict
                and self.entry == other.entry
                and self.quota == other.quota
            )
        if isinstance(other, Verdict | str):
            return self.verdict.value == str(other).lower()
        return NotImplemented

    def __hash__(self) -> int:
        return hash((self.verdict, self.entry, self.quota))


# ---------------------------------------------------------------------------
# argv reading, mirroring commands.py.
#
# Whether a bare flag consumes the next token cannot be known without the
# tool's flag table, so there are two readings of the subcommand path. The
# legacy broker refuses a readback if *either* reading spells it, and admits
# an allowlisted prefix only if *both* readings spell it. Policy matching
# keeps exactly that asymmetry: deny entries match on either reading,
# allow/ask entries only on both. An ask overlay therefore covers precisely
# the invocations the allow it narrows covered, never the flag-hidden ones
# the broker already denied.
# ---------------------------------------------------------------------------


def _leading_tokens(
    argv: Sequence[str],
    *,
    flags_take_values: bool = True,
    boolean_flags: frozenset[str] = frozenset(),
    value_flags: frozenset[str] = frozenset(),
) -> tuple[str, ...]:
    tokens: list[str] = []
    skip_value = False
    for item in argv:
        if skip_value:
            skip_value = False
            continue
        if item.startswith("-"):
            skip_value = (
                "=" not in item
                and item != "--"
                and item not in boolean_flags
                and (flags_take_values or item in value_flags)
            )
            continue
        tokens.append(item)
    return tuple(tokens)


def _attached_short_value(token: str, flag: str) -> str | None:
    if len(flag) != 2 or flag.startswith("--") or not flag.startswith("-"):
        return None
    if not token.startswith(flag) or len(token) <= len(flag):
        return None
    return token[len(flag) :]


def _carries_flag(token: str, flag: str) -> bool:
    return (
        token == flag
        or token.startswith(f"{flag}=")
        or _attached_short_value(token, flag) is not None
    )


_METHOD_FLAGS = ("-X", "--method")
_PARAMETER_FLAGS = ("-f", "--raw-field", "-F", "--field", "--input")
_READ_METHODS = frozenset({"GET", "HEAD"})


def _flag_value(argv: Sequence[str], flags: tuple[str, ...]) -> str | None:
    found: str | None = None
    for index, token in enumerate(argv):
        for flag in flags:
            if token == flag:
                found = argv[index + 1] if index + 1 < len(argv) else ""
            elif token.startswith(f"{flag}="):
                found = token[len(flag) + 1 :]
            elif (attached := _attached_short_value(token, flag)) is not None:
                found = attached
    return found


def _requests_read_only(program: str, argv: Sequence[str]) -> bool:
    if program == "gh" and is_graphql_query(argv):
        return True
    if hides_a_write(argv):
        return False
    method = _flag_value(argv, _METHOD_FLAGS)
    if method is not None:
        return method.strip().upper() in _READ_METHODS
    return not any(
        _carries_flag(token, flag) for token in argv for flag in _PARAMETER_FLAGS
    )


_HELP_FLAGS = frozenset({"--help", "-h", "--version"})


def _is_help_request(argv: Sequence[str]) -> bool:
    if not argv:
        return False
    if argv[0] == "help":
        return not any(item.startswith("-") for item in argv)
    *words, last = argv
    return last in _HELP_FLAGS and not any(item.startswith("-") for item in words)


# ---------------------------------------------------------------------------
# Scope containment and overlap, for overlay validation.
# ---------------------------------------------------------------------------


def _is_flag_scope(scope: tuple[str, ...]) -> bool:
    return len(scope) == 2 and scope[1].startswith("-")


def _command_contains(outer: tuple[str, ...], inner: tuple[str, ...]) -> bool:
    """Every argv matching `inner` also matches `outer`."""
    if outer[0] != inner[0]:
        return False
    if _is_flag_scope(outer):
        return outer == inner
    if _is_flag_scope(inner):
        # A flag scope's subjects are every invocation carrying the flag;
        # only a program-wide prefix contains all of them.
        return len(outer) == 1
    return inner[: len(outer)] == outer


def _command_overlaps(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    if a[0] != b[0]:
        return False
    if _is_flag_scope(a) or _is_flag_scope(b):
        # A flag can ride on any subcommand of the same program.
        return True
    shorter, longer = (a, b) if len(a) <= len(b) else (b, a)
    return longer[: len(shorter)] == shorter


def _host_contains(outer: str, inner: str) -> bool:
    if outer == "*":
        return True
    if inner == "*":
        return False
    outer_host, outer_port = _split_host_scope(outer)
    inner_host, inner_port = _split_host_scope(inner)
    return outer_host == inner_host and (outer_port is None or outer_port == inner_port)


def _credential_parts(scope: str) -> tuple[str, str]:
    method, path = scope.split(" ", 1)
    return method, path


def _credential_path_contains(outer: str, inner: str) -> bool:
    if outer.endswith("/*"):
        prefix = outer[:-1]  # keep the trailing slash
        return inner.startswith(prefix) or inner == outer[:-2]
    return outer == inner


def _credential_contains(outer: str, inner: str) -> bool:
    outer_method, outer_path = _credential_parts(outer)
    inner_method, inner_path = _credential_parts(inner)
    return (outer_method == "*" or outer_method == inner_method) and (
        _credential_path_contains(outer_path, inner_path)
    )


def _contains(kind: str, outer: Any, inner: Any) -> bool:
    if kind == "command":
        return _command_contains(outer, inner)
    if kind == "host":
        return _host_contains(outer, inner)
    if kind == "credential":
        return _credential_contains(outer, inner)
    return outer == "*" or outer == inner


def _overlaps(kind: str, a: Any, b: Any) -> bool:
    if kind == "command":
        return _command_overlaps(a, b)
    return _contains(kind, a, b) or _contains(kind, b, a)


# ---------------------------------------------------------------------------
# The policy itself.
# ---------------------------------------------------------------------------

_DEFAULTS: Mapping[str, Verdict] = {
    # Legacy postures: commands and credential operations are deny-by-default
    # allowlists; hosts and tool calls are put to the operator.
    "command": Verdict.DENY,
    "host": Verdict.ASK,
    "credential": Verdict.DENY,
    "tool": Verdict.ASK,
}


@dataclass(frozen=True)
class Policy:
    """A set of entries plus the posture for subjects no entry matches.

    :param entries: the manifest. Names must be unique.
    :param defaults: per-kind verdict for no match; missing kinds take the
        legacy posture above. `ask` and `deny` are the intended values.
    :param command_flags: per-program `(boolean_flags, value_flags)` tables,
        from the legacy `commands.tools` entries, used to read argv the same
        way the command broker does.
    :param help_tools: programs whose help requests are allowed without an
        entry, as the broker allows them. A matching deny entry still wins,
        which is what keeps `gh auth token --help` refused.
    :param allowed_ports: egress port gate; None means no port gate is
        modelled. A host in `private_hosts` is exempt, as in `egress.py`.
    :param private_hosts: hosts allowed to resolve privately; carried for
        the port exemption and for the caller's SSRF check, never an allow
        by itself.
    """

    entries: tuple[PolicyEntry, ...] = ()
    defaults: Mapping[str, Verdict] = field(default_factory=dict)
    command_flags: Mapping[str, tuple[frozenset[str], frozenset[str]]] = field(
        default_factory=dict
    )
    help_tools: frozenset[str] = frozenset()
    allowed_ports: frozenset[int] | None = None
    private_hosts: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        entries = tuple(self.entries)
        object.__setattr__(self, "entries", entries)
        seen: set[str] = set()
        for entry in entries:
            if entry.name in seen:
                raise ValueError(f"duplicate policy entry name {entry.name!r}")
            seen.add(entry.name)
        defaults = dict(_DEFAULTS)
        for kind, verdict in self.defaults.items():
            if kind not in KINDS:
                raise ValueError(f"unknown policy kind {kind!r} in defaults")
            defaults[kind] = _verdict(verdict, f"defaults.{kind}")
        object.__setattr__(self, "defaults", defaults)
        object.__setattr__(
            self,
            "private_hosts",
            frozenset(_canonical_host(host) for host in self.private_hosts),
        )
        if self.allowed_ports is not None:
            ports = frozenset(self.allowed_ports)
            if not ports or any(
                isinstance(p, bool) or not isinstance(p, int) or not 1 <= p <= 65535
                for p in ports
            ):
                raise ValueError("allowed_ports must be a non-empty set of ports")
            object.__setattr__(self, "allowed_ports", ports)

    # -- deciding -----------------------------------------------------------

    def decide(self, kind: str, *subject: Any) -> Decision:
        """Decide one subject of `kind`.

        Subjects: command takes an argv sequence including the program
        (`decide("command", ["gh", "pr", "view"])`); host takes a host and
        optional port, or one `"host:port"` string; credential takes a method
        and a path (route prefix plus tail), or one `"METHOD path"` string;
        tool takes the tool name.
        """
        if kind == "command":
            if len(subject) != 1:
                raise ValueError("command subject is one argv sequence")
            return self.decide_command(subject[0])
        if kind == "host":
            if len(subject) == 1:
                host, port = _split_host_scope(_host_scope(subject[0], "host subject"))
                return self.decide_host(host, port)
            if len(subject) == 2:
                return self.decide_host(subject[0], subject[1])
            raise ValueError("host subject is a host and optional port")
        if kind == "credential":
            if len(subject) == 1:
                method, path = _credential_parts(
                    _credential_scope(subject[0], "credential subject")
                )
                return self.decide_credential(method, path)
            if len(subject) == 2:
                return self.decide_credential(subject[0], subject[1])
            if len(subject) == 3:
                # (route prefix, method, tail), the profile spelling.
                prefix, method, tail = subject
                path = f"{str(prefix).rstrip('/')}/{str(tail).lstrip('/')}"
                return self.decide_credential(method, path)
            raise ValueError("credential subject is a method and a path")
        if kind == "tool":
            if len(subject) != 1:
                raise ValueError("tool subject is one tool name")
            return self.decide_tool(subject[0])
        raise ValueError(f"unknown policy kind {kind!r}")

    def _resolve(self, kind: str, matches: list[PolicyEntry]) -> Decision:
        if not matches:
            verdict = self.defaults[kind]
            return Decision(verdict, None, f"no {kind} entry matches; default")
        # Deny over ask over allow; among equals the first declared wins, so
        # entry order is the operator's tie-break for the audit name.
        winner = min(matches, key=lambda entry: entry.decision.permissiveness)
        quotas = [entry.quota for entry in matches if entry.quota is not None]
        quota = min(quotas, key=lambda q: q.limit) if quotas else None
        return Decision(
            winner.decision, winner, f"matched entry {winner.name!r}", quota
        )

    def decide_command(self, argv: Sequence[str]) -> Decision:
        argv = tuple(str(part) for part in argv)
        if not argv:
            return Decision(Verdict.DENY, None, "empty argv")
        program, rest = argv[0], argv[1:]
        boolean_flags, value_flags = self.command_flags.get(
            program, (frozenset(), frozenset())
        )
        readings = (
            _leading_tokens(rest, boolean_flags=boolean_flags),
            _leading_tokens(rest, flags_take_values=False, value_flags=value_flags),
        )
        matches: list[PolicyEntry] = []
        for entry in self.entries:
            if entry.kind != "command" or entry.scope[0] != program:
                continue
            if _is_flag_scope(entry.scope):
                if any(_carries_flag(token, entry.scope[1]) for token in rest):
                    matches.append(entry)
                continue
            prefix = entry.scope[1:]
            hits = [reading[: len(prefix)] == prefix for reading in readings]
            matched = any(hits) if entry.decision is Verdict.DENY else all(hits)
            if matched and entry.read_only:
                matched = _requests_read_only(program, rest) or is_listed_write(
                    entry.api_writes, rest
                )
            if matched:
                matches.append(entry)
        # Help is allowed without an entry, as the broker allows it, and it
        # overrides the default deny -- but a matching deny entry still
        # wins: `gh auth token --help` is a readback wearing a help flag,
        # and the broker refuses it after the help allowance, in that order.
        if (
            program in self.help_tools
            and _is_help_request(rest)
            and not any(entry.decision is Verdict.DENY for entry in matches)
        ):
            return Decision(Verdict.ALLOW, None, "help request")
        return self._resolve("command", matches)

    def decide_host(self, host: str, port: int | None = None) -> Decision:
        canonical = _canonical_host(str(host))
        # The port gate runs before the allow question, as in egress.py: an
        # allowed host on a disallowed port is refused, never prompted.
        # Private-allow hosts are exempt; reaching a local service on its own
        # port is the point of that opt-in.
        if (
            port is not None
            and self.allowed_ports is not None
            and port not in self.allowed_ports
            and canonical not in self.private_hosts
        ):
            return Decision(Verdict.DENY, None, f"port {port} is not allowed")
        matches = [
            entry
            for entry in self.entries
            if entry.kind == "host" and _host_matches(entry.scope, canonical, port)
        ]
        return self._resolve("host", matches)

    def decide_credential(self, method: str, path: str) -> Decision:
        scope = _credential_scope((method, path), "credential subject")
        matches = [
            entry
            for entry in self.entries
            if entry.kind == "credential" and _credential_contains(entry.scope, scope)
        ]
        return self._resolve("credential", matches)

    def decide_tool(self, name: str) -> Decision:
        matches = [
            entry
            for entry in self.entries
            if entry.kind == "tool" and entry.scope in (name, "*")
        ]
        return self._resolve("tool", matches)

    # -- overlay ------------------------------------------------------------

    def overlay(
        self,
        entries: Iterable[PolicyEntry | Mapping[str, Any]] = (),
        *,
        defaults: Mapping[str, Verdict | str] | None = None,
    ) -> Policy:
        """Layer profile entries over this policy, narrowing only.

        Every overlay entry must be at most as permissive as the least
        permissive verdict this policy already gives any subject the entry
        covers. That is the check that makes `allow -> ask`, `allow -> deny`,
        and `ask -> deny` legal while an overlay `allow` over a default-`ask`
        host, or an overlay `ask` over a broader scope whose uncovered part
        defaults to `deny`, raises `ValueError`. The check is conservative
        where a `read_only` entry is involved: it treats the entry as
        covering writes too, so a profile can be refused a narrowing that
        would in fact have been safe, never the reverse.

        Overlay defaults may likewise only narrow the base defaults. The
        structural gates (port set, private hosts, help tools, flag tables)
        are inherited unchanged; a profile does not get to move them.
        """
        overlay_entries = tuple(_coerce_entry(entry) for entry in entries)
        for entry in overlay_entries:
            self._check_narrowing(entry)
        merged_defaults = dict(self.defaults)
        for kind, verdict in (defaults or {}).items():
            if kind not in KINDS:
                raise ValueError(f"unknown policy kind {kind!r} in overlay defaults")
            narrowed = _verdict(verdict, f"overlay defaults.{kind}")
            if narrowed.permissiveness > self.defaults[kind].permissiveness:
                raise ValueError(
                    f"overlay default for {kind} widens "
                    f"{self.defaults[kind].value} to {narrowed.value}"
                )
            merged_defaults[kind] = narrowed
        return Policy(
            entries=self.entries + overlay_entries,
            defaults=merged_defaults,
            command_flags=self.command_flags,
            help_tools=self.help_tools,
            allowed_ports=self.allowed_ports,
            private_hosts=self.private_hosts,
        )

    def _check_narrowing(self, entry: PolicyEntry) -> None:
        overlapping = [
            base
            for base in self.entries
            if base.kind == entry.kind
            and _overlaps(entry.kind, base.scope, entry.scope)
        ]
        candidates = [base.decision for base in overlapping]
        covered = any(
            _contains(entry.kind, base.scope, entry.scope) for base in overlapping
        )
        if not covered:
            # Some covered subject matches no base entry and takes the
            # default, so the default bounds the overlay too.
            candidates.append(self.defaults[entry.kind])
        least = min(candidates, key=lambda verdict: verdict.permissiveness)
        if entry.decision.permissiveness > least.permissiveness:
            raise ValueError(
                f"overlay entry {entry.name!r} widens {entry.kind} scope "
                f"{entry.scope!r}: base policy already decides "
                f"{least.value} for part of it, overlay says "
                f"{entry.decision.value}"
            )
        for base in overlapping:
            if base.scope != entry.scope:
                continue
            if (
                base.quota is not None
                and entry.quota is not None
                and entry.quota.limit > base.quota.limit
            ):
                raise ValueError(
                    f"overlay entry {entry.name!r} widens the quota on "
                    f"{entry.scope!r} from {base.quota.limit} to "
                    f"{entry.quota.limit}"
                )
            if (
                base.read_only
                and not entry.read_only
                and entry.decision is base.decision
            ):
                raise ValueError(
                    f"overlay entry {entry.name!r} drops read_only on "
                    f"{entry.scope!r}, which widens it to writes"
                )


def _host_matches(scope: str, host: str, port: int | None) -> bool:
    if scope == "*":
        return True
    scope_host, scope_port = _split_host_scope(scope)
    if scope_host != host:
        return False
    # A port-scoped entry does not match a subject that names no port: the
    # caller has not said which port, so the narrow grant cannot be spent.
    return scope_port is None or scope_port == port


def apply_overlay(
    base: Policy,
    entries: Iterable[PolicyEntry | Mapping[str, Any]] = (),
    *,
    defaults: Mapping[str, Verdict | str] | None = None,
) -> Policy:
    """`base.overlay(entries)`, spelled as a function for call sites that
    read better that way."""
    return base.overlay(entries, defaults=defaults)


def _coerce_entry(entry: PolicyEntry | Mapping[str, Any]) -> PolicyEntry:
    if isinstance(entry, PolicyEntry):
        return entry
    if isinstance(entry, Mapping):
        return _entry_from_mapping(entry)
    raise ValueError(f"policy entry must be a mapping, got {type(entry).__name__}")


_ENTRY_KEYS = {"name", "kind", "decision", "scope", "quota", "read_only"}


def _entry_from_mapping(raw: Mapping[str, Any]) -> PolicyEntry:
    unknown = set(raw) - _ENTRY_KEYS
    if unknown:
        raise ValueError(f"policy entry has unknown keys {sorted(unknown)}")
    missing = {"name", "kind", "decision", "scope"} - set(raw)
    if missing:
        raise ValueError(f"policy entry is missing {sorted(missing)}: {dict(raw)!r}")
    read_only = raw.get("read_only", False)
    if not isinstance(read_only, bool):
        raise ValueError("policy entry read_only must be a boolean")
    return PolicyEntry(
        name=raw["name"],
        kind=raw["kind"],
        decision=raw["decision"],
        scope=raw["scope"],
        quota=raw.get("quota"),
        read_only=read_only,
    )


# ---------------------------------------------------------------------------
# The `policy:` YAML section.
# ---------------------------------------------------------------------------


def parse_policy_block(block: Mapping[str, Any]) -> Policy:
    """Parse a `policy:` section (already YAML-loaded) into a `Policy`.

    Shape::

        policy:
          defaults: {command: deny, host: ask, credential: deny, tool: ask}
          entries:
            - name: gh-pr-view
              kind: command
              decision: allow
              scope: [gh, pr, view]        # or "gh pr view"
              quota: {limit: 100, window_seconds: 3600}   # or quota: 100
            - {name: metadata, kind: host, decision: deny,
               scope: metadata.google.internal}
            - {name: anthropic, kind: credential, decision: allow,
               scope: "POST /anthropic/v1/messages"}
            - {name: read, kind: tool, decision: allow, scope: Read}

    `default: ask` sets every kind at once; `defaults` overrides per kind.
    Defaults are restricted to `ask`/`deny` here even though the `Policy`
    constructor accepts `allow`: a manifest whose fallback is allow has
    stopped being a manifest, and that should be spelled as entries.
    Anything malformed raises `ValueError` naming the entry.
    """
    if not isinstance(block, Mapping):
        raise ValueError("the policy section must be a mapping")
    unknown = set(block) - {"default", "defaults", "entries", "mode"}
    if unknown:
        raise ValueError(f"policy section has unknown keys {sorted(unknown)}")
    defaults: dict[str, Verdict] = {}
    if "default" in block:
        verdict = _manifest_default(block["default"], "policy.default")
        defaults = {kind: verdict for kind in KINDS}
    raw_defaults = block.get("defaults") or {}
    if not isinstance(raw_defaults, Mapping):
        raise ValueError("policy.defaults must be a mapping")
    for kind, value in raw_defaults.items():
        if kind not in KINDS:
            raise ValueError(f"policy.defaults has unknown kind {kind!r}")
        defaults[kind] = _manifest_default(value, f"policy.defaults.{kind}")
    raw_entries = block.get("entries") or []
    if not isinstance(raw_entries, list):
        raise ValueError("policy.entries must be a list")
    entries = []
    for index, raw in enumerate(raw_entries):
        if not isinstance(raw, Mapping):
            raise ValueError(f"policy.entries[{index}] must be a mapping")
        try:
            entries.append(_entry_from_mapping(raw))
        except ValueError as exc:
            raise ValueError(f"policy.entries[{index}]: {exc}") from None
    return Policy(entries=tuple(entries), defaults=defaults)


def _manifest_default(value: object, where: str) -> Verdict:
    verdict = _verdict(value, where)
    if verdict is Verdict.ALLOW:
        raise ValueError(
            f"{where}: a policy default may be ask or deny, not allow; "
            "spell standing allows as entries"
        )
    return verdict


# ---------------------------------------------------------------------------
# Conversion from the legacy shapes.
# ---------------------------------------------------------------------------


def _legacy_words(value: object, where: str) -> tuple[tuple[str, ...], ...]:
    """A `commands.tools` prefix list: ["pr view", ...] or parsed tuples."""
    if value is None:
        return ()
    if not isinstance(value, Iterable) or isinstance(value, str):
        raise ValueError(f"{where} must be a list")
    prefixes = []
    for item in value:
        parts = tuple(item.split()) if isinstance(item, str) else tuple(item)  # ty: ignore[invalid-argument-type]
        if not parts:
            raise ValueError(f"{where} has an empty entry")
        prefixes.append(tuple(str(part) for part in parts))
    return tuple(prefixes)


def _legacy_names(value: object) -> frozenset[str]:
    if value is None or not isinstance(value, Iterable) or isinstance(value, str):
        return frozenset()
    return frozenset(str(item) for item in value)


def _tool_fields(tool: Any) -> dict[str, Any]:
    """One `commands.tools` entry, as a raw mapping or a ShimmedTool."""
    if isinstance(tool, Mapping):
        get = tool.get
    else:
        get = lambda key, fallback=None: getattr(tool, key, fallback)  # noqa: E731
    name = str(get("name") or "").strip()
    if not name or any(char.isspace() for char in name):
        raise ValueError(f"a commands tool entry has no usable name: {tool!r}")
    return {
        "name": name,
        "allow": _legacy_words(get("allow"), f"{name}.allow"),
        "allow_read_only": _legacy_words(
            get("allow_read_only"), f"{name}.allow_read_only"
        ),
        "allow_api_writes": tuple(get("allow_api_writes") or ()),
        "readback": _legacy_words(get("readback"), f"{name}.readback"),
        "readback_flags": _legacy_names(get("readback_flags")),
        "boolean_flags": _legacy_names(get("boolean_flags")),
        "value_flags": _legacy_names(get("value_flags")),
    }


def from_legacy(
    commands_tools: Iterable[Any] = (),
    egress_allow: Iterable[str] = (),
    egress_never_ask: Iterable[str] = (),
    permissions_readonly: Iterable[str] = (),
    *,
    egress_private_allow: Iterable[str] = (),
    egress_allowed_ports: Iterable[int] | None = None,
    egress_ask: bool = True,
    credentials: Mapping[str, Iterable[str]] | None = None,
) -> Policy:
    """Convert the existing config shapes into an equivalent `Policy`.

    - `commands_tools`: `commands.tools` entries, raw mappings or
      `commands.ShimmedTool` objects. `allow` prefixes become allow entries,
      `allow_read_only` prefixes become read-only allow entries, `readback`
      prefixes and `readback_flags` become deny entries, and the flag tables
      and help allowance ride along so argv is read exactly as the broker
      reads it. Command default is deny, as the broker's allowlist is.
    - `egress_allow` / `egress_never_ask`: host sets become allow / deny
      entries; host default is ask, or a wildcard allow when
      `egress_ask=False` (the `sandbox.egress: open` posture, where the
      never-ask tier and the port gate still refuse). `egress_private_allow`
      and `egress_allowed_ports` carry the port gate across; the SSRF
      resolution check stays with the proxy, which is the only place that
      can see a DNS answer.
    - `permissions_readonly`: tool or program names that need no approval
      become tool allow entries; tool default is ask.
    - `credentials`: the sandbox-profile shape, route prefix to
      `"METHOD tail"` operations, becomes credential allow entries with a
      deny default, matching the profile rule that an unlisted operation is
      refused without asking.
    """
    if isinstance(permissions_readonly, str):
        raise ValueError("permissions_readonly is a list of names, not one name")
    entries: list[PolicyEntry] = []
    used_names: set[str] = set()

    def add(entry: PolicyEntry) -> None:
        name = entry.name
        suffix = 2
        while name in used_names:
            name = f"{entry.name}#{suffix}"
            suffix += 1
        used_names.add(name)
        if name != entry.name:
            entry = PolicyEntry(
                name,
                entry.kind,
                entry.decision,
                entry.scope,
                entry.quota,
                entry.read_only,
                entry.api_writes,
            )
        entries.append(entry)

    command_flags: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
    help_tools: set[str] = set()
    for raw_tool in commands_tools:
        tool = _tool_fields(raw_tool)
        name = tool["name"]
        command_flags[name] = (tool["boolean_flags"], tool["value_flags"])
        help_tools.add(name)
        for prefix in tool["allow"]:
            add(
                PolicyEntry(
                    f"command:{name} allow {' '.join(prefix)}",
                    "command",
                    Verdict.ALLOW,
                    (name, *prefix),
                )
            )
        for prefix in tool["allow_read_only"]:
            add(
                PolicyEntry(
                    f"command:{name} allow-read-only {' '.join(prefix)}",
                    "command",
                    Verdict.ALLOW,
                    (name, *prefix),
                    read_only=True,
                    api_writes=tool["allow_api_writes"],
                )
            )
        for prefix in tool["readback"]:
            add(
                PolicyEntry(
                    f"command:{name} readback {' '.join(prefix)}",
                    "command",
                    Verdict.DENY,
                    (name, *prefix),
                )
            )
        for flag in sorted(tool["readback_flags"]):
            add(
                PolicyEntry(
                    f"command:{name} readback-flag {flag}",
                    "command",
                    Verdict.DENY,
                    (name, flag),
                )
            )
    for host in egress_allow:
        add(
            PolicyEntry(
                f"host:allow {_canonical_host(host)}", "host", Verdict.ALLOW, host
            )
        )
    for host in egress_never_ask:
        add(
            PolicyEntry(
                f"host:never-ask {_canonical_host(host)}", "host", Verdict.DENY, host
            )
        )
    if not egress_ask:
        add(PolicyEntry("host:open-egress", "host", Verdict.ALLOW, "*"))
    for name in permissions_readonly:
        add(PolicyEntry(f"tool:readonly {name}", "tool", Verdict.ALLOW, name))
    for prefix, operations in (credentials or {}).items():
        for operation in operations:
            method, _, tail = str(operation).partition(" ")
            if not method or not tail:
                raise ValueError(
                    f"credential operation {operation!r} is not 'METHOD tail'"
                )
            path = f"{str(prefix).rstrip('/')}/{tail.lstrip('/')}"
            add(
                PolicyEntry(
                    f"credential:{prefix} {method.upper()} {tail}",
                    "credential",
                    Verdict.ALLOW,
                    f"{method} {path}",
                )
            )
    return Policy(
        entries=tuple(entries),
        command_flags=command_flags,
        help_tools=frozenset(help_tools),
        allowed_ports=(
            None if egress_allowed_ports is None else frozenset(egress_allowed_ports)
        ),
        private_hosts=frozenset(egress_private_allow),
    )


# ---------------------------------------------------------------------------
# Path-aware worth-asking.
#
# permissions.worth_asking decides by program name alone, so `cat` is never
# worth asking about -- including `cat ~/.aws/credentials`. The helper here
# keeps the read-only fast path and takes it away when an argument names a
# sensitive path: a credential store, the daemon's data directory outside
# the session's own workspace, or another session's workspace. It remains a
# convenience filter for operator attention, not a security boundary; the
# jail's filesystem denies are the boundary, and this only decides whether a
# human hears about the attempt.
# ---------------------------------------------------------------------------

#: Programs that only read. Mirrors `permissions._READ_ONLY_PROGRAMS`.
READONLY_PROGRAMS = frozenset(
    {"ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "jq", "file", "stat"}
)

#: git subcommands that only report. Mirrors `permissions._READ_ONLY_GIT`.
READONLY_GIT_SUBCOMMANDS = frozenset({"status", "log", "diff", "show", "describe"})

#: Agent tools that only read, for the non-Bash spelling of the same question.
READONLY_TOOLS = frozenset({"Read", "Grep", "Glob", "LS", "NotebookRead"})

# Credential stores and files, mirroring sandbox._CREDENTIAL_STORES and
# _CREDENTIAL_FILES. Duplicated as data for the same reason the argv helpers
# are duplicated as code: this module must not import the modules that will
# import it. A store added there and not here costs an operator prompt, not
# a leak, because the jail still denies the read.
_CREDENTIAL_STORES = (
    "~/.ssh",
    "~/.gnupg",
    "~/.aws",
    "~/.azure",
    "~/.docker",
    "~/.kube",
    "~/.op",
    "~/.fly",
    "~/.heroku",
    "~/.vercel",
    "~/.wrangler",
    "~/.snowflake",
    "~/.snowsql",
    "~/.terraform.d",
    "~/.config/gh",
    "~/.config/glab-cli",
    "~/.config/gcloud",
    "~/.config/acli",
    "~/.config/gws",
    "~/.config/netlify",
    "~/.config/1Password",
    "~/.config/containers",
    "~/.local/share/acli",
    "~/Library/Keychains",
    "~/.claude-on-the-fly",
)
_CREDENTIAL_FILES = (
    "~/.sentryclirc",
    "~/.pypirc",
    "~/.npmrc",
    "~/.cargo/credentials.toml",
    "~/.netrc",
    "~/.gem/credentials",
    "~/.config/pip/pip.conf",
    "~/.m2/settings.xml",
    "~/.gradle/gradle.properties",
    "~/.oci/config",
    "~/.git-credentials",
    "~/.config/hub",
    "~/.config/containers/auth.json",
    "~/.terraform.d/credentials.tfrc.json",
    "~/.vault-token",
    "~/.databrickscfg",
    "~/.pgpass",
    "~/.my.cnf",
    "~/.config/rclone/rclone.conf",
    "~/.s3cfg",
    "~/.boto",
    "~/.claude/.credentials.json",
    "~/.codex/auth.json",
)


def _resolved(path: str | Path, *, base: Path | None = None) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute():
        candidate = (base or Path.cwd()) / candidate
    # resolve() without strict: a path that does not exist yet still has a
    # definite location, and `..` segments and symlinks in the existing part
    # are exactly the spellings this check exists to see through.
    return candidate.resolve(strict=False)


def _within(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def is_sensitive_path(
    path: str | Path,
    *,
    workspace: str | Path | None = None,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
) -> bool:
    """True if `path` names a credential store, daemon state, or a foreign
    workspace.

    `workspace` is the session's own workspace: paths inside it are the
    agent's own files and are not sensitive on that account (a credential
    store inside it still is). `data_dir` defaults to `COTF_DATA_DIR` or
    `~/.claude-on-the-fly`; everything under it outside the own workspace --
    `.env`, `config.yaml`, logs, and every other session's workspace under
    `workspaces/` -- is sensitive. Relative paths resolve against the
    workspace when one is given.
    """
    home_path = _resolved(home) if home is not None else Path.home()
    own = _resolved(workspace) if workspace is not None else None
    # Expand `~` against the home this call was told about, not the process
    # environment's: the two differ exactly when a caller is judging another
    # deployment's paths, which is when getting it wrong matters.
    text = str(path)
    if text == "~" or text.startswith("~/"):
        text = str(home_path) + text[1:]
    target = _resolved(text, base=own)
    for store in _CREDENTIAL_STORES:
        root = _resolved(store.replace("~", str(home_path), 1))
        # The default data dir is listed as a store; the own workspace
        # inside it is carved back out, so a store only counts when the
        # target is not the session's own file.
        if _within(target, root) and (own is None or not _within(target, own)):
            return True
    for credential_file in _CREDENTIAL_FILES:
        if target == _resolved(credential_file.replace("~", str(home_path), 1)):
            return True
    if data_dir is not None:
        data = _resolved(data_dir)
    elif os.environ.get("COTF_DATA_DIR"):
        data = _resolved(os.environ["COTF_DATA_DIR"])
    else:
        data = home_path / ".claude-on-the-fly"
    return _within(target, data) and (own is None or not _within(target, own))


def _path_arguments(argv: Sequence[str]) -> list[str]:
    """Argv tokens that could name a path: non-flag tokens, and flag values
    in `--flag=value` spelling. Over-inclusive on purpose; a token that is
    not a path resolves to somewhere harmless and simply does not match."""
    paths = []
    for token in argv:
        if token.startswith("-") and "=" in token:
            paths.append(token.split("=", 1)[1])
        elif not token.startswith("-"):
            paths.append(token)
    return paths


def tool_decision(
    name: str,
    argv: Sequence[str] | str = (),
    *,
    workspace: str | Path | None = None,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
) -> Decision:
    """Allow or ask for one tool call, path-aware.

    `name` is a tool name (`"Read"`, `"Bash"`) or, for the shell spelling, a
    program name (`"cat"`). `argv` is the argument list, or the raw shell
    command string for `Bash`. A read-only program or tool is allowed only
    when no argument names a sensitive path; touching one turns the call
    into a question. Everything else asks, matching the legacy filter's
    posture that an unrecognised call costs a tap rather than slipping by.
    """
    if isinstance(argv, str):
        try:
            arguments: list[str] = shlex.split(argv)
        except ValueError:
            return Decision(Verdict.ASK, None, "unparseable command")
    else:
        arguments = [str(part) for part in argv]
    if name == "Bash":
        if not arguments:
            return Decision(Verdict.ASK, None, "empty command")
        if "/" in arguments[0]:
            # A path-qualified argv[0] is whatever binary sits there, not
            # the system tool its basename claims to be.
            return Decision(Verdict.ASK, None, "path-qualified argv[0]")
        name, arguments = Path(arguments[0]).name, arguments[1:]
    elif "/" in name and name not in READONLY_TOOLS:
        return Decision(Verdict.ASK, None, "path-qualified program")
    program = Path(name).name
    if program == "git":
        readonly = bool(arguments) and arguments[0] in READONLY_GIT_SUBCOMMANDS
        # `git -C <dir> status`: the -C value is a path argument like any
        # other, and the subcommand hides behind it.
        if not readonly and "-C" in arguments:
            index = arguments.index("-C")
            readonly = (
                index + 2 < len(arguments)
                and arguments[index + 2] in READONLY_GIT_SUBCOMMANDS
            )
    else:
        readonly = program in READONLY_PROGRAMS or name in READONLY_TOOLS
    if program == "git" and any(
        arg == flag or arg.startswith(flag + "=")
        for arg in arguments
        for flag in ("--output", "--ext-diff", "--textconv", "--open-files-in-pager")
    ):
        readonly = False
    if program == "file" and any(
        arg in ("-C", "--compile") or arg.startswith("--compile=") for arg in arguments
    ):
        readonly = False
    if not readonly:
        return Decision(Verdict.ASK, None, f"{name} is not read-only")
    for candidate in _path_arguments(arguments):
        if is_sensitive_path(
            candidate, workspace=workspace, data_dir=data_dir, home=home
        ):
            return Decision(Verdict.ASK, None, f"read-only {name} touches {candidate}")
    return Decision(Verdict.ALLOW, None, f"read-only {name}")


def worth_asking(
    name: str,
    argv: Sequence[str] | str = (),
    *,
    workspace: str | Path | None = None,
    data_dir: str | Path | None = None,
    home: str | Path | None = None,
) -> bool:
    """True if the call should reach the operator. `tool_decision` as the
    boolean the legacy `permissions.worth_asking` returns, with the path
    check the legacy filter does not have."""
    return (
        tool_decision(
            name, argv, workspace=workspace, data_dir=data_dir, home=home
        ).verdict
        is not Verdict.ALLOW
    )


# ---------------------------------------------------------------------------
# Runtime integration (P1-6): policy.mode off|observe|enforce.
# Dual-read with the legacy settings: the stricter verdict wins. Observe logs
# what enforcement would change; enforce returns the refusal/ask to callers.
# ---------------------------------------------------------------------------


def policy_mode() -> str:
    from claude_on_the_fly import settings

    value = settings.get("COTF_POLICY_MODE", "observe").strip().lower() or "observe"
    if value not in ("off", "observe", "enforce"):
        raise settings.SettingsError(
            f"policy.mode must be off|observe|enforce, got {value!r}"
        )
    return value


def load_operator_policy() -> Policy:
    """The operator's `policy:` section as a Policy. Malformed raises."""
    from claude_on_the_fly import settings

    block = settings.operator("policy")
    if not block:
        return Policy()
    return parse_policy_block(block)


def gate(kind: str, *subject: Any) -> Decision | None:
    """Policy verdict to apply, or None when policy does not constrain.

    In observe mode a deny/ask verdict is logged and None returned, so the
    legacy path decides while the operator sees the delta. In enforce mode
    the verdict is returned and the caller must honour deny (refuse) and
    ask (route through approvals) -- it may only narrow legacy behaviour,
    never widen it. An allow verdict returns None too, with one exception:
    an allow carrying a `quota` returns the Decision, because the quota is
    a narrowing the caller must count (one call, charged against its
    QuotaTracker) and returning None would silently drop it. Callers
    already branch on the verdict explicitly, so an allow Decision falls
    through their deny/ask handling and only the quota charge is new.
    """
    mode = policy_mode()
    if mode == "off":
        return None
    from claude_on_the_fly import settings

    block = settings.operator("policy")
    if not block or set(block) <= {"mode"}:
        # No manifest written: policy must not invent an ask/deny posture
        # the operator never declared.
        return None
    # Parse before judging emptiness. Checking `entries` first meant a typo
    # like `entires:` read as "no manifest" and the whole policy silently
    # switched off; parsing first makes the unknown key raise (enforce) or
    # log (observe, which must not break the legacy path it only watches).
    try:
        policy = parse_policy_block(block)
    except ValueError as exc:
        if mode == "observe":
            logger.error(
                "policy (observe): unusable policy block (%s); legacy "
                "settings decide until it is fixed",
                exc,
            )
            return None
        raise
    if not block.get("entries") and "default" not in block and "defaults" not in block:
        return None
    decision = policy.decide(kind, *subject)
    if decision.verdict is Verdict.ALLOW:
        if mode == "enforce" and decision.quota is not None:
            return decision
        return None
    if mode == "observe":
        logger.warning(
            "policy (observe): %s %r would be %s (%s)",
            kind,
            subject,
            decision.verdict,
            decision.reason,
        )
        return None
    return decision


def visible_names(names: Sequence[str], kind: str = "tool") -> list[str]:
    """P2-3 visibility-as-policy: names the policy denies are not shown.

    Used to narrow shim generation only, so a denied tool is absent from the
    agent's PATH, not merely refused when called. Skill listings are
    deliberately not filtered here: the policy manifest has no skill kind
    (KINDS is command/host/credential/tool), the only skill list this daemon
    renders is the operator-facing Slack picker, and the backend CLI
    enumerates its own skills inside the turn -- hiding a name from the
    picker would not remove the skill from the agent, it would only stop
    the operator from picking it. Observe mode does not hide anything yet
    (it logs via `gate`)."""
    if policy_mode() != "enforce":
        return list(names)
    from claude_on_the_fly import settings

    block = settings.operator("policy")
    if not block or set(block) <= {"mode"}:
        return list(names)
    # Parse first (an `entires:` typo must raise, not read as no manifest),
    # and a defaults-only manifest hides too: `default: deny` with no
    # entries denies every name, which the old entries check skipped.
    policy = parse_policy_block(block)
    if not block.get("entries") and "default" not in block and "defaults" not in block:
        return list(names)

    # Defaults the operator actually declared. The legacy per-kind defaults
    # (command: deny) must not hide every shim the moment any manifest
    # exists; only an explicit deny entry, or a declared deny default,
    # hides a name.
    declared: dict[str, Verdict] = {}
    if "default" in block:
        declared = {
            k: _manifest_default(block["default"], "policy.default") for k in KINDS
        }
    for k, value in (block.get("defaults") or {}).items():
        declared[k] = _manifest_default(value, f"policy.defaults.{k}")

    def denied(name: str) -> bool:
        # A shimmed CLI is both a tool and a command: a deny written against
        # either kind must hide it. Checking only the caller's kind left a
        # command-deny visible as a tool shim (and vice versa).
        for check_kind in {kind, "tool", "command"}:
            subject: Any = [name] if check_kind == "command" else name
            decision = policy.decide(check_kind, subject)
            if decision.verdict is not Verdict.DENY:
                continue
            if decision.entry is not None or declared.get(check_kind) is Verdict.DENY:
                return True
        return False

    return [name for name in names if not denied(name)]

"""Runtime tool-permission approvals: config, and what each backend can offer.

`approvals.py` already owns the general machinery for asking an operator a
question and remembering the answer. This module owns the *permission* case: the
settings that switch it on, and the fact that the three backends cannot offer the
same thing.

**The asymmetry is the whole design constraint.** Measured, not assumed:

- claude native accepts `--permission-prompt-tool`, and calls it for exactly the
  calls it would otherwise have prompted a human about. cotf forwards the
  question and classifies nothing.
- claude under pty ignores that flag and draws its own terminal dialog instead,
  but announces it through a `Notification` hook, so the question is still
  claude's and still forwardable.
- codex asks, but never a human, and never in time. `codex exec` overrides
  `approval_policy` to `never` whatever you pass (measured: request `untrusted`,
  get `never`). Set `approvals_reviewer` and approvals do happen -- the
  `PermissionRequest` hook fires carrying codex's own wording -- but the reviewer
  is a model (`auto_review` and `guardian_subagent` both spawn a guardian
  subagent; `user` is inert under exec), that hook is observe-only (`block`,
  `denied` and `approved` were all ignored and the command ran), and it fires
  25ms *after* `PreToolUse`, the only hook that can block. So the gate has to sit
  where codex has not yet formed an opinion, which is why cotf decides for itself
  here and merely relays for claude. That decision is `worth_asking` below, and it
  is a convenience filter rather than a boundary -- see its docstring.

**Why `bypassPermissions` is refused rather than warned about.** Under it, claude
asks nothing, so the prompt tool is never called: measured at zero invocations.
An operator who sets `mode: ask` and leaves the CLI on bypass would get a daemon
that reports approvals as enabled and gates nothing. Same for `dontAsk`. A
config that quietly means the opposite of what it says is worse than a refusal.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shlex
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from aiohttp.abc import AbstractAccessLogger

from claude_on_the_fly import settings
from claude_on_the_fly.approvals import ApprovalBroker, ApprovalRequest
from claude_on_the_fly.cotf_approve import TOKEN_ENV, TOKEN_HEADER
from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls

logger = logging.getLogger(__name__)

# `off` does not request tool approvals.
MODES = ("off", "ask")

# --permission-mode values that are coherent with `ask`. `plan` is absent because
# its interaction with a gate has never been measured, and `bypassPermissions`
# and `dontAsk` are absent because both were measured at zero prompts, which
# would make the whole feature a no-op.
CLAUDE_MODES = ("default", "acceptEdits", "manual", "auto")

# Modes that silence the CLI entirely. Named separately from "not in
# CLAUDE_MODES" so the error can say *why* they are refused rather than just
# listing what is allowed.
SILENT_CLAUDE_MODES = ("bypassPermissions", "dontAsk")

DEFAULT_TTL_SECONDS = 1800.0
DEFAULT_TIMEOUT_SECONDS = 300.0


class ConfigError(ValueError):
    """The operator's `permissions:` block cannot be honoured as written."""


@dataclass(frozen=True)
class Permissions:
    """Resolved `permissions:` config.

    :param mode: "off" or "ask".
    :param claude_mode: --permission-mode for the claude backends under "ask".
    :param ttl_seconds: how long one approval lasts.
    :param timeout_seconds: how long the operator has to answer.
    """

    mode: str = "off"
    claude_mode: str = "default"
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS

    @property
    def enabled(self) -> bool:
        return self.mode == "ask"


def _mode(value: object) -> str:
    """Normalise the `mode:` value, accepting YAML's boolean reading of `off`.

    An operator writing a bare `off` gets `False` from the YAML loader, and
    refusing that would be pedantry about quoting. `on`/`true` is refused rather
    than read as `ask`, because "enabled" is not one of the two names and
    guessing which one they meant is how a security feature ends up in a state
    nobody chose.
    """
    if value is False:
        return "off"
    if value is True:
        raise ConfigError(
            "`mode: on` is not a mode. Write `ask` to enable approvals, or "
            '`"off"` to disable them.'
        )
    if not isinstance(value, str):
        raise ConfigError(f"`mode` must be one of {list(MODES)}, got {value!r}")
    lowered = value.strip().lower()
    if lowered not in MODES:
        raise ConfigError(f"`mode: {value}` is not one of {list(MODES)}")
    return lowered


def _claude_mode(value: object) -> str:
    if not isinstance(value, str):
        raise ConfigError(
            f"`claude_mode` must be one of {list(CLAUDE_MODES)}, got {value!r}"
        )
    stripped = value.strip()
    if stripped in SILENT_CLAUDE_MODES:
        raise ConfigError(
            f"`claude_mode: {stripped}` never prompts for anything, so pairing it "
            "with `mode: ask` would report approvals as on while gating nothing. "
            f'Use one of {list(CLAUDE_MODES)}, or set `mode: "off"`.'
        )
    if stripped not in CLAUDE_MODES:
        raise ConfigError(
            f"`claude_mode: {stripped}` is not recognised; expected one of "
            f"{list(CLAUDE_MODES)}"
        )
    return stripped


def _seconds(section: dict[str, object], key: str, fallback: float) -> float:
    value = section.get(key)
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ConfigError(f"`{key}` must be a number of seconds, got {value!r}")
    try:
        seconds = float(value)
    except OverflowError:
        raise ConfigError(f"`{key}` is too large, got {value!r}") from None
    if not math.isfinite(seconds) or seconds <= 0 or seconds > 30 * 86400:
        raise ConfigError(
            f"`{key}` must be finite, greater than zero, and at most "
            f"{30 * 86400} seconds, got {value!r}"
        )
    return seconds


def parse(section: dict[str, object]) -> Permissions:
    """Build a Permissions from one `permissions:` mapping. Raises ConfigError.

    Validation is strict on purpose: every field here either widens what the
    agent may do without asking, or decides whether anyone is asked at all.
    """
    mode = _mode(section.get("mode", "off"))
    claude_mode = _claude_mode(section.get("claude_mode", "default"))
    return Permissions(
        mode=mode,
        claude_mode=claude_mode,
        ttl_seconds=_seconds(section, "ttl_seconds", DEFAULT_TTL_SECONDS),
        timeout_seconds=_seconds(section, "timeout_seconds", DEFAULT_TIMEOUT_SECONDS),
    )


# The mode a chat turn started with. configured() runs at every spawn, and a
# turn can spawn more than once (a retry, a compaction). Pinned, an edit to
# permissions.mode mid-turn cannot hand one turn the approval flags without the
# approval endpoint, or the reverse. Unset outside a turn: the file decides.
_TURN_MODE: ContextVar[str | None] = ContextVar("cotf_permissions_turn", default=None)


def pin_turn(mode: str) -> Token[str | None]:
    """Hold `mode` for the rest of this turn. Reset with the token."""
    return _TURN_MODE.set(mode)


def reset_turn(token: Token[str | None]) -> None:
    _TURN_MODE.reset(token)


def configured() -> Permissions:
    """Resolved permissions config: the operator's file over bundled defaults.

    A semantically broken block (a mode typo, a negative TTL) is a security
    setting the operator wrote and the daemon cannot honour. Under
    `security.strict_config: enforce` (the default) that raises
    `SettingsError`: silently degrading to `off` is exactly how a typo used
    to switch approvals off while the config still said `ask`. Only under
    `warn` does it fall back to the bundled defaults (`off`), loudly.
    """
    merged = {**settings.bundled("permissions"), **settings.operator("permissions")}
    # Every field is live, mode included: the daemon writes the approval
    # artifacts at every start and starts a chat's service on its first ask
    # turn. Inside a turn, the mode it started with holds.
    pinned = _TURN_MODE.get()
    if pinned is not None:
        merged["mode"] = pinned
    try:
        return parse(merged)
    except ConfigError as exc:
        if settings.strict_config() == "enforce":
            raise settings.SettingsError(
                f"permissions: the `permissions:` block of "
                f"{settings.operator_settings()} is unusable ({exc}); refusing "
                "to degrade to approvals OFF. Fix the block, or set "
                "security.strict_config: warn to degrade instead."
            ) from exc
        logger.error(
            "permissions: ignoring the `permissions:` block of %s (%s); approvals "
            "are OFF and tool calls are not gated",
            settings.operator_settings(),
            exc,
        )
        return Permissions()


def check() -> None:
    """Report the resolved permission posture once, at startup.

    Separate from `configured()` because the loaders run at first use, which is a
    long way from the edit that broke them, and because an operator who switched
    approvals on deserves one line confirming it took effect.
    """
    resolved = configured()
    if not resolved.enabled:
        logger.info("permissions: approvals off; tool calls are not gated")
        return
    logger.warning(
        "permissions: approvals ON (claude_mode=%s, grant %.0fs, answer window "
        "%.0fs). Cron and the job queue stay ungated.",
        resolved.claude_mode,
        resolved.ttl_seconds,
        resolved.timeout_seconds,
    )
    if resolved.claude_mode == "auto":
        logger.warning(
            "permissions: claude_mode=auto delegates the decision to a model, not "
            "to you. Measured on sonnet 5 it approved sudo, a write into /etc, "
            "chmod -R 777, find -delete and ls ~/.ssh without asking once."
        )


# --------------------------------------------------------------------------
# Turning a tool call into a question
# --------------------------------------------------------------------------

# How much of a tool's own input an operator is shown. Tool input is entirely
# agent-authored -- unlike an egress CONNECT, where the proxy observed the host
# itself -- so this is attacker-shaped text by default and needs a bound. The cap
# is announced when it bites, because a silent truncation is how an operator ends
# up approving the half of a command they were not shown.
DETAIL_LIMIT = 400

# Characters that make a shell command more than one command. Any of them and the
# argv-prefix reasoning below stops holding, so the call is never granted by
# program name and is never auto-allowed. `$` alone is absent on purpose: `$(`
# is caught by the paren, while plain `$VAR` in `cat "$f"` is ordinary usage and
# excluding it would empty the allowlist of anything real.
_SHELL_OPERATORS = frozenset("|&;()<>`\n\r")

# Programs that only read. A grant for one of these is worth handing out because
# the tap it saves is real and the capability it confers is small. Deliberately
# short: every addition is a program an operator stops seeing.
_READ_ONLY_PROGRAMS = frozenset(
    {"ls", "cat", "head", "tail", "wc", "pwd", "echo", "grep", "jq", "file", "stat"}
)

# git is two tools wearing one name. These subcommands report; the rest can
# rewrite history, move refs, or run a pager of the repo's choosing.
_READ_ONLY_GIT = frozenset({"status", "log", "diff", "show", "describe"})

# Tools whose input names a path to be written.
_WRITE_TOOLS = frozenset({"Write", "Edit", "NotebookEdit", "apply_patch"})

# Tools whose input names a URL.
_FETCH_TOOLS = frozenset({"WebFetch", "WebSearch"})


@dataclass(frozen=True)
class ToolCall:
    """One tool invocation an agent wants to make.

    :param name: the tool name as the backend reports it, e.g. "Bash".
    :param input: the tool's own arguments. Agent-authored; never trusted.
    :param tool_use_id: the backend's id for this call, when it supplies one.
    """

    name: str
    input: dict[str, object] = field(default_factory=dict)
    tool_use_id: str = ""

    def text(self, key: str) -> str:
        """One input field as a string, or "" when absent or not a string."""
        value = self.input.get(key)
        return value if isinstance(value, str) else ""


def _flatten(text: str, *, mark_edges: bool = True) -> str:
    """One line of printable text, with line structure made visible.

    Newlines are structural in every frontend this reaches, so an agent that
    puts them in a command or a file body could otherwise draw extra lines
    into the operator's approval card -- a fake verdict line underneath the
    real one is the obvious use. Collapsing them to spaces (the old shape)
    was safe but lossy in exactly the place the operator is deciding:
    ``echo a\\nb`` (a literal backslash-n), ``echo a<newline>b`` (two
    commands), and ``echo a b`` all rendered alike. So an actual line break
    becomes a visible ``⏎``, a tab ``⇥``, and runs of spaces keep their
    length (a quoted ``"a  b"`` is not ``"a b"``); the literal two
    characters ``\\n`` stay ``\\n`` and cannot be confused with either.
    Leading/trailing whitespace is marked rather than trimmed for the same
    reason. Controls and bidi/format characters go through
    ``strip_controls`` (Trojan-Source reordering has no place on a card),
    plus the Unicode line/paragraph separators it leaves, which some
    renderers break lines on. Markdown escaping is the frontend's job and
    happens after this.
    """
    text = text.replace("\u2028", "\n").replace("\u2029", "\n")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = strip_controls(text)
    # Other Unicode spaces render as an ordinary space (or nothing) while
    # splitting words for some parsers; make them visible too.
    text = re.sub(r"[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]", "␣", text)
    text = text.replace("\t", "⇥").replace("\n", "⏎")
    if mark_edges and text != text.strip(" "):
        # Mark, do not trim: leading spaces are indentation the operator
        # should see counted, and a trailing space can be load-bearing in
        # a quoted argument. One marker per edge, count in the run itself.
        text = text.replace(" ", "␣", len(text) - len(text.lstrip(" ")))
        trailing = len(text) - len(text.rstrip(" "))
        if trailing:
            text = text[:-trailing] + "␣" * trailing
    return text


def _flat_masked(text: str) -> str:
    """Card text: strip, mask, then flatten -- in that order.

    Masking must see the raw line structure (a PEM block's body is
    only recognisable across its newlines) and the rejoined token an
    escape sequence split, so it runs before `_flatten` turns breaks
    into visible markers. The grant digest still binds the complete
    unmasked call (see `subject_for`); only the card is masked, so an
    operator approving a command that carries a credential does not
    publish that credential into the chat thread for its retention.
    """
    return _flatten(mask_secrets(strip_controls(text))[0])


def _digest(payload: object) -> str:
    """SHA-256 of `payload` as canonical JSON: the identity a grant binds to.

    Canonical (sorted keys, tight separators) so the same call re-asked with
    its arguments in a different order still hits the grant, while any change
    to a value -- file content, URL query, an unknown tool's argument --
    misses it. `default=str` keeps an unserialisable value from raising
    here. A pathologically nested input (JSON parsed from a request body can
    be thousands deep) makes the encoder raise RecursionError; that must
    degrade to a digest of a bounded repr, not crash the gate -- and the
    repr of a deep structure is itself depth-limited by the same stack, so
    it is taken defensively too.
    """
    try:
        canonical = json.dumps(
            payload,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            default=str,
        )
    except (RecursionError, ValueError, TypeError):
        try:
            canonical = repr(payload)[:8192]
        except RecursionError:
            canonical = f"<{type(payload).__name__}: too deeply nested>"
    return hashlib.sha256(canonical.encode("utf-8", "backslashreplace")).hexdigest()


# How much of a grant digest a card shows. Enough to tell two truncated calls
# apart and to match the card against the grant log; the full digest stays in
# the subject, which is the key itself.
DIGEST_PREFIX = 12


def _capped(text: str, digest: str = "") -> str:
    """`text` bounded to DETAIL_LIMIT, head *and* tail, saying so when cut.

    Head-only truncation hid the end of a command, which is where a second
    command, a redirect, or the real target sits (``echo ok; <400 chars of
    padding>; rm -rf x`` read as ``echo ok; ...``). Keeping both ends makes
    the common padding attack visible; the marker names the total length
    and, when the caller has one, the grant digest's prefix: the grant binds
    the *complete* call, so a truncated card must say which exact whole the
    tap covers.
    """
    if len(text) <= DETAIL_LIMIT:
        return text
    bound = f", grant binds full text sha256:{digest[:DIGEST_PREFIX]}" if digest else ""
    marker = f" … [cut, {len(text)} chars total{bound}] … "
    keep = max(0, DETAIL_LIMIT - len(marker))
    head = keep * 2 // 3
    tail = keep - head
    return f"{text[:head]}{marker}{text[len(text) - tail :] if tail else ''}"


def _head_tail(text: str, limit: int = 160) -> str:
    """A flattened, secret-masked snippet of `text`, for payload fields."""
    flat = _flat_masked(text)
    if len(flat) <= limit:
        return flat
    marker = f" … [{len(flat)} chars] … "
    keep = max(0, limit - len(marker))
    head = keep * 2 // 3
    tail = keep - head
    return f"{flat[:head]}{marker}{flat[len(flat) - tail :] if tail else ''}"


def _segments(command: str) -> list[str] | None:
    """argv of a command that is exactly one simple command, else None.

    None means "do not reason about this by program name": either it contains
    shell control characters, or it does not lex at all. Both are cases where the
    first word stops predicting what runs.
    """
    if any(char in _SHELL_OPERATORS for char in command):
        return None
    try:
        argv = shlex.split(command)
    except ValueError:
        return None
    return argv or None


def _bash_subject(call: ToolCall) -> str:
    """Grant scope for a shell command: its complete input, exactly.

    A program-only grant would let approval for one invocation of `chmod`,
    `git`, or another command silently cover a materially different invocation
    later in the turn. The whole input is digested -- not just the `command`
    string -- because the other fields change what runs too (`run_in_background`
    detaches it, a `timeout` bounds it), and because a non-string `command`
    read through `text()` collapses every such call to the same empty string:
    approving one malformed call must not approve the next, different one.
    The raw values are digested rather than a canonicalised argv or a
    flattened rendering, because both of those collapse distinctions the
    shell does not: `echo "a  b"; x` and `echo "a b"; x` flatten to the same
    string and run differently. Exactness costs a re-ask when only spacing
    changed; that is the recoverable direction.
    """
    return f"bash-exact:{_digest({'tool': call.name, 'input': call.input})}"


def _write_subject(call: ToolCall, workspace: Path) -> str:
    """Grant scope for a write: where, *and* exactly what lands there.

    The readable half distinguishes inside the workspace from outside, and
    escapes get the absolute path rather than one shared "outside" bucket: a
    single bucket would mean approving one write to ~/.zshrc also authorises
    the next write to ~/.ssh/config. The digest half binds the whole input --
    path, content, old/new strings -- because a path-only grant let the agent
    spend the TTL rewriting the approved file with content nobody saw.
    """
    digest = _digest({"tool": call.name, "input": call.input})
    path_text = call.text("file_path") or call.text("notebook_path")
    if not path_text:
        return f"write:<no path>#{digest}"
    target = Path(path_text)
    try:
        relative = target.resolve().relative_to(workspace.resolve())
    except (ValueError, OSError):
        return f"write-outside:{target}#{digest}"
    return f"write:{relative}#{digest}"


def subject_for(call: ToolCall, workspace: Path) -> str:
    """The grant key for `call`: the precise scope an approval would cover.

    Derived here, from the payload the backend handed us, and never from anything
    the agent wrote *about* its own call. An agent under injection controls its
    tool input, so it can influence what it asks for; it must not be able to
    influence how narrowly the answer is remembered.

    Every shape binds the complete call, not a summary of it. The readable
    prefix (path, host, tool name) is for the operator and the log; the digest
    after it is the identity, so changing the content, the URL past the host,
    or any argument of an unrecognised tool misses the standing grant and asks
    again instead of reusing an approval given for something else.
    """
    if call.name == "Bash":
        return _bash_subject(call)
    if call.name in _WRITE_TOOLS:
        # apply_patch carries the patch in `command`; the claude tools use
        # `file_path`. Same question either way: what is being written, and
        # where. The digest binds the complete input either way, so a second
        # field riding beside `command` cannot change the call under a grant
        # minted for the first spelling of it.
        if call.name == "apply_patch":
            digest = _digest({"tool": call.name, "input": call.input})
            return f"patch-exact:{digest}"
        return _write_subject(call, workspace)
    if call.name in _FETCH_TOOLS:
        host = urlsplit(call.text("url")).hostname or "<no host>"
        digest = _digest({"tool": call.name, "input": call.input})
        return f"fetch:{host}#{digest}"
    digest = _digest({"tool": call.name, "input": call.input})
    return f"tool:{call.name}#{digest}"


def _subject_digest(subject: str) -> str:
    """The digest half of a subject, for cards that must name what they bind."""
    _, _, tail = subject.rpartition("#")
    if tail and tail != subject:
        return tail
    _, _, tail = subject.rpartition(":")
    return tail if tail != subject else ""


def _call_text(call: ToolCall) -> str:
    """The one field of `call` that says what it would actually do.

    Per tool shape, because a bare tool name is not a decision an operator
    can make: a Bash call is its command, a write is its path, a fetch is
    its URL, a search is its query (WebSearch carries no `url`; reading one
    left its card blank, so the operator approved a search they never saw).
    Unknown tools fall back to the whole input rather than to nothing.
    """
    if call.name == "Bash":
        if "command" in call.input and not isinstance(call.input["command"], str):
            return f"<command: {type(call.input['command']).__name__}, not a string>"
        return _flat_masked(call.text("command"))
    if call.name in _WRITE_TOOLS:
        return _flat_masked(
            call.text("file_path") or call.text("notebook_path") or call.text("command")
        )
    if call.name == "WebSearch":
        query = _flat_masked(call.text("query"))
        domains = call.input.get("allowed_domains")
        if isinstance(domains, list) and domains:
            shown = ", ".join(_flat_masked(str(d)) for d in domains[:5])
            query = f"{query} (allowed_domains: {shown})" if query else shown
        return query
    if call.name in _FETCH_TOOLS:
        return _flat_masked(call.text("url"))
    if call.input:
        try:
            return _flat_masked(str(call.input))
        except RecursionError:
            return "<input too deeply nested to display>"
    return ""


# Input fields that carry the payload of a write rather than its address.
_WRITE_PAYLOAD_FIELDS = ("content", "new_string", "new_source", "command")


def _payload_note(call: ToolCall, digest: str) -> str:
    """What lands in the file, head and tail, or "" when there is none.

    A bare path plus a char count asked the operator to approve content
    they could not see at all: the first and last lines of a Write (or the
    old/new pair of an Edit) are where a payload declares itself -- a
    shebang, an appended second script, a swapped URL at the end. Snippets
    are flattened with visible line markers and bounded; the digest prefix
    names the complete input the grant binds when a snippet was cut.
    """
    if call.name not in _WRITE_TOOLS or call.name == "apply_patch":
        return ""
    bound = f", sha256:{digest[:DIGEST_PREFIX]}" if digest else ""
    if call.name == "Edit" and (call.text("old_string") or call.text("new_string")):
        old, new = call.text("old_string"), call.text("new_string")
        return (
            f"(replaces {len(old)} chars: {_head_tail(old, 120)!r} "
            f"with {len(new)} chars: {_head_tail(new, 160)!r}{bound})"
        )
    for field_name in _WRITE_PAYLOAD_FIELDS:
        value = call.text(field_name)
        if value:
            return (
                f"({field_name}: {len(value)} chars: {_head_tail(value, 200)!r}{bound})"
            )
        if field_name in call.input and call.input[field_name] is not None:
            return f"({field_name}: {type(call.input[field_name]).__name__}, not a string{bound})"
    return ""


# Two-label public suffixes common enough that eTLD+1 is three labels.
# Not the full PSL (that is a data file, not a constant); the point is that
# `login.example.co.uk` emphasises `example.co.uk`, not `co.uk`, and an
# unlisted suffix degrades to last-two-labels, never to nothing.
_SECOND_LEVEL_SUFFIXES = frozenset(
    {
        "co.uk",
        "org.uk",
        "ac.uk",
        "gov.uk",
        "co.jp",
        "or.jp",
        "ne.jp",
        "co.kr",
        "com.au",
        "net.au",
        "org.au",
        "com.br",
        "com.cn",
        "com.tw",
        "com.hk",
        "com.sg",
        "co.in",
        "com.mx",
        "co.nz",
        "co.za",
        "com.ar",
        "com.co",
        "com.pl",
        "com.tr",
        "co.il",
        "com.vn",
        "com.my",
        "com.ph",
        "com.ng",
        "com.pk",
        "com.bd",
        "com.np",
        "com.kh",
        "com.mm",
        "co.id",
        "co.th",
        "com.eg",
        "com.sa",
        "com.ua",
        "com.pe",
        "com.ve",
        "com.cl",
    }
)


def _registrable_domain(host: str) -> str:
    """The eTLD+1 of `host` -- the part that identifies who is being called.

    `secure.login.example.com.evil.example` is a call to evil.example; a
    card that leads with the full host (or the URL, where the eye stops at
    the familiar substring) invites approving the wrong party. IP literals
    and single labels are their own registrable domain.
    """
    host = host.rstrip(".").lower()
    labels = [label for label in host.split(".") if label]
    if len(labels) <= 2 or all(label.isdigit() for label in labels):
        return host
    if ".".join(labels[-2:]) in _SECOND_LEVEL_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _host_note(call: ToolCall) -> str:
    """`host **registrable**` lead-in for a fetch, or "" for other tools."""
    if call.name != "WebFetch":
        return ""
    parsed = urlsplit(call.text("url"))
    host = parsed.hostname or ""
    if not host:
        return "host **<no host in URL>**"
    registrable = _registrable_domain(host)
    note = f"host **{_flatten(registrable)}**"
    if host.lower().rstrip(".") != registrable:
        note += f" (full host {_flatten(host)})"
    if any(ord(ch) > 127 for ch in host):
        try:
            note += f" (punycode {host.encode('idna').decode('ascii')})"
        except (UnicodeError, ValueError):
            note += " (non-ASCII host)"
    if parsed.username or parsed.password:
        # `https://github.com@evil.example/` -- the userinfo is the decoy,
        # the host after the @ is the destination. Say so; never show the
        # password half.
        note += (
            " (URL carries userinfo before the @; the host above is the destination)"
        )
    return note


def scope_for(call: ToolCall, digest: str = "") -> str:
    """What a grant covers, spelled out, in the same shape a pty dialog's scope has.

    Deliberately not `subject_for`. A subject is a stable digest so the grant key
    cannot be confused with display text. This carries the arguments for the
    operator and logs, capped like every other agent-authored string and saying
    so -- with the digest prefix -- when the cap cuts, because the grant binds
    the complete call whether or not the card could show it.
    """
    # Derive the digest when the caller did not supply one, so a truncated
    # scope always names what the grant binds (brokerd calls this bare).
    digest = digest or _subject_digest(subject_for(call, Path(".")))
    body = _capped(mask_secrets(_call_text(call))[0], digest)
    return f"{call.name.lower()}:{body}" if body else ""


def detail_for(call: ToolCall, *, asked_by: str, digest: str = "") -> str:
    """Operator-facing description of `call`. Flattened and capped; not escaped.

    :param asked_by: who raised the question. "claude" when the CLI's own
        permission system did and cotf is only forwarding it, "cotf" when cotf
        decided this was worth interrupting for. The two mean different things
        about how much thought went into the question, so the operator sees which.
    :param digest: the grant digest this card would bind, shown (as a prefix)
        whenever the card cannot show the whole call: a truncation, or a write
        whose content is bound but not displayed.
    """
    digest = digest or _subject_digest(subject_for(call, Path(".")))
    body = _call_text(call)
    described = _flat_masked(call.text("description"))
    # The tool name and who asked used to be a prefix here. They moved to the card's
    # headline (`origin`), because repeating them in front of the command pushed the
    # command itself off the first line on a phone -- and the command is the one
    # thing the operator is actually deciding about. The one lead-in kept is
    # the fetch host: for a URL the destination *is* the decision, and it is
    # the part a long path/query pushes off the visible line.
    parts: list[str] = []
    host_note = _host_note(call)
    if host_note:
        parts.append(host_note + " —")
    if call.name == "WebSearch" and body:
        parts.append("query:")
    if body:
        parts.append(_capped(body, digest))
    note = _payload_note(call, digest)
    if note:
        parts.append(note)
    if described:
        described = mask_secrets(described)[0]
        # The description is agent-authored prose about its own call. Bare
        # parentheses let it read as cotf's own summary ("(safe cleanup)");
        # labelling it keeps the operator from mistaking the pitch for the
        # judgement.
        parts.append(f"(agent says: {_capped(described, digest)})")
    return " ".join(parts) or f"{asked_by} asked: {call.name}"


# Headline budget: a tool name is agent/backend-shaped text and a 500-char
# one pushes the actual question off the card (and some frontends reject
# the block outright, turning the ask into a silent deny).
HEADLINE_LIMIT = 96


def origin_label(tool: str, asked_by: str) -> str:
    """The card's headline suffix: which tool, and who escalated it.

    "asked by claude" is worth a card's width because it means the CLI's own
    permission system raised this and cotf is forwarding it verbatim. "asked by
    cotf" is not: cotf is the thing showing you the card, so naming it says nothing
    the operator did not already know. Only the informative half is printed.
    Flattened (a tool name carrying a newline/bidi must not draw its own
    headline) and length-capped.
    """
    name = _flat_masked(tool)[:64].strip() or "tool"
    if len(_flat_masked(tool)) > 64:
        name = name[:63] + "…"
    if asked_by == SOURCE_COTF:
        label = name
    else:
        label = f"{name}, asked by {_flat_masked(asked_by)[:32]}"
    return label[:HEADLINE_LIMIT]


def _ttl_note(ttl_seconds: float) -> str:
    """Exact grant lifetime for the card body.

    Frontends render the footer TTL rounded to whole minutes, so a 90s
    grant reads "2 min" and a 30s grant "0 min" -- the operator approves a
    lifetime they were not shown. The exact seconds ride in the detail,
    where no rounding happens, with the reuse scope stated beside them.
    """
    ttl = float(ttl_seconds)
    shown = f"{ttl:.0f}" if ttl == int(ttl) else f"{ttl:g}"
    return f"(grant TTL exactly {shown}s, reusable only for this exact call)"


def request_for(
    call: ToolCall,
    workspace: Path,
    *,
    asked_by: str,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
) -> ApprovalRequest:
    """The ApprovalRequest an operator will be shown for `call`."""
    subject = subject_for(call, workspace)
    digest = _subject_digest(subject)
    return ApprovalRequest(
        kind="tool",
        subject=subject,
        detail=(
            detail_for(call, asked_by=asked_by, digest=digest)
            + " "
            + _ttl_note(ttl_seconds)
        ),
        ttl_seconds=ttl_seconds,
        origin=origin_label(call.name, asked_by),
        scope=scope_for(call, digest),
    )


# --------------------------------------------------------------------------
# Deciding what is worth asking about (codex only)
# --------------------------------------------------------------------------


# Path roots a read-only program must not touch unasked, beyond the
# credential stores `policy.is_sensitive_path` already names: the whole of
# ~/.config (not just the per-tool stores under it), the agent CLIs' own
# state, and the system account databases. `cat ~/.ssh/id_rsa` is a read;
# it is not a read an operator should learn about from the transcript.
_SENSITIVE_EXTRA_ROOTS = (
    "~/.config",
    "~/.claude",
    "~/.codex",
    "/etc/passwd",
    "/etc/shadow",
    "/etc/sudoers",
    "/etc/sudoers.d",
)

# Substrings that mark a sensitive path however it was spelled ($HOME/.ssh,
# a quoted fragment, an unexpanded variable). Over-inclusive on purpose: the
# cost is one prompt.
_SENSITIVE_MARKERS = (
    "/.ssh/",
    "/.ssh",
    "/.gnupg/",
    "/.aws/",
    "/.config/",
    "/.claude/",
    "/.codex/",
    "/etc/passwd",
    "/etc/shadow",
    "/etc/sudoers",
)

# git flags that turn a reporting subcommand into a write or an exec, however
# read-only the subcommand name sounds: `--output` writes the report to a
# file, `--ext-diff`/`--textconv` run a driver of the repo's choosing, and
# `--open-files-in-pager` hands paths to a pager command.
_GIT_WRITE_FLAGS = ("--output", "--ext-diff", "--textconv", "--open-files-in-pager")


def _path_candidates(argv: list[str]) -> list[str]:
    """Argv tokens that could name a path (mirrors policy._path_arguments)."""
    paths = []
    for token in argv:
        if token.startswith("-") and "=" in token:
            paths.append(token.split("=", 1)[1])
        elif not token.startswith("-"):
            paths.append(token)
    return paths


def _touches_sensitive_path(argv: list[str], workspace: Path | None) -> bool:
    """True if any argument names a credential store or account database."""
    from claude_on_the_fly import policy

    for candidate in _path_candidates(argv):
        expanded = candidate.replace("${HOME}", "~").replace("$HOME", "~")
        if any(marker in expanded for marker in _SENSITIVE_MARKERS):
            return True
        if policy.is_sensitive_path(expanded, workspace=workspace):
            return True
        target = Path(expanded).expanduser()
        if not target.is_absolute():
            target = (workspace or Path.cwd()) / target
        try:
            resolved = target.resolve(strict=False)
        except (OSError, RuntimeError):
            return True
        for root in _SENSITIVE_EXTRA_ROOTS:
            try:
                root_path = Path(root).expanduser().resolve(strict=False)
            except (OSError, RuntimeError):
                return True
            if resolved == root_path or root_path in resolved.parents:
                return True
    return False


def worth_asking(call: ToolCall, workspace: Path | None = None) -> bool:
    """True if `call` should reach the operator. Used for codex and nothing else.

    **This is a convenience filter, not a security boundary, and it must never be
    described as one.** It answers "would interrupting a human here be worth their
    attention", so that a turn of `ls` and `git status` does not cost twenty taps.
    It is defeated by anything that makes the first word stop predicting what
    runs, which is why `_segments` refuses compound commands outright rather than
    trying to parse them. The command broker's separate positive allowlist blocks
    the bundled `gh api` route by default; provider-side token scope remains the
    defense for semantics this approval convenience filter does not model.

    The boundary is elsewhere and unchanged: the seatbelt profile, the CONNECT
    proxy, and the credential broker. Every one of them holds whether this
    function is right or wrong.

    Unknown tools and unparseable commands return True. Costing an operator a tap
    is recoverable; not asking is not.

    Three spellings that used to slip the filter are asked about: a program
    named by path (`./cat`, `/tmp/ls` -- the basename is the attacker's to
    choose, so any `/` in argv[0] asks), a read-only program pointed at a
    sensitive path (`cat ~/.ssh/id_rsa`, judged by
    `policy.is_sensitive_path` plus the roots above), and a read-only git
    subcommand carrying a writing/exec flag (`git log --output=f`).
    """
    if call.name != "Bash":
        return True
    argv = _segments(call.text("command"))
    if argv is None:
        return True
    if "/" in argv[0]:
        return True
    program = argv[0]
    if program == "git":
        if not (len(argv) > 1 and argv[1] in _READ_ONLY_GIT):
            return True
        if any(
            token == flag or token.startswith(flag + "=")
            for token in argv[2:]
            for flag in _GIT_WRITE_FLAGS
        ):
            return True
    elif program not in _READ_ONLY_PROGRAMS:
        return True
    elif program == "file" and any(
        token in ("-C", "--compile") or token.startswith("--compile=")
        for token in argv[1:]
    ):
        # `file -C` compiles a magic database: a write wearing a reader's name.
        return True
    return _touches_sensitive_path(argv[1:], workspace)


def taint_refusal(call: ToolCall, workspace: Path) -> str | None:
    """Execution-risk taint verdict for a Bash call, or None to proceed.

    Content that arrived from outside (a clone, a download, an attachment)
    is data, not instructions: running it needs a path+digest approval, not
    a tool-call tap. The registry decides by mode -- `enforce` returns the
    refusal reason, `warn` logs and returns None, `off` returns None -- so
    this is a pure relay of `TaintRegistry.check_execution` over every argv
    the command string parses to, compound commands included.
    """
    if call.name != "Bash":
        return None
    command = call.text("command")
    if not command:
        return None
    from claude_on_the_fly.taint import TaintRegistry

    registry = TaintRegistry()
    argvs: list[list[str]] = []
    single = _segments(command)
    if single is not None:
        argvs.append(single)
    else:
        for chunk in re.split(r"[|&;()<>`\n\r]+", command):
            try:
                argv = shlex.split(chunk)
            except ValueError:
                # The split cuts inside quotes, so `./x.sh "a;b"` leaves
                # `./x.sh "a`, which does not lex. Skipping it let bash run
                # ./x.sh unchecked; refusing it would refuse most quoted
                # commands. Splitting at quotes too only adds words to check.
                argv = [word for word in re.split(r"[\s'\"]+", chunk) if word]
            if argv:
                argvs.append(argv)
    for argv in argvs:
        reason = registry.check_execution(argv, cwd=workspace)
        if reason is not None:
            return reason
    return None


# --------------------------------------------------------------------------
# The loopback service the backends ask
# --------------------------------------------------------------------------

# Where a decision request lands. One path, one verb: every backend asks the same
# question and the service decides who filtered it.
DECIDE_PATH = "/decide"

# Where a pty session reports that claude has drawn a dialog. Separate from
# /decide because nothing is waiting on the reply: the answer goes back as
# keystrokes, out of band.
NOTIFY_PATH = "/notify"

# Largest decide/notify body accepted. Explicit, and tighter than
# aiohttp's 1 MiB default: a decision request is a tool name plus its
# input, and 512 KiB already covers a very large single tool call.
# Anything bigger is refused by the framework before JSON parsing, so
# an unauthenticated prober cannot pin memory with an unbounded body
# the handler would only reject after reading. A legitimate call over
# the cap fails closed (the shim sees the refusal and the call is
# denied), never open.
MAX_REQUEST_BYTES = 512 * 1024

# Who raised the question, which decides whether cotf filters it.
#
#   "claude"  the CLI's own permission system did, and it only calls out for the
#             calls it would have prompted a human about. Forward all of them.
#   "cotf"    nothing asked; cotf is interposing. `worth_asking` filters first,
#             or a turn of `ls` and `git status` costs twenty taps.
SOURCE_CLAUDE = "claude"
SOURCE_COTF = "cotf"


def _token_matches(supplied: str, expected: str) -> bool:
    """Constant-time token comparison that cannot raise on odd input.

    `hmac.compare_digest` on `str` raises TypeError for non-ASCII, and a
    header is attacker-shaped bytes decoded latin-1: one `é` in the token
    header turned a refusal into a 500. Comparing encoded bytes refuses
    instead. `backslashreplace` keeps lone surrogates (a JSON string can
    carry one) from raising on encode, identically on both sides.
    """
    return bool(supplied) and hmac.compare_digest(
        supplied.encode("utf-8", "backslashreplace"),
        expected.encode("utf-8", "backslashreplace"),
    )


class _RedactingAccessLogger(AbstractAccessLogger):
    """aiohttp access log with any token-shaped path segment cut out.

    The token no longer rides in URLs this service publishes, but a stale
    client (or a prober) can still put one there, and the default access
    line would write it to the daemon log verbatim.
    """

    def log(self, request, response, time):  # type: ignore[no-untyped-def,override]
        path = request.path_qs
        segments = [seg for seg in path.split("/") if seg]
        if len(segments) >= 2 and segments[-1] in ("decide", "notify"):
            path = "/<redacted>/" + segments[-1]
        self.logger.info(
            '%s "%s %s" %d %.3fs',
            request.remote,
            request.method,
            path,
            response.status,
            time,
        )


@dataclass
class PermissionService:
    """Answers "may the agent make this tool call" over loopback, per session.

    Per session rather than daemon-wide for the same two reasons `SessionEgress`
    is: a grant must not leak between chats, and the prompt has to land in the
    conversation that caused it.

    Deliberately not an MCP server. MCP framing lives in the shim the backends
    actually spawn, because a hook cannot speak MCP at all and would have needed a
    second door anyway. One HTTP endpoint, two shim modes.

    **Every request must carry this session's token.** The port is loopback, but
    loopback is shared: any local process -- another session's agent, a web page
    probing 127.0.0.1, anything that can guess or scan a port -- could otherwise
    POST a forged `source: claude` decision request, pre-fetch a grant by asking
    about a call before the agent makes it, or spam /notify into typing at a pty
    pane. The token is generated per service (so per session), never written to
    a file, and never logged; it reaches the shim through the spawn environment
    (see `agent_env`). It does not hide from the session's own
    agent, whose environment carries it -- the same posture as the command
    broker's per-turn token. What it closes is everyone else.
    """

    broker: ApprovalBroker
    workspace: Path
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    label: str = ""
    # repr=False: a dataclass repr in a log or traceback must not become the
    # leak. Generated here, per instance, so a restarted session's old token
    # is worthless and one chat's token cannot ask in another chat.
    _token: str = field(default_factory=lambda: secrets.token_urlsafe(32), repr=False)
    # Every decision this service was asked for, ever. Load-bearing rather than
    # telemetry: codex silently skips an untrusted hook and runs the command
    # anyway, so a turn that made tool calls and asked nothing is the signature of
    # a gate that is not attached. Nothing else can see that.
    requests_seen: int = 0
    # The tmux session claude-pty was told to use, or "" for backends that have no
    # pane. Set by the daemon, never by anything the agent can reach: it decides
    # where a keystroke lands.
    tmux_session: str = ""
    # Sends a plain notice to the conversation this service belongs to. Optional so
    # a service can be built without a frontend (tests, probes), and used only for
    # the failures an operator cannot otherwise see: an ERROR in a log file is no
    # use to someone watching a spinner on a phone.
    notify: Callable[[str], Awaitable[None]] | None = None
    # Privsep: brokerd client for approval_decide precheck/record.
    # Policy/grant判定 and grant state live in brokerd; the operator
    # question (Slack/Telegram card via self.broker) stays here, and
    # its answer is recorded back. None = legacy in-process decision.
    brokerd_client: Any = field(default=None, repr=False)
    # Identity this service's grants are bound to, forwarded to brokerd so
    # a grant recorded for one session/workspace/sender cannot be replayed
    # by another. Set by the orchestrator per turn; empty = unknown.
    session_id: str = ""
    sender_id: str = ""
    _relays: set = field(default_factory=set, repr=False)
    _relay_task: Any = field(default=None, repr=False)
    _relay_pending: bool = field(default=False, repr=False)
    _relay_active: bool = field(default=False, repr=False)
    _decide_times: Any = field(default_factory=deque, repr=False)
    _decide_inflight: Any = field(default_factory=dict, repr=False)
    _last_notice: Any = field(default_factory=dict, repr=False)
    _runner: object = field(default=None, repr=False)
    _port: int | None = field(default=None, repr=False)

    @property
    def port(self) -> int:
        if self._port is None:
            raise RuntimeError("permission service not started")
        return self._port

    def update_timing(self, *, ttl_seconds: float, timeout_seconds: float) -> None:
        """Apply live-reloaded timing to subsequent requests in this session."""
        self.ttl_seconds = ttl_seconds
        self.broker.update_timeout(timeout_seconds)

    def rotate_token(self) -> None:
        """Mint a fresh per-turn token; the previous turn's stops working.

        Called by the orchestrator at turn start (the new value reaches the
        spawn through `agent_env`) and paired with `revoke_token` at turn
        end, so a token leaked into a transcript, a file, or a surviving
        child process cannot ask for approvals between turns -- the same
        per-turn posture as the command broker's token.
        """
        self._token = secrets.token_urlsafe(32)

    def revoke_token(self) -> None:
        """Invalidate the current token without issuing a usable one."""
        self._token = secrets.token_urlsafe(32)

    # Decide requests per minute per session before refusing locally.
    # Generous against a real turn's tool-call rate, tight against a
    # flood: the check runs BEFORE the brokerd precheck so a burst cannot
    # spend brokerd/operator attention to earn its refusal.
    DECIDE_RATE_LIMIT = 120
    DECIDE_RATE_WINDOW_S = 60.0

    def _rate_limited(self) -> bool:
        now = time.monotonic()
        times = self._decide_times
        while times and now - times[0] >= self.DECIDE_RATE_WINDOW_S:
            times.popleft()
        if len(times) >= self.DECIDE_RATE_LIMIT:
            return True
        times.append(now)
        return False

    @property
    def base_url(self) -> str:
        """Loopback base the spawn plumbing appends DECIDE_PATH/NOTIFY_PATH to.

        No token in the URL: URLs end up in logs, error messages and process
        listings in ways a header does not, and the access log was writing
        the published form verbatim. The token travels as its own env var
        (`agent_env`, COTF_APPROVE_TOKEN) and the shim sends it as a header;
        the sandbox passthrough must name that variable for the shim inside
        the jail to receive it.
        """
        return f"http://127.0.0.1:{self.port}"

    def agent_env(self) -> dict[str, str]:
        """Spawn env for this service: endpoints plus the token as its own var.

        The only delivery form: endpoints token-free, token as its own
        variable. The values are secrets-adjacent: hand them to the spawn,
        never log them.
        """
        from claude_on_the_fly import cotf_approve

        root = f"http://127.0.0.1:{self.port}"
        return {
            cotf_approve.ENDPOINT_ENV: root + DECIDE_PATH,
            cotf_approve.NOTIFY_ENV: root + NOTIFY_PATH,
            TOKEN_ENV: self._token,
        }

    def _authorized(self, request: object) -> bool:
        """True when `request` carries this session's token in the header.

        Header only: the path form (`/<token>/decide`) is no longer routed,
        so a token cannot arrive in a URL this service then logs. The
        comparison is constant-time over bytes (a non-ASCII guess refuses
        rather than raising) and the supplied value is never logged -- a
        wrong-token log line that prints the guess teaches an attacker
        nothing, but one that prints the *expected* value would end the game.
        """
        from aiohttp import web

        assert isinstance(request, web.Request)
        supplied = request.headers.get(TOKEN_HEADER, "")
        return _token_matches(supplied, self._token)

    def _refuse_unauthorized(self, request: object, path: str) -> object:
        """403 for a request without this session's token. Logged, always.

        A silent refusal would make a broken shim indistinguishable from an
        operator who keeps saying no; a loud one with no token material in it
        is the record that separates "wiring broke" from "someone is probing".
        """
        from aiohttp import web

        logger.warning(
            "permissions[%s]: refused unauthenticated %s request (missing or "
            "wrong session token)",
            self.label,
            path,
        )
        return web.json_response(
            {"behavior": "deny", "message": "unauthorized"}, status=403
        )

    async def _brokerd_approval(
        self,
        call: ToolCall,
        source: str,
        *,
        phase: str,
        granted: bool | None = None,
        ask_nonce: str | None = None,
    ) -> dict | None:
        """One approval_decide op; None when brokerd cannot be reached."""
        client: Any = self.brokerd_client
        if client is None:
            return None
        kwargs: dict[str, Any] = {
            "tool_use_id": call.tool_use_id,
            "source": source,
            "workspace": self.workspace,
            "phase": phase,
            "granted": granted,
            "ttl_seconds": self.ttl_seconds,
            "ask_nonce": ask_nonce,
        }
        # Grant identity: pass session/workspace/sender so brokerd can bind
        # a grant to who asked, where. A brokerd client that predates the
        # fields simply does not receive them (signature-checked, so an
        # old client is tolerated rather than failing every decision);
        # fail-closed binding is brokerd's side once it accepts them.
        import inspect

        try:
            params = inspect.signature(client.approval_decide).parameters
        except (TypeError, ValueError):
            params = {}
        accepts_kwargs = any(
            param.kind is inspect.Parameter.VAR_KEYWORD for param in params.values()
        )
        for key, value in (
            ("session_id", self.session_id),
            ("sender_id", self.sender_id),
            ("workspace_id", str(self.workspace)),
        ):
            if value and (accepts_kwargs or key in params):
                kwargs[key] = value
        try:
            return await asyncio.to_thread(
                client.approval_decide,  # type: ignore[attr-defined]
                call.name,
                call.input,
                **kwargs,
            )
        except Exception:
            logger.exception(
                "permissions[%s]: brokerd approval_decide %s failed",
                self.label,
                phase,
            )
            return None

    async def decide(self, call: ToolCall, source: str) -> tuple[bool, str]:
        """(allowed, message), joining an identical in-flight question.

        A concurrent duplicate of a call already being decided is a joiner,
        not a new question: it must not spend decide-rate budget (the
        global approval budget already exempts joiners; charging them here
        denied duplicates of a question the operator was already answering,
        and in privsep mode minted a second brokerd pending ask for one
        card). Joiners await the leader's exact verdict. Source is part of
        the key: a `cotf` call below the ask threshold must never answer a
        `claude`-sourced call that was escalated.
        """
        self.requests_seen += 1
        key = (source, subject_for(call, self.workspace))
        existing = self._decide_inflight.get(key)
        if existing is not None:
            return await asyncio.shield(existing)
        if self._rate_limited():
            logger.warning(
                "permissions[%s]: deny %s (decide rate limit, before brokerd)",
                self.label,
                call.name,
            )
            return False, (
                "Too many approval requests in a short window; denied. "
                "Do not retry it in a burst."
            )
        future: asyncio.Future[tuple[bool, str]] = (
            asyncio.get_running_loop().create_future()
        )
        self._decide_inflight[key] = future
        try:
            result = await self._decide_once(call, source)
        except BaseException:
            if not future.done():
                future.set_result((False, "approval decision failed; denied"))
            raise
        else:
            if not future.done():
                future.set_result(result)
            return result
        finally:
            self._decide_inflight.pop(key, None)

    async def _decide_once(self, call: ToolCall, source: str) -> tuple[bool, str]:
        """One leader decision. See `decide` for the joiner contract."""
        # Taint before the ask filter and before any standing grant: a
        # below-threshold spelling (`./downloaded-script` is asked about,
        # but `python3 ./x.py` under a grant is not) must not become the
        # way outside content executes. Enforce-mode refusal is a denial,
        # not a question -- the approval that clears taint is bound to a
        # path+digest, which this card cannot express.
        refusal = taint_refusal(call, self.workspace)
        if refusal is not None:
            logger.warning(
                "permissions[%s]: deny %s (%s)", self.label, call.name, refusal
            )
            return False, (
                f"{refusal}. Do not retry it; tell the user what you wanted "
                "to run and let them approve that exact content."
            )
        ask_nonce = None
        if self.brokerd_client is not None:
            # Privsep: brokerd makes the policy/grant判定 (taint,
            # standing grant, ask threshold). Only "ask" reaches the
            # operator card here, and the answer is recorded back so
            # the grant lives in brokerd. Brokerd unreachable fails
            # closed rather than degrading to frontend-only grants.
            verdict = await self._brokerd_approval(call, source, phase="precheck")
            if verdict is None:
                return False, (
                    "The approval broker (brokerd) is unavailable; denied. "
                    "Do not retry it."
                )
            if verdict.get("behavior") == "allow":
                return True, str(verdict.get("message") or "approved")
            if verdict.get("behavior") != "ask":
                return False, str(verdict.get("message") or "denied by approval policy")
            ask_nonce = verdict.get("ask_nonce")
            if not ask_nonce:
                return False, "approval broker issued no ask nonce; denied."
        elif source == SOURCE_COTF and not worth_asking(call, self.workspace):
            logger.debug(
                "permissions[%s]: %s not worth asking about", self.label, call.name
            )
            return True, "below the ask threshold"
        request = request_for(
            call, self.workspace, asked_by=source, ttl_seconds=self.ttl_seconds
        )
        granted = await self.broker.check(request)
        if self.brokerd_client is not None:
            recorded = await self._brokerd_approval(
                call, source, phase="record", granted=granted, ask_nonce=ask_nonce
            )
            if granted and (recorded is None or recorded.get("behavior") != "allow"):
                # The operator said yes but brokerd would not record
                # it (taint raced in, brokerd died): fail closed.
                return False, (
                    "Approval could not be recorded with brokerd; denied. "
                    "Do not retry it."
                )
        if granted:
            return True, "approved"
        # Deliberately not "denied by policy": the agent cannot tell the difference
        # between a refusal, a timeout and a rate limit, and guessing which one
        # would put words in the operator's mouth.
        return False, (
            "The operator did not approve this. Do not retry it. Say what you "
            "would need instead, or continue with the rest of the task."
        )

    async def _handle(self, request: object) -> object:
        from aiohttp import web

        assert isinstance(request, web.Request)
        if not self._authorized(request):
            return self._refuse_unauthorized(request, DECIDE_PATH)
        try:
            body = await request.json()
        except web.HTTPRequestEntityTooLarge:
            # Over MAX_REQUEST_BYTES: fail closed with the real status,
            # not a JSON-parse 400 the shim might read as retryable.
            return web.json_response(
                {"behavior": "deny", "message": "request too large"}, status=413
            )
        except Exception:
            return web.json_response({"error": "body must be JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        raw_input = body.get("input")
        call = ToolCall(
            name=str(body.get("tool_name") or ""),
            input=raw_input if isinstance(raw_input, dict) else {},
            tool_use_id=str(body.get("tool_use_id") or ""),
        )
        # Source decides whether cotf filters, so it is validated, not coerced:
        # an unrecognised value is a forged or broken caller, and quietly
        # reading it as either real source would let it pick its own filtering.
        # A *missing* source still reads as cotf (the filtered, recoverable
        # direction) for callers that predate the field.
        raw_source = body.get("source")
        if raw_source in (SOURCE_CLAUDE, SOURCE_COTF):
            source = raw_source
        elif raw_source in (None, ""):
            source = SOURCE_COTF
        else:
            logger.warning(
                "permissions[%s]: refused decision request with unknown source %r",
                self.label,
                raw_source,
            )
            return web.json_response(
                {"behavior": "deny", "message": "unknown source"}, status=403
            )
        if not call.name:
            # Fail closed: an unnamed call cannot be classified, and allowing it
            # would make a malformed request the way around the gate.
            return web.json_response({"behavior": "deny", "message": "no tool_name"})
        allowed, message = await self.decide(call, source)
        return web.json_response(
            {"behavior": "allow" if allowed else "deny", "message": message}
        )

    async def start(self, host: str = "127.0.0.1", port: int = 0) -> int:
        from aiohttp import web

        app = web.Application(client_max_size=MAX_REQUEST_BYTES)
        app.router.add_post(DECIDE_PATH, self._handle)  # ty: ignore[invalid-argument-type]
        app.router.add_post(NOTIFY_PATH, self._handle_notify)  # ty: ignore[invalid-argument-type]
        # No `/{token}/decide` route: a credential in the path is a credential
        # in every access log, proxy log and error message that quotes the
        # URL. The redacting access logger is the belt to that braces, for
        # stale clients that still try the old spelling.
        runner = web.AppRunner(app, access_log_class=_RedactingAccessLogger)
        await runner.setup()
        site = web.TCPSite(runner, host, port)
        await site.start()
        self._runner = runner
        self._port = runner.addresses[0][1]
        logger.info("permissions[%s]: deciding on %s:%d", self.label, host, self._port)
        return self._port

    async def stop(self) -> None:
        from aiohttp import web

        if isinstance(self._runner, web.AppRunner):
            await self._runner.cleanup()
        self._runner = None
        self._port = None

    async def relay_pty_dialog(self) -> bool:
        """Single-flight wrapper: concurrent notifies coalesce into one
        extra relay pass instead of N tasks racing to read/answer the
        same pane (each could type an answer digit)."""
        if self._relay_active:
            self._relay_pending = True
            return False
        self._relay_active = True
        try:
            result = await self._relay_pty_dialog_once()
            while self._relay_pending:
                self._relay_pending = False
                result = await self._relay_pty_dialog_once()
            return result
        finally:
            self._relay_active = False
            self._relay_pending = False

    async def _relay_pty_dialog_once(self) -> bool:
        """Forward the dialog claude is parked on, then type the answer back.

        Returns True when an answer was delivered. An unreadable dialog refuses to
        answer at all rather than proceeding, because the alternative is typing a
        guessed digit into a live session and a wrong digit can install a standing
        allow rule.

        The split of authority: the parsed option list decides the *keystrokes*,
        because their numbering moves between dialog shapes. The dialog body is what
        the operator reads and what the grant is keyed on, since nothing else knows
        what is being asked -- see Dialog for why the transcript cannot help.
        """
        if not self.tmux_session:
            logger.error(
                "permissions[%s]: a pty dialog needs answering but no tmux session "
                "was recorded; leaving it alone",
                self.label,
            )
            return False
        dialog = await read_dialog(self.tmux_session)
        if dialog is None:
            return await self._refuse_unreadable()
        self.requests_seen += 1
        granted = await self.broker.check(
            ApprovalRequest(
                kind="tool",
                subject=dialog.subject,
                detail=dialog.detail + " " + _ttl_note(self.ttl_seconds),
                ttl_seconds=self.ttl_seconds,
                origin=origin_label(dialog.tool, SOURCE_CLAUDE),
                scope=dialog.scope,
            )
        )
        return await answer_dialog(self.tmux_session, dialog, allowed=granted)

    async def _refuse_unreadable(self) -> bool:
        """Refuse a dialog that could not be read, and say so where it will be seen.

        Two causes, and they need different handling rather than one message. A
        missing session means claude-pty took its `script` backend: there is no pane,
        so nothing can be sent and every prompt this session will fail the same way.
        A present session means the prompt did not render as this parser expects,
        which is cotf's problem and is recoverable -- Escape refuses that one call and
        the turn carries on.
        """
        alive, _ = await _tmux(
            "has-session", "-t", self.tmux_session, session=self.tmux_session
        )
        if alive != 0:
            logger.error(
                "permissions[%s]: tmux session %s does not exist, so claude-pty "
                "fell back to its script backend and no permission dialog can "
                "be answered. Install tmux and unset CLAUDE_PTY_NO_TMUX, or set "
                'permissions.mode to "off" for pty runs.',
                self.label,
                self.tmux_session,
            )
            await self._tell_operator(NO_PANE_NOTICE)
            return False
        logger.error(
            "permissions[%s]: could not read the permission dialog in %s; "
            "cancelling it rather than picking one of its options, since guessing a "
            "key could approve something the operator never saw",
            self.label,
            self.tmux_session,
        )
        await self._tell_operator(UNREADABLE_DIALOG_NOTICE)
        return await cancel_dialog(self.tmux_session)

    async def _tell_operator(self, text: str) -> None:
        """Send `text` to this service's conversation. Never raises.

        A frontend failure must not change what happens to the tool call: the
        refusal below this is the safety-relevant half, and losing the notice is
        strictly better than turning a delivery error into an unanswered dialog.
        """
        if self.notify is None:
            return
        now = time.monotonic()
        if now - self._last_notice.get(text, -1e18) < 60.0:
            return  # same notice already sent this minute; coalesce
        self._last_notice[text] = now
        try:
            await self.notify(text)
        except Exception:
            logger.exception(
                "permissions[%s]: could not tell the operator about a dialog it "
                "could not read",
                self.label,
            )

    async def _handle_notify(self, request: object) -> object:
        """A pty session reporting that claude is asking. Answers out of band.

        Returns at once and relays in the background: the hook that posted this is
        not what claude is waiting on -- the dialog is -- so holding the request open
        would only delay the hook without changing anything.
        """
        from aiohttp import web

        assert isinstance(request, web.Request)
        # Authenticated like /decide: an unauthenticated notify is a request to
        # type keystrokes into a live pane, which is exactly the capability a
        # port-scanning local process must not be able to borrow.
        if not self._authorized(request):
            return self._refuse_unauthorized(request, NOTIFY_PATH)
        try:
            body = await request.json()
        except web.HTTPRequestEntityTooLarge:
            # Over MAX_REQUEST_BYTES: fail closed with the real status,
            # not a JSON-parse 400 the shim might read as retryable.
            return web.json_response(
                {"behavior": "deny", "message": "request too large"}, status=413
            )
        except Exception:
            return web.json_response({"error": "body must be JSON"}, status=400)
        if not isinstance(body, dict):
            return web.json_response({"error": "body must be an object"}, status=400)
        if self._relay_task is not None and not self._relay_task.done():
            # A relay is already reading/answering the pane. Coalesce this
            # notify into one follow-up pass rather than spawning a racer;
            # a notify flood therefore costs one task, not N.
            self._relay_pending = True
            return web.json_response({"status": "coalesced"}, status=202)
        task = asyncio.create_task(self.relay_pty_dialog())
        self._relay_task = task
        # Held so the task is not garbage collected mid-relay, and discarded on
        # completion so a long session does not accumulate them.
        self._relays.add(task)
        task.add_done_callback(self._relays.discard)
        return web.json_response({"status": "relaying"}, status=202)


# --------------------------------------------------------------------------
# Wiring a backend up to the service
# --------------------------------------------------------------------------

# Reserved shim name, matching commands.RESERVED_SHIM_NAMES. It shares the command
# broker's shim directory because fs-deny-most.sb re-grants reads there and nowhere
# else under DATA_DIR, so it is the only place a sandboxed agent can exec a
# generated helper from.
SHIM_NAME = "cotf-approve"

# What claude is told to call. MCP namespaces a tool as mcp__<server>__<tool>, and
# claude validates the name at startup and refuses to run if it does not resolve,
# which is the failure mode we want: loud, before any tokens are spent.
MCP_SERVER_NAME = "cotf"
PROMPT_TOOL = f"mcp__{MCP_SERVER_NAME}__approve"

_SHIM_SOURCE = '''#!{interpreter}
"""Generated by claude_on_the_fly.permissions. Do not edit; rewritten at startup."""
import sys

from claude_on_the_fly.cotf_approve import main

raise SystemExit(main())
'''


def shim_path() -> Path:
    from claude_on_the_fly import sandbox

    return sandbox.shim_dir() / SHIM_NAME


def write_shim() -> Path:
    """(Re)generate the approval shim and return its path.

    Generated rather than committed for the same reasons the command shims are:
    the interpreter is resolved at runtime, and no exec bit has to survive a wheel
    build. DATA_DIR is not in the sandbox's write allowlist, so the agent can read
    and exec this but not rewrite it.
    """
    import stat
    import sys

    path = shim_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_SHIM_SOURCE.format(interpreter=sys.executable))
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP)
    return path


def mcp_config_path() -> Path:
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / "approve-mcp.json"


def write_mcp_config() -> Path:
    """The --mcp-config file naming the shim as an MCP server.

    The endpoint is not written in here. It arrives as COTF_APPROVE_URL in the
    spawn environment, which is per session, and baking a port into a file shared
    by every session would point one chat's approvals at another chat's grant
    store.
    """
    import json

    path = mcp_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "mcpServers": {
                    MCP_SERVER_NAME: {
                        "command": str(shim_path()),
                        "args": ["mcp"],
                    }
                }
            }
        ),
    )
    return path


# Built-in agent-side scheduling tools. Every claude process here is
# short-lived -- one process per turn, resumed from the transcript -- so
# an in-process timer dies the moment the turn ends. These tools can
# register a job and list it on later turns, but the turn that must fire
# it is gone by then, so the scheduled work silently never runs. Scheduling
# belongs to the resident cron daemon (claude-cron) instead.
# Override with COTF_DISALLOWED_TOOLS (comma- or space-separated), or set
# it empty to keep the tools.
DEFAULT_DISALLOWED_TOOLS = ("CronCreate", "CronDelete", "CronList", "ScheduleWakeup")


def disallowed_tools_argv() -> list[str]:
    """The --disallowed-tools flag for built-in tools this runtime cannot honor."""
    raw = os.environ.get("COTF_DISALLOWED_TOOLS", " ".join(DEFAULT_DISALLOWED_TOOLS))
    tools = [t for t in re.split(r"[,\s]+", raw.strip()) if t]
    if not tools:
        return []
    return ["--disallowed-tools", ",".join(tools)]


def claude_argv(resolved: Permissions | None = None, *, pty: bool = False) -> list[str]:
    """The claude flags that switch tool permissions on, or none when off.

    Returns the permission mode too, not just the prompt tool, because the two are
    only correct together: under bypassPermissions claude asks nothing and the
    prompt tool is never called, which is why `claude_mode` refuses that value.

    **pty is gated differently.** Interactive claude accepts
    --permission-prompt-tool, resolves it, connects the server, and then never calls
    it: it draws its own terminal dialog instead. So pty gets the permission mode but
    not the prompt tool, and the dialog is relayed through the Notification hook
    instead -- see `relay_pty_dialog`. Handing it the prompt tool as well would only
    start an MCP server nothing ever calls.
    """
    resolved = configured() if resolved is None else resolved
    disallowed = disallowed_tools_argv()
    if resolved.enabled and pty:
        return ["--permission-mode", resolved.claude_mode, *disallowed]
    if not resolved.enabled:
        return ["--permission-mode", "bypassPermissions", *disallowed]
    return [
        "--permission-mode",
        resolved.claude_mode,
        "--mcp-config",
        str(mcp_config_path()),
        "--permission-prompt-tool",
        PROMPT_TOOL,
        *disallowed,
    ]


def codex_argv(resolved: Permissions | None = None) -> list[str]:
    """Always bypass hook trust; add the approval hook when permissions are on.

    Unattended turns cannot answer a hook review dialog. The bypass also keeps
    enabled hooks active under exec, which otherwise silently skips them.
    The inline approval hook merges with the operator's hooks through `-c`.

    The bypass applies to workspace hooks too. Sandbox rules protect host
    execution-control files when the sandbox is enabled.
    """
    resolved = configured() if resolved is None else resolved
    if not resolved.enabled:
        return ["--dangerously-bypass-hook-trust"]
    hook = (
        'hooks.PreToolUse=[{hooks=[{type="command",'
        f'command="{shim_path()} hook",'
        f"timeout={int(resolved.timeout_seconds)}}}]}}]"
    )
    return ["--dangerously-bypass-hook-trust", "-c", hook]


# The claude tools that ask their gate whatever their input, under `default` and
# `manual`. Bash is absent: claude runs read-only commands (`echo`, `cat`, `ls`)
# without asking, so a Bash call that reached no gate proves nothing. WebFetch is
# absent too: claude fetches a built-in list of documentation domains unasked.
_CLAUDE_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "Write", "NotebookEdit"})
# MCP servers cotf itself attaches. Their tools are cotf's plumbing, not calls
# the model makes on the operator's behalf.
_COTF_MCP_PREFIX = "mcp__cotf__"


def _claude_always_asks(name: str, claude_mode: str) -> bool:
    if name.startswith("mcp__"):
        return not name.startswith(_COTF_MCP_PREFIX)
    # acceptEdits applies edits without asking; that is what the mode is for.
    return name in _CLAUDE_EDIT_TOOLS and claude_mode != "acceptEdits"


def gated_tool_calls(
    tool_counts: Mapping[str, int], *, backend: str, claude_mode: str
) -> int:
    """How many of a turn's tool calls must have reached the gate.

    codex sends every call through its hook, so every call counts. claude asks
    only about calls it would have prompted a person for, so counting its reads
    reported a working gate as UNSUPERVISED on every read-only turn. Under
    `auto` claude's own classifier decides, so no call is certain to ask.
    """
    if backend != "claude":
        return sum(tool_counts.values())
    if claude_mode == "auto":
        return 0
    return sum(
        count
        for name, count in tool_counts.items()
        if _claude_always_asks(name, claude_mode)
    )


def warn_if_ungated(tool_calls: int, requests_seen: int, *, backend: str) -> bool:
    """True when a turn used tools but never reached the gate. Logs when it does.

    This is the substitute for a startup self-test, and a better one. codex treats
    an untrusted or crashed PreToolUse hook as no opinion and runs the command, so
    the failure is silent by construction: the operator sees a normal turn and
    believes it was supervised. Probing at startup would cost a model call every
    boot and still only prove the hook worked *then*; counting per turn costs
    nothing and catches it whenever it breaks.

    Not raised, because the turn has already happened by the time this can be
    known. The only useful move left is to say so loudly.
    """
    if tool_calls <= 0 or requests_seen > 0:
        return False
    logger.error(
        "permissions: %s made %d tool call(s) this turn and the approval gate was "
        "never asked. Approvals are enabled, so this turn ran UNSUPERVISED. Check "
        "that the hook or prompt tool is still wired for this backend.",
        backend,
        tool_calls,
    )
    return True


# --------------------------------------------------------------------------
# Reading claude's own permission dialog (pty only)
# --------------------------------------------------------------------------

# The line that separates the dialog's explanation from its option list. Anchored
# on because it is the one string that appears in every shape of this dialog seen
# so far, and because everything before it is prose and everything after it is
# choices.
_DIALOG_QUESTION = "Do you want to proceed?"

# `❯ 1. Yes`, `   3. No`. The marker is stripped first; the digit is what gets
# typed, and it is read rather than assumed because it moves. Two real dialogs put
# No at 3 only because both offered a widen-scope option in the middle; one without
# that option puts No at 2, and a hardcoded 3 would then hit whatever is there.
_OPTION_RE = re.compile(r"^\s*(?:❯\s*)?(\d+)\.\s+(.+?)\s*$")

# A "Yes" that also widens scope for the future -- "Yes, and don't ask again
# for: chmod a+w *", "Yes, and always allow access to probe_ws/". Never a
# candidate: answering one installs a standing rule the operator was not asked
# about. Matched on the joining word rather than the rest of the label, since the
# label is agent-influenced and the apostrophe in "don't" is a curly one.
_WIDENING = re.compile(r"^(yes|no)\b.*\band\b", re.IGNORECASE)

# A dialog header that is only a label for the tool, e.g. "Bash command". Anchored
# and two words wide on purpose: it must not match a header that is the opening of a
# sentence, like "Claude requested permissions to edit".
_HEADER_IS_JUST_A_LABEL = re.compile(r"^\w+ command$")


@dataclass(frozen=True)
class Dialog:
    """claude's own permission prompt, as read off the terminal.

    This is the *only* source for what a pty session is asking about. The obvious
    alternative does not exist: at dialog time claude's transcript contains no
    tool_use record at all (measured -- 12 lines, none of them a tool call, while
    finished transcripts from the same directory hold two). The assistant message is
    written after the permission resolves, not before it, so there is nothing on disk
    to read.

    :param tool: the tool name from the dialog header, e.g. "Bash". "" if unheaded.
    :param body: the whole explanation, flattened. Carries what the call is *and*
        why claude escalated it ("This command requires approval", "which is a
        sensitive file").
    :param command: just the call itself, without the escalation notice. claude
        indents the command deeper than the notice below it, so this is the
        deepest-indented run of the explanation. Display only, like `scope`.
    :param labelled: whether the header was a bare tool label ("Bash command"). Kept
        as a fact read off the pane rather than re-derived from `tool`: "Claude
        command" also matches the label pattern, so rebuilding the header from the
        tool name would call the sensitive-file dialog labelled and prefix its scope
        `claude:`.
    :param yes_key: the digit that approves. Read, never assumed.
    :param no_key: the digit that refuses.
    """

    tool: str
    body: str
    yes_key: str
    no_key: str
    command: str = ""
    labelled: bool = False
    # The whole flattened explanation, before the display cap. The grant
    # subject hashes this, never the capped `body`: hashing the capped text
    # made two dialogs that differ only past the cap the same grant, so
    # approving one approved the other. Display still uses the capped form,
    # whose cut marker carries this text's digest prefix.
    full_body: str = ""
    # The option list as read, (key, label) in pane order. Part of the
    # digest: the same body with renumbered/relabelled options is a
    # different question, and the answer keystrokes are read from it.
    options: tuple[tuple[str, str], ...] = ()

    @property
    def _digest(self) -> str:
        return _digest(
            {
                "tool": self.tool,
                "body": self.full_body or self.body,
                "options": list(self.options),
                "yes": self.yes_key,
                "no": self.no_key,
            }
        )

    @property
    def detail(self) -> str:
        """Card text: the body, capped and secret-masked, digest when cut.

        Masking here is the backstop for a Dialog built any way at
        all; `parse_dialog` already masks the display body before
        flattening, which is what catches multi-line shapes. The
        digest binds the unmasked full body, so two dialogs differing
        only in a credential value are still different grants.
        """
        return _capped(mask_secrets(self.body or self.full_body)[0], self._digest)

    @property
    def scope(self) -> str:
        """What a grant here covers, in the shape the other backends' subjects use.

        `bash:chmod 700 /path` rather than a digest, because a footer reading
        `pty:Bash:f5771755993b` told the operator nothing about scope. Prefixed only
        for a labelled dialog; anything else gets the text alone rather than a
        prefix that would imply a scope syntax it does not have.
        """
        text = mask_secrets(self.command or self.body)[0]
        if not text:
            return ""
        # Cap here as well as at parse time, so a Dialog built any other way
        # cannot put an unbounded, unmarked truncation on a card: when the
        # cap cuts, the marker names the digest the grant actually binds.
        text = _capped(text, self._digest)
        return f"{self.tool.lower()}:{text}" if self.labelled else text

    @property
    def subject(self) -> str:
        """Grant scope: this exact dialog and no other.

        A terminal hard-wraps, so the body cannot be trusted to reproduce a path or a
        command exactly -- one real capture broke a path across two lines. Anything
        derived from it would therefore be an unreliable *identity*, which rules out
        the usual program-level scoping. Hashing the whole thing instead makes a
        grant match only an identical prompt, which costs reuse and cannot
        over-widen. The operator still sees the full text on the card; the digest is
        what ends up in the grant log.
        """
        return f"pty:{self.tool or 'tool'}:{self._digest}"


_DIALOG_FOOTER = re.compile(r"^\s*Esc to cancel\b")


def parse_dialog(pane: str) -> Dialog | None:
    """Read a permission dialog out of a captured tmux pane, or None.

    None means "do not answer this". A dialog whose options cannot be
    resolved unambiguously is one where typing a digit is a guess, and
    guessing into a live session is how an operator's "no" becomes a
    standing allow rule.

    Anchoring: the *last* question line in the pane is the live dialog.
    Everything above it is scrollback, which is agent-shaped text -- a
    command that printed a fake dialog (question, options, footer and all)
    earlier in the turn must not be the one parsed, or the operator is
    shown the fake body while the keystroke lands on the real dialog
    underneath. The question must be the whole line, not a substring of a
    longer one. Options are read only between that question and its
    ``Esc to cancel`` footer when a footer is present, so option-shaped
    lines below the footer cannot renumber the answer; a pane captured
    mid-paint before the footer lands still parses (the blank line ends
    the list), because refusing every footerless capture would park real
    dialogs the older shapes produce.
    """
    lines = pane.splitlines()
    questions = [
        index
        for index, line in enumerate(lines)
        if _flatten(line, mark_edges=False).strip() == _DIALOG_QUESTION
    ]
    if not questions:
        return None
    question = questions[-1]
    footer = next(
        (
            index
            for index in range(question + 1, len(lines))
            if _DIALOG_FOOTER.match(lines[index])
        ),
        len(lines),
    )

    options: dict[str, str] = {}
    last_key = ""
    for line in lines[question + 1 : footer]:
        match = _OPTION_RE.match(line)
        if match is not None:
            last_key = match.group(1)
            if last_key in options:
                # The same digit twice is two different answers to one
                # keystroke. Ambiguous means unanswerable.
                return None
            options[last_key] = _flatten(match.group(2))
            continue
        if not options:
            continue
        # A blank line ends the list. The footer follows one, so this
        # stops before it even when the footer wording changes.
        if not line.strip():
            break
        # Otherwise this is the previous option's label wrapped onto a
        # second line, which the terminal does for a long one: a
        # widen-scope option naming a full path is the common case.
        # Treating it as the end of the list dropped every option after
        # it, so `No` went missing and the whole dialog became
        # unanswerable. Measured on a real pane.
        options[last_key] = (
            f"{options[last_key]} {_flatten(line, mark_edges=False).strip()}"
        )

    yes_keys: list[str] = []
    no_keys: list[str] = []
    for key, label in options.items():
        if _WIDENING.match(label):
            continue
        lowered = label.lower()
        if lowered.startswith("yes"):
            yes_keys.append(key)
        elif lowered.startswith("no"):
            no_keys.append(key)
    if len(yes_keys) != 1 or len(no_keys) != 1:
        return None
    yes_key, no_key = yes_keys[0], no_keys[0]

    # Everything between the dialog's own header and the question, never
    # reaching above the previous dialog's footer/question in scrollback.
    floor = 0
    for index in range(question - 1, -1, -1):
        if _DIALOG_FOOTER.match(lines[index]) or (
            _flatten(lines[index], mark_edges=False).strip() == _DIALOG_QUESTION
        ):
            floor = index + 1
            break
    start = floor
    for index in range(question - 1, floor - 1, -1):
        if set(lines[index].strip()) <= {"─", ""} and lines[index].strip():
            start = index + 1
            break
    explanation = lines[start:question]
    # The header is the dialog's first nonblank line, e.g. " Bash command".
    header_index = next((i for i, line in enumerate(explanation) if line.strip()), None)
    header = (
        _flatten(explanation[header_index], mark_edges=False).strip()
        if header_index is not None
        else ""
    )
    tool = header.split()[0] if header else ""
    # Drop the header only when it is *nothing but* a label, i.e. "Bash
    # command". Any other header carries meaning and is kept.
    labelled = _HEADER_IS_JUST_A_LABEL.match(header) is not None
    said = (
        explanation[header_index + 1 :]
        if labelled and header_index is not None
        else explanation
    )
    full_body = _flatten(
        " ".join(line.strip() for line in said if line.strip()),
        mark_edges=False,
    ).strip()
    dialog = Dialog(
        tool=tool,
        body="",
        command="",
        labelled=labelled,
        yes_key=yes_key,
        no_key=no_key,
        full_body=full_body,
        options=tuple(options.items()),
    )
    # Display body is masked on the raw lines (multi-line shapes
    # intact), then flattened; full_body above stays unmasked for the
    # digest alone and is never rendered when body exists.
    masked_body = _flatten(
        mask_secrets("\n".join(line.strip() for line in said if line.strip()))[
            0
        ].replace("\n", " "),
        mark_edges=False,
    ).strip()
    return Dialog(
        tool=tool,
        body=_capped(masked_body, dialog._digest),
        command=_deepest_indented(said, dialog._digest),
        labelled=labelled,
        yes_key=yes_key,
        no_key=no_key,
        full_body=full_body,
        options=tuple(options.items()),
    )


def _deepest_indented(lines: list[str], digest: str = "") -> str:
    """The most-indented run of `lines`, flattened. "" if there is nothing to take.

    claude draws the command indented under the dialog header and the escalation
    notice back at the header's own level, so indentation is what separates "what
    would run" from "why you are being asked". Measured on both observed Bash shapes,
    single-line and wrapped: the command sits at four columns and
    `This command requires approval` at one.

    Not a split into command-versus-description: claude puts its own one-line
    description at the *same* indent as the command, and a dialog without a
    description is indistinguishable from one whose command wrapped. Cutting the last
    line to drop a description that was not there would truncate the command itself,
    which on a security card is the one error worth avoiding. So the description
    stays, and only the notice goes.
    """
    indents = [len(line) - len(line.lstrip()) for line in lines if line.strip()]
    if not indents:
        return ""
    deepest = max(indents)
    raw = "\n".join(
        line.strip()
        for line in lines
        if line.strip() and len(line) - len(line.lstrip()) == deepest
    )
    return _capped(
        _flatten(
            mask_secrets(raw)[0].replace("\n", " "),
            mark_edges=False,
        ).strip(),
        digest,
    )


# How long to keep re-reading the transcript for the pending tool call, and how
# often. The Notification hook fires the moment the dialog is drawn, which is not
# quite the moment the assistant message reaches disk: a first read found nothing
# where the finished file had it. Short, because claude is parked on the dialog and
# the operator is waiting.
_TRANSCRIPT_WAIT_SECONDS = 5.0
_POLL_INTERVAL_SECONDS = 0.25

# What the agent is told after the operator refuses. Fixed wording on purpose. This
# text is injected into a live session as a user message, so letting an operator
# type it freely would make the approval card a way to prompt the agent.
PTY_DENY_MESSAGE = (
    "The operator declined that action. Do not retry it. Say in one line what you "
    "would need instead, or continue with the rest of the task."
)

# What dismisses a dialog without answering it. Taken from the dialog's own footer
# ("Esc to cancel"), not guessed, and safe precisely because it is the one key that
# can never approve.
_CANCEL_KEY = "Escape"

# Told to the operator when a dialog could not be read. Says what happened to the
# call, because "cotf could not parse it" on its own leaves them wondering whether
# the agent is stuck, waiting on them, or already past it.
UNREADABLE_DIALOG_NOTICE = (
    "claude asked for permission in a form I could not read, so I refused the call "
    "rather than guess an answer. The turn continued. If it should have been "
    "allowed, ask again and I will forward the next prompt."
)

# Told to the operator when there is no pane at all. A different problem with a
# different fix, so it does not share the wording above: nothing in this session
# will ever be answerable until the deployment changes.
NO_PANE_NOTICE = (
    "claude asked for permission but this run has no terminal I can reach, so the "
    "call was refused and every other prompt this session will be too. claude-pty "
    "fell back to its non-tmux backend: install tmux and unset CLAUDE_PTY_NO_TMUX, "
    'or set permissions.mode to "off" for pty runs.'
)


async def _tmux(*args: str, session: str = "") -> tuple[int, str]:
    """Run tmux against `session`'s server and return (returncode, stdout).

    `session` decides which server, which is the whole point: a hosted turn puts
    claude-pty's session on its own server, addressed by TMUX_TMPDIR, and a tmux
    run without it talks to the operator's default server instead. Every probe
    here would then report the dialog missing, so the turn would park on a
    question nobody could read, answer, or cancel.

    Empty, or a session with no run directory, keeps the default server, which is
    where claude-pty puts its session when hosting is off.

    Never raises.
    """
    from claude_on_the_fly import tmux as tmux_mod

    overrides = tmux_mod.session_env(session) if session else {}
    try:
        proc = await asyncio.create_subprocess_exec(
            "tmux",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env={**os.environ, **overrides} if overrides else None,
        )
        out, _err = await proc.communicate()
    except (OSError, ValueError) as exc:
        logger.warning("permissions: tmux %s failed (%s)", args[0], exc)
        return 1, ""
    return proc.returncode or 0, out.decode(errors="replace")


async def capture_pane(session: str) -> str:
    """The visible pane of `session`, or "" when it cannot be read."""
    code, text = await _tmux("capture-pane", "-p", "-t", session, session=session)
    return text if code == 0 else ""


async def read_dialog(session: str) -> Dialog | None:
    """Wait briefly for a readable permission dialog in `session`.

    Polls because the hook fires when claude decides to prompt, which is a moment
    before the prompt has finished painting.
    """
    deadline = _POLL_INTERVAL_SECONDS
    waited = 0.0
    while waited <= _TRANSCRIPT_WAIT_SECONDS:
        dialog = parse_dialog(await capture_pane(session))
        if dialog is not None:
            return dialog
        await asyncio.sleep(deadline)
        waited += deadline
    return None


async def answer_dialog(session: str, dialog: Dialog, *, allowed: bool) -> bool:
    """Type the operator's answer into `session`. True if tmux accepted it.

    A refusal needs the keystroke *and* a follow-up message. Pressing the refuse
    option ends the turn without a final assistant message, so claude's Stop hook
    never fires, no envelope is written, and claude-pty waits until it gives up
    (measured: PTY_EXIT=1 after the full timeout). Injecting a message lets the turn
    end normally -- and is also the only way the reason reaches the model, since a
    keystroke carries no text.
    """
    # Re-read and re-parse immediately before typing. The operator may
    # have taken minutes to answer; in that window the pane can have moved
    # to a *different* dialog (the first timed out, a second call asked),
    # and typing the old digit into the new question approves something
    # nobody was shown. Digest (body + options + keys) must match exactly.
    current = parse_dialog(await capture_pane(session))
    if (
        current is None
        or current._digest != dialog._digest
        or current.yes_key != dialog.yes_key
        or current.no_key != dialog.no_key
    ):
        logger.error(
            "permissions: dialog in %s changed (or vanished) before the "
            "answer was typed; sending nothing",
            session,
        )
        return False
    key = dialog.yes_key if allowed else dialog.no_key
    code, _ = await _tmux("send-keys", "-t", session, key, session=session)
    if code != 0:
        logger.error("permissions: could not answer the dialog in %s", session)
        return False
    if allowed:
        return True
    await _deliver_refusal(session)
    return True


async def _deliver_refusal(session: str) -> None:
    """Type the refusal reason into `session` so the turn can end.

    Shared by the two ways a call gets refused, because both need it for the same
    reason: dismissing the dialog ends the turn without a final assistant message,
    claude's Stop hook never fires, no envelope is written, and claude-pty waits
    until it gives up. A keystroke also carries no text, so this is the only route
    by which the reason reaches the model.
    """
    await asyncio.sleep(_POLL_INTERVAL_SECONDS * 4)
    await _tmux("send-keys", "-t", session, PTY_DENY_MESSAGE, session=session)
    await asyncio.sleep(_POLL_INTERVAL_SECONDS)
    await _tmux("send-keys", "-t", session, "Enter", session=session)


async def cancel_dialog(session: str) -> bool:
    """Refuse a dialog cotf could not read, without picking one of its options.

    The alternative was to leave it alone, which is what used to happen: an ERROR in
    the log and a turn parked on the prompt until someone noticed. Escape is not the
    key-guessing that would be dangerous here -- it is in the dialog's own footer,
    and it cannot approve anything, so an unparseable prompt degrades to a denial
    instead of a dead thread. That also stops the parser being load-bearing: a
    future change to claude's layout costs a refused call, not a hung session.

    Measured on a live pane: Escape dismissed the dialog and left the file
    unmodified, and Escape plus `_deliver_refusal` ended the turn normally (exit 0,
    envelope written, terminal_reason=completed) with the model explaining what it
    would have needed.
    """
    code, _ = await _tmux("send-keys", "-t", session, _CANCEL_KEY, session=session)
    if code != 0:
        logger.error("permissions: could not cancel the dialog in %s", session)
        return False
    await _deliver_refusal(session)
    return True


# tmux session name claude-pty is told to use. Deterministic because the daemon has
# to know which pane to type into, and claude-pty's own default is PID-based
# (`claude-pty-$$`), which the daemon cannot predict.
TMUX_SESSION_PREFIX = "cotf-pty"

# Env var claude-pty reads for its session name.
TMUX_SESSION_ENV = "CLAUDE_PTY_TMUX_SESSION"


def tmux_session_name(platform: str, chat_id: int, session: str) -> str:
    """A pane name unique to one chat's current session, on one frontend.

    Includes the session discriminator so `/new` cannot inherit a pane, and is short
    because tmux session names appear in every `tmux ls` the operator runs.

    `platform` segments the name per daemon, which is what makes the startup sweep
    safe. Every hosted turn now lives on one shared tmux server, so a restarting
    orchestrator reaps by name prefix rather than by the per-run `owner.pid` a
    private server used to carry -- and slack and telegram run as separate
    orchestrators. Without this segment a telegram restart would reap slack's live
    chat panes, killing turns mid-flight.
    """
    return f"{TMUX_SESSION_PREFIX}-{platform}-{chat_id}-{session[:8]}"


def tmux_session_prefix(platform: str) -> str:
    """Every chat pane one orchestrator owns, and no other daemon's.

    The sweep's argument. Built here rather than spelled out at the call site so it
    cannot drift from `tmux_session_name`.
    """
    return f"{TMUX_SESSION_PREFIX}-{platform}-"


def pty_settings_path() -> Path:
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / "approve-pty-settings.json"


def write_pty_settings() -> Path:
    """The --settings file installing the Notification hook claude-pty needs.

    Supplied as an extra settings source rather than written into the operator's own
    ~/.claude/settings.json, which is theirs and which claude-pty already depends on
    for its Stop hook. Verified that both load together: the hook fired and the
    envelope still landed.

    Matched to `permission_prompt` only. The same event also covers idle and
    task-complete notifications, and forwarding those would send the daemon looking
    for a dialog that was never drawn.
    """
    import json

    from claude_on_the_fly.logs import ensure_private_dir, write_private_text

    path = pty_settings_path()
    ensure_private_dir(path.parent)
    write_private_text(
        path,
        json.dumps(
            {
                "hooks": {
                    "Notification": [
                        {
                            "matcher": "permission_prompt",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": f"{shim_path()} notify",
                                    "timeout": 30,
                                }
                            ],
                        }
                    ]
                }
            }
        ),
    )
    return path


def pty_argv(resolved: Permissions | None = None) -> list[str]:
    """The extra claude-pty flags approvals need, or none when off."""
    resolved = configured() if resolved is None else resolved
    if not resolved.enabled:
        return []
    return ["--settings", str(pty_settings_path())]


def pty_env(resolved: Permissions | None = None) -> dict[str, str]:
    """Env forcing claude-pty onto the one backend approvals can use.

    claude-pty chooses tmux only when tmux is on PATH *and* CLAUDE_PTY_NO_TMUX is
    not "1"; otherwise it runs claude under `script`, where there is no addressable
    pane and no dialog can be answered. An operator with that variable exported for
    their own use would otherwise silently lose approvals on every pty turn, and the
    symptom is a turn that stalls to its timeout rather than an error.

    Overriding it here rather than only warning at startup, because the daemon's
    environment can change under a long-running process and this is cheap.
    checks.check_pty_tmux_for_approvals still refuses at boot when tmux is absent,
    which this cannot fix.
    """
    resolved = configured() if resolved is None else resolved
    if not resolved.enabled:
        return {}
    return {"CLAUDE_PTY_NO_TMUX": "0"}

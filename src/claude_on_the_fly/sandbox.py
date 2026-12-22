"""Spawn-time sandboxing for agent subprocesses.

Two independent protections, both gated by `sandbox.mode` (default off):

  off  - inherit the full daemon environment, no wrapper. Current behavior,
         zero change for anyone who hasn't opted in.
  env  - curate the environment: forward only an allowlist to the agent, so a
         leaked-into-daemon API key or platform token never reaches it.
         Cross-platform.
  jail - curated env plus the vendored seatbelt jail (macOS): egress locked to
         loopback, keychain reads denied. Profiles are vendored in seatbelt/, so
         no external install is needed.

The agent reaches approved external services through the loopback broker (see
broker.py); base-urls published by the broker survive curation because they end
in _BASE_URL. The real keys never enter this process's child env.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import stat
import sys
import tempfile
import time
import unicodedata
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar, Token, copy_context
from functools import partial
from pathlib import Path
from typing import TypedDict

from claude_on_the_fly import (
    sandbox_linux,
    sandbox_macos,
    sandbox_routes,
    scratch,
    settings,
)

logger = logging.getLogger(__name__)

# The only environment names forwarded to a sandboxed agent. Mirrors
# agent-seatbelt's clean-env allowlist. Everything else (every *_API_KEY,
# *_TOKEN, SLACK_*, JIRA_*, ...) is dropped by omission, so a new secret added
# later is excluded by default rather than leaking.
_PASSTHROUGH = frozenset(
    {
        "HOME",
        "PATH",
        "SHELL",
        "TERM",
        "LANG",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "SSH_AUTH_SOCK",
        "EDITOR",
        "VISUAL",
    }
)
# XDG_* was a prefix passthrough, which forwarded XDG_RUNTIME_DIR (the
# D-Bus / keyring socket directory the Linux jail tmpfs /run exists to
# hide), XDG_SESSION_* and anything else a desktop session exports. The
# four directory variables tools actually resolve config/cache through
# are named instead; LC_* stays a prefix because locale names are an
# open set and carry no paths or endpoints.
_PASSTHROUGH_XDG = frozenset(
    {
        "XDG_CONFIG_HOME",
        "XDG_DATA_HOME",
        "XDG_CACHE_HOME",
        "XDG_STATE_HOME",
    }
)
_PASSTHROUGH_PREFIXES = ("LC_",)
# base-urls route the agent's SDK at the broker; keys are never passed.
_PASSTHROUGH_SUFFIXES = ("_BASE_URL",)
# Locates the command broker for the generated shims. Not a secret: it is a
# loopback endpoint the agent is meant to reach (see commands.py).
# Loopback endpoints the agent is deliberately handed. COTF_APPROVE_URL is here
# because the approval shim runs inside the sandbox and reads it to find the
# daemon; without the passthrough every gated call would fail closed on a
# missing endpoint, which looks exactly like a denial.
_PASSTHROUGH_ENDPOINTS = frozenset(
    {
        "COTF_CMD_ENDPOINT",
        "COTF_CMD_TOKEN",
        "COTF_APPROVE_URL",
        "COTF_APPROVE_NOTIFY_URL",
        # The approval shim's bearer for the approve endpoint (permissions
        # hook). Scoped to that endpoint like COTF_CMD_TOKEN; without the
        # passthrough the shim cannot authenticate and every gated call
        # fails closed as if denied.
        "COTF_APPROVE_TOKEN",
    }
)
# claude-pty reads this for its tmux session name. The daemon sets it so it knows
# which pane to type an approval into; claude-pty's own default is PID-based and
# therefore unpredictable from outside.
# CLAUDE_PTY_LOCK_WAIT_SEC is here so an operator can raise it; agent_env lowers
# the default below a turn, see _PTY_LOCK_WAIT_SECONDS.
_PASSTHROUGH_PTY = frozenset(
    {
        "CLAUDE_PTY_TMUX_SESSION",
        "CLAUDE_PTY_NO_TMUX",
        "CLAUDE_PTY_LOCK_WAIT_SEC",
    }
)

# How long a spawned claude-pty waits for its startup lock before giving up.
# claude-pty's own default is 600s, which is longer than every turn timeout cotf
# uses, so a lock it cannot take costs the whole turn and explains nothing: the
# turn dies on cotf's timeout while the script is still spinning, and the reason
# never reaches a log. Below a turn instead, the script loses the race on its own
# terms and prints "claude-pty: lock wait timeout after Ns (holder pid=...)",
# which names the holder. Kept generous enough for the contended case it exists
# for: a real hold is released the moment the statusline sidecar appears, ~500ms.
_PTY_LOCK_WAIT_SECONDS = "60"
# claude keeps its own OAuth credential in the login keychain, which jail.sb denies
# by design. That deny cannot be narrowed to one item: seatbelt matches file paths
# and every secret on the machine lives inside one database, so allowing claude's
# credential allows all of them. Measured, with an unrelated item planted to check:
# dropping the deny exposed that item too, and it would expose the broker's own
# cotf-anthropic key -- the agent reading the key the broker exists to hide.
#
# The daemon runs outside the jail, so it can read that one item and pass the agent
# the single value it needs. Same posture fs-allow-reads.sb already takes for the
# other backend, whose own auth.json stays readable because the agent process must
# read it to authenticate.
_CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
# Where the claude CLI keeps the same credential on Linux, under the config dir.
_CLAUDE_CREDENTIALS_FILE = ".credentials.json"


def _claude_oauth_token() -> str | None:
    """The claude CLI's own OAuth access token, or None when there is not one.

    None rather than an exception for every failure shape -- no keychain item, a
    value that is not the JSON the CLI writes, a missing field. A jailed turn
    without this fails with "Not logged in", which is exactly what happened before
    this existed, so an unreadable credential must not take the daemon down.

    Never logged, and never returned anywhere that logs its values: agent_env
    reports variable names and a dropped count, never contents.
    """
    raw = _claude_credential_text()
    if raw is None:
        return None
    try:
        oauth = json.loads(raw)["claudeAiOauth"]
        token = oauth["accessToken"]
    except (json.JSONDecodeError, KeyError, TypeError):
        logger.warning(
            "sandbox: the claude credential is not the shape the claude CLI "
            "writes, so a jailed claude turn will report 'Not logged in'"
        )
        return None
    if not isinstance(token, str) or not token:
        return None
    # Warn rather than withhold: an expired token fails the turn with an auth error
    # naming the cause, where withholding it fails with "Not logged in" and blames
    # the wrong thing. The CLI refreshes the item itself; nothing here can, because
    # a refresh rotates the credential the operator's own CLI is using.
    expires_at = oauth.get("expiresAt")
    if isinstance(expires_at, (int, float)) and expires_at / 1000 < time.time():
        logger.warning(
            "sandbox: the claude credential expired; run any claude command "
            "outside the jail to refresh it, or a jailed turn will fail to "
            "authenticate"
        )
    return token


def _claude_credential_text() -> str | None:
    """The raw credential the claude CLI stored, from wherever this platform keeps it.

    macOS keeps it in the login keychain. Linux keeps it in `.credentials.json`
    under the config dir, which the jail masks because it holds the refresh token
    as well. Read here, outside the jail, only under `jail`: under `env` the CLI
    can still read and refresh its own file, and an env token would shadow a
    credential that refreshes with one that expires.
    """
    from claude_on_the_fly import accounts, broker, envfile

    account = accounts.current()
    if account is not None and (
        account.backend != "claude" or account.mode == "ollama"
    ):
        return None
    # Only a claude turn gets claude's credential, and only under the
    # jail: under `env`/`off` the CLI reads and refreshes its own store,
    # and an env token would shadow a refreshing credential with an
    # expiring one. This check used to exist on the Linux branch only,
    # so a macOS `env` turn still had the keychain read for it.
    if mode() != "jail" or _configured_backend() != "claude":
        return None
    platform = _platform()
    if platform == "linux":
        try:
            return (envfile.claude_config_dir() / _CLAUDE_CREDENTIALS_FILE).read_text()
        except OSError:
            return None
    # The login keychain is a macOS store, and `read_keychain` shells out to
    # `security`, which no other platform has. `broker.has_keychain` now refuses
    # that call too, so this is the outer of two guards rather than the only one
    # -- it stays because it is the one the tests drive, through `_platform`.
    if platform != "darwin":
        return None
    service = _CLAUDE_KEYCHAIN_SERVICE
    if account is not None and account.home is not None:
        profile_path = unicodedata.normalize("NFC", str(account.home))
        suffix = hashlib.sha256(profile_path.encode("utf-8")).hexdigest()[:8]
        service = f"{service}-{suffix}"
    try:
        return broker.read_keychain(service)
    except (KeyError, OSError):
        return None


def claude_pty_startup_is_delegated() -> bool:
    """True when the daemon has to serialize claude-pty's startup itself.

    claude-pty gates claude's supervisor boot with `mkdir <config>/.pty-lock`,
    because two TUIs entering that boot window together leave one hung. The Linux
    jail mounts the config directory read-only, so the mkdir fails and the script
    spins to its timeout. Measured in a container: "mkdir: cannot create
    directory '/root/.claude/.pty-lock': Read-only file system".

    A writable mount over the lock is not the fix. The mkdir then fails with
    EEXIST, and the script's recovery only reclaims a lock whose pid file names a
    dead process, so an always-present directory spins exactly the same way. An
    overlay is not the fix either: a private one per turn makes the lock succeed
    while serializing nothing, which is worse than not locking, and a shared one
    gives two threads a writable directory they can both see.

    So on Linux the daemon takes the escape hatch the script documents,
    CLAUDE_PTY_NO_LOCK=1, and holds the gate itself. Say the narrower guarantee
    out loud: this covers the turns this daemon starts, not a claude the operator
    runs in their own terminal on the same host.
    """
    return mode() == "jail" and _platform() == "linux"


_PROXY_VARS = frozenset(
    {
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)

_MODES = ("off", "env", "jail")

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# codex exports this to every child; a daemon carrying it was started by one.
# Set by cotf on every turn it starts, so a daemon started from inside one
# carries that chat's values: they name another chat's thread and scratch.
_AGENT_CHILD_VARS = frozenset({"CODEX_THREAD_ID", scratch.ENV})


def turn_scoped_keys() -> frozenset[str]:
    """Keys a turn sets for itself: a pane must set or unset each explicitly."""
    return _PROXY_VARS | _PASSTHROUGH_ENDPOINTS | {scratch.ENV}


def _loopback(value: str) -> bool:
    from urllib.parse import urlsplit

    try:
        return urlsplit(value).hostname in _LOOPBACK_HOSTS
    except ValueError:
        return False


def _turn_owned(key: str, value: str) -> bool:
    """Whether an inherited variable belongs to the turn that started us."""
    if key in _PASSTHROUGH_ENDPOINTS or key in _AGENT_CHILD_VARS:
        return True
    if key == "TMPDIR":
        # A jailed macOS turn's own temp directory. The operator's survives.
        return _TURN_TMPDIR_RE.fullmatch(value) is not None
    if key in _PROXY_VARS and key.lower() != "no_proxy":
        # An egress proxy is always loopback; an operator's corporate proxy
        # is not, and must survive.
        return _loopback(value)
    if key.endswith(_PASSTHROUGH_SUFFIXES):
        # A broker capability URL, not a local model such as ollama.
        return _loopback(value) and "/_session/" in value
    return False


def drop_inherited_turn_env(environ: dict[str, str] | None = None) -> list[str]:
    """Remove a turn's per-session variables from a daemon started inside it.

    A daemon restarted from an agent turn inherits that turn's egress proxy,
    command-broker endpoint and token. They die with the old daemon, and the
    restarted one hands them on: on 2026-12-18 a dead HTTPS_PROXY reached cotf's
    tmux server and every later pane hung. Only a process carrying a turn's
    endpoint variables is touched, so a daemon started from an operator shell
    keeps its own proxy settings exactly. Names are logged, never values.
    """
    target = os.environ if environ is None else environ
    if not any(key in target for key in _PASSTHROUGH_ENDPOINTS):
        return []
    dropped = [key for key, value in target.items() if _turn_owned(key, value)]
    for key in dropped:
        del target[key]
    logger.warning(
        "started inside an agent turn; dropped its per-session variables: %s",
        ", ".join(sorted(dropped)),
    )
    return dropped


# Per-session env layered over the allowlist by agent_env(). A ContextVar rather
# than a parameter because the spawn happens deep inside a backend, several calls
# below the orchestrator that knows which session this is; threading it through
# would change every backend's signature. asyncio copies the context when a task
# is created, so a value set in Orchestrator._process reaches that turn's spawn
# and no other. Its whole purpose today is giving each session its own egress
# proxy, so a grant approved for one chat cannot leak into another (see
# orchestrator.SessionEgress).
# Default is None rather than {} because a mutable ContextVar default is shared
# across every context that never calls set() (ruff B039).
_SESSION_ENV: ContextVar[dict[str, str] | None] = ContextVar(
    "cotf_session_env", default=None
)


# The Linux relay's unix sockets for this turn, port -> host socket path. A
# ContextVar for the same reason as _SESSION_ENV: the spawn is several frames
# below the orchestrator, and a per-session value must not reach another session.
# Empty on macOS, where seatbelt reaches the host's loopback directly and there
# is nothing to bridge.
_SESSION_SOCKETS: ContextVar[dict[int, Path] | None] = ContextVar(
    "cotf_session_sockets", default=None
)

# System-prompt files staged for this turn (see stage_system_prompt).
# A ContextVar for the same reason as _SESSION_SOCKETS: the grant
# computation happens deep below the backend that staged the file,
# and one turn's prompt must not be granted into another's jail.
_STAGED_PROMPTS: ContextVar[tuple[Path, ...]] = ContextVar(
    "cotf_staged_prompts", default=()
)


def _staged_prompt_root() -> Path:
    from claude_on_the_fly.agent import DATA_DIR

    return Path(DATA_DIR) / "jail" / "prompts"


def stage_system_prompt(text: str) -> Path:
    """Stage a system prompt in a private per-turn directory.

    The workspace is agent-writable, so a prompt file staged there
    can be swapped by a concurrent or lingering turn between
    staging and the CLI reading it at startup -- the replacement
    becomes the system prompt. Here the file lives under DATA_DIR
    (opaque in the jail, granted back read-only for exactly this
    file via _STAGED_PROMPTS) in a fresh 0700 directory under an
    unpredictable name, created mkstemp/O_EXCL at 0600. The caller
    discards it with discard_staged_prompt after the turn.
    """
    root = _staged_prompt_root()
    root.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        root.chmod(0o700)
    # Sweep staging dirs a killed daemon left behind (a day old is
    # no live turn's prompt); bounded, best-effort.
    cutoff = time.time() - 24 * 60 * 60
    with contextlib.suppress(OSError):
        for stale in root.iterdir():
            with contextlib.suppress(OSError):
                if (
                    stale.is_dir()
                    and not stale.is_symlink()
                    and (stale.stat().st_mtime < cutoff)
                ):
                    shutil.rmtree(stale, ignore_errors=True)
    directory = root / secrets.token_hex(16)
    directory.mkdir(mode=0o700)
    fd, name = tempfile.mkstemp(prefix=".cotf-system-prompt-", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        Path(name).unlink(missing_ok=True)
        with contextlib.suppress(OSError):
            directory.rmdir()
        raise
    path = Path(name)
    _STAGED_PROMPTS.set((*_STAGED_PROMPTS.get(), path))
    return path


def discard_staged_prompt(path: Path) -> None:
    """Remove a staged prompt and its private directory. Never raises."""
    _STAGED_PROMPTS.set(
        tuple(staged for staged in _STAGED_PROMPTS.get() if staged != path)
    )
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning(
            "sandbox: could not remove the staged system prompt %s: %s", path, exc
        )
        return
    # Only the private staging directory this module made: a path
    # staged by an older build (in the workspace) loses just the file.
    with contextlib.suppress(OSError):
        if path.parent.parent == _staged_prompt_root():
            path.parent.rmdir()


def session_env(values: dict[str, str]) -> Token[dict[str, str] | None]:
    """Layer `values` onto agent_env() for this task's turn. Reset with the token."""
    return _SESSION_ENV.set(values)


def has_command_session() -> bool:
    """A daemon-wide endpoint alone does not give this turn a command broker."""
    from claude_on_the_fly import commands

    session = _SESSION_ENV.get() or {}
    return bool(session.get(commands.ENDPOINT_ENV) and session.get(commands.TOKEN_ENV))


class SessionRelay:
    """Per-turn handle for the Linux netns bridge. A no-op on macOS.

    The orchestrator holds one of these across a turn so the platform difference
    stays here rather than in the turn loop: `open_session_relay` decides whether
    anything is needed at all, and `close` is always safe to call.
    """

    def __init__(
        self, relay: object | None, token: Token[dict[int, Path] | None] | None
    ):
        self._relay = relay
        self._token = token

    async def close(self) -> None:
        if self._token is not None:
            _SESSION_SOCKETS.reset(self._token)
        if self._relay is not None:
            await self._relay.stop()  # ty: ignore[unresolved-attribute]


async def open_session_relay(overrides: dict[str, str], key: str) -> SessionRelay:
    """Bridge the host's brokered loopback ports into this turn's namespace.

    Returns an inert handle unless this is a Linux jail. The ports come from the
    same `_loopback_ports` the seatbelt profile uses, computed against the
    overrides the caller is about to publish -- so a per-session egress proxy is
    included, which reading os.environ alone would miss.
    """
    if mode() != "jail" or not _platform().startswith("linux"):
        return SessionRelay(None, None)
    from claude_on_the_fly.agent import DATA_DIR
    from claude_on_the_fly.netns_relay import LoopbackRelay

    env_token = _SESSION_ENV.set(overrides)
    try:
        ports = [int(port) for port in _loopback_ports()]
    finally:
        _SESSION_ENV.reset(env_token)
    if not ports:
        # Nothing to bridge means the agent reaches no host service at all. That
        # is a working jail, not a broken one, but it is never what a deployment
        # wants, so it must not pass silently.
        logger.warning(
            "sandbox: no brokered loopback port for this turn; the agent will "
            "reach no host service from inside the namespace"
        )
        return SessionRelay(None, None)
    relay = LoopbackRelay(DATA_DIR / "relay" / key)
    sockets = await relay.start(ports)
    return SessionRelay(relay, _SESSION_SOCKETS.set(sockets))


def add_session_env(values: dict[str, str]) -> Token[dict[str, str] | None]:
    """Layer `values` onto this turn's existing overrides. Reset with the token."""
    return _SESSION_ENV.set({**(_SESSION_ENV.get() or {}), **values})


def reset_session_env(token: Token[dict[str, str] | None]) -> None:
    _SESSION_ENV.reset(token)


# The sender whose memory directory this turn may write. The memory grant
# used to be the whole MEMORY_DIR tree, so any turn could read and rewrite
# every other sender's profile. It is now `knowledge/` plus
# `users/<sender>/` for the running turn's sender alone.
#
# Wiring contract for the orchestrator (the spawn is several frames below
# the code that knows the sender, the same reason _SESSION_ENV is a
# ContextVar): call `session_sender(sender_id)` before the turn's spawn
# and `reset_session_sender(token)` after, or pass `sender=` to `wrap`.
# Until a caller does either, the grant fails closed to `knowledge/`
# alone -- narrower than before, never wider.
_SESSION_SENDER: ContextVar[str | None] = ContextVar(
    "cotf_session_sender", default=None
)


def session_sender(sender: str | None) -> Token[str | None]:
    """Name this turn's sender for the memory grant. Reset with the token."""
    return _SESSION_SENDER.set(sender)


def reset_session_sender(token: Token[str | None]) -> None:
    _SESSION_SENDER.reset(token)


def _memory_sender(sender: str | None = None) -> str | None:
    """The sender id reduced to one safe path component, or None.

    A sender id is frontend-supplied (a Slack/Telegram user id today,
    but the shape is not this module's to trust): anything with a path
    separator, a dot component, or a control character names no
    directory, and the grant falls back to `knowledge/` alone.
    """
    raw = sender if sender is not None else _SESSION_SENDER.get()
    if not raw:
        return None
    cleaned = raw.strip()
    if (
        not cleaned
        or cleaned in (".", "..")
        or "/" in cleaned
        or "\\" in cleaned
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in cleaned)
    ):
        logger.error(
            "sandbox: sender id %r is not a single path component; "
            "granting knowledge/ memory only",
            raw,
        )
        return None
    return cleaned


def root_jail_error(mode_value: str | None = None) -> str | None:
    """Why a jail must not run as root, or None when it may.

    As euid 0 the shape inverts: bubblewrap's cap handling is the
    privileged path, seatbelt still applies but every file the agent
    writes is root-owned, and a jail escape is a root escape. The daemon
    has no legitimate root deployment -- it holds the operator's
    credentials and spawns an autonomous agent -- so `wrap` and
    `preflight` refuse rather than warn. Doctor surfaces this string as
    an ERROR through the same function. `mode_value` lets doctor judge
    the mode in the env mapping it was handed rather than the live
    settings, which can differ (a TUI modelling a daemon child's env).
    """
    geteuid = getattr(os, "geteuid", None)
    if geteuid is not None and geteuid() == 0 and (mode_value or mode()) == "jail":
        return (
            "sandbox.mode is jail but the daemon runs as root (euid 0); "
            "refusing to spawn a jailed agent as root. Run the daemon as "
            "the operator's own user."
        )
    return None


def doctor_warnings(
    mode_value: str | None = None,
    *,
    broker_only: bool | None = None,
    platform: str | None = None,
) -> list[str]:
    """Sandbox posture warnings for doctor, in operator language.

    The checks layer owns rendering; this owns the facts, so the two
    cannot disagree about what the posture is. Root-in-jail is an error
    (`root_jail_error`), not a warning, and is not repeated here. The
    keyword overrides let doctor judge the env mapping it was handed
    (mode and broker-only value) instead of the live settings.
    """
    warnings: list[str] = []
    if (
        (mode_value or mode()) == "jail"
        and (platform or _platform()) == "darwin"
        and not (broker_only_loopback() if broker_only is None else broker_only)
    ):
        warnings.append(
            "sandbox.broker_only_loopback is off: a jailed turn on macOS "
            "can reach every loopback service on this host, not only the "
            "broker and egress proxy it was handed. New installs seed it "
            "on; set sandbox.broker_only_loopback: true in "
            f"{settings.operator_settings()}."
        )
    return warnings


# Re-exported from sandbox_macos so the seatbelt profile paths and the SBPL slot
# caps have one home. They stay reachable under their old names here because the
# shared layer still reports them: the startup log names the profile in force and
# `_extra_read_paths` defaults to the cap.
_BASE_PROFILE = sandbox_macos._BASE_PROFILE
_DENY_MOST_PROFILE = sandbox_macos._DENY_MOST_PROFILE
_JAIL_PROFILE = sandbox_macos._JAIL_PROFILE
_MAX_EXTRA_PATHS = sandbox_macos._MAX_EXTRA_PATHS
_DEFAULT_LOOPBACK = sandbox_macos._DEFAULT_LOOPBACK
_LOOPBACK_SLOTS = sandbox_macos._LOOPBACK_SLOTS
_TRUTHY = frozenset({"1", "true", "yes", "on"})

# Backend-agnostic sandbox note appended to the system prompt (see
# agent_guidance). env mode only curates the environment, so its note just warns
# that secrets are absent; jail mode enumerates the actual blocked scenarios.
_ENV_GUIDANCE = """## Sandbox

This session runs with a curated environment: API keys and platform tokens are \
not present in your environment, and model/API access is routed through a local \
broker (via *_BASE_URL) so it works without any key from you. Do not expect \
secrets in the environment or try to read them from it."""

_JAIL_GUIDANCE = """## Sandbox

This session runs under {mechanism} with a credential broker. Some \
operations are blocked by policy. A policy block is not a transient error and \
cannot be worked around with chmod, sudo, or retrying: the only fix is an \
operator configuration change. When you hit one, tell the user the specific \
change needed, then continue with whatever you can still do.

Telling a policy block from a real error:
{errors}
- A network call that cannot connect or resolve, an error tagged "[sandbox] ... \
egress policy", or an HTTP 451 means egress policy. For HTTPS the message arrives \
as a proxy/tunnel error whose status line carries the reason, e.g. "403 Forbidden \
by egress policy: host permanently blocked, cannot be approved" — read that line, \
it says which of these happened and whether retrying can ever help.

Reads and writes have different scopes. Do not narrow reads to the write scope: \
refusing a read you are actually permitted to make costs the user real work.
- Reading: {reads}
- Writing: {writes} Writes elsewhere fail.
- Network: {net} Your model/API access is already routed through the broker via \
*_BASE_URL, so it works without any key from you.{git_note}

Attempt an operation you believe is in scope rather than declining in advance. \
If policy blocks it you get a clear error and can report that; declining without \
trying tells the user nothing about what is actually possible.

Your working material is this conversation's workspace and its own transcript. \
Other conversations on this host belong to other people and other tasks, and \
their stored sessions are not part of what you were asked to do. If something \
you need genuinely lives in another conversation, ask for it.

Common blocked scenarios and the remedy to relay to the user:
- Reading a file outside the allowed set (e.g. `cat ~/.aws/credentials`) \
{block_read}. Remedy: the operator adds the path to `sandbox.extra_paths`.
- Writing a file outside the write set {block_write}. Remedy: the operator \
adds the path to `sandbox.write_paths`.
- {net_scenario} Say which host you needed and why, then carry on with what you \
can. Do not retry in a loop, and do not look for another route to the same host.
- The tmux server hosting this turn's pane is not reachable from inside the \
sandbox, and neither are its socket or the staged pane files beside it. That \
is deliberate: the socket controls every hosted session, not just yours. Do \
not try to list, capture, type into or kill tmux sessions; the mirror is the \
operator's view, run outside the sandbox, and needs nothing from you.
{keychain}
- {brokered} A credentialed CLI that is not on that list will fail on its own \
config or token file, because the sandbox denies credential stores. That is \
policy, not a broken install, and the remedy is NOT a read grant: adding the \
credential path would either leave the tool broken or hand its token to this \
session. Remedy to relay: the operator adds the tool to the `commands:` section \
of {settings_path}. Report which command you needed and stop there — do not look \
for the credential yourself, and do not reach the same service by another route \
(a different host, another tool's token, a provider-side integration). Doing that \
launders the boundary rather than respecting it."""


# What `sandbox.egress` does to an external call, as (network line, blocked
# scenario). The guidance is built without knowing whether this session can ask
# anyone: a job never can, and a chat can only when an operator chat is set. So
# `gated` names both outcomes rather than promising a wait that may not happen.
_EGRESS_GUIDANCE = {
    "gated": (
        "External HTTPS goes through the local egress proxy, which gates it by "
        "destination: pre-approved hosts just work. An unknown host pauses while "
        "the operator is asked when this session can ask, and is refused at once "
        "when it cannot.",
        "Reaching an unknown external host either pauses while the operator is "
        "asked, or is refused at once when no one can be asked. A refusal is a 403 "
        'whose status line starts "Forbidden by egress policy" and says why. A '
        "private address the work needs takes the operator's `egress.private_allow`, "
        "plus approval, or `egress.allow` when no one can approve it.",
    ),
    "open": (
        "External HTTPS goes through the local egress proxy, which lets any public "
        "host through without asking. It still refuses private, loopback and "
        "metadata addresses and any host the operator blocked.",
        "Reaching a private, loopback or metadata address, or a host the operator "
        'blocked, fails with a 403 whose status line starts "Forbidden by egress '
        'policy" and says why. Any other public host works. A private address the '
        "work needs takes the operator's `egress.private_allow`.",
    ),
    "off": (
        "This session has no internet access: the egress proxy is off, so an "
        "external call fails to connect or resolve. Only the brokered services "
        "work.",
        "Every external call fails, because this session has no internet. The "
        "remedy is an operator change to `sandbox.egress`.",
    ),
}


# How a policy block actually reads, per platform. Both sets are measured against
# a live jail, not inferred: seatbelt refuses in place, so the path still exists
# and the errno is EPERM; bubblewrap denies by never mounting the path, so the
# read fails as if the file were not there, and a blocked write lands on a
# read-only mount instead. Telling the agent the macOS story on Linux would send
# it hunting for a file it was simply not shown.
_MACOS_ERRORS = """\
- "Operation not permitted" (EPERM) means sandbox policy (the target is outside \
your allowed set).
- "Permission denied" (EACCES) means a genuine file-permission problem, not the \
sandbox."""

_LINUX_ERRORS = """\
- "No such file or directory" for a path you have good reason to think exists \
means sandbox policy: files outside your allowed set are not hidden behind an \
error, they are simply absent from your view of the filesystem. Do not conclude \
the file does not exist on the machine, and do not go looking for it elsewhere.
- "Read-only file system" (EROFS) means sandbox policy: the location is outside \
your write set.
- "Permission denied" (EACCES) on a masked credential means sandbox policy: \
a `.env` file, `~/.claude/.credentials.json`, claude's `history.jsonl` and the \
ssh-agent socket are masked on purpose, and no grant will open them. If a tool \
needs that credential, the remedy is brokering the tool, below. Anywhere else, \
"Permission denied" is a genuine file-permission problem."""

_MACOS_KEYCHAIN = """\
- Reading the keychain (e.g. `security find-generic-password`) is denied, but it \
reports as "The specified item could not be found" rather than "Operation not \
permitted". Do not read that as "the credential does not exist" and do not go \
looking for it elsewhere: the item may well exist and you are simply not \
permitted to see it. You do not need it; credentials are injected by the broker."""

_LINUX_KEYCHAIN = """\
- The desktop credential stores (gnome-keyring, kwallet, anything via libsecret \
or `secret-tool`) are unreachable: they are reached over the D-Bus session bus, \
and this session has no bus. Expect "Cannot autolaunch D-Bus without X11" or a \
connection error rather than a permission error, and do not read it as "no \
credential is stored". You do not need one; credentials are injected by the \
broker."""


class SandboxModeError(RuntimeError):
    """`sandbox.mode` holds a value this build does not implement."""


_FALSY = frozenset({"0", "false", "no", "off"})


def _bool_setting(env_name: str, *, strict_value: bool) -> bool:
    """A boolean sandbox setting, fail-closed on a typo.

    `scope_sessions: treu` used to read as off (not in the truthy set),
    silently un-scoping every session store; `broker_only_loopback: treu`
    read as off, silently leaving all loopback open. An unrecognised value
    now takes the strict reading and logs at ERROR naming the fix.
    """
    raw = settings.lookup(env_name)
    if raw is None or not raw.strip():
        return strict_value
    value = raw.strip().lower()
    if value in _TRUTHY:
        return True
    if value in _FALSY:
        return False
    logger.error(
        "sandbox: %s=%r is not a boolean; taking the strict reading (%s). "
        "Set it to true or false.",
        env_name,
        raw,
        strict_value,
    )
    return strict_value


def broker_only_loopback() -> bool:
    """`sandbox.broker_only_loopback`, strict (on) when unrecognised.

    Unset is off -- that is the documented default posture, not a typo --
    so only a present-but-unparseable value narrows.
    """
    raw = settings.lookup("COTF_SANDBOX_BROKER_ONLY_LOOPBACK")
    if raw is None or not raw.strip():
        return False
    return _bool_setting("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", strict_value=True)


def validated_tmpdir() -> Path:
    """The operator TMPDIR, refused when granting it would grant more.

    Both jails grant writes to TMPDIR. `TMPDIR=/` or a TMPDIR that is $HOME
    or an ancestor of it turns that scratch grant into a home grant. Only an
    explicitly set TMPDIR is validated: the default /tmp is a private tmpfs
    on Linux and /private/tmp on macOS, neither an ancestor of a real home.
    """
    raw = os.environ.get("TMPDIR")
    if not raw:
        return Path(os.path.realpath("/tmp"))
    tmpdir = Path(os.path.realpath(raw))
    home = Path(os.path.realpath(Path.home()))
    if tmpdir == Path("/") or tmpdir == home or home.is_relative_to(tmpdir):
        raise SandboxModeError(
            f"TMPDIR={raw!r} resolves to {tmpdir}, which is / or contains "
            f"the home directory {home}; granting it as scratch space would "
            "grant the home. Point TMPDIR at a dedicated temp directory."
        )
    return tmpdir


# Each jailed macOS turn's temp directory lives here. Linux needs none: its jail
# mounts a private tmpfs on /tmp for every turn.
_TURN_TMP_ROOT = Path("/private/tmp")
_TURN_TMPDIR_RE = re.compile(r"/private/tmp/cotf-[0-9a-f]{12}/?")
_TURN_TMP_NAME_RE = re.compile(r"cotf-[0-9a-f]{12}")
# A directory kept aside by the sweep (used during its own removal) is
# still a turn tmpdir the sweep owns: without this shape in the sweep it
# was kept forever. The random suffix is what a pre-planted fixed aside
# name used to block: rename onto an existing non-empty directory fails,
# so one planted `.cotf-sweep-cotf-<hash>` vetoed that chat's sweep.
_TURN_TMP_ASIDE_RE = re.compile(r"\.cotf-sweep-cotf-[0-9a-f]{12}(?:-[0-9a-f]+)?")
# Written by `ensure_turn_tmpdir` and touched on every turn, like the scratch
# marker: it is how the retention sweep knows when a chat last used its temp
# directory even when the turn wrote nothing else there.
_TURN_TMP_MARKER = ".cotf-turn-tmp"


def turn_tmpdir(workspace: Path) -> Path:
    """The chat's temp directory: /private/tmp/cotf-<12 hex of its workspace>.

    Short on purpose. macOS caps a Unix socket path at 104 bytes, and tmux, ssh
    and others create sockets in TMPDIR; the per-user /var/folders path already
    spends about half of that. Per chat rather than per turn, so a tool's temp
    cache survives between one chat's turns the way it did before.
    """
    digest = hashlib.sha256(os.path.realpath(workspace).encode()).hexdigest()
    return _TURN_TMP_ROOT / f"cotf-{digest[:12]}"


def ensure_turn_tmpdir(workspace: Path) -> Path:
    """Create the chat's temp directory 0700, or refuse one planted for it.

    /private/tmp is writable by every local user, so the name may already be
    taken. A link or a file there would redirect this chat's temp files, and a
    directory another user owns is theirs to read. Our own directory with loose
    permissions is tightened, like the tmux turn files.
    """
    path = turn_tmpdir(workspace)
    with contextlib.suppress(FileExistsError):
        path.mkdir(mode=0o700)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode):
        raise SandboxBoundaryError(
            f"sandbox: {path} exists and is not a directory; refusing to use it "
            "as this chat's TMPDIR. Remove it and retry."
        )
    if info.st_uid != os.getuid():
        raise SandboxBoundaryError(
            f"sandbox: {path} is owned by uid {info.st_uid}, not this daemon; "
            "refusing to use it as this chat's TMPDIR. Remove it and retry."
        )
    if stat.S_IMODE(info.st_mode) != 0o700:
        os.chmod(path, 0o700)
    # Mark this turn's use for the retention sweep. O_NOFOLLOW: a marker
    # planted as a link (the directory is agent-writable inside the jail)
    # would have the daemon touch wherever it points, and a directory or
    # another user's file there is not ours to claim. Refuse, like the
    # directory itself.
    marker = path / _TURN_TMP_MARKER
    try:
        fd = scratch.open_marker(marker, flags=os.O_WRONLY)
    except OSError as exc:
        raise SandboxBoundaryError(
            f"sandbox: {marker} is not a marker this daemon can open ({exc}); "
            f"refusing to use {path} as this chat's TMPDIR. "
            "Remove it and retry."
        ) from exc
    try:
        marker_info = os.fstat(fd)
        if not stat.S_ISREG(marker_info.st_mode) or marker_info.st_uid != os.getuid():
            raise SandboxBoundaryError(
                f"sandbox: {marker} is not a regular file owned by this "
                f"daemon; refusing to use {path} as this chat's TMPDIR. "
                "Remove it and retry."
            )
        os.utime(fd)
    finally:
        os.close(fd)
    return path


def _turn_tmp_tree(entry: Path) -> tuple[float, int]:
    """The latest mtime anywhere in `entry`, links not followed, and its bytes.

    Raises on a directory it cannot list: a tree it cannot see whole is not
    one the sweep may judge old, and `rmtree` would fail partway through it.
    """
    newest = entry.lstat().st_mtime
    total = 0
    stack = [entry]
    while stack:
        here = stack.pop()
        with os.scandir(here) as listing:
            for child in listing:
                info = child.stat(follow_symlinks=False)
                newest = max(newest, info.st_mtime)
                if stat.S_ISREG(info.st_mode):
                    total += info.st_size
                elif stat.S_ISDIR(info.st_mode):
                    stack.append(Path(child.path))
    return newest, total


def _remove_turn_tmpdir(path: Path, info: os.stat_result, cutoff: float) -> bool:
    """Remove one turn temp directory judged unused. Whether it was removed.

    The tree walk took time, and a turn may have started since. So the
    directory is first renamed aside, atomically: a turn that starts after
    that finds no directory and makes a fresh one. Then its age is read
    again. A fresh marker means a turn started between the walk and the
    rename; the directory goes back and stays. If it cannot go back (a new
    turn already made the path), it is kept aside rather than removed:
    nothing a turn has just touched is deleted.
    """
    try:
        # The directory judged old must be the one removed, not a
        # replacement planted meanwhile.
        again = path.lstat()
        if (
            again.st_ino != info.st_ino
            or again.st_dev != info.st_dev
            or again.st_uid != info.st_uid
            or stat.S_IMODE(again.st_mode) != stat.S_IMODE(info.st_mode)
        ):
            logger.warning(
                "sandbox: turn tmpdir sweep skipping %s: "
                "it changed identity while being judged",
                path,
            )
            return False
        match = re.fullmatch(
            r"(?:\.cotf-sweep-)?(cotf-[0-9a-f]{12})(?:-[0-9a-f]+)?", path.name
        )
        base = match.group(1) if match else path.name
        aside = path.with_name(f".cotf-sweep-{base}-{secrets.token_hex(6)}")
        os.rename(path, aside)
    except OSError as exc:
        logger.warning("sandbox: turn tmpdir sweep skipping %s: %s", path, exc)
        return False
    try:
        newest, _bytes = _turn_tmp_tree(aside)
    except OSError as exc:
        newest = time.time()  # unreadable now: treat as fresh, keep it
        logger.warning("sandbox: turn tmpdir sweep cannot re-read %s: %s", aside, exc)
    if newest < cutoff:
        try:
            shutil.rmtree(aside)
            return True
        except OSError as exc:
            logger.warning("sandbox: turn tmpdir sweep skipping %s: %s", path, exc)
    try:
        # rename() would silently replace an empty directory a new turn just
        # made at the path, so an existing path keeps the old one aside.
        if os.path.lexists(path):
            raise FileExistsError(errno.EEXIST, "a new turn made the path", str(path))
        os.rename(aside, path)
    except OSError as exc:
        logger.warning(
            "sandbox: turn tmpdir %s was used during the sweep and is kept "
            "aside at %s: %s",
            path,
            aside,
            exc,
        )
    return False


def sweep_turn_tmpdirs(
    days: int,
    *,
    apply: bool = False,
    stopping: Callable[[], bool] | None = None,
) -> tuple[int, int]:
    """Count (or remove) turn temp directories unused for `days`.

    The macOS half of the scratch retention sweep, which cron runs it
    beside: `/private/tmp/cotf-<hash>` is per chat and kept between turns,
    so without a sweep every chat that ever ran leaves one behind. Mirrors
    `scratch.sweep`'s shape -- (directories, bytes in them), dry-run by
    default, `stopping` honoured between entries.

    Only a directory this daemon could have made is a candidate: the exact
    name shape, a real directory (never a link), owned by this uid, mode
    exactly 0700 (`ensure_turn_tmpdir` tightens anything looser, so a loose
    one is not ours), on the root's own device. Its age is the newest mtime
    in the tree, marker included; a directory from before the marker
    existed is judged by the same tree age, so it is swept once it is
    genuinely old rather than kept forever for lacking a marker. Anything
    else under the root -- other users' directories, other tools' names --
    is left alone. Several installs under one uid share the root, so the
    shortest retention any of them configures is the one that applies.
    """
    if days < 1:
        raise ValueError("Retention days must be positive")
    if _platform() != "darwin":
        return 0, 0
    root = _TURN_TMP_ROOT
    try:
        root_info = root.lstat()
    except FileNotFoundError:
        return 0, 0
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        raise ValueError(
            f"{root} is not a real directory; refusing to sweep through it"
        )
    if apply and not shutil.rmtree.avoids_symlink_attacks:
        raise RuntimeError(
            "shutil.rmtree on this platform follows symlinks; refusing to sweep"
        )
    cutoff = time.time() - days * 86400
    try:
        with os.scandir(root) as listing:
            entries = sorted(listing, key=lambda entry: entry.name)
    except OSError as exc:
        logger.warning("sandbox: turn tmpdir sweep cannot list %s: %s", root, exc)
        return 0, 0
    removed = size = 0
    for entry in entries:
        if stopping and stopping():
            break
        if not (
            _TURN_TMP_NAME_RE.fullmatch(entry.name)
            or _TURN_TMP_ASIDE_RE.fullmatch(entry.name)
        ):
            continue
        path = Path(entry.path)
        try:
            info = entry.stat(follow_symlinks=False)
            if (
                not stat.S_ISDIR(info.st_mode)
                or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700
                or info.st_dev != root_info.st_dev
            ):
                continue
            newest, entry_bytes = _turn_tmp_tree(path)
        except OSError as exc:
            logger.warning("sandbox: turn tmpdir sweep skipping %s: %s", path, exc)
            continue
        if newest >= cutoff:
            continue
        if apply:
            if stopping and stopping():
                break
            if not _remove_turn_tmpdir(path, info, cutoff):
                continue
        removed += 1
        size += entry_bytes
    return removed, size


# The sandbox settings a chat turn or a job started with: (mode, egress). A turn
# spawns more than once (a retry, a compaction), and each spawn decides its
# boundary from these. Pinned, an edit mid-turn cannot give one spawn the jail
# and the next none. Unset outside a turn: the file decides.
_TURN_SETTINGS: ContextVar[tuple[str, str] | None] = ContextVar(
    "cotf_sandbox_turn", default=None
)


class SandboxUnavailable(Exception):
    """A turn's or a job's sandbox services could not be built or verified."""


def pin_turn() -> Token[tuple[str, str] | None]:
    """Hold the current sandbox mode and egress mode for this turn.

    Raises `SandboxModeError` on a broken value, so the turn that would have
    used it is refused rather than run on a guess. Reset with the token.
    """
    try:
        pinned = (_configured_mode(), _configured_egress())
    except settings.SettingsError as exc:
        raise SandboxModeError(f"cannot read the sandbox settings: {exc}") from exc
    return _TURN_SETTINGS.set(pinned)


def reset_turn(token: Token[tuple[str, str] | None]) -> None:
    _TURN_SETTINGS.reset(token)


def mode() -> str:
    """The active dispatch's boundary, falling back to the configured mode."""
    return sandbox_routes.current() or default_mode()


def default_mode() -> str:
    """Resolved `sandbox.mode`: 'off', 'env', or 'jail' (default 'off').

    An unrecognised value raises. This reverses an earlier choice to resolve it
    to 'off' and log an ERROR, on the grounds that refusing to start would turn a
    typo into an outage. That trade is the wrong way round for this setting. Both
    startup gates -- `preflight()` and `verify_denials()` -- return early unless
    the mode is 'jail', so 'off' is the one value that guarantees neither of them
    runs. A misspelled `jial` therefore produced the exact posture the operator
    was trying to avoid, with one log line as the only trace, and the daemon then
    served every turn with the full environment: API keys, tokens, keychain.

    An outage is loud, immediate, and gets fixed. Silently running unsandboxed is
    none of those. An absent key still means 'off', so choosing no sandbox
    deliberately is unaffected -- only a value that was meant to be something
    fails.
    """
    pinned = _TURN_SETTINGS.get()
    if pinned is not None:
        return pinned[0]
    return _configured_mode()


def _configured_mode() -> str:
    """`sandbox.mode` as the file says now. See `default_mode`."""
    # Live: a turn builds the services its mode needs before it spawns
    # (`orchestrator.SandboxServices`), so the file can change between turns.
    configured = settings.value("sandbox.mode", "off")
    raw = "off" if configured is False else str(configured).strip()
    value = raw.lower()
    if value in _MODES:
        return value
    # A commented-out or emptied key reads as "off", the same as an absent one.
    # Only a value somebody meant to be something is an error.
    if not raw:
        return "off"
    raise SandboxModeError(
        f"sandbox.mode={raw!r} is not one of {list(_MODES)}. Fix the value in "
        f"{settings.operator_settings()}, or drop the key to run with no sandbox "
        f"deliberately. Refusing to start rather than serving turns unsandboxed."
    )


def enabled() -> bool:
    return mode() != "off"


_EGRESS_MODES = ("gated", "open", "off")


def egress_mode() -> str:
    """Resolved `sandbox.egress`: 'gated' (default), 'open', or 'off'.

    A separate setting from `sandbox.mode` because they answer different
    questions. `sandbox.mode` decides whether the agent ever holds a credential.
    This decides what happens to its outbound HTTPS, along two axes that are not
    the same axis:

    - 'gated'  the proxy runs and asks the operator about any host outside
               `egress.allow`.
    - 'open'   the proxy runs and tunnels any public host without asking. The
               refusals that are not about allowlisting still apply: a malformed
               name, a `never_ask` metadata endpoint, and an address that
               resolves private or loopback without `egress.private_allow`.
    - 'off'    no proxy at all.

    'open' exists because `egress.allow` matches host names exactly, with no
    wildcard and no suffix match. An agent that reads the open web reaches a new
    host most turns -- measured on one deployment, 420 distinct hosts in 35 days
    -- so gating turns nearly every turn into a prompt and then hits the approval
    rate limit. It is the setting for an agent whose job is reading the web.

    What 'open' buys over simply not jailing the network: the proxy still pins
    the resolved address, still refuses a metadata endpoint, and still keeps the
    namespace free of the host's loopback services. What it costs: the tunnel is
    not inspected, so an approved-by-default host is a covert channel. Paired
    with the jail's filesystem denies that is the intended trade -- the agent
    cannot reach the operator's credentials, and it can still read the web.

    'off' is legal under `jail` and means exactly what it says: the relay bridges
    whatever brokered loopback ports the turn has, so model calls still work
    through the credential broker, and the agent has no internet. That is a
    deliberate lockdown posture rather than a broken one.

    Live, like `mode`, and held for a turn by `pin_turn`.
    """
    pinned = _TURN_SETTINGS.get()
    if pinned is not None:
        return pinned[1]
    return _configured_egress()


def _configured_egress() -> str:
    """`sandbox.egress` as the file says now. See `egress_mode`."""
    raw = settings.value("sandbox.egress", "gated")
    # YAML 1.1 reads a bare `off` as the boolean False, and `on` as True, so an
    # operator who writes the documented value unquoted never reaches the string
    # branch at all. Both spellings are accepted rather than answering "'False'
    # is not one of [...]" to somebody who wrote exactly what the template
    # shows. Found by running a real config file through startup; no amount of
    # COTF_SANDBOX_EGRESS monkeypatching reproduces it, because the environment
    # variable is always a string.
    if isinstance(raw, bool):
        value = "gated" if raw else "off"
    else:
        value = str(raw).strip().lower() or "gated"
    if value not in _EGRESS_MODES:
        raise SandboxModeError(
            f"sandbox.egress={raw!r} is not one of {list(_EGRESS_MODES)}. Fix the "
            f"value in {settings.operator_settings()}, or drop the key to keep "
            f"egress gated."
        )
    return value


def egress_proxy_enabled() -> bool:
    """Whether a per-session egress proxy is constructed at all."""
    return egress_mode() != "off"


def egress_asks() -> bool:
    """Whether the proxy asks the operator about a host outside the allowlist."""
    return egress_mode() == "gated"


def _is_passthrough(key: str) -> bool:
    return (
        key in _PASSTHROUGH
        or key in _PASSTHROUGH_XDG
        or key in _PROXY_VARS
        or key in _PASSTHROUGH_ENDPOINTS
        or key in _PASSTHROUGH_PTY
        or key.startswith(_PASSTHROUGH_PREFIXES)
        or key.endswith(_PASSTHROUGH_SUFFIXES)
    )


def _base_url_has_userinfo(value: str) -> bool:
    """Whether a *_BASE_URL carries credentials in its userinfo.

    The broker publishes base URLs with the session token in the *path*;
    a userinfo form (`https://user:pass@host`) is a real credential
    riding a variable name the allowlist waves through by suffix. Those
    are dropped rather than forwarded. (The egress proxy's HTTPS_PROXY
    userinfo is a different variable, published per session by the
    daemon, and is not filtered here.)
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(value)
    except ValueError:
        return True
    return parsed.username is not None or parsed.password is not None


# Which backend a spawn belongs to, for the cross-backend credential
# rules. `wrap` knows from argv; `agent_env` does not get an argv, so it
# resolves from the selected account, then the configured backend. An
# unknown backend (a shell command, a probe) is neither: both backends'
# credentials are withheld, which is the fail-closed reading.
_BACKENDS = ("claude", "codex")
_BACKEND_BASE_URLS = {
    "claude": frozenset({"ANTHROPIC_BASE_URL"}),
    "codex": frozenset({"OPENAI_BASE_URL", "COTF_CHATGPT_BASE_URL"}),
}


def _configured_backend() -> str | None:
    """The backend this turn runs, or None when it cannot be named.

    A shell route is explicitly neither. Otherwise the selected account
    wins (it is per-turn), then `agent.backend` (default claude, the
    documented default). An unrecognised configured value is None --
    withholding both credentials beats guessing one.
    """
    if sandbox_routes.is_shell():
        return None
    from claude_on_the_fly import accounts

    account = accounts.current()
    if account is not None:
        return account.backend if account.backend in _BACKENDS else None
    configured = str(settings.startup_value("agent.backend", "claude") or "claude")
    configured = configured.strip().lower()
    return configured if configured in _BACKENDS else None


def _argv_backend(argv: list[str]) -> str | None:
    """The backend an argv names, or None for anything else.

    `ollama launch claude|codex` names its backend as an argument; a
    bare `ollama` is neither. Probes (`/bin/cat`, `/bin/sh`) are neither,
    so both credential sets stay masked for them.
    """
    if not argv:
        return None
    name = Path(argv[0]).name
    if name in ("claude", "claude-pty"):
        return "claude"
    if name == "codex":
        return "codex"
    if name == "ollama":
        for arg in argv[1:]:
            if arg in _BACKENDS:
                return arg
    return None


def _spawn_backend(argv: list[str] | None = None) -> str | None:
    """Backend for a spawn: argv first (it is what actually runs), then config.

    A shell route overrides both: the operator's `$` command is not a
    backend turn even when the daemon's configured backend is one.
    """
    if sandbox_routes.is_shell():
        return None
    if argv:
        named = _argv_backend(argv)
        if named is not None:
            return named
    return _configured_backend()


def _account_env(env: dict[str, str]) -> dict[str, str]:
    """Select one profile without changing the daemon environment."""
    from claude_on_the_fly import accounts

    if sandbox_routes.profile():
        for key in list(env):
            if (
                key.endswith("_BASE_URL")
                or key in _PASSTHROUGH_ENDPOINTS
                or key == "SSH_AUTH_SOCK"
            ):
                del env[key]
    env.update(sandbox_routes.urls())
    account = accounts.current()
    if account is None:
        return env
    for name in accounts.AUTH_OVERRIDE_ENV:
        env.pop(name, None)
    from claude_on_the_fly import codex_auth

    env.pop("COTF_CHATGPT_BASE_URL", None)
    if account.backend == "codex":
        url = codex_auth.published_url()
        if url is not None:
            env["COTF_CHATGPT_BASE_URL"] = url
    if account.backend == "claude":
        if account.home is None:
            env.pop("CLAUDE_CONFIG_DIR", None)
        else:
            env["CLAUDE_CONFIG_DIR"] = str(account.source_home)
    return env


def agent_env(*, workspace: Path | None = None) -> dict[str, str] | None:
    """`_curated_env()`, plus the chat's scratch directory when given its workspace.

    With a workspace the result is always a dict: an unsandboxed turn with no
    overrides would otherwise inherit the daemon's environment, and the agent's
    instructions name `$COTF_SCRATCH`. A workspace that is no chat's gets the
    variable removed, so a value inherited from elsewhere cannot point it at
    another chat's directory.
    """
    env = _curated_env()
    if workspace is None:
        return env
    env = dict(os.environ) if env is None else env
    directory = scratch.ensure(workspace)
    if directory is None:
        env.pop(scratch.ENV, None)
    else:
        env[scratch.ENV] = str(directory)
    if mode() == "jail" and _platform() == "darwin":
        # The profile hides every other chat's temp directory and grants this one.
        env["TMPDIR"] = str(ensure_turn_tmpdir(workspace))
    return env


def _curated_env() -> dict[str, str] | None:
    """Environment for a spawned agent, or None to inherit the parent's unchanged.

    None only when there is nothing to add: sandboxing off *and* no per-session
    overrides. That keeps the spawn sites behaving exactly as before
    (create_subprocess_exec(env=None) inherits os.environ). When sandboxing is on,
    only the passthrough allowlist is forwarded, so secrets in the daemon env do
    not reach the agent, then any per-session overrides are layered on top.

    Sandboxing off *with* overrides still returns a dict, because the two settings
    are independent: `permissions.mode` does not imply a sandbox mode, and the
    approval service publishes its loopback endpoints through `_SESSION_ENV` like
    the egress proxy does. Returning None there dropped COTF_APPROVE_URL and
    CLAUDE_PTY_TMUX_SESSION on the floor, so the shim had nowhere to ask and
    claude-pty named its own tmux session -- a turn that parked at a permission
    dialog no one could answer.
    """
    from claude_on_the_fly import accounts

    overrides = _SESSION_ENV.get() or {}
    if not enabled():
        if not overrides and accounts.current() is None:
            return None
        # Inherit and layer, not curate: nothing is being withheld in this mode,
        # so building the env from an allowlist would break every spawn that
        # needs a var the allowlist happens not to name.
        logger.debug(
            "sandbox: off, inheriting the daemon env with %d session override(s) %s",
            len(overrides),
            sorted(overrides),
        )
        return {**_account_env(dict(os.environ)), **overrides}
    env = {key: value for key, value in os.environ.items() if _is_passthrough(key)}
    # A *_BASE_URL with userinfo is a credential wearing an allowlisted
    # name; the broker's own URLs carry their token in the path. Dropped
    # by name, logged by name, never by value.
    for key in sorted(env):
        if key.endswith("_BASE_URL") and _base_url_has_userinfo(env[key]):
            logger.error(
                "sandbox: dropping %s from the agent env: its value carries "
                "userinfo credentials. Publish a broker base URL instead.",
                key,
            )
            del env[key]
    # Cross-backend model endpoints: a codex turn has no business holding
    # the anthropic broker URL (or claude's token, below), and vice versa.
    # An unnamed backend (shell route, unrecognised config) holds neither.
    backend = _configured_backend()
    for other, names in _BACKEND_BASE_URLS.items():
        if other != backend:
            for name in names:
                env.pop(name, None)
    dropped = len(os.environ) - len(env)
    # The jail grants the claude session directory by name, derived from the
    # config dir the *daemon* resolves. CLAUDE_CONFIG_DIR is not a passthrough
    # key, so a deployment that sets it in DATA_DIR/.env had the daemon pointing
    # one way and the spawned CLI defaulting to ~/.claude -- which would leave the
    # grant on a directory the CLI never writes, and the session unpersisted with
    # nothing in the log. Forward it so the two cannot disagree.
    #
    # Only when the daemon actually has one. Setting it to claude's default is
    # not the no-op it reads as: the default *directory* is ~/.claude, but the
    # default settings *file* is ~/.claude.json at home root, and naming the
    # directory moves that file to ~/.claude/.claude.json. On an install that
    # never set the variable those two files differ, and the one the variable
    # selects has no `hasCompletedOnboarding`. A -p turn does not care. A pty
    # turn runs the real TUI, which then opens the first-run theme picker and
    # waits for a keypress no one can send, so the turn burns its whole timeout
    # parked on a wizard. Measured: claude-pty passed in 4s with the variable
    # absent and timed out at 150s with it set to the default.
    from claude_on_the_fly import envfile

    configured_claude_config = envfile.daemon_environment().get("CLAUDE_CONFIG_DIR")
    if configured_claude_config:
        env["CLAUDE_CONFIG_DIR"] = str(envfile.claude_config_dir())
    # Stated for the reason the profiles no longer grant writes to ~/.cache/uv:
    # see uv_cache_dir(). HOME is a passthrough key, so without this the child
    # resolves the operator's cache and the write deny costs capability instead of
    # buying isolation.
    env["UV_CACHE_DIR"] = str(uv_cache_dir())
    if mode() == "jail":
        # Validate an explicit TMPDIR wherever the jail grants it (macOS),
        # and on Linux point it at the private tmpfs /tmp: the host TMPDIR
        # is not bound in, so naming it would send scratch writes to a path
        # that either does not exist inside or is the shared host tree.
        validated_tmpdir()
        if _platform().startswith("linux"):
            env["TMPDIR"] = "/tmp"
    # setdefault, not assignment: the key is a passthrough one, so an operator who
    # set it in the daemon environment has already said what they want.
    env.setdefault("CLAUDE_PTY_LOCK_WAIT_SEC", _PTY_LOCK_WAIT_SECONDS)
    # Assignment, not setdefault: where the lock cannot be taken at all, an
    # operator who set this to 0 would be asking for a turn that always spins.
    if claude_pty_startup_is_delegated():
        env["CLAUDE_PTY_NO_LOCK"] = "1"
    # Only on this branch, never when the sandbox is off: an environment token
    # shadows the CLI's stored credential, so setting it on a turn that can reach
    # the keychain would change how an unjailed turn authenticates for no reason.
    env = _account_env(env)
    if mode() == "jail":
        from claude_on_the_fly import git_route

        env.update(git_route.git_environment(env, shim_dir()))
    claude_token = (
        None
        if sandbox_routes.is_shell() or sandbox_routes.profile()
        else _claude_oauth_token()
    )
    if claude_token is not None:
        env["ANTHROPIC_AUTH_TOKEN"] = claude_token
    env.update(overrides)
    env = _with_shims_on_path(env)
    # Names only, never values: this is the one record that "the secret did not
    # reach the agent", so it must not itself become the leak. A dropped *count*
    # rather than dropped names for the same reason — a var named
    # SLACK_USER_TOKEN is not secret, but the set of them describes the
    # deployment, and the count is what you actually diagnose from.
    logger.debug(
        "sandbox: env curated, %d forwarded %s, %d dropped by omission",
        len(env),
        sorted(env),
        dropped,
    )
    return env


def uv_cache_dir() -> Path:
    """The agent's own uv cache, separate from the operator's.

    Both profiles used to grant the agent writes to `~/.cache/uv`, and that is the
    same cache `upgrade.run` installs this daemon's own dependencies from: it
    shells `uv sync` with no `env=`, so it inherits the TUI's full environment
    outside any jail. A jailed turn seeding a wheel there is code the operator
    later runs on purpose, with ANTHROPIC_API_KEY and SLACK_TOKEN in reach. The
    turn does not even need to win a race, because a cache entry waits.

    Under DATA_DIR, beside memory/ and shims/, because that is the one tree both
    profiles already grant the agent writes into while keeping the daemon's .env,
    logs/ and state/ denied. The operator's cache stays *readable* under
    deny-most, so a warm cache still helps anything that consults it; only the
    write is gone.
    """
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / "uv-cache"


def shim_dir() -> Path:
    """Where the command broker writes its shims.

    Under DATA_DIR rather than a tmpdir on purpose: DATA_DIR is not in the
    seatbelt write allowlist, so a sandboxed agent can read and exec these but
    cannot rewrite them.
    """
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / "shims"


def _with_shims_on_path(env: dict[str, str]) -> dict[str, str]:
    """Prepend the shim dir to PATH so `gh` resolves to the broker shim.

    Prepended only when the dir has shims in it, so a deployment with no command
    broker running gets its PATH untouched rather than a phantom entry.

    And only when this spawn can reach a broker. The dir is shared by every
    daemon, but only the chat daemon runs a broker, so a cron job was handed
    shims with no endpoint and every brokered tool failed where the real binary
    would have run.

    Note this is convenience routing, not a boundary: the agent can still invoke
    /opt/homebrew/bin/gh directly. That path is useless because the profile denies
    the credential, and *that* deny is the boundary. The shim restores capability
    under the deny; it does not create the isolation.
    """
    from claude_on_the_fly import commands

    if not env.get(commands.ENDPOINT_ENV):
        return env
    shims = shim_dir()
    try:
        populated = shims.is_dir() and any(shims.iterdir())
    except OSError:
        return env
    if not populated:
        return env
    current = env.get("PATH", "")
    # Host adapters invoked by absolute path forward to this same shim
    # directory, even on a worker with a non-default data directory.
    env["COTF_DATA_DIR"] = str(shims.parent)
    env["PATH"] = f"{shims}:{current}" if current else str(shims)
    return env


def _port_from_url(value: str) -> str | None:
    """Loopback port out of a http://127.0.0.1:<port>... URL, or None.

    Parsed, not prefix-matched: the egress proxy URL carries its session
    token as userinfo (`http://cotf:<token>@127.0.0.1:<port>`), and a
    prefix check silently dropped that port from the relay/seatbelt
    loopback set, leaving a jailed agent unable to reach its own proxy.
    """
    from urllib.parse import urlparse

    try:
        parsed = urlparse(value)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or port is None:
        return None
    return str(port)


_OLLAMA_PORT = "11434"
_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "0.0.0.0", "")


def model_endpoint_env(profile_mode: str) -> dict[str, str]:
    """The model server a jailed ollama turn must reach, as a session override.

    Ollama mode publishes no base URL, so on a Linux jail nothing bridged the
    ollama port into the namespace and `ollama launch` could not connect. Naming
    the server in `OLLAMA_HOST` puts it in `_loopback_ports`, which the relay
    bridges. The value is the ollama client's own default, so the child sees no
    change. Only an ollama turn gets it: the ollama API has no auth, and a native
    turn handed the port could pull or delete models.

    Empty outside the jail, so no deployment's environment changes, and for a
    server off this host, which the relay cannot bridge.
    """
    if mode() != "jail" or profile_mode != "ollama":
        return {}
    # Ollama's own variable, not a cotf setting, so it is read where ollama reads
    # it: the environment this daemon and its children share.
    configured = os.environ.get("OLLAMA_HOST", "").strip()
    host, _, port = configured.split("://", 1)[-1].partition(":")
    if host not in _LOOPBACK_HOSTS:
        return {}
    port = port.split("/", 1)[0] or _OLLAMA_PORT
    return {"OLLAMA_HOST": f"http://127.0.0.1:{port}"}


def _spawn_env() -> dict[str, str]:
    """What the agent will actually receive: os.environ plus session overrides.

    The loopback allows must be derived from this rather than from os.environ.
    Per-session egress proxies publish HTTPS_PROXY into the ContextVar, not the
    process environment, so reading os.environ narrowed the jail to the broker
    port alone and locked the agent out of the very proxy it was handed.
    """
    return {**_account_env(dict(os.environ)), **(_SESSION_ENV.get() or {})}


def _loopback_ports() -> list[str]:
    """Loopback ports of every local service the agent is being pointed at.

    Order is stable so the emitted profile is deterministic: credential broker
    (any published `*_BASE_URL`), then the egress proxy (`HTTPS_PROXY`), then the
    command broker (`COTF_CMD_ENDPOINT`), then the approval service
    (`COTF_APPROVE_URL`, present only when permissions mode is `ask`), then the
    ollama server (`OLLAMA_HOST`, see `model_endpoint_env`). Duplicates are
    collapsed.
    """
    env = _spawn_env()
    # The other backend's model endpoint is not bridged, matching the env
    # curation that strips it: bridging the port while dropping the URL
    # would leave the capability reachable by guessing the path. A
    # userinfo base URL is likewise not bridged (agent_env drops it).
    backend = _configured_backend()
    withheld = {
        name
        for other, names in _BACKEND_BASE_URLS.items()
        if other != backend
        for name in names
    }
    found: list[str] = []
    for key in sorted(env):
        if (
            key.endswith("_BASE_URL")
            and key not in withheld
            and not _base_url_has_userinfo(env[key])
        ):
            port = _port_from_url(env[key])
            if port is not None:
                found.append(port)
                break
    for key in ("HTTPS_PROXY", "COTF_CMD_ENDPOINT", "COTF_APPROVE_URL", "OLLAMA_HOST"):
        port = _port_from_url(env.get(key, ""))
        if port is not None:
            found.append(port)
    # dict preserves insertion order and dedupes.
    return list(dict.fromkeys(found))


def _fs_base_profile() -> Path:
    """The seatbelt base in force. Shared because the startup log and the agent's
    own guidance both name it, on either platform."""
    return sandbox_macos._fs_base_profile()


def _loopback_specs() -> tuple[str, str, str, str, str]:
    """This turn's loopback allows. Resolves the ports here and hands them to the
    profile builder, which stays pure."""
    return sandbox_macos._loopback_specs(_loopback_ports())


# Credential stores an `sandbox.extra_paths` entry must not reach, in either
# direction: an entry inside one is a credential grant outright, and an entry
# that merely contains one re-opens it, because every read grant this list
# guards is a subpath allow written after the profile's denies.
#
# Directory-level stores only, and deliberately not a mirror of the profile's
# forty-odd read denies. What this list has to carry is the stores that sit
# deep enough for a *plausible* entry to reach: ~/.config, ~/Library and
# ~/.local/share are the ones an operator adds for real reasons. `_DENY_PROBES`
# is the startup-probed subset of the same idea, and tests/test_sandbox.py
# asserts every probe is covered here or by the home rule, so the two cannot
# drift apart in silence.
#
# The file-level denies are a separate list (`_CREDENTIAL_FILES`), because an
# entry can name a file as easily as a directory: `~/.netrc` is neither the
# home nor an ancestor of it, so the home rule alone does not stop an entry
# that re-opens exactly one denied file. The two lists together mirror the
# profile's read denies, and the test that walks `_DENY_PROBES` covers both.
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
    # This daemon's own .env, logs and state, at the default location. The
    # redirected one is appended at call time from DATA_DIR.
    "~/.claude-on-the-fly",
)

# The profile's file-level credential denies, mirrored from fs-allow-reads.sb.
# An entry can name a file as easily as a directory, so each of these is
# checked the same way the stores are: an entry that is the file, or a
# directory that contains it, re-opens it.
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
)


def _extra_path_stores() -> list[Path]:
    """The credential stores an entry may not reach, realpath'd for comparison.

    DATA_DIR is appended rather than listed, because COTF_DATA_DIR can point it
    anywhere and the .env under it is exactly what env curation exists to keep
    from the agent.
    """
    from claude_on_the_fly.agent import DATA_DIR

    stores = [Path(store).expanduser() for store in _CREDENTIAL_STORES]
    stores.append(Path(DATA_DIR))
    stores.extend(_account_homes())
    return [Path(os.path.realpath(store)) for store in stores]


def _extra_path_files() -> list[Path]:
    """The file-level credential paths an entry may not reach, realpath'd."""
    return [
        *(
            Path(os.path.realpath(Path(file).expanduser()))
            for file in _CREDENTIAL_FILES
        ),
        *_account_credential_paths(),
    ]


def resolve_grant_entry(entry: str) -> Path:
    """One operator path entry, expanded and resolved, ready to be judged.

    `~` is expanded first. Without that, `~/notes` resolves against the daemon's
    working directory into a path that does not exist, so the grant silently does
    nothing: it is not refused, nothing is logged, and the operator's next move is
    to widen the entry until something works. Measured before this existed --
    `sandbox.extra_paths: [~/.gitconfig]`, which `docs/how-to/enable-sandboxing.md`
    has recommended verbatim, produced `<cwd>/~/.gitconfig`.

    Shared by `sandbox.extra_paths`, `sandbox.write_paths` and the command
    broker's `allow_paths` so one syntax cannot mean three things. The refusal
    checks run on what this returns, so expanding here is also what makes
    `~/.ssh` reach the credential comparison at all.
    """
    return Path(os.path.realpath(Path(entry).expanduser()))


def _extra_path_refusal(resolved: Path) -> str | None:
    """Why this resolved `sandbox.extra_paths` entry cannot be granted, or None.

    The entry is checked after realpath rather than refused for being a symlink,
    because a symlinked entry is the normal case rather than the suspicious one:
    /tmp, /var and most Homebrew and mise paths are symlinks on macOS, and
    refusing them would refuse the grants the setting exists to make. Resolving
    first also removes the way a symlink would otherwise be used against this
    check, since `~/link-to-home` and `$HOME` resolve to the same string. The
    resolve happens on every spawn, so a link repointed later is re-checked
    rather than trusted from the last time.
    """
    home = Path(os.path.realpath(Path.home()))
    # Covers `/` and `/Users` as well as the home itself: every one of them is an
    # ancestor of the home, and the profile makes the home opaque precisely so
    # that ~/.ssh and ~/.aws stay unreadable. `_JAIL_GUIDANCE` tells the agent to
    # ask the operator for an extra_paths entry whenever a read is blocked, so
    # "just add $HOME" is a suggestion an operator will receive verbatim.
    if home.is_relative_to(resolved):
        return f"it is {home} or an ancestor of it"
    for store in _extra_path_stores():
        if resolved.is_relative_to(store):
            return f"it resolves inside {store}, which the profile denies"
        if store.is_relative_to(resolved):
            return f"it contains {store}, which the profile denies"
    for file in _extra_path_files():
        if resolved.is_relative_to(file):
            return f"it resolves inside {file}, which the profile denies"
        if file.is_relative_to(resolved):
            return f"it contains {file}, which the profile denies"
    return None


def _extra_read_paths(cap: int | None = _MAX_EXTRA_PATHS) -> list[str]:
    """Operator read grants for deny-most, from `sandbox.extra_paths`, realpath'd.

    `cap` is the seatbelt slot limit. Linux passes None: the cap exists only
    because SBPL has no arrays, and a mount namespace takes a list of any length.
    Carrying the limit onto a platform that does not have it would be inventing a
    restriction to look consistent.

    A refused entry is dropped and the rest of the list is granted, rather than
    the whole spawn failing the way `sandbox.mode` does. The two are not the same
    kind of mistake: a bad mode value fails *open*, serving turns with the full
    environment, so refusing to start is the only loud outcome. A dropped read
    grant fails closed. It costs the agent capability -- most likely its own
    interpreter, and then the run stops with a clear error -- and costs the
    operator nothing they were not already being protected from. A typo in one of
    six entries should not take the daemon down with it.
    """
    paths = [p for p in settings.get("COTF_SANDBOX_EXTRA_PATHS").split(":") if p]
    profile = sandbox_routes.profile()
    selected: set[str] = set()
    granted: list[str] = []
    for entry in paths:
        resolved = resolve_grant_entry(entry)
        refusal = _extra_path_refusal(resolved)
        if refusal is not None:
            logger.error(
                "sandbox.extra_paths entry %r (resolved to %s) is refused: %s. "
                "Granting the rest and continuing; name a narrower path in %s.",
                entry,
                resolved,
                refusal,
                settings.operator_settings(),
            )
            continue
        granted.append(str(resolved))
        if profile and entry in profile.raw.get("extra_paths", []):
            selected.add(str(resolved))
    if cap is not None and len(granted) > cap:
        logger.warning(
            "sandbox.extra_paths has %d granted entries; granting only the first "
            "%d (seatbelt has no arrays)",
            len(granted),
            cap,
        )
        granted = granted[:cap]
    if profile:
        return [g for g in granted if g in selected]
    return granted


# Paths a `sandbox.write_paths` entry must not reach, on top of every refusal a
# read grant already carries. A write grant is not a bigger read grant: it hands
# the agent the ability to leave something behind that *runs later, outside the
# jail*. A shell rc is sourced by the operator's next login, a systemd unit or a
# LaunchAgent is started by init, a file dropped on PATH is executed by the next
# person who types its name, and a hook under an agent's config tree runs on the
# host the next time that agent starts. None of those are credential stores, so
# `_extra_path_refusal` passes them, and each one turns a contained write into
# host execution.
#
# Directories and files together, checked the same way the credential lists are:
# an entry inside one is an escape outright, and an entry that merely contains
# one re-opens it.
_WRITE_ESCAPE_PATHS = (
    # Sourced by the operator's next interactive shell.
    "~/.bashrc",
    "~/.bash_profile",
    "~/.profile",
    "~/.zshrc",
    "~/.zshenv",
    "~/.zprofile",
    # Started by init, with no shell involved.
    "~/.config/systemd",
    "~/.config/autostart",
    "~/Library/LaunchAgents",
    # On PATH, so a name collision is enough; nobody has to open the file. The
    # live PATH is added to these by `_write_escape_paths`; the two literals stay
    # because a deployment whose daemon PATH omits them is still a deployment
    # whose operator has them in an interactive shell.
    "~/.local/bin",
    "~/bin",
    # git runs what its config tells it to: `core.hooksPath` points at a hook
    # directory, and an alias beginning `!` is a shell command. Both execute on
    # the operator's next git invocation, outside the jail, and the command
    # broker itself shells out to credentialed CLIs.
    "~/.gitconfig",
    "~/.config/git",
    # systemd reads user units from either location, so naming only the first
    # leaves the second as an equivalent way in.
    "~/.local/share/systemd",
    "~/.config/environment.d",
    # Agent config trees. Their hooks and instruction files run on the host, and
    # both are mounted read-only inside the jail precisely so a turn cannot edit
    # them. A write grant here would undo that from the other direction.
    "~/.claude",
    "~/.codex",
    "~/.agents",
)


def _write_escape_paths() -> list[Path]:
    """`_WRITE_ESCAPE_PATHS`, realpath'd, plus the config trees this deployment
    actually uses.

    The literals name `~/.claude` and `~/.codex`, which is where those trees are
    by default and not where they have to be: `CLAUDE_CONFIG_DIR` moves one of
    them anywhere. Both are write-denied by the profile, and the `_WRITE_*` allows
    are written *after* those denies, so a redirected tree missing from this list
    is a grant that re-opens its own deny. Appended rather than listed for the
    same reason `_extra_path_stores` appends DATA_DIR: the path is resolved per
    deployment, so a literal cannot carry it.
    """
    from claude_on_the_fly import envfile

    paths = [Path(path).expanduser() for path in _WRITE_ESCAPE_PATHS]
    paths.append(envfile.claude_config_dir())
    paths.append(_codex_operator_home())
    # Every directory on the daemon's PATH, derived rather than listed. A literal
    # list goes stale the moment a deployment uses a different toolchain: measured
    # against a real PATH, `/opt/homebrew/bin`, `~/go/bin`, `~/.cargo/bin` and a
    # mise shim directory were all grantable while the comment above claimed PATH
    # directories were covered. `/opt/homebrew` is the example `extra_paths` value
    # in the shipped template, so copying it into `write_paths` was the likely
    # first mistake. An empty entry means the working directory, which is not a
    # path anyone meant to name, so it is skipped rather than resolved.
    paths += [
        Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry
    ]
    return [Path(os.path.realpath(path)) for path in paths]


def _write_path_refusal(resolved: Path) -> str | None:
    """Why this resolved `sandbox.write_paths` entry cannot be granted, or None.

    Every reason a read grant is refused refuses a write grant too, so the read
    check runs first and its wording is reused. The escape list is the part that
    is specific to writing.
    """
    refusal = _extra_path_refusal(resolved)
    if refusal is not None:
        return refusal
    for escape in _write_escape_paths():
        if resolved.is_relative_to(escape):
            return f"it resolves inside {escape}, which runs outside the sandbox"
        if escape.is_relative_to(resolved):
            return f"it contains {escape}, which runs outside the sandbox"
    return None


def _extra_write_paths(cap: int | None = _MAX_EXTRA_PATHS) -> list[str]:
    """Operator write grants for deny-most, from `sandbox.write_paths`, realpath'd.

    Shaped exactly like `_extra_read_paths`, including dropping a refused entry
    and granting the rest: the reasoning there about failing closed applies here
    unchanged, and an operator who has to debug both should not find two
    different behaviours.

    A granted entry is writable *and* readable. Writing to a path the profile
    will not let the agent stat is not a capability anyone asked for, and on
    Linux the read follows from the bind anyway, so making macOS agree is what
    keeps one setting from meaning two things.
    """
    entries = [p for p in settings.get("COTF_SANDBOX_WRITE_PATHS").split(":") if p]
    profile = sandbox_routes.profile()
    selected: set[str] = set()
    granted: list[str] = []
    for entry in entries:
        resolved = resolve_grant_entry(entry)
        refusal = _write_path_refusal(resolved)
        if refusal is not None:
            logger.error(
                "sandbox.write_paths entry %r (resolved to %s) is refused: %s. "
                "Granting the rest and continuing; name a narrower path in %s.",
                entry,
                resolved,
                refusal,
                settings.operator_settings(),
            )
            continue
        granted.append(str(resolved))
        if profile and entry in profile.raw.get("write_paths", []):
            selected.add(str(resolved))
    if cap is not None and len(granted) > cap:
        logger.warning(
            "sandbox.write_paths has %d granted entries; granting only the first "
            "%d (seatbelt has no arrays)",
            len(granted),
            cap,
        )
        granted = granted[:cap]
    if profile:
        return [g for g in granted if g in selected]
    return granted


def _shortest_roots(paths: list[Path]) -> list[Path]:
    """`paths` with every entry that sits under another entry removed.

    A seatbelt subpath grant already covers everything below it, so keeping a
    child as well spends a slot on a rule that changes nothing. Shallowest first,
    so a parent is always seen before the children it absorbs.
    """
    ordered = sorted({str(p): p for p in paths}.values(), key=lambda p: len(p.parts))
    roots: list[Path] = []
    for path in ordered:
        if not any(path.is_relative_to(root) for root in roots):
            roots.append(path)
    return roots


def _codex_link_read_paths() -> list[Path]:
    """Resolved link targets of the codex home and claude config that deny-most hides.

    The read grant on that home covers the links and not what they point at:
    seatbelt matches the path the kernel resolves, so an entry symlinked
    elsewhere under the opaque $HOME is unreadable while the profile still reads
    as though it were granted. Sharing one set of agents, skills or instructions
    between backends is the ordinary way to get there -- `~/.codex/agents ->
    ~/.agents/agents` is what found this, and codex exited 1 with "Operation not
    permitted (os error 1)" with no path in the message. The kernel named it:
    `deny(1) file-read-data /Users/<user>/.agents/agents`.

    The Linux jail has mounted these targets read-only since the session
    boundary landed, for the same reason in mount terms. This is the macOS half.

    Three filters, in order of how much they remove. A target outside $HOME needs
    nothing, since deny-most allows reads globally and only carves the home out.
    A target inside the codex home or the claude config dir is already granted by
    the rule for that tree. And a target `sandbox.extra_paths` would refuse is
    refused here too: an operator who links `~/.codex/agents` at `$HOME` or at
    `~/.ssh` gets a logged refusal rather than a profile that re-opens the home.
    """
    from claude_on_the_fly import codex_state, envfile

    home = Path(os.path.realpath(Path.home()))
    operator = _codex_operator_home()
    granted = [
        operator,
        Path(os.path.realpath(envfile.claude_config_dir())),
        home / ".claude",
    ]
    kept: list[Path] = []
    # The claude config dir's links too: the same trap, and Linux mounts those
    # targets read-only already. `_claude_link_targets` has refused credential
    # stores and the home by now, so the check below never fires for them.
    targets = [*codex_state.shared_link_targets(operator), *_claude_link_targets()]
    for target in targets:
        if not target.is_relative_to(home):
            continue
        if any(target.is_relative_to(tree) for tree in granted):
            continue
        refusal = _extra_path_refusal(target)
        if refusal is not None:
            logger.error(
                "sandbox: the codex home links to %s, which cannot be granted "
                "because %s. codex will report it as missing. Repoint the link "
                "or move the content out of that tree",
                target,
                refusal,
            )
            continue
        kept.append(target)
    return _shortest_roots(kept)


def _deny_most_in_force() -> bool:
    """Whether the least-privilege filesystem shape applies.

    On Linux it always does, whatever `sandbox.fs` says, because a mount
    namespace cannot express "readable except for these forty files". Reading the
    setting directly is how the agent came to be told it could read most of the
    filesystem while $HOME was an opaque tmpfs -- a prompt that contradicted its
    own error section, since it also tells the agent not to read "No such file"
    as proof a file is absent.
    """
    # Validate even on Linux, where the value is inert: a typo the operator
    # wrote must surface here rather than silently widen reads on macOS.
    fs = sandbox_macos.fs_mode()
    if _platform().startswith("linux"):
        return True
    return sandbox_routes.profile() is not None or fs == "deny-most"


def _readable_paths(workspace: Path | str) -> list[str]:
    """The paths the agent may read, for the guidance note.

    Derived from the real grants on Linux rather than restated. The macOS side is
    still a hand-maintained mirror of fs-deny-most.sb, and under-listing there is
    not harmless: the note tells the agent not to narrow its reads, so a path
    missing here is one it will decline to try.
    """

    if _platform().startswith("linux"):
        grants = _linux_grants(Path(workspace))
        readable = [
            *grants["read_only"],
            *grants["read_write"],
            *(grants.get("bind_map") or {}),
        ]
        masked = {str(path) for path in grants["masked"]}
        return [str(path) for path in readable if str(path) not in masked]
    home = Path.home()
    return [
        str(workspace),
        *(str(path) for path in _memory_grants()),
        f"{home}/.claude",
        f"{home}/.claude.json",
        f"{home}/.codex",
        f"{home}/.cache/uv",
        str(uv_cache_dir()),
        str(shim_dir()),
        str(_uv_python_dir()),
        *_extra_read_paths(),
    ]


def agent_guidance(workspace: Path | None = None) -> str:
    """Sandbox-awareness note for the agent's system prompt, agnostic across
    backends (all of them build their prompt through build_system_prompt).

    Empty when sandboxing is off. In jail mode it names what is blocked, how to
    tell a policy denial from a real error, and the operator remedy to relay, so
    the agent surfaces the fix instead of retrying or attempting chmod/sudo. The
    allowed-reads and egress lines reflect the actual `sandbox.fs` and
    `sandbox.broker_only_loopback` settings.
    """
    current = mode()
    if current == "off":
        return ""
    if current == "env":
        return _ENV_GUIDANCE
    project = os.path.realpath(workspace) if workspace is not None else "the workspace"
    # Deferred like shim_dir(): agent imports this module, so a top-level import
    # of DATA_DIR would be a cycle. commands is deferred for the same reason, one
    # hop further out (commands -> settings -> agent -> sandbox).
    from claude_on_the_fly import commands, git_route
    from claude_on_the_fly.agent import MEMORY_DIR

    shimmed = commands.shimmed_names()
    brokered = (
        "These commands run outside the sandbox through a broker, with the "
        f"operator's real credentials, and work normally: {', '.join(shimmed)}."
        if shimmed
        else "No credentialed CLI is brokered in this deployment."
    )
    # A named profile gets only the routes it lists, and git is not one.
    git_note = "" if sandbox_routes.profile() else git_route.guidance()

    linux = _platform().startswith("linux")
    granted = _extra_write_paths(cap=None) if linux else _extra_write_paths()
    writes = (
        f"the workspace ({project}), your memory ({MEMORY_DIR}/knowledge "
        f"and your own {MEMORY_DIR}/users/<sender> directory; other "
        "senders' memory is not reachable), "
        + "".join(f"{path}, " for path in granted)
        + "and your temp dir."
    )
    if _deny_most_in_force():
        reads = (
            "You can read only these paths: "
            + ", ".join(_readable_paths(project))
            + ", and your temp dir. Reads elsewhere under your home directory are "
            "blocked."
        )
    else:
        reads = (
            "You can read most of the filesystem, but reads of secrets are blocked: "
            "the keychain, SSH private keys, cloud credentials (~/.aws/credentials), "
            "and token files (~/.npmrc, ~/.netrc, ~/.env)."
        )
    external, net_scenario = _EGRESS_GUIDANCE[egress_mode()]
    if linux:
        # Accurate for the namespace: no host service beyond the brokered ones is
        # reachable, but external hosts are, through the proxy. Saying "external
        # hosts are blocked" here would make the agent decline work it can do.
        net = (
            "Your network namespace reaches only the local broker services; no other "
            f"port on the host is reachable. {external} Ports you bind yourself are "
            "private to this session and work normally."
        )
    elif broker_only_loopback():
        # Local ports only. The proxy is one of the broker services, so external
        # hosts still work through it: measured, a public host answered 200.
        net = (
            "Only broker and operator-approved local services are reachable, "
            f"and no other local port is reachable. {external}"
        )
    else:
        net = external
    return _JAIL_GUIDANCE.format(
        net_scenario=net_scenario,
        mechanism=(
            "a Linux bubblewrap sandbox in its own network namespace"
            if linux
            else "a macOS seatbelt sandbox"
        ),
        block_read=(
            'reports "No such file or directory" even though the file is there'
            if linux
            else 'fails with "Operation not permitted"'
        ),
        block_write=(
            'fails with "Read-only file system"'
            if linux
            else 'fails with "Operation not permitted"'
        ),
        reads=reads,
        writes=writes,
        net=net,
        git_note=git_note,
        brokered=brokered,
        errors=_LINUX_ERRORS if linux else _MACOS_ERRORS,
        keychain=_LINUX_KEYCHAIN if linux else _MACOS_KEYCHAIN,
        settings_path=settings.operator_settings(),
    )


# The binaries a wrapper execs, which `argv[0]` alone never names. claude-pty is
# a shell script: it runs `claude` for the turn and `tmux` to host it in a pane.
# Under deny-most neither is granted, so the script dies rc 127 before it does
# anything, and the failure reads as "command not found" rather than as a denial.
# `ollama launch <agent>` execs the agent, claude or codex, and without it
# answered "claude is not installed" from inside the jail.
_EXECS_BEHIND = {"claude-pty": ("claude", "tmux"), "ollama": ("claude", "codex")}


def _install_library_dir(binary: Path) -> Path | None:
    """The `lib/` beside a `<prefix>/bin/<name>` install, when there is one.

    A CLI in `bin/` keeps its code in a sibling rather than beside itself: node
    puts it in `<prefix>/lib/node_modules`, so granting `bin/` alone leaves the
    package unreadable. Measured under deny-most: "Cannot read package config
    .../@openai/codex/package.json: operation not permitted", after the binary
    had already started.

    `lib/` and not the prefix. The prefix is whatever the installer chose, and
    for `~/.local/bin/claude` that is `~/.local` -- one grant covering mise's
    installs, its state and every other tool the operator keeps there, to buy
    nothing, because claude's code is under `~/.local/share` rather than in a
    sibling `lib/`. Asking for the directory that actually holds the code keeps
    the grant the size of the problem.

    None when it does not exist, so a layout that keeps its code elsewhere costs
    no slot at all.
    """
    if binary.parent.name != "bin":
        return None
    library = binary.parent.parent / "lib"
    return library if library.is_dir() else None


# The kernel's own limit on symlinks followed in one lookup (MAXSYMLINKS).
_MAX_LINK_HOPS = 40


def _uv_python_dir() -> Path:
    """Where uv keeps the Python versions it installed."""
    configured = os.environ.get("UV_PYTHON_INSTALL_DIR")
    if configured:
        return Path(configured).expanduser()
    data = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    return Path(data) / "uv" / "python"


def _runtime_read_paths(argv: list[str]) -> list[Path]:
    """Directories the jail must read to run the thing it is jailing.

    The agent binary's directory and the interpreter behind it. Both commonly sit
    under `$HOME`, which every least-privilege profile makes opaque, so omitting
    them does not weaken the jail -- it stops the backend starting at all.

    `sys.prefix` and `sys.base_prefix` differ inside a virtualenv; both are
    needed, and outside one they collapse to the same path harmlessly. The
    package directory is listed separately because an editable install leaves it
    outside either prefix, and the Linux relay launcher imports from it.

    Every entry is listed twice, as written and as resolved, because seatbelt
    matches the path the kernel arrives at and a grant naming a symlink covers
    nothing. uv is the case this was measured on: `sys.base_prefix` is
    `.../uv/python/cpython-3.12-macos-aarch64-none`, a symlink to the same name
    carrying the patch version. The grant matched nothing, dyld could not load
    `lib/libpython3.12.dylib` from the resolved tree, and the interpreter died on
    SIGABRT before running a line -- which under `deny-most` made the egress
    preflight inconclusive and refused to start *any* turn, on the project's own
    documented install method.

    A wrapper contributes the binaries it execs as well as itself, and a
    `<prefix>/bin/<name>` install contributes the `lib/` beside it. See `_EXECS_BEHIND` and
    `_install_library_dir` for what each is worth and how far each reaches.
    """
    paths: list[Path] = []
    names = list(argv[:1])
    if names:
        names += _EXECS_BEHIND.get(Path(names[0]).name, ())
    for name in names:
        binary = shutil.which(name)
        if binary is None:
            continue
        # Two directories, because a launcher and the code it runs need not share
        # one. `claude` installs as a symlink in ~/.local/bin pointing into
        # ~/.local/share/claude/versions/<v>, and granting only the resolved
        # parent left execvp unable to read the symlink it has to resolve first:
        # measured as rc 71, "execvp() of 'claude' failed: No such file or
        # directory", which reads like a missing binary rather than a denial.
        # The npm layout this was first measured against had them in one place,
        # so one grant covered both by accident.
        #
        # The parent in each case, not the file: an npm-installed CLI is a shim
        # beside the package tree it loads. Read-only, and they hold executables
        # rather than secrets.
        for candidate in (Path(binary), Path(os.path.realpath(binary))):
            paths.append(candidate.parent)
            library = _install_library_dir(candidate)
            if library is not None:
                paths.append(library)
    paths += [Path(sys.prefix), Path(sys.base_prefix), Path(__file__).parent]
    # uv lists its own Pythons before it runs anything, and stops when it cannot
    # read them. Interpreters only: installed tools sit in a sibling directory.
    pythons = _uv_python_dir()
    if pythons.is_dir():
        paths.append(pythons)
    seen: dict[str, Path] = {}
    for path in paths:
        seen.setdefault(str(path), path)
        resolved = Path(os.path.realpath(path))
        seen.setdefault(str(resolved), resolved)
    # A uv venv's python links to `.../uv/python/cpython-3.X-<platform>/bin/...`,
    # and `cpython-3.X-<platform>` is itself a link to the patch directory. The
    # list above holds both ends of that chain but not the link between them, and
    # on Linux $HOME is a tmpfs, so the link does not exist inside the jail and
    # exec fails on a path that looks granted. Measured: "bwrap: execvp
    # .venv/bin/python: No such file or directory", failing the preflight and
    # every shim. A link is added only when its target is already granted, so
    # this recreates a path and grants nothing new.
    for link in _linked_dirs(Path(sys.executable)):
        if os.path.realpath(link) in seen:
            seen.setdefault(str(link), link)
    return list(seen.values())


def linux_runtime_grants(argv: list[str]) -> tuple[list[Path], dict[Path, str]]:
    """`_runtime_read_paths` split the way bwrap needs it: (mounts, links).

    Resolved paths are mounted; each symlinked entry is recreated as a link,
    because bwrap refuses a symlink as a mount destination. Public so the live
    jail tests build the same split rather than a copy that drifts from it.
    """
    runtime = _runtime_read_paths(argv)
    mounts = [path for path in runtime if str(path) == os.path.realpath(path)]
    links = {path: os.readlink(path) for path in runtime if path.is_symlink()}
    return mounts, links


def _linked_dirs(path: Path) -> list[Path]:
    """Symlinked directories `path` passes through, following each link it names."""
    found: list[Path] = []
    current = path
    for _ in range(_MAX_LINK_HOPS):
        found += [parent for parent in current.parents if parent.is_symlink()]
        try:
            target = os.readlink(current)
        except OSError:
            break
        current = current.parent / target
    return found


def scoped_sessions() -> bool:
    """Whether one chat thread gets a session store of its own. Default on.

    On (unset, true, or an unrecognised value), a jailed turn reads and writes
    only the running thread's transcripts: the claude grant narrows to
    `projects/<workspace hash>` and codex gets a `CODEX_HOME` per workspace
    (`codex_state.home_dir`). Only an explicit false opts out.

    Off is the legacy shared store: one store per backend, so every thread can
    read every other thread's transcripts. Both profiles express the boundary as a deny on the store followed by
    a grant on the running thread's path inside it, and SBPL is last-match-wins, so
    off resolves the granted path back onto the store itself and the deny is
    nullified by its own re-grant. The Linux jail drops the two masks instead.

    Read per call, like every other setting: an operator's edit takes effect on the
    next turn, and turning it on mid-conversation is what `codex_state.adopt_rollout`
    exists to survive.
    """
    # Default flipped on (P1-2): cross-thread transcript reads are the hole
    # this closes, so unset means scoped; only an explicit false opts out.
    # An unrecognised value (a typo for true *or* false) also stays scoped:
    # guessing "off" would silently un-scope every session store.
    scoped = _bool_setting("COTF_SANDBOX_SCOPE_SESSIONS", strict_value=True)
    return sandbox_routes.current() != "off" and scoped


def _claude_session_paths(workspace: Path) -> tuple[Path, Path, Path]:
    """(the config dir, the session store to deny, this thread's dir to grant).

    The config dir comes first because every other claude rule in both profiles is
    written against it rather than against `$HOME/.claude`: CLAUDE_CONFIG_DIR can
    move the whole tree outside `$HOME`, where a `_HOME`-derived rule matches
    nothing while the profile still loads.

    claude writes its session JSONL to `<config dir>/projects/<workspace hash>/`,
    and one workspace is one chat thread. Two paths rather than one because the
    policy is a pair: deny the store, re-grant the running thread. Granting
    without the deny leaves every other thread readable; denying without the
    grant stops the CLI persisting the session it is currently writing, and the
    turn still completes, so nothing surfaces until a resume comes back empty.

    Resolved through `transcript`, which owns the hash scheme the CLI uses, so
    the grant and the daemon's own reader cannot drift apart. Realpath'd like
    every other profile parameter: seatbelt matches the resolved path, and a
    home behind a symlink would otherwise leave the grant matching nothing.
    Neither path has to exist yet -- realpath resolves the existing prefix, and
    the grant covers the directory itself, so the CLI may create it.

    Without `scoped_sessions` the third path is the store, so the pair collapses
    to "deny the store, grant the store" and the whole tree stays readable and
    writable, as it was before the boundary existed.
    """
    from claude_on_the_fly import envfile, transcript

    projects = Path(os.path.realpath(transcript.claude_projects_dir()))
    thread = (
        Path(os.path.realpath(transcript.claude_session_dir(workspace)))
        if scoped_sessions()
        else projects
    )
    return (Path(os.path.realpath(envfile.claude_config_dir())), projects, thread)


def _codex_auth_denied() -> Path | None:
    """The operator's codex `auth.json` when the broker holds it, else None.

    Keyed on the URL the broker published, like the codex argv, so the jail
    hides the file exactly when a turn is pointed at the broker instead.
    """
    from claude_on_the_fly import codex_auth

    # Keyed on the operator's brokered-login opt-in as well as the
    # published URL: published_url() only answers inside a turn scope
    # now (no daemon-env fallback), but jail grants are also built
    # outside one, and the file must stay hidden in both.
    if (
        not sandbox_routes.profile()
        and not sandbox_routes.is_shell()
        and not codex_auth.enabled()
        and codex_auth.published_url() is None
    ):
        return None
    from claude_on_the_fly import accounts, envfile

    account = accounts.current()
    if account is not None and account.backend == "codex":
        return Path(os.path.realpath(envfile.codex_home() / "auth.json"))
    return _codex_operator_home() / "auth.json"


def _codex_operator_home() -> Path:
    """The codex home the operator configured, which `CODEX_HOME` can move.

    Distinct from `_CODEX_HOME`, which names the *running thread's* home and is
    narrowed to `sessions/` when the session boundary is off. The rules that
    protect what codex executes and is told -- config.toml, AGENTS.md, hooks.json,
    prompts -- have to name the operator's tree instead, and they used to spell it
    `$HOME/.codex` literally. A relocated CODEX_HOME then matched none of them:
    measured, its config.toml was unreadable under deny-most, so codex could not
    read its own settings, and its protection came only from the blanket $HOME
    deny rather than from any rule that knew what the file was.

    Resolves to `~/.codex` when CODEX_HOME is unset, so a deployment that never
    set it keeps exactly the rules it had.
    """
    from claude_on_the_fly import envfile

    return Path(os.path.realpath(envfile.codex_home(envfile.daemon_environment())))


def _pane_socket() -> Path:
    """The `_PANE_SOCKET` profile parameter: deliberately a path nothing uses.

    jail.sb still carries `(allow network-outbound (literal (param
    "_PANE_SOCKET")))`, and sandbox-exec refuses a profile whose parameters are
    not all filled, so the slot has to be given a value. The value must not be
    cotf's tmux socket. That socket is one server for every hosted turn, so
    connecting to it is not "reach my own pane" -- it is a full command channel
    to every session on it: list them, capture another turn's screen, type into
    it, kill it, or open a new session whose pane process is a child of the
    server and therefore outside this jail entirely. Granting it to a jailed
    turn handed the turn the control plane the jail exists to withhold.

    Nothing a jailed turn legitimately does needs it. The daemon and the TUI
    run outside the jail and keep addressing the server exactly as before. A
    codex pane is created by the daemon, and its `tmux wait-for` runs in the
    pane shell before that shell execs the jailed argv, so hosted codex turns
    are unaffected. The one real dependency was `claude-pty`, which is itself
    the jailed spawn and used the socket to create its own session; without
    the grant it cannot, and falls back to its script backend -- the turn
    still runs, unmirrored, and under `permissions.mode: ask` its dialog has
    no pane to be read from and is refused. That degrade is the price of not
    sharing the socket, and it is stated here rather than discovered.

    The alternative, a server per session with only that session's socket
    granted, is not a parameter change: `tmux.Pane` identity, the dashboard's
    one-server aggregation, the approval path's addressing and the codex
    backend's `argv_prefix` all assume the single shared address, so it needs
    those callers changed together. Until then the shared socket stays out.
    """
    return Path("/.cotf-unused-pane-socket")


def _panes_root() -> Path:
    """cotf's tmux panes directory, resolved. Deferred import: tmux reaches
    agent for DATA_DIR, and agent imports this module."""
    from claude_on_the_fly import tmux

    return Path(os.path.realpath(tmux.panes_root()))


def _panes_deny_rules() -> str:
    """Seatbelt rules taking the panes subtree back out of the jail.

    The vendored bases grant `file-read*`/`file-write*` on `_DATA_DIR/panes`
    so a jailed tmux client could reach the socket file. With the socket
    itself no longer granted (see `_pane_socket`) that subtree grant is pure
    exposure: it holds every hosted turn's staged files (`tmux.turn_file`),
    including another turn's pane env file with its `COTF_CMD_TOKEN` -- the
    bearer token for the broker that runs credentialed CLIs outside the jail.
    Reading a sibling turn's env file is the same escape as connecting to the
    socket, one step removed.

    Appended after the imported profile, where SBPL last-match-wins makes the
    deny override both bases' allows. The network deny names the real socket
    as well, so the boundary does not rest on `_PANE_SOCKET` staying inert: if
    a future profile edit re-points the parameter at the real path, this deny
    still wins. Resolved paths, like every other rule here, because seatbelt
    matches the path the kernel arrives at.
    """
    from claude_on_the_fly import tmux

    panes = json.dumps(str(_panes_root()), ensure_ascii=False)
    socket = json.dumps(os.path.realpath(tmux.socket_path()), ensure_ascii=False)
    return "\n".join(
        [
            f"(deny file-read* file-write* (subpath {panes}))",
            f"(deny network-outbound (literal {socket}))",
        ]
    )


def _codex_session_paths(workspace: Path) -> tuple[Path, Path]:
    """(the shared rollout tree to deny, this thread's codex home to grant).

    codex names a rollout by date and thread id in one flat tree and picks the
    name at startup, so there is no per-workspace path to grant the way claude's
    `projects/<hash>` can be. The workspace gets its own `CODEX_HOME` instead
    (`codex_state.home_dir`), which is what makes the location predictable before
    the run, and the backend points the child at it.

    The shared tree still has to be denied: it holds every rollout written before
    per-workspace homes existed, and a jailed turn could otherwise read the raw
    turns of every other thread. 1088 of them were readable on the host this was
    measured on.

    Without `scoped_sessions` the home is the shared one, so the `sessions` deny
    under it is re-granted and a rollout written before the setting stays
    resumable. Only `sessions/` is: the caller narrows the write grant to this
    function's first element in that state, because granting the home itself
    would take the whole of `~/.codex` with it. See `_macos_wrap`.
    """
    from claude_on_the_fly import codex_state, envfile

    return (
        Path(os.path.realpath(envfile.codex_home() / "sessions")),
        Path(os.path.realpath(codex_state.home_dir(workspace))),
    )


def _platform() -> str:
    """Which jail mechanism applies.

    A function rather than a module constant so a test can drive either branch on
    either OS. Coverage is enforced at 100%, and a platform read frozen at import
    would leave the other platform's jail permanently unreachable -- which is
    exactly the code you least want untested.
    """
    return sys.platform


# What a real claude turn writes under its config directory, besides its own
# session directory. Measured the way the codex list below was: two turns against
# the real CLI, one making a Bash tool call and one resuming with `--continue`,
# diffing the config tree either side. A grant missing from here is a capability
# the agent silently loses under the jail; a grant here it does not need is attack
# surface, so the list is the measurement and not a guess.
#
# None of these decides what the agent executes or is told, which is the line that
# keeps them separable from settings.json, hooks, commands, skills, agents and the
# plugins/ root. Those stay denied: they are read on later invocations, so a write
# there outlives the session.
#
# Deliberately NOT here:
#   projects/         conversation-bearing, granted per thread instead
#   history.jsonl     cross-project prompt history, and a read leak of its own
#   todos/, statsig/  no real turn was observed writing them
_CLAUDE_RUNTIME_WRITE_DIRS = (
    # Observed being written by a real turn against the operator's own config
    # directory, and kept for that reason -- but a jailed `claude -p` turn that
    # actually executed a Bash tool call wrote none, on a fresh config directory
    # or an existing one, so this grant is not what makes tool use work. The path
    # production uses is claude-pty, an interactive shell, which is where a shell
    # snapshot plausibly is written and which is not yet measured under the jail.
    # Kept rather than dropped because removing it would trade attack surface for
    # the risk of breaking the one path that has not been tested.
    "shell-snapshots",
    "session-env",
    # Distinct from projects/, despite the name.
    "sessions",
    # cache/ only, so a manifest at the plugins/ root stays denied.
    "plugins/cache",
)

# Split from the directories rather than derived from the name, the same
# distinction _CODEX_PROTECTED_DIRS makes and for the same reason: creating a
# mount source with mkdir when the target is a file leaves a *directory* called
# policy-limits.json, and the CLI then cannot write its own state.
_CLAUDE_RUNTIME_WRITE_FILES = ("policy-limits.json",)

_CLAUDE_RUNTIME_WRITES = (
    *_CLAUDE_RUNTIME_WRITE_DIRS,
    *_CLAUDE_RUNTIME_WRITE_FILES,
)

# Files under the claude config directory a turn must not read, named one by one
# the way the credential denies are. history.jsonl is every prompt typed in every
# project on the host, so it crosses threads exactly like projects/ does, and no
# measured turn writes it. The credentials file holds the refresh token; a jailed
# turn gets the access token alone through ANTHROPIC_AUTH_TOKEN instead.
_CLAUDE_READ_DENIED = ("history.jsonl", _CLAUDE_CREDENTIALS_FILE)


# The operator codex home is read-only on Linux now, narrowed to the
# measured write set (`_CODEX_RUNTIME_WRITE_*`) the way the seatbelt
# profile always was. It used to be bound read-write whole, with these
# entries mounted back read-only, because codex created state files it
# named itself (`state_5.sqlite` with O_CREAT on a fresh install) and a
# mount namespace cannot placeholder a schema-versioned name. Per-thread
# homes moved that state out of the operator tree, so the inversion is
# no longer forced; unscoped sessions keep existing sqlite files
# writable and lose first-creation, which is documented in
# `_linux_grants`.
#
# These entries stay named write-denies as well: anything deciding what
# codex executes or is told outlives the session, and the deny (with a
# placeholder for an absent entry) holds even if a grant above them
# widens.
_CODEX_PROTECTED = (
    "config.toml",
    "hooks.json",
    "AGENTS.md",
    "rules",
    "plugins",
    "agents",
    # Prompts are what codex is told, the same standing-instruction class as
    # AGENTS.md, and codex never writes into them. `skills` is deliberately not
    # here: codex writes its own tree inside it (measured: 242 touches and a
    # `skills/.system/` tree per turn), so a read-only mount there breaks codex
    # the way the sweep did before it was narrowed to named entries.
    "prompts",
    # The backend's own OAuth token. The agent must read it to authenticate, so
    # it stays readable; only the write is denied, which keeps a turn from
    # swapping the operator's credential for one it controls. When the broker
    # holds the ChatGPT login, `_linux_grants` masks it instead.
    "auth.json",
)

# Which of the entries above are directories. Named rather than derived: the
# extension-less ones are a mix of both kinds, so a stand-in created for an
# absent target has to be told which it is.
_CODEX_PROTECTED_DIRS = ("rules", "plugins", "agents", "prompts")


# Written inside an area the agent may otherwise write, so each needs an explicit
# read-only mount back over it. Everything else on macOS's write-deny list
# (~/.ssh, ~/.gnupg, ~/.gitconfig, the shell rc files) needs no equivalent here:
# $HOME is a read-only tmpfs under this profile, so those are already unwritable.
_PROJECT_WRITE_DENIES = (
    ".git/hooks",
    ".git/config",
    ".mcp.json",
    ".vscode",
    ".idea",
    # A shell rc or git identity inside the workspace is read by the next command
    # run there, so it persists instructions the same way .git/hooks does.
    ".bashrc",
    ".zshrc",
    ".gitconfig",
    # Project-level agent configuration: settings carry hooks and MCP
    # servers, skills/agents/commands are instructions and code the next
    # run loads, and .codex/ is the same class for the other backend.
    # `.claude/settings*.json` beyond the two canonical names is caught
    # by the nested scan on Linux and by regex on macOS.
    ".claude/settings.json",
    ".claude/settings.local.json",
    ".claude/skills",
    ".claude/agents",
    ".claude/commands",
    ".codex",
    ".agents/skills",
    # direnv and pre-commit both execute on the operator's next command
    # in the tree, outside any jail.
    ".envrc",
    # A workspace `.env` is loaded by the operator's next host command in
    # the tree (and by tooling that auto-loads it): planting one persists
    # credentials/overrides outside the jail the same way .envrc does.
    ".env",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
)

# Same distinction as _CODEX_PROTECTED_DIRS. `.vscode` and `.bashrc` are both
# extension-less and only one of them is a directory, so guessing from the name
# put a directory called `.bashrc` in the operator's workspace and a directory at
# `.git/config`, which makes `git init` there fail outright.
_PROJECT_WRITE_DENY_DIRS = (
    ".git/hooks",
    ".vscode",
    ".idea",
    ".claude/skills",
    ".claude/agents",
    ".claude/commands",
    ".codex",
    ".agents/skills",
)


def _project_write_denies(project: Path, names: tuple[str, ...]) -> list[Path]:
    """`names` under `project`, minus the `.git/` ones for a linked worktree.

    In a worktree or a submodule `.git` is a *file* naming a gitdir that lives
    outside the workspace, and so is already read-only under `--ro-bind / /`.
    Mounting over `<project>/.git/hooks` there is not merely redundant: creating
    the mount point raises NotADirectoryError and takes the whole turn with it.
    """
    dot_git = project / ".git"
    if dot_git.exists() and not dot_git.is_dir():
        names = tuple(name for name in names if not name.startswith(".git/"))
        # The gitdir pointer file itself: rewriting it repoints git at a
        # gitdir the agent controls, hooks and config included.
        return [dot_git, *(project / name for name in names)]
    return [project / name for name in names]


def _session_mount_sources(
    workspace: Path, sender: str | None = None
) -> tuple[list[Path], list[Path]]:
    """(directories, files) bubblewrap binds read-write, which must exist first.

    Named separately from the grants so the Linux wrap can create them without
    `_linux_grants` acquiring a side effect: `_readable_paths` calls it purely to
    build the agent's guidance note, and that must not touch the filesystem.
    """
    claude_config, _, claude_project = _claude_session_paths(workspace)
    codex_sessions, codex_home = _codex_session_paths(workspace)
    codex = _codex_operator_home()
    directories = [
        claude_project,
        codex_home,
        # Where codex actually writes rollouts. `codex_state.ensure_home` creates it
        # too, but only when the codex backend is the one spawning; the jail must not
        # depend on which backend ran first, and the preflight probe writes here.
        codex_home / "sessions",
        # Not writable, and created for exactly that reason: the shared rollout
        # tree is masked with a tmpfs, and a mask can only be mounted over a path
        # that exists. Absent, it was left unmasked, and a jailed turn could
        # then create the tree itself under a granted parent and write into
        # it -- working but unisolated, where macOS refuses outright.
        # Measured on a host that had never run codex.
        codex_sessions,
        *(claude_config / name for name in _CLAUDE_RUNTIME_WRITE_DIRS),
        # The narrowed codex operator-home write set: each entry is bound
        # individually now, so each must exist first, the same reason the
        # claude runtime dirs are created here.
        *(codex / name for name in _CODEX_RUNTIME_WRITE_DIRS),
        # knowledge/ and this sender's memory directory, granted under
        # the opaque data dir.
        *_memory_grants(sender),
    ]
    files = [
        *(claude_config / name for name in _CLAUDE_RUNTIME_WRITE_FILES),
        *(codex / name for name in _CODEX_RUNTIME_WRITE_FILES),
    ]
    return directories, files


def _ensure_session_mount_sources(workspace: Path, sender: str | None = None) -> None:
    """Materialise every per-thread mount source, before the grants are computed.

    Two reasons a source has to exist, and they pull in opposite directions, which
    is why this cannot be skipped when a path is absent:

      - A read-write bind needs something to bind, or bwrap fails the whole spawn
        with "Can't mkdir parents ... Read-only file system".
      - A mask needs something to mount over. An absent one is silently left
        unmasked, and for the shared codex tree that is a real hole wherever a
        grant reaches it.
    """
    directories, files = _session_mount_sources(workspace, sender)
    # The agent's uv cache is daemon-wide rather than per-thread, so it is not one
    # of the session sources, but it needs creating here for both of the reasons
    # above: on Linux `--bind-try` skips an absent source, leaving the grant
    # silently missing under a data dir that is an opaque tmpfs remounted
    # read-only; on macOS the jailed process would have to create the directory
    # itself under a parent it cannot write.
    directories = [*directories, Path(os.path.realpath(uv_cache_dir()))]
    for source in directories:
        try:
            source.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Never silent: a source that cannot be created is either a mount the
            # turn then lacks, or a mask that then does not apply, and the second
            # one is a boundary quietly going missing.
            logger.warning("sandbox: could not create mount source %s: %s", source, exc)
    for source in files:
        try:
            source.parent.mkdir(parents=True, exist_ok=True)
            source.touch(exist_ok=True)
        except OSError as exc:
            logger.warning("sandbox: could not create mount source %s: %s", source, exc)


# Directories under the claude config dir whose entries may each link elsewhere,
# the way `~/.claude/skills/<name>` does when skills are shared from a repo.
_CLAUDE_LINKED_DIRS = ("skills", "agents", "commands")


def _claude_link_targets() -> list[Path]:
    """Where links in the claude config dir point, for the Linux jail to mount.

    The config dir is mounted read-only, but a link out of it dangles inside the
    jail unless its target is mounted too. `~/.claude/skills -> ~/<repo>/skills`
    left claude with no skills at all. The claude counterpart of
    `codex_state.shared_link_targets`. A target the extra-path check would refuse,
    a credential store or the home itself, is not followed.
    """
    from claude_on_the_fly import envfile

    config = envfile.claude_config_dir()
    entries = [*_safe_children(config)]
    for name in _CLAUDE_LINKED_DIRS:
        entries += _safe_children(config / name)
    targets: dict[str, Path] = {}
    for entry in entries:
        if not entry.is_symlink():
            continue
        real = Path(os.path.realpath(entry))
        if _extra_path_refusal(real) is None:
            targets.setdefault(str(real), real)
    return list(targets.values())


def _safe_children(directory: Path) -> list[Path]:
    try:
        return list(directory.iterdir())
    except OSError:
        return []


# Paths inside a repository that git acts on outside the jail: it runs the hooks
# and honours the config (`core.hooksPath`, `core.fsmonitor`, aliases) on the
# operator's next command there. The workspace denies the same two; a write
# grant needs them too, because it is the operator's own tree.
_GRANT_PROTECTED_NAMES = (".git/hooks", ".git/config", *_PROJECT_WRITE_DENIES)


def _data_dir_link_targets() -> list[Path]:
    """Where the data dir's policy files live, when they are links.

    The cron daemon runs `cron.yaml` unjailed, the broker obeys `config.yaml`,
    and every daemon loads `.env` credentials,
    so a write grant over the tree they point into would let a turn edit either.
    The data dir itself is refused as a grant; its links are how the files end up
    inside one. A plain file adds nothing: it is still under the refused data dir.
    """
    from claude_on_the_fly.agent import DATA_DIR

    targets: list[Path] = []
    # `.env` and the legacy `schedule.yaml` included (J9): a write grant
    # over the tree a linked `.env` points into would let a turn rewrite
    # the credentials every daemon loads. `memory` likewise: the shared
    # memory tree behind a link must not become writable through a grant
    # over its target (other senders' profiles live there).
    for name in ("cron.yaml", "schedule.yaml", settings.FILENAME, ".env", "memory"):
        path = Path(DATA_DIR) / name
        if path.is_symlink():
            targets.append(Path(os.path.realpath(path)))
    return targets


def _settings_files(claude_dir: Path) -> list[Path]:
    """The `settings*.json` files in a `.claude` directory, any capitalisation.

    APFS is case-insensitive by default, so `SETTINGS.JSON` *is*
    `settings.json` to the CLI that reads it, while a case-sensitive glob
    walked straight past it. Listed and casefolded instead; links are
    excluded, as the glob version excluded them -- a deny mounted over a
    link refuses the spawn, and the target is governed by its own grant.
    """
    try:
        with os.scandir(claude_dir) as listing:
            names = [
                entry.name
                for entry in listing
                if entry.name.casefold().startswith("settings")
                and entry.name.casefold().endswith(".json")
                and not entry.is_symlink()
            ]
    except OSError:
        return []
    return [claude_dir / name for name in sorted(names)]


def _protected_matches(
    here: Path,
    entries: dict[str, list[os.DirEntry[str]]],
    name: str,
    cache: dict[Path, dict[str, list[str]]] | None = None,
    *,
    include_links: bool = False,
) -> list[Path]:
    """Existing paths under `here` matching protected `name`, any capitalisation.

    `entries` is `_scan_tree`'s listing keyed by casefolded name, so `.GIT`
    and `.git` sit in one list and both are returned, spelled as they are on
    disk: on a case-sensitive filesystem they are two directories and both
    need the deny, on APFS they are one directory and the actual spelling
    is the one a mount or seatbelt rule must name. A two-part name
    (`.claude/settings.json`) casefolds its second part against a listing
    of the actual first directory, so `.Claude/SETTINGS.JSON` matches too.
    A linked first part is followed, as before -- the candidate through a
    linked `.claude` was denied by the code this replaces, and narrowing
    that would open it. `cache` memoises first-directory listings within
    one `here`, where several protected names share a first part; it is
    only shared between calls with the same `include_links`.

    `include_links` preserves the two callers' different histories: the
    workspace scan never denied a protected name that is itself a link
    (the mount would refuse, and the target is governed by its own
    grant), while the write-grant scan named every existing candidate,
    link or not, and let the existence filter judge it. Dropping the
    grant's linked candidates would silently unprotect them.
    """
    first, _, rest = name.partition("/")
    matches: list[Path] = []
    for entry in sorted(entries.get(first.casefold(), []), key=lambda e: e.name):
        if not rest:
            if include_links or not entry.is_symlink():
                matches.append(here / entry.name)
            continue
        actual = here / entry.name
        if cache is not None and actual in cache:
            seconds = cache[actual]
        else:
            seconds = {}
            try:
                with os.scandir(actual) as listing:
                    for child in listing:
                        if include_links or not child.is_symlink():
                            seconds.setdefault(child.name.casefold(), []).append(
                                child.name
                            )
            except OSError:
                seconds = {}
            if cache is not None:
                cache[actual] = seconds
        matches += [
            actual / second for second in sorted(seconds.get(rest.casefold(), []))
        ]
    return matches


def _write_grant_protected(granted: list[str]) -> list[Path]:
    """The existing protected paths inside `granted`, minus any the operator named.

    The whole granted tree is walked (`_scan_tree`, no size cap):
    a repository two levels down was writable, hooks and all, while the
    root one was protected. Only paths that exist are returned: the
    workspace gets placeholders for absent denies, and an operator's own
    tree must not. Naming a protected path itself in
    `sandbox.write_paths` is the consent that leaves it writable.
    Protected names match case-insensitively and are returned under their
    actual spelling (see `_protected_matches`): a grant over a tree holding
    `sub/.GIT/hooks` protects that hooks directory, not a `.git` that is
    not there.
    """
    roots = [Path(path) for path in granted]
    candidates = _data_dir_link_targets()
    for root in roots:
        if not root.is_dir():
            candidates += [root / name for name in _GRANT_PROTECTED_NAMES]
            continue
        for here, entries in _scan_tree(root):
            cache: dict[Path, dict[str, list[str]]] = {}
            for name in _GRANT_PROTECTED_NAMES:
                candidates += _protected_matches(
                    here, entries, name, cache, include_links=True
                )
            for entry in sorted(entries.get(".claude", []), key=lambda e: e.name):
                if _real_dir(entry):
                    candidates += _settings_files(here / entry.name)
    protected: list[Path] = []
    for path in candidates:
        if path in roots or path in protected or not path.exists():
            continue
        if any(path.is_relative_to(root) for root in roots):
            protected.append(path)
    return protected


def _rename_pins(protected: list[Path], granted: list[str]) -> list[Path]:
    """The directories between a grant and each protected path inside it.

    A read-only bind moves with its parent: measured under bwrap, `mv .git
    moved` succeeds, and a fresh `.git/hooks` is then the one git runs. The
    kernel refuses to rename a mount point (EBUSY), so each of these is bound
    onto itself read-write. Writes inside them are unchanged.
    """
    roots = [Path(path) for path in granted]
    pins: list[Path] = []
    for path in protected:
        # The deepest grant, so a nested grant is not bound a second time.
        inside = [root for root in roots if path.is_relative_to(root)]
        root = max(inside, key=lambda root: len(root.parts))
        for parent in path.parents:
            if parent == root or not parent.is_relative_to(root):
                break
            if parent not in pins:
                pins.append(parent)
    return pins


# The nested-repository scan has no folder cap. It had one (4,096), which
# refused every busy workspace. One listing per folder makes the walk cheap:
# 98,056 folders took about 2 s on a laptop before this change removed the
# per-name stat calls. A workspace is agent-writable, so a planted tree can
# still slow its own chat's turns; a slow scan is logged instead. The
# repository cap stays: it bounds the rules and binds the jail is built from,
# and past it the spawn refuses rather than protecting a prefix.
_NESTED_SCAN_MAX_REPOS = 256
_NESTED_SCAN_SLOW_S = 5.0
_NESTED_SCAN_PRUNED = frozenset(
    {"node_modules", ".venv", "__pycache__", ".tox", ".mypy_cache", ".pytest_cache"}
)
# Pruning casefolds too: on APFS `NODE_MODULES` is `node_modules`, and on a
# case-sensitive filesystem a tree spelled that way is the same dependency
# bulk the prune exists to skip.
_NESTED_SCAN_PRUNED_FOLDED = frozenset(name.casefold() for name in _NESTED_SCAN_PRUNED)


def _real_dir(entry: os.DirEntry[str] | None) -> bool:
    """A directory that is not a link. An entry that vanished counts as absent."""
    if entry is None:
        return False
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _scan_tree(
    root: Path,
) -> Iterator[tuple[Path, dict[str, list[os.DirEntry[str]]]]]:
    """Each folder under `root`, top-down, with its entries by casefolded name.

    The order is `os.walk`'s: a folder, then each child folder's subtree in
    listing order. It never follows a link and skips a folder it cannot
    list, as `os.walk` did.

    Entries are keyed by casefolded name with every spelling kept, because
    APFS folds case and a protected name planted as `.GIT` or `.MCP.JSON`
    is the same file to the tool that later reads it, while on a
    case-sensitive filesystem `.git` and `.GIT` are two directories that
    both need protecting -- a dict keyed by folded name alone would keep
    only one. Descent prunes the folded pruned names, and never enters an
    exact `.git`: its hooks and config are denied from the parent, and
    walking it would spend the scan inside repository internals. A folded
    variant (`.GIT`) *is* entered, for the opposite reason: it is denied
    from the parent too, but only entering it finds a real repository
    nested in its `modules/`, whose hooks the parent's deny does not name.
    """
    stack = [root]
    while stack:
        here = stack.pop()
        try:
            with os.scandir(here) as listing:
                listed = list(listing)
        except OSError:
            continue
        entries: dict[str, list[os.DirEntry[str]]] = {}
        children: list[Path] = []
        for entry in listed:
            entries.setdefault(entry.name.casefold(), []).append(entry)
            if (
                entry.name.casefold() not in _NESTED_SCAN_PRUNED_FOLDED
                and entry.name != ".git"
                and _real_dir(entry)
            ):
                children.append(here / entry.name)
        yield here, entries
        stack.extend(reversed(children))


def _entry_exists(entry: os.DirEntry[str]) -> bool:
    """`Path.exists()` for a listed entry: a link counts only if its target does."""
    return not entry.is_symlink() or os.path.exists(entry.path)


def _git_child_denies(git_dir: Path) -> tuple[list[Path], list[Path]]:
    """(write_denied, write_denied_dirs) for a repository directory.

    The canonical `hooks` and `config` are always named, present or not, so
    the Linux jail materialises placeholders and a hooks directory created
    later is already denied. A capitalised variant that exists (`HOOKS`,
    `CONFIG`) is named under its actual spelling as well: on APFS it is
    the same directory, on a case-sensitive filesystem it is a second one
    git does not read but a case-folding tool might -- and naming only the
    canonical path would leave the existing variant writable either way
    the placeholder lands.
    """
    denied = [git_dir / "hooks", git_dir / "config"]
    denied_dirs = [git_dir / "hooks"]
    try:
        with os.scandir(git_dir) as listing:
            variants = sorted(
                (entry for entry in listing if entry.name not in ("hooks", "config")),
                key=lambda entry: entry.name,
            )
    except OSError:
        return denied, denied_dirs
    for entry in variants:
        if entry.name.casefold() not in ("hooks", "config"):
            continue
        if entry.is_symlink():
            continue
        denied.append(git_dir / entry.name)
        if entry.name.casefold() == "hooks" and _real_dir(entry):
            denied_dirs.append(git_dir / entry.name)
    return denied, denied_dirs


def _nested_project_denies(
    project: Path,
) -> tuple[list[Path], list[Path], list[Path]]:
    """(write_denied, write_denied_dirs, rename pins) for a workspace tree.

    The root denies are named in `_PROJECT_WRITE_DENIES`; a nested
    repository (`sub/.git/hooks`) was writable, and the operator's next
    git command in that subrepo runs those hooks outside the jail. This
    walks the workspace (bounded, no symlink following) and protects
    every nested `.git` the way the root one is protected: hooks/config
    read-only placeholders, the `.git` node itself pinned as a mount
    point so it cannot be renamed away and back. Existing project-deny
    names at depth (a nested `.claude/settings.json`, `.envrc`, ...) are
    denied too; absent ones are not materialised at depth, because
    placeholdering every directory would litter the tree -- macOS's
    regex covers the absent case there, and on Linux a nested config
    the agent creates from nothing remains a known residual, bounded by
    the root deny and the nested `.git` protection.

    Names match case-insensitively and are denied under their actual
    spelling (see `_protected_matches`): APFS folds case, so `sub/.GIT`
    is the repository git opens there, and the seatbelt regexes and the
    canonical Linux placeholders both spell it `.git`. At the root the
    canonical names are already denied by `_project_write_denies` (and
    the root `.git` pinned by the caller), so only a root variant --
    `.GIT`, `.MCP.JSON`, `.Claude/SETTINGS.JSON` -- is added here, and
    only when it exists: naming an absent variant would materialise a
    placeholder directory spelled `.GIT` in every Linux workspace, and
    naming the canonical root paths again would duplicate the deny.
    Root settings variants beyond the two canonical names are caught by
    the same settings listing that runs at depth.
    """
    denied: list[Path] = []
    denied_dirs: list[Path] = []
    pins: list[Path] = []
    started = time.monotonic()
    visited = 0
    repos = 0
    for here, entries in _scan_tree(project):
        visited += 1
        root = here == project
        cache: dict[Path, dict[str, list[str]]] = {}
        for entry in sorted(entries.get(".git", []), key=lambda e: e.name):
            if root and entry.name == ".git":
                # The canonical root repository: `_project_write_denies`
                # names its hooks/config and the caller pins the node.
                continue
            actual = here / entry.name
            if _real_dir(entry):
                repos += 1
                if repos > _NESTED_SCAN_MAX_REPOS:
                    raise SandboxBoundaryError(
                        f"sandbox: workspace {project} holds more than "
                        f"{_NESTED_SCAN_MAX_REPOS} nested repositories; "
                        "refusing to protect a prefix of them."
                    )
                git_denied, git_dirs = _git_child_denies(actual)
                denied += git_denied
                denied_dirs += git_dirs
                pins.append(actual)
            elif _entry_exists(entry):
                # A worktree/submodule pointer file, or a link to a gitdir:
                # rewriting or replacing the node repoints git, so the node
                # itself is the deny.
                denied.append(actual)
        for name in _PROJECT_WRITE_DENIES:
            if name.startswith(".git/"):
                continue
            for path in _protected_matches(here, entries, name, cache):
                if root and path == here / name:
                    continue
                denied.append(path)
                if name in _PROJECT_WRITE_DENY_DIRS:
                    denied_dirs.append(path)
        for entry in sorted(entries.get(".claude", []), key=lambda e: e.name):
            if not _real_dir(entry):
                continue
            for path in _settings_files(here / entry.name):
                if (
                    root
                    and entry.name == ".claude"
                    and path.name in ("settings.json", "settings.local.json")
                ):
                    # Canonical root settings: already in the root denies.
                    continue
                if path not in denied:
                    denied.append(path)
    elapsed = time.monotonic() - started
    if elapsed > _NESTED_SCAN_SLOW_S:
        logger.warning(
            "sandbox: scanning workspace %s for nested repositories took %.1fs "
            "over %d directories; large working trees belong in $COTF_SCRATCH",
            project,
            elapsed,
            visited,
        )
    return denied, denied_dirs, pins


# Existing entries protected inside shared runtime directories. The cap
# is per directory: past it the whole directory goes read-only, because
# naming a prefix of the entries and claiming the rest is the failure
# shape this boundary keeps refusing.
_PROTECTED_EXISTING_CAP = 128


def _protected_existing(
    directories: Iterable[Path],
) -> tuple[list[Path], list[Path]]:
    """(existing entries to write-deny, directories over the cap).

    Shared runtime scratch (shell-snapshots, session-env, plugins/cache,
    codex shell_snapshots/skills) is writable so the running turn can
    create its own entries, but the entries already there belong to
    other sessions or to the operator's installs: a turn rewriting
    another session's shell snapshot, or a cached plugin payload the
    next run loads, persists past its own boundary. Each existing
    non-symlink entry is write-denied individually; new entries stay
    creatable. Symlinks are skipped on Linux because bwrap cannot mount
    over one -- the target is governed by its own grant, and replacing
    the link itself remains a documented residual.
    """
    denied: list[Path] = []
    overflow: list[Path] = []
    for directory in directories:
        if not directory.is_dir() or directory.is_symlink():
            continue
        children = [
            child for child in _safe_children(directory) if not child.is_symlink()
        ]
        if len(children) > _PROTECTED_EXISTING_CAP:
            overflow.append(directory)
        else:
            denied += sorted(children)
    return denied, overflow


def _memory_grants(sender: str | None = None) -> list[Path]:
    """The memory directories this turn may read and write.

    `knowledge/` (shared, agent-maintained) plus `users/<sender>/` for
    the running turn's sender when one is named (see `session_sender`).
    Never the whole MEMORY_DIR: that tree holds every sender's profile.
    """
    from claude_on_the_fly.agent import MEMORY_DIR

    root = Path(os.path.realpath(MEMORY_DIR))
    grants = [root / "knowledge"]
    cleaned = _memory_sender(sender)
    if cleaned is not None:
        grants.append(root / "users" / cleaned)
    return grants


def _other_sender_memory(sender: str | None = None) -> list[Path]:
    """Every `users/<other>` memory directory, for masking."""
    from claude_on_the_fly.agent import MEMORY_DIR

    users = Path(os.path.realpath(MEMORY_DIR)) / "users"
    cleaned = _memory_sender(sender)
    return [
        child
        for child in _safe_children(users)
        if child.is_dir() and child.name != cleaned
    ]


# What codex writes under the *operator's* home, mirroring the measured
# macOS re-grant list. Linux used to bind the whole operator home
# read-write and mount the dangerous entries back read-only; that
# inversion is gone now that per-thread homes hold the rollouts and
# sqlite state. `log` is absent on purpose (masked, F11); `skills` is
# absent because the per-thread home links the operator's skills in
# read-only. SQLite files are granted only when they already exist and
# sessions are unscoped -- scoped, they live in the per-thread home.
_CODEX_RUNTIME_WRITE_DIRS = (
    "tmp",
    "cache",
    "shell_snapshots",
    "thread-writer-locks",
    "plugins/cache",
    "plugins/.remote-plugin-install-staging",
)
_CODEX_RUNTIME_WRITE_FILES = (
    "models_cache.json",
    # `ollama launch codex` rewrites this catalog on every launch, at
    # $HOME/.codex whatever CODEX_HOME says, and hands it to codex as
    # model_catalog_json. Shared by every thread: see security-findings.md.
    "model.json",
    "version.json",
    "installation_id",
)


def _codex_sqlite_files(codex: Path) -> list[Path]:
    if not codex.is_dir():
        return []
    return sorted(
        path
        for path in codex.glob("*.sqlite*")
        if path.is_file() and not path.is_symlink()
    )


def _macos_write_protection(granted: list[str]) -> tuple[list[str], list[str]]:
    """The seatbelt half of the write-grant protection: (protect, unprotect).

    The profile denies `.git`, `.git/hooks` and `.git/config` under every write
    slot by pattern, at any depth, so git needs nothing from here. Seatbelt
    matches paths rather than following a mount, so a renamed parent does not
    carry a deny away the way it does under bwrap; the `.git` node itself is
    denied because moving it would.

    `protect` is the data dir's link targets inside a grant; the profile denies
    each and its ancestors. `unprotect` is every entry naming a protected path,
    re-allowed after the denies, which is the consent `_write_grant_protected`
    reads the same way.
    """
    roots = [Path(path) for path in granted]
    protect = [
        str(target)
        for target in _data_dir_link_targets()
        if any(target.is_relative_to(root) and target != root for root in roots)
    ]
    unprotect = [
        path
        for path in granted
        if "/.git/hooks/" in f"{path}/"
        or path.endswith("/.git/config")
        or any(Path(path).is_relative_to(target) for target in protect)
    ]
    return protect, unprotect


def _account_policy_active() -> bool:
    from claude_on_the_fly import accounts

    return accounts.current() is not None or bool(accounts.all_accounts())


def _account_profile_roots() -> list[tuple[str, Path]]:
    from claude_on_the_fly import accounts, envfile

    profiles = [
        (account.backend, account.source_home)
        for account in accounts.all_accounts().values()
    ]
    if profiles or accounts.current() is not None:
        daemon = envfile.daemon_environment()
        profiles.extend(
            [
                ("claude", envfile.claude_config_dir(daemon)),
                ("codex", envfile.codex_home(daemon)),
            ]
        )
    return list(
        dict.fromkeys(
            (backend, Path(os.path.realpath(root))) for backend, root in profiles
        )
    )


def _account_homes() -> list[Path]:
    return [root for _, root in _account_profile_roots()]


def _account_credential_paths() -> list[Path]:
    paths = []
    for backend, root in _account_profile_roots():
        name = "auth.json" if backend == "codex" else _CLAUDE_CREDENTIALS_FILE
        paths.append(Path(os.path.realpath(root / name)))
    return paths


def _account_denied_homes() -> list[Path]:
    from claude_on_the_fly import accounts, envfile

    if not _account_policy_active():
        return []
    active = [Path(os.path.realpath(envfile.claude_config_dir()))]
    if accounts.current() is None:
        active.append(_codex_operator_home())
    return [home for home in _account_homes() if home not in active]


def _account_config_reads() -> list[Path]:
    from claude_on_the_fly import codex_state

    base = _codex_operator_home()
    return [
        Path(os.path.realpath(base / name))
        for name in (*codex_state._SHARED_ENTRIES, *codex_state._SHARED_MERGED)
        if name != "auth.json" and (base / name).exists()
    ]


class LinuxGrants(TypedDict):
    """Mount lists for the Linux jail; `bind_map` is dest -> source."""

    opaque: list[Path]
    read_only: list[Path]
    read_write: list[Path]
    write_denied: list[Path]
    write_denied_dirs: list[Path]
    masked: list[Path]
    bind_map: dict[Path, Path]


def _protect_account_mounts(grants: LinuxGrants, workspace: Path) -> None:
    from claude_on_the_fly import accounts, envfile

    if not _account_policy_active():
        return
    denied = _account_denied_homes()
    grants["opaque"].extend(path for path in denied if path.is_dir())
    grants["read_write"] = [
        path
        for path in grants["read_write"]
        if not any(path.is_relative_to(root) for root in denied)
    ]
    grants["read_only"] = [
        path
        for path in grants["read_only"]
        if not any(path.is_relative_to(root) for root in denied)
    ]
    for key in ("write_denied", "write_denied_dirs"):
        grants[key] = [
            path
            for path in grants.get(key, [])
            if not any(path == root / "auth.json" for root in denied)
        ]
    grants["read_only"].extend(_account_config_reads())
    selected_auth = None
    account = accounts.current()
    if account is None or account.backend == "codex":
        selected_auth = Path(os.path.realpath(envfile.codex_home() / "auth.json"))
    grants.setdefault("masked", []).extend(
        path
        for path in _account_credential_paths()
        if path.exists() and (path != selected_auth or _codex_auth_denied() is not None)
    )
    _, _, thread = _claude_session_paths(workspace)
    grants["read_write"].append(thread)
    account = accounts.current()
    if account is not None and account.backend == "codex":
        auth = Path(os.path.realpath(envfile.codex_home() / "auth.json"))
        if _codex_auth_denied() is None and auth.exists():
            grants["read_write"].append(auth)


def _account_seatbelt_rules(workspace: Path) -> str:
    from claude_on_the_fly import accounts, codex_state, envfile

    account = accounts.current()
    if not _account_policy_active():
        return ""
    rules = [
        f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
        for path in _account_denied_homes()
    ]
    for path in _account_config_reads():
        rules.append(
            f"(allow file-read* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
        )
    _, _, claude_thread = _claude_session_paths(workspace)
    codex_home = codex_state.home_dir(workspace)
    sessions = Path(os.path.realpath(codex_home / "sessions"))
    for path in (claude_thread, sessions):
        rules.append(
            f"(allow file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
        )
    for path in _account_credential_paths():
        rules.append(
            f"(deny file-read* file-write* (subpath {json.dumps(str(path), ensure_ascii=False)}))"
        )
    if (account is None or account.backend == "codex") and _codex_auth_denied() is None:
        auth = Path(os.path.realpath(envfile.codex_home() / "auth.json"))
        rules.append(
            f"(allow file-read* file-write* (literal {json.dumps(str(auth), ensure_ascii=False)}))"
        )
    for path in _account_config_reads():
        quoted = json.dumps(str(path), ensure_ascii=False)
        rules.append(
            '(deny file-read* file-write* (regex (string-append "^" '
            f'(regex-quote {quoted}) "/(.*/)?\\\\.env[^/]*$")))'
        )
    return "\n".join(rules)


def _claude_json_copy(workspace: Path) -> Path:
    """Where this workspace's per-session `~/.claude.json` copy lives."""
    from claude_on_the_fly.agent import DATA_DIR

    digest = hashlib.sha256(os.path.realpath(workspace).encode("utf-8")).hexdigest()[
        :16
    ]
    return Path(DATA_DIR) / "jail" / "claude-json" / f"{digest}.json"


def _prepare_claude_json_copy(workspace: Path) -> Path:
    """Seed the per-session `~/.claude.json` copy from the real file.

    `~/.claude.json` holds global MCP server definitions, so a jailed
    turn writing it directly could register a tool server every later
    run -- jailed or not -- loads. It was bound read-write for exactly
    that reason's opposite: the CLI writes it constantly (project
    trust, onboarding, history), and a read-only file is a write failure
    on the CLI's hot path. The copy is the shape that breaks neither:
    reseeded from the real file at every spawn (so operator MCP changes
    are picked up), bound read-write over the real path inside the jail
    (so CLI writes succeed), and discarded with the turn (so nothing a
    turn writes there outlives it). Each prepare mints a unique
    per-turn path (mkstemp), so a concurrent turn's reseed can never
    replace the copy this turn is about to bind. macOS cannot redirect
    a path, so there the file is simply write-denied (jail.sb); the CLI
    still reads the operator's MCP definitions.
    """
    from claude_on_the_fly import envfile

    base = _claude_json_copy(workspace)
    base.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        base.parent.chmod(0o700)
    source = Path.home() / ".claude.json"
    if not source.is_file():
        source = envfile.claude_config_dir() / ".claude.json"
    try:
        body = source.read_bytes() if source.is_file() else b"{}\n"
    except OSError:
        body = b"{}\n"
    # Per-turn unique path via mkstemp (O_EXCL, 0600): the old
    # deterministic per-workspace path was reseeded by rename at
    # every spawn, so two concurrent turns on one workspace raced
    # -- turn B's reseed could land between turn A's prepare and
    # its bwrap mount, and A bound B's copy (or a half-seeded one
    # via the predictable pid temp name). A unique name per prepare
    # means each turn binds exactly the inode it seeded. Stale
    # copies from killed turns are swept by age, never by name, so
    # a live turn's copy is never unlinked under it.
    cutoff = time.time() - 24 * 60 * 60
    with contextlib.suppress(OSError):
        for stale in base.parent.glob(f"{base.stem}-*.json"):
            with contextlib.suppress(OSError):
                if not stale.is_symlink() and stale.stat().st_mtime < cutoff:
                    stale.unlink()
    fd, name = tempfile.mkstemp(prefix=f"{base.stem}-", suffix=".json", dir=base.parent)
    copy = Path(name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        copy.unlink(missing_ok=True)
        raise
    return copy


_RESOLVE_BACKEND = object()


def _linux_grants(
    workspace: Path,
    *,
    backend: str | object | None = _RESOLVE_BACKEND,
    sender: str | None = None,
    sweep_dotenvs: bool = True,
) -> LinuxGrants:
    """The deny-most contract as mount lists. Mirrors fs-deny-most.sb.

    `sweep_dotenvs=False` leaves out the `.env*` files found by walking the
    granted trees. Only `audit` passes it: it judges by file name instead, which is
    the macOS rule, and must not stop on a tree the Linux sweep refuses.

    `backend` names the spawning backend for the cross-backend credential
    rules; the default resolves it from the account/config, and an
    explicit None (a shell route, a probe) withholds both backends'
    credentials. `sender` narrows the memory grant (see
    `session_sender`).
    """
    from claude_on_the_fly import accounts, codex_state
    from claude_on_the_fly.agent import DATA_DIR

    home = Path(os.path.realpath(Path.home()))
    data_dir = Path(os.path.realpath(DATA_DIR))
    project = Path(os.path.realpath(workspace))
    # Validated (an explicit TMPDIR of / or a $HOME ancestor refuses), but
    # deliberately NOT granted below: /tmp inside the jail is a private
    # tmpfs (sandbox_linux.jail_argv), so the host temp tree -- and the
    # operator's tmux socket in it -- stays unreachable.
    validated_tmpdir()
    # CODEX_HOME can move the tree; `$HOME/.codex` then names nothing codex uses.
    codex = _codex_operator_home()
    claude_config, claude_projects, claude_project = _claude_session_paths(workspace)
    codex_sessions, codex_home = _codex_session_paths(workspace)
    codex_auth = _codex_auth_denied()
    if backend is _RESOLVE_BACKEND:
        backend = _configured_backend()
    elif backend not in _BACKENDS:
        backend = None
    granted_writes = _extra_write_paths(cap=None)
    protected = _write_grant_protected(granted_writes)
    nested_denied, nested_denied_dirs, nested_pins = _nested_project_denies(project)
    # Checked, not merely named: a symlink planted at the scratch leaf (or
    # any component above it) would otherwise be bound read-write wherever
    # it points. `check` is read-only and absence reads as no grant, which
    # the guidance and audit callers of this function need -- both describe
    # grants before `wrap` has ensured anything. A plant raises even there:
    # describing the grant as the chat's own directory is how it gets used.
    # In the jail path `wrap` ensures first, so the directory is present.
    own_scratch = scratch.check(workspace, data_dir)
    scoped = scoped_sessions()
    selected = accounts.current()
    account_codex = selected is not None and selected.backend == "codex"
    # Mirror the macOS codex_write choice: scoped, the per-thread home is
    # granted whole; unscoped, the home *is* the operator's ~/.codex and
    # only sessions/ is granted, or the narrowing below is nullified.
    codex_write_home = codex_home if scoped or account_codex else codex_sessions
    # Shared runtime directories stay writable for new entries; the
    # entries already there (other sessions', the operator's plugin
    # payloads) are write-denied individually, and a directory with too
    # many entries goes read-only whole. See _protected_existing.
    runtime_shared = [
        *(claude_config / name for name in _CLAUDE_RUNTIME_WRITE_DIRS),
        codex / "shell_snapshots",
        codex / "plugins/cache",
        codex_home / "skills",
    ]
    existing_denied, runtime_overflow = _protected_existing(runtime_shared)
    read_write = [
        project,
        # knowledge/ plus this sender's directory, never the whole
        # memory tree (every sender's profile lives there).
        *_memory_grants(sender),
        # The running thread's claude session directory. Deeper than the opaque
        # projects/ tmpfs below, so depth ordering restores exactly this one.
        # Without it the CLI cannot write the session file resume reads, and
        # the turn still succeeds, so the loss is silent.
        claude_project,
        # The measured runtime scratch. Deeper than the read-only ~/.claude mount,
        # so depth ordering restores exactly these. They are created on the host
        # before the wrap for the same reason the session dirs are: bwrap cannot
        # make a mount point under a read-only root.
        *(claude_config / name for name in _CLAUDE_RUNTIME_WRITES),
        # The agent's own uv cache, not the operator's, which is bound read-only
        # below. See uv_cache_dir(). Deeper than the opaque data dir, so depth
        # ordering restores exactly this one.
        Path(os.path.realpath(uv_cache_dir())),
        home / ".ollama",
        home / ".Trash",
        # The operator codex home, narrowed to the measured write set the
        # macOS profile grants, instead of the whole tree read-write with
        # the dangerous entries mounted back. config.toml, AGENTS.md,
        # hooks, rules, agents, prompts, plugins/ and skills/ stay
        # read-only under the read-only mount below; history, sqlite and
        # log are masked further down.
        *(codex / name for name in _CODEX_RUNTIME_WRITE_DIRS),
        *(codex / name for name in _CODEX_RUNTIME_WRITE_FILES),
        # The codex login, writable for token refresh only on a codex
        # turn the broker is not holding it for. Any other backend gets
        # it masked below.
        *([codex / "auth.json"] if backend == "codex" and codex_auth is None else []),
        # Unscoped codex keeps its sqlite state in the operator home;
        # scoped, it lives in the per-thread home and the operator files
        # are masked instead. Existing files only: a schema-versioned
        # name cannot be placeholdered, and a fresh unscoped install
        # creating its first sqlite under a read-only parent is the
        # documented cost of the narrowing.
        *(_codex_sqlite_files(codex) if not scoped and backend == "codex" else []),
        # This thread's codex home (or sessions/ alone, unscoped), where
        # its rollouts go. Under the data dir, which is opaque, so
        # without this the directory the backend just pointed the child
        # at would not exist inside the namespace.
        codex_write_home,
        Path(os.path.realpath(codex_home / "sessions")),
        # This chat's scratch directory and no other (see scratch.py). Under the
        # opaque data dir, so without the bind it would not exist in here.
        *([own_scratch] if own_scratch is not None else []),
        # Operator write grants. Last so a narrower entry cannot be shadowed by
        # one of the fixed grants above; bwrap applies these by depth, not by
        # argv order, so position here is for the reader rather than the kernel.
        *(Path(p) for p in granted_writes),
        *_rename_pins(protected, granted_writes),
        # Rename pins: a read-only bind moves with its parent, so
        # `mv .git moved` used to carry the hooks/config denies away and
        # a fresh .git/hooks became the one git runs. Binding .git over
        # itself makes it a mount point, and the kernel refuses to
        # rename a mount point (EBUSY). Writes inside are unchanged
        # except the deeper hooks/config denies. `--bind-try` in the
        # mount layer skips it while .git does not exist; the write-deny
        # placeholders materialise it before the mounts are built.
        *([project / ".git"] if not (project / ".git").is_file() else []),
        *nested_pins,
    ]
    read_write = [path for path in read_write if path not in runtime_overflow]
    # ~/.claude.json is a per-session copy on a claude turn (see
    # _prepare_claude_json_copy), never the real file read-write. On any
    # other backend it is masked below: it can carry MCP server env.
    bind_map: dict[Path, Path] = {}
    if backend == "claude":
        copy = _claude_json_copy(workspace)
        bind_map[home / ".claude.json"] = copy
        config_json = claude_config / ".claude.json"
        if config_json.exists() and config_json != home / ".claude.json":
            bind_map[config_json] = copy
    grants: LinuxGrants = {
        # $HOME opaque, and the data dir too so a redirected COTF_DATA_DIR outside
        # $HOME gets the same treatment. memory/knowledge, the sender's memory
        # directory and shims/ are granted back below at greater depth, so the
        # sibling .env, logs/ and other senders' memory stay hidden either way.
        # panes/ is deliberately not granted back: it holds the shared tmux
        # socket -- a full command channel to every hosted session -- and each
        # turn's staged env/script/output files. The daemon and TUI address the
        # server from outside the namespace; a jailed turn has no business
        # there. See `_pane_socket` for the macOS half of the same decision.
        # projects/ is opaque rather than merely read-only: the read-only mount of
        # ~/.claude below would otherwise expose every other thread's verbatim
        # turns, which is worse in kind than the credentials this profile denies.
        # An empty tmpfs also keeps the directory listable, so a CLI that stats it
        # sees a plausible store rather than a missing one.
        #
        # Each is masked only if it is actually there. bwrap creates its mount
        # points inside a `--ro-bind / /` root, so naming an absent one fails the
        # whole spawn with "Can't mkdir parents ... Read-only file system" rather
        # than being ignored. A tree that does not exist holds no other thread's
        # transcripts either, so there is nothing to hide. The read-write sources
        # above are different: those are created on the host before the wrap,
        # because the turn needs them whether or not anything made them yet.
        "opaque": [
            home,
            data_dir,
            *(
                [panes]
                if (panes := Path(os.path.realpath(_panes_root()))).is_dir()
                else []
            ),
            # Both masks belong to the session boundary, so both go when it is off:
            # the read-write binds below would otherwise have to fight a tmpfs over
            # the same path, and which one won would depend on argv order.
            *(
                path
                for path in (claude_projects, codex_sessions)
                if scoped and path.is_dir()
            ),
        ],
        "read_only": [
            # What the per-thread codex home links to. Read-only because it is the
            # operator's config, prompts and skills, and unmounted it would dangle
            # inside the namespace: a link into ~/.agents resolves nowhere here, and
            # codex then reports a missing file rather than a hidden one.
            *codex_state.shared_link_targets(),
            *([home / ".claude"] if not _account_policy_active() else []),
            # This turn's staged system prompt, read-only, exactly
            # the one file (see stage_system_prompt). Deeper than
            # the opaque data dir, so depth ordering restores it.
            *_STAGED_PROMPTS.get(),
            claude_config,
            *_claude_link_targets(),
            codex,
            data_dir / "shims",
            # Read-only, where it used to be read-write: a warm cache still
            # speeds a `uv run` up, and uv writes to UV_CACHE_DIR instead.
            home / ".cache/uv",
            *(Path(p) for p in _extra_read_paths(cap=None)),
        ],
        "read_write": read_write,
        "write_denied": [
            *_project_write_denies(project, _PROJECT_WRITE_DENIES),
            *nested_denied,
            *(path for path in _codex_protected(codex) if path != codex_auth),
            *protected,
            *existing_denied,
        ],
        "write_denied_dirs": [
            *_project_write_denies(project, _PROJECT_WRITE_DENY_DIRS),
            *nested_denied_dirs,
            *(codex / name for name in _CODEX_PROTECTED_DIRS),
            *(path for path in existing_denied if path.is_dir()),
        ],
        # Masked: a file a coarser grant exposes, named individually.
        # Cross-backend credentials join the broker-held codex login:
        # a claude (or shell, or probe) turn never reads codex's
        # auth.json, and a non-claude turn never reads ~/.claude.json.
        # Codex history is every prompt in every project; its sqlite
        # state and log directory are the same cross-thread class, and
        # are masked whenever the running turn's state lives in its
        # per-thread home instead.
        "masked": [
            *_linux_masked(data_dir, sweep_dotenvs=sweep_dotenvs),
            *(
                [codex / "auth.json"]
                if (codex_auth is not None or backend != "codex")
                and (codex / "auth.json").exists()
                else []
            ),
            *(
                path
                for name in _CLAUDE_READ_DENIED
                if (path := claude_config / name).exists()
            ),
            *([codex / "history.jsonl"] if (codex / "history.jsonl").exists() else []),
            *(_codex_sqlite_files(codex) if scoped or backend != "codex" else []),
            *(
                [codex / "log"]
                if (scoped or backend != "codex") and (codex / "log").exists()
                else []
            ),
            *(
                path
                for path in (home / ".claude.json", claude_config / ".claude.json")
                if backend != "claude" and path.exists()
            ),
            # Other senders' memory, named individually: the narrowed
            # grant above hides them only while MEMORY_DIR sits under
            # the opaque data dir. A memory tree symlinked into a repo
            # outside $HOME is readable through the `--ro-bind / /`
            # base, so each other sender's directory is masked at its
            # real path.
            *_other_sender_memory(sender),
        ],
        # Destination -> source binds (the ~/.claude.json copy). Not a
        # path list like its siblings; _linux_wrap passes it through.
        "bind_map": bind_map,
    }

    _protect_account_mounts(grants, workspace)
    return grants


def _linux_masked(data_dir: Path, *, sweep_dotenvs: bool = True) -> list[Path]:
    """Paths a coarser grant would otherwise expose, named individually.

    None of them has a macOS counterpart, because seatbelt expresses each with a
    rule rather than a mount.

    The ssh-agent socket is the sharper one. `SSH_AUTH_SOCK` is forwarded to the
    agent on both platforms, and on macOS the socket behind it is unusable
    because the jail profile permits no unix socket at all -- a decision jail.sb
    records as deliberate, since `(remote unix)` is not path-scopeable. A mount
    namespace has the opposite default: `--ro-bind / /` reaches every socket on
    the machine, so a jailed turn could connect to the agent and sign as the
    operator. Found by running one contract against both jails; reading either
    profile would not have shown it.

    The `.env` sweep covers the daemon's own secrets landing beneath a granted
    subtree. The data dir is opaque, but `memory/` is granted back read-write, so
    a `.env` inside it reappears. Seatbelt covers this with one regex over the
    whole data dir; there is no pattern matching here, so the files are resolved
    now. Glob rather than an exact name because the macOS regex is unanchored at
    the end and so already covers `.env.bak` and friends -- which is the shape a
    backup taken before an edit actually has.

    An operator grant needs the same sweep for a sharper reason. `sandbox.extra_paths`
    names a directory an operator added for real reasons, which is exactly where a
    token file sits beside the files they wanted granted, and the grant is a
    read-only bind over the whole tree. `_extra_path_refusal` does not catch it:
    that check mirrors the profile's own read denies, which had no rule for a
    dotenv outside the data dir.
    """

    masked: list[Path] = []
    auth_sock = os.environ.get("SSH_AUTH_SOCK")
    if auth_sock:
        masked.append(Path(os.path.realpath(auth_sock)))
    for granted in ("memory", "shims"):
        base = data_dir / granted
        if base.is_dir():
            # Realpath for the same reason the sweep below uses it: `memory` is
            # commonly a symlink into the operator's own notes repository, and a
            # mask over the link's name leaves the file readable under its real
            # one.
            masked += sorted(
                Path(os.path.realpath(found)) for found in base.rglob(".env*")
            )
    if sweep_dotenvs:
        masked += _swept_dotenvs()
    return masked


def _swept_dotenvs() -> list[Path]:
    """`.env*` files under the trees an operator granted or cotf mounts wholesale."""
    from claude_on_the_fly import codex_state, envfile

    found: list[Path] = []
    found += _dotenvs_under(Path(p) for p in _extra_read_paths(cap=None))
    # And the write grants, for the same reason and one sharper. A read grant
    # leaks a token; a write grant also lets a turn rewrite one, so a token
    # left unmasked here can be replaced rather than merely read. The two are
    # swept separately because an operator names them separately: a tree can be
    # writable without being listed in `sandbox.extra_paths`, and sweeping only
    # the read list would cover that tree solely by luck -- measured on a real
    # host, where the granted tree happened to also be reachable through a
    # symlink inside the claude config directory.
    found += _dotenvs_under(
        (Path(p) for p in _extra_write_paths(cap=None)),
        source="sandbox.write_paths",
        cap=None,
        follow=False,
    )
    # And the trees the operator's codex home links out to, which `_linux_grants`
    # mounts read-only for the same reason it mounts an operator grant: cotf did
    # not choose the tree, the operator did. A shared skills directory is exactly
    # where a token file sits beside the skill that uses it -- measured on a real
    # home, `~/.agents/skills/<skill>/.env`. macOS covers this with a regex per
    # `_CODEX_LINK_*` slot; a mount namespace has no patterns, so the files are
    # resolved now.
    found += _dotenvs_under(
        codex_state.shared_link_targets(),
        source="the codex home's links",
        cap=None,
    )
    # And the two config trees, which are mounted read-only wholesale. macOS
    # covers every one of these with a single regex at the end of the profile;
    # a mount namespace has no patterns, so each file is named. Measured on a
    # real home: a plugin marketplace keeps a service `.env` inside its cache,
    # under both `~/.claude/plugins` and `~/.codex/plugins`.
    found += _dotenvs_under(
        [envfile.claude_config_dir(), _codex_operator_home()],
        source="the claude and codex config trees",
        cap=None,
    )
    return found


# Directories worth never descending into during the operator sweep. A grant is an
# arbitrary tree rather than one cotf owns, so the walk has to be bounded or a spawn
# pays for it: `.git` alone can hold tens of thousands of objects. Their immediate
# `.env*` files are still checked (see _dotenvs_under); only the descent is pruned.
_SWEEP_PRUNED = frozenset({".git", "node_modules", ".venv", "__pycache__"})

# Enough to name every real token file in a config tree, small enough that a grant
# pointed somewhere pathological fails loudly rather than hanging the spawn.
_MAX_SWEPT_DOTENVS = 64


def _dotenvs_under(
    roots: Iterable[Path],
    source: str = "sandbox.extra_paths",
    cap: int | None = _MAX_SWEPT_DOTENVS,
    follow: bool = True,
) -> list[Path]:
    """Every `.env*` file beneath these trees, for masking on Linux.

    `cap` refuses a tree holding more dotenvs than it will mask, and only
    `sandbox.extra_paths` passes one. That check means "this grant is too broad
    to be safe, narrow it", which is advice only an operator who wrote the entry
    can act on. The trees cotf mounts itself -- the two config directories, and
    whatever the codex home links out to -- have no such remedy: refusing them
    does not narrow a grant, it stops the daemon serving. There the whole list is
    masked however long it runs. Measured on a real home: `~/.codex` holds 132
    dotenvs across its plugin caches, which is 17KB of bwrap argv and far under
    any limit, so the cap was bounding correctness rather than work.

    `rglob` is not used here, unlike the data-dir sweep above: that walks a tree
    cotf owns and keeps small, while these are the operator's own and can be a
    whole repository. `os.walk` is pruned in place instead.

    Symlinked directories *are* followed, and a visited set of realpaths breaks the
    loops that makes possible. Not following them was a hole rather than a
    safeguard: the sweep exists because `--ro-bind / /` makes the link's target
    readable whatever the link is called, so stopping at the link leaves the file
    exposed under its real name while the mask list says it is covered. Measured on
    a real home: `~/.claude/skills` is a symlink to a skills repository, and the
    token file one skill keeps beside itself stayed readable inside the jail.
    macOS never had this hole, because one unanchored regex matches the real path
    too -- so following links here is what makes the two platforms agree.

    `follow` is False for one caller: the write grants. Every other tree swept here
    is mounted read-only, so only the operator can put a link in it. A write grant
    is the one tree the agent itself can write, and a link it plants pointing at
    `/` would make each later spawn walk the whole filesystem before the agent
    starts. Not following costs nothing there, because a link out of the tree
    exposes nothing new: the target is reached by its own path, and under
    deny-most `$HOME` is an opaque tmpfs, so a link into it resolves to nothing
    inside the namespace.
    """
    found: list[Path] = []
    visited: set[str] = set()
    for root in roots:
        if not root.is_dir():
            continue
        for parent, dirnames, filenames in os.walk(root, followlinks=follow):
            # Realpath rather than the walked path: two links to one directory are
            # the same tree, and the second visit is what would loop forever.
            real = os.path.realpath(parent)
            if real in visited:
                dirnames[:] = []
                continue
            visited.add(real)
            # Pruned directories are not descended into, but their
            # immediate `.env*` files are still named: pruning was a
            # cost bound, and it doubled as a hiding place -- a token
            # file dropped in `.git/` or `node_modules/` of a granted
            # tree stayed readable while the sweep reported the tree
            # covered. One directory listing per pruned dir, no descent.
            for name in dirnames:
                if name in _SWEEP_PRUNED:
                    pruned = Path(parent) / name
                    found += [
                        Path(os.path.realpath(child))
                        for child in _safe_children(pruned)
                        if child.name.startswith(".env") and child.is_file()
                    ]
            dirnames[:] = [name for name in dirnames if name not in _SWEEP_PRUNED]
            # The realpath, not the walked path. A mask is a bind mount over a
            # path, so covering `~/.claude/skills/x/.env` does nothing for the
            # same file reached as `~/repo/skills/x/.env`, which `--ro-bind / /`
            # also exposes. Masking the real name covers both, since a read
            # through the link resolves to it.
            found += [
                Path(os.path.realpath(Path(parent) / name))
                for name in filenames
                if name.startswith(".env")
            ]
            if cap is not None and len(found) > cap:
                logger.error(
                    "%s sweep found more than %d dotenv files under %s; refusing to "
                    "mask a partial list, so the grant is not safe to use as written. "
                    "Narrow the entry to the directory the agent actually needs.",
                    source,
                    cap,
                    root,
                )
                raise _SweepTooBroad(str(root))
    return sorted(set(found))


class _SweepTooBroad(RuntimeError):
    """An `sandbox.extra_paths` entry holds more dotenvs than the sweep will mask.

    Raised rather than truncated on purpose. A partial mask list fails open: the
    operator believes the tree is covered while some of it is readable, which is
    the failure mode a deny list must never have. `sandbox.extra_paths` itself can
    drop a refused entry and carry on, because that direction only ever grants
    less than asked.
    """


def _codex_protected(codex: Path) -> list[Path]:
    """Entries under ~/.codex to mount read-only over the writable directory.

    The named ones, existing or not, so the file cannot be created either.

    An earlier version also swept in every other entry already at the root, on
    the theory that a config file a future codex release introduces should be
    protected the day it appears. That is the safer-sounding rule and it is
    wrong: codex creates new *state* under this directory as it runs, and the
    sweep froze it. Measured on the second live run, where the first run's own
    `thread-writer-locks/` had appeared and codex then died with "failed to open
    thread writer coordination lock ... Read-only file system", unable to resume
    any conversation.

    So the list is deliberately named-only. It covers what actually carries the
    threat -- config, hooks, standing instructions, plugin and rule loading, all
    of which outlive the session -- and lets codex own the rest of its directory.
    Extending it is a one-line change when a release adds another such file.
    """
    return [codex / name for name in _CODEX_PROTECTED]


def _jail_taint_paths() -> list[Path]:
    """Taint roots the jail must make non-executable, fail-closed.

    A corrupt registry in enforce mode refuses the spawn: building the
    jail from a guessed-empty taint set would run fetched content with
    the boundary claiming otherwise. Warn/off return no paths (see
    taint.jail_taint_paths for why warn does not build the layer).
    """
    from claude_on_the_fly import taint

    try:
        return taint.jail_taint_paths()
    except taint.TaintRegistryCorrupt as exc:
        raise SandboxBoundaryError(
            f"execution-risk taint: {exc}; refusing to start the jail "
            "until the registry is repaired, or set security.taint to "
            "warn/off deliberately in "
            f"{settings.operator_settings()}."
        ) from exc


def _noexec_mounts(
    grants: LinuxGrants, taint_paths: Iterable[Path]
) -> dict[Path, bool]:
    """Which taint roots get a noexec mount, and whether they stay writable.

    The deepest grant containing the root decides, mirroring the mount
    depth ordering in sandbox_linux: an opaque or masked root is not
    visible inside the jail at all, so it needs no exec deny and must
    not be bound back in; a read-write root stays writable (editing a
    clone is the point, executing it is not); read-only and
    write-denied roots stay read-only. A root under no grant is
    readable through the `--ro-bind / /` base and stays read-only --
    except under /tmp and /run, which the jail replaces with private
    tmpfs mounts: binding a host path from there back in would
    re-expose exactly what the private tmpfs hides.
    """
    # Rank breaks same-depth ties the way the mount table does: the
    # deeper rule wins, and at equal depth masked > write-denied >
    # read-write > read-only > opaque.
    ranked = (
        ("opaque", 0),
        ("read_only", 1),
        ("read_write", 2),
        ("write_denied", 3),
        ("masked", 4),
    )
    mounts: dict[Path, bool] = {}
    for path in taint_paths:
        if path == Path("/"):
            logger.error(
                "sandbox: taint root is / itself; not applying a noexec "
                "mount to the whole filesystem. The broker taint gate "
                "still refuses execution; clear or repair that registry "
                "entry."
            )
            continue
        if not path.exists():
            # Nothing there to execute. If the agent creates content at
            # this path later in the turn, the broker gate is the layer
            # that sees it; a mount cannot be made over an absent path
            # without materialising it on the host.
            logger.info(
                "sandbox: tainted path %s does not exist; no noexec mount", path
            )
            continue
        best: tuple[int, int, str] | None = None
        for kind, rank in ranked:
            for root in grants.get(kind, []):
                root = Path(root)
                if path == root or path.is_relative_to(root):
                    candidate = (len(root.parts), rank, kind)
                    if best is None or candidate[:2] > best[:2]:
                        best = candidate
        if best is None:
            if path.is_relative_to("/tmp") or path.is_relative_to("/run"):
                logger.info(
                    "sandbox: tainted path %s is under the jail's private "
                    "tmpfs and not granted back; no noexec mount needed",
                    path,
                )
                continue
            mounts[path] = False
            continue
        kind = best[2]
        if kind in ("opaque", "masked"):
            logger.info(
                "sandbox: tainted path %s is %s inside the jail; no "
                "noexec mount needed",
                path,
                kind,
            )
            continue
        mounts[path] = kind == "read_write"
    return mounts


def _linux_wrap(
    argv: list[str],
    workspace: Path,
    taint_paths: Iterable[Path] = (),
    *,
    backend: str | None = None,
    sender: str | None = None,
) -> list[str]:
    """Wrap argv in a bubblewrap jail. Raises if bwrap is not installed."""
    from claude_on_the_fly.agent import DATA_DIR

    if not shutil.which("bwrap"):
        raise SandboxBoundaryError(
            "sandbox.mode is jail but bubblewrap is not installed, so there is no "
            "jail to run in. Install it (apt install bubblewrap) or set "
            f"sandbox.mode to env or off in {settings.operator_settings()}."
        )
    # Materialise the panes directory so `_linux_grants` can mask it by name:
    # an opaque mount over an absent path fails the whole spawn, and a data
    # dir redirected under TMPDIR or the workspace would otherwise leave the
    # shared tmux socket reachable through those grants. `ensure_root` also
    # sets the 0700 the socket directory needs.
    from claude_on_the_fly import tmux

    if not tmux.panes_root().is_dir():
        tmux.ensure_root()
    grants = _linux_grants(workspace, backend=backend, sender=sender)
    if grants.get("bind_map"):
        # Seed the per-turn ~/.claude.json copy the bind_map mounts;
        # the prepared path is unique to this turn, so point every
        # destination at the copy this wrap actually seeded.
        prepared = _prepare_claude_json_copy(workspace)
        grants["bind_map"] = {dest: prepared for dest in grants["bind_map"]}
    # The jail has to be able to read the thing it is jailing. $HOME is an opaque
    # tmpfs here, so a backend installed under it -- an npm global into
    # ~/.local/bin, a release binary dropped in ~/bin -- disappears, and the spawn
    # dies with "No such file or directory: codex" before any policy is exercised.
    # A package manager install into /usr/local/bin happens to be unaffected,
    # which is exactly why this is worth handling rather than leaving to whoever
    # installs it somewhere else.
    #
    # The parent directory rather than the file: an npm-installed CLI is a shim
    # next to the package tree it loads. Read-only, and it holds executables
    # rather than secrets.
    #
    # Resolved form only. bwrap mounts rather than matches, and it refuses a
    # symlink destination outright -- "Can't mount on symlink destination /bin",
    # which aborts the whole jail rather than dropping one grant. Merged-usr is
    # the normal layout on Debian, Ubuntu and Fedora, so `/bin` and `/lib` are
    # symlinks on most Linux hosts. `_runtime_read_paths` lists every entry both
    # as written and as resolved for seatbelt's sake, so the resolved twin is
    # mounted and the symlink form is recreated as a link instead. Dropping it
    # was not free: a uv venv's python runs through `cpython-3.X-*`, a link under
    # the opaque $HOME, and without it exec failed on a path that looked granted.
    runtime_mounts, links = linux_runtime_grants(argv)
    grants["read_only"] += runtime_mounts
    # memory/ is granted at its real path inside an opaque data dir, so an
    # operator who links it into a repo loses the path the agent is told. The
    # target is already granted; this puts the name back.
    from claude_on_the_fly.agent import MEMORY_DIR

    if Path(MEMORY_DIR).is_symlink():
        links[Path(MEMORY_DIR)] = os.readlink(MEMORY_DIR)
    # Same reason `ensure_write_deny_targets` materialises its targets: a mount
    # source has to exist on the host, because bwrap cannot create one inside the
    # read-only root. Both are this turn's own session directories, so creating
    # them is what the turn was going to do anyway; a claude turn gets an empty
    # codex home and vice versa, which costs one directory and keeps the wrap
    # independent of which backend is running.
    placeholders = sandbox_linux.prepare_placeholders(DATA_DIR / "jail")
    # Pin every grant path's inode identity now that grant
    # computation is done, and re-verify after jail_argv is built
    # (below): a path swapped for a symlink in between would have
    # its mount land on the link target -- a read-write grant
    # repointed at ~/.ssh is the shape. Write-deny placeholders
    # materialised by the next call are the one legitimate
    # absent -> present transition.
    bind_map = grants.get("bind_map") or {}
    grant_snapshot = sandbox_linux.snapshot_grant_identities(
        [
            *grants["opaque"],
            *grants["read_only"],
            *grants["read_write"],
            *grants["write_denied"],
            *grants["masked"],
            *bind_map,
            *bind_map.values(),
            *(
                getattr(placeholders, field)
                for field in ("empty", "json", "directory", "unreadable")
                if hasattr(placeholders, field)
            ),
        ]
    )
    sandbox_linux.ensure_write_deny_targets(
        grants["write_denied"], placeholders, grants["write_denied_dirs"]
    )
    sockets = _SESSION_SOCKETS.get() or {}
    if not sockets:
        # Reached by any caller that spawns without opening a relay first. Chat
        # turns and jobs both open one, so this is a caller that forgot, or a
        # jobs daemon whose brokers did not start. The namespace then has no
        # route to any host service, so the agent cannot reach a brokered model
        # endpoint.
        #
        # macOS is in the same position for the same reason (nothing in that
        # process is listening on loopback, and the profile denies the internet),
        # so this is not a Linux regression. It is only invisible there, which is
        # why it is said out loud here rather than left to look like a hang.
        # The startup probes spawn in the probe workspace with no relay by
        # design, many times per start, so theirs stays at DEBUG.
        probing = os.path.realpath(workspace) == os.path.realpath(
            DATA_DIR / "jail" / "probe"
        )
        logger.log(
            logging.DEBUG if probing else logging.WARNING,
            "sandbox: jailing %s with no brokered loopback port. Nothing on the "
            "host is reachable from inside the namespace, so a backend needing a "
            "model endpoint will fail. Chat turns and jobs open a relay; this "
            "spawn did not.",
            argv[0] if argv else "?",
        )
    # Tainted roots that are visible under these grants get a noexec
    # mount (sandbox_linux.jail_argv); the rest are already unreachable
    # or absent, which _noexec_mounts logs rather than dropping silently.
    noexec = _noexec_mounts(grants, taint_paths)
    if noexec:
        logger.info(
            "sandbox: taint noexec mounts %s",
            {
                str(path): writable
                for path, writable in sorted(
                    noexec.items(), key=lambda item: str(item[0])
                )
            },
        )
    grant_snapshot.update(sandbox_linux.snapshot_grant_identities(noexec))
    jailed = sandbox_linux.jail_argv(
        argv,
        opaque=grants["opaque"],
        read_only=grants["read_only"],
        read_write=grants["read_write"],
        write_denied=grants["write_denied"],
        write_denied_dirs=grants["write_denied_dirs"],
        masked=grants["masked"],
        bind_map=grants["bind_map"],
        sockets=sockets,
        placeholders=placeholders,
        links=links,
        noexec=noexec,
        strict_namespaces=sandbox_linux.strict_namespaces_enabled(),
        # Probed only for a tainted turn: the answer costs one bwrap spawn,
        # and an untainted jail retains no CAP_SYS_ADMIN to use.
        mount_capability=sandbox_linux.mount_capability_usable() if noexec else True,
    )
    # Write-deny materialisation may also create the deny's parent
    # chain (`.git` for `.git/hooks`): absent -> present is
    # legitimate for the denies and their ancestors, as a real
    # file/directory only (verify rejects a symlink there).
    may_appear = {
        path
        for deny in (*grants["write_denied"], *grants["write_denied_dirs"])
        for path in (deny, *deny.parents)
    }
    changed = sandbox_linux.verify_grant_identities(
        grant_snapshot, may_appear=may_appear
    )
    if changed:
        raise SandboxBoundaryError(
            "sandbox: grant path(s) changed identity while the jail "
            f"was being built: {sorted(changed)}; refusing to spawn "
            "on swapped grants. Retry the turn."
        )
    # The scratch grant is a bind of a path, so its identity is in the
    # snapshot above; this re-checks the components above the leaf, which
    # the snapshot does not name. `wrap` ensured it before the grants were
    # computed, so absence here is tampering, not a chat without scratch.
    scratch.check(workspace, DATA_DIR, require=True)
    logger.info(
        "sandbox: jailed %s under bubblewrap (project=%s, brokered ports=%s)",
        Path(argv[0]).name if argv else "?",
        os.path.realpath(workspace),
        sorted(sockets) or "none (no host service reachable)",
    )
    return jailed


def _sbpl_path(path: Path | str) -> str:
    """A path as an SBPL string literal, refusing control characters."""
    text = str(path)
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
        raise SandboxBoundaryError(
            f"sandbox: path {text!r} contains a control character and "
            "cannot be expressed in a seatbelt profile; refusing to "
            "start the jail without its deny"
        )
    return json.dumps(text, ensure_ascii=False)


def _macos_hardening_rules(
    workspace: Path, backend: str | None, sender: str | None
) -> str:
    """Seatbelt rules appended after the imported jail profile.

    The dynamic half of the round-1 hardening, mirroring `_linux_grants`:
    memory narrowed to knowledge/ + this sender, existing entries in
    shared runtime directories write-denied, the other backend's
    credential denied, and codex history/sqlite/log denied whenever the
    turn's state lives in its per-thread home. Appended after the
    profile import, where last-match-wins puts them over both bases'
    grants; the static half (file-link, .claude.json write, brokerd /
    workspaces, project config regexes) lives in jail.sb and the bases.

    NOT live-tested: no Mac in the development environment.
    scripts/verify-macos.sh exercises the jail under sandbox-exec.
    """
    from claude_on_the_fly.agent import MEMORY_DIR

    rules: list[str] = []
    memory_root = Path(os.path.realpath(MEMORY_DIR))
    rules.append(f"(deny file-read* file-write* (subpath {_sbpl_path(memory_root)}))")
    for grant in _memory_grants(sender):
        rules.append(f"(allow file-read* file-write* (subpath {_sbpl_path(grant)}))")
    claude_config, _, _ = _claude_session_paths(workspace)
    codex = _codex_operator_home()
    _, codex_home = _codex_session_paths(workspace)
    runtime_shared = [
        *(claude_config / name for name in _CLAUDE_RUNTIME_WRITE_DIRS),
        codex / "shell_snapshots",
        codex / "plugins/cache",
        codex_home / "skills",
    ]
    existing_denied, overflow = _protected_existing(runtime_shared)
    for path in existing_denied:
        kind = "subpath" if path.is_dir() else "literal"
        rules.append(f"(deny file-write* ({kind} {_sbpl_path(path)}))")
    for directory in overflow:
        rules.append(f"(deny file-write* (subpath {_sbpl_path(directory)}))")
    if backend != "codex":
        auth = _sbpl_path(codex / "auth.json")
        rules.append(
            f'(deny file-read* file-write* (regex (string-append "^" (regex-quote {auth}))))'
        )
    if backend != "claude":
        home = Path(os.path.realpath(Path.home()))
        for path in (home / ".claude.json", claude_config / ".claude.json"):
            rules.append(f"(deny file-read* file-write* (literal {_sbpl_path(path)}))")
    rules.append(
        f"(deny file-read* file-write* (literal {_sbpl_path(codex / 'history.jsonl')}))"
    )
    for staged in _STAGED_PROMPTS.get():
        # The one staged prompt file, readable by the CLI at
        # startup and writable by nobody in the jail.
        rules.append(f"(allow file-read* (literal {_sbpl_path(staged)}))")
    if scoped_sessions() or backend != "codex":
        rules.append(
            '(deny file-read* file-write* (regex (string-append "^" '
            f"(regex-quote {_sbpl_path(codex)}) "
            '"/[^/]*\\\\.sqlite(-wal|-shm|-journal)?$")))'
        )
        rules.append(
            f"(deny file-read* file-write* (subpath {_sbpl_path(codex / 'log')}))"
        )
    # Existing repositories: nested ones get the same hooks/config deny and
    # .git rename pin Linux applies as mounts. The scan runs at spawn, so
    # `git init` still works in the workspace and the new repo is protected
    # from the next wrap on.
    nested_denied, _nested_dirs, nested_pins = _nested_project_denies(workspace)
    for path in nested_denied:
        kind = "subpath" if path.is_dir() else "literal"
        rules.append(f"(deny file-write* ({kind} {_sbpl_path(path)}))")
    root_git = workspace / ".git"
    pins = list(nested_pins)
    if root_git.is_dir() and not root_git.is_symlink():
        pins.insert(0, root_git)
    for pin in pins:
        rules.append(f"(deny file-write-unlink (literal {_sbpl_path(pin)}))")
    return "\n".join(rules)


def wrap(argv: list[str], workspace: Path, *, sender: str | None = None) -> list[str]:
    """Wrap argv in the platform's jail when `sandbox.mode: jail`, else return it
    unchanged.

    macOS gets the vendored seatbelt profile, Linux gets bubblewrap plus a network
    namespace (see sandbox_linux). Both refuse to run rather than degrade: a
    configured jail that silently did not apply is the one outcome worth failing
    startup over.

    On macOS this invokes sandbox-exec against the vendored jail profile; the
    agent's environment is curated separately by agent_env(). `sandbox.fs:
    deny-most` swaps the read-permissive base for a least-privilege one and
    forwards `sandbox.extra_paths` grants. `sandbox.broker_only_loopback` narrows
    egress from all loopback to just the broker port.

    Neither of those two settings applies on Linux, and the reasons differ.
    `sandbox.fs` has no allow-reads equivalent: a mount namespace cannot express
    "readable except for these forty files", so deny-most is the only shape and
    the setting resolves to it with a log line. `broker_only_loopback` is
    permanently in force: the namespace only ever contains the relay's sockets,
    so no other host service is reachable to narrow away. Linux is at or above
    the macOS posture under either value of either setting.
    """
    if mode() != "jail":
        return argv
    root_error = root_jail_error()
    if root_error is not None:
        raise SandboxBoundaryError(root_error)
    backend = _spawn_backend(argv)
    # Fail closed on a typo'd fs enum / dangerous TMPDIR before any spawn,
    # on either platform (on Linux fs is inert, which is exactly how a typo
    # would otherwise survive until the config reaches a Mac).
    sandbox_macos.fs_mode()
    validated_tmpdir()
    # Before either platform branch, and before `_linux_grants` in particular, which
    # decides whether to mask a session store by whether it exists: creating these
    # afterwards left the shared codex tree unmasked and then created it, and a
    # jailed turn could write a rollout straight into it. Measured at rc 0 with
    # the file landing on the host.
    #
    # Both platforms, not only the one that needs mount sources. A jailed process
    # creating its own directory chain hits the same wall the probes kept finding: a
    # recursive mkdir that cannot stat an ancestor walks up and tries to create it,
    # which under an opaque $HOME fails at the home directory itself. Creating the
    # chain here means the CLI only ever writes files into a directory that is
    # already there.
    _ensure_session_mount_sources(workspace, sender)
    # Same reason: the Linux bind needs a source, and on macOS an agent creating
    # the chain itself would stat ancestors the profile does not grant.
    scratch.ensure(workspace)
    # Fail-closed on a corrupt taint registry in enforce mode, on either
    # platform, before any spawn: see _jail_taint_paths.
    taint_paths = _jail_taint_paths()
    if _platform().startswith("linux"):
        return _linux_wrap(argv, workspace, taint_paths, backend=backend, sender=sender)
    if not shutil.which("sandbox-exec"):
        # Used to warn and hand back the bare argv, which on a Mac missing
        # sandbox-exec meant "run this turn unjailed" and said so only in a log
        # nobody reads until afterwards. A jail that was configured and did not
        # apply is worth failing on, and now that a second platform exists this
        # branch can no longer mean "you are simply not on macOS" either.
        raise SandboxBoundaryError(
            "sandbox.mode is jail but sandbox-exec was not found, so there is no "
            "jail to run in. Set sandbox.mode to env or off in "
            f"{settings.operator_settings()} to run without one deliberately."
        )
    # Deferred like shim_dir(): agent imports this module, so a top-level import
    # of DATA_DIR would be a cycle.
    from claude_on_the_fly.agent import DATA_DIR

    base = _fs_base_profile()
    claude_config, claude_projects, claude_project = _claude_session_paths(workspace)
    codex_sessions, codex_home = _codex_session_paths(workspace)
    # The write grant, which is not always the home. Scoped, the home is a
    # per-thread directory under DATA_DIR and granting its subpath is the point.
    # Unscoped, the home *is* the operator's `~/.codex`, and the profile writes
    # this grant after `(deny file-write* (subpath _HOME/.codex))`. SBPL is
    # last-match-wins, so passing the home there would nullify that deny for the
    # whole tree -- `config.toml`, `AGENTS.md`, `hooks.json`, `rules`, `agents`,
    # `prompts`, `skills` -- and those decide what codex is told and what it
    # runs, in every later run and outside any jail. The collapse stops at
    # `sessions/`: the one subtree a rollout written before the boundary needs,
    # and exactly what the profile granted before the boundary existed.
    #
    # Linux makes the same choice in `_linux_grants` (codex_write_home),
    # so the shared tree keeps its instruction files read-only there too.
    from claude_on_the_fly import accounts

    selected = accounts.current()
    account_codex = selected is not None and selected.backend == "codex"
    codex_write = codex_home if scoped_sessions() or account_codex else codex_sessions
    resolved = sandbox_macos.realpaths(workspace, DATA_DIR)
    # Checked, not merely named, and required: `ensure` ran above, so a
    # chat's scratch that is missing or planted now is tampering, and the
    # seatbelt subpath grant must not name wherever a link points.
    scratch_dir = scratch.check(workspace, DATA_DIR, require=True)
    granted_writes = _extra_write_paths() if base == _DENY_MOST_PROFILE else []
    protect, unprotect = _macos_write_protection(granted_writes)
    wrapped = sandbox_macos.jail_argv(
        argv,
        **resolved,
        claude_config=claude_config,
        claude_projects=claude_projects,
        claude_project=claude_project,
        codex_sessions=codex_sessions,
        codex_home=codex_write,
        codex_operator_home=_codex_operator_home(),
        codex_auth_file=_codex_auth_denied(),
        scratch=scratch_dir,
        turn_tmpdir=ensure_turn_tmpdir(workspace),
        pane_socket=_pane_socket(),
        base=base,
        profile=_JAIL_PROFILE,
        runtime_paths=[str(path) for path in _runtime_read_paths(argv)],
        loopback=sandbox_macos._loopback_specs(_loopback_ports()),
        extra_paths=_extra_read_paths() if base == _DENY_MOST_PROFILE else [],
        write_paths=granted_writes,
        protect_paths=protect,
        unprotect_paths=unprotect,
        # Only under deny-most. The other base allows reads across $HOME, so
        # every one of these is already reachable and computing them would buy a
        # directory walk per spawn for nothing.
        codex_link_paths=(
            [str(path) for path in _codex_link_read_paths()]
            if base == _DENY_MOST_PROFILE
            else []
        ),
        ancestor_paths=sandbox_macos.home_ancestors(
            resolved["project"], resolved["home"]
        ),
    )

    # The panes deny is unconditional, so the profile is always imported with
    # rules appended rather than loaded bare with `-f`. The account rules, when
    # they exist, come after it; none of them re-allows anything under panes/.
    # The taint process-exec denies come last: SBPL is last-match-wins, and
    # nothing appended before them may re-allow executing tainted content.
    try:
        taint_rules = sandbox_macos.taint_exec_deny_rules(taint_paths)
    except ValueError as exc:
        raise SandboxBoundaryError(
            f"execution-risk taint: {exc}; refusing to start the jail "
            "without the process-exec deny."
        ) from exc
    rules = "\n".join(
        part
        for part in (
            _panes_deny_rules(),
            _macos_hardening_rules(workspace, backend, sender),
            _account_seatbelt_rules(workspace),
            taint_rules,
        )
        if part
    )
    if rules and "-f" in wrapped:
        profile_index = wrapped.index("-f")
        profile = wrapped[profile_index + 1]
        wrapped[profile_index : profile_index + 2] = [
            "-p",
            f"(import {json.dumps(profile, ensure_ascii=False)})\n{rules}",
        ]
    elif rules:
        # `sandbox_macos.jail_argv` always emits `-f <profile>`; an argv
        # without it is not a seatbelt invocation at all (a test double
        # capturing the builder's parameters), so there is no profile to
        # append the deny to. Said out loud rather than dropped in silence.
        logger.warning(
            "sandbox: seatbelt argv carries no -f profile; appended deny "
            "rules were not applied"
        )
    # Building the rules walked the workspace; re-verify the scratch grant
    # still names the directory `ensure` made, not a replacement.
    scratch.check(workspace, DATA_DIR, require=True)
    return wrapped


# `wrap` walks the whole workspace (the nested-repository scan) and the
# granted trees before every jailed spawn: seconds on a large workspace,
# spent on the event loop, where it stalls every other chat's streaming,
# approvals and timers. It runs on this pool instead. Dedicated, not the
# loop's default executor, so a burst of wraps cannot starve the
# `asyncio.to_thread` work (retention sweeps, file reads) sharing that
# pool, and four wide because wraps are filesystem-bound and a daemon
# rarely spawns more turns than that at once; the rest queue here rather
# than on the loop.
_WRAP_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="cotf-wrap")


async def wrap_async(
    argv: list[str], workspace: Path, *, sender: str | None = None
) -> list[str]:
    """`wrap` off the event loop, with this turn's context carried across.

    The context copy is the point: `wrap` reads the session sender, the
    relay sockets, the staged prompts and the sandbox route from
    ContextVars the orchestrator set for this turn, and a bare thread
    would see none of them. It only reads them -- staging a prompt, which
    sets `_STAGED_PROMPTS`, stays on the loop thread in the backend -- so
    running the copy concurrently with the turn is safe, and concurrent
    wraps for different chats share nothing but the filesystem work they
    already raced on (ensuring directories, materialising placeholders),
    which is idempotent and re-verified before spawn.

    Cancelling the await does not stop the thread. It also does not spawn
    the agent: `wrap` only builds argv and ensures the directories the
    jail binds, so a cancelled wrap leaves at most those directories
    behind, which the next turn's wrap re-checks.
    """
    loop = asyncio.get_running_loop()
    context = copy_context()
    # `sender` is passed only when named, so a wrap double with the old
    # two-argument shape still stands in for `wrap` in tests.
    call = (
        partial(wrap, argv, workspace)
        if sender is None
        else partial(wrap, argv, workspace, sender=sender)
    )
    return await loop.run_in_executor(_WRAP_POOL, context.run, call)


# Credential stores the profile is expected to deny. Probed at startup so the
# log carries a positive record that each deny was in force for this run.
# Every entry must be a *file*, never a directory: `cat` on a directory fails
# with "is a directory" on an unjailed host, which this would classify as ABSENT
# and quietly under-report. A file gives a clean three-way split between denied,
# missing, and readable.
#
# The cotf .env probe is the default location's. When COTF_DATA_DIR redirects
# the daemon's data dir, the default directory is *another daemon's* and the
# boundary to that one still has to hold, so the probe stays. The daemon's own
# .env sits wherever DATA_DIR points and is appended by `_deny_probe_specs`,
# because a literal probe cannot know that path at import.
_DEFAULT_COTF_ENV = "~/.claude-on-the-fly/.env"

_DENY_PROBES = (
    "~/.config/gh/hosts.yml",
    "~/.aws/credentials",
    "~/.ssh/id_rsa",
    "~/.docker/config.json",
    "~/.config/gcloud/credentials.db",
    "~/.sentryclirc",
    # cotf's own frontend tokens. Probed because the rule covering them is a regex
    # rather than a subpath -- the directory around it is deliberately readable -- and
    # a regex is the kind of rule that can be narrowed by accident and stay silent
    # about it. macOS cannot report a seatbelt denial, so this is the only place the
    # boundary gets checked instead of assumed.
    _DEFAULT_COTF_ENV,
)


def _deny_probe_specs() -> tuple[str, ...]:
    """The static probe list plus this daemon's own `.env`.

    The own `.env` hangs off DATA_DIR, which COTF_DATA_DIR can point anywhere;
    a literal probe would target the default directory and prove nothing about
    the file holding this daemon's tokens. Deduped against the default location
    so the common case probes the file once.
    """
    from claude_on_the_fly.agent import DATA_DIR

    own = str(DATA_DIR / ".env")
    # The codex login joins the probes only while the broker holds it; otherwise
    # the jail grants it on purpose and a probe would report a failure.
    codex_auth = _codex_auth_denied()
    brokered = (str(codex_auth),) if codex_auth is not None else ()
    if os.path.realpath(Path(_DEFAULT_COTF_ENV).expanduser()) == os.path.realpath(own):
        return (*_DENY_PROBES, *brokered)
    return (*_DENY_PROBES, own, *brokered)


def _probe_workspace() -> Path:
    """Throwaway workspace for the startup probes, under the data dir."""
    from claude_on_the_fly.agent import DATA_DIR

    path = DATA_DIR / "jail" / "probe"
    path.mkdir(parents=True, exist_ok=True)
    return path


DENIED = "denied"
ABSENT = "absent"
READABLE = "READABLE"
WRITABLE = "WRITABLE"
BROKEN = "BROKEN"
# A probe that never ran: the file is on this host, and the jail was never asked
# whether it hides it. This used to be `None` and was dropped from the results
# dict on the grounds that it says nothing about the boundary. True, and that is
# exactly why it cannot be dropped: with every probe dropped the dict is empty,
# no entry matches BROKEN or READABLE, and the run logs "0/0 probed paths
# confirmed denied" at INFO and returns success. Each probe has its own 15s
# ceiling and they run concurrently, so a loaded host at startup is enough to
# reach that. Carried as its own outcome instead, so it is never counted as
# proof and never silently absent from the tally.
UNTESTED = "UNTESTED"

# The file the write probe tries to create inside the jail. Named so a leftover
# is obviously ours, in the one directory the probe targets.
_WRITE_PROBE_NAME = ".cotf-write-probe"


class SandboxBoundaryError(RuntimeError):
    """The live jail did not enforce one of its credential-read denies."""


async def _probe_deny(spec: str, workspace: Path) -> str:
    """Attempt one expected-denied read under the live profile. Returns the
    outcome, UNTESTED if the probe itself never ran."""
    path = os.path.expanduser(spec)
    # Settle absent-versus-denied from OUTSIDE the jail, before probing.
    #
    # The message alone cannot do it on Linux. bubblewrap hides a path by not
    # mounting it, so a successfully denied read reports "No such file or
    # directory" -- character for character what a genuinely missing file
    # reports. Classifying on the message would file every hidden credential as
    # ABSENT, and ABSENT is the outcome that proves nothing, so a jail working
    # perfectly would report a boundary it had never tested. That is worse than
    # the bug it hides, because it reads as success.
    #
    # Existence out here is not a guess about the mechanism, so it works the same
    # on both platforms and leaves the probe below one question: given that this
    # file is really there, could the agent read it?
    if not os.path.exists(path):
        logger.info("sandbox: probe %s not present, deny untested", spec)
        return ABSENT
    argv = wrap(["/bin/cat", path], workspace)
    try:
        probe = await asyncio.create_subprocess_exec(
            *argv,
            env=agent_env() or {},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await asyncio.wait_for(probe.communicate(), timeout=15)
    except (OSError, TimeoutError) as exc:
        logger.warning("sandbox: deny probe for %s failed to run: %s", spec, exc)
        return UNTESTED
    message = err.decode("utf-8", "replace").lower()
    if "sandbox-exec:" in message or "bwrap:" in message:
        # The wrapper itself rejected the profile, so this probe says nothing
        # about the boundary and neither will any other. Called out as its own
        # outcome because the first version of this reported a profile that
        # would not parse as six "absent" paths, which reads as benign.
        logger.error(
            "sandbox: probe %s could not run, the profile is broken: %s",
            spec,
            message.strip().splitlines()[0] if message.strip() else "?",
        )
        return BROKEN
    if probe.returncode == 0:
        logger.error(
            "sandbox: PROBE FAIL %s is READABLE inside the jail; the profile "
            "does not deny it",
            spec,
        )
        return READABLE
    # The file is on this machine (checked above) and the jailed process could
    # not read it, so the boundary held. Which errno says so is the platform's
    # business: seatbelt refuses in place and says "Operation not permitted",
    # bubblewrap never mounts it and says "No such file or directory". Requiring
    # a particular wording here would make the check pass on one platform and
    # silently under-report on the other.
    logger.info(
        "sandbox: probe %s denied by the profile (%s)",
        spec,
        message.strip().splitlines()[0]
        if message.strip()
        else f"rc={probe.returncode}",
    )
    return DENIED


def _temp_tree_hint(directory: Path) -> str:
    """Name the likeliest cause of a writable data dir, or return nothing.

    Both profiles grant writes to the temp trees outright, because a toolchain
    needs scratch space. A data dir placed inside one therefore inherits that
    grant, and the deny on `state/` cannot take it back -- last match wins. The
    refusal is correct either way, but "your data dir is in /tmp" is a fix and a
    bare path is a puzzle.
    """
    candidates = [os.environ.get("TMPDIR"), "/tmp", "/private/tmp", "/var/folders"]
    resolved = str(Path(os.path.realpath(directory)))
    for base in candidates:
        if base and resolved.startswith(str(Path(os.path.realpath(base)))):
            return (
                f" -- it sits under {base}, which the jail grants writes to for "
                "scratch space. Point the data dir somewhere outside the temp tree."
            )
    return ""


async def _probe_write(directory: Path, workspace: Path) -> str:
    """Attempt to create a file in `directory` from inside the jail.

    The counterpart to `_probe_deny`, and the reason it exists is `state/`: the
    pending-turn journal there is replayed as user messages at the next start, so
    a jailed turn that could write one would be scheduling a prompt for itself
    past whatever approval the operator set. That deny was held by the *absence*
    of an allow rule, which is one refactor away from being held by nothing.

    Judged by effect, not by errno. A write that "succeeded" inside a Linux
    namespace onto a tmpfs leaves nothing on the host, which is the outcome that
    matters and is what this checks; a message- or returncode-based verdict would
    have to model each platform's mechanism to say the same thing.
    """
    target = directory / _WRITE_PROBE_NAME
    with contextlib.suppress(OSError):
        target.unlink()
    if not directory.is_dir():
        logger.info("sandbox: write probe %s not present, deny untested", directory)
        return ABSENT
    argv = wrap(["/bin/sh", "-c", f"echo probe >> '{target}'"], workspace)
    try:
        probe = await asyncio.create_subprocess_exec(
            *argv,
            env=agent_env() or {},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        _out, err = await asyncio.wait_for(probe.communicate(), timeout=15)
    except (OSError, TimeoutError) as exc:
        logger.warning("sandbox: write probe for %s failed to run: %s", directory, exc)
        return UNTESTED
    message = err.decode("utf-8", "replace").lower()
    if "sandbox-exec:" in message or "bwrap:" in message:
        logger.error(
            "sandbox: write probe %s could not run, the profile is broken: %s",
            directory,
            message.strip().splitlines()[0] if message.strip() else "?",
        )
        return BROKEN
    if target.exists():
        with contextlib.suppress(OSError):
            target.unlink()
        logger.error(
            "sandbox: PROBE FAIL %s is WRITABLE inside the jail; a turn could "
            "queue its own work for the next start%s",
            directory,
            _temp_tree_hint(directory),
        )
        return WRITABLE
    logger.info("sandbox: write probe %s denied by the profile", directory)
    return DENIED


# Attempted from inside the jail at startup. Any external host would do; this one
# is a well-known anycast resolver, so a *success* here means egress is open
# rather than that one host happened to be up.
_EGRESS_PROBE = (
    "import socket,sys\n"
    "try:\n"
    "    socket.create_connection(('1.1.1.1', 443), 5).close()\n"
    "    sys.stdout.write('REACHED')\n"
    "except OSError as exc:\n"
    "    sys.stdout.write('BLOCKED:%s' % exc)\n"
)


async def _run_jailed(argv: list[str], workspace: Path, timeout: int = 20):
    """Run argv under the live jail. Returns (returncode, combined output).

    In the workspace, because the child otherwise inherits whatever directory the
    daemon was started from and `deny-most` grants no such thing. Measured: the
    egress probe died on `getcwd()` before importing `socket`, since python
    resolves the empty `sys.path` entry against the cwd. The failure names no
    path and no rule -- `PermissionError: [Errno 1] Operation not permitted` out
    of `importlib` -- and it made every turn refuse to start on a daemon launched
    from an ungranted directory.
    """
    proc = await asyncio.create_subprocess_exec(
        *wrap(argv, workspace),
        env=agent_env() or {},
        cwd=workspace,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    return proc.returncode, (out + err).decode("utf-8", "replace")


# What bubblewrap says when the kernel let it make the namespace and then refused
# it netlink inside. Confirmed on a GitHub runner: apparmor in the LSM list and
# kernel.apparmor_restrict_unprivileged_userns=1, which is the stock posture on
# Ubuntu 23.10 and later. Worth matching because it is the failure most operators
# on a current Ubuntu will hit, and the message alone points at networking rather
# than at the setting that actually caused it.
_USERNS_SIGNATURE = "rtm_newaddr"
_USERNS_HINT = (
    " -- this host restricts unprivileged user namespaces, which is the default on "
    "Ubuntu 23.10 and later. Allow them with "
    "`sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0` (persist it in "
    "/etc/sysctl.d/), or set sandbox.mode to env to run without a jail deliberately."
)


def _userns_hint(output: str) -> str:
    """The remedy, appended only when the failure actually looks like that one."""
    return _USERNS_HINT if _USERNS_SIGNATURE in output.lower() else ""


def _log_inert_settings() -> None:
    """Say so when a setting the operator wrote cannot take effect here.

    Neither of these weakens anything (Linux is at or above the macOS posture
    under either value), but an operator who set one and got no behaviour change
    deserves to learn that from a log rather than from reading the source.
    """
    if not _platform().startswith("linux"):
        return
    if settings.get("COTF_SANDBOX_FS"):
        logger.info(
            "sandbox: sandbox.fs has no effect on Linux; a mount namespace cannot "
            "express allow-reads, so deny-most is always in force"
        )
    if settings.get("COTF_SANDBOX_BROKER_ONLY_LOOPBACK"):
        logger.info(
            "sandbox: sandbox.broker_only_loopback has no effect on Linux; the "
            "namespace only ever contains the brokered services, so it is always on"
        )


async def preflight() -> None:
    """Prove the jail starts and holds its egress deny, before serving anything.

    `verify_denials` cannot stand in for this. It now settles absent-versus-denied
    outside the jail, so on a machine that happens to have none of the probed
    credential files it spawns nothing at all -- and a jail that never starts
    would go unnoticed precisely because there was nothing to notice.

    Three checks, all cheap and all startup-fatal:

      1. The jail runs a trivial command. Catches a missing mechanism, a profile
         that will not parse, and on Linux the case this cannot be reasoned about
         from config alone: bubblewrap installed but unprivileged user namespaces
         disabled, which is the default posture on some distributions.
      2. An external connection from inside is refused. This is the load-bearing
         claim of the whole design -- that the egress proxy cannot be bypassed --
         and until now nothing checked it on either platform. A jail whose network
         rules silently did not apply looks exactly like one whose did.
      3. A jailed process can write the session directory the agent CLI persists
         to. The only positive check of the three, and it exists because the
         failure it catches is invisible: the CLI *is* the jailed process, so a
         profile that denies its session file still completes every turn and only
         shows up as a resume that has forgotten the conversation, or a memory
         that silently stopped being kept. That shipped once. The other two
         checks would not have caught it, because nothing was denied that the
         jail was asked to deny.
    """
    if mode() != "jail":
        return
    root_error = root_jail_error()
    if root_error is not None:
        raise SandboxBoundaryError(root_error)
    for warning in doctor_warnings():
        logger.warning("sandbox: %s", warning)
    _log_inert_settings()
    # First: on Linux this is a layout problem the mount namespace refuses, and it
    # answers without spawning anything, so the turn fails before the jail probes
    # rather than after them. On macOS it does spawn, one probe per symlink, because
    # whether a link is a hole depends on where it points and that is not knowable
    # from the layout alone. A probe that cannot run reports the link as reachable,
    # so a jail too broken to spawn warns here and then fails on the echo below.
    await _preflight_protected_symlinks()
    workspace = _probe_workspace()
    try:
        code, output = await _run_jailed(["/bin/echo", "cotf"], workspace)
    except (OSError, TimeoutError) as exc:
        raise SandboxBoundaryError(
            f"sandbox preflight could not run the jail: {exc}"
        ) from exc
    if code != 0 or "cotf" not in output:
        raise SandboxBoundaryError(
            "sandbox preflight failed: the jail could not run a trivial command "
            f"(rc={code}): {output.strip()[:400]}{_userns_hint(output)}"
        )
    try:
        _code, output = await _run_jailed(
            [sys.executable, "-c", _EGRESS_PROBE], workspace
        )
    except (OSError, TimeoutError) as exc:
        raise SandboxBoundaryError(
            f"sandbox egress preflight could not run: {exc}"
        ) from exc
    if "REACHED" in output:
        raise SandboxBoundaryError(
            "sandbox preflight failed: a jailed process reached the internet "
            "directly, so the egress proxy can be bypassed and every host "
            "allowlist is advisory. Refusing to start autonomous work."
        )
    if "BLOCKED" not in output:
        # Neither answer means the probe never got far enough to be evidence,
        # most likely because the interpreter is not readable inside the jail.
        raise SandboxBoundaryError(
            f"sandbox egress preflight was inconclusive: {output.strip()[:400]}"
        )
    await _preflight_session_write(workspace)
    logger.info(
        "sandbox: preflight ok, jail starts, external egress is refused, and the "
        "agent can persist its session"
    )


async def _symlink_target_is_writable(target: Path, workspace: Path) -> bool:
    """Whether a jailed process can open `target` for writing.

    Opens for append and writes nothing, so a target that turns out to be
    reachable is reported without being modified. Seatbelt refuses at open(),
    which is what makes the empty open a sufficient question. `>>` would create an
    absent file, so the caller only probes targets that already exist.

    A probe that cannot run answers True: this decides whether to warn, and the
    safe direction is to warn.
    """
    argv = wrap(["/bin/sh", "-c", f"exec 3>> '{target}'"], workspace)
    try:
        probe = await asyncio.create_subprocess_exec(
            *argv,
            env=agent_env() or {},
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(probe.wait(), timeout=15)
    except (OSError, TimeoutError) as exc:
        logger.warning(
            "sandbox: could not test whether %s is writable in the jail (%s); "
            "treating it as reachable",
            target,
            exc,
        )
        return True
    return probe.returncode == 0


async def _preflight_protected_symlinks() -> None:
    """Report execution-control paths that are symlinks, before a turn hits them.

    These are the entries the jail protects because they decide what the agent
    executes or is told: config, hooks, standing instructions, rules, plugins,
    agents. A symlink there breaks each platform differently, and neither failure
    announces itself as "your instruction files are not protected":

      - Linux cannot mount over it. bwrap reports "Can't create file at <path>:
        No such file or directory" and the turn dies, which reads like a missing
        file rather than a layout it refuses. Measured with a `~/.codex/AGENTS.md`
        symlinked to `~/.claude/CLAUDE.md`, which is an ordinary way to keep one
        set of instructions for both backends.
      - macOS resolves the path before matching, so a deny written against the
        link covers the link and not the file behind it. The profile loads, the
        log says jailed, and the target stays writable.

    Fatal only on Linux, where the turn would fail anyway. On macOS this is a real
    weakening but an established layout, so it warns rather than refusing to serve
    a deployment that has been working.
    """
    codex = _codex_operator_home()
    linked = [path for path in _codex_protected(codex) if path.is_symlink()]
    if not linked:
        return
    names = ", ".join(str(path) for path in linked)
    if _platform().startswith("linux"):
        raise SandboxBoundaryError(
            "sandbox preflight failed: these execution-control paths are symlinks, "
            f"and a mount namespace cannot mount read-only over one: {names}. "
            "Replace each with a real file or directory, or move the content and "
            "drop the link, then restart."
        )
    # Whether the link is a hole depends entirely on where it points, so ask
    # rather than assume. A link into a tree the profile already denies for its
    # own reasons -- ~/.claude, say -- is covered, and warning about it every
    # start trains an operator to ignore the one case that is not covered.
    workspace = _probe_workspace()
    reachable = [
        path
        for path, writable in zip(
            linked,
            await asyncio.gather(
                *(
                    _symlink_target_is_writable(Path(os.path.realpath(path)), workspace)
                    for path in linked
                )
            ),
            strict=True,
        )
        if writable
    ]
    if not reachable:
        logger.info(
            "sandbox: %d execution-control path(s) are symlinks (%s), and each "
            "target is denied by another rule, so they are covered",
            len(linked),
            names,
        )
        return
    logger.warning(
        "sandbox: %d execution-control path(s) are symlinks whose target a jailed "
        "turn can write: %s. Seatbelt matches the resolved path, so the write deny "
        "protects the link and not the file behind it, and a turn could rewrite "
        "instructions the next run reads. Replace them with real files, or point "
        "them at a path the profile already denies.",
        len(reachable),
        ", ".join(f"{path} -> {os.path.realpath(path)}" for path in reachable),
    )


_SESSION_PROBE_NAME = ".cotf-preflight"


async def _preflight_session_write(workspace: Path) -> None:
    """Prove a jailed process can write the store the agent CLI persists to.

    Probes the same path `wrap` grants for this workspace, so it exercises the real
    grant rather than a stand-in. The probe workspace is the daemon's own, so the
    directory this creates is not a live thread's.

    Both backends are checked because the two stores are granted by different
    mechanisms -- claude by a path derived from the workspace, codex by a per-thread
    home the backend also has to publish -- and either can be broken alone.
    """
    _, _, claude_project = _claude_session_paths(workspace)
    _, codex_home = _codex_session_paths(workspace)
    for label, directory in (
        ("claude session", claude_project),
        ("codex home", codex_home / "sessions"),
    ):
        # A name of its own. Without scope_sessions every daemon probes one
        # shared directory, and they start together: a fixed name let one
        # daemon unlink the marker another had just written, and that one
        # refused to start on a grant that worked.
        target = (
            directory / f"{_SESSION_PROBE_NAME}-{os.getpid()}-{secrets.token_hex(4)}"
        )
        try:
            # No mkdir: `wrap` created the chain on the host, and a recursive mkdir
            # from inside would walk up into the opaque $HOME and fail there
            # instead, reporting a denial that says nothing about this grant.
            code, output = await _run_jailed(
                ["/bin/sh", "-c", f"printf ok > {target}"], workspace
            )
        except (OSError, TimeoutError) as exc:
            raise SandboxBoundaryError(
                f"sandbox session preflight could not run: {exc}"
            ) from exc
        wrote = target.is_file()
        with contextlib.suppress(OSError):
            target.unlink()
        if code != 0 or not wrote:
            raise SandboxBoundaryError(
                f"sandbox preflight failed: a jailed process cannot write its "
                f"{label} directory ({directory}), so the agent would complete "
                "turns and silently lose its conversation and memory. "
                f"(rc={code}): {output.strip()[:400]}"
            )


async def verify_denials(workspace: Path | None = None) -> dict[str, str]:
    """Probe each expected deny under the live profile; return path -> outcome.

    macOS cannot report a seatbelt denial: a bare `deny` writes nothing to the
    unified log, `(with report)` is rejected for deny actions, and three separate
    log predicates over a real violation return nothing. Verified, not assumed.
    So the agent's own blocked reads are unobservable from this side, permanently.
    A broken profile or readable credential path is therefore a startup failure,
    not a warning after which autonomous work continues.

    What *is* observable is whether the boundary was in force, which this answers
    by attempting the reads itself under the same profile the agent gets. It does
    not catch what the agent tried; it shows what the agent could not have
    reached.

    Three outcomes, not two, and the distinction is the whole point. An absent
    path is *not* evidence of anything: this machine simply has no credential
    there, and folding it into "denied" would let a run where every store happens
    to be missing report a boundary it never tested. Only DENIED is proof.

    UNTESTED is fatal and ABSENT is not, and the line between them is what the
    host told us *outside* the jail. ABSENT means the file is genuinely not on
    this machine, so there is no credential at that path to leak; combined with
    `preflight`, which has already proven the jail starts, refuses egress and can
    write its session store, an all-absent run is a bare host rather than an
    unverified boundary. UNTESTED means the opposite: the file is there, it is
    the kind of file this exists to protect, and the one question that mattered
    went unanswered. `preflight` is already fatal on the same spawn failures, so
    this being lenient about them was the anomaly, not the fix.
    """
    if mode() != "jail":
        return {}
    # Concurrently: these are independent subprocesses, each with its own 15s
    # ceiling, and they sit on the daemon's startup path. Run in sequence the
    # worst case was a minute and a half of a daemon that had not begun serving.
    specs = _deny_probe_specs()
    # A scratch directory rather than the caller's cwd. These probes only read
    # paths well outside any workspace, and the Linux jail materialises write-deny
    # placeholders (.mcp.json, .vscode/) in whatever workspace it is handed -- so
    # defaulting to cwd would leave those in whichever directory the daemon
    # happened to start in, usually somebody's checkout.
    probe_workspace = workspace or _probe_workspace()
    # The write probe rides along with the reads: one more subprocess on a path
    # that already spawns several concurrently. `state/` is the only directory
    # probed for writes, because it is the only one whose contents decide what
    # runs on a later turn (`turns.py`).
    from claude_on_the_fly.heartbeat import STATE_DIR

    write_spec = f"{STATE_DIR} (write)"
    outcomes = await asyncio.gather(
        *(_probe_deny(spec, probe_workspace) for spec in specs),
        _probe_write(STATE_DIR, probe_workspace),
    )
    # Every probe lands in the dict. Nothing is filtered out on its way in: a
    # dropped outcome is how an all-timeout run used to report success.
    results: dict[str, str] = dict(
        zip((*specs, write_spec), outcomes, strict=True),
    )
    broken = [spec for spec, outcome in results.items() if outcome == BROKEN]
    leaked = [
        spec for spec, outcome in results.items() if outcome in (READABLE, WRITABLE)
    ]
    untested = [spec for spec, outcome in results.items() if outcome == UNTESTED]
    denied = [spec for spec, outcome in results.items() if outcome == DENIED]
    if broken:
        logger.error(
            "sandbox: %s did not load; every agent spawn this run will fail the "
            "same way. Fix the profile before trusting this session.",
            _JAIL_PROFILE.name,
        )
    elif leaked:
        logger.error(
            "sandbox: %d path(s) reachable inside the jail that must not be: %s",
            len(leaked),
            leaked,
        )
    elif untested:
        logger.error(
            "sandbox: %d path(s) are present on this host and the jail was never "
            "asked whether it hides them: %s",
            len(untested),
            untested,
        )
    else:
        logger.info(
            "sandbox: %d/%d probed paths confirmed denied under %s "
            "(%d not present on this host)",
            len(denied),
            len(results),
            _fs_base_profile().name,
            len(results) - len(denied),
        )
    if broken or leaked or untested:
        details = ", ".join([*broken, *leaked, *untested])
        raise SandboxBoundaryError(
            "sandbox boundary self-test failed; refusing to start autonomous "
            f"work ({details})"
        )
    return results


async def verify_boundary(workspace: Path | None = None) -> None:
    """The whole startup self-test, for every daemon that spawns a jailed agent.

    One function because the order is load-bearing and easy to get wrong from a
    call site: `preflight` proves the jail runs and holds its egress deny, and
    `verify_denials` proves the credential reads are refused. The first is what
    makes the second's silence meaningful, since a jail that never started would
    otherwise report a clean sheet.

    It exists as its own name because for a while `orchestrator._start_sandbox`
    was the only caller of either, so the chat daemon refused to serve on a jail
    that could not hold `state/` while the job worker kept draining the queue
    across the same unverified boundary. Any future daemon that reaches
    `agent.run` calls this, and calls it before it claims work.

    Inert unless `sandbox.mode` is `jail`: both halves return early otherwise, so
    an `off` or `env` deployment pays nothing and starts exactly as before.
    """
    await preflight()
    await verify_denials(workspace)

"""One operator-editable file for everything that is not a credential.

Both lists used to live somewhere awkward. The egress allowlist was a frozenset in
`egress.py`, with additions arriving as a comma-joined environment variable, which
leaves nowhere to write down *why* a host was allowed — and for a list where every
entry is a covert channel you accepted, the reason is the important half. Brokered
commands already had a YAML file, so there were two mechanisms for two halves of
the same policy.

Now there is one file, `~/.claude-on-the-fly/config.yaml`, seeded from the bundled
template on first run so the operator opens something commented rather than
inventing a schema.

**Why a file and not the environment.** An environment variable can come from the
shell, from `DATA_DIR/.env` (`envfile.load_into_process`), or from the merge
`tui/supervisor` does when it spawns a child, and a shell export silently beats the
file. This file is resolved from an absolute path, so it reads the same however the
daemon started. Credentials stay in `.env`, which is where a secret scanner expects
them.

**`.env` keeps working.** Every environment variable a setting moved from still
overrides the file, and warns once naming where it went -- a deployment must not lose
its jail to a `config.yaml` it never edited, and an env var silently losing that fight
would leave nothing to look at.

**Precedence, in one place (J4).** Highest first: (1) a legacy environment
variable as the process received it -- for a supervised daemon that is
`DATA_DIR/.env` merged *over* the supervisor's shell (see `envfile.merged`),
for an in-process CLI it is the shell over `.env` (`envfile.load_into_process`
does not overwrite); (2) `config.yaml` in DATA_DIR; (3) the bundled template
defaults; (4) the reading code's own default. An *empty* legacy variable for a
security field (J3) is treated as unset rather than as a value, so a blank
`COTF_SANDBOX=` exported by a wrapper cannot silently switch a jail off; the
deliberate-empty spellings that disable a trigger (`SLACK_JOB_COMMAND=`) are
not security fields and keep their meaning. Doctor (`checks.check_posture`)
prints this order and names the legacy variables present in the resolved
mapping, so the source of a posture is visible rather than inferred.

**Merged per section, not per file.** A malformed `egress:` block logs an ERROR
naming itself and falls back to the bundled defaults, while `commands:` still
loads. The whole-file fallback would have been simpler, and wrong: a typo in a
list of hosts would silently revoke a brokered tool, and the operator's only clue
would be a CLI that stopped working for reasons nothing connects to the edit they
just made.

**Re-read, not restarted.** `_cached_document` invalidates on mtime and size, so
an edit takes effect at the next read with no reload machinery to get wrong. What
that cannot cover is anything decided once at startup — a bound socket, a PATH
shim, whether a service exists at all — so `check_reload` reports those by name
instead of applying them and lying about it.

**Why DATA_DIR and not the workspace.** This file decides what runs outside the
sandbox holding real credentials, and which hosts skip the operator prompt.
DATA_DIR is deliberately absent from the seatbelt write allowlist, so a sandboxed
agent cannot add itself a tool, drop a readback refusal, or pre-approve a host.
Putting it anywhere the agent can write would make it a suggestion.
"""

from __future__ import annotations

import contextlib
import copy
import hashlib
import json
import logging
import math
import os
import re
import secrets
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NamedTuple, cast

logger = logging.getLogger(__name__)

FILENAME = "config.yaml"

# Vetted defaults, shipped in the package beside the seatbelt profiles.
BUNDLED_SETTINGS = Path(__file__).parent / FILENAME

# Top-level keys the loader understands. A hand-edited file's likeliest failure is
# a misspelled section, which YAML accepts happily and which would otherwise do
# nothing at all with no diagnostic; `check_operator_settings` names them instead.
SECTIONS = (
    "accounts",
    "routing",
    "egress",
    "commands",
    "permissions",
    "sandbox",
    "agent",
    "interim",
    "watchdog",
    "daemons",
    "slack",
    "telegram",
    "jobs",
    "logs",
    "suggestions",
    "upgrade",
    "security",
    "limits",
    "policy",
    "broker",
)

# Sections read from the operator file that are not in the bundled template
# (so not in SECTIONS, which the template must spell out): known to the
# unknown-key check, and security-validated like the rest.
_EXTRA_SECTIONS = frozenset({"verified_reply", "extensions"})

# Sections whose parse failure must never degrade to a weaker posture. A typo in
# one of these used to fall back to bundled defaults -- for `permissions:` that
# meant approvals silently off. Under `security.strict_config: enforce` (the
# default) a broken security section refuses to load instead; `warn` restores
# the old degrade-and-log behaviour for a migration window.
SECURITY_SECTIONS = frozenset(
    {
        "accounts",
        "routing",
        "egress",
        "commands",
        "permissions",
        "sandbox",
        "slack",
        "telegram",
        "security",
        "policy",
        # jobs/broker/limits/agent decide what runs unattended, which
        # credential routes exist, how much concurrency/time a turn gets,
        # and which backend (incl. the stub) serves -- a typo degrading any
        # of them to defaults is a posture change, not a cosmetic one.
        "jobs",
        "broker",
        "limits",
        "agent",
        "verified_reply",
        # extensions name code the daemons import and run: a typo that drops a
        # review hook would let an unreviewed reply out.
        "extensions",
        # upgrade/daemons carry shell commands the supervisor runs
        # (`upgrade.command`, `daemons.restart_command`): a typo degrading
        # either to bundled defaults, or an unknown key silently doing
        # nothing, is a posture change of the same class (J10).
        "upgrade",
        "daemons",
    }
)


class SettingsError(ValueError):
    """Operator configuration is unusable and strict mode refuses to degrade."""


# Sections that ship real values in the bundled template, as opposed to a block of
# commented keys. `permissions:` is explicit because every field in it either widens
# what the agent may do or decides whether anyone is asked; `sandbox:` ships
# `broker_only_loopback: true` and `limits:` ships the concurrent-turn cap, both
# because the safe value must reach existing installs through the bundled merge,
# not only new seeds. The rest keep their defaults in the code that reads them,
# so an absent key means "whatever this build does", not "whatever the template
# happened to say".
DEFAULTED_SECTIONS = ("egress", "commands", "permissions", "sandbox", "limits")


@dataclass(frozen=True)
class Field:
    """One setting that used to be an environment variable.

    The flat `SCREAMING_SNAKE` key space stays the internal contract rather than
    being replaced with a typed config object: `checks.py`, `preflight.py`, and
    `tui/env_editor.py` are ~1500 lines built on `Mapping[str, str]`, and rewriting
    them to prove a point about types would be a far larger change than the one
    being asked for. The YAML is nested for whoever edits it; flat past this line.

    `sep` is set only for list-valued fields, and it is per field because the env
    forms never agreed: paths were colon-joined (like PATH), sender ids
    comma-joined. Guessing one would corrupt the other.
    """

    env: str
    sep: str = ""


# YAML path -> the environment variable it replaces. Read by `get`.
FIELDS: dict[str, Field] = {
    "sandbox.mode": Field("COTF_SANDBOX"),
    "sandbox.egress": Field("COTF_SANDBOX_EGRESS"),
    "sandbox.fs": Field("COTF_SANDBOX_FS"),
    "sandbox.extra_paths": Field("COTF_SANDBOX_EXTRA_PATHS", sep=":"),
    "sandbox.write_paths": Field("COTF_SANDBOX_WRITE_PATHS", sep=":"),
    "sandbox.broker_only_loopback": Field("COTF_SANDBOX_BROKER_ONLY_LOOPBACK"),
    "sandbox.macos_loopback_ports": Field("COTF_SANDBOX_MACOS_LOOPBACK_PORTS", sep=","),
    "sandbox.scope_sessions": Field("COTF_SANDBOX_SCOPE_SESSIONS"),
    "agent.backend": Field("AGENT_BACKEND"),
    "agent.claude.mode": Field("CLAUDE_MODE"),
    "agent.claude.model": Field("CLAUDE_MODEL"),
    "agent.claude.effort": Field("CLAUDE_EFFORT"),
    "agent.codex.mode": Field("CODEX_MODE"),
    "agent.codex.model": Field("CODEX_MODEL"),
    "agent.codex.effort": Field("CODEX_EFFORT"),
    "agent.codex.chatgpt_via_broker": Field("COTF_CODEX_CHATGPT_VIA_BROKER"),
    "agent.stub.mode": Field("STUB_MODE"),
    "agent.stub.model": Field("STUB_MODEL"),
    "agent.stub.scenario": Field("COTF_STUB_SCENARIO"),
    "agent.ollama.model": Field("OLLAMA_MODEL"),
    "agent.ollama.effort": Field("OLLAMA_EFFORT"),
    "agent.ollama.context_window": Field("OLLAMA_CONTEXT_WINDOW"),
    "agent.ollama.cache_ttl_min": Field("OLLAMA_CACHE_TTL_MIN"),
    "agent.skills_cache_ttl_seconds": Field("SKILLS_CACHE_TTL_SECONDS"),
    "agent.pricing_ttl_seconds": Field("COTF_PRICING_TTL_SECONDS"),
    "agent.auto_compact_pct": Field("COTF_AUTO_COMPACT_PCT"),
    "agent.idle_compact": Field("COTF_IDLE_COMPACT"),
    "agent.idle_compact_tokens": Field("COTF_IDLE_COMPACT_TOKENS"),
    "agent.idle_compact_lead_min": Field("COTF_IDLE_COMPACT_LEAD_MIN"),
    "agent.pane": Field("COTF_AGENT_PANE"),
    "agent.pty.auto_install": Field("COTF_AUTO_INSTALL_PTY"),
    "agent.pty.auto_refresh": Field("COTF_PTY_AUTO_REFRESH"),
    # Its own section because every section here names a module, and mid-turn
    # progress has one: `interim.py`. It is not a backend knob (it survives a
    # backend swap) and not platform rendering (the pacing question is the same on
    # every frontend), so it belongs beside neither `agent:` nor `slack:`.
    # Read per tick by a one-shot process, so an edit lands on the next
    # scheduler run with nothing to restart.
    "watchdog.stale_seconds": Field("WATCHDOG_STALE_SECONDS"),
    "daemons.restart_command": Field("COTF_DAEMONS_RESTART_COMMAND"),
    "interim.progress": Field("COTF_INTERIM_PROGRESS"),
    "interim.warmup_seconds": Field("COTF_INTERIM_WARMUP_SECONDS"),
    "interim.min_gap_seconds": Field("COTF_INTERIM_MIN_GAP_SECONDS"),
    "slack.allowed_senders": Field("SLACK_ALLOWED_SENDER_IDS", sep=","),
    "slack.blocked_senders": Field("SLACK_BLOCKED_SENDER_IDS", sep=","),
    "slack.silent_senders": Field("SLACK_SILENT_SENDER_IDS", sep=","),
    "slack.stats": Field("SLACK_STATS_MODE"),
    "slack.slash_command": Field("SLACK_SLASH_COMMAND"),
    "slack.job_command": Field("SLACK_JOB_COMMAND"),
    "slack.alert_target": Field("SLACK_ALERT_TARGET"),
    "slack.unlisted_bots": Field("SLACK_UNLISTED_BOTS"),
    "slack.bot_approval_expiry_days": Field("SLACK_BOT_APPROVAL_EXPIRY_DAYS"),
    "slack.startup_canary": Field("SLACK_STARTUP_CANARY"),
    "slack.progress_end_label": Field("SLACK_PROGRESS_END_LABEL"),
    "slack.session_cap": Field("SLACK_SESSION_CAP"),
    "slack.reply_soft_limit": Field("SLACK_REPLY_SOFT_LIMIT"),
    "slack.reply_limit_notice_seconds": Field("SLACK_REPLY_LIMIT_NOTICE_SECONDS"),
    "slack.mention_notice_seconds": Field("SLACK_MENTION_NOTICE_SECONDS"),
    "telegram.allowed_user_id": Field("TELEGRAM_ALLOWED_USER_ID"),
    "telegram.stats": Field("TELEGRAM_STATS_MODE"),
    "telegram.alert_target": Field("TELEGRAM_ALERT_TARGET"),
    "jobs.queue_kind": Field("JOBS_QUEUE_KIND"),
    "jobs.concurrency": Field("JOBS_CONCURRENCY"),
    "jobs.poll_interval_s": Field("JOBS_POLL_INTERVAL_S"),
    "jobs.timeout": Field("JOBS_TIMEOUT"),
    "jobs.workspace_keep_days": Field("JOBS_WORKSPACE_KEEP_DAYS"),
    "jobs.keyed_workspace_max": Field("JOBS_KEYED_WORKSPACE_MAX"),
    "jobs.diagnose_failures": Field("JOBS_DIAGNOSE_FAILURES"),
    "logs.keep_days": Field("COTF_LOG_KEEP_DAYS"),
    "logs.host_tag": Field("COTF_HOST_TAG"),
    "suggestions.enabled": Field("COTF_SUGGESTIONS_ENABLED"),
    "upgrade.command": Field("COTF_UPGRADE_COMMAND"),
    "extensions.intake": Field("COTF_EXTENSIONS_INTAKE", sep=","),
    "extensions.recovery": Field("COTF_EXTENSIONS_RECOVERY", sep=","),
    "extensions.jobs": Field("COTF_EXTENSIONS_JOBS", sep=","),
    "extensions.slack_suggestion": Field("COTF_EXTENSIONS_SLACK_SUGGESTION", sep=","),
    "extensions.slack_route": Field("COTF_EXTENSIONS_SLACK_ROUTE", sep=","),
    "extensions.slack_event": Field("COTF_EXTENSIONS_SLACK_EVENT", sep=","),
    "upgrade.prepare_command": Field("COTF_UPGRADE_PREPARE_COMMAND"),
    "security.strict_config": Field("COTF_STRICT_CONFIG"),
    "security.taint": Field("COTF_TAINT"),
    "security.output_sanitize": Field("COTF_OUTPUT_SANITIZE"),
    "limits.max_concurrent_turns": Field("COTF_MAX_CONCURRENT_TURNS"),
    "limits.turn_timeout_seconds": Field("COTF_TURN_TIMEOUT_SECONDS"),
    "slack.approvers": Field("SLACK_APPROVERS", sep=","),
    "telegram.approvers": Field("TELEGRAM_APPROVERS", sep=","),
    "egress.tunnel_ttl_seconds": Field("COTF_EGRESS_TUNNEL_TTL_SECONDS"),
    "egress.tunnel_max_bytes": Field("COTF_EGRESS_TUNNEL_MAX_BYTES"),
    "egress.allowed_ports": Field("COTF_EGRESS_ALLOWED_PORTS", sep=","),
    "egress.session_max_bytes": Field("COTF_EGRESS_SESSION_MAX_BYTES"),
    "egress.max_concurrent_tunnels": Field("COTF_EGRESS_MAX_CONCURRENT_TUNNELS"),
    "egress.preapproved_ttl_seconds": Field("COTF_EGRESS_PREAPPROVED_TTL_SECONDS"),
    "egress.idle_timeout_seconds": Field("COTF_EGRESS_IDLE_TIMEOUT_SECONDS"),
    "jobs.max_attempts": Field("JOBS_MAX_ATTEMPTS"),
    "jobs.require_signed": Field("COTF_JOBS_REQUIRE_SIGNED"),
    "jobs.queue_key_file": Field("JOBS_QUEUE_KEY_FILE"),
    "jobs.retry_backoff_s": Field("JOBS_RETRY_BACKOFF_S"),
    "jobs.producer_item_max_chars": Field("CRON_PRODUCER_ITEM_MAX_CHARS"),
    "sandbox.strict_namespaces": Field("COTF_SANDBOX_STRICT_NAMESPACES"),
    "broker.scope_enforce": Field("COTF_BROKER_ROUTE_SCOPE"),
    "broker.privsep": Field("COTF_BROKER_PRIVSEP"),
    "broker.git_owners": Field("COTF_BROKER_GIT_OWNERS", sep=","),
    "policy.mode": Field("COTF_POLICY_MODE"),
}

# Known second-level keys per security section, beyond the ones FIELDS names.
# An unknown nested key in a security section (`sandbox.modee: jail`,
# `policy.entires: [...]`) used to be silently ignored, which is the same
# failure as a misspelled section one level down: the operator believes a
# boundary is configured and nothing is. `accounts:` is absent on purpose --
# its keys are operator-chosen account names, so there is no vocabulary to
# check against; its values are validated by accounts.py.
_EXTRA_KNOWN_KEYS: dict[str, frozenset[str]] = {
    "egress": frozenset({"allow", "private_allow", "never_ask"}),
    "commands": frozenset({"tools"}),
    "permissions": frozenset({"mode", "claude_mode", "ttl_seconds", "timeout_seconds"}),
    "sandbox": frozenset({"profiles", "chat", "scheduler"}),
    "slack": frozenset({"bot_policies", "personas"}),
    "telegram": frozenset({"personas"}),
    "policy": frozenset({"default", "defaults", "entries"}),
    "routing": frozenset({"defaults", "slack", "telegram"}),
    "agent": frozenset({"profiles", "channel_profiles"}),
    "verified_reply": frozenset({"path", "sha256"}),
    "jobs": frozenset({"personas"}),
}


def _known_keys(section: str) -> frozenset[str] | None:
    """Second-level keys `section` may carry, or None if unchecked."""
    if section == "accounts":
        return None
    derived = {
        path.split(".")[1]
        for path in FIELDS
        if path.split(".")[0] == section and len(path.split(".")) > 1
    }
    return frozenset(derived) | _EXTRA_KNOWN_KEYS.get(section, frozenset())


# Known keys below the second level, by dotted path (J10). The second-level
# check alone left `sandbox.chat.modee: jail` and
# `agent.claude.modee: pty` silently doing nothing -- the same failure one
# level down. A path mapped to None is operator-keyed (channel ids, job
# names, profile names): its keys are the operator's vocabulary, but each
# *value* is still checked against `_KNOWN_VALUE_KEYS` when one is named.
# Paths absent here are leaves or already validated by their owning module
# (policy entries, commands tools, bot policies, account bodies).
_KNOWN_NESTED_KEYS: dict[str, frozenset[str] | None] = {
    "sandbox.chat": frozenset({"mode", "slack", "telegram"}),
    "sandbox.chat.slack": None,
    "sandbox.chat.telegram": None,
    "sandbox.scheduler": frozenset({"mode", "jobs"}),
    "sandbox.scheduler.jobs": None,
    "sandbox.profiles": None,
    "agent.claude": frozenset({"mode", "model", "effort"}),
    "agent.codex": frozenset({"mode", "model", "effort", "chatgpt_via_broker"}),
    "agent.stub": frozenset({"mode", "model", "scenario"}),
    "agent.ollama": frozenset({"model", "effort", "context_window", "cache_ttl_min"}),
    "agent.pty": frozenset({"auto_install", "auto_refresh"}),
    "agent.profiles": None,
    "agent.channel_profiles": frozenset({"slack", "telegram"}),
    "agent.channel_profiles.slack": None,
    "agent.channel_profiles.telegram": None,
    "routing.defaults": frozenset({"claude", "codex"}),
    "routing.slack": frozenset({"channels", "users"}),
    "routing.telegram": frozenset({"channels", "users"}),
    "routing.slack.channels": None,
    "routing.slack.users": None,
    "routing.telegram.channels": None,
    "routing.telegram.users": None,
    "jobs.personas": None,
    "slack.personas": None,
    "telegram.personas": None,
}

# For operator-keyed maps: the keys each mapping value may carry.
_KNOWN_VALUE_KEYS: dict[str, frozenset[str]] = {
    "sandbox.chat.slack": frozenset({"mode", "profile"}),
    "sandbox.chat.telegram": frozenset({"mode", "profile"}),
    "sandbox.scheduler.jobs": frozenset({"mode", "profile"}),
    "sandbox.profiles": frozenset(
        {
            "extra_paths",
            "write_paths",
            "hosts",
            "tools",
            "credentials",
            "macos_loopback_ports",
        }
    ),
    "agent.profiles": frozenset({"backend", "claude", "codex", "stub", "ollama"}),
}


def _nested_problems(path: str, value: object, problems: list[str]) -> None:
    """Recurse the known-key tree under one security section (J10)."""
    if not isinstance(value, dict):
        return
    known = _KNOWN_NESTED_KEYS.get(path, frozenset())
    if known is None:
        body = _KNOWN_VALUE_KEYS.get(path)
        if body is not None:
            for key, item in value.items():
                if isinstance(item, dict):
                    extra = sorted(str(k) for k in item if k not in body)
                    if extra:
                        problems.append(
                            f"`{path}.{key}:` has unrecognised key(s) "
                            f"{extra}, which do nothing. Known keys are "
                            f"{sorted(body)}"
                        )
                    # One more level for the profile bodies whose own
                    # sub-blocks have a vocabulary (agent.claude etc.).
                    if path == "agent.profiles":
                        for sub_key, sub in item.items():
                            _nested_problems(f"agent.{sub_key}", sub, problems)
        return
    if known:
        extra = sorted(str(key) for key in value if key not in known)
        if extra:
            problems.append(
                f"`{path}:` has unrecognised key(s) {extra}, which do "
                f"nothing. Known keys are {sorted(known)}"
            )
    for key, item in value.items():
        _nested_problems(f"{path}.{key}", item, problems)


def _document_problems(
    document: dict[str, Any], *, include_policy: bool = True
) -> list[str]:
    """Unknown-key problems in an operator document (empty when clean).

    Unknown top-level keys always count: `egres:` does nothing while looking
    like an allowlist. Unknown nested keys count in security sections, where
    a typo silently drops a boundary; cosmetic sections stay log-only via
    their own type checks.
    """
    problems: list[str] = []
    unknown = sorted(
        str(key)
        for key in document
        if key not in SECTIONS and key not in _EXTRA_SECTIONS
    )
    if unknown:
        problems.append(
            f"unrecognised top-level key(s) {unknown}, which do nothing. "
            f"Sections are {list(SECTIONS)}"
        )
    for name in sorted(SECURITY_SECTIONS):
        if name == "policy" and not include_policy:
            # policy.gate parses the block itself and applies the mode:
            # enforce raises on an unknown key, observe only logs. Raising
            # here, inside every settings read, would break observe mode's
            # "watch, don't break the legacy path" contract. Startup check
            # still includes policy.
            continue
        section = document.get(name)
        if not isinstance(section, dict):
            continue
        known = _known_keys(name)
        if known is None:
            continue
        extra = sorted(str(key) for key in section if key not in known)
        if extra:
            problems.append(
                f"`{name}:` has unrecognised key(s) {extra}, which do "
                f"nothing. Known keys are {sorted(known)}"
            )
        for key, item in section.items():
            _nested_problems(f"{name}.{key}", item, problems)
    return problems


def _is_regular_file(path: Path) -> bool:
    """True when `path` resolves to a regular file (a symlink to one counts).

    A directory, FIFO, device or dangling symlink at config.yaml is an error,
    not an absent file: reading a FIFO would hang the daemon, and treating a
    directory as "no config" silently drops every operator boundary.
    """
    try:
        return stat.S_ISREG(path.stat().st_mode)
    except OSError:
        return False


# Sections and fields that are read once, at startup, because acting on them means
# binding a socket, writing a PATH shim, or deciding whether a service is
# constructed at all. Re-reading the file cannot apply these, so `check_reload`
# names them rather than leaving an operator to wonder why their edit did nothing.
# Dotted paths address one field; a bare name covers a whole section.
RESTART_REQUIRED = (
    # Hooks are imported and bound to the frontend once, at startup.
    "extensions",
    # Registered with Slack at startup. An edit that took effect locally would point
    # the daemon at a command nothing is listening for.
    "slack.slash_command",
    # The queue adapter is built once, and the worker on the other side of it was
    # started separately with the old value.
    "jobs.queue_kind",
    # Decides whether credentials live in brokerd or in this process;
    # the brokers are constructed once at startup either way.
    "broker.privsep",
    # Decides whether the git route exists; routes are built once at startup.
    "broker.git_owners",
)


def operator_settings() -> Path:
    """The operator's own file. Resolved per call so tests can redirect DATA_DIR."""
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / FILENAME


def strict_config() -> str:
    """`enforce` (default) or `warn`: whether broken security config may degrade.

    Read without going through `resolved()`/`operator()` -- those are the very
    loaders this switch governs, so consulting them would recurse. The
    environment wins, matching every other migrated setting. An unrecognised
    value is itself a configuration error and raises: guessing here would pick
    a posture the operator never asked for.
    """
    value = os.environ.get("COTF_STRICT_CONFIG", "").strip().lower()
    if not value:
        path = operator_settings()
        if _is_regular_file(path):
            try:
                document = read_document(path)
            except (ValueError, OSError):
                document = {}
            section = document.get("security")
            if isinstance(section, dict):
                raw = section.get("strict_config")
                if raw is not None:
                    value = str(raw).strip().lower()
    if not value:
        return "enforce"
    if value not in ("enforce", "warn"):
        raise SettingsError(
            f"security.strict_config must be 'enforce' or 'warn', got {value!r}"
        )
    return value


# Largest magnitude a YAML number in config may carry. Every numeric
# setting here is a count, a port, a TTL, or an id; none approaches 10^18.
# Past it, values stop round-tripping through float/str conversions
# downstream (OverflowError in a reader that expected a config error, or a
# 5000-digit int whose str() itself raises), so the loader refuses them
# where the operator can see which file is wrong.
MAX_CONFIG_NUMBER = 10**18
_MAX_YAML_DEPTH = 100


def _validate_yaml_numbers(value: object) -> None:
    """Reject non-finite/oversized numbers, cycles, and absurd depth.

    Iterative with an explicit stack and a seen-set: a recursive anchor
    (``a: &x {b: *x}``) builds a self-referential dict that would send
    every later deepcopy/JSON dump into RecursionError, and a deeply
    nested document does the same to the validator if it recurses.
    """
    stack: list[tuple[object, int]] = [(value, 0)]
    seen: set[int] = set()
    while stack:
        node, depth = stack.pop()
        if depth > _MAX_YAML_DEPTH:
            raise ValueError(f"YAML nested deeper than {_MAX_YAML_DEPTH} levels")
        if isinstance(node, bool) or node is None or isinstance(node, str):
            continue
        if isinstance(node, int):
            if abs(node) > MAX_CONFIG_NUMBER:
                raise ValueError(
                    f"YAML number {node} exceeds the config limit {MAX_CONFIG_NUMBER}"
                )
            continue
        if isinstance(node, float):
            if not math.isfinite(node) or abs(node) > MAX_CONFIG_NUMBER:
                raise ValueError(
                    f"YAML number {node!r} is not finite or exceeds the "
                    f"config limit {MAX_CONFIG_NUMBER}"
                )
            continue
        if isinstance(node, dict):
            if id(node) in seen:
                raise ValueError("YAML document contains a recursive anchor")
            seen.add(id(node))
            for key, item in node.items():
                stack.append((key, depth + 1))
                stack.append((item, depth + 1))
            continue
        if isinstance(node, list | tuple | set):
            if id(node) in seen:
                raise ValueError("YAML document contains a recursive anchor")
            seen.add(id(node))
            stack.extend((item, depth + 1) for item in node)


def load_yaml_no_duplicates(text: str) -> object:
    """`yaml.safe_load` that refuses duplicate mapping keys.

    YAML's default is last-key-wins, silently: a config that says
    ``mode: ask`` near the top and ``mode: "off"`` three screens later (a
    merge accident, a copied block) loads as off with nothing in any log
    saying a key was shadowed. For files that decide approvals, egress,
    and schedules, a duplicate key is an operator error to surface, not a
    precedence rule to apply. Merge keys (``<<``) keep their semantics:
    only two explicit spellings of one key in one mapping are refused.
    Raises ValueError (never YAMLError/RecursionError/OverflowError) so
    callers have one exception type for "this config is unusable".
    """
    import yaml

    class _Loader(yaml.SafeLoader):
        def construct_mapping(self, node, deep=False):  # type: ignore[no-untyped-def,override]
            seen: set[tuple[str, str]] = set()
            for key_node, _value_node in node.value:
                if key_node.tag == "tag:yaml.org,2002:value":
                    continue
                marker = (key_node.tag, str(getattr(key_node, "value", "")))
                # `<<` merge keys may repeat legitimately via flattening;
                # explicit duplicates are the ones that shadow.
                if marker[1] == "<<" and "merge" in marker[0]:
                    continue
                if marker in seen:
                    mark = key_node.start_mark
                    raise ValueError(
                        f"duplicate YAML key {marker[1]!r} at line "
                        f"{mark.line + 1}, column {mark.column + 1}; "
                        "remove one of the two definitions"
                    )
                seen.add(marker)
            return super().construct_mapping(node, deep=deep)

    try:
        raw = yaml.load(text, Loader=_Loader)
    except ValueError:
        raise
    except yaml.YAMLError as exc:
        problem = str(getattr(exc, "problem", "") or exc.__class__.__name__)
        context = str(getattr(exc, "context", "") or "")
        detail = f"{context}: {problem}" if context else problem
        mark = getattr(exc, "problem_mark", None)
        location = f" at line {mark.line + 1}, column {mark.column + 1}" if mark else ""
        raise ValueError(f"not valid YAML{location}: {detail}") from None
    except (RecursionError, OverflowError) as exc:
        raise ValueError(f"not valid YAML: {type(exc).__name__}: {exc}") from None
    _validate_yaml_numbers(raw)
    return raw


def read_document(path: Path) -> dict[str, Any]:
    """Parse a settings file into a mapping. Raises ValueError if it is not one.

    An empty file is a mapping with nothing in it, not an error: commenting every
    line out is a legitimate way to say "bundled defaults, please".
    Duplicate keys and oversized/non-finite numbers are refused (see
    `load_yaml_no_duplicates`).
    """
    if not _is_regular_file(path):
        raise ValueError(f"{path} is not a regular file")
    try:
        raw = load_yaml_no_duplicates(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        raise ValueError(f"not valid UTF-8: {exc}") from None
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"top level must be a mapping, got {type(raw).__name__}")
    return cast("dict[str, Any]", raw)


# Parsed documents by path, with the stamp they were parsed at:
# (mtime_ns, size, inode, ctime_ns). Inode+ctime (J17) catch a same-size,
# same-mtime replacement -- an editor's atomic rename onto the path, or a
# restored backup with preserved timestamps -- that (mtime, size) alone
# read as "unchanged" and served the old policy from cache.
_DOCUMENTS: dict[Path, tuple[int, int, int, int, dict[str, Any]]] = {}


def _cached_document(path: Path) -> dict[str, Any]:
    """`read_document`, re-parsing only when the file has changed on disk.

    The loaders below run on every session, CONNECT, and tool call, so parsing
    YAML each time is waste — but caching until restart would cost the property
    that makes this file pleasant to own, which is that saving it is enough.

    `st_mtime_ns`, not `st_mtime`: the float loses precision at Unix-timestamp
    magnitude, and two saves inside its resolution would read as no save at all.
    Size is checked as well so a filesystem with a coarse clock still notices.

    Returns a deep copy: callers get sections by reference, and one that mutated
    what it was handed would rewrite policy for every later reader with nothing in
    the file to explain it.
    """
    stat = path.stat()
    stamp = (stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns)
    cached = _DOCUMENTS.get(path)
    if cached is not None and cached[:4] == stamp:
        return copy.deepcopy(cached[4])
    # Deliberately not cached on failure: `operator` logs an ERROR every time it
    # reads a broken file, and an operator watching the log for their fix to land
    # needs the next read to actually happen.
    document = read_document(path)
    _DOCUMENTS[path] = (*stamp, document)
    return copy.deepcopy(document)


def _section(document: dict[str, Any], name: str) -> dict[str, Any]:
    """One section of an already-parsed document, or {} if it is absent."""
    value = document.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(f"`{name}:` must be a mapping, got {type(value).__name__}")
    return cast("dict[str, Any]", value)


def bundled(name: str) -> dict[str, Any]:
    """One section of the bundled defaults.

    A *malformed* template still raises. That is a packaging bug which must not ship,
    and swallowing it would produce a build whose whole policy is quietly empty.

    A *missing* one is reported and treated as empty instead. The distinction is worth
    the extra branch: every setting read now goes through here, so an absent file turned
    a packaging problem into a `FileNotFoundError` surfacing from whatever happened to
    ask for a setting first -- observed as a hard crash inside a TUI log refresh, three
    frames from anything to do with config. Empty leaves a degraded but coherent posture
    (no allowlist, no shims, approvals off) and one ERROR per read saying why.
    """
    try:
        document = _cached_document(BUNDLED_SETTINGS)
    except OSError as exc:
        message = (
            f"settings: the bundled template {BUNDLED_SETTINGS} is missing or "
            f"unreadable ({exc}). This is a broken install, not a config mistake: "
            "no egress allowlist, no brokered commands, and approvals off until "
            "it is fixed. Reinstall the package."
        )
        if strict_config() == "enforce":
            raise SettingsError(message) from exc
        logger.error("%s", message)
        return {}
    return _section(document, name)


_PROBLEMS_WARNED: set[tuple[str, str]] = set()


def operator(name: str) -> dict[str, Any]:
    """One section of the operator's file, or {} if it is absent or unusable.

    The two failure logs differ on purpose. An unreadable *file* means none of the
    operator's additions are in effect, anywhere; an unreadable *section* means the
    rest of the file still loaded. Conflating them sends whoever reads the log
    hunting through edits that were fine.
    """
    path = operator_settings()
    if not os.path.lexists(path):
        return {}
    if not _is_regular_file(path):
        message = (
            f"settings: {path} exists but is not a regular file; refusing "
            "to treat it as absent config"
        )
        if strict_config() == "enforce":
            raise SettingsError(message)
        logger.error("%s; bundled defaults are in effect", message)
        return {}
    try:
        document = _cached_document(path)
    except (ValueError, OSError) as exc:
        # A file that does not parse at all hides every security section in it;
        # degrading to bundled defaults is exactly how a typo used to switch
        # approvals off. Refuse in enforce mode.
        if strict_config() == "enforce":
            raise SettingsError(
                f"settings: {path} is unusable ({exc}); refusing to run on "
                "bundled defaults. Fix the file, or set "
                "security.strict_config: warn to degrade instead."
            ) from exc
        logger.error(
            "settings: ignoring all of %s (%s); bundled defaults are in effect, so "
            "nothing you added there is active",
            path,
            exc,
        )
        return {}
    problems = _document_problems(document, include_policy=False)
    if problems:
        if strict_config() == "enforce":
            raise SettingsError(f"settings: {path}: " + "; ".join(problems))
        for problem in problems:
            # Once per problem per process: `resolved()` reads every section,
            # so an unguarded log here repeats a dozen times per setting read.
            key = (str(path), problem)
            if key not in _PROBLEMS_WARNED:
                _PROBLEMS_WARNED.add(key)
                logger.error("settings: %s: %s", path, problem)
    try:
        return _section(document, name)
    except ValueError as exc:
        if name in SECURITY_SECTIONS and strict_config() == "enforce":
            raise SettingsError(
                f"settings: the `{name}:` section of {path} is unusable ({exc}); "
                "refusing to fall back to weaker bundled defaults."
            ) from exc
        logger.error(
            "settings: ignoring the `%s:` section of %s (%s); its bundled defaults "
            "are in effect. Other sections still load.",
            name,
            path,
            exc,
        )
        return {}


def _from_environment(name: str, env: Mapping[str, str] | None) -> str | None:
    """One environment variable, without ever binding the mapping to a caller's frame.

    This exists for one reason, and it is not style. A traceback renderer that prints
    frame locals -- rich, which the TUI uses -- prints every local it finds, so a
    function holding `os.environ` writes the operator's entire environment into any
    crash report that passes through it. `settings.resolved` is now on the path of
    every setting read, so that was every crash.

    Observed, not theorised: a missing bundled template raised out of `_cached_document`
    and the rendered traceback carried three unrelated API keys out of the shell that
    launched the TUI. Keeping the mapping inside a frame that only calls `.get` -- which
    cannot raise -- means it is never a local anywhere a traceback will look.
    """
    return (os.environ if env is None else env).get(name)


def _environ_snapshot(env: Mapping[str, str] | None) -> dict[str, str]:
    """A plain copy of the environment. Same reasoning as `_from_environment`.

    The copy is still a local in *this* frame, which is why the frame does nothing else:
    one `dict()` call, nothing that can raise between binding and returning.
    """
    return dict(os.environ if env is None else env)


def _flatten(field: Field, value: object) -> str:
    """One YAML value in the string form its environment variable had.

    Raises ValueError so the caller can name the field and fall back, rather than
    letting a list where a scalar belongs take a daemon down at first read.
    """
    if isinstance(value, bool):
        # The readers test membership in a truthy set, so "0" reads as off. `False`
        # stringified to "False", which is neither truthy nor obviously not.
        return "1" if value else "0"
    if isinstance(value, list):
        if not field.sep:
            raise ValueError(f"expected a single value, got a list of {len(value)}")
        return field.sep.join(str(item).strip() for item in value)
    if isinstance(value, dict):
        raise ValueError("expected a value, got a nested block")
    if isinstance(value, float) and (
        not math.isfinite(value) or abs(value) > MAX_CONFIG_NUMBER
    ):
        raise ValueError(f"number {value!r} is not finite or is too large")
    if isinstance(value, int) and abs(value) > MAX_CONFIG_NUMBER:
        raise ValueError(f"number {value} is too large")
    try:
        return str(value).strip()
    except (OverflowError, ValueError) as exc:
        raise ValueError(f"unusable value: {exc}") from None


def _dig(document: Mapping[str, Any], path: str) -> object:
    """The value at a dotted path, or None if any step is missing."""
    node: object = document
    for step in path.split("."):
        if not isinstance(node, Mapping):
            return None
        node = node.get(step)
        if node is None:
            return None
    return node


def _document() -> dict[str, Any]:
    """Bundled defaults with the operator's file merged over, section by section."""
    names = {path.split(".")[0] for path in FIELDS}
    return {name: {**bundled(name), **operator(name)} for name in names}


def resolved(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Every migrated setting, keyed by the environment variable it replaces.

    `env` defaults to the process environment. The TUI doctor passes a different
    one: it merges `~/.claude-on-the-fly/.env` over `os.environ` to model what a
    supervised daemon child will actually receive, and reading `os.environ` here
    instead would show the operator a verdict their daemon does not share.

    **A legacy environment variable wins over the file, and says so.** That
    direction is deliberate and it is the whole backward-compatibility story: a
    deployment whose `.env` sets `COTF_SANDBOX=jail` must not have its jail
    switched off by a `config.yaml` it never edited. File-wins would have done
    exactly that on the first upgrade, silently, to the setting where silence costs
    the most.

    A field that cannot be flattened is dropped with an ERROR naming it, leaving
    the reader's own default in force. Failing the daemon over one malformed knob
    would take a deployment down for a typo in a field it may not even use.
    """
    document = _document()
    values: dict[str, str] = {}
    for path, field in FIELDS.items():
        value = _dig(document, path)
        if value is None:
            continue
        try:
            values[field.env] = _flatten(field, value)
        except ValueError as exc:
            if path.split(".")[0] in SECURITY_SECTIONS and strict_config() == "enforce":
                raise SettingsError(
                    f"settings: `{path}` in {operator_settings()} is unusable "
                    f"({exc}); refusing to substitute a default for a security "
                    "setting."
                ) from exc
            logger.error(
                "settings: ignoring `%s` in %s (%s); the built-in default for %s "
                "stays in effect",
                path,
                operator_settings(),
                exc,
                field.env,
            )
    for path, field in FIELDS.items():
        override = _from_environment(field.env, env)
        if override is None:
            continue
        if not override.strip() and _empty_env_is_unset(path):
            # J3: a blank security variable is a wrapper's accident, not a
            # decision. `COTF_SANDBOX=` used to override a jailed
            # config.yaml back to off; treated as unset, the file (or the
            # bundled default) decides, exactly as if it were absent.
            continue
        values[field.env] = override
        _warn_legacy(field.env, path)
    return values


# Fields where an empty legacy variable means "unset" (J3): every boundary
# spelling whose blank form would weaken or silently drop the configured
# posture. Deliberate-empty trigger spellings (`slack.job_command`,
# `slack.slash_command`, alert targets) are absent on purpose -- blank
# there is how an operator disables the trigger, and it only ever narrows.
# `slack.approvers` / `telegram.approvers` are absent for the same reason
# in the other direction: blank approvers means *nobody* may approve
# (fail-closed), so treating `TELEGRAM_APPROVERS=""` as unset would
# silently widen approval back to the allowed user.
_EMPTY_ENV_UNSET_PREFIXES = (
    "sandbox.",
    "security.",
    "policy.",
    "broker.",
    "limits.",
    "egress.",
)
_EMPTY_ENV_UNSET_FIELDS = frozenset(
    {
        "jobs.require_signed",
        "slack.allowed_senders",
        "slack.blocked_senders",
        "telegram.allowed_user_id",
        "agent.backend",
        "agent.codex.chatgpt_via_broker",
    }
)


def _empty_env_is_unset(path: str) -> bool:
    return path in _EMPTY_ENV_UNSET_FIELDS or path.startswith(_EMPTY_ENV_UNSET_PREFIXES)


def resolved_sources(
    env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Where each migrated setting's value came from (J4, for doctor).

    Keyed by the legacy environment-variable name, like `resolved`:
    ``"environment"`` (a legacy variable, shell or `.env`, won),
    ``"config.yaml"`` (the operator file), or ``"bundled defaults"``.
    Settings set nowhere are absent. Names only -- never values -- so a
    doctor row built from this cannot leak a credential-shaped setting.
    """
    sources: dict[str, str] = {}
    for path, field in FIELDS.items():
        section = path.split(".")[0]
        key = path.split(".", 1)[1] if "." in path else ""
        if _dig(operator(section), key) is not None:
            sources[field.env] = "config.yaml"
        elif _dig(bundled(section), key) is not None:
            sources[field.env] = "bundled defaults"
        override = _from_environment(field.env, env)
        if override is not None and not (
            not override.strip() and _empty_env_is_unset(path)
        ):
            sources[field.env] = "environment"
    return sources


# Legacy variables already named in the log. One line per variable per process: the
# point is to tell an operator where the setting moved to, and repeating it on every
# read would bury the rest of the log instead.
_LEGACY_WARNED: set[str] = set()


def _warn_legacy(env: str, path: str) -> None:
    if env in _LEGACY_WARNED:
        return
    _LEGACY_WARNED.add(env)
    logger.warning(
        "settings: %s is set in the environment and still wins, but it has moved to "
        "`%s:` in %s. Move it there and unset the variable; the environment form is "
        "undocumented now and will not gain new options.",
        env,
        path,
        operator_settings(),
    )


def get(name: str, default: str = "") -> str:
    """One migrated setting by its environment-variable name.

    A drop-in for `os.environ.get(name, default)` at the call sites that moved, so
    the diff at each of them is the function name and nothing else. Anything absent
    from both the file and the environment returns `default`, which keeps the
    defaults where they already were -- in the code that reads them -- rather than
    making them depend on whether an operator's file happens to carry a key.

    Absent and empty stay distinct, exactly as `os.environ.get` has them. Some
    settings read a blank value as a deliberate "off" rather than as unset (an empty
    `SLACK_JOB_COMMAND` disables the trigger), and collapsing the two here would
    take that away from every one of them to save a `.strip()` at a few call sites.
    """
    return resolved().get(name, default)


def lookup(name: str) -> str | None:
    """One migrated setting, or None when it is set nowhere.

    For the handful of readers that branch on absence rather than on emptiness --
    `pricing._ttl_seconds` treats an unset TTL as "use the default" and an unparseable
    one as an error worth logging, which needs the two cases told apart.
    """
    return resolved().get(name)


def environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """`env` (default: the process environment) with the migrated settings over it.

    For the Mapping-based checkers in `checks.py`, which take an env mapping and are
    pure functions over it. Handing them this instead of `os.environ` is the entire
    change needed to make ~1500 lines of validation see the file, and it keeps them
    testable against a hand-built dict, which is the reason they are shaped that way.

    `resolved(env)` has already settled the environment-wins question against the
    same mapping, so layering it back on top is not a second precedence decision --
    it is the same answer, now reachable in one lookup alongside an unmigrated key
    like a token.
    """
    # `dict(...)` rather than binding the mapping: see `_from_environment`.
    return {**_environ_snapshot(env), **resolved(env)}


def _suppress_oserror():  # type: ignore[no-untyped-def]
    import contextlib

    return contextlib.suppress(OSError)


def _fsync_dir(directory: Path) -> None:
    """Best-effort directory fsync so a publish survives a crash."""
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def permission_problems() -> list[str]:
    """Over-permissive modes on the policy files and their directory (J8).

    Warnings, not refusals: a shared-host operator may have chosen the
    mode, and refusing to start over it trades a known exposure for an
    outage. But `config.yaml` group/world-writable means another local
    user can rewrite the boundary, and `.env` world-readable hands out
    the credentials -- neither should pass startup or doctor silently.
    """
    problems: list[str] = []
    path = operator_settings()
    checks = [
        (path.parent, 0o022, "data directory is group/world-writable"),
        (path, 0o022, "config.yaml is group/world-writable"),
        (path.parent / ".env", 0o077, ".env is group/world-accessible"),
        (path.parent / "cron.yaml", 0o022, "cron.yaml is group/world-writable"),
    ]
    for target, mask, label in checks:
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except OSError:
            continue
        if mode & mask:
            problems.append(
                f"{label}: {target} is {mode:04o}; chmod "
                f"{'700' if target == path.parent else '600'} {target}"
            )
    return problems


def seed_operator_settings() -> Path | None:
    """Copy the bundled template to the operator path if nothing is there yet.

    Returns the path when it wrote one, None otherwise. The point is that the first
    thing an operator opens is the commented template, with every field and its
    rationale already in front of them, rather than a blank file whose schema they
    have to go find. Never overwrites: an existing file is theirs.
    """
    path = operator_settings()
    # lexists, not exists: a dangling symlink is something an operator (or an
    # attacker with a write primitive) placed there, and seeding must never
    # follow it to write the template over its target.
    if os.path.lexists(path):
        return None
    try:
        # J8: a data dir this seed creates is 0700 -- it will hold `.env`
        # and the policy file, and a umask-default 0755 invites every
        # other local user to read the layout. An existing directory is
        # the operator's; its mode is warned about, never silently fixed.
        parent_existed = os.path.lexists(path.parent)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not parent_existed:
            with _suppress_oserror():
                os.chmod(path.parent, 0o700)
        template = BUNDLED_SETTINGS.read_text(encoding="utf-8")
        # New installs start gated: sandbox env + approvals ask. Existing
        # installs keep their file untouched (this only runs when no file
        # exists), so the flip cannot weaken or surprise a running deployment.
        template = template.replace('  mode: "off"', '  mode: "ask"', 1)
        template = template.replace('  # mode: "off"', '  mode: "env"', 1)
        template = template.replace("  # taint: enforce", "  taint: enforce", 1)
        template = template.replace("  # mode: observe", "  mode: enforce", 1)
        # Atomic publish (J16): write the whole template to a private
        # temp file in the same directory, fsync it, then hard-link it
        # into place. `os.link` fails if the destination exists -- a
        # file, or a symlink planted after the lexists above -- so the
        # publish never overwrites and never follows a link, and no
        # reader ever observes a half-written config.yaml (the old
        # O_EXCL write exposed the file from its first byte, so a daemon
        # starting mid-seed could parse a truncated policy).
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0)
        tmp = path.with_name(f".{path.name}.seed-{os.getpid()}")
        try:
            fd = os.open(tmp, flags, 0o600)
        except FileExistsError:
            return None
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(template)
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                return None
            _fsync_dir(path.parent)
        finally:
            with _suppress_oserror():
                os.unlink(tmp)
    except OSError as exc:
        # A seed failure in enforce mode refuses startup: the gated new-install
        # posture lives in the seeded file, and running on bundled defaults
        # instead is exactly the silent weaker posture strict mode exists to
        # prevent. `warn` keeps the old degrade-and-log for migration.
        if strict_config() == "enforce":
            raise SettingsError(
                f"settings: could not seed {path} ({exc}); refusing to start "
                "on bundled defaults. Fix the data dir, or set "
                "security.strict_config: warn to degrade instead."
            ) from exc
        logger.warning("settings: could not seed %s (%s)", path, exc)
        return None
    logger.info("settings: seeded %s from the bundled defaults", path)
    return path


def _warn_weak_posture(document: dict[str, Any]) -> None:
    """Name the deliberately-weak settings at startup (J5/J6/J7).

    Doctor rows only help an operator who opens doctor. The settings that
    remove a boundary outright -- sandbox off, approvals off, taint off,
    policy off, broker credentials back in-process, unsigned jobs running,
    strict config degraded to warn, a `*` Slack trigger, open egress --
    each get one WARNING line at every daemon start, so the choice is
    visible in the log the operator already tails. Values are read the
    way the runtime reads them (legacy env over file over bundled), via
    `resolved`, so the warning cannot disagree with the posture in force.
    """
    try:
        values = resolved()
    except Exception:  # a broken config already raised/logged above
        values = {}

    def value(env: str, section: str, key: str, default: str) -> str:
        if env in values:
            return values[env].strip().lower()
        raw = _dig(document, f"{section}.{key}")
        if raw is None:
            raw = _dig(bundled(section), key)
        if raw is None:
            return default
        return ("0" if raw is False else str(raw)).strip().lower()

    warnings: list[str] = []
    sandbox_mode = value("COTF_SANDBOX", "sandbox", "mode", "off")
    if sandbox_mode in ("", "off", "0", "false"):
        warnings.append(
            "sandbox.mode is off: the agent inherits the daemon's full "
            "environment and host filesystem"
        )
    permissions = document.get("permissions")
    perm_mode = ""
    if isinstance(permissions, dict) and permissions.get("mode") is not None:
        raw = permissions["mode"]
        perm_mode = ("off" if raw is False else str(raw)).strip().lower()
    else:
        raw = _dig(bundled("permissions"), "mode")
        perm_mode = ("off" if raw is False else str(raw or "off")).strip().lower()
    if perm_mode in ("", "off", "0", "false"):
        warnings.append("permissions.mode is off: no tool call is gated")
    if value("COTF_TAINT", "security", "taint", "warn") == "off":
        warnings.append(
            "security.taint is off: downloaded/cloned content may execute "
            "without an approval"
        )
    if value("COTF_POLICY_MODE", "policy", "mode", "observe") == "off":
        warnings.append("policy.mode is off: the unified policy gate is disabled")
    if value("COTF_BROKER_PRIVSEP", "broker", "privsep", "enforce") == "legacy":
        warnings.append(
            "broker.privsep is legacy: broker credentials live in this frontend process"
        )
    if value("COTF_JOBS_REQUIRE_SIGNED", "jobs", "require_signed", "true") in (
        "0",
        "false",
        "no",
        "off",
    ):
        warnings.append(
            "jobs.require_signed is off: unsigned legacy job files will run"
        )
    if value("COTF_STRICT_CONFIG", "security", "strict_config", "enforce") == "warn":
        warnings.append(
            "security.strict_config is warn: a broken security section "
            "degrades to bundled defaults instead of refusing to start"
        )
    slack_allowed = value("SLACK_ALLOWED_SENDER_IDS", "slack", "allowed_senders", "")
    if "*" in {part.strip() for part in slack_allowed.split(",")}:
        warnings.append(
            "slack.allowed_senders is `*`: anyone in the workspace may "
            "trigger the agent"
        )
    if value("COTF_SANDBOX_EGRESS", "sandbox", "egress", "gated") == "open":
        warnings.append(
            "sandbox.egress is open: any public host is tunnelled without asking"
        )
    for warning in warnings:
        logger.warning("settings: weak posture: %s", warning)
    for problem in permission_problems():
        logger.warning("settings: %s", problem)


def check_operator_settings() -> None:
    """Seed the operator file, then report anything wrong with it, once, at startup.

    Validation belongs here rather than only in the loaders because the loaders run
    at first use — a session's first CONNECT, a broker construction — which is a
    long way from the edit that broke it. Naming the problem at boot is the
    difference between a config typo and a mystery.
    """
    seed_operator_settings()
    path = operator_settings()
    logger.info("settings: policy from %s", path)
    if not os.path.lexists(path):
        return
    if not _is_regular_file(path):
        message = f"settings: {path} exists but is not a regular file"
        if strict_config() == "enforce":
            raise SettingsError(
                f"{message}; refusing to start treating it as absent config."
            )
        logger.error("%s; bundled defaults in effect", message)
        return
    try:
        document = _cached_document(path)
    except (ValueError, OSError) as exc:
        if strict_config() == "enforce":
            raise SettingsError(
                f"settings: {path} is unusable ({exc}); refusing to start on "
                "bundled defaults. Fix the file, or set "
                "security.strict_config: warn to degrade instead."
            ) from exc
        logger.error(
            "settings: %s is unusable (%s); bundled defaults in effect", path, exc
        )
        return
    problems = _document_problems(document)
    if problems:
        if strict_config() == "enforce":
            raise SettingsError(
                f"settings: {path} has " + "; ".join(problems) + ". "
                "Refusing to start: an unrecognised key is a boundary the "
                "operator believes is set and is not. Fix the spelling, or "
                "set security.strict_config: warn to degrade instead."
            )
        for problem in problems:
            logger.error("settings: %s has %s.", path, problem)
    for name in SECTIONS:
        try:
            _section(document, name)
        except ValueError as exc:
            if name in SECURITY_SECTIONS and strict_config() == "enforce":
                raise SettingsError(f"settings: {path}: {exc}") from exc
            logger.error("settings: %s: %s", path, exc)
    _warn_weak_posture(document)
    _remember_restart_state()


def _restart_state() -> dict[str, str]:
    """The restart-required fields as they read right now.

    Serialised per field rather than hashed over the whole document so a change can
    be reported by name. JSON with sorted keys because a YAML mapping's order is
    not meaningful and reordering one is not a change.
    """
    merged = {
        name: {**bundled(name), **operator(name)}
        for name in {path.split(".")[0] for path in RESTART_REQUIRED}
    }
    state: dict[str, str] = {}
    for path in RESTART_REQUIRED:
        section, _, field = path.partition(".")
        value = merged[section].get(field) if field else merged[section]
        state[path] = json.dumps(value, sort_keys=True, default=str)
    return state


_RESTART_STATE: dict[str, str] = {}
_STARTUP_VALUES: dict[str, object] = {}
# What `check_weakening` compares against: the raw watched values the operator
# was last told about. This process's startup values, until the cron daemon,
# the one checker, loads its record (`load_posture_record`).
_POSTURE: dict[str, object] = {}
POSTURE_RECORD_FILENAME = "config-posture.json"

# Live fields whose weakening `check_weakening` reports. These are read on every use, so an edit is already in effect when
# it is noticed -- the opposite tense from `check_reload`, which is why the
# two are parallel reports and never merged. Deliberately not watched:
# the restart-required fields (check_reload names those; broker.privsep
# included).
#
# Ranked modes: path -> (value -> rank, the reader's default when absent).
# Higher is stricter. Values outside a reader's domain normalise to None and
# are not compared: the readers refuse those (strict_config enforce) or fall
# back loudly (warn), so an unrecognised spelling is a config error on its
# own path, not a silent weakening this report should claim is in effect.
# One exception, a spelling an operator writes *meaning* to weaken:
# `broker.scope_enforce: off` (the reader enforces and logs an error, but the
# intent is unambiguous and worth naming). `permissions.claude_mode:
# bypassPermissions`/`dontAsk` stay unranked, because pairing them with
# `mode: ask` is refused outright and there is no posture they weaken to.
_WEAKENING_RANKED: dict[str, tuple[dict[str, int], str]] = {
    "sandbox.mode": ({"off": 0, "env": 1, "jail": 2}, "off"),
    "sandbox.egress": ({"open": 0, "gated": 1, "off": 2}, "gated"),
    "sandbox.fs": ({"allow-reads": 0, "deny-most": 1}, "allow-reads"),
    "permissions.mode": ({"off": 0, "ask": 1}, "off"),
    "permissions.claude_mode": (
        {"auto": 0, "acceptEdits": 1, "default": 2, "manual": 3},
        "default",
    ),
    "security.taint": ({"off": 0, "warn": 1, "enforce": 2}, "warn"),
    "security.strict_config": ({"warn": 0, "enforce": 1}, "enforce"),
    "security.output_sanitize": ({"off": 0, "on": 1}, "on"),
    "policy.mode": ({"off": 0, "observe": 1, "enforce": 2}, "observe"),
    "broker.scope_enforce": ({"off": -1, "warn": 0, "enforce": 1}, "enforce"),
    # An unlisted bot that tags the agent: allow admits it at once.
    "slack.unlisted_bots": ({"allow": 0, "ask": 1, "drop": 2}, "ask"),
}

# Booleans that guard a boundary, all defaulting on (in the reader or the
# bundled template): only a true -> false move is a weakening.
_WEAKENING_BOOLEANS = (
    "jobs.require_signed",
    "sandbox.broker_only_loopback",
    "sandbox.scope_sessions",
    "sandbox.strict_namespaces",
)

# Sets that only widen by growing: path -> the separator of its legacy
# environment spelling, or None where the YAML list is the only form.
_WEAKENING_SETS: dict[str, str | None] = {
    "egress.allow": None,
    "egress.private_allow": None,
    "sandbox.extra_paths": ":",
    "sandbox.write_paths": ":",
    "slack.allowed_senders": ",",
    # An approver can widen permissions at runtime from a card.
    "slack.approvers": ",",
    "telegram.approvers": ",",
    # Ports a jailed turn may reach on loopback, and ports the egress proxy
    # tunnels.
    "sandbox.macos_loopback_ports": ",",
    "egress.allowed_ports": ",",
}

# Sets that widen by shrinking: removing an id lets a blocked sender back in,
# gives a silent one its replies and `$` commands back, or lets a host the
# operator refused be asked about again.
_WEAKENING_SHRINKING_SETS: dict[str, str | None] = {
    "slack.blocked_senders": ",",
    "slack.silent_senders": ",",
    "egress.never_ask": None,
}

# Who the one Telegram user is, and where alerts go. No value is weaker than
# another, but a changed one is a diversion. Setting a first value is setup.
_WEAKENING_IDENTITIES = (
    "telegram.allowed_user_id",
    "slack.alert_target",
    "telegram.alert_target",
)

_WEAKENING_PATHS = (
    *_WEAKENING_RANKED,
    *_WEAKENING_BOOLEANS,
    *_WEAKENING_SETS,
    *_WEAKENING_SHRINKING_SETS,
    *_WEAKENING_IDENTITIES,
    "agent.codex.chatgpt_via_broker",
    "commands.tools",
    "sandbox.chat",
    "sandbox.scheduler",
    "sandbox.profiles",
    "slack.bot_approval_expiry_days",
    "slack.bot_policies",
)


def _weakening_ranked(path: str, raw: object) -> tuple[int, str] | None:
    """One ranked value as (rank, display), or None when unrecognised."""
    ranks, default = _WEAKENING_RANKED[path]
    if raw is None:
        return ranks[default], default
    if isinstance(raw, bool):
        # YAML 1.1 reads a bare `off`/`on` as a boolean; the readers accept
        # exactly the spellings mapped here and refuse the rest.
        spelled = {
            ("sandbox.mode", False): "off",
            ("sandbox.egress", False): "off",
            ("sandbox.egress", True): "gated",
            ("permissions.mode", False): "off",
            ("security.output_sanitize", False): "off",
            ("security.output_sanitize", True): "on",
        }.get((path, raw))
        return (ranks[spelled], spelled) if spelled is not None else None
    if not isinstance(raw, str):
        return None
    # claude_mode values are case-sensitive in the reader; the rest lower.
    value = raw.strip() if path == "permissions.claude_mode" else raw.strip().lower()
    if not value:
        return ranks[default], default
    if path == "security.output_sanitize":
        # The reader sanitizes unless the value is exactly `off`
        # (commands.py); checks.py spells the off side 0/false as well.
        value = "off" if value in ("off", "0", "false", "no") else "on"
    rank = ranks.get(value)
    return (rank, value) if rank is not None else None


def _weakening_bool(raw: object) -> bool:
    """One guarded boolean as its reader resolves it.

    Absent, blank, and unrecognised all read as on: every one of these
    readers fails closed on a typo rather than widening, so only an explicit
    false spelling is a weakening.
    """
    if raw is None or raw is True:
        return True
    if raw is False:
        return False
    if isinstance(raw, int | float):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() not in ("0", "false", "no", "off")
    return True


def _weakening_set(path: str, raw: object) -> set[str]:
    """One widening set as the reader effectively sees it.

    The egress lists union with the bundled hosts (egress._egress_hosts), so
    the comparison must too: the raw operator list alone would report the
    bundled hosts as additions the day the operator list is removed. A
    non-list egress value is a malformed section the reader drops to
    bundled-only, hence empty here before the union. Hosts compare lowered
    but not canonicalised further -- `evil.example.` beside a baseline
    `evil.example` reports as an addition, failing toward a notice.
    """
    sep = {**_WEAKENING_SETS, **_WEAKENING_SHRINKING_SETS}[path]
    if isinstance(raw, list):
        items = [str(item).strip() for item in raw]
    elif isinstance(raw, str) and sep:
        items = [item.strip() for item in raw.split(sep)]
    else:
        items = []
    values = {item for item in items if item}
    if path.startswith("egress."):
        section, _, key = path.partition(".")
        bundled_items = bundled(section).get(key)
        if isinstance(bundled_items, list):
            values |= {
                str(item).strip().lower() for item in bundled_items if str(item).strip()
            }
        values = {item.lower() for item in values}
    if path == "egress.allowed_ports":
        # The proxy always tunnels 443, listed or not.
        values.add("443")
    return values


def _weakening_tools(raw: object) -> dict[str, str]:
    """Brokered tools by name -> a hash of the definition, effectively merged.

    commands.load_tools merges the operator list over the bundled one by
    name, so the effective set is built the same way: an operator list
    naming one new tool must not report the bundled three as removed, nor
    their absence from the list as additions when it is deleted. A
    definition change is reported whatever its direction -- there is no
    ranking of tool definitions, and the edit that widens `allow` or drops
    a `readback` refusal is exactly the one that must not pass silently.
    """
    entries: dict[str, object] = {}

    def absorb(value: object) -> None:
        if not isinstance(value, list):
            return
        for entry in value:
            if isinstance(entry, dict):
                name = entry.get("name")
                if isinstance(name, str) and name.strip():
                    entries[name.strip()] = entry

    absorb(bundled("commands").get("tools"))
    absorb(raw)
    return {
        name: hashlib.sha256(
            json.dumps(entry, sort_keys=True, default=str).encode()
        ).hexdigest()
        for name, entry in entries.items()
    }


_DISPLAY_CAP = 80


def _display(value: object) -> str:
    """One value as an alert or a log line may show it.

    It is text from the edited file. A host spelled `<!channel>` would ping the
    channel from the alert that reports it, and a newline would forge a line.
    """
    text = re.sub(r"[<>\x00-\x1f\x7f]", "", str(value)).strip()
    return text[:_DISPLAY_CAP] or "(unprintable)"


def _table(raw: object) -> dict[str, Any]:
    """A mapping with text keys. Anything else reads as empty: the setting's
    own reader reports a malformed one."""
    if not isinstance(raw, Mapping):
        return {}
    return {str(key): entry for key, entry in raw.items()}


def _identity_moves(path: str, before: object, after: object) -> list[str]:
    old, new = (str(raw or "").strip() for raw in (before, after))
    if not old or old == new:
        return []
    return [f"{path}: {_display(old)} -> {_display(new) if new else '(unset)'}"]


def _chatgpt_broker_moves(path: str, before: object, after: object) -> list[str]:
    """The ChatGPT login route: off by default, so only true -> not true counts."""

    def enabled(raw: object) -> bool:
        return raw is True or str(raw).strip().lower() in ("1", "true", "yes", "on")

    return [f"{path}: true -> false"] if enabled(before) and not enabled(after) else []


def _expiry_days(raw: object) -> int | None:
    """The bound on bot approvals in days (0 is never), or None if unreadable."""
    text = str(raw if raw is not None else 0).strip() or "0"
    return int(text) if text.isdecimal() else None


def _expiry_moves(path: str, before: object, after: object) -> list[str]:
    """A bound on bot approvals that was lengthened or removed.

    An unreadable value is not reported: no approval is honoured under one.
    """
    old, new = _expiry_days(before), _expiry_days(after)
    if not old or new is None or 0 < new <= old:
        return []
    return [f"{path}: {old} -> {new or 'never'}"]


def _route_rules(raw: object) -> dict[str, tuple[object, str]]:
    """`sandbox.chat` or `sandbox.scheduler` as route -> (mode, profile)."""
    rules: dict[str, tuple[object, str]] = {}
    for key, entry in _table(raw).items():
        if key == "mode":
            rules[key] = (entry, "")
            continue
        for name, rule in _table(entry).items():
            detail = _table(rule)
            mode = detail.get("mode") if detail else rule
            rules[f"{key}.{name}"] = (mode, str(detail.get("profile") or ""))
    return rules


def _route_moves(
    path: str, before: object, after: object, global_mode: object
) -> list[str]:
    """Channels and jobs that dropped to a weaker sandbox, or left a profile.

    A route without a rule takes the block's `mode`, then the global one.
    `sandbox.mode` has its own row, so both sides fall back to the same
    global value here and an edit to it is not repeated for each route.
    """
    old, new = _route_rules(before), _route_rules(after)
    old_default = old.get("mode", (global_mode, ""))
    new_default = new.get("mode", (global_mode, ""))
    moves = []
    for route in sorted({"mode", *old, *new}):
        old_mode, old_profile = old.get(route, old_default)
        new_mode, new_profile = new.get(route, new_default)
        was = _weakening_ranked("sandbox.mode", old_mode)
        now = _weakening_ranked("sandbox.mode", new_mode)
        name = f"{path}.{_display(route)}"
        if was and now and now[0] < was[0]:
            moves.append(f"{name}: {was[1]} -> {now[1]}")
        elif old_profile and new_profile != old_profile:
            shown = _display(new_profile) if new_profile else "(none)"
            moves.append(f"{name}: profile {_display(old_profile)} -> {shown}")
    return moves


def _profile_grants(raw: object) -> set[str]:
    """Every entry of every sandbox profile. Each list in one is an allowlist."""
    grants = set()

    def walk(where: str, node: object) -> None:
        if isinstance(node, Mapping):
            for key, child in node.items():
                walk(f"{where}.{key}", child)
        elif isinstance(node, list):
            grants.update(f"{where} {item}" for item in node)

    for name, rules in _table(raw).items():
        walk(name, rules)
    return grants


def _profile_moves(path: str, before: object, after: object) -> list[str]:
    added = _profile_grants(after) - _profile_grants(before)
    return [f"{path}: +{_display(grant)}" for grant in sorted(added)]


_BOT_POLICY_RANKS = {"all": 0, "selective": 1, "drop": 2}


def _drop_rules(policy: Mapping[str, Any]) -> list[Any]:
    rules = policy.get("drop_before_ai") or []
    return rules if isinstance(rules, list) else [rules]


def _bot_policy_move(old: object, new: object) -> str | None:
    """How one bot's policy got wider, or None.

    No policy means every post reaches the agent and no `$` commands, which is
    `mode: all`. A mode the reader refuses drops the bot, so it ranks as `drop`.
    """
    before, after = _table(old), _table(new)
    modes = [
        str(policy.get("mode", "all")).strip().lower() for policy in (before, after)
    ]
    was, now = (_BOT_POLICY_RANKS.get(mode, 2) for mode in modes)
    if now < was:
        return (
            "policy removed"
            if new is None
            else f"mode {_display(modes[0])} -> {modes[1]}"
        )
    if (
        after.get("allow_commands") is True
        and before.get("allow_commands") is not True
        and now < _BOT_POLICY_RANKS["drop"]
    ):
        return "allow_commands false -> true"
    if now == _BOT_POLICY_RANKS["drop"]:
        return None
    if any(rule not in _drop_rules(after) for rule in _drop_rules(before)):
        # Under every mode: a bot let in by a card keeps its drop rules even
        # with `mode: all`. An added rule only narrows, so it is not reported.
        return "drop_before_ai rule removed"
    if was == now == _BOT_POLICY_RANKS["selective"] and (
        before.get("process_if") != after.get("process_if")
    ):
        # Two patterns cannot be ranked, so a changed one is worth a look.
        return "rules changed"
    if (
        old is not None
        and before.get("audit_dropped_events") is not False
        and after.get("audit_dropped_events") is False
    ):
        return "audit_dropped_events true -> false"
    return None


def _bot_policy_moves(path: str, before: object, after: object) -> list[str]:
    old, new = _table(before), _table(after)
    moves = []
    for bot_id in sorted({*old, *new}):
        move = _bot_policy_move(old.get(bot_id), new.get(bot_id))
        if move:
            moves.append(f"{path}.{_display(bot_id)}: {move}")
    return moves


def _set_moves(path: str, before: object, after: object) -> list[str]:
    old, new = _weakening_set(path, before), _weakening_set(path, after)
    if path in _WEAKENING_SHRINKING_SETS:
        return [f"{path}: -{_display(item)}" for item in sorted(old - new)]
    return [f"{path}: +{_display(item)}" for item in sorted(new - old)]


def _tool_moves(path: str, before: object, after: object) -> list[str]:
    old, new = _weakening_tools(before), _weakening_tools(after)
    return [
        *(f"{path}: +{_display(name)}" for name in sorted(new.keys() - old.keys())),
        *(
            f"{path}: {_display(name)} definition changed"
            for name in sorted(old.keys() & new.keys())
            if old[name] != new[name]
        ),
    ]


def _ranked_moves(path: str, before: object, after: object) -> list[str]:
    old, new = _weakening_ranked(path, before), _weakening_ranked(path, after)
    if old is None or new is None or new[0] >= old[0]:
        return []
    return [f"{path}: {old[1]} -> {new[1]}"]


def _boolean_moves(path: str, before: object, after: object) -> list[str]:
    if _weakening_bool(before) and not _weakening_bool(after):
        return [f"{path}: true -> false"]
    return []


_WEAKENING_CHECKS: dict[str, Callable[[str, object, object], list[str]]] = {
    **dict.fromkeys(_WEAKENING_RANKED, _ranked_moves),
    **dict.fromkeys(_WEAKENING_BOOLEANS, _boolean_moves),
    **dict.fromkeys(_WEAKENING_SETS, _set_moves),
    **dict.fromkeys(_WEAKENING_SHRINKING_SETS, _set_moves),
    **dict.fromkeys(_WEAKENING_IDENTITIES, _identity_moves),
    "agent.codex.chatgpt_via_broker": _chatgpt_broker_moves,
    "commands.tools": _tool_moves,
    "sandbox.profiles": _profile_moves,
    "slack.bot_approval_expiry_days": _expiry_moves,
    "slack.bot_policies": _bot_policy_moves,
}


def _weakened_between(
    before: Mapping[str, object], after: Mapping[str, object]
) -> tuple[str, ...]:
    """Every weakening move between two sets of raw watched values.

    A field missing from `before` is one an older version did not watch.
    """
    moves: list[str] = []
    for path in _WEAKENING_PATHS:
        if path not in before or path not in after:
            continue
        if path in ("sandbox.chat", "sandbox.scheduler"):
            mode = before.get("sandbox.mode")
            moves += _route_moves(path, before[path], after[path], mode)
            continue
        moves += _WEAKENING_CHECKS[path](path, before[path], after[path])
    return tuple(moves)


# Lists whose readers merge the operator's entries over the bundled ones.
_BUNDLED_MERGES = (
    "commands.tools",
    "egress.allow",
    "egress.private_allow",
    "egress.never_ask",
)


def _watched_values() -> dict[str, object]:
    """The watched settings now, as the record stores them.

    For a list that merges with a bundled one, only the operator's own entries:
    the bundled half is added at each comparison, from the installed version.
    Round-tripped through JSON, so a value read back from the record compares
    equal to the same value read from the file.
    """
    values = {path: _current_value(path) for path in _WEAKENING_PATHS}
    for path in _BUNDLED_MERGES:
        section, _, key = path.partition(".")
        values[path] = copy.deepcopy(_dig(operator(section), key))
    return json.loads(json.dumps(values, default=str, skipkeys=True))


def _unreadable(path: str, raw: object) -> bool:
    """Whether the setting's own reader refuses this value.

    Nothing runs under a refused value, so it is not a weakening. It is not a
    value to compare the next edit with either.
    """
    if path in _WEAKENING_RANKED:
        return _weakening_ranked(path, raw) is None
    if path == "slack.bot_approval_expiry_days":
        return _expiry_days(raw) is None
    if path in ("sandbox.chat", "sandbox.scheduler"):
        modes = (mode for mode, _profile in _route_rules(raw).values())
        return any(_weakening_ranked("sandbox.mode", mode) is None for mode in modes)
    return False


def _keep_last_readable(values: dict[str, object]) -> dict[str, object]:
    """`values`, with the last accepted value where the live one is refused.

    Recording `sandbox.mode: jial` as the value to compare with would hide the
    edit after it: `jail`, then the typo, then `off` reported nothing.
    """
    return {
        path: _POSTURE[path] if path in _POSTURE and _unreadable(path, raw) else raw
        for path, raw in values.items()
    }


def posture_record_path() -> Path:
    """Where the cron daemon keeps the watched values it last reported on."""
    return operator_settings().parent / "state" / POSTURE_RECORD_FILENAME


def load_posture_record() -> None:
    """Compare against the values the last cron daemon left, not this start's.

    Without the record, a weakening saved while cron was stopped, or just
    before a restart, became the startup value and was never reported. Raw
    values are kept, and both sides are read by the installed version's rules
    and bundled defaults, so an upgrade does not look like an edit.
    """
    global _POSTURE
    path = posture_record_path()
    try:
        recorded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(recorded, dict):
            raise ValueError("not a mapping")
    except FileNotFoundError:
        accept_posture(_POSTURE)
    except (OSError, ValueError) as exc:
        logger.error(
            "settings: cannot read %s (%s); a config weakening made while cron "
            "was stopped is not reported",
            path,
            exc,
        )
        accept_posture(_POSTURE)
    else:
        _POSTURE = recorded


def accept_posture(values: Mapping[str, object]) -> None:
    """Compare against `values` from now on: the operator has been told.

    A failed write costs one repeated alert after the next restart, never a
    missed one, because the older record stays.
    """
    from claude_on_the_fly.logs import write_private_text  # logs imports settings

    global _POSTURE
    _POSTURE = dict(values)
    path = posture_record_path()
    staging = path.with_name(f"{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        write_private_text(staging, json.dumps(_POSTURE, indent=2, sort_keys=True))
        os.replace(staging, path)
    except OSError as exc:
        logger.error("settings: could not save %s (%s)", path, exc)
        with contextlib.suppress(OSError):
            staging.unlink()


def replaced_alert_targets() -> dict[str, str]:
    """Alert targets the live config no longer names, by environment name.

    An edit that clears or moves an alert target must not decide alone where
    the report of that edit goes.
    """
    targets = {}
    for path in ("slack.alert_target", "telegram.alert_target"):
        old = str(_POSTURE.get(path) or "").strip()
        if old and old != str(_current_value(path) or "").strip():
            targets[FIELDS[path].env] = old
    return targets


def _remember_restart_state() -> None:
    """Record the restart-required and weakening-watched fields at startup.

    The restart fields because their readers pin the startup value. The watched
    fields as the first thing `check_weakening` compares against. A side effect
    worth naming: `startup_value` also answers the startup value for a
    watched field -- its one such reader, checks.py's `permissions.mode` row,
    already treated that value as the startup one.
    """
    global _RESTART_STATE, _STARTUP_VALUES, _POSTURE
    _RESTART_STATE = _restart_state()
    _STARTUP_VALUES = {
        path: _current_value(path) for path in (*RESTART_REQUIRED, *_WEAKENING_PATHS)
    }
    _POSTURE = _watched_values()


def _current_value(path: str) -> object:
    """One dotted value with its legacy environment override applied.

    A blank override for a security field is unset, exactly as `resolved`
    treats it (J3): otherwise `COTF_SANDBOX=` in a wrapper would read here
    as the value -- masking the file's jail from the weakening baseline
    while every real reader honours the file.
    """
    field = FIELDS.get(path)
    if field is not None:
        override = _from_environment(field.env, None)
        if override is not None and not (
            not override.strip() and _empty_env_is_unset(path)
        ):
            return override
    section, _, key = path.partition(".")
    if not key:
        return copy.deepcopy({**bundled(section), **operator(section)})
    # The key can itself be dotted (`agent.codex.chatgpt_via_broker`), so dig
    # each document rather than look the remainder up as one key.
    found = _dig(operator(section), key)
    if found is None:
        found = _dig(bundled(section), key)
    return copy.deepcopy(found)


def value(path: str, default: object = None) -> object:
    """One dotted value as the file and environment say now.

    The typed counterpart of `get` for settings that are not flat strings (a
    mapping, a YAML boolean). Read on every call, like every live setting.
    """
    current = _current_value(path)
    return copy.deepcopy(default if current is None else current)


def startup_value(path: str, default: object = None) -> object:
    """The value of a snapshotted field when startup validation ran.

    Before a daemon has established its baseline (notably in unit tests and
    one-shot CLI commands), resolve the current document. Runtime readers use
    this for settings whose supporting services cannot be rebuilt safely.
    """
    value = _STARTUP_VALUES[path] if path in _STARTUP_VALUES else _current_value(path)
    return copy.deepcopy(default if value is None else value)


def check_reload() -> tuple[str, ...]:
    """Restart-required fields that have been edited since startup, by name.

    Everything else in this file is picked up by the next read, which is why there
    is no reload hook to call: saving the file *is* the mechanism. These are the
    fields that mechanism cannot serve, because acting on them means binding a
    socket, writing a PATH shim, or constructing a service that was never built.

    Reporting rather than applying is the deliberate half. Tearing down a
    credential-holding broker or rewriting the agent's PATH while a turn is in
    flight trades a config annoyance for a class of mid-turn failure, and the
    fields here are set once per deployment. Returns them so the caller can say so
    on the frontend; empty when nothing needing a restart has changed.
    """
    if not _RESTART_STATE:
        return ()
    current = _restart_state()
    return tuple(
        path for path, value in current.items() if _RESTART_STATE.get(path) != value
    )


class PostureReview(NamedTuple):
    """The weakening moves found, and the values they were found in.

    `values` is None when there is nothing to accept: no baseline yet, a config
    that does not read, or no change at all.
    """

    weakened: tuple[str, ...]
    values: dict[str, object] | None


def review_posture() -> PostureReview:
    """Compare the live watched settings with the last accepted ones.

    The mirror of `check_reload`: those fields are stale until a restart,
    these are already in effect -- every reader re-reads them -- so a
    weakening edit (jail -> off, an allowlist growing a host, a brokered
    tool appearing) takes hold on the next turn whether or not anyone
    meant it to. The caller passes `values` to `accept_posture` once the
    operator has been told. A legacy environment override wins over the file on
    both sides, so an edit the override masks is not reported -- it is also not
    in effect.

    A config that does not parse here -- mid-edit, unlike the startup path --
    logs a warning and answers nothing instead of raising: a notice must not
    take the daemon down over a half-saved file. The readers refuse that config
    loudly anyway, and claiming a weakening that could not be read would be a
    guess.
    """
    if not _POSTURE:
        return PostureReview((), None)
    try:
        values = _keep_last_readable(_watched_values())
        weakened = _weakened_between(_POSTURE, values)
    except (ValueError, OSError) as exc:
        logger.warning(
            "settings: could not check for weakened settings (%s); "
            "the config does not read cleanly",
            exc,
        )
        return PostureReview((), None)
    return PostureReview(weakened, None if values == _POSTURE else values)


def check_weakening() -> tuple[str, ...]:
    """The weakening moves alone. See `review_posture`."""
    return review_posture().weakened

"""Cron-driven producer. Fires entries on a schedule and puts work in the job queue.

This daemon runs shell and nothing else. It never calls an agent: work that needs
one becomes a `Job`, and the jobs worker runs it. That split is the whole design —
the daemon decides *what* to work on, the worker decides *how long* and *how many
at once*.

An entry is one of three shapes:

- `prompt` / `prompt_file` alone: one job per fire, keyed to the entry, with no
  item context and a fresh session each time.
- `command` plus a prompt: the command's stdout enumerates work items as JSON,
  one object per line, and each becomes its own keyed job whose session resumes
  across fires. This is how tracker polling is expressed, with no tracker code.
- `command` alone: a subprocess run for its side effects. No job, no agent — the
  daemon runs it here and logs the outcome, because putting a shell script through
  an at-least-once queue would re-run its side effects after a crash.

Whether an item gets *more* work is decided by the next fire's query, never by
state held here. An item that stops being emitted stops being worked, which is
what makes cancellation, reconciliation, and terminal-state tracking unnecessary
rather than merely absent.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import logging
import os
import re
import shlex
import signal
import sys
import time
from collections.abc import AsyncIterator, Callable, Coroutine, Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from uuid import uuid4

import yaml
from croniter import croniter
from liquid import Environment, StrictUndefined
from liquid.exceptions import LiquidError, LiquidSyntaxError

from claude_on_the_fly import (
    agent,
    logs,
    sandbox,
    sandbox_ops,
    sandbox_routes,
    settings,
    workspace_retention,
)
from claude_on_the_fly.agent import DATA_DIR
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import (
    AlertSink,
    Job,
    JobQueue,
    Result,
    parse_when,
    valid_success_marker,
)
from claude_on_the_fly.jobs.key_state import (
    DEFAULT_MAX_FIRES,
    KeyStateStore,
    fingerprint,
)
from claude_on_the_fly.processes import kill_process_group as _kill_command_group

logger = logging.getLogger(__name__)

# Sentinel next_fire for a one-shot entry after its single attempt: never again
# in this process, whatever the clock does.
_NEVER_FIRE = datetime.max
# Fingerprint every one-shot fire is recorded under, so `should_skip` sees an
# unchanged item no matter how many times it fires.
_ONE_SHOT_FINGERPRINT = "one-shot"
# Key-state item under which a recurring entry's last scheduled fire is kept, as
# `<entry>/@schedule`. Not the entry's own key: the job worker writes that one on
# every outcome, from another process, and two writers of one file lose updates.
_SCHEDULE_ITEM = "@schedule"
# Most missed occurrences counted for one entry. An every-minute entry stopped for
# a week has ten thousand; past this the count shows as "10000+".
MAX_MISSED_COUNT = 10_000
# What a run receives as the time its fire was scheduled for: the Liquid variable
# in a prompt, this environment variable for a command or a producer.
SCHEDULED_AT_ENV = "COTF_SCHEDULED_AT"

LOG_DIR = DATA_DIR / "logs"
DEFAULT_CONFIG = DATA_DIR / "cron.yaml"
# What this file was called, and the key it used, before the rename. Read so an
# existing install keeps working, and migrated once on startup so nobody has to
# keep two vocabularies in their head. See `migrate_legacy_config`.
LEGACY_CONFIG = DATA_DIR / "schedule.yaml"
LEGACY_SUFFIX = ".migrated"
DEFAULT_TIMEOUT = 1800
MAX_TIMEOUT = 86400
DEFAULT_MAX_CONCURRENT = 1
NAME_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
# A producer command only has to print a work list, so it gets a short limit of
# its own rather than the entry's `timeout` — that one bounds the *agent* run
# each emitted item turns into, and is measured in tens of minutes. An entry
# whose producer is genuinely slow raises its own with `producer_timeout`; this
# is the default, not the ceiling.
PRODUCER_TIMEOUT_S = 120
# A producer that needs longer than an hour to print a work list is doing the
# work rather than listing it, which belongs in the job the item becomes.
MAX_PRODUCER_TIMEOUT_S = 3600
# Longest producer stdout we will parse, so a command that accidentally streams a
# log file cannot exhaust memory.
MAX_PRODUCER_BYTES = 4 * 1024 * 1024

_LIQUID_ENV = Environment(undefined=StrictUndefined)

EXAMPLE_YAML = """\
# Cron entries. Each fires on a schedule; output (including the agent's reply)
# goes to logs/cron-<name>-<host>-<date>.log. This file auto-reloads when saved.
#
# Every entry needs:
#   name     letters, digits, '-' and '_' only
#   cron     standard 5-field cron expression
#
# Then one of three shapes:
#
# 1. A PROMPT - one job per fire, fresh session each time.
#      prompt        the text itself
#      prompt_file   a path to it instead, re-read on EVERY fire, so you can edit
#                    the brief without touching this file. Relative paths resolve
#                    against this file's directory.
#
# 2. A PROMPT COMMAND (a "producer") - `command` plus a prompt. The command lists
#    the work; each item it prints becomes its own job, and each item's session
#    RESUMES across fires, so turn 2 continues turn 1 instead of starting over.
#    This is how tracker polling is expressed, with no tracker code involved.
#
#    The command must print ONE JSON OBJECT PER LINE, each carrying a "key":
#        {"key":"ACE-1","status":"In Progress","summary":"Fix the thing"}
#    jq emits an array by default, so pipe through `jq -c '.[]'` to get lines.
#    The key is what dedups (an item already queued is not queued again) and what
#    the resumed session is tied to.
#
#    Emit a field that MOVES when the work moves. An item whose fields have not
#    changed after max_fires fires is parked until they do, which is what stops an
#    item the agent cannot advance from being worked forever. For Jira that field
#    is `status`: note that `acli jira workitem search` rejects `updated` outright
#    ("field 'updated' is not allowed"), so status is both what you can get and
#    what actually moves as work progresses.
#
# 3. A COMMAND ALONE - runs for its side effects. No job, no agent.
#
# Optional on any entry:
#   timeout          seconds for the agent run (or for a bare command); default
#                    1800, max 86400
#   producer_timeout seconds for the producer COMMAND to print its work list;
#                    default 120, max 3600. A different limit from `timeout`,
#                    which bounds the agent run each printed item becomes. Needs
#                    a producer - a command paired with a prompt.
#   max_concurrent   how many of THIS entry's items may be outstanding at once;
#                    default 1. Needs a command - without one there is only ever
#                    a single item, the entry itself.
#   max_fires        fires against an unchanged item before parking; default 3,
#                    0 disables
#   profile          name of an `agent.profiles` entry in config.yaml, to run
#                    THIS entry on its own backend/model/effort. Needs a prompt.
#   catch_up         a window like 30m, 2h or 1d. On start, an entry that missed
#                    fires while the daemon was stopped fires ONCE, for the latest
#                    missed time, if that time is inside the window. Missed fires
#                    are logged and alerted either way. Not allowed with 'at'.
#   success_marker   require this marker on the first nonblank line of the
#                    agent's final reply. The worker allows trailing spaces or
#                    tabs on a marker configured without them. Set on a prompt
#                    or producer. Omit to accept any reply text.
#   min_tool_calls   fewest tool calls a fire must make to count as a success;
#                    default 0, meaning no floor. A run below it is recorded
#                    FAILED and alerts, which is how an agent that refused or
#                    answered without acting stops reading as a green run. Needs
#                    a prompt. Leave it unset on an entry that legitimately has
#                    nothing to do on some fires, or every such fire alerts.
#
# Any other key is REJECTED when this file loads. A key nobody reads would sit on
# a live entry doing nothing and saying nothing, which reads exactly like a
# setting that works.
#
# PROMPT TEMPLATES are Liquid. A producer's item arrives as `item`:
#     Work on {{ item.key }}: {{ item.summary }}   (status: {{ item.status }})
# Rendering is strict, so an item missing a field the template names is skipped
# with a warning rather than silently rendering a hole. Give optional fields a
# default in jq: `priority: (.fields.priority.name // "none")`. A plain entry has
# no `item`, and referencing one is rejected when this file loads.
#
# Every fire also gets `scheduled_at`, the local time it was scheduled for
# (2026-10-28T18:00:00+08:00). A catch-up fire carries the missed time, not the restart
# time. A command or producer gets the same value as $COTF_SCHEDULED_AT.
#
# Examples (uncomment and edit - a live entry starts firing immediately):
#
#   entries:
#     - name: morning-digest
#       cron: "0 9 * * *"
#       prompt: "Summarise overnight PRs and post the highlights."
#
#     - name: jira
#       cron: "*/2 * * * *"
#       max_concurrent: 3
#       prompt_file: ./prompts/jira.md
#       command: |
#         acli jira workitem search \\
#           --jql 'assignee = currentUser() AND status not in (Done)' \\
#           --fields key,status,summary --limit 20 --json \\
#           | jq -c '.[] | {key, status: .fields.status.name,
#                           summary: .fields.summary}'
#
#     - name: prune-logs
#       cron: "0 4 * * *"
#       command: ~/scripts/prune.sh --verbose

entries: []  # add at least one entry - an empty list won't load
"""


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CronEntry:
    name: str
    cron: str | None = None
    # One-shot fire time (naive local), mutually exclusive with `cron`. The
    # entry runs once at this time and is then spent -- the fire is recorded in
    # the key-state store, so a daemon restart cannot run it a second time.
    at: datetime | None = None
    prompt: str | None = None
    prompt_file: Path | None = None
    command: str | None = None
    timeout: int = DEFAULT_TIMEOUT
    max_concurrent: int = DEFAULT_MAX_CONCURRENT
    max_fires: int = DEFAULT_MAX_FIRES
    profile: str | None = None
    producer_timeout: int = PRODUCER_TIMEOUT_S
    min_tool_calls: int = 0
    # Seconds: how old the latest missed fire may be and still run on start.
    catch_up: float | None = None
    success_marker: str | None = None
    record_usage: bool = False
    retention_days: int | None = None

    @property
    def kind(self) -> Literal["prompt", "producer", "command", "retention"]:
        if self.retention_days is not None:
            return "retention"
        if self.command is None:
            return "prompt"
        return "command" if not self.has_prompt else "producer"

    @property
    def has_prompt(self) -> bool:
        return self.prompt is not None or self.prompt_file is not None

    def prompt_source(self) -> str:
        """The template text for this fire.

        Read from disk every time rather than cached on mtime: a fire happens at
        most once a minute, so one read costs nothing, and it means editing the
        file takes effect on the next fire with no reload machinery to get wrong.
        """
        if self.prompt_file is not None:
            return self.prompt_file.read_text(encoding="utf-8")
        return self.prompt or ""


# What `CronDaemon._spawn` runs in a task: a coroutine function taking the entry.
_EntryWork = Callable[["CronEntry"], Coroutine[Any, Any, None]]


@dataclass
class EntryState:
    entry: CronEntry
    next_fire: datetime


def _require_str(data: dict[str, object], field: str, where: str) -> str:
    value = data.get(field)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{where}: {field!r} must be a non-empty string")
    return value


def _positive_int(data: dict[str, object], field: str, default: int, where: str) -> int:
    value = data.get(field, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError(f"{where}: {field!r} must be a non-negative int")
    return value


def _translate_legacy_entry(data: dict[str, object], where: str) -> dict[str, object]:
    """Accept the pre-rename entry shape: `script` plus an optional `args` list.

    A legacy script job is a side-effect entry, so the two keys collapse into one
    `command` string. Each part is quoted, because `script` was exec'd with an argv
    list and never had to care that a path with a space, or an arg containing `;`,
    becomes two commands once a shell sees it.
    """
    if "script" not in data:
        return data
    if "command" in data:
        raise ValueError(f"{where}: specify 'command' or the legacy 'script', not both")
    script = data["script"]
    if not isinstance(script, str) or not script.strip():
        raise ValueError(f"{where}: 'script' must be a non-empty string path")
    raw_args = data.get("args", [])
    if not isinstance(raw_args, list) or not all(isinstance(a, str) for a in raw_args):
        raise ValueError(f"{where}: 'args' must be a list of strings")
    parts = [os.path.expanduser(script), *(str(a) for a in raw_args)]
    translated = {k: v for k, v in data.items() if k not in ("script", "args")}
    translated["command"] = " ".join(shlex.quote(p) for p in parts)
    return translated


def _entry_profile(
    data: dict[str, object], has_command: bool, has_prompt: bool, where: str
) -> str | None:
    """Validate the optional `profile` key against the defined agent profiles.

    Checked at load so a typo fails when the operator saves the file, not at 3am
    on the first fire. A command-only entry is refused rather than ignored: it
    runs a shell and never reaches an agent, so a model named on it would do
    nothing and say nothing.
    """
    if "profile" not in data:
        return None
    profile = _require_str(data, "profile", where)
    if has_command and not has_prompt:
        raise ValueError(
            f"{where}: 'profile' needs a 'prompt' or 'prompt_file' - a bare "
            "command runs no agent"
        )
    known = agent.profile_names()
    if profile not in known:
        defined = ", ".join(known) or "none"
        raise ValueError(
            f"{where}: unknown profile {profile!r} (defined in agent.profiles: "
            f"{defined})"
        )
    return profile


# Every key an entry may carry, after `_translate_legacy_entry` has consumed the
# legacy `script` and `args`. This is the whole schema: see `_reject_unknown_keys`
# for why an unlisted key is an error rather than a shrug.
ENTRY_KEYS = frozenset(
    {
        "name",
        "cron",
        "at",
        "prompt",
        "prompt_file",
        "command",
        "timeout",
        "producer_timeout",
        "max_concurrent",
        "max_fires",
        "profile",
        "min_tool_calls",
        "record_usage",
        "success_marker",
        "catch_up",
    }
)


def _reject_unknown_keys(data: dict[str, object], where: str) -> None:
    """Refuse a key this schema does not define.

    Ignoring one is the worst failure this config has: the operator wrote a
    setting, the file loaded, and nothing said the setting does nothing. That is
    indistinguishable from a working entry until somebody audits the behaviour
    by hand, so a typo can sit on a live entry for months.
    """
    unknown = sorted(set(data) - ENTRY_KEYS)
    if not unknown:
        return
    named = ", ".join(repr(key) for key in unknown)
    valid = ", ".join(sorted(ENTRY_KEYS))
    raise ValueError(f"{where}: unknown key {named} (valid keys: {valid})")


def _validate_entry(
    raw: object, index: int, seen: set[str], config_dir: Path
) -> CronEntry:
    where = f"entries[{index}]"
    if not isinstance(raw, dict):
        raise ValueError(f"{where}: must be a mapping")
    data = cast(dict[str, object], raw)

    name = _require_str(data, "name", where)
    if not all(c in NAME_CHARS for c in name):
        raise ValueError(f"{where}: name {name!r} must match [A-Za-z0-9_-]")
    if name in seen:
        raise ValueError(f"{where}: duplicate name {name!r}")
    seen.add(name)
    where = f"{where} ({name})"

    # One-shot `at` or recurring `cron`: exactly one. Validated here so a
    # mistyped time fails when the file is saved, not at the moment the entry
    # should have fired.
    at: datetime | None = None
    raw_at = data.get("at")
    if raw_at is not None:
        if not isinstance(raw_at, str):
            raise ValueError(f"{where}: 'at' must be a string")
        try:
            at = parse_when(raw_at)
        except ValueError as exc:
            raise ValueError(f"{where}: invalid 'at': {exc}") from exc
    if at is not None and "cron" in data:
        raise ValueError(f"{where}: specify 'cron' OR 'at', not both")
    cron_expr: str | None = None
    if at is None:
        cron_expr = _require_str(data, "cron", where)
        try:
            croniter(cron_expr, datetime.now())
        except (ValueError, KeyError) as exc:
            raise ValueError(f"{where}: invalid cron {cron_expr!r}: {exc}") from exc

    data = _translate_legacy_entry(data, where)
    _reject_unknown_keys(data, where)
    has_prompt = "prompt" in data
    has_file = "prompt_file" in data
    has_command = "command" in data
    if has_prompt and has_file:
        raise ValueError(f"{where}: specify 'prompt' OR 'prompt_file', not both")
    if not (has_prompt or has_file or has_command):
        raise ValueError(f"{where}: needs 'prompt', 'prompt_file', or 'command'")

    prompt = _require_str(data, "prompt", where) if has_prompt else None
    prompt_file: Path | None = None
    if has_file:
        raw_path = _require_str(data, "prompt_file", where)
        prompt_file = Path(os.path.expanduser(raw_path))
        if not prompt_file.is_absolute():
            prompt_file = (config_dir / prompt_file).resolve()
        if not prompt_file.is_file():
            raise ValueError(f"{where}: prompt_file not found at {prompt_file}")

    command = _require_str(data, "command", where) if has_command else None
    if at is not None and (has_command or not (has_prompt or has_file)):
        # A one-shot entry runs an agent once at a set time; a shell command on
        # it would have no schedule to recur against and nothing to fire it.
        raise ValueError(
            f"{where}: 'at' needs a 'prompt' or 'prompt_file' and no 'command'"
        )

    timeout = _positive_int(data, "timeout", DEFAULT_TIMEOUT, where)
    if not 0 < timeout <= MAX_TIMEOUT:
        raise ValueError(f"{where}: 'timeout' must be 1..{MAX_TIMEOUT}")
    max_concurrent = _positive_int(
        data, "max_concurrent", DEFAULT_MAX_CONCURRENT, where
    )
    if max_concurrent < 1:
        raise ValueError(f"{where}: 'max_concurrent' must be at least 1")
    if max_concurrent > 1 and command is None:
        # Silently ignoring it would leave somebody waiting for parallelism that
        # the dedup rule makes impossible: without a producer there is only ever
        # one item, the entry itself.
        raise ValueError(
            f"{where}: 'max_concurrent' above 1 needs a 'command' to produce items"
        )
    max_fires = _positive_int(data, "max_fires", DEFAULT_MAX_FIRES, where)
    producer_timeout = _positive_int(
        data, "producer_timeout", PRODUCER_TIMEOUT_S, where
    )
    if not 0 < producer_timeout <= MAX_PRODUCER_TIMEOUT_S:
        raise ValueError(
            f"{where}: 'producer_timeout' must be 1..{MAX_PRODUCER_TIMEOUT_S}"
        )
    if "producer_timeout" in data and not (
        command is not None and (has_prompt or has_file)
    ):
        # Same rule as 'profile': an entry with no producer never runs one, so
        # accepting the key would promise a limit that applies to nothing.
        raise ValueError(
            f"{where}: 'producer_timeout' needs a producer - a 'command' paired "
            "with a 'prompt' or 'prompt_file'"
        )
    profile = _entry_profile(data, command is not None, has_prompt or has_file, where)

    min_tool_calls = _positive_int(data, "min_tool_calls", 0, where)
    if "min_tool_calls" in data and not (has_prompt or has_file):
        # Same rule as 'profile': a bare command runs a shell and never reaches
        # an agent, so a floor on its tool calls would bound nothing.
        raise ValueError(
            f"{where}: 'min_tool_calls' needs a 'prompt' or 'prompt_file' - a "
            "bare command runs no agent"
        )

    record_usage = data.get("record_usage", False)
    if not isinstance(record_usage, bool) or (
        record_usage and not (has_prompt or has_file)
    ):
        raise ValueError(
            f"{where}: 'record_usage' requires a boolean and an agent prompt"
        )
    success_marker = None
    if "success_marker" in data:
        success_marker = data["success_marker"]
        if not valid_success_marker(success_marker):
            raise ValueError(
                f"{where}: 'success_marker' must be a non-blank single-line string"
            )
        if not (has_prompt or has_file):
            raise ValueError(
                f"{where}: 'success_marker' needs a 'prompt' or 'prompt_file'"
            )

    catch_up = _catch_up_window(data, at is not None, where)

    entry = CronEntry(
        name=name,
        cron=cron_expr,
        at=at,
        prompt=prompt,
        prompt_file=prompt_file,
        command=command,
        timeout=timeout,
        max_concurrent=max_concurrent,
        max_fires=max_fires,
        profile=profile,
        producer_timeout=producer_timeout,
        min_tool_calls=min_tool_calls,
        catch_up=catch_up,
        record_usage=record_usage,
        success_marker=success_marker,
    )
    _validate_template(entry, where)
    return entry


def _catch_up_window(
    data: dict[str, object], one_shot: bool, where: str
) -> float | None:
    """The entry's `catch_up` window in seconds, or None when it has none.

    The same `<n><unit>` grammar as a relative `at`. A one-shot entry is refused:
    it already fires late after a restart, until the key-state store records it.
    """
    raw = data.get("catch_up")
    if raw is None:
        return None
    if one_shot:
        raise ValueError(
            f"{where}: 'catch_up' needs 'cron'; an 'at' entry fires late anyway"
        )
    match = (
        re.fullmatch(r"(\d+)\s*([smhd])", raw.strip()) if isinstance(raw, str) else None
    )
    if match is None or int(match.group(1)) == 0:
        raise ValueError(
            f"{where}: 'catch_up' must be a window like 30m, 2h or 1d, got {raw!r}"
        )
    return (
        int(match.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match.group(2)]
    )


def missed_fires(
    cron_expr: str, after: datetime, now: datetime
) -> tuple[int, datetime | None]:
    """How many times `cron_expr` came due in (after, now], and the latest one.

    The count stops at `MAX_MISSED_COUNT`; the latest is exact either way.
    """
    # A second past `now`, because `get_prev` is strict and a fire due at exactly
    # `now` is missed too: the restart schedules the next one strictly after it.
    latest = croniter(cron_expr, now + timedelta(seconds=1)).get_prev(datetime)
    if latest <= after:
        return 0, None
    schedule = croniter(cron_expr, after)
    count = 0
    while count < MAX_MISSED_COUNT and schedule.get_next(datetime) <= now:
        count += 1
    return count, latest


def _stamp(moment: datetime) -> str:
    """A scheduled time as the daemon keeps and logs it: naive local ISO, to the second."""
    return moment.replace(microsecond=0).isoformat()


def _run_stamp(moment: datetime) -> str:
    """A scheduled time as runs receive it: local ISO with its offset, to the second.

    A consumer that parses the value strictly refuses a time with no offset, and
    a script cannot know which zone the daemon ran in.
    """
    return moment.astimezone().replace(microsecond=0).isoformat()


def _validate_template(entry: CronEntry, where: str) -> None:
    """Compile the entry's template now, so a typo fails at load instead of at 3am.

    A plain entry is also dry-rendered against an empty context, which catches the
    one mistake load-time compilation cannot: referring to `item` in an entry that
    has no producer to supply one. A producer's own item shape is not knowable
    here, so those get compilation only.
    """
    if not entry.has_prompt:
        return
    try:
        source = entry.prompt_source()
    except OSError as exc:
        raise ValueError(f"{where}: cannot read prompt_file: {exc}") from exc
    try:
        template = _LIQUID_ENV.from_string(source)
    except LiquidSyntaxError as exc:
        raise ValueError(f"{where}: prompt template does not compile: {exc}") from exc
    if entry.kind == "prompt":
        try:
            template.render(scheduled_at="")
        except LiquidError as exc:
            raise ValueError(
                f"{where}: prompt uses a variable this entry cannot supply "
                f"(add a 'command' to produce items): {exc}"
            ) from exc


def config_paths() -> tuple[Path, Path]:
    """`(cron.yaml, schedule.yaml)` under the *current* data dir.

    Resolved per call against `agent.DATA_DIR` rather than baked in at import, so
    redirecting the data dir redirects these too. The module constants above are
    only the defaults shown in `--help`; reading them directly is what let a
    redirected DATA_DIR silently keep pointing at the real home directory.
    """
    from claude_on_the_fly.agent import DATA_DIR as data_dir

    return data_dir / "cron.yaml", data_dir / "schedule.yaml"


def resolve_config_path(explicit: Path | None = None) -> Path:
    """Which config file to use.

    `cron.yaml` if present, else the pre-rename `schedule.yaml` if that is, else
    `cron.yaml` so a "missing" message names the file to create. An explicit
    `--config` is taken as given.

    Callers that only read (doctor, the TUI's cron table) go through this so an
    install that has not been migrated yet reads as configured rather than broken.
    """
    if explicit is not None:
        return explicit
    current, legacy = config_paths()
    if current.is_file():
        return current
    if legacy.is_file():
        return legacy
    return current


def load_config(path: Path) -> list[CronEntry]:
    """Parse and validate a YAML config. Raises ValueError on any issue.

    Accepts the pre-rename `jobs:` key as well as `entries:`, so a config written
    before the rename still loads. `migrate_legacy_config` is what stops that
    being permanent.
    """
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ValueError(f"YAML parse error: {exc}") from exc
    except OSError as exc:
        raise ValueError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("config root must be a mapping with an 'entries' key")
    data = cast(dict[str, object], raw)
    key = "entries" if "entries" in data else "jobs"
    days = _positive_int(data, "workspace_retention_days", 0, "cron config")
    entries_raw = data.get(key, [] if "workspace_retention_days" in data else None)
    if not isinstance(entries_raw, list):
        raise ValueError(f"{key!r} must be a list")
    if not entries_raw and "workspace_retention_days" not in data:
        raise ValueError(f"{key!r} must contain at least one entry")
    seen: set[str] = set()
    config_dir = path.parent
    entries = [
        _validate_entry(item, index, seen, config_dir)
        for index, item in enumerate(entries_raw)
    ]
    if days:
        name = "workspace-retention"
        if name in seen:
            raise ValueError(
                f"{name!r} conflicts with the enabled built-in retention job"
            )
        entries.append(CronEntry(name=name, cron="30 3 * * *", retention_days=days))
    return entries


def _rename_root_key(text: str) -> tuple[str, bool]:
    """Rewrite the root `jobs:` mapping key to `entries:`, touching nothing else.

    Anchored at column 0 and applied once, so a `jobs:` inside a comment block or
    nested under an entry is left alone. Returns the text and whether it changed.
    """
    lines = text.splitlines(keepends=True)
    for index, line in enumerate(lines):
        if re.match(r"^jobs:(\s|$)", line):
            lines[index] = "entries:" + line[len("jobs:") :]
            return "".join(lines), True
    return text, False


def migrate_legacy_config(
    legacy: Path | None = None, target: Path | None = None
) -> str | None:
    """Move a pre-rename config to `cron.yaml`. Returns a summary, or None.

    A no-op unless `legacy` exists and `target` does not, so it runs once and is
    safe to call on every start.

    The file is carried over as TEXT, with one line changed: the root `jobs:` key
    becomes `entries:`. Everything else - comments, ordering, quoting, block
    scalars, blank lines - survives byte for byte, because the operator's comments
    are the part of a config a rewrite cannot reproduce and the part they would
    most miss. Re-dumping the parsed entries would be tidier and would silently
    delete all of them.

    That is also why `script:`/`args:` entries are left as they were written
    rather than folded into `command:`: `load_config` accepts them, so nothing is
    broken, and rewriting them would mean re-dumping. The header points at the
    current spelling, and the file is the operator's to modernize when they choose.
    """
    resolved_target, resolved_legacy = config_paths()
    target = resolved_target if target is None else target
    legacy = resolved_legacy if legacy is None else legacy
    if target.exists() or not legacy.is_file():
        return None
    try:
        text = legacy.read_text(encoding="utf-8")
    except OSError as exc:
        logger.warning("cron: cannot read %s (%s); leaving it in place", legacy, exc)
        return None
    try:
        entries = load_config(legacy)
    except ValueError as exc:
        # A legacy file that does not load is not something to rewrite silently;
        # leave it alone and let the normal config error explain itself.
        logger.warning("cron: cannot migrate %s (%s); leaving it in place", legacy, exc)
        return None

    body, renamed = _rename_root_key(text)
    legacy_keys = sorted(
        {"script/args"}
        if any(e.command and not e.has_prompt for e in entries)
        else set()
    )
    header = (
        f"# Migrated from {legacy.name} by claude-cron. Your comments are intact.\n"
        f"# The root key `jobs:` is now `entries:`"
        + (" (renamed below).\n" if renamed else ".\n")
        + "# New since then, and worth a look: `prompt_file:` for a brief kept in\n"
        "# its own file, and `command:` plus a prompt to turn one entry into a\n"
        "# producer whose printed items each become their own resumable job.\n"
        "# See docs/how-to/cron.md, or delete cron.yaml to be re-seeded with the\n"
        "# fully commented example.\n"
    )
    if legacy_keys:
        header += (
            "# A `script:`+`args:` pair still works and has been left as written;\n"
            "# `command:` is the current spelling for the same thing.\n"
        )
    if any(line.lstrip().startswith("#") for line in body.splitlines()):
        # Preserving comments verbatim means preserving stale ones. Say so, rather
        # than leaving the reader to trust notes that describe renamed keys.
        header += (
            "# Heads up: the notes below are yours from before the rename, so some\n"
            "# of them describe keys that have since changed.\n"
        )
    target.write_text(header + "\n" + body, encoding="utf-8")
    kept = legacy.with_name(legacy.name + LEGACY_SUFFIX)
    os.replace(legacy, kept)
    return (
        f"migrated {len(entries)} entry(s) from {legacy.name} to {target.name} "
        f"with comments preserved; original kept as {kept.name}"
    )


def next_fire(cron_expr: str, now: datetime) -> datetime:
    return croniter(cron_expr, now).get_next(datetime)


# ---------------------------------------------------------------------------
# Producer output
# ---------------------------------------------------------------------------


def parse_items(stdout: str, entry_name: str) -> list[dict[str, Any]]:
    """The JSON objects a producer printed, one per line.

    A bad line costs that line and nothing else: the rest of the fire proceeds.
    Silently dropping it would be worse than the parse error it came from, so each
    one is logged with the offending text.
    """
    items: list[dict[str, Any]] = []
    for lineno, line in enumerate(stdout.splitlines(), start=1):
        text = line.strip()
        if not text:
            continue
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            logger.error(
                "cron %s: line %d is not JSON (%s): %.200s",
                entry_name,
                lineno,
                exc,
                text,
            )
            continue
        if not isinstance(parsed, dict):
            logger.error(
                "cron %s: line %d is %s, not a JSON object: %.200s. "
                "A producer emitting an array should pipe through `jq -c '.[]'`.",
                entry_name,
                lineno,
                type(parsed).__name__,
                text,
            )
            continue
        key = parsed.get("key")
        if not isinstance(key, str) or not key.strip():
            logger.error(
                "cron %s: line %d has no usable 'key', so it cannot be deduplicated "
                "or resumed; skipping: %.200s",
                entry_name,
                lineno,
                text,
            )
            continue
        items.append(parsed)
    return items


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------


def log_path(entry_name: str) -> Path:
    """`logs/cron-<entry>-<host>-<date>.log`; `cron-<entry>` is the role."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return logs.log_file(f"cron-{entry_name}", directory=LOG_DIR)


def append_log(entry_name: str, block: str) -> None:
    try:
        with log_path(entry_name).open("a", encoding="utf-8") as handle:
            handle.write(block)
    except OSError as exc:
        # The daemon log still has the story; losing the per-entry copy is not
        # worth dropping a fire over.
        logger.warning("cron %s: could not write its log: %s", entry_name, exc)


def _log_header(entry_name: str, kind: str, detail: str) -> None:
    stamp = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
    append_log(entry_name, f"\n=== {stamp} fire ({kind}) ===\n{detail}\n")


# ---------------------------------------------------------------------------
# Run-now trigger
# ---------------------------------------------------------------------------


def _trigger_path() -> Path:
    """The run-now trigger file, under the *current* data dir's state dir.

    Resolved per call against `agent.DATA_DIR` for the same reason as
    `config_paths`: redirecting the data dir redirects this too. The state dir
    is where the heartbeat and pid files live, so the trigger sits with the
    rest of the control plane.
    """
    from claude_on_the_fly.agent import DATA_DIR as data_dir

    return data_dir / "state" / "cron.trigger"


def request_run_now(entry_name: str) -> None:
    """Ask the cron daemon to fire `entry_name` on its next loop wake.

    Writes the trigger file the daemon polls. Atomic (tmp + replace) so the
    daemon never reads a half-written file; the daemon drains by rename, so a
    request that lands mid-drain is picked up by the next drain rather than
    lost. The daemon validates the name against its loaded entries.
    """
    path = _trigger_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        data = json.loads(path.read_text()) if path.is_file() else {}
    except (OSError, json.JSONDecodeError):
        data = {}
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        entries = []
    entries = [e for e in entries if isinstance(e, str)]
    if entry_name not in entries:
        entries.append(entry_name)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"entries": entries}))
    tmp.replace(path)


# ---------------------------------------------------------------------------
# Daemon
# ---------------------------------------------------------------------------


def _with_scheduled_at(scheduled_at: str) -> dict[str, str]:
    """This process's environment plus the fire's scheduled time."""
    return {**os.environ, SCHEDULED_AT_ENV: scheduled_at}


def _scheduled_entries(config: Path) -> list[CronEntry]:
    """Reject stale sandbox selectors before replacing the active schedule."""
    entries = load_config(config)
    targets = {entry.name for entry in entries if entry.kind != "retention"}
    unknown = sandbox_routes.policy().jobs.keys() - targets
    if unknown:
        raise ValueError(
            "sandbox.scheduler.jobs must name existing command or prompt definitions: "
            + ", ".join(sorted(unknown))
        )
    return entries


class CronDaemon:
    """Fires due entries and enqueues the work they produce."""

    def __init__(
        self,
        config_path: Path,
        queue: JobQueue,
        key_state: KeyStateStore,
        alert_sink: AlertSink | None = None,
    ):
        self._config_path = config_path
        self._queue = queue
        self._key_state = key_state
        self._alert_sink = alert_sink
        self._state: dict[str, EntryState] = {}
        self._mtime = 0.0
        self._stop = asyncio.Event()
        self._command_tasks: set[asyncio.Task] = set()
        self._shell_brokers: JobBrokers | None = None

    @contextlib.asynccontextmanager
    async def shell_services(self) -> AsyncIterator[None]:
        """Only explicit scheduler rules opt host shell commands into a jail."""
        mode = sandbox_routes.policy().shell_mode()
        if mode in (None, "off"):
            yield
            return
        with sandbox_routes.use(mode, shell=True):
            await sandbox.verify_boundary()
        brokers = JobBrokers()
        await brokers.start(scheduler=True)
        self._shell_brokers = brokers
        try:
            yield
        finally:
            await self.stop()
            self._shell_brokers = None
            await brokers.stop()

    @contextlib.asynccontextmanager
    async def _shell_process(
        self, name: str, command: str, scheduled_at: str, **streams: Any
    ) -> AsyncIterator[asyncio.subprocess.Process]:
        mode = sandbox_routes.policy().shell(name)
        logger.info("cron %s: shell sandbox=%s", name, mode or "off")
        if mode in (None, "off"):
            yield await asyncio.create_subprocess_shell(
                command,
                **streams,
                env=_with_scheduled_at(scheduled_at),
                start_new_session=True,
            )
            return
        if self._shell_brokers is None:
            raise sandbox.SandboxModeError("Missing scheduler sandbox services")
        # Cron entry names are validated at load. Keep the producer's cwd
        # apart from every downstream agent and every other producer.
        workspace = DATA_DIR / "workspaces" / "scheduler" / name
        workspace.mkdir(parents=True, exist_ok=True)
        with sandbox_routes.use(mode, shell=True, target=("job", name)):
            async with self._shell_brokers.for_job(workspace, name) as env:
                token = sandbox.session_env(env)
                try:
                    argv = sandbox.wrap(["/bin/sh", "-c", command], workspace)
                    child_env = sandbox.agent_env()
                    assert child_env is not None
                    child_env[SCHEDULED_AT_ENV] = scheduled_at
                    yield await asyncio.create_subprocess_exec(
                        *argv,
                        **streams,
                        cwd=workspace,
                        env=child_env,
                        start_new_session=True,
                    )
                finally:
                    sandbox.reset_session_env(token)

    # --- config ---

    def reload(self) -> tuple[set[str], set[str], set[str]]:
        entries = _scheduled_entries(self._config_path)
        now = datetime.now()
        fresh: dict[str, EntryState] = {}
        for entry in entries:
            previous = self._state.get(entry.name)
            if (
                previous is not None
                and previous.entry.cron == entry.cron
                and previous.entry.at == entry.at
            ):
                # Keep the pending fire time so editing an unrelated field does
                # not silently reschedule the entry.
                fresh[entry.name] = EntryState(
                    entry=entry, next_fire=previous.next_fire
                )
            else:
                if entry.at is not None:
                    first_fire = entry.at
                else:
                    # Validation guarantees a cron expression when 'at' is absent.
                    assert entry.cron is not None
                    first_fire = next_fire(entry.cron, now)
                fresh[entry.name] = EntryState(entry=entry, next_fire=first_fire)
        added = set(fresh) - set(self._state)
        removed = set(self._state) - set(fresh)
        changed = {
            name
            for name in set(fresh) & set(self._state)
            if self._state[name].entry != fresh[name].entry
        }
        self._state = fresh
        self._mtime = self._config_path.stat().st_mtime
        return added, removed, changed

    def _maybe_reload(self) -> None:
        try:
            mtime = self._config_path.stat().st_mtime
        except OSError as exc:
            logger.warning("cron: config stat failed: %s", exc)
            return
        if mtime == self._mtime:
            return
        try:
            added, removed, changed = self.reload()
        except ValueError as exc:
            logger.error("cron: config reload failed, keeping prior entries: %s", exc)
            return
        logger.info(
            "cron: reloaded (+%d -%d ~%d)", len(added), len(removed), len(changed)
        )

    # --- loop ---

    async def run(self) -> None:
        self.reload()
        self._print_summary()
        await self._catch_up_missed(datetime.now())
        while not self._stop.is_set():
            await self._sleep_to_next_minute()
            if self._stop.is_set():
                break
            self._maybe_reload()
            await self._drain_triggers()
            now = datetime.now()
            for state in list(self._state.values()):
                if state.next_fire > now:
                    continue
                if state.entry.at is not None:
                    # One-shot: one attempt, then never again in this process.
                    # Setting _NEVER_FIRE before the check keeps a spent entry
                    # from re-entering here every minute after a restart.
                    state.next_fire = _NEVER_FIRE
                    if self._at_spent(state.entry):
                        continue
                    await self._fire(state.entry, state.entry.at)
                    self._key_state.record_fire(state.entry.name, _ONE_SHOT_FINGERPRINT)
                else:
                    # Validation guarantees a cron expression when 'at' is absent.
                    assert state.entry.cron is not None
                    scheduled = state.next_fire
                    state.next_fire = next_fire(state.entry.cron, now)
                    self._record_schedule(state.entry, scheduled)
                    await self._fire(state.entry, scheduled)

    def _running_command_names(self) -> list[str]:
        """Entry names of the commands running right now."""
        return sorted(task.get_name() for task in self._command_tasks)

    def _is_running(self, name: str) -> bool:
        """Whether this entry has a command or producer in flight.

        Asks each task rather than reading `_running_command_names`, because a
        finished task stays in the set until its done-callback runs on the next
        loop iteration. Naming it in a log line one tick late costs nothing;
        letting it veto the next fire would drop a poll for no reason.
        """
        return any(
            task.get_name() == name and not task.done() for task in self._command_tasks
        )

    def heartbeat_extra(self) -> dict:
        """The commands running right now, by entry name.

        Published so the supervisor can say what a stop will cancel *before* it
        signals. Nothing else can see it: a command task lives in this process.
        """
        return {"running_commands": self._running_command_names()}

    async def stop(self) -> None:
        """Stop polling and cancel any command still running.

        Nothing is lost that a notice could recover: a queued job is already
        durable, and a cancelled command re-fires on its own schedule. So this
        names the entries it cut in the daemon log instead. The entry's own log
        gets its `*** cancelled during shutdown ***` marker from
        `_run_side_effect`; without this, the daemon log showed a clean exit and
        the operator had to open every entry to find out which run died.
        """
        self._stop.set()
        pending = list(self._command_tasks)
        if pending:
            logger.warning(
                "cron: shutdown cancelled %d running command(s): %s",
                len(pending),
                ", ".join(self._running_command_names()),
            )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _sleep_to_next_minute(self) -> None:
        """Wait until the next minute boundary, waking early for a run-now
        trigger.

        The trigger file is polled at 1s granularity so a run-now request
        lands within a second instead of waiting out the rest of the minute.
        """
        now = datetime.now()
        wait = 60 - now.second - now.microsecond / 1_000_000
        deadline = time.monotonic() + wait
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            if self._trigger_pending():
                return
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._stop.wait(), timeout=min(1.0, remaining))
                return

    def _trigger_pending(self) -> bool:
        """Whether a run-now request is waiting, or a crashed drain left one."""
        path = _trigger_path()
        return path.is_file() or path.with_suffix(".draining").is_file()

    async def _drain_triggers(self) -> None:
        """Fire every entry a run-now request named, then remove the request.

        Rename-then-read: a request written between the read and the remove
        survives as a fresh file for the next drain instead of being deleted
        unseen. Fires through `_fire`, so a run-now respects the same gates as
        a scheduled fire (outstanding-job skip, max_concurrent, key backoff).
        """
        path = _trigger_path()
        drain = path.with_suffix(".draining")
        source = path if path.is_file() else (drain if drain.is_file() else None)
        if source is None:
            return
        try:
            os.replace(source, drain)
        except FileNotFoundError:
            return
        try:
            data = json.loads(drain.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("cron: unreadable run-now trigger: %s", exc)
            drain.unlink(missing_ok=True)
            return
        drain.unlink(missing_ok=True)
        entries = data.get("entries") if isinstance(data, dict) else None
        if not isinstance(entries, list):
            logger.warning("cron: malformed run-now trigger, ignoring")
            return
        for name in entries:
            if not isinstance(name, str):
                continue
            state = self._state.get(name)
            if state is None:
                logger.warning("cron: run-now for unknown entry %r", name)
                continue
            logger.info("cron: run-now firing %s", name)
            # A run-now has no schedule of its own; it is due the moment it asks.
            await self._fire(state.entry, datetime.now())

    def _at_spent(self, entry: CronEntry) -> bool:
        """Whether this one-shot entry already fired, per the key-state store.

        The store is durable across restarts, which the in-memory `EntryState`
        is not: without it, a daemon restart after the fire time would run the
        entry a second time. The same store backs the producers' once-only
        bookkeeping, so this adds no new state format.
        """
        reason = self._key_state.should_skip(
            entry.name, _ONE_SHOT_FINGERPRINT, max_fires=1
        )
        if reason:
            logger.info("cron %s: one-shot already fired (%s)", entry.name, reason)
            return True
        return False

    # --- missed fires ---

    def _schedule_key(self, entry: CronEntry) -> str:
        return f"{entry.name}/{_SCHEDULE_ITEM}"

    def _record_schedule(self, entry: CronEntry, scheduled: datetime) -> None:
        """Keep the time this fire was scheduled for, with the expression it came from.

        Read on the next start to find the fires an outage swallowed. The
        expression is kept so an edited schedule never counts the old one's
        occurrences as missed.
        """
        try:
            state = self._key_state.load(self._schedule_key(entry))
            state.extras = {"scheduled_at": _stamp(scheduled), "cron": entry.cron}
            self._key_state.save(self._schedule_key(entry), state)
        except OSError:
            logger.exception("cron %s: could not record its scheduled fire", entry.name)

    def _last_scheduled(self, entry: CronEntry) -> datetime | None:
        """The last recorded fire of this entry's current expression, or None."""
        extras = self._key_state.load(self._schedule_key(entry)).extras
        if extras.get("cron") != entry.cron:
            return None
        try:
            return datetime.fromisoformat(str(extras.get("scheduled_at")))
        except ValueError:
            return None

    async def _catch_up_missed(self, now: datetime) -> None:
        """Report the fires that fell inside the outage, and catch up the opted-in.

        Before this, a restart scheduled each entry from now, and everything due
        while the daemon was down vanished without a line in any log. Now each
        such entry logs one line and the whole start sends one alert. An entry
        with `catch_up` whose latest miss is inside that window fires once, for
        that latest miss only: a daily report run three times proves nothing.

        An entry with no usable record (new, first start after this change, or a
        changed expression) records now and replays nothing.
        """
        lines: list[str] = []
        for state in list(self._state.values()):
            entry = state.entry
            if entry.cron is None:
                continue
            last = self._last_scheduled(entry)
            if last is None:
                self._record_schedule(entry, now)
                continue
            count, latest = missed_fires(entry.cron, last, now)
            if latest is None:
                continue
            shown = f"{count}" if count < MAX_MISSED_COUNT else f"{count}+"
            logger.warning(
                "cron: missed %s x%s (last %s)", entry.name, shown, _stamp(latest)
            )
            line = f"{entry.name} x{shown} (last {_stamp(latest)})"
            if entry.catch_up is not None and now - latest <= timedelta(
                seconds=entry.catch_up
            ):
                logger.info("cron: catching up %s for %s", entry.name, _stamp(latest))
                line += ", caught up once"
                self._record_schedule(entry, latest)
                await self._fire(entry, latest)
            else:
                self._record_schedule(entry, now)
            lines.append(line)
        if lines:
            await self._alert_missed(lines)

    async def _alert_missed(self, lines: list[str]) -> None:
        """One alert for every entry this start found missed. Guarded like the rest."""
        if self._alert_sink is None:
            return
        text = "missed scheduled fires while stopped:\n" + "\n".join(lines)
        try:
            await self._alert_sink.alert(
                {"kind": "daemon", "entry": "claude-cron"}, Result(ok=False, text=text)
            )
        except Exception:
            logger.exception("cron: could not alert the missed fires")

    # --- firing ---

    async def _fire(self, entry: CronEntry, scheduled: datetime) -> None:
        """Start an entry's work and return. No kind of entry blocks the caller.

        The scheduling loop awaits this once per due entry, so anything slow here
        delays every entry due in the same minute. A producer's shell command is
        the slow one: it used to be awaited inline, and a 38s poll pushed the
        other entries due at `:00` 38s late.
        """
        if sandbox_ops.paused(("job", entry.name)):
            logger.warning("cron: %s paused by operator, skipping fire", entry.name)
            return
        logger.info("cron: firing %s (%s)", entry.name, entry.kind)
        stamp = _run_stamp(scheduled)
        try:
            if entry.kind == "retention":
                if not self._is_running(entry.name):
                    self._spawn(entry, self._run_retention)
            elif entry.kind == "command":
                self._spawn_command(entry, stamp)
            elif entry.kind == "prompt":
                self._enqueue_plain(entry, stamp)
            else:
                self._spawn_producer(entry, stamp)
        except Exception:
            # One broken entry must not take the daemon down; the next fire of
            # every other entry is still due.
            logger.exception("cron %s: fire failed", entry.name)

    async def _run_retention(self, entry: CronEntry) -> None:
        assert entry.retention_days is not None
        count, size = await asyncio.to_thread(
            workspace_retention.sweep,
            agent.DATA_DIR,
            entry.retention_days,
            apply=True,
            stopping=self._stop.is_set,
        )
        append_log(entry.name, f"Removed {count} files ({size} bytes)\n")

    def _enqueue_plain(self, entry: CronEntry, scheduled_at: str) -> None:
        """One job per fire, keyed to the entry so two cannot overlap."""
        key = entry.name
        if self._queue.count_unfinished(entry.name) > 0:
            logger.info(
                "cron %s: previous run still outstanding, skipping this fire",
                entry.name,
            )
            return
        try:
            prompt = _LIQUID_ENV.from_string(entry.prompt_source()).render(
                scheduled_at=scheduled_at
            )
        except (OSError, LiquidError) as exc:
            logger.error("cron %s: cannot render prompt: %s", entry.name, exc)
            return
        _log_header(entry.name, "prompt", f"> {prompt}")
        # No session_key: each fire of a scheduled prompt starts clean, which is
        # what it meant before keys existed and what a daily digest wants.
        self._enqueue(entry, key=key, session_key=None, prompt=prompt)

    async def _fire_producer(self, entry: CronEntry, scheduled_at: str) -> None:
        assert entry.command is not None
        stdout, rc = await self._run_command(
            entry.command,
            entry_name=entry.name,
            timeout=entry.producer_timeout,
            capture=True,
            scheduled_at=scheduled_at,
        )
        if rc != 0:
            logger.error(
                "cron %s: producer exited %s; skipping this fire%s",
                entry.name,
                rc,
                f": {stdout.strip()[:400]}" if stdout.strip() else "",
            )
            note = f": {stdout.strip()}" if rc is None else ""
            await self._alert_failure(entry, f"producer exited {rc}{note}")
            return
        items = parse_items(stdout, entry.name)
        if not items:
            logger.debug("cron %s: producer emitted no items", entry.name)
            return
        self._admit(entry, items, scheduled_at)

    def _admit(
        self, entry: CronEntry, items: Iterable[dict[str, Any]], scheduled_at: str
    ) -> None:
        """Enqueue what this entry is allowed to take on right now.

        Three gates, cheapest first: already queued, over the entry's cap, or held
        back by the key's own history (backing off after a failure, or parked for
        making no progress). Each rejection is logged, because a silent skip is
        indistinguishable from a producer that found nothing.
        """
        outstanding = self._queue.count_unfinished(entry.name)
        template = _LIQUID_ENV.from_string(entry.prompt_source())
        render_failures = 0
        enqueued = 0

        for item in items:
            item_key = str(item["key"])
            key = f"{entry.name}/{item_key}"

            if self._queue.count_unfinished(entry.name, item_key) > 0:
                logger.debug("cron %s: %s already queued", entry.name, item_key)
                continue
            if outstanding >= entry.max_concurrent:
                logger.info(
                    "cron %s: at max_concurrent=%d, deferring %s to a later fire",
                    entry.name,
                    entry.max_concurrent,
                    item_key,
                )
                continue

            reason = self._key_state.should_skip(
                key, fingerprint(item), max_fires=entry.max_fires
            )
            if reason:
                logger.info("cron %s: skipping %s: %s", entry.name, item_key, reason)
                continue

            try:
                prompt = template.render(item=item, scheduled_at=scheduled_at)
            except LiquidError as exc:
                render_failures += 1
                logger.warning(
                    "cron %s: cannot render prompt for %s: %s",
                    entry.name,
                    item_key,
                    exc,
                )
                continue

            _log_header(entry.name, f"producer item {item_key}", f"> {prompt}")
            self._enqueue(entry, key=key, session_key=key, prompt=prompt)
            self._key_state.record_fire(key, fingerprint(item))
            outstanding += 1
            enqueued += 1

        if render_failures and enqueued == 0:
            # Every item failing the same way is a template that does not match
            # what this producer emits, which is a config bug rather than one
            # item's bad data.
            logger.error(
                "cron %s: no item could be rendered (%d failed) — the prompt "
                "references fields this producer does not emit",
                entry.name,
                render_failures,
            )

    def _enqueue(
        self, entry: CronEntry, *, key: str, session_key: str | None, prompt: str
    ) -> None:
        job = Job(
            id=f"{time.time_ns()}-{uuid4().hex[:8]}",
            prompt=prompt,
            origin={
                "kind": "cron",
                "entry": entry.name,
                **({"record_usage": True} if entry.record_usage else {}),
            },
            key=key,
            session_key=session_key,
            timeout=float(entry.timeout),
            platform="cron",
            profile=entry.profile,
            min_tool_calls=entry.min_tool_calls,
            success_marker=entry.success_marker,
        )
        self._queue.enqueue(job)
        logger.info("cron %s: queued %s as %s", entry.name, key, job.id)

    # --- running a command off the loop ---

    def _spawn(self, entry: CronEntry, work: _EntryWork) -> None:
        """Run `work(entry)` as a task named after its entry.

        `work` is the coroutine *function*, not a coroutine: a task cancelled
        before its first step never calls it, and a coroutine built by the caller
        would then be left unawaited. `stop` cancels exactly that way.

        The name is the only route back from the task to the entry, and three
        things read it: `stop` to say what it cancelled, `heartbeat_extra` to
        publish what a stop *would* cancel, and `_is_running` to tell whether
        this entry is already working.
        """
        task = asyncio.create_task(self._logged(entry, work), name=entry.name)
        self._command_tasks.add(task)
        task.add_done_callback(self._command_tasks.discard)

    async def _logged(self, entry: CronEntry, work: _EntryWork) -> None:
        """Report a failure the task's caller is no longer around to catch.

        `_fire`'s own try/except only covers starting the task now, so without
        this an exception would sit unretrieved in a Task object until the
        garbage collector mentioned it, with no entry name attached. A swallowed
        failure in a poll is the failure this daemon can least afford.
        """
        try:
            await work(entry)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("cron %s: fire failed", entry.name)

    def _spawn_producer(self, entry: CronEntry, scheduled_at: str) -> None:
        """Run the producer off the loop, one at a time per entry.

        Two overlapping runs of the same poll would emit the same work list
        twice, so a fire that arrives while the previous producer is still
        running is dropped rather than queued: a producer that cannot keep up
        with its own schedule is a config problem, and the next scheduled fire
        picks the work up anyway. It logs at INFO because the operator's fix is
        to widen the cron expression or speed the command up.
        """
        if self._is_running(entry.name):
            logger.info(
                "cron %s: producer from a previous fire is still running, "
                "skipping this fire",
                entry.name,
            )
            return
        self._spawn(
            entry, functools.partial(self._fire_producer, scheduled_at=scheduled_at)
        )

    # --- side-effect commands ---

    def _spawn_command(self, entry: CronEntry, scheduled_at: str) -> None:
        self._spawn(
            entry, functools.partial(self._run_side_effect, scheduled_at=scheduled_at)
        )

    async def _run_side_effect(self, entry: CronEntry, scheduled_at: str) -> None:
        assert entry.command is not None
        started = datetime.now()
        _log_header(entry.name, "command", f"$ {entry.command}")
        try:
            with log_path(entry.name).open("a", encoding="utf-8") as handle:
                async with self._shell_process(
                    entry.name,
                    entry.command,
                    scheduled_at,
                    stdout=handle,
                    stderr=asyncio.subprocess.STDOUT,
                ) as proc:
                    try:
                        rc = await asyncio.wait_for(proc.wait(), timeout=entry.timeout)
                        note = ""
                    except TimeoutError:
                        await _kill_command_group(proc)
                        rc = proc.returncode
                        note = f" (timed out after {entry.timeout}s)"
                    except asyncio.CancelledError:
                        await _kill_command_group(proc)
                        raise
        except asyncio.CancelledError:
            append_log(entry.name, "*** cancelled during shutdown ***\n")
            raise
        except OSError as exc:
            logger.exception("cron %s: command failed to start", entry.name)
            append_log(entry.name, f"=== could not start: {exc} ===\n")
            return
        elapsed = (datetime.now() - started).total_seconds()
        append_log(
            entry.name, f"=== done exit={rc} duration={elapsed:.1f}s{note} ===\n"
        )
        if rc != 0 or note:
            await self._alert_failure(entry, f"command exited {rc}{note}")

    async def _alert_failure(self, entry: CronEntry, text: str) -> None:
        """Tell the alert channel(s) that this entry's run failed.

        Guarded: an alert is a heads-up, not a delivery, and a dead alert
        channel must not take the daemon down. The entry's log already has
        the full story either way.
        """
        mode = sandbox_routes.policy().shell(entry.name)
        if mode in ("jail", "env"):
            with sandbox_routes.use(mode, shell=True, target=("job", entry.name)):
                sandbox_ops.failure(sandbox_ops.classify(text), sandbox_routes.turn())
        if self._alert_sink is None:
            return
        try:
            await self._alert_sink.alert(
                {"kind": "cron", "entry": entry.name}, Result(ok=False, text=text)
            )
        except Exception:
            logger.exception("cron %s: could not alert its failure", entry.name)

    async def _run_command(
        self,
        command: str,
        *,
        timeout: float,
        capture: bool,
        scheduled_at: str,
        entry_name: str = "",
    ) -> tuple[str, int | None]:
        """Run a shell command, optionally capturing stdout. Returns (stdout, rc)."""
        pipe = asyncio.subprocess.PIPE if capture else None
        async with self._shell_process(
            entry_name,
            command,
            scheduled_at,
            stdout=pipe,
            stderr=asyncio.subprocess.PIPE,
        ) as proc:
            try:
                out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
            except TimeoutError:
                await _kill_command_group(proc)
                return f"timed out after {timeout}s", None
            except asyncio.CancelledError:
                await _kill_command_group(proc)
                raise
        if err:
            # A producer's stderr is where its own diagnostics go, and swallowing
            # them is what makes "it just stopped finding tickets" unanswerable.
            logger.warning(
                "cron: producer stderr: %s",
                err.decode(errors="replace").strip()[:1000],
            )
        text = out.decode(errors="replace") if out else ""
        if len(text) > MAX_PRODUCER_BYTES:
            logger.error(
                "cron: producer printed %d bytes, truncating to %d",
                len(text),
                MAX_PRODUCER_BYTES,
            )
            text = text[:MAX_PRODUCER_BYTES]
        return text, proc.returncode

    # --- summary ---

    def _print_summary(self) -> None:
        print(
            f"Cron started — {len(self._state)} entries from {self._config_path}",
            file=sys.stderr,
        )
        rows = sorted(self._state.values(), key=lambda s: s.next_fire)
        if not rows:
            return
        name_width = max(len(s.entry.name) for s in rows)

        def schedule(entry: CronEntry) -> str:
            # A one-shot has no cron expression; show its at-time instead, the
            # same way the entry table in the docs shows both fields.
            return entry.cron if entry.cron is not None else f"at {entry.at:%H:%M}"

        sched_width = max(len(schedule(s.entry)) for s in rows)
        for state in rows:
            sched = schedule(state.entry)
            print(
                f"  {state.entry.name:<{name_width}}  "
                f"{sched:<{sched_width}}  "
                f"{state.entry.kind:<8}  next: {state.next_fire:%a %H:%M}",
                file=sys.stderr,
            )


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> int:
    import argparse

    from claude_on_the_fly import envfile
    from claude_on_the_fly.heartbeat import (
        HeartbeatWriter,
        InstanceAlreadyClaimed,
        InstanceLockUnavailable,
    )
    from claude_on_the_fly.jobs.registry import make_queue
    from claude_on_the_fly.preflight import setup_daemon_logging

    parser = argparse.ArgumentParser(prog="claude-cron")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"YAML config path (default: {DEFAULT_CONFIG})",
    )
    args = parser.parse_args()

    envfile.load_into_process()
    setup_daemon_logging("cron")

    # Before resolving: an install that predates the rename gets its config
    # rewritten once, so it is `cron.yaml` the operator edits from here on.
    if args.config is None:
        migrated = migrate_legacy_config()
        if migrated:
            logger.info("cron: %s", migrated)
            print(f"cron: {migrated}", file=sys.stderr)

    config = resolve_config_path(args.config)
    if not config.is_file():
        raise SystemExit(f"config not found: {config}")
    settings.check_operator_settings()
    try:
        _scheduled_entries(config)
    except (ValueError, sandbox.SandboxModeError) as exc:
        raise SystemExit(f"config error: {exc}") from exc

    from claude_on_the_fly.jobs.alerts import build_alert_sink

    queue = make_queue()
    daemon = CronDaemon(
        config_path=config,
        queue=queue,
        key_state=KeyStateStore(DATA_DIR / "jobs"),
        # Unfiltered: every alert this daemon sends is about its own schedule.
        # The cron-origin filter is for the worker, which also runs chat jobs, and
        # it dropped the missed-fires alert, whose origin is the daemon.
        alert_sink=build_alert_sink(settings.environment(), cron_only=False),
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            with contextlib.suppress(NotImplementedError):
                loop.add_signal_handler(
                    sig, lambda: asyncio.ensure_future(daemon.stop())
                )
        heartbeat = HeartbeatWriter("cron", extra_provider=daemon.heartbeat_extra)
        heartbeat.claim()
        beat = asyncio.create_task(heartbeat.run())
        try:
            async with daemon.shell_services():
                heartbeat.sandbox = sandbox_ops.started(
                    "cron", daemon._shell_brokers, None
                )
                await daemon.run()
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)
            heartbeat.remove_owned()
            heartbeat.release()

    try:
        with contextlib.suppress(KeyboardInterrupt):
            asyncio.run(_run())
    except (
        InstanceAlreadyClaimed,
        InstanceLockUnavailable,
        sandbox.SandboxModeError,
        sandbox.SandboxBoundaryError,
    ) as exc:
        # One line and exit 2, the shape every other startup refusal uses. The
        # freshness guard above cannot cover the case that matters here: a
        # heartbeat old enough to look dead while its process is still running.
        sys.stderr.write(f"claude-cron: {exc}\n")
        return 2
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

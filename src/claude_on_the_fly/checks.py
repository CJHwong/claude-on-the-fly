"""Structured preflight checks.

Each checker takes an env mapping and returns a list of CheckResult. Pure
functions — no I/O for env checks, optional `shutil.which` for binary checks.

Used by:
- preflight.py: raises SystemExit on any non-ok result (backward-compatible behavior)
- tui/screens/doctor.py: renders results with fix hints
- tui/env_editor.py: maps changed env vars back to affected daemons via FRONTEND_ENV_VARS
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from uuid import uuid4

from claude_on_the_fly import envfile
from claude_on_the_fly.interim import interim_progress_reads_as_on

Status = Literal["ok", "missing", "invalid", "warn"]


def fix_hint(name: str) -> str:
    """Where to set `name`, by its environment-variable spelling.

    Derived from `settings.FIELDS` rather than written out per call site, so a
    setting that moves to the config file cannot leave a hint pointing at `.env`
    behind. That was not hypothetical: three checkers sent an operator to `.env` for
    a value the file had taken over, which is the worst kind of stale doc -- a
    diagnostic that is confidently wrong at the moment someone needs it.

    Resolved against `agent.DATA_DIR` per call, so a daemon on a redirected data
    dir (COTF_DATA_DIR) is told about its own files, not the default location's.
    """
    from claude_on_the_fly import settings
    from claude_on_the_fly.agent import DATA_DIR

    for path, field in settings.FIELDS.items():
        if field.env == name:
            return f"set `{path}` in {DATA_DIR / settings.FILENAME}"
    return f"set in {DATA_DIR / '.env'}"


def display_name(name: str) -> str:
    """User-facing spelling for a check's internal setting name.

    Checkers deliberately still consume and identify settings through the legacy
    environment-variable key space: it is the compatibility seam shared by the
    runtime, preflight, and tests.  Doctor output is configuration documentation,
    though, so showing ``OLLAMA_MODEL`` there after it moved to YAML sends the
    operator to the wrong file.  Translate migrated settings at the presentation
    boundary and leave real environment-only settings (tokens, LOG_LEVEL, etc.)
    unchanged.
    """
    from claude_on_the_fly import settings

    for path, field in settings.FIELDS.items():
        if field.env == name:
            return path
    return name


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: Status
    detail: str
    fix_hint: str | None = None


# ---------------------------------------------------------------------------
# Env var declarations — used by env_editor to map changes to daemons.
# ---------------------------------------------------------------------------

# Read by orchestrator.run, so they belong to whichever chat frontend is
# hosting it. Listed against both frontends below rather than in a group of
# their own, because env_editor maps a changed key to the daemons that must
# restart, and both of them must.
SANDBOX_ENV_VARS: tuple[str, ...] = (
    "COTF_SANDBOX",
    "COTF_SANDBOX_FS",
    "COTF_SANDBOX_EXTRA_PATHS",
    "COTF_SANDBOX_BROKER_ONLY_LOOPBACK",
)

TELEGRAM_ENV_VARS: tuple[str, ...] = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_ALLOWED_USER_ID",
    "TELEGRAM_STATS_MODE",
    *SANDBOX_ENV_VARS,
)
SLACK_ENV_VARS: tuple[str, ...] = (
    "SLACK_APP_TOKEN",
    "SLACK_TOKEN",
    "SLACK_ALLOWED_SENDER_IDS",
    "SLACK_BLOCKED_SENDER_IDS",
    "SLACK_SILENT_SENDER_IDS",
    "SLACK_SLASH_COMMAND",
    # Declared here and not in JOBS_ENV_VARS: the slack daemon is the process
    # that binds it (slack.JOB_COMMAND), so it is the one env_editor must
    # restart when it changes.
    "SLACK_JOB_COMMAND",
    "SLACK_STATS_MODE",
    *SANDBOX_ENV_VARS,
    # Deprecated aliases (still honored; see SLACK_LEGACY).
    "SLACK_USER_TOKEN",
    "SLACK_BOT_TOKEN",
    "SLACK_ALLOWED_USER_IDS",
    "SLACK_BLOCKED_USER_IDS",
    "SLACK_ALLOWED_BOT_IDS",
)
# The worker shares SLACK_TOKEN with the slack frontend (editing it affects both);
# JOBS_SLACK_TOKEN optionally overrides it. JOBS_TIMEOUT is the per-job wall-clock
# limit in seconds (0 or negative = no limit). JOBS_STALE_TTL_S is deferred with
# multi-worker support.
JOBS_ENV_VARS: tuple[str, ...] = (
    "JOBS_QUEUE_KIND",
    "JOBS_POLL_INTERVAL_S",
    "JOBS_TIMEOUT",
    "JOBS_SLACK_TOKEN",
    "SLACK_TOKEN",
)
BACKEND_ENV_VARS: tuple[str, ...] = (
    "AGENT_BACKEND",
    "CLAUDE_MODE",
    "CODEX_MODE",
    "OLLAMA_MODEL",
    "CLAUDE_MODEL",
    "CODEX_MODEL",
)

FRONTEND_ENV_VARS: dict[str, tuple[str, ...]] = {
    "telegram": TELEGRAM_ENV_VARS,
    "slack": SLACK_ENV_VARS,
    "cron": (),  # no per-frontend env vars; uses cron.yaml
    "jobs": JOBS_ENV_VARS,
}

# The chat frontends, in display order. This tuple is the single source of that
# order: the dashboard's chat rows, the history filter cycle, and the doctor all
# read it, so reordering here reorders every surface at once. The first entry is
# also the dashboard's default selection before a tab is activated.
CHAT_FRONTENDS: tuple[str, ...] = (
    "slack",
    "telegram",
)

# Every daemon the TUI can start/stop, chat frontends first.
SUPERVISABLE_FRONTENDS: tuple[str, ...] = (
    *CHAT_FRONTENDS,
    "cron",
    "jobs",
)


def _config_files() -> dict[str, Path]:
    """Per-frontend required config files. Resolved lazily so DATA_DIR can be
    monkeypatched in tests."""
    from claude_on_the_fly.cron import resolve_config_path

    # Resolved, not hardcoded: an install that has not been migrated off
    # `schedule.yaml` yet is configured, and doctor must not call it missing.
    return {"cron": resolve_config_path()}


def _config_validators() -> dict[str, Callable[[Path], object]]:
    """Per-frontend "does this config actually load?" callables.

    Imported lazily and per-frontend so a `doctor` run does not pull yaml,
    croniter and liquid into every caller just to check that a file exists.
    """
    from claude_on_the_fly.cron import load_config as load_cron

    return {"cron": load_cron}


def check_config_file(frontend: str) -> list[CheckResult]:
    """Verify any config file the frontend needs at startup is on disk and loads.

    Existence alone was the old check, and it passes on a config the daemon then
    refuses to start with — a bad cron expression, a prompt template that does not
    compile, a `prompt_file` that has been moved. Doctor is where somebody looks
    *before* starting a daemon, so it is where that has to surface.
    """
    path = _config_files().get(frontend)
    if path is None:
        return []
    if path.is_file():
        validate = _config_validators().get(frontend)
        if validate is not None:
            try:
                validate(path)
            except ValueError as exc:
                return [
                    CheckResult(
                        name=path.name,
                        status="invalid",
                        detail=str(exc),
                        fix_hint=f"fix {path} — the daemon will refuse to start",
                    )
                ]
        return [CheckResult(name=path.name, status="ok", detail=str(path))]
    return [
        CheckResult(
            name=path.name,
            status="missing",
            detail=f"required config not found at {path}",
            fix_hint="See README for examples",
        )
    ]


def check_commands() -> list[CheckResult]:
    """Validate the operator's `commands:` section the way the broker reads it.

    Every failure this catches is silent at runtime, which is why doctor is where
    it has to surface. A malformed section does not stop a daemon: `load_tools`
    logs an ERROR, falls back to the bundled tools, and every tool the operator
    added is simply absent -- the agent then meets an unshimmed binary and fails
    on its own credential store, which reads as a broken tool rather than as a
    config error. A tool that is not on PATH is skipped just as quietly, and
    deliberately so (shimming an absent binary would turn "command not found"
    into a confusing broker error), but an operator who just added it reads that
    silence as "configured". And an override that drops a bundled readback
    refusal is the one edit in this section that can hand the agent a credential.

    Takes no env: what the broker will do is decided by the file and by PATH.
    """
    # Deferred like the import in `fix_hint`: commands reaches agent through
    # logs, and checks is imported at TUI startup, where that chain is dead
    # weight for every screen that never opens doctor.
    from claude_on_the_fly import commands, settings

    raw = settings.operator("commands")
    if not raw:
        return []

    path = settings.operator_settings()
    try:
        tools = commands.parse_tools(raw, source=str(path))
    except ValueError as exc:
        return [
            CheckResult(
                name="commands",
                status="invalid",
                detail=(
                    f"{exc}; the broker falls back to the bundled tools, so every "
                    "tool added here is unavailable"
                ),
                fix_hint=f"fix the commands: section in {path}",
            )
        ]

    bundled_tools = {
        tool.name: tool
        for tool in commands.parse_tools(settings.bundled("commands"), source="bundled")
    }

    results: list[CheckResult] = []
    for tool in tools:
        base = bundled_tools.get(tool.name)
        if shutil.which(tool.name) is None:
            results.append(
                CheckResult(
                    name=tool.name,
                    status="warn",
                    detail="not on PATH, so it is skipped and never shimmed",
                    fix_hint=(
                        f"install {tool.name} on the daemon's PATH, or drop it "
                        "from commands.tools"
                    ),
                )
            )
        elif not tool.allow:
            # An override with no `allow` is the documented way to disable a
            # packaged tool, so it is only worth a warning when the operator
            # added the entry themselves and cannot have meant "refuse always".
            if base is not None:
                results.append(
                    CheckResult(
                        name=tool.name,
                        status="ok",
                        detail="bundled tool disabled by an override with no allow",
                    )
                )
            else:
                results.append(
                    CheckResult(
                        name=tool.name,
                        status="warn",
                        detail="allow is empty, so every invocation is refused",
                        fix_hint=(
                            "list the safe leading subcommands under "
                            f"commands.tools.allow in {path}"
                        ),
                    )
                )
        else:
            plural = "" if len(tool.allow) == 1 else "es"
            results.append(
                CheckResult(
                    name=tool.name,
                    status="ok",
                    detail=f"shimmed, {len(tool.allow)} allowed prefix{plural}",
                )
            )

        if base is None:
            continue
        lost = (base.readback - tool.readback) | {
            (flag,) for flag in base.readback_flags - tool.readback_flags
        }
        if lost:
            names = ", ".join(sorted(" ".join(item) for item in lost))
            results.append(
                CheckResult(
                    name=tool.name,
                    status="warn",
                    detail=(
                        f"the override no longer refuses {names}, which the "
                        "bundled entry kept out of the sandbox"
                    ),
                    fix_hint=(
                        f"restore the readback refusal for {tool.name} in {path} "
                        "unless you meant to forward the credential"
                    ),
                )
            )
    return results


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _require(env: Mapping[str, str], name: str, hint: str | None = None) -> CheckResult:
    value = env.get(name)
    if value is None or value == "":
        return CheckResult(
            name=name,
            status="missing",
            detail="not set",
            fix_hint=hint or fix_hint(name),
        )
    return CheckResult(name=name, status="ok", detail="set")


# ---------------------------------------------------------------------------
# Per-frontend env checks
# ---------------------------------------------------------------------------


def check_telegram(env: Mapping[str, str]) -> list[CheckResult]:
    results: list[CheckResult] = [_require(env, "TELEGRAM_BOT_TOKEN")]

    uid = env.get("TELEGRAM_ALLOWED_USER_ID", "")
    if not uid:
        results.append(
            CheckResult(
                name="TELEGRAM_ALLOWED_USER_ID",
                status="missing",
                detail="not set",
                fix_hint=fix_hint("TELEGRAM_ALLOWED_USER_ID"),
            )
        )
    else:
        try:
            int(uid)
            results.append(
                CheckResult(
                    name="TELEGRAM_ALLOWED_USER_ID", status="ok", detail=f"= {uid}"
                )
            )
        except ValueError:
            results.append(
                CheckResult(
                    name="TELEGRAM_ALLOWED_USER_ID",
                    status="invalid",
                    detail=f"must be an integer, got {uid!r}",
                    fix_hint="Use the numeric Telegram user ID, not the @handle",
                )
            )
    return results


def _slack_id_shape_ok(sid: str) -> bool:
    """Whether `sid` looks like a Slack sender id (`U...`/`W...`/`B...`).

    Real ids are an uppercase prefix letter followed by uppercase
    alphanumerics. Anything else -- a display name, an email, a channel
    id, a lowercase or punctuated typo -- will simply never match a
    sender, which is exactly the silent failure a warning exists for.
    """
    return (
        len(sid) >= 2
        and sid[0] in "UWB"
        and all(
            char.isascii() and (char.isupper() or char.isdigit()) for char in sid[1:]
        )
    )


def _check_slack_id_shapes(env: Mapping[str, str]) -> list[CheckResult]:
    """Warn on sender-list entries that cannot be Slack sender ids.

    Advisory (`warn`, never blocking): the daemon runs, the entry just
    never matches anybody, and the operator who typed a name instead of
    an id learns that at startup instead of from silence. Approvers get
    the same check plus one of their own: a `B...` bot id there is
    refused by the frontend (approving is a human act), so naming one is
    a configuration that cannot do what its author believes.
    """
    results: list[CheckResult] = []
    for name in (
        "SLACK_ALLOWED_SENDER_IDS",
        "SLACK_BLOCKED_SENDER_IDS",
        "SLACK_SILENT_SENDER_IDS",
    ):
        malformed = sorted(
            sid
            for sid in resolve_slack_ids(env, name)
            if sid != "*" and not _slack_id_shape_ok(sid)
        )
        if malformed:
            results.append(
                CheckResult(
                    name=name,
                    status="warn",
                    detail=(
                        f"{', '.join(malformed)} do(es) not look like Slack "
                        "sender ids (U.../W... for people, B... for bots) "
                        "and will never match a sender"
                    ),
                    fix_hint="Use the member/bot id from Slack, not a name",
                )
            )
    approvers = resolve_slack_ids(env, "SLACK_APPROVERS")
    bot_approvers = sorted(sid for sid in approvers if sid.startswith("B"))
    if bot_approvers:
        results.append(
            CheckResult(
                name="SLACK_APPROVERS",
                status="warn",
                detail=(
                    f"{', '.join(bot_approvers)} is/are bot id(s); approvers "
                    "must be people, and a list naming a bot approves "
                    "nobody"
                ),
                fix_hint="Name the operator's U... id in slack.approvers",
            )
        )
    malformed_approvers = sorted(
        sid
        for sid in approvers
        if sid != "*" and not sid.startswith("B") and not _slack_id_shape_ok(sid)
    )
    if malformed_approvers:
        results.append(
            CheckResult(
                name="SLACK_APPROVERS",
                status="warn",
                detail=(
                    f"{', '.join(malformed_approvers)} do(es) not look like "
                    "Slack user ids (U.../W...) and will never match an "
                    "approver"
                ),
                fix_hint="Use the member id from Slack, not a name",
            )
        )
    return results


def check_slack(env: Mapping[str, str]) -> list[CheckResult]:
    results: list[CheckResult] = []

    app_check = _require(env, "SLACK_APP_TOKEN")
    if app_check.status == "ok":
        token = env["SLACK_APP_TOKEN"]
        if not token.startswith("xapp-"):
            app_check = CheckResult(
                name="SLACK_APP_TOKEN",
                status="invalid",
                detail="must start with 'xapp-'",
                fix_hint="Use the App-Level Token from Slack admin, not the user token",
            )
    results.append(app_check)

    results.append(_check_slack_bearer(env))
    results.extend(_check_slack_id_shapes(env))

    command = env.get("SLACK_SLASH_COMMAND", "")
    if command:
        results.append(_check_slack_command(command))

    job_command = effective_job_command(env)
    if job_command:
        results.append(_check_slack_job_command(job_command))
        # Only when the trigger is live: that is exactly when this frontend
        # builds a queue (and could die on a bad kind), and when it starts
        # making promises a missing worker cannot keep.
        results.append(_check_queue_kind(env))
        results.append(_check_jobs_worker_reachable(env))

    return results


def _check_slack_command(command: str) -> CheckResult:
    """Validate SLACK_SLASH_COMMAND if set. It is optional, but a malformed one
    fails silently at runtime: slack_bolt registers the handler and Slack simply
    never routes anything to it."""
    from claude_on_the_fly.slack_manifest import command_error

    problem = command_error(command)
    if problem is None:
        return CheckResult(name="SLACK_SLASH_COMMAND", status="ok", detail=command)
    return CheckResult(
        name="SLACK_SLASH_COMMAND",
        status="invalid",
        detail=f"{command} {problem}",
        fix_hint="Unset it to drop the slash command, or run "
        "`claude-slack --manifest` to pick one and get a matching manifest",
    )


def _job_command_error(value: str) -> tuple[Status, str] | None:
    """None when `value` is a usable job trigger, else (status, why).

    The status separates "this cannot work" from "this works, but probably not
    as you meant": only the first is a reason to refuse to start the daemon.

    Three kinds of mistake, worth keeping apart: Slack never delivers it
    ('/', '<>&'); one of our own prefixes eats it ($stop, $continue); or it
    fires, but not as its author meant (whitespace, a leading word character).
    Only that last group is a trap rather than a dead trigger. Deliberately not
    a full charset check, for the same reason as `slack_manifest.command_error`:
    Slack is the authority on what a message may contain.
    """
    if any(char.isspace() for char in value):
        # Fires, so don't read this as "can never match": *internal* whitespace
        # matches — "$my job" on "$my job <task>" — but only on exactly the
        # spacing its author typed, so a doubled one misses with no error. Only
        # the *leading* form can never match, and a *trailing* one kills the
        # bare-trigger usage form: `_ingest_event` strips before comparing.
        return "invalid", "cannot contain whitespace"
    if value.startswith("/"):
        return (
            "invalid",
            "cannot start with '/' — Slack routes that as a slash command",
        )
    if any(char in value for char in "<>&"):
        # `_ingest_event` reads `event["text"]` raw, with nothing unescaping it.
        return (
            "invalid",
            "cannot contain '<', '>' or '&' — Slack escapes them in message text",
        )
    # The turn-control prefixes as literals: importing them from
    # `claude_on_the_fly.slack` would pull slack_bolt into every checks import.
    # test_checks.py `test_turn_control_prefixes_match_the_slack_constants`
    # fails on drift, so the duplication is checked rather than merely noted.
    if value == "$stop":
        # Matched by exact equality and wins first, so the trigger is not merely
        # dead: a bare "$stop" still aborts the turn while "$stop do the thing"
        # falls past it and queues a job — one prefix, two behaviours.
        return "invalid", "collides with the $stop turn-control prefix"
    if value == "$compact":
        # Same shape as $stop: exact-match, intercepted before the job branch, so
        # a bare "$compact" compacts while "$compact <task>" queues a job.
        return "invalid", "collides with the $compact turn-control prefix"
    if value == "$model":
        # Worse than the two above, because $model matches on a prefix: a
        # trigger equal to it is not merely shadowed for the bare word, it
        # swallows every message that opens with it. "$model do the thing"
        # would be read as a model change and refused, and the job its author
        # meant to queue would never be queued at all.
        return "invalid", "collides with the $model turn-control prefix"
    if value == "$continue":
        # Intercepted *after* the job branch, so a trigger equal to it shadows
        # the reply soft-limit reset entirely — a gated thread could never be
        # un-gated.
        return "invalid", "collides with the $continue turn-control prefix"
    if value[:1].isalnum():
        # A footgun, not a silent failure: it fires exactly as written, and the
        # trigger is matched against the head of every inbound message, so an
        # ordinary word swallows any message that opens with it.
        return (
            "warn",
            "should start with punctuation, e.g. `$job` — a plain word "
            "swallows every message beginning with it",
        )
    return None


def _check_slack_job_command(command: str) -> CheckResult:
    """Validate SLACK_JOB_COMMAND if set. It is optional, but a malformed one
    costs nothing at startup and everything at runtime — see
    `_job_command_error` for the three ways it goes wrong."""
    problem = _job_command_error(command)
    if problem is None:
        return CheckResult(name="SLACK_JOB_COMMAND", status="ok", detail=command)
    status, detail = problem
    return CheckResult(
        name="SLACK_JOB_COMMAND",
        status=status,
        detail=f"{command} {detail}",
        fix_hint="Unset it to drop the background-job trigger, or pick a "
        "punctuation-led value like `$job`",
    )


# Preferred env var -> deprecated fallbacks it replaces. Legacy names still work
# but are undocumented; run_slack warns when one is used. SLACK_ALLOWED_SENDER_IDS
# supersedes both the old user and bot allowlists (ids route by prefix).
SLACK_LEGACY: dict[str, tuple[str, ...]] = {
    "SLACK_TOKEN": ("SLACK_BOT_TOKEN", "SLACK_USER_TOKEN"),
    "SLACK_ALLOWED_SENDER_IDS": ("SLACK_ALLOWED_USER_IDS", "SLACK_ALLOWED_BOT_IDS"),
    "SLACK_BLOCKED_SENDER_IDS": ("SLACK_BLOCKED_USER_IDS",),
}


def _parse_ids(raw: str) -> set[str]:
    return {piece.strip() for piece in raw.split(",") if piece.strip()}


def resolve_slack_token(env: Mapping[str, str]) -> tuple[str | None, str]:
    """Return (var_name, token) for the first set Slack bearer var, or (None, "").
    The token kind (user vs bot) is inferred from its prefix, so one SLACK_TOKEN
    field covers both; SLACK_USER_TOKEN / SLACK_BOT_TOKEN still work."""
    for name in ("SLACK_TOKEN", *SLACK_LEGACY["SLACK_TOKEN"]):
        value = env.get(name, "")
        if value:
            return name, value
    return None, ""


def resolve_jobs_token(env: Mapping[str, str]) -> tuple[str | None, str]:
    """Return (var_name, token) for the claude-jobs notifier's Slack bearer.

    `JOBS_SLACK_TOKEN` overrides the shared `SLACK_TOKEN` so the worker can post
    under a different identity than the acking frontend (deployer-controlled).
    Falls back to `resolve_slack_token` (honoring the legacy aliases)."""
    override = env.get("JOBS_SLACK_TOKEN", "")
    if override:
        return "JOBS_SLACK_TOKEN", override
    return resolve_slack_token(env)


def resolve_slack_ids(env: Mapping[str, str], preferred: str) -> set[str]:
    """Resolve a comma-separated id set. The preferred var wins; otherwise its
    legacy fallbacks are merged (so the old split user/bot allowlists combine)."""
    raw = env.get(preferred, "")
    if raw:
        return _parse_ids(raw)
    ids: set[str] = set()
    for legacy in SLACK_LEGACY.get(preferred, ()):
        ids |= _parse_ids(env.get(legacy, ""))
    return ids


def slack_deprecations(env: Mapping[str, str]) -> list[tuple[str, str]]:
    """(legacy_var, preferred_var) for every deprecated Slack var in use — i.e.
    set while its preferred replacement is not."""
    out: list[tuple[str, str]] = []
    for preferred, legacy_names in SLACK_LEGACY.items():
        if env.get(preferred, ""):
            continue
        out.extend(
            (legacy, preferred) for legacy in legacy_names if env.get(legacy, "")
        )
    return out


def _check_slack_bearer(env: Mapping[str, str]) -> CheckResult:
    """A single bearer token, either kind: `xoxp-` (replies as you) or `xoxb-`
    (replies as the app). Set it as SLACK_TOKEN."""
    name, token = resolve_slack_token(env)
    if not token:
        return CheckResult(
            name="SLACK_TOKEN",
            status="missing",
            detail="set SLACK_TOKEN to an xoxp- (user) or xoxb- (bot) token",
            fix_hint=fix_hint("SLACK_TOKEN"),
        )
    if not token.startswith(("xoxp-", "xoxb-")):
        return CheckResult(
            name=name or "SLACK_TOKEN",
            status="invalid",
            detail="must start with 'xoxp-' (user) or 'xoxb-' (bot)",
            fix_hint="Use the User or Bot OAuth Token from Slack admin",
        )
    kind = "bot" if token.startswith("xoxb-") else "user"
    return CheckResult(name=name or "SLACK_TOKEN", status="ok", detail=f"set ({kind})")


# Mirrors `slack.DEFAULT_JOB_COMMAND`. Duplicated as a literal for the same
# reason the turn-control prefixes are: importing `claude_on_the_fly.slack`
# would pull slack_bolt into every checks import. Drift fails in
# test_checks.py::test_job_command_default_matches_the_slack_constant.
DEFAULT_JOB_COMMAND = "$job"


def effective_job_command(env: Mapping[str, str]) -> str | None:
    """The trigger this env actually produces, or None when jobs are off.

    Absent means the default; present-but-blank is the opt-out. Same rule as
    `slack._resolve_job_command`, applied to an arbitrary mapping so preflight
    can reason about a daemon's environment before it starts.
    """
    return env.get("SLACK_JOB_COMMAND", DEFAULT_JOB_COMMAND) or None


def check_jobs(env: Mapping[str, str]) -> list[CheckResult]:
    """The worker's notifier needs a resolvable Slack bearer token, the queue
    kind has to be one that exists, and something has to be able to enqueue."""
    return [
        _check_jobs_token(env),
        _check_queue_kind(env),
        _slack_job_producer_note(env),
        _check_alert_targets(env),
    ]


def _check_alert_targets(env: Mapping[str, str]) -> CheckResult:
    """Warn when an alert target is set but its token is missing.

    The worker refuses to start without a Slack token, so its alerts are
    covered; the cron producer is the one that would silently skip alerts.
    Advisory: an install that never configured alerts is legitimate.
    """
    channel = env.get("SLACK_ALERT_TARGET", "").strip()
    chat = env.get("TELEGRAM_ALERT_TARGET", "").strip()
    if not channel and not chat:
        return CheckResult(name="alert targets", status="ok", detail="none configured")
    missing = []
    if channel and not resolve_jobs_token(env)[1]:
        missing.append("SLACK_ALERT_TARGET needs JOBS_SLACK_TOKEN or SLACK_TOKEN")
    if chat and not env.get("TELEGRAM_BOT_TOKEN", "").strip():
        missing.append("TELEGRAM_ALERT_TARGET needs TELEGRAM_BOT_TOKEN")
    if not missing:
        return CheckResult(name="alert targets", status="ok", detail="configured")
    return CheckResult(
        name="alert targets",
        status="warn",
        detail="; ".join(missing),
    )


def _check_queue_kind(env: Mapping[str, str]) -> CheckResult:
    """Validate JOBS_QUEUE_KIND against the registry.

    Blocking, and deliberately also part of `check_slack`: `make_queue()` raises
    on an unknown kind, and the Slack frontend calls it while constructing the
    producer. Without this the typo surfaces as a daemon that dies at startup
    with a traceback — and it takes down *Slack*, not just jobs. Caught here it
    is one legible line naming the kinds that exist.
    """
    from claude_on_the_fly.jobs.registry import SUPPORTED_QUEUES

    kind = env.get("JOBS_QUEUE_KIND", "").strip().lower()
    if not kind:
        return CheckResult(name="JOBS_QUEUE_KIND", status="ok", detail="file (default)")
    if kind in SUPPORTED_QUEUES:
        return CheckResult(name="JOBS_QUEUE_KIND", status="ok", detail=kind)
    return CheckResult(
        name="JOBS_QUEUE_KIND",
        status="invalid",
        detail=f"{kind!r} is not a registered queue kind",
        fix_hint=f"Use one of: {', '.join(sorted(SUPPORTED_QUEUES))}, or unset it",
    )


def _check_jobs_worker_reachable(env: Mapping[str, str]) -> CheckResult:
    """Warn when Slack's job trigger is on but no worker is draining the queue.

    `$job` acks "I'll reply here when it's done" the moment it enqueues. With no
    worker that promise is never kept and nothing in the thread says so, which
    is the worst shape a failure can take — it looks like it worked.

    Advisory, not blocking: the worker may legitimately be started after the
    frontend, and refusing to run Slack because a *different* daemon is down
    would be the collateral damage this whole feature is gated to avoid.
    """
    from claude_on_the_fly.heartbeat import live_pid

    pid = live_pid("jobs")
    if pid is not None:
        return CheckResult(
            name="jobs worker", status="ok", detail=f"running (pid {pid})"
        )
    return CheckResult(
        name="jobs worker",
        status="warn",
        detail=(
            f"not running — {env.get('SLACK_JOB_COMMAND', '')} will ack jobs "
            "that nothing drains"
        ),
        fix_hint="Start it: `claude-tui start jobs`",
    )


def _check_jobs_token(env: Mapping[str, str]) -> CheckResult:
    """Honors JOBS_SLACK_TOKEN (worker-specific override) first, else the shared
    SLACK_TOKEN via `_check_slack_bearer`. Same token-kind rules as slack — no
    hardcoded identity, no mandated kind."""
    override = env.get("JOBS_SLACK_TOKEN", "")
    if not override:
        return _check_slack_bearer(env)
    if not override.startswith(("xoxp-", "xoxb-")):
        return CheckResult(
            name="JOBS_SLACK_TOKEN",
            status="invalid",
            detail="must start with 'xoxp-' (user) or 'xoxb-' (bot)",
            fix_hint="Use the User or Bot OAuth Token from Slack admin",
        )
    kind = "bot" if override.startswith("xoxb-") else "user"
    return CheckResult(name="JOBS_SLACK_TOKEN", status="ok", detail=f"set ({kind})")


def _slack_job_producer_note(env: Mapping[str, str]) -> CheckResult:
    """Report whether Slack can enqueue into this worker at all.

    `claude-jobs doctor` runs `check_jobs`, never `check_slack`, so without this
    line a worker whose SLACK_JOB_COMMAND is unset reports "all checks passed"
    while nothing in Slack can ever reach it. A malformed value reports its
    problem here too, because the doctor view renders the `slack` and `jobs`
    groups on one screen (`tui/screens/doctor.py`) and a bare "producer on"
    would contradict `check_slack`'s `invalid` row of the same name.

    Explicitly disabled is `warn`, not a failure: an `enqueue`-only install is
    legitimate — cron, a git hook, another tool shelling out — so the worker
    must still start. But a worker no chat frontend can reach is a silent
    no-op, and the operator deserves to be told which of the two they have.
    """
    raw = env.get("SLACK_JOB_COMMAND")
    command = effective_job_command(env)
    if command is None:
        return CheckResult(
            name="SLACK_JOB_COMMAND",
            status="warn",
            detail="disabled — only `claude-jobs enqueue` can reach this worker",
            fix_hint="Unset SLACK_JOB_COMMAND to restore the default trigger "
            f"`{DEFAULT_JOB_COMMAND}`",
        )
    if raw is None:
        return CheckResult(
            name="SLACK_JOB_COMMAND",
            status="ok",
            detail=f"Slack producer on ({command}, default)",
        )
    problem = _job_command_error(command)
    if problem is None:
        return CheckResult(
            name="SLACK_JOB_COMMAND",
            status="ok",
            detail=f"Slack producer on ({command})",
        )
    # Report the reason and mirror the severity check_slack assigns it, so the
    # two rows of this name on the doctor screen cannot disagree.
    status, reason = problem
    return CheckResult(
        name="SLACK_JOB_COMMAND",
        status=status,
        detail=f"Slack producer misconfigured: {command} {reason}",
        fix_hint="Unset it to drop the background-job trigger, or pick a "
        "punctuation-led value like `$job`",
    )


# ---------------------------------------------------------------------------
# Backend (CLI selection) env checks
# ---------------------------------------------------------------------------

_VALID_BACKENDS = ("claude", "codex", "stub")
# One list for both backends. They reach pty by different routes -- claude wraps
# itself in claude-pty, while codex's own backend hosts the interactive binary
# (see `docs/agent/panes.md`) -- but an operator picks from the same three names
# either way. A second list only drifted from this one.
_VALID_MODES = ("native", "ollama", "pty")


def check_backend(env: Mapping[str, str]) -> list[CheckResult]:
    backend = env.get("AGENT_BACKEND", "claude").lower()
    results: list[CheckResult] = []

    if backend not in _VALID_BACKENDS:
        results.append(
            CheckResult(
                name="AGENT_BACKEND",
                status="invalid",
                detail=f"{backend!r} (supported: {', '.join(_VALID_BACKENDS)})",
                fix_hint=f"Set AGENT_BACKEND to one of: {', '.join(_VALID_BACKENDS)}",
            )
        )
        return results

    results.append(
        CheckResult(name="AGENT_BACKEND", status="ok", detail=f"= {backend}")
    )

    mode_var = f"{backend.upper()}_MODE"
    mode = env.get(mode_var, "native").lower()
    valid_modes = ("native",) if backend == "stub" else _VALID_MODES
    if mode not in valid_modes:
        results.append(
            CheckResult(
                name=mode_var,
                status="invalid",
                detail=f"{mode!r} (supported: {', '.join(valid_modes)})",
                fix_hint=f"Set {mode_var}={' or '.join(valid_modes)}",
            )
        )
        return results
    results.append(CheckResult(name=mode_var, status="ok", detail=f"= {mode}"))

    if mode == "ollama":
        model = env.get("OLLAMA_MODEL", "").strip()
        if not model:
            results.append(
                CheckResult(
                    name="OLLAMA_MODEL",
                    status="missing",
                    detail=f"required when {mode_var}=ollama",
                    fix_hint=fix_hint("OLLAMA_MODEL"),
                )
            )
        else:
            results.append(
                CheckResult(name="OLLAMA_MODEL", status="ok", detail=f"= {model}")
            )

    auto_compact = _check_auto_compact(env, backend, mode)
    if auto_compact is not None:
        results.append(auto_compact)

    interim = _check_interim_progress(env, backend, mode)
    if interim is not None:
        results.append(interim)

    return results


def check_backend_runtime_access(env: Mapping[str, str]) -> list[CheckResult]:
    """Probe host access the selected backend needs before it is spawned.

    Permission bits are not sufficient when the supervisor itself is running in
    a sandbox. A real create/write/unlink cycle verifies that the replacement
    daemon will be able to initialize its own state before a restart stops the
    healthy process.

    Both backends are probed. Running this for codex alone left the outage it
    exists to prevent fully reachable on `claude`, which is the default and
    writes its own state under the operator's home just the same.
    """
    if env.get("AGENT_BACKEND", "claude").lower() == "codex":
        label, home = "Codex", envfile.codex_home(env)
    else:
        label, home = "Claude", envfile.claude_config_dir(env)

    # Probe the nearest directory that already exists instead of creating the
    # home. Creating it would let a mistyped CLAUDE_CONFIG_DIR or CODEX_HOME
    # pass by bringing the wrong directory into being, and it would report `ok`
    # for a home the backend has no state in. A first run whose home does not
    # exist yet is still answered: what it needs to know is whether the parent
    # will accept the directory the backend is about to create.
    target = home
    while not target.is_dir() and target.parent != target:
        target = target.parent

    probe = target / f".cotf-write-probe-{os.getpid()}-{uuid4().hex}"
    fd: int | None = None
    try:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.write(fd, b"ok\n")
        os.close(fd)
        fd = None
        probe.unlink()
    except OSError as exc:
        if fd is not None:
            with suppress(OSError):
                os.close(fd)
        with suppress(OSError):
            probe.unlink()
        return [
            CheckResult(
                name=f"{label} state write access",
                status="invalid",
                detail=f"cannot write {target}: {exc}",
                fix_hint=(
                    "Run the start or restart command from a terminal outside "
                    "a sandboxed agent session. Changing mode bits may not help "
                    "when the parent process is sandboxed."
                ),
            )
        ]

    return [
        CheckResult(
            name=f"{label} state write access",
            status="ok",
            detail=f"write probe passed at {target}",
        )
    ]


# Backend/mode pairs that can both compact and supply the prompt-size reading
# the auto-compact gate thresholds on. The gap is claude's ollama mode, which
# withholds the window on purpose (see `ClaudeBackend.run`) because the claude
# CLI reports one for whichever model it thinks is answering rather than the one
# ollama routed to — so the gate there has nothing trustworthy to compare
# against however the threshold is set. Every codex mode reports both in its
# rollout, and pty is no exception: compaction runs on the plain `exec` arm
# whether or not the turn has a pane.
_AUTO_COMPACT_CAPABLE: frozenset[tuple[str, str]] = frozenset(
    {
        ("claude", "native"),
        ("claude", "pty"),
        ("codex", "native"),
        ("codex", "ollama"),
        ("codex", "pty"),
    }
)


def _check_auto_compact(
    env: Mapping[str, str], backend: str, mode: str
) -> CheckResult | None:
    """Report a threshold that is set but can never fire. None when unset.

    Advisory: a setting that does nothing is not a reason to refuse to start,
    but it is a reason to say so — silence here reads as a working setting, and
    the whole point of the knob is to spend money in the background.
    """
    raw = env.get("COTF_AUTO_COMPACT_PCT", "").strip()
    if not raw:
        return None
    if (backend, mode) in _AUTO_COMPACT_CAPABLE:
        return CheckResult(
            name="COTF_AUTO_COMPACT_PCT", status="ok", detail=f"= {raw}%"
        )
    return CheckResult(
        name="COTF_AUTO_COMPACT_PCT",
        status="warn",
        detail=(
            f"set to {raw}% but inert under {backend}/{mode} — the claude CLI "
            "reports a context window for the wrong model under ollama, so the "
            "reading is withheld"
        ),
        fix_hint=(
            "Use CLAUDE_MODE=native or pty for automatic compaction; manual "
            "compaction still works in every mode"
        ),
    )


# Backend/mode pairs whose output we read as the turn produces it. Not the same
# set as _AUTO_COMPACT_CAPABLE and not derivable from it: claude's ollama mode
# streams exactly as native does (the launcher only prepends an argv prefix),
# while claude's pty returns a single envelope from claude-pty. codex reads the
# rollout as it is written and feeds the same sink from either arm, so both its
# hosted and unhosted turns narrate. Auto-compact's gap is ollama, for an
# unrelated reason -- the window figure describes the wrong model there.
_INTERIM_CAPABLE: frozenset[tuple[str, str]] = frozenset(
    {
        ("claude", "native"),
        ("claude", "ollama"),
        ("codex", "native"),
        ("codex", "ollama"),
        ("codex", "pty"),
    }
)


def _check_interim_progress(
    env: Mapping[str, str], backend: str, mode: str
) -> CheckResult | None:
    """Report interim progress switched on where it can never fire. None when off.

    Advisory, like the auto-compact threshold: a setting that does nothing is not
    a reason to refuse to start, but silence reads as a working setting.

    On/off is decided by `interim.interim_progress_reads_as_on` rather than by a
    second copy of the truthy set here: the runtime reads the same setting, and a
    doctor that disagreed with it would report "off" for a value the daemon acts
    on. The predicate takes the raw string, so this stays a pure function over
    the mapping it was handed.
    """
    if not interim_progress_reads_as_on(env.get("COTF_INTERIM_PROGRESS", "")):
        return None
    if (backend, mode) in _INTERIM_CAPABLE:
        return CheckResult(name="COTF_INTERIM_PROGRESS", status="ok", detail="= on")
    return CheckResult(
        name="COTF_INTERIM_PROGRESS",
        status="warn",
        detail=(
            f"on but inert under {backend}/{mode} — that mode hands back one "
            "envelope at the end of the turn, so there is no stream to follow"
        ),
        fix_hint="Use agent.claude.mode native or ollama to see progress while a turn runs",
    )


# ---------------------------------------------------------------------------
# Binary checks (optional shutil.which probes)
# ---------------------------------------------------------------------------


def _which(binary: str, install_hint: str) -> CheckResult:
    if shutil.which(binary):
        return CheckResult(name=binary, status="ok", detail="installed")
    return CheckResult(
        name=binary,
        status="missing",
        detail="not on PATH",
        fix_hint=install_hint,
    )


def check_binaries(env: Mapping[str, str]) -> list[CheckResult]:
    backend = env.get("AGENT_BACKEND", "claude").lower()
    results: list[CheckResult] = []

    if backend == "claude":
        results.append(
            _which("claude", "Install: https://docs.anthropic.com/en/docs/claude-code")
        )
    elif backend == "codex":
        results.append(_which("codex", "Install: https://github.com/openai/codex"))

    mode = env.get(f"{backend.upper()}_MODE", "native").lower()
    if mode == "ollama":
        results.append(_which("ollama", "Install: https://ollama.com"))
    if mode == "pty" and backend == "claude":
        results.extend(check_pty_setup(env))

    return results


def check_pty_setup(env: Mapping[str, str] | None = None) -> list[CheckResult]:
    """Validate claude-pty install + hook wiring for CLAUDE_MODE=pty.

    Three sub-checks: the pty binary resolves, jq is on PATH (pty shells out
    to it), and ~/.claude/settings.json has pty's Stop hook + statusline shim
    wired in (without them, pty hangs forever waiting on an envelope file).
    """
    from claude_on_the_fly.backends.claude import (
        PTY_INSTALL_HINT,
        PTY_PROJECT_SLUG,
        resolve_pty_binary,
    )

    results: list[CheckResult] = []

    pty_path = resolve_pty_binary()
    if pty_path:
        results.append(CheckResult(name="claude-pty", status="ok", detail=pty_path))
    else:
        results.append(
            CheckResult(
                name="claude-pty",
                status="missing",
                detail=f"not on PATH or ~/.local/share/{PTY_PROJECT_SLUG}/bin",
                fix_hint=PTY_INSTALL_HINT,
            )
        )

    results.append(_which("jq", "Install: brew install jq (pty shells out to jq)"))

    results.append(check_pty_hooks(env))
    results.append(check_pty_hook_paths(env))
    results.append(check_pty_tmux_for_approvals())
    return results


def check_pty_tmux_for_approvals() -> CheckResult:
    """Approvals under pty require claude-pty's tmux backend, not its script one.

    pty is gated by reading claude's own permission dialog off the terminal and
    typing the answer back, which needs a tmux pane the daemon can address.
    claude-pty picks tmux only when tmux is on PATH and CLAUDE_PTY_NO_TMUX is not
    "1"; otherwise it falls back to `script`, where there is no pane to read.

    A missing pane does not fail loudly on its own. The dialog simply goes
    unanswered and the turn stalls until its timeout, which looks like the agent
    hanging rather than like a misconfiguration -- so it is worth catching at
    startup, where the fix is one line.

    Reports ok when approvals are off, since the script backend is perfectly fine
    then.
    """
    from claude_on_the_fly import permissions

    if not permissions.configured().enabled:
        return CheckResult(
            name="pty tmux backend", status="ok", detail="not needed (approvals off)"
        )
    if os.environ.get(PTY_NO_TMUX_ENV, "0") == "1":
        return CheckResult(
            name="pty tmux backend",
            status="missing",
            detail=f"{PTY_NO_TMUX_ENV}=1 forces the script backend, which has no "
            "pane to read a permission dialog from",
            fix_hint=f'unset {PTY_NO_TMUX_ENV}, or set permissions.mode to "off"',
        )
    if shutil.which("tmux") is None:
        return CheckResult(
            name="pty tmux backend",
            status="missing",
            detail="tmux is not on PATH, so claude-pty falls back to its script "
            "backend and no permission dialog can be answered",
            fix_hint="brew install tmux",
        )
    return CheckResult(name="pty tmux backend", status="ok", detail="tmux available")


# Environment variables the two shims are built around: the statusline shim
# writes the sidecar, the Stop hook writes the envelope whose appearance is
# pty's "turn done" signal. A script that names one is that shim; a script that
# does not cannot satisfy the contract whatever it is called or wherever it
# lives.
# Set to "1" this forces claude-pty onto its script backend, which approvals
# cannot use: there is no addressable pane to read a dialog from.
PTY_NO_TMUX_ENV = "CLAUDE_PTY_NO_TMUX"

PTY_SIDECAR_MARKER = "CLAUDE_PTY_SIDECAR"
PTY_ENVELOPE_MARKER = "CLAUDE_PTY_ENVELOPE"
# The PostCompact writer must gate on the compaction's trigger; see
# `_has_pty_postcompact_hook` for why that, and not the envelope marker, is what
# separates it from the Stop shim.
PTY_TRIGGER_MARKER = ".trigger"
# Bytes read from a wired script when identifying it. The markers sit in the
# first few lines of both shims; this only has to be generous, not exact.
PTY_SHIM_PROBE_BYTES = 64 * 1024


def _is_pty_shim(command: str, marker: str) -> bool:
    """Whether `command` refers to a script implementing pty's side of `marker`.

    Read the script and look for the environment variable it must act on,
    rather than matching the install path. The path told us which *install*
    wired the hook, not whether a working one is wired — so a shim installed
    anywhere else (a sibling tool vendoring the same project, a user's own
    prefix) read as "missing" and took down every daemon that runs under
    CLAUDE_MODE=pty, over a functioning setup.

    Falls back to the install-path match when the script cannot be read, so an
    unreadable-but-correctly-named shim is no worse off than before.
    """
    from claude_on_the_fly.backends.claude import PTY_PROJECT_SLUG

    command = command.strip()
    if not command:
        return False
    # The wired value can carry arguments; the script is the first field.
    script = command.split()[0]
    try:
        with open(script, encoding="utf-8", errors="replace") as handle:
            return marker in handle.read(PTY_SHIM_PROBE_BYTES)
    except OSError:
        return PTY_PROJECT_SLUG in command


def check_pty_hooks(env: Mapping[str, str] | None = None) -> CheckResult:
    """Verify ~/.claude/settings.json wires pty's Stop hook + statusline shim.

    The two hooks are what make pty work — without them claude-pty hangs
    forever. install.sh writes them; this check catches a stale config.

    Identified by what the wired scripts do, not where they were installed —
    see `_is_pty_shim`. Several tools vendor the same shims into their own
    prefixes and rewrite `statusLine.command` to their copy, so a path match
    fails whenever the last writer was not the install this repo expects.
    """
    from claude_on_the_fly.backends.claude import (
        PTY_INSTALL_HINT,
    )

    settings_path = envfile.claude_config_dir(env) / "settings.json"
    if not settings_path.is_file():
        return CheckResult(
            name="claude-pty hooks",
            status="missing",
            detail=f"no settings.json at {settings_path}",
            fix_hint=PTY_INSTALL_HINT,
        )

    import json as _json

    try:
        config = _json.loads(settings_path.read_text())
    except (_json.JSONDecodeError, OSError) as exc:
        return CheckResult(
            name="claude-pty hooks",
            status="invalid",
            detail=f"cannot parse {settings_path}: {exc}",
            fix_hint="Fix the JSON or restore from the backup install.sh left",
        )

    statusline_cmd = ""
    statusline_node = config.get("statusLine")
    if isinstance(statusline_node, dict):
        statusline_cmd = str(statusline_node.get("command", ""))
    has_statusline = _is_pty_shim(statusline_cmd, PTY_SIDECAR_MARKER)

    has_stop_hook = False
    for entry in config.get("hooks", {}).get("Stop", []) or []:
        for hook in entry.get("hooks", []) or []:
            if _is_pty_shim(str(hook.get("command", "")), PTY_ENVELOPE_MARKER):
                has_stop_hook = True
                break
        if has_stop_hook:
            break

    missing = []
    if not has_statusline:
        missing.append("statusLine shim")
    if not has_stop_hook:
        missing.append("Stop hook")
    if missing:
        return CheckResult(
            name="claude-pty hooks",
            status="missing",
            detail=f"settings.json missing: {', '.join(missing)}",
            fix_hint=PTY_INSTALL_HINT,
        )

    # The PostCompact hook is what lets a compaction finish under pty, and only
    # that. Ordinary turns are unaffected, so this warns rather than blocks: an
    # install predating the hook should keep running and just not compact.
    # Checked by what the script does, like the others — but the envelope marker
    # alone would also match the Stop shim, and the Stop shim in this slot is
    # worse than nothing (it writes an envelope for the mid-turn `trigger:
    # "auto"` compactions too, ending the turn early and returning the summary
    # in place of the answer). Requiring the trigger gate as well tells the two
    # apart, since stop_envelope.sh never reads `.trigger`.
    if not _has_pty_postcompact_hook(config):
        return CheckResult(
            name="claude-pty hooks",
            status="warn",
            detail=(
                "Stop hook + statusline shim wired, but no PostCompact hook — "
                "$compact and auto-compaction would hang under CLAUDE_MODE=pty"
            ),
            fix_hint=f"Update claude-pty: {PTY_INSTALL_HINT}",
        )

    return CheckResult(
        name="claude-pty hooks",
        status="ok",
        detail="Stop + PostCompact hooks + statusline shim wired",
    )


def check_pty_hook_paths(env: Mapping[str, str] | None = None) -> CheckResult:
    """Report wired pty hooks whose script is gone.

    install.sh only ever dedups its *own* path — deliberately, since several
    tools vendor these shims and an entry this install did not write is not its
    to delete. The cost is that a tool removed from disk leaves its hook wired
    forever, and claude then tries to run a missing script on every turn.
    Reported rather than repaired, for the same reason install.sh leaves it: the
    entry belongs to whoever wrote it.
    """
    settings_path = envfile.claude_config_dir(env) / "settings.json"
    import json as _json

    try:
        config = _json.loads(settings_path.read_text())
    except (_json.JSONDecodeError, OSError):
        # check_pty_hooks already reports an unreadable/absent settings.json;
        # a second row saying so would be noise.
        return CheckResult(name="claude-pty hook paths", status="ok", detail="—")

    wired: list[str] = []
    for slot in ("Stop", "PostCompact"):
        for entry in config.get("hooks", {}).get(slot, []) or []:
            for hook in entry.get("hooks", []) or []:
                command = str(hook.get("command", "")).strip()
                if command:
                    wired.append(command)

    orphans = [c for c in wired if not Path(c.split()[0]).is_file()]
    duplicates = {c for c in wired if wired.count(c) > 1}
    problems = []
    if orphans:
        problems.append(f"{len(orphans)} orphaned ({', '.join(orphans)})")
    if duplicates:
        problems.append(
            f"{len(duplicates)} duplicated ({', '.join(sorted(duplicates))})"
        )
    if not problems:
        return CheckResult(
            name="claude-pty hook paths",
            status="ok",
            detail=f"{len(wired)} wired, all present",
        )
    return CheckResult(
        name="claude-pty hook paths",
        status="warn",
        detail="; ".join(problems),
        fix_hint=(
            "Remove the dead entries from settings.json, or run that tool's "
            "uninstall.sh — re-running install.sh only tidies its own path"
        ),
    )


def pty_postcompact_hook_wired(env: Mapping[str, str] | None = None) -> bool:
    """Whether this machine's settings.json can finish a pty compaction.

    Called on the compaction path itself, not only by the doctor: without the
    hook a pty compaction never returns an envelope, and the frontends pass no
    timeout, so the turn would wait forever and block every message queued
    behind it. Cheaper to read one JSON file than to hang a thread.

    Fails closed on an unreadable config — refusing with a message beats an
    unbounded wait.
    """
    settings_path = envfile.claude_config_dir(env) / "settings.json"
    import json as _json

    try:
        config = _json.loads(settings_path.read_text())
    except (_json.JSONDecodeError, OSError):
        return False
    return _has_pty_postcompact_hook(config)


def _has_pty_postcompact_hook(config: dict) -> bool:
    """Whether settings.json wires a working pty PostCompact envelope writer."""
    for entry in config.get("hooks", {}).get("PostCompact", []) or []:
        for hook in entry.get("hooks", []) or []:
            command = str(hook.get("command", ""))
            if _is_pty_shim(command, PTY_ENVELOPE_MARKER) and _is_pty_shim(
                command, PTY_TRIGGER_MARKER
            ):
                return True
    return False


# ---------------------------------------------------------------------------
# Security posture
# ---------------------------------------------------------------------------

# The spellings that mean "off" once a YAML boolean has been flattened into the
# env mapping doctor reads (`off: false` arrives as "0"). The runtime readers
# accept the boolean forms for the same reason; see `sandbox.egress_mode`.
_POSTURE_OFF = frozenset({"", "0", "false", "no", "off"})
_POSTURE_TRUTHY = frozenset({"1", "true", "yes", "on"})


def _posture_value(env: Mapping[str, str], name: str, default: str) -> str:
    return env.get(name, default).strip().lower()


def _posture_document() -> tuple[dict, dict, str | None]:
    """(operator sections, bundled sections, error) for posture rows that
    have no env spelling (egress allowlist, per-route modes, claude_mode).

    Guarded: doctor must render a broken config as a red row, never crash
    on the very file it exists to diagnose (J11).
    """
    from claude_on_the_fly import settings

    operator_doc: dict = {}
    bundled_doc: dict = {}
    error: str | None = None
    for name in ("sandbox", "egress", "permissions", "slack", "security"):
        try:
            operator_doc[name] = settings.operator(name)
        except Exception as exc:  # doctor renders, never crashes (J11)
            error = f"{type(exc).__name__}: {exc}"
            operator_doc[name] = {}
        try:
            bundled_doc[name] = settings.bundled(name)
        except Exception as exc:
            error = error or f"{type(exc).__name__}: {exc}"
            bundled_doc[name] = {}
    return operator_doc, bundled_doc, error


def _mode_rank(mode: str) -> int:
    return {"off": 0, "env": 1, "jail": 2}.get(mode, -1)


def _route_modes(document: dict) -> list[tuple[str, str]]:
    """Every per-route sandbox mode override, as (where, mode) (J2).

    The global `sandbox.mode` row alone hid the weakest route: a jailed
    deployment with one channel or cron job routed `off` is off for that
    route, and doctor must say so by name.
    """
    routes: list[tuple[str, str]] = []
    sandbox = document.get("sandbox") or {}
    if not isinstance(sandbox, dict):
        return routes
    for block_name, tables in (
        ("chat", ("slack", "telegram")),
        ("scheduler", ("jobs",)),
    ):
        block = sandbox.get(block_name)
        if not isinstance(block, dict):
            continue
        if block.get("mode") is not None:
            raw = block["mode"]
            routes.append(
                (
                    f"sandbox.{block_name}.mode",
                    "off" if raw is False else str(raw).lower(),
                )
            )
        for table in tables:
            entries = block.get(table)
            if not isinstance(entries, dict):
                continue
            for ident, value in entries.items():
                mode = value.get("mode") if isinstance(value, dict) else value
                if mode is not None:
                    routes.append(
                        (
                            f"sandbox.{block_name}.{table}.{ident}",
                            "off" if mode is False else str(mode).lower(),
                        )
                    )
    return routes


def check_posture(
    env: Mapping[str, str], permissions_mode: str | None = None
) -> list[CheckResult]:
    """The deployment's security posture, as one doctor group.

    Every other group answers "will it start"; this one answers "how exposed
    is it while it runs". The defaults are the exposed ones -- sandbox off,
    approvals off, session stores shared -- and each is a deliberate, working
    configuration, so nothing here blocks a daemon: `check_all` is the doctor
    view's alone, and preflight never calls this. The statuses are the
    doctor's colours: `invalid` renders red for a boundary that is simply
    absent, `warn` yellow for one that is partial, `ok` green for the
    contained setting. An operator who chose the red row on purpose still
    gets told, in one place, that they chose it -- the failure this exists to
    prevent is running unsandboxed by default and never seeing it stated.

    `permissions_mode` is a parameter because `permissions.mode` has no env
    spelling in `settings.FIELDS`, so it never reaches the mapping the other
    checkers consume; None reads it the way `permissions.configured` does.
    Approvers are read from `slack.approvers` / SLACK_APPROVERS when set
    (the explicit list runtime re-checks clicks against), falling back to
    the named allowed senders; a `*` trigger allowlist with no approvers
    means nobody can approve, and doctor says so.
    """
    from claude_on_the_fly import settings

    results: list[CheckResult] = []

    sandbox_mode = _posture_value(env, "COTF_SANDBOX", "off")
    if sandbox_mode in _POSTURE_OFF:
        sandbox_mode = "off"
    if sandbox_mode == "jail":
        results.append(
            CheckResult(
                name="sandbox.mode",
                status="ok",
                detail="jail — curated env, filesystem and egress boundaries",
            )
        )
    elif sandbox_mode == "env":
        results.append(
            CheckResult(
                name="sandbox.mode",
                status="warn",
                detail=(
                    "env — secrets are withheld from the agent's environment, "
                    "but there is no filesystem or network boundary"
                ),
                fix_hint=f"set `sandbox.mode: jail` — {fix_hint('COTF_SANDBOX')}",
            )
        )
    elif sandbox_mode == "off":
        results.append(
            CheckResult(
                name="sandbox.mode",
                status="invalid",
                detail=(
                    "off — the agent inherits the daemon's full environment "
                    "(API keys, platform tokens) and the host filesystem"
                ),
                fix_hint=(
                    "set `sandbox.mode: jail` (or `env` as a first step) — "
                    f"{fix_hint('COTF_SANDBOX')}"
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="sandbox.mode",
                status="invalid",
                detail=f"{sandbox_mode!r} is not off, env or jail; the daemon refuses to start",
                fix_hint=f"fix the value — {fix_hint('COTF_SANDBOX')}",
            )
        )
    jailed = sandbox_mode == "jail"

    # Root-in-jail and the broker-only-loopback posture, judged by the
    # sandbox module that owns the facts (doctor only renders). The env
    # mapping's mode/value are passed in: doctor may be modelling a
    # daemon child's env, not this process's live settings. An absent
    # broker-only key reads as on -- the bundled template ships it true
    # and merges under the operator file -- so only an explicit false
    # (or a typo, which the runtime also reads strict/on) is judged.
    from claude_on_the_fly import sandbox as _sandbox

    root_error = _sandbox.root_jail_error(sandbox_mode)
    if root_error is not None:
        results.append(
            CheckResult(
                name="sandbox.root_jail",
                status="invalid",
                detail=root_error,
                fix_hint="run the daemon as the operator's own user, not root",
            )
        )
    broker_only_raw = _posture_value(env, "COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "")
    broker_only = broker_only_raw not in ("0", "false", "no", "off")
    for warning in _sandbox.doctor_warnings(sandbox_mode, broker_only=broker_only):
        results.append(
            CheckResult(
                name="sandbox.broker_only_loopback",
                status="warn",
                detail=warning,
                fix_hint=(
                    "set `sandbox.broker_only_loopback: true` — "
                    f"{fix_hint('COTF_SANDBOX_BROKER_ONLY_LOOPBACK')}"
                ),
            )
        )

    if permissions_mode is None:
        raw_mode = settings.startup_value("permissions.mode", "off")
        permissions_mode = "off" if raw_mode is False else str(raw_mode)
    permissions_mode = permissions_mode.strip().lower()
    if permissions_mode in _POSTURE_OFF:
        permissions_mode = "off"
    if permissions_mode == "ask":
        results.append(
            CheckResult(
                name="permissions.mode",
                status="ok",
                detail="ask — gated tool calls wait for an operator decision",
            )
        )
    elif permissions_mode == "off":
        results.append(
            CheckResult(
                name="permissions.mode",
                status="invalid",
                detail="off — no tool call is gated; the agent acts unasked",
                fix_hint=(
                    "set `permissions.mode: ask` in "
                    f"{settings.operator_settings()} (restart to apply)"
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="permissions.mode",
                status="invalid",
                detail=f"{permissions_mode!r} is not off or ask; approvals fall back to off",
                fix_hint=(
                    "set `permissions.mode: ask` in "
                    f"{settings.operator_settings()} (restart to apply)"
                ),
            )
        )

    egress = _posture_value(env, "COTF_SANDBOX_EGRESS", "gated")
    if egress in _POSTURE_OFF:
        egress = "off"
    elif egress in _POSTURE_TRUTHY:
        egress = "gated"
    if not jailed:
        results.append(
            CheckResult(
                name="sandbox.egress",
                status="warn",
                detail=(
                    f"{egress}, but inert without sandbox.mode: jail — "
                    "outbound traffic is not proxied at all"
                ),
                fix_hint=f"set `sandbox.mode: jail` — {fix_hint('COTF_SANDBOX')}",
            )
        )
    elif egress == "gated":
        results.append(
            CheckResult(
                name="sandbox.egress",
                status="ok",
                detail="gated — unknown hosts pause for approval",
            )
        )
    elif egress == "open":
        results.append(
            CheckResult(
                name="sandbox.egress",
                status="warn",
                detail=(
                    "open — any public host is tunnelled without asking; "
                    "private and metadata addresses are still refused"
                ),
                fix_hint=(
                    f"set `sandbox.egress: gated` — {fix_hint('COTF_SANDBOX_EGRESS')}"
                ),
            )
        )
    elif egress == "off":
        results.append(
            CheckResult(
                name="sandbox.egress",
                status="ok",
                detail="off — no internet; only brokered services are reachable",
            )
        )
    else:
        results.append(
            CheckResult(
                name="sandbox.egress",
                status="invalid",
                detail=f"{egress!r} is not gated, open or off; the daemon refuses to start",
                fix_hint=f"fix the value — {fix_hint('COTF_SANDBOX_EGRESS')}",
            )
        )

    # Absent reads as ON (J18): the runtime's strict default scopes
    # sessions unless explicitly disabled, so doctor must not report the
    # shipped posture as off. A typo also reads strict/on at runtime.
    scoped_raw = _posture_value(env, "COTF_SANDBOX_SCOPE_SESSIONS", "")
    scoped = scoped_raw not in ("0", "false", "no", "off")
    if scoped_raw and scoped_raw not in _POSTURE_TRUTHY and scoped:
        results.append(
            CheckResult(
                name="sandbox.scope_sessions",
                status="invalid",
                detail=(
                    f"{scoped_raw!r} is not a boolean; the runtime takes "
                    "the strict reading (on)"
                ),
                fix_hint=f"set `sandbox.scope_sessions: true` — {fix_hint('COTF_SANDBOX_SCOPE_SESSIONS')}",
            )
        )
    elif scoped and jailed:
        results.append(
            CheckResult(
                name="sandbox.scope_sessions",
                status="ok",
                detail="on — each thread reads only its own session store"
                + (" (the default; unset)" if not scoped_raw else ""),
            )
        )
    elif scoped:
        results.append(
            CheckResult(
                name="sandbox.scope_sessions",
                status="warn",
                detail="on, but inert without sandbox.mode: jail"
                + (" (the default; unset)" if not scoped_raw else ""),
                fix_hint=f"set `sandbox.mode: jail` — {fix_hint('COTF_SANDBOX')}",
            )
        )
    else:
        results.append(
            CheckResult(
                name="sandbox.scope_sessions",
                status="warn",
                detail=(
                    "off — every thread shares one session store, so a jailed "
                    "turn can read other conversations' transcripts"
                ),
                fix_hint=(
                    "set `sandbox.scope_sessions: true` — "
                    f"{fix_hint('COTF_SANDBOX_SCOPE_SESSIONS')}"
                ),
            )
        )

    slack_allowed = resolve_slack_ids(env, "SLACK_ALLOWED_SENDER_IDS")
    # The explicit approver list (`slack.approvers` / SLACK_APPROVERS),
    # distinct from who may trigger the agent. Present-but-empty is a
    # deliberate "nobody approves" on Slack; a `*` entry is malformed and
    # also approves nobody at runtime.
    slack_approvers_set = "SLACK_APPROVERS" in env
    slack_approvers = resolve_slack_ids(env, "SLACK_APPROVERS")
    telegram_approver = env.get("TELEGRAM_ALLOWED_USER_ID", "").strip()
    slack_can_approve = bool(slack_approvers) and "*" not in slack_approvers
    if slack_can_approve or telegram_approver:
        who = []
        if slack_can_approve:
            who.append(f"{len(slack_approvers)} named Slack approver(s)")
        elif slack_allowed and "*" not in slack_allowed and not slack_approvers_set:
            who.append(f"{len(slack_allowed)} Slack sender(s)")
        if telegram_approver:
            who.append("1 Telegram user")
        results.append(
            CheckResult(
                name="approvers",
                status="ok",
                detail=f"approval clicks are re-checked against {' and '.join(who)}",
            )
        )
    elif slack_approvers_set:
        # Explicit list present but empty or malformed (`*`): nobody on
        # Slack can approve, whatever the trigger allowlist says.
        results.append(
            CheckResult(
                name="approvers",
                status="warn",
                detail=(
                    "slack.approvers / SLACK_APPROVERS is set but names nobody "
                    "valid, so no Slack approval can ever be answered"
                ),
                fix_hint=(
                    "list the operator ids in `slack.approvers` — "
                    f"{fix_hint('SLACK_APPROVERS')}"
                ),
            )
        )
    elif "*" in slack_allowed:
        # `*` may trigger but names nobody who may approve: runtime denies
        # every approval until approvers are written out. That is safe but
        # surprising, hence warn rather than the old red "anyone can
        # approve" -- that is no longer what `*` means.
        results.append(
            CheckResult(
                name="approvers",
                status="warn",
                detail=(
                    "slack.allowed_senders is `*` and slack.approvers is not "
                    "set, so nobody can approve gated tool calls or egress "
                    "until approvers are named"
                ),
                fix_hint=(
                    "list the operator ids in `slack.approvers` — "
                    f"{fix_hint('SLACK_APPROVERS')}"
                ),
            )
        )
    elif slack_allowed:
        results.append(
            CheckResult(
                name="approvers",
                status="ok",
                detail=(
                    "approval clicks are re-checked against "
                    f"{len(slack_allowed)} Slack sender(s)"
                ),
            )
        )
    elif permissions_mode == "ask":
        results.append(
            CheckResult(
                name="approvers",
                status="invalid",
                detail=(
                    "permissions.mode is ask but no approver is "
                    "configured, so no approval can ever be answered"
                ),
                fix_hint=(
                    f"{fix_hint('SLACK_APPROVERS')}, or "
                    f"{fix_hint('TELEGRAM_ALLOWED_USER_ID')}"
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="approvers",
                status="warn",
                detail="no approver configured on either frontend",
                fix_hint=(
                    f"{fix_hint('SLACK_APPROVERS')}, or "
                    f"{fix_hint('TELEGRAM_ALLOWED_USER_ID')}"
                ),
            )
        )

    # Standing first-contact bot decisions. An "allow" is a
    # workspace-wide, mention-only grant that by default never expires
    # and lives in a state file, not config.yaml -- exactly the kind of
    # standing grant doctor exists to surface, or it accumulates
    # invisibly one card click at a time.
    try:
        from claude_on_the_fly import slack_bot_approvals as _bot_approvals

        _approvals_path = (
            settings.operator_settings().parent / "state" / _bot_approvals.STATE_NAME
        )
        _entries = _bot_approvals.BotApprovals(_approvals_path).entries()
        _expiry_days = _bot_approvals.approval_expiry_days()
        _standing = sorted(
            bot_id
            for bot_id, entry in _entries.items()
            if entry.get("decision") == _bot_approvals.ALLOW
            and not entry.get("expired")
        )
        _ignored = sorted(
            bot_id
            for bot_id, entry in _entries.items()
            if entry.get("decision") == _bot_approvals.IGNORE
        )
        if _expiry_days is None:
            results.append(
                CheckResult(
                    name="slack.bot_approvals",
                    status="invalid",
                    detail=(
                        "slack.bot_approval_expiry_days is invalid; bot "
                        "allows are not honoured until it parses"
                    ),
                    fix_hint=(
                        "set `slack.bot_approval_expiry_days` to a whole "
                        "number of days (0 is never)"
                    ),
                )
            )
        elif _standing:
            _shown = []
            for bot_id in _standing[:10]:
                entry = _entries[bot_id]
                _shown.append(
                    f"{bot_id} (by {entry.get('by') or '?'}, "
                    f"at {entry.get('at') or '?'})"
                )
            if len(_standing) > 10:
                _shown.append(f"+{len(_standing) - 10} more")
            _lifetime = (
                f"expire after {_expiry_days} day(s)"
                if _expiry_days
                else "never expire"
            )
            results.append(
                CheckResult(
                    name="slack.bot_approvals",
                    status="warn",
                    detail=(
                        f"{len(_standing)} bot(s) allowed from first-contact "
                        f"cards, workspace-wide when they tag the agent, "
                        f"and they {_lifetime}: {', '.join(_shown)}"
                        + (f"; {len(_ignored)} ignored" if _ignored else "")
                    ),
                    fix_hint=(
                        f"revoke in {_approvals_path} or via "
                        "slack.blocked_senders; bound them with "
                        "slack.bot_approval_expiry_days"
                    ),
                )
            )
        else:
            results.append(
                CheckResult(
                    name="slack.bot_approvals",
                    status="ok",
                    detail=(
                        "no standing first-contact bot allows"
                        + (f" ({len(_ignored)} ignored)" if _ignored else "")
                    ),
                )
            )
    except Exception as exc:  # doctor renders, never crashes (J11)
        results.append(
            CheckResult(
                name="slack.bot_approvals",
                status="warn",
                detail=f"could not read standing bot approvals: {exc}",
            )
        )

    # Broker route sub-scope posture. Enforce is the shipped posture:
    # unset reads as enforce (every default route enforces; `warn` is
    # an explicit migration opt-in that logs scope misses and lets them
    # through with the injected credential). Doctor must say which one
    # is in force, not leave it to a log line.
    scope_mode = _posture_value(env, "COTF_BROKER_ROUTE_SCOPE", "")
    if scope_mode in ("enforce", ""):
        results.append(
            CheckResult(
                name="broker.scope_enforce",
                status="ok",
                detail=(
                    "enforce — broker route method/path scope misses are "
                    "denied or asked"
                    + (" (the default; unset)" if scope_mode == "" else "")
                ),
            )
        )
    elif scope_mode == "warn":
        results.append(
            CheckResult(
                name="broker.scope_enforce",
                status="warn",
                detail=(
                    "warn — broker route scope misses are logged and let "
                    "through with the injected credential"
                ),
                fix_hint=(
                    "set `broker.scope_enforce: enforce` — "
                    f"{fix_hint('COTF_BROKER_ROUTE_SCOPE')}"
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="broker.scope_enforce",
                status="invalid",
                detail=f"{scope_mode!r} is not warn or enforce; the broker enforces",
                fix_hint=f"fix the value — {fix_hint('COTF_BROKER_ROUTE_SCOPE')}",
            )
        )
    # --- J2: the rest of the posture, one row per boundary -------------
    # Every setting that can remove or widen a boundary gets a row, judged
    # by the runtime's own defaults (absent strict/taint/policy/privsep/
    # require_signed/strict_namespaces are enforce/warn/observe/enforce/
    # on/on respectively), so a green doctor cannot hide a weak default.
    operator_doc, bundled_doc, document_error = _posture_document()
    if document_error is not None:
        results.append(
            CheckResult(
                name="config.document",
                status="invalid",
                detail=f"operator config could not be read: {document_error}",
                fix_hint=f"fix {settings.operator_settings()}",
            )
        )

    def _choice_row(name, env_name, default, verdicts, fix):
        raw = _posture_value(env, env_name, "")
        value = raw or default
        status, detail = verdicts.get(
            value,
            ("invalid", f"{value!r} is not one of {sorted(verdicts)}"),
        )
        results.append(
            CheckResult(
                name=name,
                status=status,
                detail=detail + (" (the default; unset)" if not raw else ""),
                fix_hint=fix if status != "ok" else None,
            )
        )
        return value

    _choice_row(
        "security.strict_config",
        "COTF_STRICT_CONFIG",
        "enforce",
        {
            "enforce": ("ok", "enforce — broken security config refuses to load"),
            "warn": (
                "warn",
                "warn — broken security config degrades to bundled defaults",
            ),
        },
        f"set `security.strict_config: enforce` — {fix_hint('COTF_STRICT_CONFIG')}",
    )
    _choice_row(
        "security.taint",
        "COTF_TAINT",
        "warn",
        {
            "enforce": ("ok", "enforce — tainted content cannot execute unapproved"),
            "warn": ("warn", "warn — tainted execution is logged, not refused"),
            "off": ("invalid", "off — downloaded/cloned content may execute freely"),
        },
        f"set `security.taint: enforce` — {fix_hint('COTF_TAINT')}",
    )
    _choice_row(
        "security.output_sanitize",
        "COTF_OUTPUT_SANITIZE",
        "on",
        {
            "on": ("ok", "on — untrusted output is sanitized before prompts/logs"),
            "1": ("ok", "on — untrusted output is sanitized before prompts/logs"),
            "true": ("ok", "on — untrusted output is sanitized before prompts/logs"),
            "off": ("warn", "off — untrusted output reaches prompts/logs raw"),
            "0": ("warn", "off — untrusted output reaches prompts/logs raw"),
            "false": ("warn", "off — untrusted output reaches prompts/logs raw"),
        },
        f"set `security.output_sanitize: on` — {fix_hint('COTF_OUTPUT_SANITIZE')}",
    )
    _choice_row(
        "policy.mode",
        "COTF_POLICY_MODE",
        "observe",
        {
            "enforce": (
                "ok",
                "enforce — the unified policy gate narrows legacy verdicts",
            ),
            "observe": ("warn", "observe — policy verdicts are logged, not applied"),
            "off": ("invalid", "off — the unified policy gate is disabled"),
        },
        f"set `policy.mode: enforce` — {fix_hint('COTF_POLICY_MODE')}",
    )
    _choice_row(
        "broker.privsep",
        "COTF_BROKER_PRIVSEP",
        "enforce",
        {
            "enforce": ("ok", "enforce — broker credentials live in brokerd"),
            "legacy": (
                "warn",
                "legacy — broker credentials live in the frontend process",
            ),
        },
        f"remove `broker.privsep: legacy` — {fix_hint('COTF_BROKER_PRIVSEP')}",
    )

    def _bool_row(name, env_name, *, default_on, on_detail, off_detail, fix):
        raw = _posture_value(env, env_name, "")
        if not raw:
            on = default_on
            status = "ok" if on else "warn"
            detail = (on_detail if on else off_detail) + " (the default; unset)"
        elif raw in _POSTURE_TRUTHY:
            on, status, detail = True, "ok", on_detail
        elif raw in ("0", "false", "no", "off"):
            on, status, detail = False, "warn", off_detail
        else:
            # Runtime readers fail closed on a typo; doctor says invalid
            # rather than guessing the operator meant the strict value.
            on, status = True, "invalid"
            detail = f"{raw!r} is not a boolean; the runtime fails closed (on)"
        results.append(
            CheckResult(
                name=name,
                status=status,
                detail=detail,
                fix_hint=fix if status != "ok" else None,
            )
        )
        return on

    _bool_row(
        "jobs.require_signed",
        "COTF_JOBS_REQUIRE_SIGNED",
        default_on=True,
        on_detail="on — unsigned job files are quarantined",
        off_detail="off — unsigned legacy job files will run (migration mode)",
        fix=f"set `jobs.require_signed: true` — {fix_hint('COTF_JOBS_REQUIRE_SIGNED')}",
    )
    _bool_row(
        "sandbox.strict_namespaces",
        "COTF_SANDBOX_STRICT_NAMESPACES",
        default_on=True,
        on_detail="on — Linux jail unshares pid/ipc/uts namespaces",
        off_detail="off — Linux jail shares pid/ipc/uts namespaces with the host",
        fix=(
            "set `sandbox.strict_namespaces: true` — "
            f"{fix_hint('COTF_SANDBOX_STRICT_NAMESPACES')}"
        ),
    )

    # Per-route weakest mode: the deployment is only as jailed as its
    # weakest routed conversation/job.
    routes = _route_modes(operator_doc)
    if routes:
        weakest_where, weakest_mode = min(routes, key=lambda r: _mode_rank(r[1]))
        if _mode_rank(weakest_mode) < 0:
            results.append(
                CheckResult(
                    name="sandbox.routes_weakest",
                    status="invalid",
                    detail=f"{weakest_where} is {weakest_mode!r}, not off/env/jail",
                    fix_hint=f"fix the route mode in {settings.operator_settings()}",
                )
            )
        elif _mode_rank(weakest_mode) < _mode_rank(sandbox_mode):
            results.append(
                CheckResult(
                    name="sandbox.routes_weakest",
                    status="warn" if weakest_mode == "env" else "invalid",
                    detail=(
                        f"weakest route is {weakest_where}: {weakest_mode}, "
                        f"below the global sandbox.mode {sandbox_mode} "
                        f"({len(routes)} route override(s))"
                    ),
                    fix_hint=f"raise the route mode in {settings.operator_settings()}",
                )
            )
        else:
            results.append(
                CheckResult(
                    name="sandbox.routes_weakest",
                    status="ok",
                    detail=(
                        f"weakest of {len(routes)} route override(s) is "
                        f"{weakest_mode} ({weakest_where})"
                    ),
                )
            )
    else:
        results.append(
            CheckResult(
                name="sandbox.routes_weakest",
                status="ok",
                detail=f"no per-route overrides; every route uses {sandbox_mode}",
            )
        )

    # Filesystem profile + operator write grants.
    fs_mode = _posture_value(env, "COTF_SANDBOX_FS", "")
    if fs_mode == "deny-most":
        results.append(
            CheckResult(
                name="sandbox.fs",
                status="ok",
                detail="deny-most — $HOME is opaque to the jail",
            )
        )
    elif fs_mode in ("", "allow-reads"):
        results.append(
            CheckResult(
                name="sandbox.fs",
                status="warn" if jailed else "ok",
                detail=(
                    "allow-reads — the jail may read most of $HOME"
                    + (" (the default; unset)" if not fs_mode else "")
                    + ("" if jailed else "; inert without sandbox.mode: jail")
                ),
                fix_hint=(
                    f"set `sandbox.fs: deny-most` — {fix_hint('COTF_SANDBOX_FS')}"
                    if jailed
                    else None
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="sandbox.fs",
                status="invalid",
                detail=f"{fs_mode!r} is not deny-most or allow-reads; the daemon refuses to start",
                fix_hint=f"fix the value — {fix_hint('COTF_SANDBOX_FS')}",
            )
        )
    write_paths = [
        part
        for part in env.get("COTF_SANDBOX_WRITE_PATHS", "").split(":")
        if part.strip()
    ]
    extra_paths = [
        part
        for part in env.get("COTF_SANDBOX_EXTRA_PATHS", "").split(":")
        if part.strip()
    ]
    if write_paths:
        results.append(
            CheckResult(
                name="sandbox.write_paths",
                status="warn",
                detail=(
                    f"{len(write_paths)} operator write grant(s) beyond the "
                    f"workspace: {', '.join(write_paths)}"
                ),
                fix_hint="grant the narrowest tree that works, or remove the grant",
            )
        )
    else:
        results.append(
            CheckResult(
                name="sandbox.write_paths",
                status="ok",
                detail="no operator write grants beyond the workspace"
                + (
                    f" ({len(extra_paths)} read-only extra path(s))"
                    if extra_paths
                    else ""
                ),
            )
        )

    # Egress widening beyond the bundled allowlist.
    egress_op = operator_doc.get("egress") or {}
    egress_bundled = bundled_doc.get("egress") or {}
    widened: list[str] = []
    if isinstance(egress_op, dict):
        bundled_allow = (
            {str(h) for h in egress_bundled.get("allow") or []}
            if isinstance(egress_bundled, dict)
            else set()
        )
        extra_hosts = sorted(
            {str(h) for h in egress_op.get("allow") or []} - bundled_allow
        )
        if extra_hosts:
            widened.append(f"{len(extra_hosts)} allow host(s) beyond the bundled list")
        private_allow = egress_op.get("private_allow") or []
        if private_allow:
            widened.append(
                f"{len(private_allow)} private_allow entr(ies) may resolve "
                "to private/loopback addresses"
            )
        if "never_ask" in egress_op and not egress_op.get("never_ask"):
            widened.append("never_ask is emptied (metadata hosts may be asked about)")
    allowed_ports = _posture_value(env, "COTF_EGRESS_ALLOWED_PORTS", "")
    if allowed_ports and allowed_ports not in ("443",):
        widened.append(f"egress allowed_ports is {allowed_ports}, not just 443")
    results.append(
        CheckResult(
            name="egress.allowlist",
            status="warn" if widened else "ok",
            detail=(
                "; ".join(widened)
                if widened
                else "egress allowlist matches the bundled list; no private_allow"
            ),
            fix_hint=(
                "review each widening in `egress:` — every entry is a covert "
                "channel you accepted"
                if widened
                else None
            ),
        )
    )

    # permissions.claude_mode: how much `ask` actually asks.
    perm_op = operator_doc.get("permissions") or {}
    perm_bundled = bundled_doc.get("permissions") or {}
    claude_mode_raw = None
    if isinstance(perm_op, dict):
        claude_mode_raw = perm_op.get("claude_mode")
    if claude_mode_raw is None and isinstance(perm_bundled, dict):
        claude_mode_raw = perm_bundled.get("claude_mode")
    claude_mode = str(claude_mode_raw or "default").strip()
    if claude_mode in ("bypassPermissions", "dontAsk"):
        results.append(
            CheckResult(
                name="permissions.claude_mode",
                status="invalid",
                detail=f"{claude_mode} asks nothing; it is refused with permissions.mode: ask",
                fix_hint="set `permissions.claude_mode: default`",
            )
        )
    elif claude_mode == "auto":
        results.append(
            CheckResult(
                name="permissions.claude_mode",
                status="warn",
                detail="auto — a model, not the operator, decides approvals",
                fix_hint="set `permissions.claude_mode: default` to be asked yourself",
            )
        )
    elif claude_mode in ("default", "manual", "acceptEdits"):
        results.append(
            CheckResult(
                name="permissions.claude_mode",
                status="warn" if claude_mode == "acceptEdits" else "ok",
                detail=(
                    f"{claude_mode} — "
                    + (
                        "file edits are not asked about"
                        if claude_mode == "acceptEdits"
                        else "gated calls wait for the operator"
                    )
                ),
                fix_hint=(
                    "set `permissions.claude_mode: default`"
                    if claude_mode == "acceptEdits"
                    else None
                ),
            )
        )
    else:
        results.append(
            CheckResult(
                name="permissions.claude_mode",
                status="invalid",
                detail=f"{claude_mode!r} is not a known claude_mode",
                fix_hint="set `permissions.claude_mode: default`",
            )
        )

    # Slack trigger allowlist shape (`*` is its own row, distinct from
    # who may approve).
    if "*" in slack_allowed:
        results.append(
            CheckResult(
                name="slack.allowed_senders",
                status="warn",
                detail="`*` — anyone in the workspace may trigger the agent",
                fix_hint=f"list operator ids — {fix_hint('SLACK_ALLOWED_SENDER_IDS')}",
            )
        )
    elif slack_allowed:
        results.append(
            CheckResult(
                name="slack.allowed_senders",
                status="ok",
                detail=f"{len(slack_allowed)} named Slack sender(s) may trigger the agent",
            )
        )
    else:
        results.append(
            CheckResult(
                name="slack.allowed_senders",
                status="warn",
                detail="no Slack sender is allowlisted (Slack trigger is inert or unconfigured)",
                fix_hint=fix_hint("SLACK_ALLOWED_SENDER_IDS"),
            )
        )

    # Limits: an absent cap in this mapping is stated, not assumed.
    limit_raw = _posture_value(env, "COTF_MAX_CONCURRENT_TURNS", "")
    timeout_raw = _posture_value(env, "COTF_TURN_TIMEOUT_SECONDS", "")
    limit_problems: list[str] = []
    if not limit_raw:
        limit_problems.append("max_concurrent_turns is not in the resolved mapping")
    else:
        try:
            if int(limit_raw) <= 0:
                limit_problems.append(
                    f"max_concurrent_turns={limit_raw} is not positive"
                )
        except ValueError:
            limit_problems.append(
                f"max_concurrent_turns={limit_raw!r} is not an integer"
            )
    if timeout_raw:
        try:
            if float(timeout_raw) <= 0:
                limit_problems.append(
                    f"turn_timeout_seconds={timeout_raw} disables the turn timeout"
                )
        except ValueError:
            limit_problems.append(
                f"turn_timeout_seconds={timeout_raw!r} is not a number"
            )
    results.append(
        CheckResult(
            name="limits",
            status="warn" if limit_problems else "ok",
            detail=(
                "; ".join(limit_problems)
                if limit_problems
                else f"max_concurrent_turns={limit_raw}"
                + (
                    f", turn_timeout_seconds={timeout_raw}"
                    if timeout_raw
                    else ", default turn timeout"
                )
            ),
            fix_hint=(
                f"set `limits.max_concurrent_turns` — {fix_hint('COTF_MAX_CONCURRENT_TURNS')}"
                if limit_problems
                else None
            ),
        )
    )

    # File permissions + symlinks (J8/J9): the policy files themselves.
    try:
        perm_problems = settings.permission_problems()
    except Exception as exc:  # doctor renders, never crashes (J11)
        perm_problems = [f"permission check failed: {type(exc).__name__}: {exc}"]
    results.append(
        CheckResult(
            name="config.permissions",
            status="warn" if perm_problems else "ok",
            detail=(
                "; ".join(perm_problems)
                if perm_problems
                else "config.yaml/.env/cron.yaml and the data directory are not group/world-writable"
            ),
            fix_hint="chmod 600 the files, 700 the data directory"
            if perm_problems
            else None,
        )
    )
    from claude_on_the_fly.agent import DATA_DIR

    symlink_rows: list[str] = []
    for label in (settings.FILENAME, ".env", "cron.yaml", "schedule.yaml"):
        candidate = DATA_DIR / label
        try:
            if candidate.is_symlink():
                target = os.readlink(candidate)
                dangling = not candidate.exists()
                symlink_rows.append(
                    f"{label} -> {target}" + (" (dangling)" if dangling else "")
                )
        except OSError:
            continue
    results.append(
        CheckResult(
            name="config.symlinks",
            status="warn" if symlink_rows else "ok",
            detail=(
                "; ".join(symlink_rows)
                + " — a write grant over a link target would let a jailed "
                "turn edit the policy file; targets are write-denied"
                if symlink_rows
                else "config.yaml/.env/cron.yaml are regular files, not symlinks"
            ),
            fix_hint=(
                "keep the link only if the target tree is never write-granted"
                if symlink_rows
                else None
            ),
        )
    )

    # Env precedence + sources + duplicate .env keys (J4).
    legacy_present = sorted(
        field.env
        for field in settings.FIELDS.values()
        if field.env in env and env[field.env].strip()
    )
    results.append(
        CheckResult(
            name="env.precedence",
            status="ok",
            detail=(
                "precedence: legacy environment (.env over shell for a "
                "supervised daemon; shell over .env in-process) > "
                "config.yaml > bundled defaults > code defaults"
                + (
                    f"; legacy variable(s) present in the resolved mapping: "
                    f"{', '.join(legacy_present)}"
                    if legacy_present
                    else "; no legacy variables in the resolved mapping"
                )
            ),
        )
    )
    try:
        duplicates = envfile.duplicate_keys(envfile.default_env_file())
    except Exception:  # doctor renders, never crashes (J11)
        duplicates = []
    if duplicates:
        results.append(
            CheckResult(
                name="env.duplicate_keys",
                status="warn",
                detail=(
                    f"{envfile.default_env_file()} defines "
                    f"{', '.join(duplicates)} more than once; the last "
                    "definition wins and the earlier one is dead text"
                ),
                fix_hint="remove the stale duplicate line(s) from .env",
            )
        )
    return results


# ---------------------------------------------------------------------------
# Top-level aggregator
# ---------------------------------------------------------------------------


_ENV_CHECKERS: dict[str, Callable[[Mapping[str, str]], list[CheckResult]]] = {
    "telegram": check_telegram,
    "slack": check_slack,
    "jobs": check_jobs,
}


def check_frontend(frontend: str, env: Mapping[str, str]) -> list[CheckResult]:
    """Per-frontend checks: env vars + required config files.

    Deliberately no check for the tools a cron entry's `command` shells out to:
    which ones those are is the entry author's business, and the package cannot
    know whether a given install needs acli, gh, curl, or nothing at all.
    """
    if frontend not in SUPERVISABLE_FRONTENDS:
        raise ValueError(f"unknown frontend: {frontend!r}")
    env_checker = _ENV_CHECKERS.get(frontend)
    env_checks = env_checker(env) if env_checker else []
    return env_checks + check_config_file(frontend)


def _guarded(group: str, run: Callable[[], list[CheckResult]]) -> list[CheckResult]:
    """One doctor group, crash-captured as an invalid row (J11).

    Doctor is the tool an operator opens when the config is broken; a
    checker raising on that config took the whole screen down and hid
    every other group's verdict. The failure is rendered by name with
    its type, and the remaining groups still run.
    """
    try:
        return run()
    except Exception as exc:  # doctor renders, never crashes (J11)
        return [
            CheckResult(
                name=f"doctor.{group}",
                status="invalid",
                detail=f"{group} checks crashed: {type(exc).__name__}: {exc}",
                fix_hint="fix the configuration named above, then re-run doctor",
            )
        ]


def check_all(env: Mapping[str, str] | None = None) -> dict[str, list[CheckResult]]:
    """Run every check group. Used by the doctor view."""
    e = os.environ if env is None else env
    groups: dict[str, Callable[[], list[CheckResult]]] = {
        # First: whether the deployment is contained at all outranks whether
        # each frontend is wired up.
        "posture": lambda: check_posture(e),
        **{
            name: (lambda name=name: check_frontend(name, e))
            for name in SUPERVISABLE_FRONTENDS
        },
        "backend": lambda: check_backend(e) + check_backend_runtime_access(e),
        "binaries": lambda: check_binaries(e),
        "commands": check_commands,
    }
    return {name: _guarded(name, run) for name, run in groups.items()}


# Statuses that do not stop a daemon from starting. `warn` reports a setting
# that works exactly as written but is likely not what its author meant — advice
# worth surfacing in `doctor`, never a reason to refuse to run. `missing` and
# `invalid` stay blocking: they describe a daemon that cannot do its job.
NON_BLOCKING_STATUSES: frozenset[Status] = frozenset({"ok", "warn"})


def is_blocking(result: CheckResult) -> bool:
    """Whether this result should stop a daemon from starting.

    The question every caller counting "problems" actually means. Advisory
    `warn` results are worth printing and worth a yellow cell, but exiting 1 or
    refusing a spawn over one turns advice into an outage.
    """
    return result.status not in NON_BLOCKING_STATUSES


def first_failure(results: list[CheckResult]) -> CheckResult | None:
    """Return the first blocking result, or None if none blocks startup."""
    for r in results:
        if is_blocking(r):
            return r
    return None


def all_ok(results: list[CheckResult]) -> bool:
    """True when nothing blocks startup. Advisory `warn` results do not."""
    return all(r.status in NON_BLOCKING_STATUSES for r in results)

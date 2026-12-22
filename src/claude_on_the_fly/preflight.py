"""Preflight checks - validate tokens and tools before starting.

Env validation is delegated to claude_on_the_fly.checks (structured CheckResult
model, also consumed by the TUI doctor view). Live checks (httpx token probes,
subprocess CLI probes) live here.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess

import httpx

from claude_on_the_fly import agent, checks, settings
from claude_on_the_fly.checks import CheckResult

logger = logging.getLogger(__name__)


def require_env(name: str) -> str:
    """Read a required env var or exit with a clear message."""
    value = os.environ.get(name)
    if not value:
        raise _exit(f"Missing required environment variable: {name}")
    return value


def _raise_on_failures(results: list[CheckResult]) -> None:
    """Raise SystemExit on the first non-ok result, logging the failure."""
    fail = checks.first_failure(results)
    if fail is None:
        return
    msg = f"{fail.name}: {fail.detail}"
    if fail.fix_hint:
        msg += f" — {fail.fix_hint}"
    raise _exit(msg)


def _exit(message: str) -> SystemExit:
    """Log an error then return a SystemExit. Use as `raise _exit(msg)`.

    Preflight runs before the orchestator's file-logging handler is wired,
    so stderr-only SystemExit errors are invisible when the process is
    daemonized. Logging here ensures they survive in the console stream.
    """
    logger.error(message)
    return SystemExit(message)


def _extract_cli_result(stdout: str) -> str:
    """Pull the `result` text from `claude -p --output-format json` stdout.

    Falls back to scanning NDJSON lines if the output isn't a single JSON blob.
    """
    text = stdout.strip()
    if not text:
        return ""
    try:
        msg = json.loads(text)
        if isinstance(msg, dict) and msg.get("result"):
            return str(msg["result"])
    except json.JSONDecodeError:
        pass
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(msg, dict) and msg.get("result"):
            return str(msg["result"])
    return ""


_AGENT_INSTALL_HINTS = {
    "claude": "https://docs.anthropic.com/en/docs/claude-code",
    "codex": "https://github.com/openai/codex",
}
_CODEX_MIN_VERSION = (0, 163, 0)


def check_backend() -> None:
    """Validate the configured agent backend, and every agent profile, before startup.

    Profiles are checked here so an uninstalled CLI or a mode typo fails while
    the operator is watching the daemon start, rather than at 3am on the first
    fire of whichever cron entry names it.

    Each distinct (backend, mode) pair is checked once. Several profiles that
    differ only by model share one CLI, and the checks below spawn it.
    """
    from claude_on_the_fly import accounts

    try:
        accounts.validate()
    except accounts.AccountError as exc:
        raise _exit(str(exc)) from exc
    # Every profile it names is resolved by the loop below, so checking the
    # names exist is all this has to add.
    try:
        agent.validate_channel_profiles()
    except ValueError as exc:
        raise _exit(str(exc)) from exc
    checked: set[tuple[str, str]] = set()
    for name in (None, *agent.profile_names()):
        profile = _resolve_or_exit(name)
        pair = (profile.backend, profile.mode)
        if pair in checked:
            continue
        checked.add(pair)
        _check_agent_cli(profile)
    for account in accounts.all_accounts().values():
        base = agent.AgentProfile(
            account.backend,
            settings.get(f"{account.backend.upper()}_MODE", "native"),
            settings.get(f"{account.backend.upper()}_MODEL", ""),
            settings.get(f"{account.backend.upper()}_EFFORT", ""),
        )
        profile = accounts.apply_profile(base, account)
        pair = (profile.backend, profile.mode)
        if pair not in checked:
            checked.add(pair)
            _check_agent_cli(profile)


def _resolve_or_exit(name: str | None) -> agent.AgentProfile:
    """Resolve one profile, turning its config error into a startup refusal."""
    try:
        return agent.resolve_profile(name)
    except ValueError as exc:
        where = f"agent.profiles.{name}: " if name else ""
        raise _exit(f"{where}{exc}") from exc


def _check_agent_cli(profile: agent.AgentProfile) -> None:
    """Run the live CLI check that matches one resolved profile."""
    if profile.backend == "stub":
        logger.warning(
            "stub agent backend: no CLI to check, replies are scripted. "
            "Never run agent.backend=stub in production."
        )
        return
    # P1-8: warn (never block) when the installed CLI is outside the range
    # whose output shapes this build was verified against.
    try:
        from claude_on_the_fly.cli_contract import check_cli_contract

        verdict = check_cli_contract(profile.backend)
        if not verdict.ok:
            logger.warning("cli contract: %s", verdict.message)
    except Exception:
        logger.debug("cli contract check failed", exc_info=True)
    _warn_on_shape_drift(profile.backend)
    if profile.mode == "ollama":
        # The launcher is part of the output-shape surface too: its
        # version/help shapes are what a drifted ollama breaks first.
        _warn_on_shape_drift("ollama")
    if profile.backend == "claude":
        if profile.mode == "native":
            check_claude_cli()
        elif profile.mode == "ollama":
            check_ollama_mode("claude")
        else:
            check_pty_mode()
        return
    if profile.mode == "ollama":
        check_ollama_mode("codex")
        return
    # pty is the same binary as native, so the same check. tmux is not required:
    # without a pane the turn degrades to `codex exec` rather than failing,
    # which is why this does not refuse to start.
    check_codex_cli()


def _warn_on_shape_drift(name: str) -> None:
    """Warn (never block) when a CLI's live output shapes have drifted.

    Only the credential-free surface is probed at startup — `--version`
    and `--help` shapes; the stream-json/rollout shapes need a model
    turn and are contracted against recorded samples in cli_contract,
    checked nightly. The version *range* verdict is excluded here
    because `_check_agent_cli` already warns on it; `ollama list` is
    excluded because `check_ollama_mode` runs it and hard-exits on its
    own terms. A missing binary stays silent: the mode check below
    names it as the hard failure it is.
    """
    try:
        from claude_on_the_fly.cli_contract import check_live_shapes

        results = check_live_shapes(
            name, include_version_range=False, include_list=False
        )
    except Exception:
        logger.debug("cli shape check failed", exc_info=True)
        return
    for result in results:
        if result.status == "drift":
            logger.warning(
                "cli shape contract: %s/%s drifted: %s",
                result.cli,
                result.shape,
                "; ".join(result.problems),
            )


def check_codex_cli() -> None:
    """Check Codex installation and hook trust support. Auth waits until use."""
    if not shutil.which("codex"):
        raise _exit(f"codex CLI not found. Install it: {_AGENT_INSTALL_HINTS['codex']}")
    _check_codex_version()
    logger.info("codex CLI: ok")


def _check_codex_version() -> None:
    """Reject CLIs that cannot bypass hook trust on unattended turns."""
    try:
        probe = subprocess.run(
            ["codex", "--version"], capture_output=True, text=True, timeout=10
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise _exit(f"Cannot determine Codex CLI version: {exc}") from exc
    version = probe.stdout.strip()
    match = re.match(r"codex-cli (\d+)\.(\d+)\.(\d+)(?=$|[-+\s])", version)
    if probe.returncode != 0 or match is None:
        raise _exit(
            "Cannot determine Codex CLI version. Install Codex CLI 0.163.0 or later."
        )
    numeric_version = tuple(map(int, match.groups()))
    suffix = version[match.end() :]
    if numeric_version < _CODEX_MIN_VERSION or (
        numeric_version == _CODEX_MIN_VERSION and suffix.startswith("-")
    ):
        raise _exit(
            f"Hook trust bypass requires Codex CLI 0.163.0 or later; found {version}."
        )


def check_ollama_mode(agent_name: str = "claude") -> None:
    """Validate `ollama launch <agent>` mode: both CLIs present, model available."""
    if not shutil.which(agent_name):
        raise _exit(
            f"{agent_name} CLI not found. Install it: {_AGENT_INSTALL_HINTS[agent_name]}"
        )
    if not shutil.which("ollama"):
        raise _exit("ollama CLI not found. Install it: https://ollama.com")
    model = settings.get("OLLAMA_MODEL").strip()
    if not model:
        env_var = f"{agent_name.upper()}_MODE"
        raise _exit(f"{env_var}=ollama requires OLLAMA_MODEL to be set")
    result = subprocess.run(
        ["ollama", "list"],
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"exit {result.returncode}"
        raise _exit(f"ollama list failed: {detail}")
    # First column of each non-header line is the model name.
    available = {
        line.split()[0] for line in result.stdout.splitlines()[1:] if line.strip()
    }
    if model not in available:
        # `:cloud` models (e.g. deepseek-v4-flash:cloud) are API-only and
        # won't appear in `ollama list`. Skip the model-availability check
        # for them. Non-cloud models not found still cause a hard exit.
        if model.endswith(":cloud"):
            logger.info(
                "ollama launch: cloud model %s (not in ollama list, relying on remote API)",
                model,
            )
        else:
            raise _exit(
                f"OLLAMA_MODEL={model!r} not found in `ollama list`. "
                f"Pull it first: ollama pull {model}"
            )
    if agent_name == "codex":
        _check_codex_version()
    logger.info("ollama launch mode: ok (agent=%s model=%s)", agent_name, model)


def check_pty_mode() -> None:
    """Validate `CLAUDE_MODE=pty`: binary resolves, jq present, hooks wired.

    Reuses the structured `checks.check_pty_setup` so doctor view and
    preflight see the same failures. If the binary is missing on an
    interactive TTY, offer to install it via the canonical curl script.
    """
    from claude_on_the_fly import checks as _checks
    from claude_on_the_fly import pty_install

    if not pty_install.is_pty_installed():
        outcome = pty_install.ensure_pty_installed()
        if not outcome.installed:
            raise _exit(outcome.message)
        logger.info("claude-pty: %s", outcome.message)

    results = _checks.check_pty_setup()
    _raise_on_failures(results)
    results = _refresh_stale_pty_hooks(results)
    for result in results:
        if result.status == "warn":
            logger.warning("claude-pty: %s", result.detail)
    logger.info("claude-pty mode: ok")


def _refresh_stale_pty_hooks(results: list[CheckResult]) -> list[CheckResult]:
    """Re-splice pty's hooks when the binary is fine but a hook is missing.

    The binary-missing gate above can't catch this: `is_pty_installed()` only
    asks whether `claude-pty` resolves, so an install whose hook set predates
    PostCompact sails past it and pty compaction then hangs at runtime.

    Hooks only — see `pty_install.HOOKS_ONLY_ENV` for why touching
    `statusLine.command` from a daemon is the wrong move. Returns the re-checked
    results, or the originals when nothing was attempted. Never raises: an
    install too old to have the hook still runs ordinary turns, so a failed
    refresh is a warning, not a startup failure.
    """
    from claude_on_the_fly import checks as _checks
    from claude_on_the_fly import pty_install

    stale = [r for r in results if r.name == "claude-pty hooks" and r.status == "warn"]
    if not stale:
        return results
    if not pty_install.auto_refresh_enabled():
        logger.warning(
            "claude-pty: hooks incomplete and %s disables the refresh — %s",
            pty_install.AUTO_REFRESH_VAR,
            stale[0].fix_hint or "update claude-pty manually",
        )
        return results

    logger.info("claude-pty: hooks incomplete, re-splicing (statusLine untouched)")
    ok, message = pty_install.refresh_hooks()
    logger.info("claude-pty: %s", message) if ok else logger.warning(
        "claude-pty: hook refresh failed: %s", message
    )
    rechecked = _checks.check_pty_setup()
    if (
        any(r.name == "claude-pty hooks" and r.status == "warn" for r in rechecked)
        and ok
    ):
        # The installer ran clean and the hook is still absent, so the published
        # claude-pty simply doesn't have it yet. Say that outright rather than
        # leaving the same warning to look like a failed write.
        logger.warning(
            "claude-pty: installer succeeded but the PostCompact hook is still "
            "absent — the published claude-pty predates it. Compaction stays "
            "off under CLAUDE_MODE=pty until it ships."
        )
    return rechecked


def check_claude_cli() -> None:
    """Verify claude CLI is installed and authenticated.

    Usage-limit / account-outage failures are downgraded to a warning so the
    server still starts — per-message handlers will surface the same error
    when someone actually tries to use it.
    """
    if not shutil.which("claude"):
        raise _exit(
            f"claude CLI not found. Install it: {_AGENT_INSTALL_HINTS['claude']}"
        )
    result = subprocess.run(
        ["claude", "-p", "--output-format", "json", "ping"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if result.returncode == 0:
        logger.info("claude CLI: ok")
        return

    if "auth" in result.stderr.lower():
        raise _exit("claude CLI not authenticated. Run: claude auth login")

    message = _extract_cli_result(result.stdout) or result.stderr.strip()

    from claude_on_the_fly.agent import ClaudeUnavailableError, _classify

    if isinstance(_classify(message), ClaudeUnavailableError):
        logger.warning("claude CLI unavailable (server starting anyway): %s", message)
        return

    raise _exit(f"claude CLI check failed (exit {result.returncode}): {message}")


async def check_telegram(token: str) -> None:
    """Verify Telegram bot token is valid."""
    # HTTPX logs completed request URLs at INFO, and Telegram puts the bot
    # credential in that URL. Suppress that logger only for this startup probe;
    # restore the caller's level immediately afterward.
    httpx_logger = logging.getLogger("httpx")
    previous_level = httpx_logger.level
    httpx_logger.setLevel(max(previous_level, logging.WARNING))
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(f"https://api.telegram.org/bot{token}/getMe")
            data = resp.json()
            if not data.get("ok"):
                raise _exit(
                    f"Invalid Telegram bot token: {data.get('description', 'unknown error')}"
                )
            bot_name = data["result"]["username"]
            logger.info("Telegram bot: @%s", bot_name)
    finally:
        httpx_logger.setLevel(previous_level)


class SlackIdentity(str):
    """The auth.test user id, carrying the workspace identity with it.

    A `str` subclass so every existing consumer of the user id keeps
    working unchanged, while `slack.main` can bind the frontend to the
    team (and, under a bot token, the app's own bot id) that auth.test
    actually authenticated -- the values payloads are then checked
    against. Empty attributes mean auth.test did not report them.
    """

    team_id: str
    bot_id: str

    def __new__(cls, user_id: str, *, team_id: str = "", bot_id: str = ""):
        identity = super().__new__(cls, user_id)
        identity.team_id = team_id
        identity.bot_id = bot_id
        return identity


def _app_id_from_app_token(app_token: str) -> str:
    """The app id embedded in an `xapp-1-A...-...` token, or ""."""
    parts = app_token.split("-")
    if len(parts) >= 4 and parts[0] == "xapp" and parts[2].startswith("A"):
        return parts[2]
    return ""


async def check_slack(app_token: str, token: str) -> SlackIdentity:
    """Verify Slack tokens are valid. `token` is the bearer used for the API —
    either a user token (xoxp-) or a bot token (xoxb-). Returns the user_id it
    authenticates as (the bot's own user id for a bot token), which the frontend
    uses for the @mention gate and self-message checks, carrying the auth.test
    team_id (and bot_id under a bot token) for the frontend's team binding.

    App/bot consistency, as far as the API lets it be checked here: under a
    bot token, auth.test names the bot, `bots.info` names that bot's app,
    and the app-level token embeds its app id -- all three must agree, or
    the tokens are crossed between installs and startup refuses. A check
    that cannot be performed (auth.test reports no bot_id, the app token
    does not parse) is logged, not silently skipped; a check that is
    performed and fails is fatal. The socket hello frame repeats the app
    check at connect time in the frontend. A missing team_id is fatal too
    under `security.strict_config: enforce`: without it there is no
    workspace binding to check payloads against.
    """
    kind = "bot" if token.startswith("xoxb-") else "user"
    if not app_token.startswith("xapp-"):
        raise _exit("SLACK_APP_TOKEN must start with 'xapp-'")
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            "https://slack.com/api/auth.test",
            headers={"Authorization": f"Bearer {token}"},
        )
        data = resp.json()
        if not data.get("ok"):
            raise _exit(f"Invalid Slack {kind} token: {data.get('error', 'unknown')}")
        user_id = data.get("user_id")
        if not user_id:
            raise _exit("Slack auth.test returned no user_id")
        team_id = data.get("team_id") or ""
        if not isinstance(team_id, str):
            team_id = ""
        if not team_id:
            # No team_id means no workspace binding: every payload shape
            # that asserts a team would go unchecked, which is the foreign-
            # workspace hole the binding exists to close. Refuse under
            # strict_config enforce (the default), like a missing user_id;
            # `warn` keeps the old run-unbound behaviour for a migration
            # window, loudly.
            enterprise = data.get("enterprise_id") or ""
            cause = (
                f" The token is from an org-wide install (enterprise "
                f"{enterprise}); install the app into one workspace instead."
                if isinstance(enterprise, str) and enterprise
                else ""
            )
            if settings.strict_config() == "enforce":
                raise _exit(
                    "Slack auth.test returned no team_id; refusing to start "
                    f"without a team binding.{cause} Fix the Slack app/token, "
                    "or set security.strict_config: warn to run unbound during "
                    "a migration window."
                )
            logger.warning(
                "Slack auth.test returned no team_id; the frontend will "
                "run without a team binding.%s",
                cause,
            )
        bot_id = data.get("bot_id") or ""
        if not isinstance(bot_id, str):
            bot_id = ""
        logger.info(
            "Slack %s token: %s (%s, %s, team %s)",
            kind,
            data.get("user"),
            data.get("team"),
            user_id,
            team_id or "<none>",
        )

        app_id = _app_id_from_app_token(app_token)
        if kind == "bot":
            if not bot_id:
                logger.warning(
                    "Slack auth.test returned no bot_id for a bot token; "
                    "app/bot consistency cannot be checked at startup"
                )
            elif app_id:
                info_resp = await client.post(
                    "https://slack.com/api/bots.info",
                    headers={"Authorization": f"Bearer {token}"},
                    data={"bot": bot_id},
                )
                info = info_resp.json()
                if not info.get("ok"):
                    raise _exit(
                        "Slack bots.info failed for the bot token's bot: "
                        f"{info.get('error', 'unknown')}"
                    )
                bot_app_id = (info.get("bot") or {}).get("app_id") or ""
                if bot_app_id and bot_app_id != app_id:
                    raise _exit(
                        "Slack app token and bot token belong to different "
                        f"apps (app token: {app_id}, bot token: "
                        f"{bot_app_id}); use tokens from the same Slack app"
                    )
                if not bot_app_id:
                    logger.warning(
                        "Slack bots.info returned no app_id; app/bot "
                        "consistency cannot be checked at startup"
                    )
        logger.info("Slack app token: format ok")
        return SlackIdentity(str(user_id), team_id=team_id, bot_id=bot_id)


def _setup_logging() -> None:
    log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def setup_daemon_logging(platform: str) -> None:
    """Wire this daemon's logging: see `claude_on_the_fly.logs.configure`.

    Kept as a named entry point because every supervised daemon calls it; the
    naming, rollover, and retention rules all live in `logs`.
    """
    from claude_on_the_fly import logs

    logs.configure(platform)


def run_telegram() -> tuple[str, int]:
    """Validate the config and the token. Returns (token, allowed_user_id)."""
    _setup_logging()
    _raise_on_failures(checks.check_telegram(settings.environment()))
    token = os.environ["TELEGRAM_BOT_TOKEN"]
    # From the resolved mapping, not os.environ: `check_telegram` above validated it
    # there, so reading a different source here could pass the check and then raise a
    # KeyError on the very next line.
    allowed_user_id = int(settings.environment()["TELEGRAM_ALLOWED_USER_ID"])
    check_backend()
    asyncio.run(check_telegram(token))
    return token, allowed_user_id


def run_slack() -> tuple[str, str, str]:
    """Validate the config and the tokens. Returns (app_token, token, user_id).

    `token` is resolved from SLACK_TOKEN; user_id comes from Slack auth.test, so it
    never needs to be configured.

    The sender lists are validated and logged here but deliberately *not* returned.
    They used to be, and `SlackFrontend` was constructed with them pinned -- which
    meant adding an allowed sender took a restart, and the resolution existed in two
    places that could disagree. The frontend now reads them per message through the
    same `checks.resolve_slack_ids`, so this function's job is to fail loudly at
    startup on a list that cannot work, not to own the answer.
    """
    _setup_logging()
    slack_checks = checks.check_slack(settings.environment())
    for result in slack_checks:
        if result.status == "warn":
            logger.warning("slack config: %s: %s", result.name, result.detail)
    _raise_on_failures(slack_checks)
    app_token = os.environ["SLACK_APP_TOKEN"]
    _, token = checks.resolve_slack_token(settings.environment())
    for legacy, preferred in checks.slack_deprecations(settings.environment()):
        logger.warning("Slack env %s is deprecated; use %s", legacy, preferred)
    # One "allowed senders" list; ids route by Slack prefix. Bot ids (B…) get the
    # trusted-bot path (bypass @mention); everything else (U…/W…/"*") is a human.
    allowed = checks.resolve_slack_ids(
        settings.environment(), "SLACK_ALLOWED_SENDER_IDS"
    )
    allowed_bot_ids = {sid for sid in allowed if sid.startswith("B")}
    allowed_user_ids = allowed - allowed_bot_ids
    blocked_senders = checks.resolve_slack_ids(
        settings.environment(), "SLACK_BLOCKED_SENDER_IDS"
    )
    silent_sender_ids = checks.resolve_slack_ids(
        settings.environment(), "SLACK_SILENT_SENDER_IDS"
    )
    check_backend()
    user_id = asyncio.run(check_slack(app_token, token))
    logger.debug(
        "preflight: user_id=%s allowed_user_ids=%s allowed_bot_ids=%s blocked_senders=%s silent_sender_ids=%s",
        user_id,
        allowed_user_ids,
        allowed_bot_ids,
        blocked_senders,
        silent_sender_ids,
    )
    return app_token, token, user_id

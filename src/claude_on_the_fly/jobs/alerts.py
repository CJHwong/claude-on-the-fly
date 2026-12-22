"""Failure-alert delivery: where a failed job's outcome goes when its origin
has no live thread to reply into.

Two daemons detect failures — the worker (a job's `Result.ok` is False) and
the cron producer (a command or producer exited non-zero) — and both deliver
through this module, so one platform sender is written once and shared. The
sinks are adapters: they read `origin` (the entry name) and `result` (the
failure text) and post a compact alert to a configured monitoring surface.

Nothing here is a delivery contract. A failed alert is logged by the caller
and forgotten; the durable record of a failure is the entry's log and the
key-state file, and the alert is only the operator's heads-up.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any

import httpx
from telegram.helpers import escape_markdown

from claude_on_the_fly.jobs.core import Result
from claude_on_the_fly.jobs.failure_text import SEE_THE_LOG, public_failure_text
from claude_on_the_fly.jobs.slack_notifier import (
    _blocks,
    _fallback_text,
    _PostsMessages,
)

logger = logging.getLogger(__name__)

# How long after a full alert a failed entry's next failures go out as repeats,
# replies under that alert, instead of new alerts. In-memory on purpose: the
# durable record of a failure is the entry's log and the key-state file, and
# the alert is only the operator's heads-up. A restart resets the memory,
# which is fine — the next failure alerts again.
ALERT_COOLDOWN_S = 1800.0
# The alert is a heads-up, not the report. The full failure text lives in the
# entry's log (and the origin thread, when there is one); this is the first
# lines, enough to say what broke.
ALERT_BODY_LIMIT = 500
# A dead network must not hang a daemon on an alert that is not a delivery.
TELEGRAM_API_TIMEOUT_S = 10.0


# Terminal control sequences. A hosted turn's failure text is a pane capture,
# which keeps the TUI's colors and cursor moves; a chat surface prints them as
# `[39;49m[K` garbage. CSI, OSC (bounded to its own line, the same rule as
# `tmux._OSC`), charset designation, then any other two-byte escape.
_ESCAPE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b\n]*(?:\x07|\x1b\\)?|[()][A-Za-z0-9]|[@-_])"
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

_BARE_EXIT = re.compile(
    r"(?:command exited|Job failed: Exit code) (-?\d+)((?: \([^\n]*\))?)"
)


def _failure_detail(text: str) -> str:
    """The failure text made readable, then capped. Cleaning comes first so
    escape bytes and the banner do not spend the budget."""
    detail = _CONTROL.sub("", _ESCAPE.sub("", text))
    detail = public_failure_text(detail).strip()
    bare = _BARE_EXIT.fullmatch(detail)
    if bare:
        return f"Exited with code {bare[1]}{bare[2]}. {SEE_THE_LOG}"
    if not detail:
        return SEE_THE_LOG
    if len(detail) > ALERT_BODY_LIMIT:
        detail = detail[:ALERT_BODY_LIMIT].rstrip() + "…"
    return detail


def _alert_body(origin: Mapping[str, Any], result: Result) -> str:
    """The alert's text: a header naming the entry, then the failure's first
    lines. The header is the part that must survive truncation.

    The header stays plain `cron entry <entry> failed`. Operators match on the
    Slack line starting `:x: cron`, so no markup may sit before the word. A
    daemon's own failure (kind `daemon`) is not a cron entry and must not match
    that line, so it names itself instead. A daemon notice that is not a
    failure (a config weakening) passes its own `headline`, so the header
    does not claim something failed."""
    entry = origin.get("entry") or "?"
    if origin.get("kind") == "daemon":
        header = origin.get("headline") or f"{entry} failed"
        return f"{header}\n{_failure_detail(result.text)}"
    return f"cron entry {entry} failed\n{_failure_detail(result.text)}"


def _repeat_body(result: Result) -> str:
    """A repeat's text. It replies under the first alert, which already names
    the entry, and it must not open with that alert's header: a workflow
    matching `:x: cron` would take the reply for a new alert."""
    return f"Failed again.\n{_failure_detail(result.text)}"


class SlackAlertSink:
    """Posts a failure alert to a configured Slack channel.

    Same client shape as `SlackThreadNotifier` (a `chat_postMessage`-capable
    client), so the worker's existing client serves both.
    """

    def __init__(self, client: _PostsMessages, channel: str) -> None:
        self._client = client
        self._channel = channel
        # Each entry's last full alert, so a repeat can reply under it.
        self._thread_ts: dict[str, str] = {}

    async def alert(
        self, origin: Mapping[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        entry = str(origin.get("entry") or "")
        thread_ts = self._thread_ts.get(entry) if repeat else None
        if thread_ts:
            body = _repeat_body(result)
            await self._client.chat_postMessage(
                channel=self._channel,
                thread_ts=thread_ts,
                text=_fallback_text(body),
                blocks=_blocks(body),
            )
            return
        body = ":x: " + _alert_body(origin, result)
        response = await self._client.chat_postMessage(
            channel=self._channel,
            text=_fallback_text(body),
            blocks=_blocks(body),
        )
        ts = response.get("ts")
        if isinstance(ts, str):
            self._thread_ts[entry] = ts


class TelegramAlertSink:
    """Posts a failure alert to a configured Telegram chat via the Bot API.

    A raw `sendMessage` call rather than a python-telegram-bot Application: the
    frontend needs the full framework (polling, callbacks), an alert only needs
    one POST. `client` is injected for tests; the factory builds the real one.
    """

    def __init__(self, bot_token: str, chat_id: str, client: httpx.AsyncClient) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self._client = client
        # Each entry's last full alert, so a repeat can reply to it.
        self._message_id: dict[str, int] = {}

    async def alert(
        self, origin: Mapping[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        entry = str(origin.get("entry") or "")
        reply_to = self._message_id.get(entry) if repeat else None
        text = _repeat_body(result) if reply_to else _alert_body(origin, result)
        payload: dict[str, Any] = {
            "chat_id": self._chat_id,
            "text": escape_markdown(text, version=1),
            "parse_mode": "Markdown",
        }
        if reply_to:
            payload["reply_to_message_id"] = reply_to
        response = await self._client.post(
            f"https://api.telegram.org/bot{self._token}/sendMessage", json=payload
        )
        response.raise_for_status()
        if reply_to:
            return
        message_id = (response.json().get("result") or {}).get("message_id")
        if isinstance(message_id, int):
            self._message_id[entry] = message_id


class CooldownAlertSink:
    """Marks a failure as a repeat when its entry alerted within `window_s`.

    A failing entry fires on its own schedule, and without this the alert
    channel would get a new alert at every fire. A repeat is still delivered,
    as a reply under the first alert, because a failure nobody sees is worse
    than a busy thread. The window runs from the last full alert, so a repeat
    does not extend it. The window is recorded only after a successful post,
    so a sink that is down retries on the next failure instead of being
    silenced by its own outage.
    """

    def __init__(self, inner: Any, window_s: float = ALERT_COOLDOWN_S) -> None:
        self._inner = inner
        self._window_s = window_s
        self._last_alerted_at: dict[str, float] = {}

    async def alert(self, origin: Mapping[str, Any], result: Result) -> None:
        if origin.get("headline"):
            # A daemon notice with its own headline reports a new event each
            # time. As a reply under an older one, nobody would see it.
            await self._inner.alert(origin, result)
            return
        entry = str(origin.get("entry") or "")
        now = time.monotonic()
        last = self._last_alerted_at.get(entry)
        # `last is None` means "never alerted", which must NOT compare as an
        # ancient timestamp: on a machine younger than the window (a fresh CI
        # VM, a recently rebooted host), `now - 0.0 < window` is true and the
        # FIRST alert would be swallowed as a "repeat".
        if last is not None and now - last < self._window_s:
            await self._inner.alert(origin, result, repeat=True)
            return
        await self._inner.alert(origin, result)
        self._last_alerted_at[entry] = now


class MultiAlertSink:
    """Fans an alert out to every configured sink, each guarded.

    One platform being down must not lose the other's alert. If every sink
    failed, the alert did not get out, and raising is what keeps the cooldown
    from silencing the next attempt.
    """

    def __init__(self, sinks: list[Any]) -> None:
        self._sinks = sinks

    async def alert(
        self, origin: Mapping[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        failures = 0
        for sink in self._sinks:
            try:
                await sink.alert(origin, result, repeat=repeat)
            except Exception:
                failures += 1
                logger.exception("alerts: one sink failed; continuing")
        if failures == len(self._sinks):
            raise RuntimeError(f"all {failures} alert sink(s) failed")


class CronOriginAlertSink:
    """Alerts only cron-origin failures.

    A Slack-origin job's failure already replies in its thread, where the
    requester is watching; alerting it to the channel too would duplicate.
    Cron-origin failures have no live thread — the entry's log is the only
    record — so those are the ones worth a heads-up.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def alert(
        self, origin: Mapping[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        if str(origin.get("kind") or "") != "cron":
            return
        await self._inner.alert(origin, result, repeat=repeat)


def build_alert_sink(env: Mapping[str, str], *, cron_only: bool = True) -> Any | None:
    """The configured alert sink, or None when no target is configured.

    Built from `env` once. A daemon uses `live_alert_sink` instead, which
    follows edits to the targets.
    """
    sink = _platform_sinks(env, cron_only)
    return None if sink is None else CooldownAlertSink(sink)


def _platform_sinks(env: Mapping[str, str], cron_only: bool) -> Any | None:
    """The Slack and Telegram sinks `env` configures, without the cooldown.

    Opt-in: with neither `slack.alert_target` nor `telegram.alert_target` set,
    nothing is built and failures stay where they always were (the entry's
    log). A target with no token is skipped with a warning rather than built
    broken — the doctor check names the same condition.

    `cron_only=False` is for a chat daemon alerting its own failures: those
    have no thread to reply into, so the cron-origin filter would drop them.
    """
    sinks: list[Any] = []
    channel = env.get("SLACK_ALERT_TARGET", "").strip()
    if channel:
        from claude_on_the_fly.checks import resolve_jobs_token

        _, token = resolve_jobs_token(env)
        if token:
            from slack_sdk.web.async_client import AsyncWebClient

            sinks.append(SlackAlertSink(AsyncWebClient(token=token), channel))
        else:
            logger.warning(
                "alerts: SLACK_ALERT_TARGET is set but no Slack token is; "
                "set JOBS_SLACK_TOKEN or SLACK_TOKEN"
            )
    chat = env.get("TELEGRAM_ALERT_TARGET", "").strip()
    if chat:
        token = env.get("TELEGRAM_BOT_TOKEN", "").strip()
        if token:
            sinks.append(
                TelegramAlertSink(
                    token, chat, httpx.AsyncClient(timeout=TELEGRAM_API_TIMEOUT_S)
                )
            )
        else:
            logger.warning(
                "alerts: TELEGRAM_ALERT_TARGET is set but TELEGRAM_BOT_TOKEN is not"
            )
    if not sinks:
        return None
    sink: Any = MultiAlertSink(sinks)
    if cron_only:
        sink = CronOriginAlertSink(sink)
    return sink


# What the platform sinks are built from. A change to any of them rebuilds the
# sinks at the next alert.
_ALERT_INPUTS = (
    "SLACK_ALERT_TARGET",
    "TELEGRAM_ALERT_TARGET",
    "TELEGRAM_BOT_TOKEN",
    "JOBS_SLACK_TOKEN",
    "SLACK_TOKEN",
)


class LiveAlertSink:
    """The platform sinks for the current alert settings, rebuilt on change.

    Each alert reads the settings. When the targets or their tokens differ
    from what the sinks were built with, the sinks are built again; with no
    target the alert is dropped. Built once per distinct input, not per
    alert, so a Slack thread a repeat replies under survives between alerts.
    """

    def __init__(
        self, cron_only: bool, environment: Callable[[], Mapping[str, str]]
    ) -> None:
        self._cron_only = cron_only
        self._environment = environment
        self._built_from: tuple[str, ...] | None = None
        self._inner: Any | None = None

    def _current(self) -> Any | None:
        env = self._environment()
        inputs = tuple(env.get(name, "").strip() for name in _ALERT_INPUTS)
        if inputs != self._built_from:
            self._built_from = inputs
            self._inner = _platform_sinks(env, self._cron_only)
        return self._inner

    async def alert(
        self, origin: Mapping[str, Any], result: Result, *, repeat: bool = False
    ) -> None:
        previous = origin.get("previous_alert_targets")
        if isinstance(previous, Mapping) and previous:
            await self._alert_moved(previous, origin, result)
            return
        inner = self._current()
        if inner is not None:
            await inner.alert(origin, result, repeat=repeat)

    async def _alert_moved(
        self, previous: Mapping[str, str], origin: Mapping[str, Any], result: Result
    ) -> None:
        """Send the report of an edit that moved or cleared an alert target.

        The old targets hear it first, because the edit must not decide alone
        who is told. One that cannot be reached is named in the alert to the
        current target. It does not make the alert fail: an old target is often
        gone for good, and the caller would send the same alert every minute.
        Raises only when a configured sink exists and none took the alert.
        """
        old = {name: self._old_sink(name, target) for name, target in previous.items()}
        current = self._current()
        if current is None and not any(old.values()):
            return
        missed = [
            name
            for name, sink in old.items()
            if not await self._delivered(sink, origin, result)
        ]
        if missed:
            note = f"The old alert target got no copy: {', '.join(missed)}."
            result = replace(result, text=f"{note} {result.text}")
        reached = await self._delivered(current, origin, result)
        if not reached and len(missed) == len(old):
            raise RuntimeError("no old or current alert target took the alert")

    def _old_sink(self, name: str, target: str) -> Any | None:
        """A sink for one replaced target, or None when its token is gone."""
        env = {
            key: value
            for key, value in self._environment().items()
            if key not in ("SLACK_ALERT_TARGET", "TELEGRAM_ALERT_TARGET")
        }
        return _platform_sinks({**env, name: target}, self._cron_only)

    async def _delivered(
        self, sink: Any | None, origin: Mapping[str, Any], result: Result
    ) -> bool:
        if sink is None:
            return False
        try:
            await sink.alert(origin, result)
        except Exception:
            logger.exception("alerts: one target of a moved alert failed")
            return False
        return True


def live_alert_sink(
    *,
    cron_only: bool,
    environment: Callable[[], Mapping[str, str]] | None = None,
) -> Any:
    """A daemon's alert sink: follows edits to the alert targets.

    Typed `Any` like `build_alert_sink`: the cooldown decides `repeat` itself,
    so its `alert` takes no `repeat` argument and does not match `AlertSink`.

    The cooldown wraps the live part, so its per-entry memory survives a
    target change. Never None: with no target configured the alert is
    dropped inside, and setting one later applies to the next alert.
    """
    if environment is None:
        from claude_on_the_fly import settings

        environment = settings.environment
    return CooldownAlertSink(LiveAlertSink(cron_only, environment))

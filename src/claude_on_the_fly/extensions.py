"""Per-subsystem extension hooks.

A deployment that needs behaviour cotf does not ship (a review step before a reply
goes out, a wrapper around job delivery) used to have one option: patch the core
files and carry the patch across every upgrade. These hooks are the alternative.

Each subsystem owns a small protocol and a config key, and versions it on its own.
A new subsystem adds a key; it never widens another subsystem's protocol, so a hook
written for one cannot break when another changes.

| Key                           | Protocol         | Failure policy                     |
|-------------------------------|------------------|------------------------------------|
| `extensions.intake`           | `IntakeHook`     | closed: the error reaches the turn |
| `extensions.recovery`         | `RecoveryHook`   | open: logged, that hook skipped    |
| `extensions.jobs`             | `JobsHook`       | open: logged, that hook skipped    |
| `extensions.slack_suggestion` | `SuggestionHook` | closed: the press is refused       |
| `extensions.slack_route`      | `SlackRouteHook` | closed: the error reaches the turn |
| `extensions.slack_event`      | `SlackEventHook` | closed: the error fails the event  |

Every kind also takes an optional lifecycle, `on_start()` and `on_stop()`, sync or
async. A start that raises stops startup; a stop that raises is logged and the
other hooks still stop. `on_stop` can run more than once, so it must be idempotent.

Closed where a skipped hook could send something the hook exists to stop (an
unreviewed reply); open where a broken hook must not stop the daemon.

Hooks load from `config.yaml` as `module:attribute` import paths, in config order.
There is no auto-discovery: code runs because the operator named it. An attribute
that is callable is called once with an `ExtensionContext` (a class is the usual
case); anything else is used as it is. Every method is optional, and a hook that
declares `api_version` must be one its subsystem still accepts (`Kind.oldest` up
to `Kind.version`) or loading refuses. A version adds only optional methods, so an
older hook keeps working; a newer one refuses to load on a build that would
silently skip the methods it relies on.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from claude_on_the_fly import settings

logger = logging.getLogger(__name__)


class ExtensionError(RuntimeError):
    """A configured hook cannot be loaded. Startup refuses rather than run without it."""


@dataclass(frozen=True)
class Kind:
    """One subsystem's hook list: its config key, env name, and protocol versions.

    `version` is the newest protocol this build calls; `oldest` the oldest it
    still accepts. Zero means "same as `version`".
    """

    key: str
    env: str
    version: int
    oldest: int = 0

    @property
    def accepted(self) -> range:
        return range(self.oldest or self.version, self.version + 1)

    @property
    def path(self) -> str:
        return f"extensions.{self.key}"


# Version 2 of the first four adds the lifecycle; intake 2 also adds
# `after_record` and `prompt_suffix`.
INTAKE = Kind("intake", "COTF_EXTENSIONS_INTAKE", 2, oldest=1)
RECOVERY = Kind("recovery", "COTF_EXTENSIONS_RECOVERY", 2, oldest=1)
JOBS = Kind("jobs", "COTF_EXTENSIONS_JOBS", 2, oldest=1)
SLACK_SUGGESTION = Kind(
    "slack_suggestion", "COTF_EXTENSIONS_SLACK_SUGGESTION", 2, oldest=1
)
SLACK_ROUTE = Kind("slack_route", "COTF_EXTENSIONS_SLACK_ROUTE", 1)
SLACK_EVENT = Kind("slack_event", "COTF_EXTENSIONS_SLACK_EVENT", 1)


@dataclass(frozen=True)
class ExtensionContext:
    """What a hook factory is given. `frontend` is None outside a chat daemon."""

    platform: str
    frontend: Any = None


@dataclass(frozen=True)
class SuggestionPress:
    """A suggestion-button press, after its thread is registered and before the
    press ledger records it."""

    chat_id: int
    channel: str
    message_ts: str
    block_id: str
    sender_id: str
    body: dict


def _nothing() -> None:
    return None


@dataclass(frozen=True)
class SlackEvent:
    """One Slack message event, offered to `slack_event` hooks at a fixed stage.

    `received`: the team is checked and the bot identity resolved; nothing else
    has run, so no sender gate has either. `parsed`: own posts, untrusted bots,
    subtypes and duplicates are gone, and the sender, text and forwards are read;
    the allowlist and mention gates have not run. `admitted`: every gate has
    passed and the message is about to become a turn.

    `mark_processed` records the event in the dedupe ledger and the catch-up
    watermark, as the frontend does for a message it handled. A hook that
    handles an event calls it unless the event must stay replayable.
    """

    stage: str
    event: dict
    channel: str
    ts: str
    thread_ts: str = ""
    channel_type: str = ""
    bot_id: str = ""
    sender_id: str = ""
    is_trusted_bot: bool = False
    text: str = ""
    extra_content: str = ""
    has_forwards: bool = False
    mark_processed: Callable[[], None] = _nothing


class IntakeHook(Protocol):
    """Chat intake, version 2 (version 1 hooks still load).

    `claim`: a True answer means the message skips the pre-turn housekeeping (idle
    compaction) and is queued as it is. The first hook to answer True owns it.

    `dispatch`: called before the agent runs, for every queued non-compaction turn.
    None means "not mine" and the agent runs. "pending" means the hook took the turn
    and keeps its journal entry; "done" means it took the turn and finished it.

    `cancel`: the journal turn ids the hook stopped for this chat; each is forgotten.

    `on_failure`: a queued turn raised. Return True to own the outcome; the generic
    park-and-retire is then skipped. `park()` parks the entry, True on success.

    Version 2. `after_record`: the journal entry was just written; raise to refuse
    the message before it is queued. `prompt_suffix`: text appended to the agent
    prompt of a turn that runs, after every hook declined `dispatch`.
    """

    def claim(self, chat_id: int, text: str, route: dict) -> bool: ...
    async def dispatch(
        self, chat_id: int, turn: Any, route: dict | None
    ) -> str | None: ...
    def cancel(self, chat_id: int) -> Iterable[str]: ...
    async def on_failure(
        self, entry: Any, exc: BaseException, park: Callable[[], bool]
    ) -> bool: ...
    def after_record(self, entry: Any) -> None: ...
    def prompt_suffix(self, turn_id: str) -> str: ...


class RecoveryHook(Protocol):
    """Restart recovery, version 1.

    `owned`: journal turn ids the hook will resume itself; the generic replay
    leaves them alone. `resume` runs once at startup and `tick` on the idle loop.
    `replay(entry)` hands one entry back to the generic replay path.
    """

    def owned(self) -> set[str]: ...
    async def resume(self, journal: Any, replay: Callable[[Any], Any]) -> None: ...
    async def tick(
        self, journal: Any, replay: Callable[[Any], Any], busy: set[int]
    ) -> None: ...


class JobsHook(Protocol):
    """The jobs worker, version 1: wrap the runner and the notifier once."""

    def wrap(self, runner: Any, notifier: Any) -> tuple[Any, Any]: ...


class SuggestionHook(Protocol):
    """Slack suggestion presses, version 2: False refuses the press."""

    async def before_record(self, press: SuggestionPress) -> bool: ...


class SlackRouteHook(Protocol):
    """Per-turn Slack route data, version 1.

    `record`: a message became a pending turn; `source` is the original event,
    before any routing rewrite. `annotate`: `route_for` is building the journal
    route of that turn; add keys to `route`. `restore`: a journaled route is being
    re-registered after a restart; True suppresses the reply, and raising refuses
    the restore. `forget`: the session's state is being dropped.
    """

    def record(
        self, chat_id: int, source: dict, *, has_forwards: bool, reply_suppressed: bool
    ) -> None: ...
    def annotate(self, chat_id: int, message_ts: str, route: dict) -> None: ...
    def restore(
        self, chat_id: int, channel: str, message_ts: str, route: dict
    ) -> bool: ...
    def forget(self, chat_id: int) -> None: ...


class SlackEventHook(Protocol):
    """Slack message events, version 1: True means the hook handled the event
    and normal ingest stops there. See `SlackEvent` for the stages."""

    async def pre_dispatch(self, event: SlackEvent) -> bool: ...


class Lifecycle(Protocol):
    """Optional on every kind. Either method may be sync or async."""

    def on_start(self) -> Any: ...
    def on_stop(self) -> Any: ...


@dataclass(frozen=True)
class Hooks:
    """The loaded hooks of one subsystem, and the policy for calling them."""

    items: tuple[Any, ...] = ()

    @property
    def empty(self) -> bool:
        return not self.items

    def _with(self, method: str) -> list[tuple[Any, Callable[..., Any]]]:
        found = ((hook, getattr(hook, method, None)) for hook in self.items)
        return [(hook, call) for hook, call in found if call is not None]

    # Intake: closed. An exception propagates to the turn that caused it.
    def claim(self, chat_id: int, text: str, route: dict) -> bool:
        return any(call(chat_id, text, route) for _, call in self._with("claim"))

    async def dispatch(self, chat_id: int, turn: Any, route: dict | None) -> str | None:
        for _, call in self._with("dispatch"):
            result = await call(chat_id, turn, route)
            if result is not None:
                return result
        return None

    def cancel(self, chat_id: int) -> list[str]:
        return [ident for _, call in self._with("cancel") for ident in call(chat_id)]

    async def on_failure(
        self, entry: Any, exc: BaseException, park: Callable[[], bool]
    ) -> bool:
        for hook, call in self._with("on_failure"):
            try:
                if await call(entry, exc, park):
                    return True
            except Exception:
                # Closed means kept: the hook may already have written something
                # for this turn, so a generic retry or notice is the wrong default.
                logger.exception("extensions: %r on_failure raised", hook)
                return True
        return False

    # Recovery and jobs: open. One broken hook is logged and the rest still run.
    def owned(self) -> set[str]:
        owned: set[str] = set()
        for hook, call in self._with("owned"):
            try:
                owned |= set(call())
            except Exception:
                logger.exception("extensions: %r owned() raised", hook)
        return owned

    async def resume(self, journal: Any, replay: Callable[[Any], Any]) -> None:
        for hook, call in self._with("resume"):
            try:
                await call(journal, replay)
            except Exception:
                logger.exception("extensions: %r resume raised", hook)

    async def tick(
        self, journal: Any, replay: Callable[[Any], Any], busy: set[int]
    ) -> None:
        for hook, call in self._with("tick"):
            try:
                await call(journal, replay, busy)
            except Exception:
                logger.exception("extensions: %r tick raised", hook)

    def wrap(self, runner: Any, notifier: Any) -> tuple[Any, Any]:
        for hook, call in self._with("wrap"):
            try:
                runner, notifier = call(runner, notifier)
            except Exception:
                logger.exception("extensions: %r wrap raised", hook)
        return runner, notifier

    def after_record(self, entry: Any) -> None:
        for _, call in self._with("after_record"):
            call(entry)

    def prompt_suffix(self, turn_id: str) -> str:
        return "".join(call(turn_id) for _, call in self._with("prompt_suffix"))

    # Suggestion: closed. Every hook must admit the press.
    async def before_record(self, press: Any) -> bool:
        for hook, call in self._with("before_record"):
            try:
                if not await call(press):
                    return False
            except Exception as exc:
                logger.warning("extensions: %r refused a press: %s", hook, exc)
                return False
        return True

    # Slack route: closed. An exception reaches the code that routes the turn.
    def record(
        self, chat_id: int, source: dict, *, has_forwards: bool, reply_suppressed: bool
    ) -> None:
        for _, call in self._with("record"):
            call(
                chat_id,
                source,
                has_forwards=has_forwards,
                reply_suppressed=reply_suppressed,
            )

    def annotate(self, chat_id: int, message_ts: str, route: dict) -> None:
        for _, call in self._with("annotate"):
            call(chat_id, message_ts, route)

    def restore(self, chat_id: int, channel: str, message_ts: str, route: dict) -> bool:
        # Every hook runs: each may refuse, and any one may suppress the reply.
        answers = [
            call(chat_id, channel, message_ts, route)
            for _, call in self._with("restore")
        ]
        return any(answers)

    def forget(self, chat_id: int) -> None:
        for _, call in self._with("forget"):
            call(chat_id)

    # Slack event: closed. The first hook that handles the event owns it.
    async def pre_dispatch(self, event: SlackEvent) -> bool:
        for _, call in self._with("pre_dispatch"):
            if await call(event):
                return True
        return False

    # Lifecycle, on every kind.
    async def start(self) -> None:
        for hook, call in self._with("on_start"):
            try:
                result = call()
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:
                raise ExtensionError(f"{hook!r} on_start failed: {exc}") from exc

    async def stop(self) -> None:
        for hook, call in self._with("on_stop"):
            try:
                result = call()
                if inspect.isawaitable(result):
                    await result
            except Exception:
                logger.exception("extensions: %r on_stop raised", hook)


def _resolve(kind: Kind, path: str) -> Any:
    module_name, sep, attribute = path.partition(":")
    if not sep or not module_name or not attribute:
        raise ExtensionError(f"{kind.path}: {path!r} is not 'module:attribute'")
    try:
        return getattr(importlib.import_module(module_name), attribute)
    except (ImportError, AttributeError) as exc:
        raise ExtensionError(f"{kind.path}: cannot load {path!r}: {exc}") from exc


def load(kind: Kind, context: ExtensionContext) -> Hooks:
    """The hooks configured for `kind`, built in config order."""
    paths = [p.strip() for p in settings.get(kind.env, "").split(",") if p.strip()]
    items = []
    for path in paths:
        target = _resolve(kind, path)
        hook = target(context) if callable(target) else target
        version = getattr(hook, "api_version", kind.version)
        if version not in kind.accepted:
            raise ExtensionError(
                f"{kind.path}: {path!r} targets version {version}, "
                f"this build supports {kind.accepted.start} to {kind.version}"
            )
        items.append(hook)
    return Hooks(tuple(items))

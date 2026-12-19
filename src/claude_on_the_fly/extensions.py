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

Closed where a skipped hook could send something the hook exists to stop (an
unreviewed reply); open where a broken hook must not stop the daemon.

Hooks load from `config.yaml` as `module:attribute` import paths, in config order.
There is no auto-discovery: code runs because the operator named it. An attribute
that is callable is called once with an `ExtensionContext` (a class is the usual
case); anything else is used as it is. Every method is optional, and a hook that
declares `api_version` must match its subsystem's version or loading refuses.
"""

from __future__ import annotations

import importlib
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
    """One subsystem's hook list: its config key, env name, and protocol version."""

    key: str
    env: str
    version: int

    @property
    def path(self) -> str:
        return f"extensions.{self.key}"


INTAKE = Kind("intake", "COTF_EXTENSIONS_INTAKE", 1)
RECOVERY = Kind("recovery", "COTF_EXTENSIONS_RECOVERY", 1)
JOBS = Kind("jobs", "COTF_EXTENSIONS_JOBS", 1)
SLACK_SUGGESTION = Kind("slack_suggestion", "COTF_EXTENSIONS_SLACK_SUGGESTION", 1)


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


class IntakeHook(Protocol):
    """Chat intake, version 1.

    `claim`: a True answer means the message skips the pre-turn housekeeping (idle
    compaction) and is queued as it is. The first hook to answer True owns it.

    `dispatch`: called before the agent runs, for every queued non-compaction turn.
    None means "not mine" and the agent runs. "pending" means the hook took the turn
    and keeps its journal entry; "done" means it took the turn and finished it.

    `cancel`: the journal turn ids the hook stopped for this chat; each is forgotten.

    `on_failure`: a queued turn raised. Return True to own the outcome; the generic
    park-and-retire is then skipped. `park()` parks the entry, True on success.
    """

    def claim(self, chat_id: int, text: str, route: dict) -> bool: ...
    async def dispatch(
        self, chat_id: int, turn: Any, route: dict | None
    ) -> str | None: ...
    def cancel(self, chat_id: int) -> Iterable[str]: ...
    async def on_failure(
        self, entry: Any, exc: BaseException, park: Callable[[], bool]
    ) -> bool: ...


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
    """Slack suggestion presses, version 1: False refuses the press."""

    async def before_record(self, press: SuggestionPress) -> bool: ...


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
        if version != kind.version:
            raise ExtensionError(
                f"{kind.path}: {path!r} targets version {version}, "
                f"this build supports {kind.version}"
            )
        items.append(hook)
    return Hooks(tuple(items))

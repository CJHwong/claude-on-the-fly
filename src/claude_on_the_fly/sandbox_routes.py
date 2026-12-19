"""Resolve a sandbox mode from trusted frontend and scheduler metadata.

The job queue already preserves a Slack channel or cron definition name.
Consult that identity at dispatch, never a prompt, tracker item or thread label.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field

from claude_on_the_fly import settings
from claude_on_the_fly.sandbox_profiles import Profile, profiles


@dataclass(frozen=True)
class Turn:
    mode: str | None
    urls: dict[str, str]
    shell: bool
    target: tuple[str, str] | None
    profile: Profile | None
    stack: contextlib.ExitStack = field(default_factory=contextlib.ExitStack)
    scoped_urls: dict[str, str] = field(default_factory=dict)


_turn: ContextVar[Turn | None] = ContextVar("sandbox_route", default=None)


@contextlib.contextmanager
def use(
    mode: str | None,
    urls: dict[str, str] | None = None,
    *,
    shell: bool = False,
    target: tuple[str, str] | None = None,
) -> Iterator[dict[str, str]]:
    """Keep the selected boundary and credential routes on this task."""
    if mode is None and target is None:
        yield {}
        return
    profile = policy().selected.get(target) if target else None
    if profile and mode != "jail":
        from claude_on_the_fly.sandbox import SandboxModeError

        raise SandboxModeError("sandbox profiles require jail mode")
    scope = Turn(
        mode, {} if mode == "off" or urls is None else urls, shell, target, profile
    )
    token = _turn.set(scope)
    try:
        yield scope.urls
    finally:
        _turn.reset(token)
        scope.stack.close()


def turn() -> Turn | None:
    return _turn.get()


def profile() -> Profile | None:
    t = turn()
    return t.profile if t else None


def target_for(origin: Mapping[str, object]) -> tuple[str, str]:
    if origin.get("kind") == "cron":
        return "job", str(origin.get("entry", ""))
    return "slack", str(origin.get("channel", ""))


def current() -> str | None:
    scope = _turn.get()
    return scope.mode if scope else None


def is_shell() -> bool:
    turn = _turn.get()
    return turn is not None and turn.shell


def urls() -> dict[str, str]:
    scope = _turn.get()
    if scope and scope.urls:
        from claude_on_the_fly.broker import scoped_url

        if scope.profile:
            return {
                key: value
                for key, url in scope.urls.items()
                if (value := scoped_url(url))
            }
        # Non-profile turns still get per-turn revocable broker tokens.
        # A URL that cannot be scoped -- no live broker listener for its
        # port, a route this turn is not granted -- is dropped, never
        # passed through unscoped: the unscoped form is the daemon-wide
        # capability, and handing it to a turn because scoping failed is
        # the fallback this function exists to prevent.
        return {
            key: value for key, url in scope.urls.items() if (value := scoped_url(url))
        }
    return scope.urls if scope else {}


def _mode(value: object, where: str) -> str:
    from claude_on_the_fly.sandbox import SandboxModeError

    # PyYAML's unquoted off is False.
    if value is False:
        return "off"
    if isinstance(value, str) and value.strip().lower() in ("off", "env", "jail"):
        return value.strip().lower()
    raise SandboxModeError(f"{where} must be off, env or jail")


def _block(name: str, keys: set[str]) -> dict:
    from claude_on_the_fly.sandbox import SandboxModeError

    data = settings.startup_value("sandbox." + name, {})
    if not isinstance(data, dict) or data.keys() - keys:
        raise SandboxModeError(
            f"sandbox.{name} must be a mapping with keys {', '.join(sorted(keys))}"
        )
    return data


def _rules(
    block: dict,
    key: str,
    where: str,
    available: dict[str, Profile],
    selected: dict[tuple[str, str], Profile],
) -> dict[str, str]:
    from claude_on_the_fly.sandbox import SandboxModeError

    table = block.get(key, {})
    if not isinstance(table, dict):
        raise SandboxModeError(f"{where} must map identifiers to modes")
    rules = {}
    for raw, value in table.items():
        if isinstance(raw, int) and not isinstance(raw, bool) and key == "telegram":
            raw = str(raw)
        if (
            not isinstance(raw, str)
            or not raw.strip()
            or raw != raw.strip()
            or raw in rules
        ):
            raise SandboxModeError(f"{where}: use unique, nonempty exact identifiers")
        if isinstance(value, dict):
            name = value.get("profile")
            if (
                value.keys() != {"mode", "profile"}
                or not isinstance(name, str)
                or name not in available
                or value.get("mode") != "jail"
            ):
                raise SandboxModeError(
                    f"{where}.{raw} requires mode jail and a defined sandbox profile"
                )
            selected[("job" if key == "jobs" else key, raw)] = available[name]
            value = value["mode"]
        rules[raw] = _mode(value, f"{where}.{raw}")
    return rules


def _strongest(*modes: str | None) -> str | None:
    return max(modes, key=(None, "off", "env", "jail").index)


@dataclass(frozen=True)
class Policy:
    chat_default: str | None
    channels: dict[str, dict[str, str]]
    scheduled_default: str | None
    jobs: dict[str, str]
    shell_default: str | None
    selected: dict[tuple[str, str], Profile] = field(default_factory=dict)

    def chat(self, platform: str, channel: str) -> str | None:
        return self.channels.get(platform, {}).get(channel, self.chat_default)

    def scheduled(self, entry: str) -> str | None:
        return self.jobs.get(entry, self.scheduled_default)

    def shell(self, entry: str) -> str | None:
        return self.jobs.get(entry, self.shell_default)

    def job(self, origin: Mapping[str, object]) -> str | None:
        if origin.get("kind") == "cron":
            return self.scheduled(str(origin.get("entry", "")))
        return self.chat("slack", str(origin.get("channel", "")))

    def chat_mode(self, platform: str) -> str | None:
        return _strongest(self.chat_default, *self.channels.get(platform, {}).values())

    def worker_mode(self) -> str | None:
        return _strongest(
            self.chat_mode("slack"), self.scheduled_default, *self.jobs.values()
        )

    def shell_mode(self) -> str | None:
        return _strongest(self.shell_default, *self.jobs.values())


def policy() -> Policy:
    from claude_on_the_fly import sandbox

    chat = _block("chat", {"mode", "slack", "telegram"})
    scheduled = _block("scheduler", {"mode", "jobs"})
    base = sandbox.default_mode() if chat or scheduled else None
    chat_mode = _mode(chat["mode"], "sandbox.chat.mode") if "mode" in chat else base
    shell = (
        _mode(scheduled["mode"], "sandbox.scheduler.mode")
        if "mode" in scheduled
        else None
    )
    available = profiles()
    selected = {}
    return Policy(
        chat_mode,
        {
            k: _rules(chat, k, "sandbox.chat." + k, available, selected)
            for k in ("slack", "telegram")
        },
        shell or base,
        _rules(scheduled, "jobs", "sandbox.scheduler.jobs", available, selected),
        shell,
        selected,
    )

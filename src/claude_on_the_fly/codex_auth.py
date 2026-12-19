"""codex's ChatGPT login, held by the daemon instead of the agent.

A codex turn signed in with ChatGPT reads `auth.json` for its bearer token, so a
jailed turn used to hold the operator's refresh token: a credential that renews
itself and outlives the turn. With `agent.codex.chatgpt_via_broker` on, the
credential broker owns the file. The turn talks to a custom model provider on
the broker's loopback port, the broker adds the real `Authorization` and
`ChatGPT-Account-Id` headers on the upstream leg, and the jail hides the file.

The broker is then the one regular refresher. The file stays where codex keeps
it because the operator still runs `codex` by hand on the same machine. Their
run may refresh too, so the file is read again on every request (cached by its
stat), a refresh happens under a file lock that the chat daemon and the jobs
worker share, and a refused refresh re-reads the file before it counts as a
failure: a changed file means another process won the race.

Measured against the live token endpoint: a refresh answers 200 with a new
access, id and refresh token, the refresh token rotates on every call, and
codex keeps working with the tokens written back. A second refresh 17 seconds
later also succeeded, so the `earliest_refresh_at` hint the endpoint returns
(nine days out) is advisory. A refresh token that a hand-run codex had spent
seconds earlier was also accepted, so a lost race does not always end in a
refusal; codex's own source treats reuse as an error, which is the case the
re-read covers.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import fcntl
import hashlib
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from claude_on_the_fly import sandbox_routes, settings

logger = logging.getLogger(__name__)

SETTING = "COTF_CODEX_CHATGPT_VIA_BROKER"
# Published by the broker once the route serves. A `*_BASE_URL` name on purpose:
# the jail derives its loopback allow from those, and the codex backend and the
# jail both key on this variable, so they cannot disagree about whether a turn
# is brokered.
BASE_URL_ENV = "COTF_CHATGPT_BASE_URL"
ROUTE_PREFIX = "/chatgpt"
UPSTREAM = "https://chatgpt.com"
# What codex 0.156 sends to a custom provider plus `chatgpt_base_url`, measured
# through the route. With auth.json hidden (the jail on) it makes the first two
# calls only. With auth.json visible (the jail off) it also makes the rest, and
# they are allowed so that stage behaves like codex does without the broker.
# A jailed turn can reach them too, with the operator's login: plugin lists,
# user settings, and analytics posts. `ps/mcp` is ChatGPT's apps and connectors
# endpoint, which codex's MCP client polls when plugins are on. A refusal there
# asks the operator again every few seconds for the whole run.
ALLOWED_TAILS = frozenset(
    {
        "backend-api/codex/responses",
        "backend-api/plugins/featured",
        "backend-api/codex/models",
        "backend-api/codex/analytics-events/events",
        "backend-api/ps/plugins/installed",
        "backend-api/ps/plugins/list",
        "backend-api/ps/plugins/suggested/codex",
        "backend-api/ps/mcp",
        "backend-api/wham/settings/user",
    }
)
ALLOWED_METHODS = frozenset({"GET", "POST"})
# Exact METHOD+tail pairs, tightening the methods x tails cross product
# (which granted e.g. GET on the responses endpoint and POST on the
# models list -- combinations nobody measured). The two always-needed
# calls are measured (POST responses, GET plugins/featured; see
# docs/agent/broker.md). The rest follow each endpoint's semantics:
# analytics is a post, models is a read, and the ps/* plugin/MCP
# endpoints plus wham/settings keep GET+POST because their exact verb
# split was not measured and refusing a normal codex call is the worse
# failure -- DELETE/PUT/PATCH are refused everywhere regardless.
ALLOWED_OPERATIONS = frozenset(
    {
        "POST backend-api/codex/responses",
        "GET backend-api/plugins/featured",
        "GET backend-api/codex/models",
        "POST backend-api/codex/analytics-events/events",
        "GET backend-api/ps/plugins/installed",
        "POST backend-api/ps/plugins/installed",
        "GET backend-api/ps/plugins/list",
        "POST backend-api/ps/plugins/list",
        "GET backend-api/ps/plugins/suggested/codex",
        "POST backend-api/ps/plugins/suggested/codex",
        "GET backend-api/ps/mcp",
        "POST backend-api/ps/mcp",
        "GET backend-api/wham/settings/user",
        "POST backend-api/wham/settings/user",
    }
)
# The one query key codex is known to send (the models list is
# version-gated). Any other key is a scope miss: a query string can
# widen a scoped call past the tail check, so the route carries none
# beyond this.
ALLOWED_QUERY_KEYS = frozenset({"client_version"})

# codex's own values, from codex-rs/login/src/auth/manager.rs.
REFRESH_URL = "https://auth.openai.com/oauth/token"
CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
# A day earlier than codex's own eight, so the operator's hand-run codex rarely
# races the broker for the refresh token, which codex treats as single-use.
REFRESH_AFTER = datetime.timedelta(days=7)
EXPIRY_MARGIN = datetime.timedelta(minutes=5)
_TIMEOUT_SECONDS = 30
_TRUTHY = {"1", "true", "yes", "on"}

Post = Callable[[dict[str, str]], dict[str, Any]]
_account_urls: dict[str, tuple[str, ChatGPTLogin]] = {}


class RefreshRejected(Exception):
    """The token endpoint answered with an error status."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(f"token refresh rejected: {status} {code}")
        self.status = status
        self.code = code


def enabled() -> bool:
    """Whether the operator asked for the brokered login. Off by default."""
    return (
        sandbox_routes.current() != "off"
        and settings.get(SETTING).strip().lower() in _TRUTHY
    )


def published_url() -> str | None:
    """The broker URL codex should use, or None when no broker serves the route."""
    from claude_on_the_fly import accounts

    if sandbox_routes.current() == "off":
        return None
    account = accounts.current()
    if account is not None:
        if account.backend != "codex" or account.mode == "ollama":
            return None
        published = _account_urls.get(account.name)
        if published is not None:
            url, login = published
            from claude_on_the_fly.broker import scoped_url

            selected = scoped_url(url)
            if selected and login is not None:
                # Privsep: login is None -- the ChatGPTLogin object and
                # its auth.json live in brokerd, which checks/refreshes
                # per request. Legacy keeps the frontend-side check.
                login.check()
            return selected
        if enabled():
            raise RuntimeError(
                f"No Codex broker route for account {account.name!r}; restart the daemon"
            )
        return None
    # No daemon-environment fallback: os.environ's copy is the daemon-wide
    # capability template, and returning it unscoped handed a turn a token
    # that outlives it. The per-turn scoped form arrives via
    # sandbox_routes.urls(); outside a turn there is nothing to publish.
    return sandbox_routes.urls().get(BASE_URL_ENV)


def provider_args(base_url: str) -> list[str]:
    """`-c` overrides that send codex's model and ChatGPT calls to the broker.

    `requires_openai_auth=false` because the broker, not codex, supplies the
    bearer. Measured with no `auth.json` visible: a turn, a tool call and a
    resume all completed, and codex made one side call instead of about fifty.
    The built-in `openai` provider cannot be pointed here, because codex refuses
    a plain-HTTP ChatGPT origin for it.
    """
    root = base_url.rstrip("/")
    provider = (
        'model_providers.cotf={name="cotf",'
        f'base_url="{root}/backend-api/codex",'
        'wire_api="responses",requires_openai_auth=false}'
    )
    return [
        "-c",
        provider,
        "-c",
        "model_provider=cotf",
        "-c",
        f'chatgpt_base_url="{root}/backend-api/"',
    ]


def _claims(jwt: str) -> dict[str, Any]:
    """A JWT's payload, unverified. Only its timestamps are read."""
    try:
        part = jwt.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
    except (IndexError, ValueError):
        return {}


def _parse_time(value: object) -> datetime.datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def refresh_due(auth: Mapping[str, Any], now: datetime.datetime) -> bool:
    """Seven days since the last refresh, or the access token about to expire.

    A missing or unreadable `last_refresh` counts as due: codex treats it the
    same way, and a refresh is cheap next to a turn failing on a stale token.
    """
    last = _parse_time(auth.get("last_refresh"))
    if last is None or now - last >= REFRESH_AFTER:
        return True
    expiry = _claims(auth["tokens"].get("access_token", "")).get("exp")
    if not isinstance(expiry, int | float):
        return True
    return datetime.datetime.fromtimestamp(expiry, datetime.UTC) - now <= EXPIRY_MARGIN


def _post_refresh(body: dict[str, str]) -> dict[str, Any]:
    """POST one refresh to the token endpoint. Raises RefreshRejected on 4xx/5xx."""
    request = urllib.request.Request(
        REFRESH_URL,
        data=json.dumps(body).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=_TIMEOUT_SECONDS) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        raise RefreshRejected(error.code, _error_code(error.read())) from None


def _error_code(raw: bytes) -> str:
    """The endpoint's error code, never the body: an error body can echo input."""
    try:
        detail = json.loads(raw).get("error")
    except (ValueError, AttributeError):
        return "unreadable"
    if isinstance(detail, dict):
        return str(detail.get("code") or detail.get("type") or "unknown")
    return str(detail or "unknown")


class ChatGPTLogin:
    """The broker's view of `auth.json`: current headers, and refresh when due.

    A refresh runs in a worker thread, because the lock is a blocking `flock`
    and the refresh is a blocking HTTP call. Reading the cached file does not.
    """

    def __init__(self, path: Path, lock_path: Path, post: Post = _post_refresh) -> None:
        self._path = path
        self._lock_path = lock_path
        self._post = post
        self._cached: tuple[tuple[int, int], dict[str, Any]] | None = None
        # The refresh token a permanent failure was for. Not retried until the
        # file changes, so one expired login logs once instead of per request.
        self._failed_token: str | None = None
        self._guard = asyncio.Lock()

    def check(self) -> None:
        """Fail at startup when the file holds no ChatGPT login to broker.

        The operator opted in, so a missing login is a configuration error to
        report before serving, not a 401 to discover on the first turn.
        """
        tokens = self._read().get("tokens")
        if not isinstance(tokens, dict) or not all(
            tokens.get(name) for name in ("access_token", "refresh_token", "account_id")
        ):
            raise RuntimeError(
                f"agent.codex.chatgpt_via_broker is on but {self._path} holds no "
                "ChatGPT login; run `codex login` on this host first"
            )

    async def headers(self) -> dict[str, str]:
        """The two headers the upstream needs, refreshing first when due."""
        async with self._guard:
            await asyncio.to_thread(self._refresh_if, refresh_due)
        return self._headers_from(self._read())

    async def recover(self, sent: Mapping[str, str]) -> bool:
        """After an upstream 401: whether a retry now carries a different token.

        Another process may already have refreshed, in which case the file holds
        a new token and no refresh is spent. Otherwise the token that was just
        refused is refreshed whatever its age.
        """

        def refused(auth: Mapping[str, Any], _now: datetime.datetime) -> bool:
            return self._headers_from(auth) == dict(sent)

        async with self._guard:
            await asyncio.to_thread(self._refresh_if, refused)
        return self._headers_from(self._read()) != dict(sent)

    @staticmethod
    def _headers_from(auth: Mapping[str, Any]) -> dict[str, str]:
        tokens = auth["tokens"]
        return {
            "Authorization": f"Bearer {tokens['access_token']}",
            "ChatGPT-Account-Id": tokens["account_id"],
        }

    def _read(self) -> dict[str, Any]:
        """The file's content, re-read only when its stat changed.

        The file is rewritten in place (see `_write`), by this broker, by the
        other daemon's, or by a hand-run codex, so a read can land mid-write.
        The last good copy answers then; its token is at most one refresh old.
        """
        stat = self._path.stat()
        key = (stat.st_mtime_ns, stat.st_size)
        if self._cached is None or self._cached[0] != key:
            try:
                content = json.loads(self._path.read_text())
            except ValueError:
                if self._cached is None:
                    raise
                logger.debug(
                    "codex auth: %s is mid-write; using the last copy", self._path
                )
                return self._cached[1]
            self._cached = (key, content)
        return self._cached[1]

    def _refresh_if(
        self, needed: Callable[[Mapping[str, Any], datetime.datetime], bool]
    ) -> None:
        """Refresh under the shared lock when `needed` still holds after a re-read."""
        self._lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            current = self._read()
            refresh_token = current["tokens"]["refresh_token"]
            if refresh_token == self._failed_token or not needed(current, _now()):
                return
            try:
                answer = self._post(
                    {
                        "grant_type": "refresh_token",
                        "client_id": CLIENT_ID,
                        "refresh_token": refresh_token,
                    }
                )
            except RefreshRejected as error:
                self._rejected(error, refresh_token)
                return
            except (OSError, ValueError) as error:
                # Transient: the current access token may well still be valid, so
                # the request goes ahead with it and the next one tries again.
                logger.warning("codex auth: refresh failed, will retry: %s", error)
                return
            self._write(current, answer)

    def _rejected(self, error: RefreshRejected, refresh_token: str) -> None:
        # A refusal usually means the operator's own codex refreshed first with
        # the same token. The file then holds its new token and nothing failed.
        self._cached = None
        if self._read()["tokens"]["refresh_token"] != refresh_token:
            logger.info("codex auth: another process refreshed first; using its token")
            return
        self._failed_token = refresh_token
        logger.error(
            "codex auth: the ChatGPT login cannot be refreshed (%d %s). Codex turns "
            "will fail until the operator runs `codex login` on this host.",
            error.status,
            error.code,
        )

    def _write(self, current: dict[str, Any], answer: Mapping[str, Any]) -> None:
        """Rewrite the file in place with the new tokens.

        In place, not a temporary file renamed over it, because the Linux jail
        hides the file with a bind mount, and the kernel drops that mount in
        every namespace when the path is renamed over on the host. Measured with
        bubblewrap 0.11.1 on Linux 7.0: a jailed process read the new content one
        second after the rename. codex writes the same way (the inode survives
        its own refresh), so the only writer that could expose the file was this
        one. Every other field is kept, because codex owns the format.
        """
        updated = dict(current)
        tokens = dict(current["tokens"])
        for field in ("id_token", "access_token", "refresh_token"):
            if answer.get(field):
                tokens[field] = answer[field]
        updated["tokens"] = tokens
        updated["last_refresh"] = _now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        try:
            with open(self._path, "r+") as out:
                os.fchmod(out.fileno(), 0o600)
                out.write(json.dumps(updated, indent=2))
                out.truncate()
                out.flush()
                os.fsync(out.fileno())
        except OSError as error:
            # The old refresh token is spent, so dropping the answer would lose
            # the login. Serve the new tokens from memory, keyed to the file as it
            # stands, and say loudly that the file is now stale.
            stat = self._path.stat()
            self._cached = ((stat.st_mtime_ns, stat.st_size), updated)
            logger.error(
                "codex auth: refreshed but could not write %s (%s). This daemon "
                "keeps the new token in memory; a restart or a hand-run codex will "
                "need `codex login`.",
                self._path,
                error,
            )
            return
        self._cached = None
        self._failed_token = None
        logger.info("codex auth: refreshed the ChatGPT login")


def route(account: Any = None) -> Any:
    """The broker route serving the operator's ChatGPT login.

    With no named accounts, reject a missing default login at startup.
    Named accounts can remain unused, so check their login at selection.
    """
    from claude_on_the_fly import accounts, broker, envfile
    from claude_on_the_fly.agent import DATA_DIR

    home = envfile.codex_home() if account is None else account.source_home
    # Aliases that share a login also share its lock across daemon processes.
    digest = hashlib.sha256(str(home.resolve()).encode()).hexdigest()[:24]
    legacy_home = (
        envfile.codex_home(envfile.daemon_environment())
        if account is not None
        else home
    )
    lock = (
        "codex-auth.lock"
        if home.resolve() == legacy_home.resolve()
        else f"codex-auth-{digest}.lock"
    )
    login = ChatGPTLogin(home / "auth.json", DATA_DIR / "state" / lock)
    configured = accounts.all_accounts().values()
    if account is None and not any(item.backend == "codex" for item in configured):
        login.check()
    prefix = ROUTE_PREFIX if account is None else f"/chatgpt/accounts/{account.name}"
    return broker.Route(
        prefix=prefix,
        upstream=UPSTREAM,
        header="authorization",
        keychain_service="",
        base_url_env_var=BASE_URL_ENV if account is None else "",
        methods=ALLOWED_METHODS,
        allowed_tails=ALLOWED_TAILS,
        operations=ALLOWED_OPERATIONS,
        allowed_query_keys=ALLOWED_QUERY_KEYS,
        source=login,
        isolated=account is not None,
    )


def account_routes() -> list[Any]:
    """Create isolated account routes without requiring unused accounts to log in."""
    from claude_on_the_fly import accounts

    return [
        route(account)
        for account in accounts.all_accounts().values()
        if account.backend == "codex" and account.mode != "ollama"
    ]


def publish_account_urls(running_broker: Any) -> None:
    """Keep account capabilities in the daemon, outside the inherited environment.

    Stores the route *template*, never a minted per-turn URL: publish
    runs inside the startup turn context, so route_url() there would
    mint a token bound to that startup turn and revoked when it
    closes. In privsep mode the template is a placeholder and the
    login source is None (both live in brokerd); published_url scopes
    the template per real turn via scoped_url.
    """
    from claude_on_the_fly import accounts

    _account_urls.clear()
    if not enabled():
        return
    for account in accounts.all_accounts().values():
        prefix = f"/chatgpt/accounts/{account.name}"
        selected = running_broker._match(prefix)
        if selected is not None and selected.prefix == prefix:
            template = (
                getattr(running_broker, "_template", None)
                or running_broker._daemon_route_url
            )
            _account_urls[account.name] = (template(prefix), selected.source)

"""A broker route that lets a jailed turn use git with GitHub over HTTPS.

git runs inside the jail, where a repository's hooks and config can do no more
than the turn can. `url.<broker>.insteadOf` points its GitHub traffic at the
broker, which adds the login. Running git outside the jail instead would let a
repository the agent controls run its hooks there.

The route serves git's own smart HTTP calls, for the owners the operator listed.
GitHub's API and website are not reachable through it.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from claude_on_the_fly import settings

if TYPE_CHECKING:
    from claude_on_the_fly.broker import Route

logger = logging.getLogger(__name__)

OWNERS_SETTING = "COTF_BROKER_GIT_OWNERS"
BASE_URL_ENV = "COTF_GIT_GITHUB_BASE_URL"
PREFIX = "/git-github"
UPSTREAM = "https://github.com"

# Every spelling of a GitHub remote. All of them go over HTTPS to the broker.
_REMOTE_FORMS = (
    "https://github.com/",
    "git@github.com:",
    "ssh://git@github.com/",
)

# A full clone of a large repository passes the broker's default response limit.
MAX_RESPONSE_BYTES = 4 * 1024 * 1024 * 1024

# Files the jail refuses to write or read anywhere in a workspace, because the
# operator's own tools load them later, outside the jail. git fails a whole
# checkout on one of them, so a new clone leaves them out. They stay in the index:
# status is clean and a commit keeps them. A test checks this against the jail.
_CLONE_SKIPS = (
    # The macOS dotenv rule matches ".env" anywhere in a name: `default.env.json` too.
    "*.env*",
    ".mcp.json",
    ".pre-commit-config.yaml",
    ".pre-commit-config.yml",
    ".bashrc",
    ".zshrc",
    ".gitconfig",
    ".vscode",
    ".idea",
    ".codex",
    "**/.agents/skills",
    "**/.claude/settings*.json",
    "**/.claude/skills",
    "**/.claude/agents",
    "**/.claude/commands",
)
_CLONE_PATTERNS = "".join(["/*\n", *(f"!{name}\n" for name in _CLONE_SKIPS)])
# Hidden, so the shim sweep leaves it alone.
_TEMPLATE_NAME = ".git-template"

_LOGIN_SECONDS = 300.0
_COMMAND_SECONDS = 20.0

_SERVICES = frozenset({"git-upload-pack", "git-receive-pack"})
_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?")
_CALL = re.compile(
    r"(?P<owner>[A-Za-z0-9-]+)/(?!\.{1,2}/)[A-Za-z0-9._-]+/"
    r"(?P<action>info/refs|git-upload-pack|git-receive-pack)"
)


def owners() -> frozenset[str]:
    """The GitHub owners jailed git may reach, lower case. Empty turns it off."""
    names = {
        name.strip().lower()
        for name in settings.get(OWNERS_SETTING, "").split(",")
        if name.strip()
    }
    wrong = sorted(name for name in names if not _OWNER.fullmatch(name))
    if wrong:
        logger.error("broker: broker.git_owners ignores %s: not an owner name", wrong)
    return frozenset(names.difference(wrong))


class GitHubCalls:
    """Which requests are git talking to a repository of a listed owner."""

    def __init__(self, allowed: frozenset[str]) -> None:
        self._allowed = allowed

    def __call__(
        self, method: str, tail: str, query: Sequence[tuple[str, str]]
    ) -> bool:
        call = _CALL.fullmatch(tail)
        if call is None or call["owner"].lower() not in self._allowed:
            return False
        if call["action"] != "info/refs":
            return method == "POST" and not query
        if method != "GET" or len(query) != 1:
            return False
        key, service = query[0]
        return key == "service" and service in _SERVICES


class GitHubLogin:
    """The `gh` login of this host, as the header git's HTTPS remote expects."""

    def __init__(self) -> None:
        self._header: dict[str, str] = {}
        self._read_at = 0.0
        self._lock = asyncio.Lock()

    async def headers(self) -> dict[str, str]:
        async with self._lock:
            if self._header and time.monotonic() - self._read_at < _LOGIN_SECONDS:
                return dict(self._header)
            return await self._read()

    async def recover(self, sent: Mapping[str, str]) -> bool:
        async with self._lock:
            return await self._read() != dict(sent)

    async def _read(self) -> dict[str, str]:
        process = await asyncio.create_subprocess_exec(
            "gh",
            "auth",
            "token",
            "--hostname",
            "github.com",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            output, _ = await asyncio.wait_for(process.communicate(), _COMMAND_SECONDS)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
        token = output.decode().strip()
        if process.returncode or not token:
            raise RuntimeError("gh has no login for github.com on this host")
        login = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        self._header = {"Authorization": f"Basic {login}"}
        self._read_at = time.monotonic()
        return dict(self._header)


def routes() -> list[Route]:
    """The git route when the operator listed owners, else nothing."""
    from claude_on_the_fly.broker import Route

    allowed = owners()
    if not allowed:
        return []
    return [
        Route(
            prefix=PREFIX,
            upstream=UPSTREAM,
            header="",
            keychain_service="",
            base_url_env_var=BASE_URL_ENV,
            source=GitHubLogin(),
            isolated=True,
            permits=GitHubCalls(allowed),
            max_response_bytes=MAX_RESPONSE_BYTES,
        )
    ]


def _clone_template(readable: Path) -> Path:
    """The template new clones start from, written when absent or out of date."""
    template = readable / _TEMPLATE_NAME
    patterns = template / "info" / "sparse-checkout"
    if patterns.is_file() and patterns.read_text() == _CLONE_PATTERNS:
        return template
    patterns.parent.mkdir(parents=True, exist_ok=True)
    # Renamed into place: another daemon's turn may be cloning from it now.
    handle, written = tempfile.mkstemp(dir=patterns.parent)
    with os.fdopen(handle, "w") as output:
        output.write(_CLONE_PATTERNS)
    os.replace(written, patterns)
    return template


def git_environment(env: Mapping[str, str], readable: Path) -> dict[str, str]:
    """git settings that send GitHub remotes to the broker URL in `env`.

    Environment config leaves the user's git files alone and ends with the turn.
    A clone still records the GitHub address, because git stores the original.
    `readable` is a directory the jail can read and cannot write.
    """
    url = env.get(BASE_URL_ENV)
    if not url:
        return {}
    entries = [(f"url.{url.rstrip('/')}/.insteadOf", form) for form in _REMOTE_FORMS]
    entries += [
        ("init.templateDir", str(_clone_template(readable))),
        # No effect in a repository without a sparse-checkout file.
        ("core.sparseCheckout", "true"),
        # Tracking is written to .git/config, which the jail protects.
        ("branch.autoSetupMerge", "false"),
    ]
    settings_env = {"GIT_CONFIG_COUNT": str(len(entries))}
    for index, (key, value) in enumerate(entries):
        settings_env[f"GIT_CONFIG_KEY_{index}"] = key
        settings_env[f"GIT_CONFIG_VALUE_{index}"] = value
    # A refusal must be an error, not a password prompt nobody can answer.
    settings_env["GIT_TERMINAL_PROMPT"] = "0"
    return settings_env


def guidance() -> str:
    """What a jailed agent needs to know about git, or "" without the route."""
    allowed = owners()
    if not allowed:
        return ""
    return (
        "\n- git works with GitHub repositories of these owners: "
        f"{', '.join(sorted(allowed))}. Use plain `git clone`, `fetch` and `push` "
        "with the normal github.com address; no login is needed. A new clone "
        "leaves out files the sandbox protects, such as `.pre-commit-config.yaml`, "
        "`.env*` and `.claude/skills`. They are not deleted: read one with "
        "`git show HEAD:<path>`. Name the branch when you push or pull "
        "(`git push origin <branch>`), because upstream tracking cannot be saved."
    )

"""One reader for the environment a daemon actually runs with.

`DATA_DIR/.env` is only half of a deployment's environment. A daemon gets it
because `tui/supervisor.spawn` merges the file into the child; a process that
was not spawned that way sees whatever its shell exported and nothing else. Any
code that resolves a path from a variable an operator set in that file therefore
has to answer the same question the spawn path answers, or it looks at somewhere
the daemon never wrote.

That question used to be answered in `tui/supervisor`, which put it out of reach
of `transcript` and `checks` without those modules importing the TUI. It lives
here instead: no intra-package imports at module scope, so anything may use it.

**File wins on conflicts.** That is the spawn path's rule, and the readers here
exist to agree with the spawn path. It is deliberately the opposite of
`load_dotenv()`, which leaves an existing variable alone — a frontend calling
that at startup is choosing "the shell may override my file", while a viewer
asking "where did the daemon write" needs the file's answer or it is guessing.

**Precedence, in one place (J4; settings.py states the same order).** For a
supervised daemon child: `DATA_DIR/.env` over the supervisor's shell, then
`config.yaml`, then bundled defaults. For an in-process CLI that called
`load_into_process`: the shell over `.env`, then the same file order. A
legacy environment variable from either source still beats `config.yaml`
for a migrated setting, and an empty one for a security field is treated
as unset (settings J3). A key defined twice in `.env` is last-wins in the
parser, which is exactly how a stale token shadows the new one with no
diagnostic, so duplicates are named in a warning and by doctor.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values

logger = logging.getLogger(__name__)

# Parsed file contents, keyed by (path, mtime_ns, size, inode, ctime_ns) --
# inode+ctime (J17) catch a same-size atomic-rename replacement that
# preserved mtime. `dotenv_values` reparses on every call and the callers
# include per-frame TUI code, so cache the parse but never the merge: an
# environment variable set after the last read must still be visible on
# the next one.
_parsed: tuple[Path, tuple[int, int, int, int], dict[str, str]] | None = None
_DUPLICATES_WARNED: set[tuple[Path, tuple[int, int, int, int]]] = set()

_KEY_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def duplicate_keys(env_file: Path) -> list[str]:
    """Keys defined more than once in `env_file`, sorted (J4).

    Names only, never values. A line scan, not a parse: it must keep
    working on a file `dotenv_values` would read differently, and the
    question is only whether a name repeats. Commented lines do not count.
    """
    try:
        text = env_file.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    seen: set[str] = set()
    duplicates: set[str] = set()
    for line in text.splitlines():
        match = _KEY_LINE.match(line)
        if match is None:
            continue
        key = match.group(1)
        if key in seen:
            duplicates.add(key)
        seen.add(key)
    return sorted(duplicates)


def default_env_file() -> Path:
    """The operator's `.env`. Resolved per call so tests can redirect DATA_DIR."""
    from claude_on_the_fly.agent import DATA_DIR

    return DATA_DIR / ".env"


def _file_values(env_file: Path) -> dict[str, str]:
    global _parsed
    try:
        st = env_file.stat()
    except OSError:
        return {}
    stamp = (st.st_mtime_ns, st.st_size, st.st_ino, st.st_ctime_ns)
    cached = _parsed
    if cached is not None and cached[0] == env_file and cached[1] == stamp:
        return cached[2]
    values = {k: v for k, v in dotenv_values(env_file).items() if v is not None}
    _parsed = (env_file, stamp, values)
    duplicates = duplicate_keys(env_file)
    marker = (env_file, stamp)
    if duplicates and marker not in _DUPLICATES_WARNED:
        _DUPLICATES_WARNED.add(marker)
        logger.warning(
            "envfile: %s defines %s more than once; the last definition "
            "wins and the earlier one is dead text. Remove the stale line.",
            env_file,
            ", ".join(duplicates),
        )
    return values


def value_sources(env_file: Path | None) -> dict[str, str]:
    """Where each merged value came from: ``".env"`` or ``"shell"`` (J4).

    Names only, for doctor's precedence row; values never leave here.
    """
    sources = {key: "shell" for key in os.environ}
    if env_file is not None and env_file.is_file():
        for key in _file_values(env_file):
            sources[key] = ".env"
    return sources


def merged(env_file: Path | None) -> dict[str, str]:
    """`os.environ` merged with `env_file` (if it exists). File wins.

    `None` means "no file" rather than "the default one", because the spawn path
    uses that to mean a caller who has already decided the child gets a bare
    environment.
    """
    values: dict[str, str] = dict(os.environ)
    if env_file is not None and env_file.is_file():
        values.update(_file_values(env_file))
    return values


def load_into_process() -> None:
    """Put `DATA_DIR/.env` into this process's environment. The shell wins.

    Every entry point calls this, and nothing else loads a `.env`. A bare
    `load_dotenv()` searches upward from the calling module's directory, so a
    checkout nested in another one (a git worktree under `.claude/worktrees/`)
    silently read the outer checkout's `.env`, stale token and all. Naming the
    file makes a stray `.env` anywhere else unreachable.
    """
    from dotenv import load_dotenv

    load_dotenv(default_env_file())


def daemon_environment() -> dict[str, str]:
    """What a supervised daemon on this machine receives, from any process."""
    return merged(default_env_file())


def claude_config_dir(env: Mapping[str, str] | None = None) -> Path:
    """`CLAUDE_CONFIG_DIR`, or claude's default.

    Pass `env` when the caller already holds the resolved mapping (the doctor
    hands one to every check). Omit it and this reads the daemon's environment,
    which is the right default for a viewer: the interesting case is precisely
    the one where this process and the daemon disagree.
    """
    if env is None:
        from claude_on_the_fly import accounts

        account = accounts.current()
        if account is not None and account.backend == "claude":
            return account.source_home
    resolved = daemon_environment() if env is None else env
    return Path(resolved.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")


def codex_home(env: Mapping[str, str] | None = None) -> Path:
    """`CODEX_HOME`, or codex's default.

    The shared one. Each workspace gets its own home for the rollouts it writes
    (`codex_state.home_dir`); this is the operator-level directory those link
    their config and credential back to, and where rollouts written before
    per-workspace homes existed still live.
    """
    if env is None:
        from claude_on_the_fly import accounts

        account = accounts.current()
        if account is not None and account.backend == "codex":
            return account.source_home
    resolved = daemon_environment() if env is None else env
    return Path(resolved.get("CODEX_HOME") or Path.home() / ".codex")

"""Claude Code CLI backend."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from claude_on_the_fly import (
    agent,
    checks,
    permissions,
    pricing,
    pty_install,
    quota,
    sandbox,
    transcript,
)
from claude_on_the_fly.agent import (
    COMPACT_TIMEOUT,
    DEFAULT_TIMEOUT,
    Compaction,
    OllamaLauncher,
    Response,
    build_system_prompt,
    strip_suggestions_blocks,
)
from claude_on_the_fly.transcript import (
    _workspace_to_claude_hash,
    extract_claude_model,
)

logger = logging.getLogger(__name__)


PTY_PROJECT_SLUG = "claude-interactive-p"
PTY_INSTALL_HINT = (
    f"curl -fsSL https://raw.githubusercontent.com/CJHwong/"
    f"{PTY_PROJECT_SLUG}/main/install.sh | bash"
)
# claude's own slash command, sent as the prompt. Runs the real compaction and
# writes a `compact_boundary` into the session transcript.
COMPACT_PROMPT = "/compact"
# `--effort` choices, from `claude --help`. Whichever key the resolver read it
# from -- the shared `agent.ollama.effort` or this backend's own
# `agent.claude.effort` -- it is validated against this before reaching the CLI,
# because codex's accepted set differs and the ollama key is shared with it.
_CLAUDE_EFFORT_LEVELS = frozenset({"low", "medium", "high", "xhigh", "max"})
# Staging name for the system prompt a session-establishing turn hands to
# `--system-prompt-file`. Dotted so it reads as machinery beside the user's
# files, and never a fixed name: two threads of one DM share a workspace.
SYSTEM_PROMPT_FILE_PREFIX = ".cotf-system-prompt-"


def _last_compact_boundary(path: Path | None) -> dict:
    """`compactMetadata` from the newest `compact_boundary` in a transcript.

    Streams the file rather than reading it whole: this runs right after a
    compaction, which is exactly when the transcript is at its largest. Empty
    dict when the file is unreadable or has never been compacted.
    """
    if path is None:
        return {}
    found: dict = {}
    try:
        with path.open("r", encoding="utf-8") as handle:
            for line in handle:
                # Cheap reject before paying for json.loads on every record.
                if '"compact_boundary"' not in line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if record.get("subtype") == "compact_boundary":
                    found = record.get("compactMetadata") or {}
    except OSError as exc:
        logger.warning("compact: could not read %s: %s", path, exc)
    return found


def _native_context_fields(
    cli_output: dict, window_override: int | None = None
) -> dict:
    """Prompt size and model window from a `claude -p` result envelope.

    The pty statusline hands these over ready-made; native has to add them up,
    which is the only reason this looks like arithmetic. All three usage terms
    count: `tokens_in` deliberately omits `cache_creation_input_tokens` (it
    measures what a turn read), but a cold cache puts most of the prompt in
    exactly that term — 22k of 40k on a real turn here — so an auto-compact gate
    built on `tokens_in` would under-read the prompt by about half in the case it
    exists to catch.

    The reading comes from the *last assistant message*'s usage, not the
    envelope's top-level `usage`: the top-level figure sums every API call in
    the turn (a 2-call turn reported ~2x the final prompt, matching the call
    count), so it overstates how full the context is exactly when a turn has
    worked hard enough to be near the edge. The per-message usage is what a
    compaction would actually be up against.

    `modelUsage` lists every model a turn touched, sub-agents included. Pair
    the prompt with the widest window listed: a sub-agent's smaller one would
    overstate how full the context is, and for a feature that spends money to
    act, over-reading is the costly direction. The window is left out when it is
    unknown, and everything that needs a percentage checks for it. The count
    alone is still a reading: the idle compaction thresholds on it. Empty dict
    when there is no count, which reads downstream as "no reading", not zero.

    `window_override` replaces that lookup with a number the operator declared.
    Ollama mode needs it: the CLI still prints a `contextWindow`, but it comes
    from claude's own table and describes whichever model claude thinks it is
    talking to, not the one ollama routed the turn to. An operator who states
    the window is not guessing, so the reading is trustworthy again.
    """
    usage = cli_output.get("last_assistant_usage") or {}
    tokens = (
        int(usage.get("input_tokens", 0))
        + int(usage.get("cache_read_input_tokens", 0))
        + int(usage.get("cache_creation_input_tokens", 0))
    )
    if window_override:
        windows = [int(window_override)]
    else:
        windows = [
            int(entry.get("contextWindow", 0))
            for entry in (cli_output.get("modelUsage") or {}).values()
            if isinstance(entry, dict) and entry.get("contextWindow")
        ]
    if not tokens:
        return {}
    if not windows:
        return {"context_tokens": tokens}
    return {"context_tokens": tokens, "context_window_size": max(windows)}


def _billable_usage(cli_output: dict) -> tuple[int, int, int, int]:
    """`(input, output, cache_read, cache_write)` — non-overlapping, for pricing.

    Deliberately not derived from `_extract_tokens`: its `tokens_in` folds cache
    reads into one display figure (the footer's `↑72.0k`, which is what a reader
    wants), and `pricing.cost_for` needs the buckets kept apart so each is billed
    at its own rate. Two jobs that happen to read the same `usage` block.
    """
    usage = cli_output.get("usage") or {}
    return (
        int(usage.get("input_tokens", 0)),
        int(usage.get("output_tokens", 0)),
        int(usage.get("cache_read_input_tokens", 0)),
        int(usage.get("cache_creation_input_tokens", 0)),
    )


def _compaction_from(cli_output: dict, session_path: Path | None) -> Compaction:
    """Read a compaction's outcome out of a finished `-p` run.

    The stream's `compact_result` decides success; the transcript's boundary
    supplies the numbers. A claude build that stops emitting those status events
    would land here as a failure with an empty error — the compaction still
    happened, only the report would be wrong.
    """
    compact = cli_output.get("compact") or {}
    if compact.get("result") != "success":
        error = compact.get("error") or (cli_output.get("result") or "").strip()
        return Compaction(ok=False, error=error)
    meta = _last_compact_boundary(session_path)
    return Compaction(
        ok=True,
        pre_tokens=int(meta.get("preTokens", 0)),
        # The conversation only: see `Compaction` for why it is not a
        # whole-prompt "after".
        conversation_tokens_after=(
            int(meta["postTokens"]) if "postTokens" in meta else None
        ),
        duration=int(meta.get("durationMs", 0)) / 1000,
    )


def _session_has_content(path: Path) -> bool:
    """True if the session JSONL exists and holds at least one non-blank line.

    The file merely existing is not proof the session was established: a failed
    first turn (the LLM never started) can leave an empty file. When there is
    real content, claude has already persisted the system prompt into the
    session, so a --resume need not re-send it. When there is none, the caller
    must re-supply the system prompt to avoid running the agent prompt-less.
    """
    try:
        with path.open("r", encoding="utf-8") as handle:
            return any(line.strip() for line in handle)
    except OSError:
        return False


def _stage_system_prompt(workspace: Path, text: str) -> Path:
    """Write the system prompt where the CLI will read it, and return the path.

    Not in the workspace (TOCTOU): the workspace is agent-writable,
    so a concurrent or lingering turn could swap the staged file
    between staging and the CLI reading it at startup, and the
    replacement would become the system prompt. The sandbox stages
    it in a private per-turn directory under DATA_DIR and grants
    exactly that file read-only into the jail; the caller discards
    it once the turn is over. `workspace` is kept for signature
    compatibility with callers/tests that name the turn's tree.

    A file at all because this is the one argv element whose size cotf does not
    bound. One argv element is capped at MAX_ARG_STRLEN, and the system prompt
    grows with the deployment's own prompt template.
    """
    _ = workspace
    return sandbox.stage_system_prompt(text)


def _discard_system_prompt(path: Path) -> None:
    """Remove the staged prompt, and never let that failure outlive the turn.

    An error raised from a `finally` would replace the turn's own result or its
    own exception, which is the one thing cleanup must not do.

    A daemon killed mid-turn leaves the file behind in its private
    staging directory; the next stage sweeps day-old directories.
    """
    sandbox.discard_staged_prompt(path)


def resolve_pty_binary() -> str | None:
    """Find the `claude-pty` binary.

    Order: PATH → `$CLAUDE_INTERACTIVE_P_HOME/bin/claude-pty` →
    `~/.local/share/{PTY_PROJECT_SLUG}/bin/claude-pty`. Returns the absolute
    path or None.
    """
    on_path = shutil.which("claude-pty")
    if on_path:
        return on_path
    home = os.environ.get("CLAUDE_INTERACTIVE_P_HOME") or str(
        Path.home() / ".local/share" / PTY_PROJECT_SLUG
    )
    candidate = Path(home) / "bin" / "claude-pty"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def _probe_env() -> dict[str, str]:
    """Environment for the skills probe: an allowlist, no credentials.

    The probe spawns the CLI with bypassPermissions just to read its init
    event; inheriting the daemon env handed it every API key and platform
    token the daemon holds, for a listing. CLAUDE_CONFIG_DIR is NOT kept:
    `_probe_skills` points it at an isolated directory holding only skill
    discovery links, so the user's settings/hooks/MCP config never load.
    Broker *_BASE_URL endpoints and proxy vars are kept; anything
    credential-shaped is dropped by omission.
    """
    keep = {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "TERM",
        "TMPDIR",
        "SHELL",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
    }
    return {
        key: value
        for key, value in os.environ.items()
        if key in keep or key.startswith(("LC_", "XDG_")) or key.endswith("_BASE_URL")
    }


def _isolated_probe_config(probe_root: Path) -> Path:
    """A throwaway CLAUDE_CONFIG_DIR exposing only skill discovery.

    The real config dir carries settings.json (hooks), .claude.json (MCP
    servers) and credentials: a bypassPermissions probe pointed at it
    would execute user hooks and spawn user MCP servers just to list
    skills. The isolated dir symlinks only `skills/` and `plugins/` (the
    two trees skill discovery reads) and nothing else, and the probe argv
    additionally pins an empty strict MCP config and empty hooks, so no
    user MCP server or hook can load even through a plugin.
    """
    config = probe_root / "config"
    config.mkdir(parents=True)
    real = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    for name in ("skills", "plugins"):
        source = real / name
        if source.is_dir():
            (config / name).symlink_to(source, target_is_directory=True)
    return config


async def _probe_skills(
    prefix: list[str], binary: list[str]
) -> tuple[list[str], list[dict]]:
    """Read skill names and active plugins from a print-mode `system/init` event.

    The init line lists every resolvable skill (and the active plugins with
    their paths) and is emitted before the model turn runs, so we read that one
    line and reap the whole process tree before any tokens are spent. Probed
    from a temp dir, not $HOME, and against an isolated config dir (see
    `_isolated_probe_config`): user + plugin skills resolve through the
    symlinked trees, while user settings/hooks/MCP never load into a
    bypassPermissions probe.
    """
    cmd = [
        *prefix,
        *binary,
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        "--strict-mcp-config",
        "--mcp-config",
        '{"mcpServers": {}}',
        "--settings",
        '{"hooks": {}}',
        "warm",
    ]
    with tempfile.TemporaryDirectory(prefix="cotf-probe-") as probe_cwd:
        env = _probe_env()
        env["CLAUDE_CONFIG_DIR"] = str(_isolated_probe_config(Path(probe_cwd)))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=probe_cwd,
            env=env,
            limit=16 * 1024 * 1024,
            start_new_session=True,
        )
        agent.track_agent_process(proc, cmd)
        assert proc.stdout is not None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=30)
        except TimeoutError:
            logger.warning("list_skills: timed out waiting for init event")
            return [], []
        finally:
            await agent._kill_process_tree(proc)
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, TypeError, ValueError):
        return [], []
    if event.get("type") != "system" or event.get("subtype") != "init":
        return [], []
    names = sorted(str(s) for s in (event.get("skills") or []))
    plugins = [p for p in (event.get("plugins") or []) if isinstance(p, dict)]
    return names, plugins


def _skill_descriptions(plugins: list[dict]) -> dict[str, str]:
    """Map skill name -> one-line description from SKILL.md front-matter.

    Scans the user skills dir ($CLAUDE_CONFIG_DIR/skills, default ~/.claude) and
    each active plugin's skills dir (paths straight from the init event), so it
    covers the reported skills without walking the whole marketplace clone.
    Descriptions the init event doesn't carry, so this is the only source.
    """
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    base = Path(config_dir) if config_dir else Path.home() / ".claude"
    # (plugin_name, skills_root); user skills have no plugin namespace.
    roots: list[tuple[str | None, Path]] = [(None, base / "skills")]
    roots += [
        (p.get("name"), Path(p["path"]) / "skills") for p in plugins if p.get("path")
    ]
    out: dict[str, str] = {}
    for plugin_name, root in roots:
        try:
            skill_files = sorted(root.glob("*/SKILL.md"))
        except OSError:
            continue
        for skill_file in skill_files:
            try:
                meta = agent.parse_frontmatter(skill_file.read_text(encoding="utf-8"))
            except OSError:
                continue
            name = str(meta.get("name") or skill_file.parent.name)
            desc = " ".join(str(meta.get("description") or "").split())
            out.setdefault(name, desc)
            # Plugin skills appear in the init list namespaced as plugin:skill.
            if plugin_name:
                out.setdefault(f"{plugin_name}:{name}", desc)
    return out


# What a lean turn (agent.lean_turn) asks claude to leave out. Measured on
# 2.1.353 for a one-word reply: 39,212 input tokens with the defaults, 641 with
# these. `--tools ""` drops the built-in tools, `--strict-mcp-config` every MCP
# server but the approval shim cotf passes itself, `--disable-slash-commands`
# the skills, and the variable the operator's CLAUDE.md files. Not `--bare`: it
# skips the keychain login, the one thing a real turn and the canary share.
_LEAN_ARGV = ("--tools", "", "--strict-mcp-config", "--disable-slash-commands")
_LEAN_ENV = {"CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"}


def _lean_executor(
    executor: Callable[..., Awaitable[dict]],
) -> Callable[..., Awaitable[dict]]:
    """`executor`, with the lean environment layered on for each call."""

    async def run_lean(*args: Any, **kwargs: Any) -> dict:
        token = sandbox.add_session_env(_LEAN_ENV)
        try:
            return await executor(*args, **kwargs)
        finally:
            sandbox.reset_session_env(token)

    return run_lean


class ClaudeBackend:
    """Drives the `claude` CLI.

    Three modes, mutually exclusive:
    - native (default): `claude -p --output-format stream-json …`
    - ollama (`launcher` set): wraps with `ollama launch claude --model X --yes --`
    - pty (`pty=True`): drives `claude-pty` (interactive PTY wrapper from
      claude-interactive-p) so we get statusline-only fields like rate_limits
      and context_window. Argv drops `-p`, `--output-format`, `--verbose`.
    """

    def __init__(
        self,
        launcher: OllamaLauncher | None = None,
        pty: bool = False,
        ollama_context_window: int | None = None,
        model: str = "",
        effort: str = "",
    ) -> None:
        if launcher is not None and pty:
            raise ValueError("ClaudeBackend: launcher and pty are mutually exclusive")
        self.launcher = launcher
        self.pty = pty
        # Both already resolved by `agent.resolve_profile`, which is also where
        # the ollama/native key routing lives. Binding them here rather than
        # reading settings at argv time is what lets one process run two jobs
        # under different models without them reading each other's.
        self.model = model
        self.effort = effort
        # Only meaningful in ollama mode, where the CLI's own `contextWindow`
        # describes the wrong model. Unset keeps the old behaviour: no reading,
        # so the footer omits `ctx` and the auto-compact gate stays off.
        self.ollama_context_window = ollama_context_window
        # Resolve once at construction so per-message hot path skips the
        # `shutil.which` + `os.access` syscalls. Missing binary fails fast
        # here rather than on the first message — preflight already guarantees
        # it, this is defense in depth for misconfigured callers.
        self._pty_path: str | None = None
        if pty:
            self._pty_path = resolve_pty_binary()
            if self._pty_path is None:
                raise RuntimeError(
                    "claude-pty binary not found. Install with: " + PTY_INSTALL_HINT
                )

    async def run(
        self,
        workspace: Path,
        session_uuid: str,
        prompt: str,
        platform: str,
        user_name: str = "unknown",
        channel_context: str = "dm",
        timeout: float | None = DEFAULT_TIMEOUT,
        nudge_prompt: str | None = None,
        facts: dict[str, str] | None = None,
    ) -> Response:
        turn_started = time.monotonic()
        logger.info(
            "session: id=%s platform=%s user=%s context=%s workspace=%s",
            session_uuid,
            platform,
            user_name,
            channel_context,
            workspace,
        )

        async def session_prompt_args() -> tuple[list[str], Path | None]:
            """The flags carrying the system prompt, for a session-establishing turn.

            Built here rather than before the branch: a healthy `--resume`
            discards it, and building it calls `sandbox.agent_guidance`, which
            enumerates the jail's read and write grants -- a walk of the
            workspace and the granted trees. That walk runs in a thread so
            it cannot stall the event loop for every other chat; only
            `build_system_prompt` moves. `_system_prompt_args` stays on the
            loop thread because staging the prompt sets the
            `_STAGED_PROMPTS` ContextVar the jail grants from, and a set in
            the thread's context copy would be lost when it returns.
            `to_thread` carries this turn's context in, so the guidance
            still reads the session sender and sandbox route it must.
            """
            if agent.is_lean_turn():
                return self._system_prompt_args(workspace, agent.LEAN_SYSTEM_PROMPT)
            text = await asyncio.to_thread(
                build_system_prompt,
                platform,
                user_name,
                channel_context,
                workspace,
                session_uuid,
                facts,
            )
            return self._system_prompt_args(workspace, text)

        if self.pty:
            base = self._pty_base_argv()
            executor = _exec_pty
        else:
            base = self._native_base_argv()
            executor = agent._exec
        if agent.is_lean_turn():
            base = [*base, *_LEAN_ARGV]
            executor = _lean_executor(executor)

        # Pick --resume vs --session-id deterministically by checking whether
        # the session JSONL exists on disk. Old code sniffed claude's error
        # message ("No conversation found") on a failed --resume, but:
        #   1) claude-pty mode wraps stderr behind "no envelope produced (claude
        #      rc=1)", so the sniff never matched in pty mode.
        #   2) claude 2.1.150 changed the message to "--resume requires a
        #      valid session ID...", so the sniff stopped matching in native
        #      mode too.
        # Codex backend already takes the existence-check approach; mirror it
        # here so first-turn dispatches don't crash before the new-session
        # branch can run.
        session_path = (
            transcript.claude_projects_dir()
            / _workspace_to_claude_hash(workspace)
            / f"{session_uuid}.jsonl"
        )
        # Before the spawn: everything already in the file belongs to earlier
        # turns, so this is the line between them and what this turn writes.
        usage_offset = transcript.claude_session_size(workspace, session_uuid)
        # The system prompt is carried only when (re-)establishing a session; a
        # healthy --resume reuses the prompt already persisted in the session.
        # `sysprompt_file` is the staged copy to remove once the turn is over.
        sysprompt_file: Path | None = None
        if _session_has_content(session_path):
            # Healthy resume: claude already persisted the system prompt into
            # the session, so don't re-send it (cuts tokens and stops every
            # turn re-asserting the whole prompt).
            logger.debug(
                "agent.run: resuming session=%s prompt=%s", session_uuid, prompt[:80]
            )
            argv = [*base, "--resume", session_uuid]
        elif session_path.is_file():
            # The file exists but has no content: a prior turn opened the
            # session yet the LLM never produced output (empty/synthetic reply).
            # Resume but RE-SUPPLY the system prompt — otherwise the agent runs
            # with no system prompt at all.
            #
            # Measured on 2.1.276, on a 0-byte session file: this branch does NOT
            # recover the session. `--resume` answers "No conversation found with
            # session ID: <uuid>", rc 1, so the prompt below never reaches a
            # running CLI. `--session-id` with the empty file still in place
            # answers "Session ID <uuid> is already in use.", rc 1. What works is
            # unlinking the empty file first and then creating: rc 0, and the CLI
            # writes the session. Not changed here because the repair is a
            # decision of its own; the measurement is recorded so the next reader
            # does not have to trust the intent this branch was written with.
            logger.warning(
                "agent.run: session=%s exists but is empty; re-supplying system "
                "prompt on resume",
                session_uuid,
            )
            sysprompt_args, sysprompt_file = await session_prompt_args()
            argv = [*base, *sysprompt_args, "--resume", session_uuid]
        else:
            logger.info("No existing session %s, creating new", session_uuid)
            if platform not in agent.NO_HANDOFF_PLATFORMS and not agent.is_lean_turn():
                prompt = transcript.prepend_latest_handoff(
                    workspace, prompt, session_uuid=session_uuid, platform=platform
                )
            sysprompt_args, sysprompt_file = await session_prompt_args()
            argv = [*base, *sysprompt_args, "--session-id", session_uuid]
        # Where the turn's prompt travels. Native and ollama: stdin, because one
        # argv element is capped at MAX_ARG_STRLEN. Measured on the deployment
        # host: a 131071-byte argument execs, a 131072-byte one dies with
        # `OSError: [Errno 7] Argument list too long`. A Slack reply in a long
        # thread replays up to 50 prior messages ahead of the prompt, which came
        # to 131360-142743 bytes on the thread that failed. pty keeps it in argv:
        # claude-pty reads its prompt from argv and its stdin is the pane's TTY.
        if self.pty:
            argv.append(prompt)
        try:
            cli_output = await executor(
                workspace,
                argv,
                timeout=timeout,
                stdin_text=None if self.pty else prompt,
            )
        except quota.AccountExhaustedError as failure:
            failure.thread_id = session_uuid
            if failure.tools_started and not self.pty:
                failure.resume_ready = quota.claude_resume_ready(
                    session_path, usage_offset
                )
            raise
        finally:
            if sysprompt_file is not None:
                _discard_system_prompt(sysprompt_file)

        body = (cli_output.get("result") or "").strip()
        if body and not strip_suggestions_blocks(body).strip():
            # The turn ended with only a <suggestions> block: the protocol
            # token the prompt asked for, not a reply. The agent did say
            # something earlier in the turn, so use the last real text it
            # produced instead of the orchestrator's placeholder. This is
            # still NOT the empty case below — the block is evidence the
            # turn ran to completion, so it is still not nudged.
            last_text = (cli_output.get("last_assistant_text") or "").strip()
            if last_text:
                body = last_text
        if not body and (cli_output.get("compact") or {}).get("result"):
            # A compaction reports `subtype: "success"` with an empty `result`,
            # which is byte-identical to a turn that died producing nothing. The
            # nudge below would then spend a second billed turn asking for a
            # reply that was never owed, and post its answer as if it were one.
            # Reaching here means someone sent "/compact" as ordinary text
            # rather than going through `compact()`; report it and stop.
            logger.info("agent.run: prompt was a compaction, skipping the nudge")
            return Response(
                body=_compaction_from(cli_output, None).summary(),
                cost=cli_output.get("total_cost_usd", 0),
                duration=cli_output.get("duration_ms", 0) / 1000,
            )
        if not body:
            # Nothing at all came back: a plausible dead turn, worth one retry.
            # A body that is only a <suggestions> block is NOT this case — see
            # the codex backend's note; that block is evidence the turn ran to
            # completion and chose to say nothing, so it goes to the
            # orchestrator's placeholder rather than a second billed turn.
            logger.warning(
                "agent.run: no visible reply, retrying with nudge, session=%s",
                session_uuid,
            )
            # The same transport as the first call: this one is taken precisely
            # when no reply exists to fall back on, so it must not be the arm
            # that dies on a prompt past the argv cap.
            nudge = nudge_prompt or agent.NUDGE_PROMPT
            retry_argv = [*base, "--resume", session_uuid]
            if self.pty:
                retry_argv.append(nudge)
            # The nudge shares the turn's deadline: handing it a fresh
            # full timeout would let one turn run (and bill) for twice
            # the caller's budget.
            remaining = (
                None if timeout is None else timeout - (time.monotonic() - turn_started)
            )
            if remaining is not None and remaining <= 0:
                logger.warning(
                    "agent.run: deadline spent, skipping nudge session=%s",
                    session_uuid,
                )
                body = agent.EMPTY_REPLY_NOTICE
                tokens_in, tokens_out = self._extract_tokens(
                    cli_output, workspace, session_uuid, usage_offset
                )
                return Response(
                    body=body,
                    cost=cli_output.get("total_cost_usd", 0),
                    duration=cli_output.get("duration_ms", 0) / 1000,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    tool_counts=cli_output.get("tool_counts", {}),
                    skill_counts=cli_output.get("skill_counts", {}),
                )
            try:
                retry_output = await executor(
                    workspace,
                    retry_argv,
                    timeout=remaining,
                    stdin_text=None if self.pty else nudge,
                )
            except quota.AccountExhaustedError as failure:
                failure.thread_id = session_uuid
                failure.tools_started = failure.tools_started or bool(
                    cli_output.get("tool_counts")
                )
                if failure.tools_started and not self.pty:
                    failure.resume_ready = quota.claude_resume_ready(
                        session_path, usage_offset
                    )
                raise
            if self.pty:
                # claude-pty envelopes have no per-tool counts to merge and pty's
                # `usage` is just the last assistant message — simpler to
                # take the retry envelope wholesale.
                cli_output = retry_output
            else:
                cli_output = agent._merge_cli_output(cli_output, retry_output)
            body = (cli_output.get("result") or "").strip() or agent.EMPTY_REPLY_NOTICE

        tokens_in, tokens_out = self._extract_tokens(
            cli_output, workspace, session_uuid, usage_offset
        )
        # The model that produced the answer, which is the last assistant
        # message's own `model`. `modelUsage` cannot answer this: it is keyed by
        # every model the turn touched, in first-touched order, so an auxiliary
        # call that ran before the answer names itself instead. That is not
        # hypothetical -- a daemon turn opus answered footered as haiku. It stays
        # as the fallback for an envelope that carries no assistant message.
        model = cli_output.get("last_assistant_model") or ""
        if not model and self.pty:
            # pty's envelope carries no per-message model, so the name comes
            # from the session claude just wrote. This is the mode the bug was
            # observed in, so it is the one that has to be right.
            model = extract_claude_model(workspace, session_uuid) or ""
        if not model:
            model = next(iter(cli_output.get("modelUsage", {})), "")

        # In ollama mode the claude CLI still computes total_cost_usd from
        # Anthropic's price table, which is meaningless when ollama is
        # actually serving the model. Look up the routed model's price in
        # the OpenRouter registry instead, matching how the codex backend
        # handles its own cost. Native and pty modes keep the CLI's value,
        # which reflects Anthropic's real billing.
        # Cached prompt tokens are priced separately, and they are not a rounding
        # error: a thread that goes quiet past the cache TTL re-establishes its
        # whole prompt, so cache *writes* become the largest term on the turn that
        # brings it back. Folding them into the prompt rate — or dropping them, as
        # `tokens_in` does — was 42% out on a measured turn.
        if self.launcher is not None:
            billable_in, billable_out, cache_read, cache_write = _billable_usage(
                cli_output
            )
            cost = (
                await asyncio.to_thread(
                    pricing.cost_for,
                    model,
                    billable_in,
                    billable_out,
                    cache_read,
                    cache_write,
                )
                or 0
            )
        else:
            cost = cli_output.get("total_cost_usd", 0)

        statusline = cli_output.get("statusline") or {}
        extra = _statusline_response_fields(statusline)
        if not self.pty:
            # pty already has these from the statusline, and its top-level
            # `usage` is the last assistant message only (see `_extract_tokens`),
            # so deriving them there would understate a multi-turn prompt.
            #
            # In ollama mode the CLI still reports `contextWindow`, but from
            # claude's own table for whichever model it thinks it is talking to,
            # not the one ollama routed the turn to (200000 observed for
            # glm-5.2:cloud). Cost has a real substitute in the OpenRouter
            # registry; a window has none the engine can derive — so the engine
            # does not invent one. `agent.ollama.context_window` lets the
            # operator state it instead, and a stated window is not a guess.
            # Left unset, only the token count is reported: it is the routed
            # model's own. The footer omits `ctx` and the auto-compact gate stays
            # off rather than thresholding against a made-up denominator, since
            # over-reading is the direction that spends money. The idle
            # compaction needs the count alone. `$compact` is unaffected either
            # way: it is asked for, and the CLI does the real work.
            fields = _native_context_fields(
                cli_output,
                self.ollama_context_window if self.launcher is not None else None,
            )
            if self.launcher is not None and not self.ollama_context_window:
                fields.pop("context_window_size", None)
            extra.update(fields)

        return Response(
            body=body,
            cost=cost,
            duration=cli_output.get("duration_ms", 0) / 1000,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            model=model,
            tool_counts=cli_output.get("tool_counts", {}),
            skill_counts=cli_output.get("skill_counts", {}),
            **extra,
        )

    def _native_base_argv(self) -> list[str]:
        """`claude -p` argv minus the prompt and --system-prompt."""
        # `ollama launch claude` already invokes the claude binary; repeating
        # "claude" after `--` would make it argv[1], which -p mode parses as
        # the prompt and silently drops the real one.
        prefix = self.launcher.prefix("claude") if self.launcher else []
        binary = [] if self.launcher else ["claude"]
        # Empty model → omit --model and let the claude CLI use its own default
        # (don't pin sonnet). Under a launcher it is always empty: `ollama launch
        # claude --model X` already pinned it.
        model = "" if self.launcher else self.model
        model_args = ["--model", model] if model else []
        # Permission flags rather than a hardcoded bypassPermissions. With
        # approvals off this returns exactly the old pair, so argv is unchanged.
        return [
            *prefix,
            *binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            *permissions.claude_argv(),
            *model_args,
            *self._effort_args(),
        ]

    def _effort_args(self) -> list[str]:
        """`--effort <level>`, or [] when no effort is configured.

        Unset means inherit: no flag is passed and the CLI reads effortLevel
        from ~/.claude/settings.json exactly as it did before this setting
        existed.

        Under ollama the value came from the shared `ollama.effort`, whose
        accepted levels differ from claude's (codex has no `max`), so a value
        claude doesn't accept is skipped rather than passed through to die in
        the CLI's own validation. A native value takes the same check: a typo
        in config.yaml should warn here rather than fail the turn.
        """
        effort = self.effort
        if effort and effort not in _CLAUDE_EFFORT_LEVELS:
            logger.warning(
                "claude: ignoring unknown effort %r (low|medium|high|xhigh|max)",
                effort,
            )
            return []
        return ["--effort", effort] if effort else []

    def _system_prompt_args(
        self, workspace: Path, text: str
    ) -> tuple[list[str], Path | None]:
        """The flags that carry the system prompt, and the staged file to remove.

        A file rather than `--system-prompt <text>`: this is the one argv element
        cotf cannot bound, because it grows with the deployment's own prompt
        template, and one argv element is capped at MAX_ARG_STRLEN on Linux.
        `--system-prompt-file` is a real claude flag, hidden from `--help` but
        present in the binary on 2.1.276 and 2.1.281 (`hideHelp()` in the option
        table, plus a `Cannot use both --system-prompt and --system-prompt-file`
        guard). It reads the path as UTF-8 at startup and refuses to run when the
        file is gone, which is why the caller unlinks it only after the turn.

        pty keeps the inline flag: claude-pty forwards flags verbatim, but neither
        its stdin nor its handling of this file has been measured, and a pty
        deployment is not one cotf can test end to end here.
        """
        if self.pty:
            return ["--system-prompt", text], None
        path = _stage_system_prompt(workspace, text)
        return ["--system-prompt-file", str(path)], path

    async def compact(
        self,
        workspace: Path,
        session_uuid: str,
        timeout: float | None = DEFAULT_TIMEOUT,
    ) -> Compaction | None:
        """Compact the session in place. None when there's no session yet.

        Runs in whichever mode this backend is in — a pty backend compacts
        through claude-pty, not through `claude -p`. Mixing them would forfeit
        what pty is for: an operator can attach to a live turn (`a` in the TUI), and a
        compaction is the longest and priciest thing a thread does, so it is the
        worst one to make invisible. The two also resolve their own settings
        (effort, fast mode, output style), so a `-p` compaction could summarize a
        conversation under settings the conversation never ran under.

        pty needs `hooks/postcompact_envelope.sh` from claude-interactive-p to do
        this at all: a compaction produces no assistant message, so pty's usual
        **Stop** hook never fires and its envelope never appears. Without that
        hook the run hangs until `timeout` (an hour by default) — which is what
        `checks.check_pty_hooks` warns about before a daemon ever gets here.
        """
        session_path = self.session_log_path(workspace, session_uuid)
        if session_path is None:
            # Not the same as "this backend can't compact" — claude can, there is
            # simply nothing here yet. Returning None would collapse the two and
            # tell a claude user their backend has no compaction.
            logger.info("compact: no session %s yet, nothing to do", session_uuid)
            return Compaction(
                ok=False,
                error="this thread has no session yet, so there is nothing to compact",
            )
        if self.pty:
            if not checks.pty_postcompact_hook_wired():
                # Refuse in milliseconds rather than wait forever. The frontends
                # pass no timeout, so `_exec_pty` would skip `wait_for` and block
                # this chat's serial drain until someone sent $stop.
                logger.warning("compact: claude-pty has no PostCompact hook, refusing")
                return Compaction(
                    ok=False,
                    error=(
                        "claude-pty can't finish a compaction without its PostCompact "
                        f"hook, so I didn't start one. Update it: {PTY_INSTALL_HINT}"
                    ),
                )
            base, executor = self._pty_base_argv(), _exec_pty
        else:
            base, executor = self._native_base_argv(), agent._exec
        argv = [*base, "--resume", session_uuid, COMPACT_PROMPT]
        # A compaction is one summarization pass, not open-ended agent work, so
        # it gets a cap of its own even when the caller passes None (which the
        # chat frontends all do, and which means "no timeout" downstream).
        deadline = timeout if timeout is not None else COMPACT_TIMEOUT
        logger.info(
            "compact: session=%s pty=%s timeout=%s", session_uuid, self.pty, deadline
        )
        cli_output = await executor(workspace, argv, timeout=deadline)
        result = _compaction_from(cli_output, session_path)
        logger.info(
            "compact: session=%s ok=%s before=%s conversation_after=%s tokens",
            session_uuid,
            result.ok,
            result.pre_tokens,
            result.conversation_tokens_after,
        )
        return result

    def _pty_base_argv(self) -> list[str]:
        """claude-pty argv minus the prompt and --system-prompt; the caller appends
        --system-prompt only when (re-)establishing a session."""
        assert self._pty_path is not None  # set in __init__ when pty=True
        model_args = ["--model", self.model] if self.model else []
        # claude-pty forwards every flag to claude verbatim, so the same argv
        # works here. What differs is which of them claude honours: interactive
        # mode ignores --permission-prompt-tool and draws its own dialog instead,
        # which is why the pty path also installs the Notification relay.
        #
        # --effort is passed for the same reason --model is: both are session
        # flags in claude's own help ("for the current session"), neither is
        # gated on -p. Interactive claude honours it, measured by driving the
        # TUI under tmux -- `--effort low` and `--effort max` each banner
        # themselves as "with <level> effort", and no flag banners the
        # settings default. A session file cannot confirm this, since it
        # records the model per message but never the effort.
        return [
            self._pty_path,
            *permissions.claude_argv(pty=True),
            *permissions.pty_argv(),
            *model_args,
            *self._effort_args(),
        ]

    def _extract_tokens(
        self,
        cli_output: dict,
        workspace: Path | None = None,
        session_uuid: str = "",
        usage_offset: int = 0,
    ) -> tuple[int, int]:
        """Return this turn's (tokens_in, tokens_out).

        In pty mode neither figure in the envelope is the turn. `usage` is the
        last assistant message alone, so a turn that wrote several undercounts.
        `modelUsage` is pty's pass over the whole session, so it reports every
        turn the session has ever run: footers grew to `up-arrow 990272` beside
        a context reading of 8 percent, because they were quoting the session's
        life story as if it were one turn's bill.

        So pty reads the session transcript from the size it had before the
        spawn, and counts only what this turn appended. `modelUsage` stays as
        the fallback for a transcript that cannot be read, where a total too
        large beats no number at all.

        Native/ollama stay on `usage`: the result envelope's top-level figure
        is already the whole turn's aggregate — every API call's input summed,
        which is exactly what the footer wants. It is *not* the final prompt
        size, so the auto-compact reading must come from
        `last_assistant_usage` instead (see `_native_context_fields`).
        """
        if self.pty:
            if workspace is not None:
                measured = transcript.extract_claude_turn_tokens(
                    workspace, session_uuid, usage_offset
                )
                if measured is not None:
                    return measured
            mu = cli_output.get("modelUsage") or {}
            tokens_in = sum(
                int(v.get("inputTokens", 0)) + int(v.get("cacheReadInputTokens", 0))
                for v in mu.values()
            )
            tokens_out = sum(int(v.get("outputTokens", 0)) for v in mu.values())
            return tokens_in, tokens_out
        usage = cli_output.get("usage", {})
        tokens_in = usage.get("input_tokens", 0) + usage.get(
            "cache_read_input_tokens", 0
        )
        tokens_out = usage.get("output_tokens", 0)
        return tokens_in, tokens_out

    def takeover_command(self, workspace: Path, session_uuid: str) -> str | None:
        """`claude --resume <uuid>` when a JSONL exists for this workspace+uuid."""
        path = self.session_log_path(workspace, session_uuid)
        if path is None:
            return None
        return f"claude --resume {session_uuid}"

    def session_log_path(self, workspace: Path, session_uuid: str) -> Path | None:
        """Live JSONL claude appends to as the session runs."""
        path = (
            transcript.claude_projects_dir()
            / _workspace_to_claude_hash(workspace)
            / f"{session_uuid}.jsonl"
        )
        return path if path.is_file() else None

    async def list_skills(self) -> list[tuple[str, str]]:
        """Enumerate skills (name, description) via a one-shot init probe plus
        SKILL.md front-matter. Uncached — the TTL cache lives in
        agent.cached_skills, which callers use."""
        # Probe the real `claude` binary directly even in pty mode —
        # claude-pty never emits stream-json, but the init event does.
        prefix = self.launcher.prefix("claude") if self.launcher else []
        binary = [] if self.launcher else ["claude"]
        names, plugins = await _probe_skills(prefix, binary)
        descriptions = _skill_descriptions(plugins)
        skills = [(name, descriptions.get(name, "")) for name in names]
        logger.info("list_skills: probed %d skills", len(skills))
        return skills


def _statusline_response_fields(statusline: dict) -> dict:
    """Pull the Response-friendly subset of fields out of a pty statusline.

    Returns kwargs ready to splat into `Response(...)`. Empty dict when the
    statusline is empty (native/ollama paths — Response defaults stand in).
    """
    if not statusline:
        return {}
    rl = statusline.get("rate_limits") or {}
    five = rl.get("five_hour") or {}
    seven = rl.get("seven_day") or {}
    cw = statusline.get("context_window") or {}
    out: dict = {}
    if "used_percentage" in five:
        out["rate_limits_5h_pct"] = int(five["used_percentage"])
    if "resets_at" in five:
        out["rate_limits_5h_resets_at"] = int(five["resets_at"])
    if "used_percentage" in seven:
        out["rate_limits_7d_pct"] = int(seven["used_percentage"])
    if "resets_at" in seven:
        out["rate_limits_7d_resets_at"] = int(seven["resets_at"])
    if "used_percentage" in cw:
        out["context_window_pct"] = int(cw["used_percentage"])
    # The absolutes the auto-compact gate thresholds on. `total_input_tokens` is
    # the whole prompt, so it never drops below the system prompt and tool
    # schemas (tens of thousands of tokens) however hard the conversation is
    # compacted — the floor is a property of the model, hence carrying the
    # window size alongside rather than a bare percentage.
    if "total_input_tokens" in cw:
        out["context_tokens"] = int(cw["total_input_tokens"])
    if "context_window_size" in cw:
        out["context_window_size"] = int(cw["context_window_size"])
    if "exceeds_200k_tokens" in statusline:
        out["exceeds_200k"] = bool(statusline["exceeds_200k_tokens"])
    if "fast_mode" in statusline:
        out["fast_mode"] = bool(statusline["fast_mode"])
    return out


# claude's TUI races on a singleton supervisor lock for roughly the first second
# of boot, and two starting together leave one hung. claude-pty normally gates
# that with a lock directory in the claude config dir; the Linux jail mounts that
# directory read-only, so the daemon holds the gate instead. See
# sandbox.claude_pty_startup_is_delegated for why the mount cannot be the fix.
_PTY_STARTUP_GATE = asyncio.Lock()

# Three seconds, between the ~1s race the script documents and the 10s cap it
# falls back to when its own release signal never arrives. cotf cannot see that
# signal -- it is a file inside the wrapper's private temp dir -- so this is a
# fixed window rather than an early release.
_PTY_STARTUP_WINDOW_SECONDS = 3.0


async def _hold_pty_startup_gate() -> None:
    """Take the startup gate and give it up again after the boot window.

    Released on a timer rather than by the caller, because the turn outlives the
    race by minutes: releasing at the end of the turn would serialize whole turns
    instead of the one second that needs it.
    """
    await _PTY_STARTUP_GATE.acquire()
    asyncio.get_running_loop().call_later(
        _PTY_STARTUP_WINDOW_SECONDS, _PTY_STARTUP_GATE.release
    )


async def _exec_pty(
    workspace: Path,
    cmd: list[str],
    timeout: float | None = None,
    stdin_text: str | None = None,
) -> dict:
    """Run `claude-pty` and parse its single-JSON envelope on stdout.

    Returns a dict shaped to match what the native stream-json parser yields,
    plus a `statusline` key carrying the pty-only subtree. tool_counts and
    skill_counts are always empty in pty mode (pty doesn't surface per-turn
    tool_use events).

    `stdin_text` is accepted and ignored, because it is how the native executor
    takes the turn's prompt. pty carries its prompt in argv instead: claude-pty
    is handed the argv, and its stdin is the pane's TTY.
    """
    # Before the spawn, not after: claude skips its workspace trust dialog only
    # in non-interactive mode, and pty's whole job is to give it a real TTY. An
    # untrusted directory therefore does not fail here, it stops on the dialog
    # and spends the entire turn timeout waiting for a keystroke nobody sends.
    pty_install.ensure_workspace_trusted(workspace)
    cmd = await sandbox.wrap_async(cmd, workspace)
    logger.debug(
        "exec_pty: cwd=%s cmd=%s timeout=%s",
        workspace,
        agent.argv_for_log(cmd),
        timeout,
    )
    if sandbox.claude_pty_startup_is_delegated():
        await _hold_pty_startup_gate()
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=workspace,
        limit=16 * 1024 * 1024,
        start_new_session=True,
        env=sandbox.agent_env(workspace=workspace),
    )
    agent.track_agent_process(proc, cmd)

    async def _wait() -> tuple[bytes, bytes, int]:
        stdout, stderr = await agent.communicate_capped(proc)
        return stdout, stderr, proc.returncode if proc.returncode is not None else -1

    try:
        if timeout is not None:
            stdout, stderr, rc = await asyncio.wait_for(_wait(), timeout=timeout)
        else:
            stdout, stderr, rc = await _wait()
    except TimeoutError:
        logger.warning("exec_pty: timed out after %ss", timeout)
        raise RuntimeError(f"claude-pty timed out after {timeout}s") from None
    finally:
        # Cancellation is how frontends stop a live turn. Reap the dedicated
        # process group here (rather than only in the timeout branch) so the
        # pty wrapper and any tools it launched cannot outlive the turn.
        await agent._kill_process_tree(proc)

    stdout_text = stdout.decode(errors="replace").strip()
    stderr_text = stderr.decode(errors="replace").strip()

    if rc != 0 and not stdout_text:
        failure = quota.claude_error({}, stderr_text, rc, {"unknown": 1})
        if failure is not None:
            raise failure
        raise agent._classify(stderr_text or f"claude-pty exit {rc}")

    if not stdout_text:
        raise RuntimeError(
            "claude-pty produced no envelope. See pty's troubleshooting "
            "section — likely a Claude Code upgrade broke the Stop hook. "
            "Fall back with CLAUDE_MODE=native or reinstall pty: " + PTY_INSTALL_HINT
        )

    try:
        envelope = json.loads(stdout_text)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"claude-pty returned malformed JSON: {exc}; first 200 chars: "
            + stdout_text[:200]
        ) from exc

    if envelope.get("is_error") or str(envelope.get("subtype", "")).startswith("error"):
        failure = quota.claude_error(envelope, stderr_text, rc, {"unknown": 1})
        if failure is not None:
            raise failure
        raise agent._classify(envelope.get("result") or stderr_text or "pty error")

    envelope.setdefault("tool_counts", {})
    envelope.setdefault("skill_counts", {})
    return envelope

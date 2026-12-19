"""Default `AgentRunner` — one agent run per job, reusing `agent.run`.

A job with no `session_key` is an independent one-shot: a fresh workspace under
`<platform>/__runs/<uuid>` and a fresh session uuid per call, so no prior
transcript bleeds in. Isolation comes from the uuid, not from any cleanup — the
workspace is new whatever happened to the last one. That is every Slack-triggered
job.

A job that carries a `session_key` is one step of something longer — turn 2 on a
ticket a poller keeps returning — so its workspace and session uuid derive from
that key instead of a random id, and it sits directly under `<platform>/`. The
next job with the same key resumes the same transcript rather than re-deriving
the world from nothing. Both the workspace path and the session uuid include the
key, so nothing else has to be persisted to make the resume happen.

Execution reuses the existing spawn-run-reap path in `agent.run` / backend
`_exec` — no new subprocess or kill code — so a graceful shutdown that cancels
the in-flight task lets `_exec`'s `finally` reap the whole process tree within
the supervisor's grace.

A handled agent failure becomes a `Result(ok=False, ...)`; `CancelledError`
(a `BaseException`, not caught here) still propagates so cancel-in-flight works.

No run deletes a workspace. Finished one-shots are retired later, in bulk, by
`sweep_run_workspaces` at worker startup: it takes the workspace *and* the
session directory the active backend named after it (claude keeps one outside the
workspace), for every `__runs/` entry past the retention window. Keeping them
until then means a run that failed overnight can still be inspected. A keyed
workspace is never swept; it is the continuity.

NOTE (stdin): the claude print path no longer inherits this worker's stdin.
`agent._exec` passes `stdin=` every time — a pipe carrying the turn's prompt, or
DEVNULL when there is none — and the codex backend passes DEVNULL in its own
spawn. For those, a foreground worker started from a terminal no longer hands the
agent CLI that terminal's stdin to consume.

Two spawns still inherit, and both belong to the pty mode: the `claude-pty` spawn
(`_exec_pty`) and the skills probe (`_probe_skills`). Neither was measured, so
neither was changed. On a `CLAUDE_MODE=pty` deployment the old advice still
applies: run the worker detached (`claude-tui start jobs`) or redirect its stdin.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from claude_on_the_fly import (
    agent,
    sandbox,
    sandbox_ops,
    sandbox_routes,
    settings,
    tmux,
    transcript,
)
from claude_on_the_fly.agent import ClaudeUnavailableError, current_backend_key
from claude_on_the_fly.jobs.brokers import JobBrokers
from claude_on_the_fly.jobs.core import Job, Result
from claude_on_the_fly.jobs.keys import is_safe_path_segment, safe_segment
from claude_on_the_fly.logs import ensure_private_dir
from claude_on_the_fly.transcript import remove_workspace_sessions

logger = logging.getLogger(__name__)


# One-shot runs live under this segment, one level below the platform, so a
# sweep can tell them from a keyed workspace by path alone. A marker file inside
# the workspace would not do: the agent runs there under bypassPermissions and
# can delete anything it can see, which would make its own workspace immortal.
#
# The `__` is load-bearing, not decoration. Keyed workspaces are named by
# `safe_segment`, which collapses runs of unsafe characters to a *single* `_`, so
# no sanitized key can ever produce this name. A single-underscore `_runs` would
# be reachable from a `session_key` of `/runs`, and the sweep would then walk a
# live keyed workspace deleting the files inside it as if they were dead runs.
RUNS_DIRNAME = "__runs"

# Outbox archive retention (D04). `agent.archive_outbox` moves delivered
# files into `<workspace>/outbox/.sent/<stamp>/` and nothing ever removed
# them: every attachment a turn ever sent stayed on disk forever. The sweep
# below is the bound — age first, then a total-size cap oldest-first.
OUTBOX_ARCHIVE_KEEP_DAYS = 30
OUTBOX_ARCHIVE_MAX_BYTES = 1024 * 1024 * 1024
# Aggregate directories under a platform: Slack conversation workspaces
# live at slack/dm/<user>, slack/channel/<id>, slack/mpim/<id>, so the
# direct child is a container for many conversations, never one keyed
# workspace. Pruning it as a keyed workspace would delete every
# conversation under it at once. The outbox sweep, conversely, must
# look one level deeper through exactly these names.
AGGREGATE_DIRNAMES = frozenset({"dm", "channel", "mpim"})


def _discard_workspace(workspace: Path) -> None:
    """Remove a finished job's workspace and the session directory the backend
    keyed to it. Blocking; call it off the event loop.

    Session dirs go first, while the workspace path still resolves — see
    `transcript.remove_workspace_sessions`, which is what stops
    `~/.claude/projects/` from gaining a dead directory per job. A
    symlinked workspace is refused: rmtree would refuse it anyway, and
    the session removal must not be aimed through a link either.
    """
    if workspace.is_symlink():
        logger.warning("jobs: refusing to discard symlinked workspace %s", workspace)
        return
    remove_workspace_sessions(workspace)
    shutil.rmtree(workspace, ignore_errors=True)


def _open_dir(path: Path) -> int | None:
    """Directory fd for `path`, refusing a symlink at the final component.

    Retention walks agent-writable trees: a planted symlink at any
    level must not redirect a sweep (which deletes) outside the tree.
    Every level is opened this way, relative to its parent fd, so a
    swap between listing and opening is caught by O_NOFOLLOW rather
    than followed.
    """
    try:
        return os.open(
            path,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
        )
    except OSError:
        return None


def _open_child_dir(parent_fd: int, name: str) -> int | None:
    try:
        return os.open(
            name,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=parent_fd,
        )
    except OSError:
        return None


def _child_dirs(fd: int, base: Path) -> list[tuple[str, float]]:
    """(name, mtime) of real subdirectories of the directory at `fd`.

    Symlinks are excluded by lstat shape, never followed. Sorted by
    name for deterministic sweeps.
    """
    out: list[tuple[str, float]] = []
    try:
        entries = list(os.scandir(fd))
    except OSError:
        return out
    for entry in entries:
        try:
            info = (base / entry.name).stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(info.st_mode):
            out.append((entry.name, info.st_mtime))
    return sorted(out)


def _sent_dirs(root: Path) -> list[Path]:
    """Every workspace `outbox/.sent` under `workspaces/`, both depths.

    Ordinary workspaces sit at `<platform>/<workspace>/outbox/.sent`;
    Slack conversations sit one deeper, at
    `<platform>/<dm|channel|mpim>/<workspace>/outbox/.sent`, and the
    old single-depth glob never reached those archives at all. The
    deeper level is searched only through the aggregate names, so a
    subdirectory an agent made inside its own workspace is not
    mistaken for a conversation. Each level is opened dir_fd +
    O_NOFOLLOW; the returned paths are for reporting, the deletion
    path re-opens them the same way.
    """
    found: list[Path] = []
    root_fd = _open_dir(root)
    if root_fd is None:
        return found
    try:
        for platform, _mtime in _child_dirs(root_fd, root):
            platform_fd = _open_child_dir(root_fd, platform)
            if platform_fd is None:
                continue
            try:
                for child, _child_mtime in _child_dirs(platform_fd, root / platform):
                    candidates = [root / platform / child]
                    if child in AGGREGATE_DIRNAMES:
                        child_fd = _open_child_dir(platform_fd, child)
                        if child_fd is None:
                            continue
                        try:
                            candidates = [
                                root / platform / child / name
                                for name, _name_mtime in _child_dirs(
                                    child_fd, root / platform / child
                                )
                            ]
                        finally:
                            os.close(child_fd)
                    for workspace in candidates:
                        sent = workspace / "outbox" / ".sent"
                        sent_fd = _open_dir(sent)
                        if sent_fd is not None:
                            os.close(sent_fd)
                            found.append(sent)
            finally:
                os.close(platform_fd)
    finally:
        os.close(root_fd)
    return sorted(found)


def _collect_sent_files(
    sent: Path,
) -> tuple[list[tuple[float, int, tuple[str, ...]]], list[tuple[str, ...]]]:
    """(files, dirs) under `.sent`, as relative part tuples.

    Recursive dir_fd walk, O_NOFOLLOW at every level: a symlinked
    stamp directory or file is neither followed nor collected, so it
    is never deleted through. Files carry (mtime, size, parts); dirs
    are every real subdirectory, for empty-dir reclaim.
    """
    files: list[tuple[float, int, tuple[str, ...]]] = []
    dirs: list[tuple[str, ...]] = []

    def walk(fd: int, base: Path, parts: tuple[str, ...]) -> None:
        try:
            entries = list(os.scandir(fd))
        except OSError:
            return
        for entry in entries:
            try:
                info = (base / entry.name).stat(follow_symlinks=False)
            except OSError:
                continue
            child_parts = (*parts, entry.name)
            if stat.S_ISREG(info.st_mode):
                files.append((info.st_mtime, info.st_size, child_parts))
            elif stat.S_ISDIR(info.st_mode):
                dirs.append(child_parts)
                child_fd = _open_child_dir(fd, entry.name)
                if child_fd is None:
                    continue
                try:
                    walk(child_fd, base / entry.name, child_parts)
                finally:
                    os.close(child_fd)

    sent_fd = _open_dir(sent)
    if sent_fd is None:
        return files, dirs
    try:
        walk(sent_fd, sent, ())
    finally:
        os.close(sent_fd)
    return files, dirs


def _unlink_under(sent: Path, parts: tuple[str, ...]) -> bool:
    """Unlink `parts` under `.sent`, opening each level O_NOFOLLOW."""
    fd = _open_dir(sent)
    if fd is None:
        return False
    try:
        for part in parts[:-1]:
            child_fd = _open_child_dir(fd, part)
            if child_fd is None:
                return False
            os.close(fd)
            fd = child_fd
        # Refuse anything that is no longer a regular file (a swap to
        # a symlink between collect and delete must not be unlinked
        # through -- unlink itself does not follow, but the size/mtime
        # accounting that chose this entry no longer describes it).
        info = os.stat(parts[-1], dir_fd=fd, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return False
        os.unlink(parts[-1], dir_fd=fd)
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


def _rmdir_under(sent: Path, parts: tuple[str, ...]) -> None:
    fd = _open_dir(sent)
    if fd is None:
        return
    try:
        for part in parts[:-1]:
            child_fd = _open_child_dir(fd, part)
            if child_fd is None:
                return
            os.close(fd)
            fd = child_fd
        with contextlib.suppress(OSError):
            os.rmdir(parts[-1], dir_fd=fd)
    finally:
        os.close(fd)


def sweep_outbox_archives(
    data_dir: Path,
    *,
    keep_days: int = OUTBOX_ARCHIVE_KEEP_DAYS,
    max_total_bytes: int = OUTBOX_ARCHIVE_MAX_BYTES,
    now: float | None = None,
) -> list[Path]:
    """Bound every workspace's `outbox/.sent/` archive (D04); return removed.

    The archive function itself lives in `agent.py`; this independent sweep
    is wired into `sweep_run_workspaces`, the existing jobs-startup
    retention entry, so it runs without touching the delivery path.
    Symlinks are never followed or deleted through: only regular files
    under a real `.sent` directory are candidates, reached by a
    dir_fd/O_NOFOLLOW walk at both workspace depths (see `_sent_dirs`),
    and emptied stamp directories are removed. Errors are ignored, as
    in `logs.prune`.
    """
    root = data_dir / "workspaces"
    if root.is_symlink() or not root.is_dir():
        return []
    clock = time.time() if now is None else now
    cutoff = clock - keep_days * 86400.0 if keep_days > 0 else None
    # (mtime, size, sent_dir, parts) for every archived regular file.
    entries: list[tuple[float, int, Path, tuple[str, ...]]] = []
    sent_dirs = _sent_dirs(root)
    dirs_by_sent: dict[Path, list[tuple[str, ...]]] = {}
    for sent in sent_dirs:
        files, dirs = _collect_sent_files(sent)
        dirs_by_sent[sent] = dirs
        entries.extend((mtime, size, sent, parts) for mtime, size, parts in files)
    entries.sort(key=lambda entry: (entry[0], entry[1], str(entry[2]), entry[3]))
    removed: list[Path] = []
    survivors: list[tuple[float, int, Path, tuple[str, ...]]] = []
    total = 0
    for mtime, size, sent, parts in entries:
        if cutoff is not None and mtime < cutoff and _unlink_under(sent, parts):
            removed.append(sent.joinpath(*parts))
            continue
        survivors.append((mtime, size, sent, parts))
        total += size
    if max_total_bytes > 0:
        for _mtime, size, sent, parts in survivors:
            if total <= max_total_bytes:
                break
            if not _unlink_under(sent, parts):
                continue
            total -= size
            removed.append(sent.joinpath(*parts))
    # Reclaim emptied stamp directories (deepest first), never `.sent`
    # itself or anything above it.
    for sent in sent_dirs:
        for parts in sorted(dirs_by_sent.get(sent, []), key=len, reverse=True):
            _rmdir_under(sent, parts)
    return removed


def prune_keyed_workspaces(
    data_dir: Path,
    *,
    max_per_platform: int,
    in_use: Callable[[Path], bool] = lambda _path: False,
) -> list[Path]:
    """Cap keyed workspaces per platform, least-recently-touched first (D12).

    Opt-in through `jobs.keyed_workspace_max`. A keyed workspace is a job's
    continuity, and a producer that mints a key per poll leaves one per poll,
    so a cap bounds the disk. It deletes data the docs otherwise promise to
    keep, so no build turns it on by itself: a hidden 500 default deleted 324
    workspaces on a deployed host at upgrade on 2026-12-19.

    Keyed workspaces (direct children of `workspaces/<platform>/`, excluding
    `__runs/` and the Slack aggregate containers `dm`/`channel`/`mpim`,
    whose children are conversations rather than one keyed workspace)
    are continuity, so there is no age bound — only this total count.
    Deletion reuses `_discard_workspace`, so the backend session
    directory goes with the workspace. The walk is dir_fd/O_NOFOLLOW
    at every level.
    """
    root = data_dir / "workspaces"
    if max_per_platform <= 0 or root.is_symlink() or not root.is_dir():
        return []
    removed: list[Path] = []
    root_fd = _open_dir(root)
    if root_fd is None:
        return []
    try:
        platforms = _child_dirs(root_fd, root)
        for platform, _mtime in platforms:
            platform_fd = _open_child_dir(root_fd, platform)
            if platform_fd is None:
                continue
            try:
                keyed = [
                    (mtime, root / platform / name)
                    for name, mtime in _child_dirs(platform_fd, root / platform)
                    if name != RUNS_DIRNAME and name not in AGGREGATE_DIRNAMES
                ]
            finally:
                os.close(platform_fd)
            keyed.sort()
            for _mtime, workspace in keyed[: max(0, len(keyed) - max_per_platform)]:
                if in_use(workspace):
                    continue
                _discard_workspace(workspace)
                removed.append(workspace)
                logger.warning(
                    "jobs: pruned keyed workspace %s over the %d-per-platform cap",
                    workspace,
                    max_per_platform,
                )
    finally:
        os.close(root_fd)
    return removed


def sweep_run_workspaces(
    data_dir: Path,
    *,
    days: int,
    keyed_max: int = 0,
    in_use: Callable[[Path], bool] = lambda _path: False,
) -> list[Path]:
    """Delete one-shot workspaces last touched over `days` ago; return what went.
    `days` of 0 or less disables the age sweep. Blocking; call it off the
    event loop.

    Scoped to `__runs/`, so a keyed job's workspace is never an age
    candidate however long its key stays quiet. That workspace *is* the
    continuity for the next job with the same key, and age cannot tell
    "abandoned" from "waiting" — a ticket nobody touched for two months
    still wants turn 2 to resume turn 1.

    Modification time, not the directory name: a run id is a uuid and carries no
    date. A run usually has a fresh mtime while it executes, but not always: a
    job with no time limit can outlive a short `days`. The worker also runs this
    daily while jobs run, so `in_use` is asked right before each deletion, here
    and in the keyed prune, and a workspace a running job holds is skipped.

    This is also the existing startup retention entry, so the total-size
    bounds ride it (D04/D12): outbox `.sent` archives and the keyed
    workspace count cap are swept here even when `days<=0` — opting out of
    age retention is not opting into unbounded growth. Their removals are
    logged, not returned, keeping this function's contract (the one-shot
    workspaces that went).

    Errors are ignored, as in `logs.prune`: retention must never take the worker
    down. The walk is dir_fd/O_NOFOLLOW at every level, so a symlinked
    platform or `__runs` cannot aim the sweep outside the tree.
    """
    root = data_dir / "workspaces"
    if root.is_symlink() or not root.is_dir():
        return []
    try:
        archived = sweep_outbox_archives(data_dir)
        if archived:
            logger.info("jobs: swept %d outbox archive file(s)", len(archived))
    except Exception:
        logger.exception("jobs: outbox archive sweep failed")
    if keyed_max > 0:
        try:
            prune_keyed_workspaces(data_dir, max_per_platform=keyed_max, in_use=in_use)
        except Exception:
            logger.exception("jobs: keyed workspace prune failed")
    if days <= 0:
        return []
    cutoff = time.time() - days * 86400.0
    removed: list[Path] = []
    root_fd = _open_dir(root)
    if root_fd is None:
        return []
    try:
        for platform, _mtime in _child_dirs(root_fd, root):
            platform_fd = _open_child_dir(root_fd, platform)
            if platform_fd is None:
                continue
            try:
                runs_fd = _open_child_dir(platform_fd, RUNS_DIRNAME)
                if runs_fd is None:
                    continue
                try:
                    candidates = [
                        root / platform / RUNS_DIRNAME / name
                        for name, mtime in _child_dirs(
                            runs_fd, root / platform / RUNS_DIRNAME
                        )
                        if mtime < cutoff
                    ]
                finally:
                    os.close(runs_fd)
            finally:
                os.close(platform_fd)
            for workspace in sorted(candidates):
                if in_use(workspace):
                    continue
                _discard_workspace(workspace)
                removed.append(workspace)
    finally:
        os.close(root_fd)
    return removed


def _evaluate_response(job: Job, response: agent.Response) -> Result:
    """Keep the reply and tool count when a configured success condition fails."""
    usage: dict[str, int | str | None] | None = None
    if job.origin.get("kind") == "cron" and job.origin.get("record_usage") is True:
        measured = bool(response.tokens_in or response.tokens_out)
        usage = {
            "model": response.model or None,
            "input_tokens": response.tokens_in if measured else None,
            "cached_input_tokens": response.cached_input_tokens,
            "output_tokens": response.tokens_out if measured else None,
        }
    tool_calls = sum(response.tool_counts.values())
    if job.min_tool_calls and tool_calls < job.min_tool_calls:
        return Result(
            ok=False,
            text=(
                f"Job did nothing: made {tool_calls} tool "
                f"call{'' if tool_calls == 1 else 's'}, below the floor of "
                f"{job.min_tool_calls}.\n{response.body}"
            ),
            usage=usage,
            tool_calls=tool_calls,
        )
    if job.success_marker is not None:
        first_line = next(
            (line for line in response.body.splitlines() if line.strip()), None
        )
        # Markdown hard breaks can add trailing spaces to a standalone marker.
        if first_line is None or (
            first_line != job.success_marker
            and first_line.rstrip(" \t") != job.success_marker
        ):
            return Result(
                ok=False,
                text=f"Job missing success marker {job.success_marker!r} on the first nonblank reply line.\n{response.body}",
                usage=usage,
                tool_calls=tool_calls,
            )
    return Result(ok=True, text=response.body, usage=usage, tool_calls=tool_calls)


def _failure_signals(
    workspace: Path,
    session_uuid: str,
    prompt: str,
    timeout: float | None,
    profile: agent.AgentProfile,
) -> str:
    """Deterministic notes about a failed run, or "" when there are none.

    Opt-in. The alert an operator reads carries whatever the CLI said, which for
    a timeout is only that it timed out; these say whether the agent finished,
    where the time went, and whether the work ever started.

    The backend comes from the job's own resolved profile, not the daemon's
    global config: an entry running a profile that switched backends would
    otherwise be diagnosed against a transcript format it never wrote. A backend
    with no reader gets no signals rather than a guess.

    Guarded whole: a diagnosis is a courtesy on a path that is already failing,
    so a broken read must not replace the real error with its own traceback.
    """
    if settings.get("JOBS_DIAGNOSE_FAILURES", "").lower() not in {"1", "true", "yes"}:
        return ""
    try:
        signals = transcript.diagnose(
            profile.backend, workspace, session_uuid, prompt=prompt, timeout_s=timeout
        )
    except Exception:
        logger.exception("jobs: could not diagnose the failed run")
        return ""
    return "".join(f"\n- {signal}" for signal in signals)


@dataclass
class OrchestratorAgentRunner:
    """`AgentRunner` that drives `agent.run` in a fresh per-job workspace.

    `data_dir` roots the workspaces: `<data_dir>/workspaces/<platform>/__runs/<run>`
    for a one-shot, `<data_dir>/workspaces/<platform>/<key>` for a keyed job.
    `user_name` / `channel_context` / `timeout` are passed straight to
    `agent.run`. The composition root (`cli.py`) passes a function that reads
    `jobs.timeout`, so each job reads the current value when it starts and an
    edit applies from the next job. The other two keep the defaults below.
    """

    data_dir: Path
    timeout: float | Callable[[], float | None] | None = agent.DEFAULT_TIMEOUT
    user_name: str = "jobs"
    channel_context: str = "jobs"
    # job_id -> {session_uuid, workspace, key, started_at_monotonic}, for the
    # heartbeat: the dashboard's jobs watch pane resolves a running job's live
    # session from this. Populated when a run starts, cleared when it ends —
    # including on cancel, via the finally below.
    in_flight: dict[str, dict] = field(default_factory=dict)
    # The jobs daemon's sandbox services. None when the daemon runs none, which
    # leaves a job exactly as it was: no broker env, the real binaries on PATH.
    brokers: JobBrokers | None = None

    def _timeout(self) -> float | None:
        if self.timeout is None or isinstance(self.timeout, (int, float)):
            return self.timeout
        return self.timeout()

    async def run(self, job: Job) -> Result:
        # The sandbox settings this job runs under, held for all of it. An edit
        # applies from the next job.
        try:
            sandbox_token = sandbox.pin_turn()
        except sandbox.SandboxModeError as exc:
            logger.error("jobs: job=%s refused: %s", job.id, exc)
            return Result(ok=False, text=f"Job refused: {exc}")
        try:
            return await self._run_routed(job)
        finally:
            sandbox.reset_turn(sandbox_token)

    async def _run_routed(self, job: Job) -> Result:
        mode = sandbox_routes.policy().job(job.origin)
        with sandbox_routes.use(
            mode,
            self.brokers.urls if mode and self.brokers else None,
            target=sandbox_routes.target_for(job.origin),
        ):
            if self.brokers is not None:
                try:
                    await self.brokers.ensure()
                except sandbox.SandboxUnavailable:
                    sandbox_ops.failure("unavailable", sandbox_routes.turn())
                    return Result(
                        ok=False,
                        text=(
                            "Job refused: the sandbox could not be set up, so the "
                            "job did not run. The jobs log has the reason."
                        ),
                    )
            logger.info("jobs: job=%s sandbox=%s", job.id, sandbox.mode())
            result = await self._run_job(job)
            if not result.ok and sandbox.enabled():
                sandbox_ops.failure(
                    sandbox_ops.classify(result.text), sandbox_routes.turn()
                )
            return result

    async def _run_job(self, job: Job) -> Result:
        # A keyed job's run id IS its session key, which is what makes the
        # workspace and the session uuid below stable across runs. An unkeyed one
        # gets a random id it will never see again.
        # `platform` is joined into the workspace path verbatim. The queue
        # refuses a traversal value at enqueue and at claim; this is the
        # last gate before the path is built, for a job that reached the
        # runner some other way.
        if not is_safe_path_segment(job.platform):
            logger.error("jobs: refusing unsafe platform %r", job.platform)
            return Result(
                ok=False, text=f"Job failed: unsafe platform {job.platform!r}"
            )
        keyed = job.session_key is not None
        run_id = safe_segment(job.session_key) if job.session_key else uuid4().hex
        platform_dir = self.data_dir / "workspaces" / job.platform
        workspace = (
            platform_dir / run_id if keyed else platform_dir / RUNS_DIRNAME / run_id
        )
        ensure_private_dir(platform_dir)
        ensure_private_dir(workspace)
        # Host the run in its own tmux server, the same as a chat turn, so the
        # TUI can mirror a job nobody is watching in a conversation. The name
        # carries the key rather than the run id, because the key is what an
        # operator recognises in the watch list; an unkeyed job falls back to the
        # id, which is at least unique.
        # None when hosting is off, tmux is absent, or the socket path would not
        # fit an address: every one of those means an unhosted turn, not a failed
        # one.
        if tmux.hosting_available():
            # Socket directory private before tmux binds in it: the
            # socket is a command channel to every hosted pane.
            ensure_private_dir(tmux.panes_root())
            ensure_private_dir(tmux.socket_path().parent)
            pane = tmux.pane_for(tmux.job_session_name(run_id))
        else:
            pane = None
        env_token = None
        job_services = contextlib.AsyncExitStack()
        try:
            # Resolved once, before the brokers, because the relay they open has
            # to bridge this profile's model server. Used again for the session
            # seed and the run. A bad profile name is the operator's typo, so it
            # reports as a failed job with the name in it rather than as a
            # traceback.
            try:
                profile = agent.resolve_profile(job.profile)
            except ValueError as exc:
                logger.error("jobs: %s", exc)
                return Result(ok=False, text=f"Job failed: {exc}")
            overrides = dict(pane.env) if pane is not None else {}
            if self.brokers is not None:
                # The command token, egress proxy and Linux relay a chat turn gets,
                # held for this run only.
                overrides.update(
                    await job_services.enter_async_context(
                        self.brokers.for_job(
                            workspace,
                            run_id,
                            sandbox.model_endpoint_env(profile.mode),
                        )
                    )
                )
            if overrides:
                env_token = sandbox.session_env(overrides)
            # Keyed on `job.key`, the same field that names the unit of work in the
            # log line below: a poller aimed at one tracker can run its own
            # instructions without every other job inheriting them.
            agent.ensure_persona(
                workspace,
                agent.persona_for("jobs", (job.key,) if job.key else ()),
            )
            # The profile is part of the session identity, so an entry that
            # changes model starts a fresh transcript rather than resuming one
            # the new model never wrote.
            session_uuid = str(
                uuid5(
                    NAMESPACE_URL,
                    f"{job.platform}/{current_backend_key(profile)}/{run_id}",
                )
            )
            self.in_flight[job.id] = {
                "session_uuid": session_uuid,
                "workspace": str(workspace),
                "key": job.key,
                "started_at_monotonic": time.monotonic(),
            }
            # `None` on the job means "use the runner's configured limit", not
            # "no limit" — only JOBS_TIMEOUT can say the latter.
            timeout = job.timeout if job.timeout is not None else self._timeout()
            try:
                response = await agent.run(
                    workspace=workspace,
                    session_uuid=session_uuid,
                    prompt=job.prompt,
                    platform=job.platform,
                    user_name=self.user_name,
                    # The key names the actual unit of work, which is what makes
                    # a log line traceable back to a ticket; the constant is the
                    # fallback for jobs that have no key.
                    channel_context=job.key or self.channel_context,
                    timeout=timeout,
                    profile=profile,
                )
            except ClaudeUnavailableError as exc:
                logger.warning("jobs: agent unavailable: %s", exc)
                return Result(ok=False, text=f"Claude is unavailable: {exc}")
            except Exception as exc:  # NOT BaseException — CancelledError propagates
                logger.exception("jobs: agent run failed")
                notes = _failure_signals(
                    workspace, session_uuid, job.prompt, timeout, profile
                )
                # Signals lead, the CLI's own text follows. `_alert_body` caps
                # the alert at 500 characters from the tail, and a backend that
                # dumps its banner on failure is unbounded — appending would
                # put the diagnosis exactly where truncation eats it. With no
                # signals the text is byte-identical to what it always was.
                text = f"Job failed:{notes}\n{exc}" if notes else f"Job failed: {exc}"
                return Result(ok=False, text=text)
            return _evaluate_response(job, response)
        finally:
            self.in_flight.pop(job.id, None)
            if env_token is not None:
                sandbox.reset_session_env(env_token)
            await job_services.aclose()
            if pane is not None:
                # Ends the server, which is the only reap that reaches a process
                # the agent left running inside the pane.
                tmux.kill(pane)
            # No workspace is deleted here, keyed or not.
            #
            # A keyed job's workspace and session ARE its continuity: the next run
            # with this key has to find them. Growth is bounded by the number of
            # distinct keys rather than by the number of runs.
            #
            # An unkeyed job's workspace is dead the moment the run ends — the run
            # id is a uuid nothing records, so nothing can ask for it again — but
            # it is kept anyway, until `sweep_run_workspaces` retires it at
            # startup. What a failed 3am run left on disk is worth more than the
            # bytes, and isolation does not depend on the delete: the next run
            # gets its own uuid regardless.
            #
            # Deleting here was also the wrong place for it. This runs on the
            # shutdown path, where an agent that cloned a repo leaves a tree whose
            # rmtree takes seconds, and that is the same 5s grace the in-flight
            # cancel needs to reap the agent's process tree. Losing that race meant
            # a SIGKILLed worker and an orphaned agent CLI still holding
            # bypassPermissions.

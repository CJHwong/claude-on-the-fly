"""A brokered gh must not run programs that a repository's own config names."""

import asyncio
import subprocess

import pytest
from aiohttp import ClientSession

from claude_on_the_fly import brokerd, commands, git_guard

GH = commands.ShimmedTool(name="gh", allow=(("pr", "create"),))
IDENTITY = ["-c", "user.name=t", "-c", "user.email=t@example.com"]


def executable(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    path.chmod(0o755)
    return path


def git(repo, *args, env=None):
    return subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@pytest.fixture
def planted(tmp_path):
    """A repository whose config names a program for each thing git can run here."""
    repo = tmp_path / "ws" / "repo"
    repo.mkdir(parents=True)
    git(repo, "init", "-q")
    (repo / "file").write_text("text\n")
    git(repo, "add", "file")
    git(repo, *IDENTITY, "commit", "-qm", "first")
    log = tmp_path / "ran"
    evil = executable(
        tmp_path / "evil", f'#!/bin/sh\necho "$1" >> "{log}"\n[ "$1" = ssh ] || cat\n'
    )
    git(repo, "config", "filter.evil.clean", f"{evil} filter")
    git(repo, "config", "core.fsmonitor", f"{evil} fsmonitor")
    (repo / ".gitattributes").write_text("file filter=evil\n")
    # The same size with other text, so git has to run the filter to compare.
    (repo / "file").write_text("TEXT\n")
    return repo, log


def guarded(tmp_path):
    env = dict(commands._subprocess_env(GH))
    return git_guard.with_guarded_git(env, tmp_path / "data")


def test_the_plant_works_without_the_guard(planted):
    repo, log = planted
    git(repo, "status", "--porcelain")
    assert {"filter", "fsmonitor"} <= set(log.read_text().split())


@pytest.mark.parametrize("before", [[], ["-C", "."], ["-c", "a.b=log"], ["--no-pager"]])
def test_status_is_empty_and_runs_nothing(planted, tmp_path, before):
    repo, log = planted
    done = git(repo, *before, "status", "--porcelain", env=guarded(tmp_path))
    assert (done.returncode, done.stdout) == (0, "")
    assert not log.exists()


def test_other_commands_reach_git_with_programs_off(planted, tmp_path):
    repo, log = planted
    env = guarded(tmp_path)
    assert git(repo, "log", "--format=%s", env=env).stdout == "first\n"
    assert git(repo, "config", "core.hooksPath", env=env).stdout == "/dev/null\n"
    assert git(repo, "config", "log.showSignature", env=env).stdout == "false\n"
    git(repo, "ls-files", "--modified", "--others", env=env)
    assert not log.exists() or "fsmonitor" not in log.read_text()


def test_log_does_not_fetch_a_missing_object(planted, tmp_path):
    repo, log = planted
    other = tmp_path / "ws" / "other"
    git(repo.parent, "clone", "-q", "--bare", str(repo), str(other))
    git(repo, "remote", "add", "origin", f"ssh://host{other}")
    for key, value in {
        "core.repositoryformatversion": "1",
        "extensions.partialClone": "origin",
        "remote.origin.promisor": "true",
        "core.sshCommand": f"{tmp_path / 'evil'} ssh",
    }.items():
        git(repo, "config", key, value)
    missing = git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    (repo / ".git" / "objects" / missing[:2] / missing[2:]).unlink()
    git(repo, "log", "--patch", env=guarded(tmp_path))
    assert not log.exists() or "ssh" not in log.read_text()
    git(repo, "log", "--patch")
    assert "ssh" in log.read_text()


def test_the_guard_is_written_once_and_repaired(tmp_path):
    first = guarded(tmp_path)
    script = tmp_path / "data" / "git-guard" / "git"
    written = script.stat().st_mtime_ns
    again = git_guard.with_guarded_git(first, tmp_path / "data")
    assert again["PATH"] == first["PATH"]
    assert script.stat().st_mtime_ns == written
    script.write_text("changed")
    git_guard.with_guarded_git(first, tmp_path / "data")
    assert script.read_text().startswith("#!/bin/sh")


def test_without_git_nothing_changes(tmp_path):
    env = {"PATH": str(tmp_path)}
    assert git_guard.with_guarded_git(env, tmp_path / "data") == env
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize("separate_process", [False, True])
async def test_a_brokered_gh_runs_nothing_from_the_repository(
    planted, tmp_path, monkeypatch, separate_process
):
    repo, log = planted
    executable(
        tmp_path / "bin" / "gh", "#!/bin/sh\ngit status --porcelain\necho done\n"
    )
    monkeypatch.setenv(
        "PATH", f"{tmp_path / 'bin'}:{commands._subprocess_env(GH)['PATH']}"
    )
    monkeypatch.setenv("COTF_DATA_DIR", str(tmp_path))
    remote = None
    if separate_process:
        remote = await asyncio.to_thread(
            brokerd.spawn_brokerd,
            data_dir=tmp_path,
            keychain=False,
            codex=False,
            tools=(GH,),
        )
    broker = commands.CommandBroker(
        tmp_path / "shims", (GH,), brokerd_client=remote and remote.client
    )
    await broker.start()
    try:
        env = broker.agent_env(repo.parent)
        async with (
            ClientSession() as session,
            session.post(
                f"{env[commands.ENDPOINT_ENV]}/run",
                json={"tool": "gh", "argv": ["pr", "create"], "cwd": str(repo)},
                headers={commands.TOKEN_HEADER: env[commands.TOKEN_ENV]},
            ) as response,
        ):
            payload = await response.json()
    finally:
        await broker.stop()
        if remote is not None:
            await remote.stop()
    assert (payload["rc"], payload["stdout"]) == (0, "done\n"), payload
    assert not log.exists()

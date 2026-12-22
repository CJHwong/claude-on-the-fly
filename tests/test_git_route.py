"""git from inside the jail: what the route permits, the login it adds, and a real
clone and push through a real broker to a local git server."""

import asyncio
import base64
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest
from aiohttp import ClientSession, web

from claude_on_the_fly import broker, brokerd, git_route, sandbox, settings
from claude_on_the_fly.broker import Broker, Route

PERMITS = git_route.GitHubCalls(frozenset({"acme"}))
PULL = [("service", "git-upload-pack")]
PUSH = [("service", "git-receive-pack")]


@pytest.mark.parametrize(
    ("method", "tail", "query"),
    [
        ("GET", "acme/app.git/info/refs", PULL),
        ("GET", "Acme/app/info/refs", PUSH),
        ("POST", "acme/app.git/git-upload-pack", []),
        ("POST", "acme/.github/git-receive-pack", []),
    ],
)
def test_git_calls_for_a_listed_owner_are_permitted(method, tail, query):
    assert PERMITS(method, tail, query)


@pytest.mark.parametrize(
    ("method", "tail", "query"),
    [
        ("GET", "other/app.git/info/refs", PULL),
        ("GET", "acme/../other/app/info/refs", PULL),
        ("GET", "acme/../info/refs", PULL),
        ("GET", "acme/app/x/info/refs", PULL),
        ("GET", "acme/a%2fb/info/refs", PULL),
        ("GET", "acme/app/info/refs\n", PULL),
        ("GET", "acme/app/info/refs", []),
        ("GET", "acme/app/info/refs", [("service", "other")]),
        ("GET", "acme/app/info/refs", [*PULL, *PUSH]),
        ("POST", "acme/app/info/refs", PULL),
        ("GET", "acme/app/git-upload-pack", []),
        ("POST", "acme/app/git-receive-pack", PULL),
        ("GET", "acme/app/settings", []),
        ("POST", "login/oauth/access_token", []),
        ("GET", "", []),
    ],
)
def test_anything_else_is_not(method, tail, query):
    assert not PERMITS(method, tail, query)


def test_owners_are_read_from_settings_and_bad_names_are_dropped(monkeypatch, caplog):
    monkeypatch.setenv(git_route.OWNERS_SETTING, "Acme, ,a/b,my-org")
    assert git_route.owners() == {"acme", "my-org"}
    assert "a/b" in caplog.text


def test_no_owner_means_no_route(monkeypatch):
    monkeypatch.delenv(git_route.OWNERS_SETTING, raising=False)
    assert git_route.routes() == []


def test_the_setting_is_a_restart_required_list():
    assert settings.FIELDS["broker.git_owners"].sep == ","
    assert "broker.git_owners" in settings.RESTART_REQUIRED


def test_brokerd_hosts_the_route_only_when_it_brokers_keys(monkeypatch):
    monkeypatch.setenv(git_route.OWNERS_SETTING, "acme")
    monkeypatch.setattr(broker, "routes_from_keychain", lambda routes: [])
    hosted = brokerd._hosted_routes(keychain=True, codex=False)
    assert git_route.PREFIX in [route.prefix for route in hosted]
    without = brokerd._hosted_routes(keychain=False, codex=False)
    assert git_route.PREFIX not in [route.prefix for route in without]


async def test_the_in_process_broker_hosts_the_route(monkeypatch):
    monkeypatch.setenv(git_route.OWNERS_SETTING, "acme")
    monkeypatch.setenv("COTF_BROKER_PRIVSEP", "legacy")
    monkeypatch.setattr(broker, "routes_from_keychain", lambda routes: [])
    monkeypatch.setattr(os, "environ", dict(os.environ))
    started = await broker.start_default_broker(None)
    try:
        assert git_route.BASE_URL_ENV in started.base_url_env()
    finally:
        await started.stop()


def test_git_environment_is_empty_without_a_route():
    assert git_route.git_environment({}, Path("/nonexistent")) == {}


def test_the_agent_is_told_about_git_only_when_it_works(monkeypatch, tmp_path):
    monkeypatch.setattr(sandbox, "mode", lambda: "jail")
    monkeypatch.delenv(git_route.OWNERS_SETTING, raising=False)
    assert "git works with" not in sandbox.agent_guidance(tmp_path)
    monkeypatch.setenv(git_route.OWNERS_SETTING, "acme")
    assert "of these owners: acme." in sandbox.agent_guidance(tmp_path)
    monkeypatch.setattr(sandbox.sandbox_routes, "profile", lambda: object())
    assert "git works with" not in sandbox.agent_guidance(tmp_path)


def test_the_template_is_rewritten_only_when_it_changed(tmp_path):
    env = {git_route.BASE_URL_ENV: "http://127.0.0.1:1/x"}
    git_route.git_environment(env, tmp_path)
    patterns = tmp_path / ".git-template/info/sparse-checkout"
    first = patterns.stat().st_ino
    git_route.git_environment(env, tmp_path)
    assert patterns.stat().st_ino == first
    patterns.write_text("old")
    git_route.git_environment(env, tmp_path)
    assert patterns.read_text() == git_route._CLONE_PATTERNS
    assert [entry.name for entry in patterns.parent.iterdir()] == ["sparse-checkout"]


async def test_a_clone_leaves_out_every_file_the_jail_protects(tmp_path):
    protected = [
        name for name in sandbox._PROJECT_WRITE_DENIES if not name.startswith(".git/")
    ]
    origin = tmp_path / "origin"
    for name in protected:
        inside = "/file" if name in sandbox._PROJECT_WRITE_DENY_DIRS else ""
        for path in (origin / f"{name}{inside}", origin / f"deep/er/{name}{inside}"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("x")
    (origin / "deep/default.env.json").write_text("x")
    kept = {"README.md", ".claude/rules/r.md", "deep/er/a.py", ".gitignore"}
    for name in kept:
        (origin / name).parent.mkdir(parents=True, exist_ok=True)
        (origin / name).write_text("x")
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        **{f"GIT_{who}_NAME": "t" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "t@example.com" for who in ("AUTHOR", "COMMITTER")},
    }
    await git(origin, env, "init", "-q")
    await git(origin, env, "add", "-Af")
    await git(origin, env, "commit", "-qm", "all")
    await git(origin, env, "branch", "other")
    url = {git_route.BASE_URL_ENV: "http://127.0.0.1:1/x"}
    env |= git_route.git_environment(url, tmp_path / "shims")
    code, output = await git(tmp_path, env, "clone", "-q", str(origin), "copy")
    assert code == 0, output
    copy = tmp_path / "copy"
    found = {
        str(path.relative_to(copy))
        for path in copy.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(copy).parts
    }
    assert found == kept
    assert await git(copy, env, "status", "--short") == (0, "")
    assert await git(copy, env, "show", "HEAD:.pre-commit-config.yaml") == (0, "x")
    # Switching to a remote branch must not need .git/config.
    before = (copy / ".git/config").read_text()
    code, output = await git(copy, env, "switch", "other")
    assert code == 0, output
    assert (copy / ".git/config").read_text() == before


@pytest.mark.parametrize(("mode", "present"), [("jail", True), ("env", False)])
def test_only_a_jailed_turn_gets_the_git_settings(monkeypatch, mode, present):
    monkeypatch.setenv("COTF_SANDBOX", mode)
    monkeypatch.setattr(sandbox, "mode", lambda: mode)
    monkeypatch.setattr(sandbox, "enabled", lambda: True)
    monkeypatch.setenv(git_route.BASE_URL_ENV, "http://127.0.0.1:1/_session/t/git")
    env = sandbox._curated_env()
    assert ("GIT_CONFIG_COUNT" in env) is present


def fake_gh(directory: Path, body: str) -> None:
    script = directory / "gh"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def gh_directory(tmp_path, monkeypatch):
    directory = tmp_path / "bin"
    directory.mkdir()
    monkeypatch.setenv("PATH", f"{directory}:{os.environ['PATH']}")
    return directory


def basic(token: str) -> dict[str, str]:
    encoded = base64.b64encode(f"x-access-token:{token}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


async def test_the_login_is_read_once_then_again_after_a_refusal(gh_directory):
    login = git_route.GitHubLogin()
    fake_gh(gh_directory, 'echo "$*" >> "$0.calls"; echo first')
    assert await login.headers() == basic("first")
    assert await login.headers() == basic("first")
    calls = (gh_directory / "gh.calls").read_text().splitlines()
    assert calls == ["auth token --hostname github.com"]
    assert not await login.recover(basic("first"))
    fake_gh(gh_directory, "echo second")
    assert await login.recover(basic("first"))
    assert await login.headers() == basic("second")


@pytest.mark.parametrize("body", ["exit 1", "true", "echo x; exit 4"])
async def test_no_login_is_an_error(gh_directory, body):
    fake_gh(gh_directory, body)
    with pytest.raises(RuntimeError, match="no login"):
        await git_route.GitHubLogin().headers()


async def test_a_login_command_that_hangs_is_stopped(gh_directory, monkeypatch):
    fake_gh(gh_directory, "exec sleep 30")
    monkeypatch.setattr(git_route, "_COMMAND_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        await git_route.GitHubLogin().headers()


class FixedLogin:
    async def headers(self):
        return basic("host-login")

    async def recover(self, sent):
        return False


def git_server(root: Path, seen: list[str]) -> web.Application:
    """`git http-backend` behind HTTP, requiring the host login."""

    async def handle(request: web.Request) -> web.Response:
        seen.append(f"{request.method} {request.path}")
        encoding = request.headers.get("Content-Encoding", "")
        if request.headers.get("Authorization") != basic("host-login")["Authorization"]:
            return web.Response(status=401)
        body = await request.read()
        process = await asyncio.create_subprocess_exec(
            "git",
            "http-backend",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env={
                "PATH": os.environ["PATH"],
                "GIT_PROJECT_ROOT": str(root),
                "GIT_HTTP_EXPORT_ALL": "1",
                "REMOTE_USER": "host",
                "REQUEST_METHOD": request.method,
                "PATH_INFO": request.path,
                "QUERY_STRING": request.query_string,
                "CONTENT_TYPE": request.headers.get("Content-Type", ""),
                "CONTENT_LENGTH": str(len(body)),
                "HTTP_CONTENT_ENCODING": encoding,
                "HTTP_GIT_PROTOCOL": request.headers.get("Git-Protocol", ""),
            },
        )
        output, _ = await process.communicate(body)
        head, _, payload = output.partition(b"\r\n\r\n")
        headers = dict(line.split(": ", 1) for line in head.decode().splitlines())
        status = int(headers.pop("Status", "200").split()[0])
        return web.Response(status=status, headers=headers, body=payload)

    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.router.add_route("*", "/{tail:.*}", handle)
    return app


async def git(cwd: Path, env: dict[str, str], *arguments: str) -> tuple[int, str]:
    process = await asyncio.create_subprocess_exec(
        "git",
        *arguments,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    output, _ = await process.communicate()
    return process.returncode or 0, output.decode()


@pytest.mark.skipif(shutil.which("git") is None, reason="git is not installed")
async def test_real_git_clones_and_pushes_through_the_broker(tmp_path):
    seen: list[str] = []
    root = tmp_path / "server"
    for owner in ("acme", "other"):
        subprocess.run(
            ["git", "init", "-q", "--bare", "-b", "main", root / owner / "app.git"],
            check=True,
        )
    # Bodies as sent: a server that unpacked them would hide a wrong label.
    runner = web.AppRunner(git_server(root, seen), auto_decompress=False)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", 0).start()
    route = Route(
        prefix=git_route.PREFIX,
        upstream=f"http://localhost:{runner.addresses[0][1]}",
        header="",
        keychain_service="",
        base_url_env_var=git_route.BASE_URL_ENV,
        source=FixedLogin(),
        permits=PERMITS,
        max_response_bytes=git_route.MAX_RESPONSE_BYTES,
    )
    # The broker's own limit is far below the repository: the route's applies.
    served = Broker([route], max_response_bytes=1024)
    await served.start()
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "GIT_CONFIG_NOSYSTEM": "1",
        **{f"GIT_{who}_NAME": "t" for who in ("AUTHOR", "COMMITTER")},
        **{f"GIT_{who}_EMAIL": "t@example.com" for who in ("AUTHOR", "COMMITTER")},
        **git_route.git_environment(served.base_url_env(), tmp_path / "shims"),
    }
    try:
        code, output = await git(
            tmp_path, env, "clone", "https://github.com/acme/app.git", "one"
        )
        assert code == 0, output
        one = tmp_path / "one"
        # Over 1 MB, git sends the pack in chunks after a probe request.
        (one / "big.bin").write_bytes(os.urandom(3 * 1024 * 1024))
        await git(one, env, "add", ".")
        await git(one, env, "commit", "-qm", "first")
        code, output = await git(one, env, "push", "origin", "HEAD:main")
        assert code == 0, output

        # git compresses a request over 1 KB, which this many branches produces.
        for number in range(60):
            await git(one, env, "commit", "-q", "--allow-empty", "-m", "more")
            await git(one, env, "branch", f"b{number}")
        code, output = await git(one, env, "push", "-q", "origin", "--all")
        assert code == 0, output

        code, output = await git(
            tmp_path, env, "clone", "git@github.com:acme/app.git", "two"
        )
        assert code == 0, output
        assert (tmp_path / "two/big.bin").stat().st_size == 3 * 1024 * 1024
        _, origin = await git(one, env, "config", "remote.origin.url")
        assert origin.strip() == "https://github.com/acme/app.git"

        seen.clear()
        code, output = await git(
            tmp_path, env, "clone", "https://github.com/other/app.git", "three"
        )
        assert code != 0
        assert "403" in output
        async with ClientSession() as client:
            url = f"{served.base_url_env()[git_route.BASE_URL_ENV]}/acme/app/settings"
            async with client.get(url) as response:
                assert response.status == 403
        assert seen == []
    finally:
        await served.stop()
        await runner.cleanup()

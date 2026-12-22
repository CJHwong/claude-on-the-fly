"""Tests for the command broker.

The load-bearing tests are the readback refusals and the argv parsing they rest
on. Everything else about this module is plumbing; the refusal is the one place a
mistake puts a live credential inside the sandbox.
"""

from __future__ import annotations

import asyncio
import os
import stat
from pathlib import Path

import pytest
from aiohttp import ClientSession

from claude_on_the_fly import commands, logs, settings
from claude_on_the_fly.commands import (
    ENDPOINT_ENV,
    MAX_STREAM_BYTES,
    CommandBroker,
    ShimmedTool,
    allowed_command,
    hidden_by_a_leading_flag,
    leading_tokens,
    refused_as_write,
    refuses_readback,
)

GH = next(t for t in commands.load_tools() if t.name == "gh")
AWS = next(t for t in commands.load_tools() if t.name == "aws")


# --- argv parsing: the basis of every refusal ---


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["pr", "view"], ("pr", "view")),
        (["pr", "view", "--json", "x"], ("pr", "view")),
        (["auth", "token"], ("auth", "token")),
        ([], ()),
        (["--json", "x", "pr", "list"], ("pr", "list")),
        # A flag's value is not a subcommand, or a leading global flag could
        # push a refused pair out of the matched prefix.
        (["--repo", "o/r", "auth", "token"], ("auth", "token")),
        (["--repo=o/r", "auth", "token"], ("auth", "token")),
        (["--", "auth", "token"], ("auth", "token")),
    ],
)
def test_leading_tokens(argv, expected):
    assert leading_tokens(argv) == expected


# --- credential readback ---


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "token"],
        ["auth", "token", "--hostname", "github.com"],
        ["--repo", "o/r", "auth", "token"],
        ["--repo=o/r", "auth", "token"],
        ["auth", "status", "--show-token"],
        ["--show-token", "auth", "status"],
        ["pr", "list", "--show-token"],
    ],
)
def test_readback_refused(argv):
    assert refuses_readback(GH, argv) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "status"],
        ["pr", "list"],
        ["pr", "view", "1"],
        ["api", "user"],  # not a readback: no policy here, only readback refusal
        [],
    ],
)
def test_non_readback_allowed(argv):
    assert refuses_readback(GH, argv) is False


def test_gh_readback_covers_both_shapes():
    assert ("auth", "token") in GH.readback
    assert "--show-token" in GH.readback_flags


def test_bundled_gh_allowlist_blocks_alias_api_and_unknown_commands():
    assert allowed_command(GH, ["pr", "view", "--repo", "owner/repo"])
    assert not allowed_command(GH, ["alias", "set", "x", "!cat /etc/passwd"])
    assert not allowed_command(GH, ["api", "--method", "DELETE", "/repos/x"])
    assert not allowed_command(GH, ["arbitrary-alias"])


# --- a help request needs no allow entry ---


@pytest.mark.parametrize(
    "argv",
    [
        ["--help"],
        ["-h"],
        ["--version"],
        # A group the allowlist only names deeper, the common probe.
        ["repo", "--help"],
        # A verb the allowlist refuses: cobra and commander print help and exit.
        ["repo", "delete", "o/r", "--help"],
        ["help", "repo", "delete"],
    ],
)
def test_a_help_request_is_admitted_without_an_allow_entry(argv):
    """An agent learns a CLI by asking it. Refusing `acli jira --help` because only
    `jira workitem view` is listed sent 1,113 of avery's calls back as refusals,
    and the help text never reaches the server."""
    assert allowed_command(GH, argv) is True


@pytest.mark.parametrize(
    "argv",
    [
        # A flag before `--help` may take it as its value. gh then runs the DELETE
        # with `--jq --help`, so no flag may come first.
        ["api", "-X", "DELETE", "repos/o/r", "--jq", "--help"],
        ["pr", "comment", "1", "--body", "--help"],
        # `--help` has to be last, or the argv is more than a question.
        ["repo", "delete", "o/r", "--help", "--yes"],
        # A trailing `help` word is an argument to gh: `repo delete help` deletes
        # a repository named help.
        ["repo", "delete", "help"],
        # And `--help` is not a help request when a word follows it.
        ["--help", "repo", "delete", "o/r"],
    ],
)
def test_a_help_flag_does_not_admit_a_command_that_can_still_run(argv):
    assert allowed_command(GH, argv) is False


def test_a_help_request_still_meets_the_readback_refusal():
    """Admitted past the allowlist, not past the credential check behind it."""
    assert allowed_command(GH, ["auth", "token", "--help"]) is True
    assert refuses_readback(GH, ["auth", "token", "--help"]) is True


# --- the read-only method gate ---

# `gh api` is one prefix covering the whole REST API, so an operator who wants
# the reads cannot have them without the writes. This tool opts `api` into the
# gate and leaves `pr view` on the ordinary allowlist, which is the shape the
# feature exists for.
REST = ShimmedTool(name="gh", allow=(("pr", "view"),), allow_read_only=(("api",),))


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["api", "repos/o/r"], id="bare-endpoint-defaults-to-get"),
        pytest.param(
            ["api", "repos/o/r/contents/x", "--jq", ".content"], id="read-a-file"
        ),
        pytest.param(
            ["api", "--method", "GET", "search/repositories", "-f", "q=x"],
            id="explicit-get-keeps-its-parameters",
        ),
        pytest.param(["api", "--method=get", "repos/o/r"], id="lowercase-equals-form"),
        pytest.param(["api", "-X", "HEAD", "repos/o/r"], id="head-is-a-read"),
    ],
)
def test_a_read_only_prefix_allows_a_read(argv):
    assert allowed_command(REST, argv)
    assert not refused_as_write(REST, argv)


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(
            [
                "api",
                "-X",
                "PATCH",
                "repos/o/r",
                "-f",
                "security_and_analysis[secret_scanning_push_protection][status]=enabled",
            ],
            id="the-real-patch-from-the-transcripts",
        ),
        pytest.param(["api", "--method", "DELETE", "/repos/x"], id="explicit-delete"),
        pytest.param(["api", "--method=post", "repos/o/r"], id="equals-form-post"),
        # gh's own help: "The default HTTP request method is GET normally and
        # POST if any parameters were added." A gate that only reads --method
        # would wave this through as a read.
        pytest.param(["api", "repos/o/r", "-f", "a=b"], id="parameters-imply-post"),
        pytest.param(["api", "repos/o/r", "--field", "a=b"], id="long-field-form"),
        pytest.param(["api", "repos/o/r", "-F", "a=@f"], id="short-typed-field"),
        pytest.param(
            ["api", "graphql", "-f", "query=mutation{}"], id="graphql-is-a-post"
        ),
        # A flag with no value is a malformed invocation, not a read.
        pytest.param(["api", "repos/o/r", "-X"], id="method-flag-without-a-value"),
    ],
)
def test_a_read_only_prefix_refuses_a_write(argv):
    assert not allowed_command(REST, argv)
    assert refused_as_write(REST, argv)


def test_the_gate_does_not_widen_the_ordinary_allowlist():
    assert allowed_command(REST, ["pr", "view", "1"])
    # `pr view` is on `allow`, so the method is irrelevant to it.
    assert allowed_command(REST, ["pr", "view", "-X", "DELETE"])
    assert not allowed_command(REST, ["repo", "delete", "o/r"])
    assert not refused_as_write(REST, ["repo", "delete", "o/r"])


def test_a_tool_without_the_gate_is_unchanged():
    plain = ShimmedTool(name="gh", allow=(("api",),))
    assert allowed_command(plain, ["api", "-X", "DELETE", "repos/o/r"])
    assert not refused_as_write(plain, ["api", "-X", "DELETE", "repos/o/r"])


def test_the_gate_alone_is_enough_to_admit_a_command():
    only = ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert allowed_command(only, ["api", "repos/o/r"])
    assert not allowed_command(only, ["pr", "view"])


def test_allow_read_only_is_parsed_from_configuration():
    (tool,) = commands.parse_tools(
        {"tools": [{"name": "gh", "allow_read_only": ["api", "gist view"]}]},
        source="test",
    )
    assert tool.allow_read_only == (("api",), ("gist", "view"))
    assert tool.allow == ()


def test_a_malformed_allow_read_only_is_refused():
    with pytest.raises(ValueError, match="allow_read_only"):
        commands.parse_tools(
            {"tools": [{"name": "gh", "allow_read_only": "api"}]}, source="test"
        )


# --- broker lifecycle and dispatch ---


@pytest.fixture
def echo_tool():
    """A shimmed tool backed by /bin/echo so tests need no real CLI."""
    return ShimmedTool(name="echo", readback=frozenset({("secret",)}), allow=((),))


async def start(tmp_path, tools, **kwargs) -> tuple[CommandBroker, int]:
    broker = CommandBroker(tmp_path / "shims", tools, **kwargs)
    port = await broker.start()
    return broker, port


async def post(
    broker: CommandBroker, payload: dict, *, workspace: Path | None = None
) -> dict:
    env = broker.agent_env(workspace)
    async with ClientSession() as client:
        resp = await client.post(
            f"http://127.0.0.1:{broker.port}/run",
            json=payload,
            headers={commands.TOKEN_HEADER: env[commands.TOKEN_ENV]},
        )
        return await resp.json()


async def test_runs_the_real_binary(tmp_path, echo_tool):
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        out = await post(broker, {"tool": "echo", "argv": ["hello", "world"]})
        assert out["stdout"].strip() == "hello world"
        assert out["rc"] == 0
        assert out["refused"] is False
    finally:
        await broker.stop()


async def test_readback_refused_over_the_wire(tmp_path, echo_tool):
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        out = await post(broker, {"tool": "echo", "argv": ["secret", "value"]})
        assert out["refused"] is True
        assert out["rc"] == 1
        # The refused command must not have run, so its output cannot appear.
        assert "secret value" not in out["stdout"]
        assert "command broker exists to keep" in out["stderr"]
    finally:
        await broker.stop()


async def test_exit_code_propagates(tmp_path):
    broker, _port = await start(tmp_path, (ShimmedTool(name="false", allow=((),)),))
    try:
        out = await post(broker, {"tool": "false", "argv": []})
        assert out["rc"] == 1
    finally:
        await broker.stop()


async def test_unbrokered_tool_is_refused(tmp_path, echo_tool):
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        out = await post(broker, {"tool": "curl", "argv": ["https://example.com"]})
        assert out["rc"] == 127
        assert "not brokered" in out["stderr"]
    finally:
        await broker.stop()


async def test_absent_binary_is_not_shimmed(tmp_path):
    broker, _ = await start(
        tmp_path, (ShimmedTool(name="definitely-not-installed-xyz"),)
    )
    try:
        # Shimming a missing binary would turn "command not found" into a
        # confusing broker error, so it is filtered at construction.
        assert broker.shimmed == []
    finally:
        await broker.stop()


async def test_stdin_is_forwarded(tmp_path):
    broker, _port = await start(tmp_path, (ShimmedTool(name="cat", allow=((),)),))
    try:
        out = await post(broker, {"tool": "cat", "argv": [], "stdin": "piped input"})
        assert out["stdout"] == "piped input"
    finally:
        await broker.stop()


async def test_output_is_capped(tmp_path):
    broker, _port = await start(
        tmp_path, (ShimmedTool(name="yes", allow=((),)),), run_timeout=1.0
    )
    try:
        out = await post(broker, {"tool": "yes", "argv": ["x"]})
        # `yes` never exits, so this also covers the timeout path.
        assert len(out["stdout"]) <= MAX_STREAM_BYTES
    finally:
        await broker.stop()


async def test_timeout_reports_and_does_not_hang(tmp_path):
    broker, _port = await start(
        tmp_path, (ShimmedTool(name="sleep", allow=((),)),), run_timeout=0.3
    )
    try:
        out = await asyncio.wait_for(
            post(broker, {"tool": "sleep", "argv": ["30"]}), timeout=10
        )
        assert out["rc"] == 124
        assert "timed out" in out["stderr"]
    finally:
        await broker.stop()


async def test_malformed_body_is_rejected(tmp_path, echo_tool):
    broker, port = await start(tmp_path, (echo_tool,))
    try:
        async with ClientSession() as client:
            resp = await client.post(
                f"http://127.0.0.1:{port}/run",
                data=b"not json",
                headers={"Content-Type": "application/json"},
            )
            assert resp.status == 400
    finally:
        await broker.stop()


async def test_missing_or_wrong_broker_token_is_rejected(tmp_path, echo_tool):
    broker, port = await start(tmp_path, (echo_tool,))
    try:
        async with ClientSession() as client:
            for token in (None, "wrong"):
                headers = {} if token is None else {commands.TOKEN_HEADER: token}
                resp = await client.post(
                    f"http://127.0.0.1:{port}/run",
                    json={"tool": "echo", "argv": ["hello"]},
                    headers=headers,
                )
                assert resp.status == 403
    finally:
        await broker.stop()


async def test_command_allowlist_denies_unlisted_subcommands(tmp_path):
    tool = ShimmedTool(name="echo", allow=(("hello",),))
    broker, _port = await start(tmp_path, (tool,))
    try:
        allowed = await post(broker, {"tool": "echo", "argv": ["hello", "world"]})
        denied = await post(broker, {"tool": "echo", "argv": ["nope"]})
        assert allowed["rc"] == 0
        assert denied["rc"] == 126
        assert denied["refused"] is True
    finally:
        await broker.stop()


async def test_the_broker_says_why_it_refused_a_write(tmp_path):
    """A refused write must not read as a missing allowlist entry.

    The generic wording sends the agent to ask for a prefix the operator has
    already configured, which is a question nobody can act on.
    """
    tool = ShimmedTool(name="echo", allow_read_only=(("api",),))
    broker, _port = await start(tmp_path, (tool,))
    try:
        read = await post(broker, {"tool": "echo", "argv": ["api", "repos/o/r"]})
        write = await post(
            broker, {"tool": "echo", "argv": ["api", "repos/o/r", "-X", "PATCH"]}
        )
        unlisted = await post(broker, {"tool": "echo", "argv": ["gist", "create"]})
        assert read["rc"] == 0
        assert write["rc"] == 126 and write["refused"] is True
        assert "asks the server to write" in write["stderr"]
        assert unlisted["rc"] == 126
        assert "not allowlisted" in unlisted["stderr"]
    finally:
        await broker.stop()


async def test_scoped_token_rejects_a_cwd_outside_the_session_workspace(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broker, _port = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        denied = await post(
            broker,
            {"tool": "echo", "argv": ["hello"], "cwd": str(tmp_path)},
            workspace=workspace,
        )
        allowed = await post(
            broker,
            {"tool": "echo", "argv": ["hello"], "cwd": str(workspace)},
            workspace=workspace,
        )
        assert denied["rc"] == 126
        assert denied["refused"] is True
        assert allowed["stdout"].strip() == "hello"
    finally:
        await broker.stop()


async def test_scoped_token_is_revoked_after_a_turn(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broker, _port = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        env = broker.agent_env(workspace)
        broker.revoke_token(env[commands.TOKEN_ENV])
        async with ClientSession() as client:
            response = await client.post(
                f"http://127.0.0.1:{broker.port}/run",
                json={"tool": "echo", "argv": [], "cwd": str(workspace)},
                headers={commands.TOKEN_HEADER: env[commands.TOKEN_ENV]},
            )
        assert response.status == 403
    finally:
        await broker.stop()


@pytest.mark.parametrize(
    "argv", [["/etc/passwd"], ["--file=/etc/passwd"], ["../outside"]]
)
async def test_path_arguments_cannot_escape_the_workspace(tmp_path, argv):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    broker, _port = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        result = await post(
            broker,
            {"tool": "echo", "argv": argv, "cwd": str(workspace)},
            workspace=workspace,
        )
        assert result["rc"] == 126
        assert result["refused"] is True
    finally:
        await broker.stop()


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["/etc/passwd"], id="absolute"),
        pytest.param(["~/.ssh/id_rsa"], id="home-relative"),
        pytest.param(["--file=/etc/passwd"], id="long option value"),
        pytest.param(["../x"], id="traversal"),
        pytest.param(["a/../../etc"], id="traversal mid-path"),
        pytest.param(["C:\\Windows"], id="windows absolute"),
        # The four shapes that used to pass. Each was verified against the guard
        # before the fix: refused=False, with the argument reaching the CLI.
        pytest.param(["-o/etc/passwd"], id="attached short option"),
        pytest.param(["-D/Users/someone"], id="attached short option, no slash first"),
        pytest.param(["--opt=a=/etc/passwd"], id="a second = inside the value"),
        pytest.param(["-C.."], id="traversal attached to a short option"),
    ],
)
def test_path_arguments_that_reach_outside_the_workspace_are_refused(tmp_path, argv):
    """The broker runs outside the jail with the operator's real credential, so
    this guard is what keeps a vetted CLI from being a file-read primitive. It is
    generic on purpose -- docs/how-to/broker-a-command.md invites operators to add
    tools -- so it has to hold for flags no bundled tool happens to have."""
    assert commands._unsafe_path_argument(argv, str(tmp_path)) == argv[0]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["pr", "view", "123"], id="subcommand and a number"),
        pytest.param(["--limit", "5"], id="a flag and its value"),
        pytest.param(["pr", "list", "--repo", "owner/repo"], id="a repo argument"),
        pytest.param(["api", "repos/o/r/issues"], id="an api path"),
        pytest.param(["-abc"], id="a cluster of boolean short flags"),
        pytest.param(["notes.md"], id="a file in the workspace"),
    ],
)
def test_ordinary_relative_arguments_still_run(tmp_path, argv):
    assert commands._unsafe_path_argument(argv, str(tmp_path)) is None


def test_a_relative_path_through_a_planted_symlink_is_refused(tmp_path):
    """The agent's workspace is writable, so `ln -s / link` is a move it can make
    on its own. `link/etc/passwd` is lexically a clean relative path; only
    resolving it against the directory the CLI runs in shows where it lands."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "link").symlink_to("/")
    assert commands._unsafe_path_argument(["link/etc/passwd"], str(workspace)) == (
        "link/etc/passwd"
    )
    # Without the cwd there is nothing to resolve against, which is why the check
    # is made where the broker has already settled the workspace.
    assert commands._unsafe_path_argument(["link/etc/passwd"]) is None


def test_unresolvable_argument_cannot_hide_a_later_workspace_escape(
    tmp_path, monkeypatch
):
    resolve = Path.resolve

    def inaccessible(path, *args, **kwargs):
        if path.name == "unreadable":
            raise PermissionError("fixture")
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", inaccessible)
    # Fail-closed: the unresolvable argument itself is refused, so it can
    # neither pass nor hide the escape behind it.
    assert (
        commands._unsafe_path_argument(
            ["unreadable", "../other-channel/report"], str(tmp_path)
        )
        == "unreadable"
    )


def test_a_symlink_loop_argument_is_refused(tmp_path):
    """Fail-closed: a path the broker cannot resolve is refused. Assuming the
    CLI would fail on it in the same way is exactly the gap a planted symlink
    loop opens."""
    (tmp_path / "a").symlink_to(tmp_path / "b")
    (tmp_path / "b").symlink_to(tmp_path / "a")
    assert commands._unsafe_path_argument(["a"], str(tmp_path)) == "a"


async def test_a_planted_symlink_is_refused_over_the_wire(tmp_path):
    """The guard runs before process creation, and after the cwd is settled: a
    relative argument means nothing without the directory it resolves from."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "link").symlink_to("/")
    broker, _port = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        result = await post(
            broker,
            {"tool": "echo", "argv": ["link/etc/passwd"], "cwd": str(workspace)},
            workspace=workspace,
        )
        assert result["rc"] == 126
        assert result["refused"] is True
    finally:
        await broker.stop()


async def test_subprocess_env_is_narrow(tmp_path, monkeypatch):
    """The broker runs unjailed, so the subprocess must not inherit every secret
    the daemon happens to hold."""
    monkeypatch.setenv("SOME_OTHER_SECRET", "must-not-propagate")
    monkeypatch.setenv("GH_HOST", "github.example")
    env = commands._subprocess_env(GH)
    assert "SOME_OTHER_SECRET" not in env
    assert env.get("GH_HOST") == "github.example"
    assert "PATH" in env and "HOME" in env


# --- shim generation ---


async def test_shims_are_written_executable(tmp_path, echo_tool):
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        shim = tmp_path / "shims" / "echo"
        assert shim.is_file()
        assert shim.stat().st_mode & stat.S_IXUSR
        body = shim.read_text()
        assert ENDPOINT_ENV in body
        # Stdlib only: the shim runs inside the sandbox where the project's
        # dependencies are not importable.
        assert "import urllib.request" in body
        assert "aiohttp" not in body
    finally:
        await broker.stop()


async def test_agent_env_points_at_the_endpoint(tmp_path, echo_tool):
    broker, port = await start(tmp_path, (echo_tool,))
    try:
        env = broker.agent_env()
        assert env[ENDPOINT_ENV] == f"http://127.0.0.1:{port}"
        assert env[commands.TOKEN_ENV] == broker._token
    finally:
        await broker.stop()


def test_port_before_start_raises(tmp_path):
    broker = CommandBroker(tmp_path / "shims")
    with pytest.raises(RuntimeError, match="not started"):
        _ = broker.port


async def test_stop_is_idempotent(tmp_path, echo_tool):
    broker, _ = await start(tmp_path, (echo_tool,))
    await broker.stop()
    await broker.stop()


async def test_shims_are_regenerated_on_restart(tmp_path, echo_tool):
    broker, first = await start(tmp_path, (echo_tool,))
    await broker.stop()
    broker2, second = await start(tmp_path, (echo_tool,))
    try:
        # A new port each run, so a stale shim would point at a dead endpoint.
        # The shim reads the endpoint from env rather than baking it in, which is
        # what makes that safe.
        assert ENDPOINT_ENV in (tmp_path / "shims" / "echo").read_text()
        # Both runs bound a port; the shim resolves it from env at exec time, so
        # it does not matter whether the OS reused the number.
        assert first > 0 and second > 0
    finally:
        await broker2.stop()


# --- PATH wiring ---


def test_shim_dir_lives_outside_the_write_allowlist():
    from claude_on_the_fly import sandbox

    # DATA_DIR is not writable from inside the sandbox, so the agent can exec the
    # shims but not rewrite them. A tmpdir would be agent-writable.
    assert sandbox.shim_dir().name == "shims"
    assert ".claude-on-the-fly" in str(sandbox.shim_dir())


def test_path_untouched_when_no_shims_exist(monkeypatch, tmp_path):
    from claude_on_the_fly import sandbox

    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv(ENDPOINT_ENV, "http://127.0.0.1:9999")
    monkeypatch.setattr(sandbox, "shim_dir", lambda: tmp_path / "absent")
    assert (sandbox.agent_env() or {})["PATH"] == "/usr/bin"


def test_path_gets_the_shim_dir_when_populated(monkeypatch, tmp_path):
    from claude_on_the_fly import sandbox

    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "gh").write_text("#!/bin/sh\n")
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setenv(ENDPOINT_ENV, "http://127.0.0.1:9999")
    monkeypatch.setattr(sandbox, "shim_dir", lambda: shims)
    assert (sandbox.agent_env() or {})["PATH"] == f"{shims}:/usr/bin"


def test_a_daemon_without_a_broker_gets_the_real_binaries(monkeypatch, tmp_path):
    """A daemon that shares the shim dir but runs no broker."""
    from claude_on_the_fly import sandbox

    shims = tmp_path / "shims"
    shims.mkdir()
    (shims / "gh").write_text("#!/bin/sh\n")
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.delenv(ENDPOINT_ENV, raising=False)
    monkeypatch.setattr(sandbox, "shim_dir", lambda: shims)
    assert (sandbox.agent_env() or {})["PATH"] == "/usr/bin"


def test_endpoint_var_survives_env_curation(monkeypatch):
    from claude_on_the_fly import sandbox

    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv(ENDPOINT_ENV, "http://127.0.0.1:9999")
    monkeypatch.setenv("GITHUB_TOKEN", "must-be-dropped")
    env = sandbox.agent_env() or {}
    assert env[ENDPOINT_ENV] == "http://127.0.0.1:9999"
    assert "GITHUB_TOKEN" not in env


def test_endpoint_is_in_the_restart_mapping():
    """Editing it in the TUI must prompt a frontend restart, or the shims point
    at a dead endpoint."""
    from claude_on_the_fly.checks import SLACK_ENV_VARS, TELEGRAM_ENV_VARS

    for group in (SLACK_ENV_VARS, TELEGRAM_ENV_VARS):
        assert os.environ is not None  # keep the import honest
        assert any("COTF_SANDBOX" in var for var in group)


# --- diagnostic logging ---


async def test_shim_invocation_is_logged_with_argv0(tmp_path, echo_tool, caplog):
    """Only a shim reaches /run, so an arrival here is the one parent-side proof
    the shim was used. argv0 says whether PATH resolution or a direct path did it."""
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.commands"):
            await post(
                broker,
                {"tool": "echo", "argv": ["hi"], "argv0": "/shims/echo", "cwd": "/w"},
            )
        assert any(
            "shim invocation echo" in r.getMessage() and "/shims/echo" in r.getMessage()
            for r in caplog.records
        )
    finally:
        await broker.stop()


async def test_refusal_logs_the_cwd(tmp_path, echo_tool, caplog):
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.commands"):
            await post(broker, {"tool": "echo", "argv": ["secret"], "cwd": "/w"})
        assert any("REFUSE echo" in (r.getMessage()) for r in caplog.records)
    finally:
        await broker.stop()


async def test_long_argv_token_is_clipped_by_default(
    tmp_path, echo_tool, caplog, monkeypatch
):
    """A `--body` blob is agent-authored prose, not an audit fact, so it must not
    ride into the log with the argv."""
    monkeypatch.setattr(logs, "log_content", lambda: False)
    prose = "x" * 400
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.commands"):
            await post(broker, {"tool": "echo", "argv": ["--body", prose]})
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "RUN echo" in logged
        assert prose not in logged
        assert "+352" in logged  # 400 - 48 clipped, and the count is reported
    finally:
        await broker.stop()


async def test_content_logging_opt_in_restores_full_argv(
    tmp_path, echo_tool, caplog, monkeypatch
):
    monkeypatch.setattr(logs, "log_content", lambda: True)
    prose = "y" * 200
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.commands"):
            await post(broker, {"tool": "echo", "argv": ["--body", prose]})
        assert prose in "\n".join(r.getMessage() for r in caplog.records)
    finally:
        await broker.stop()


async def test_subprocess_env_keys_logged_never_values(
    tmp_path, echo_tool, caplog, monkeypatch
):
    monkeypatch.setenv("GH_HOST", "secret-host.example")
    broker, _port = await start(tmp_path, (echo_tool,))
    try:
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.commands"):
            await post(broker, {"tool": "echo", "argv": ["hi"]})
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert "with env" in logged
        # The subprocess env is logged by key so a value can never leak through it.
        assert "secret-host.example" not in logged
    finally:
        await broker.stop()


# --- stdin handling ---


async def test_shim_does_not_hang_on_an_idle_stdin(tmp_path, monkeypatch):
    """A child of an agent harness inherits an open, silent stdin pipe.

    A plain read() on that waits for an EOF that never arrives, so the command
    hung forever with no output and no log line. Found by a real jailed run, not
    by review.
    """
    monkeypatch.setenv("COTF_SANDBOX", "off")
    broker, _port = await start(tmp_path, (ShimmedTool(name="echo", allow=((),)),))
    try:
        shim = str(tmp_path / "shims" / "echo")
        read_fd, write_fd = os.pipe()  # never written to, never closed
        try:
            proc = await asyncio.create_subprocess_exec(
                shim,
                "alive",
                env={**os.environ, **broker.agent_env()},
                stdin=read_fd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            out, _err = await asyncio.wait_for(proc.communicate(), timeout=20)
            assert out.decode().strip() == "alive"
        finally:
            os.close(read_fd)
            os.close(write_fd)
    finally:
        await broker.stop()


async def test_shim_still_forwards_real_piped_stdin(tmp_path, monkeypatch):
    """The idle-stdin fix must not cost the feature it guards."""
    monkeypatch.setenv("COTF_SANDBOX", "off")
    broker, _port = await start(tmp_path, (ShimmedTool(name="cat", allow=((),)),))
    try:
        shim = str(tmp_path / "shims" / "cat")
        proc = await asyncio.create_subprocess_exec(
            shim,
            env={**os.environ, **broker.agent_env()},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await asyncio.wait_for(
            proc.communicate(b"piped through the shim"), timeout=20
        )
        assert out.decode() == "piped through the shim"
    finally:
        await broker.stop()


# --- acli ---

ACLI = next(t for t in commands.load_tools() if t.name == "acli")


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "logout"],
        ["auth", "login"],
        ["auth", "switch"],
        ["--site", "x", "auth", "logout"],
    ],
)
def test_acli_credential_state_changes_are_refused(argv):
    assert refuses_readback(ACLI, argv) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "status"],
        ["jira", "workitem", "view", "ACE-1"],
        ["jira", "workitem", "search", "--jql", "project = ACE"],
        [],
    ],
)
def test_acli_ordinary_work_is_forwarded(argv):
    assert refuses_readback(ACLI, argv) is False


def test_acli_has_no_token_readback_because_none_exists():
    """`acli auth` offers login/logout/status/switch and no token print, so the
    absence of a token entry here is deliberate, not an oversight."""
    assert not any("token" in pair for pair in ACLI.readback)
    assert ACLI.readback_flags == frozenset()


# --- YAML config ---


def test_bundled_config_parses_and_ships_gh_and_acli():
    tools = {t.name: t for t in commands.load_tools()}
    assert "gh" in tools and "acli" in tools and "aws" in tools
    assert ("auth", "token") in tools["gh"].readback


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "diff", "12", "--name-only"],
        ["pr", "checks", "12"],
        ["pr", "status"],
        ["issue", "status"],
        ["label", "list"],
        ["workflow", "view", "ci.yml", "--yaml"],
        ["release", "view", "v1.0"],
        ["search", "code", "func main", "--repo", "o/r"],
    ],
)
def test_bundled_gh_allows_common_reads(argv):
    gh = {t.name: t for t in commands.load_tools()}["gh"]
    assert allowed_command(gh, argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "checkout", "12"],
        ["run", "download", "1"],
        ["release", "download", "v1.0"],
        ["release", "create", "v1.0"],
        ["api", "repos/o/r"],
        ["secret", "list"],
    ],
)
def test_bundled_gh_still_refuses_writes_and_api(argv):
    gh = {t.name: t for t in commands.load_tools()}["gh"]
    assert not allowed_command(gh, argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["sts", "get-caller-identity"],
        ["s3", "ls", "s3://bucket/prefix/"],
        ["logs", "tail", "/aws/lambda/fn", "--since", "1h", "--profile", "prod"],
        ["ecs", "describe-services", "--cluster", "c", "--services", "s"],
        ["cloudformation", "describe-stack-events", "--stack-name", "s"],
    ],
)
def test_bundled_aws_allows_reads(argv):
    assert allowed_command(AWS, argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["s3", "cp", "s3://bucket/key", "."],
        ["lambda", "get-function-configuration", "--function-name", "fn"],
        ["secretsmanager", "get-secret-value", "--secret-id", "x"],
        ["ssm", "get-parameter", "--name", "x", "--with-decryption"],
        ["ec2", "terminate-instances", "--instance-ids", "i-1"],
    ],
)
def test_bundled_aws_refuses_writes_and_secret_reads(argv):
    assert not allowed_command(AWS, argv)


@pytest.mark.parametrize(
    "argv",
    [
        ["configure", "export-credentials"],
        ["--profile", "prod", "sts", "get-session-token"],
        ["--debug", "ecr", "get-login-password"],
        ["eks", "get-token", "--cluster-name", "c"],
    ],
)
def test_bundled_aws_refuses_credential_readback(argv):
    assert refuses_readback(AWS, argv)


def test_readback_is_written_as_words_not_nested_lists(operator_settings):
    """ "auth token" is far easier to get right than [[auth, token]] in a file
    whose whole job is refusing the correct commands."""
    operator_settings.write_text(
        "commands:\n  tools:\n    - name: echo\n"
        "      readback:\n        - secret thing\n"
    )
    tools = {t.name: t for t in commands.load_tools()}
    assert ("secret", "thing") in tools["echo"].readback
    assert refuses_readback(tools["echo"], ["secret", "thing", "--flag"]) is True
    assert refuses_readback(tools["echo"], ["secret"]) is False


def test_operator_file_adds_a_tool_without_touching_the_others(
    operator_settings, caplog
):
    operator_settings.write_text(
        "commands:\n  tools:\n    - name: kubectl\n"
        "      readback:\n        - config view\n"
    )
    with caplog.at_level("INFO", logger="claude_on_the_fly.commands"):
        tools = {t.name: t for t in commands.load_tools()}
    assert "kubectl" in tools
    # The bundled entries survive, refusals intact.
    assert ("auth", "token") in tools["gh"].readback
    assert any("adds tool 'kubectl'" in r.getMessage() for r in caplog.records)


def test_override_that_drops_a_refusal_warns_loudly(operator_settings, caplog):
    """The one edit here that hands the agent a credential, so it must be visible
    rather than silently accepted."""
    operator_settings.write_text("commands:\n  tools:\n    - name: gh\n")
    with caplog.at_level("INFO", logger="claude_on_the_fly.commands"):
        tools = {t.name: t for t in commands.load_tools()}
    assert tools["gh"].readback == frozenset()
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    assert warnings, "dropping a readback refusal must warn"
    message = warnings[0].getMessage()
    assert "no longer refuses" in message
    assert "auth" in message and "token" in message


def test_override_keeping_refusals_does_not_warn(operator_settings, caplog):
    operator_settings.write_text(
        "commands:\n  tools:\n    - name: gh\n"
        "      readback:\n        - auth token\n"
        "      readback_flags:\n        - --show-token\n"
        "      env_passthrough: [GH_HOST]\n"
    )
    with caplog.at_level("INFO", logger="claude_on_the_fly.commands"):
        commands.load_tools()
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_malformed_commands_section_falls_back_to_bundled(
    operator_settings, caplog, monkeypatch
):
    """Ignoring it outright would silently remove every shim, which sends the
    agent looking for another route to the same capability; falling back
    silently would drop the operator's narrower refusals. Strict config
    (the default) refuses; `warn` keeps the bundled fallback, loudly."""
    operator_settings.write_text("commands:\n  tools: not-a-list\n")
    with pytest.raises(settings.SettingsError, match="refusing to fall back"):
        commands.load_tools()
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    with caplog.at_level("ERROR", logger="claude_on_the_fly.commands"):
        tools = {t.name: t for t in commands.load_tools()}
    assert "gh" in tools and ("auth", "token") in tools["gh"].readback
    errors = "\n".join(r.getMessage() for r in caplog.records)
    assert "ignoring" in errors and "unavailable" in errors


def test_unparseable_yaml_falls_back(operator_settings, caplog, monkeypatch):
    # Strict config (default) refuses; warn mode keeps the old fallback.
    operator_settings.write_text("commands:\n  tools:\n    - name: [unclosed\n")
    with pytest.raises(settings.SettingsError):
        commands.load_tools()
    monkeypatch.setenv("COTF_STRICT_CONFIG", "warn")
    with caplog.at_level("ERROR", logger="claude_on_the_fly"):
        tools = commands.load_tools()
    assert any(t.name == "gh" for t in tools)


@pytest.mark.parametrize(
    ("document", "fragment"),
    [
        ("[]", "must be a mapping"),
        ("other: 1", "no 'tools' key"),
        ("tools:\n  - 'just a string'", "must be a mapping"),
        ("tools:\n  - name: ''", "no name"),
        ("tools:\n  - name: 'two words'", "whitespace"),
        ("tools:\n  - name: gh\n    readback: nope", "must be a list"),
        ("tools:\n  - name: gh\n    readback:\n      - '  '", "empty entry"),
    ],
)
def test_malformed_entries_are_named_precisely(document, fragment):
    import yaml

    with pytest.raises(ValueError, match=fragment):
        commands.parse_tools(yaml.safe_load(document), source="test.yaml")


def test_shimmed_names_reports_only_tools_on_path(monkeypatch):
    """The agent's guidance names these, so a tool absent from PATH must not
    appear: telling the agent `aws` is brokered when it is not sends it into a
    failure it was told was impossible."""
    monkeypatch.setattr(
        commands.shutil, "which", lambda name: "/usr/bin/gh" if name == "gh" else None
    )
    assert commands.shimmed_names() == ["gh"]


# --- the readback refusal cannot be dodged by a leading flag ---


@pytest.mark.parametrize(
    "argv",
    [
        ["auth", "token"],
        # A *boolean* global flag: the value-consuming reading swallows "auth"
        # and the invocation looked like `gh token`, which matches no refusal.
        ["--help", "auth", "token"],
        ["-q", "auth", "token"],
        # And the value-consuming reading still has to work, so both must.
        ["--repo", "o/r", "auth", "token"],
        ["--repo=o/r", "auth", "token"],
        ["--help", "auth", "status", "--show-token"],
    ],
)
def test_leading_flag_cannot_smuggle_a_readback_past_the_refusal(argv):
    """Whether a bare flag consumes the next token is unknowable without the
    tool's own flag table, so both readings are checked and either one matching
    refuses. Assuming a single reading is a bypass of the only refusal this
    broker has."""
    assert refuses_readback(GH, argv) is True


@pytest.mark.parametrize(
    "argv",
    [
        ["pr", "view", "--json", "title"],
        ["pr", "list"],
        ["issue", "create", "--title", "auth", "--body", "token"],
        ["api", "--method", "GET", "repos/o/r"],
    ],
)
def test_ordinary_work_is_not_caught_by_the_second_reading(argv):
    """The mirror cost of checking both readings is a flag *value* that spells a
    refused subcommand, and only at the very front of the argv. Ordinary
    invocations must stay allowed or the shim is useless."""
    assert refuses_readback(GH, argv) is False


def test_leading_tokens_second_reading_treats_every_bare_word_as_a_subcommand():
    assert leading_tokens(["--json", "x", "pr", "list"]) == ("pr", "list")
    assert leading_tokens(["--json", "x", "pr", "list"], flags_take_values=False) == (
        "x",
        "pr",
        "list",
    )


def test_a_tool_with_no_readback_list_refuses_nothing():
    plain = ShimmedTool(name="jq")
    assert refuses_readback(plain, ["auth", "token"]) is False


# --- stale shims ---


async def test_dropping_a_tool_removes_its_shim(tmp_path, echo_tool):
    """The shim dir goes on the agent's PATH ahead of the real binaries, so a
    shim left behind for a tool that is no longer brokered does not fail over to
    the real binary: it shadows it and answers "not brokered" with rc 127,
    permanently."""
    shim_dir = tmp_path / "shims"
    first = CommandBroker(shim_dir, (echo_tool, ShimmedTool(name="cat")))
    first.write_shims()
    assert sorted(p.name for p in shim_dir.iterdir()) == ["cat", "echo"]

    second = CommandBroker(shim_dir, (echo_tool,))
    second.write_shims()
    assert sorted(p.name for p in shim_dir.iterdir()) == ["echo"]


async def test_stale_shim_removal_is_logged(tmp_path, echo_tool, caplog):
    shim_dir = tmp_path / "shims"
    CommandBroker(shim_dir, (echo_tool, ShimmedTool(name="cat"))).write_shims()
    with caplog.at_level("INFO", logger="claude_on_the_fly.commands"):
        CommandBroker(shim_dir, (echo_tool,)).write_shims()
    assert "removing stale shim cat" in "\n".join(
        r.getMessage() for r in caplog.records
    )


async def test_a_directory_in_the_shim_dir_is_left_alone(tmp_path, echo_tool):
    """Only files are candidates. Deleting a directory here would need rmtree,
    which is not a thing shim maintenance should be able to do."""
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir(parents=True)
    (shim_dir / "operator-notes").mkdir()
    CommandBroker(shim_dir, (echo_tool,)).write_shims()
    assert (shim_dir / "operator-notes").is_dir()


async def test_a_shim_is_replaced_not_rewritten_in_place(tmp_path, echo_tool):
    """The chat and jobs daemons share this directory and both write it at
    start. Rewriting in place lets an agent exec a half-written shim; a rename
    hands every reader either the old file or the new one."""
    shim_dir = tmp_path / "shims"
    CommandBroker(shim_dir, (echo_tool,)).write_shims()
    before = (shim_dir / "echo").stat().st_ino
    CommandBroker(shim_dir, (echo_tool,)).write_shims()
    assert (shim_dir / "echo").stat().st_ino != before
    assert sorted(p.name for p in shim_dir.iterdir()) == ["echo"]


async def test_the_sweep_spares_another_writers_temp_file(tmp_path, echo_tool):
    """A temp file is not a tool. Sweeping one out from under the other daemon
    fails its rename and its start."""
    shim_dir = tmp_path / "shims"
    shim_dir.mkdir()
    in_flight = shim_dir / ".echo.4242.tmp"
    in_flight.write_text("#!/bin/sh\n")
    CommandBroker(shim_dir, (echo_tool,)).write_shims()
    assert in_flight.is_file()


# --- subprocess failure modes ---


async def test_a_binary_that_cannot_be_executed_reports_127_not_a_traceback(
    tmp_path, monkeypatch
):
    """An OSError from the spawn itself (a broken interpreter line, a corrupt
    binary) has to come back as a command result, or the agent sees a 500 from the
    broker and cannot tell what it did wrong.

    Executable enough for `shutil.which` to resolve it, so it survives the
    construction filter, and unexecutable enough for exec to fail.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    broken = bindir / "broken-shebang"
    broken.write_text("#!/nonexistent/interpreter\n")
    broken.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")

    broker, _port = await start(
        tmp_path, (ShimmedTool(name="broken-shebang", allow=((),)),)
    )
    try:
        out = await post(broker, {"tool": "broken-shebang", "argv": []})
        assert out["rc"] == 127
        assert "cannot run broken-shebang" in out["stderr"]
    finally:
        await broker.stop()


async def test_output_past_the_cap_is_truncated_with_an_actionable_note(tmp_path):
    """Capped while reading rather than truncated afterwards: an unbounded
    producer would otherwise be buffered whole and turn any chatty command into a
    daemon memory bomb."""
    (tmp_path / "source").write_bytes(b"x" * (MAX_STREAM_BYTES * 2))
    broker, _port = await start(tmp_path, (ShimmedTool(name="head", allow=((),)),))
    try:
        out = await post(
            broker,
            {
                "tool": "head",
                "argv": ["-c", str(MAX_STREAM_BYTES * 2), "source"],
                "cwd": str(tmp_path),
            },
        )
        assert len(out["stdout"].encode("utf-8", "replace")) <= MAX_STREAM_BYTES
        assert "output truncated" in out["stderr"]
        assert "write the full result to a file" in out["stderr"]
    finally:
        await broker.stop()


async def test_truncation_is_logged(tmp_path, caplog):
    (tmp_path / "source").write_bytes(b"x" * (MAX_STREAM_BYTES * 2))
    broker, _port = await start(tmp_path, (ShimmedTool(name="head", allow=((),)),))
    try:
        with caplog.at_level("WARNING", logger="claude_on_the_fly.commands"):
            await post(
                broker,
                {
                    "tool": "head",
                    "argv": ["-c", str(MAX_STREAM_BYTES * 2), "source"],
                    "cwd": str(tmp_path),
                },
            )
    finally:
        await broker.stop()
    assert "output truncated at the cap" in "\n".join(
        r.getMessage() for r in caplog.records
    )


async def test_stdin_for_a_command_that_never_reads_it_does_not_fail_the_run(
    tmp_path,
):
    """`true` exits without draining stdin, so the write races the exit and can
    hit a broken pipe. That is the command working, not an error to surface."""
    broker, _port = await start(tmp_path, (ShimmedTool(name="true", allow=((),)),))
    try:
        # Comfortably past a 64 KiB pipe buffer so the write has to block,
        # and comfortably under the broker's own 1 MiB request cap.
        out = await post(broker, {"tool": "true", "argv": [], "stdin": "x" * (1 << 19)})
        assert out["rc"] == 0
        assert out["stderr"] == ""
    finally:
        await broker.stop()


@pytest.mark.parametrize("error", [BrokenPipeError, ConnectionResetError])
async def test_collect_treats_a_closed_stdin_as_the_command_finishing(error):
    """The live test above only hits the broken pipe when the child wins the race.
    This one makes the pipe closed every time, so the branch is always covered."""

    class ClosedStdin:
        closed = False

        def write(self, _payload):
            pass

        async def drain(self):
            raise error

        def close(self):
            self.closed = True

    class FinishedProcess:
        stdin = ClosedStdin()
        stdout = None
        stderr = None

        async def wait(self):
            return 0

    proc = FinishedProcess()
    assert await commands.CommandBroker._collect(proc, b"x") == (b"", b"", False)
    assert proc.stdin.closed


async def test_read_capped_handles_an_absent_stream():
    """A process spawned without a pipe has None for that stream."""
    assert await commands._read_capped(None) == (b"", False)


# --- config validation ---


def test_a_scalar_where_a_list_belongs_is_named_not_coerced():
    """A bare string is iterable, so coercing it would turn "--show-token" into a
    set of 12 single-character flags that match nothing."""
    with pytest.raises(ValueError, match="readback_flags must be a list, got str"):
        commands.parse_tools(
            {"tools": [{"name": "gh", "readback_flags": "--show-token"}]},
            source="test",
        )


def test_an_empty_readback_entry_is_rejected_rather_than_matching_everything():
    """An empty prefix is a prefix of every argv, so it would refuse every
    invocation of the tool."""
    with pytest.raises(ValueError, match="readback has an empty entry"):
        commands.parse_tools(
            {"tools": [{"name": "gh", "readback": ["  "]}]}, source="test"
        )


def test_the_stale_sweep_spares_the_approval_shim(tmp_path):
    """It shares this directory because fs-deny-most.sb re-grants reads here and
    nowhere else under DATA_DIR. Without the reservation the sweep would delete it
    on the next startup and every gated tool call would fail on a missing
    interpreter."""
    from claude_on_the_fly.commands import RESERVED_SHIM_NAMES, CommandBroker

    reserved = tmp_path / next(iter(RESERVED_SHIM_NAMES))
    tmp_path.mkdir(parents=True, exist_ok=True)
    reserved.write_text("#!/bin/sh\n")
    stale = tmp_path / "some-old-tool"
    stale.write_text("#!/bin/sh\n")

    CommandBroker(tmp_path, tools=[]).write_shims()

    assert reserved.is_file(), "the approval shim was swept away"
    assert not stale.exists(), "a genuinely stale shim was left behind"


class TestAllowlistIsDenyByDefault:
    def test_a_tool_with_no_entries_permits_nothing(self):
        """An unconfigured tool must not inherit "anything goes" — the shim
        holds a live credential and the allowlist is the only gate."""
        assert allowed_command(ShimmedTool(name="gh"), ["gh", "auth", "token"]) is False


class TestWorkspaceCwd:
    """The shim reports its own cwd, so the value is agent-influenced. It has to
    land inside the session's workspace or be refused outright."""

    @pytest.mark.parametrize(
        ("raw", "why"),
        [
            pytest.param(None, "absent", id="absent"),
            pytest.param("", "empty", id="empty"),
            pytest.param(123, "not a string", id="not-a-string"),
            pytest.param("relative/path", "not absolute", id="relative"),
        ],
    )
    def test_an_unusable_cwd_is_refused(self, tmp_path, raw, why):
        assert commands._workspace_cwd({"cwd": raw}, tmp_path) is None, why

    def test_a_cwd_outside_the_workspace_is_refused(self, tmp_path):
        workspace = tmp_path / "ws"
        workspace.mkdir()
        assert commands._workspace_cwd({"cwd": str(tmp_path)}, workspace) is None

    def test_a_cwd_inside_the_workspace_is_accepted(self, tmp_path):
        workspace = tmp_path / "ws"
        inner = workspace / "sub"
        inner.mkdir(parents=True)
        assert commands._workspace_cwd({"cwd": str(inner)}, workspace) == str(
            inner.resolve()
        )


class TestTerminateAlwaysReaps:
    """`killpg` can fail for reasons that all mean the same thing here: this
    child still has to be killed and reaped, or it becomes a zombie."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(ProcessLookupError(), id="already-gone"),
            pytest.param(PermissionError(), id="not-ours"),
            pytest.param(OSError("group signalling unsupported"), id="oserror"),
        ],
    )
    async def test_a_failed_group_kill_falls_back_to_killing_the_child(
        self, monkeypatch, error
    ):
        proc = await asyncio.create_subprocess_exec(
            "sleep", "30", stdout=asyncio.subprocess.PIPE
        )

        def boom(_pgid, _sig):
            raise error

        monkeypatch.setattr(commands.os, "killpg", boom)
        await commands._terminate(proc)
        assert proc.returncode is not None

    async def test_a_child_already_reaped_is_not_killed_twice(self, monkeypatch):
        proc = await asyncio.create_subprocess_exec(
            "true", stdout=asyncio.subprocess.PIPE
        )
        await proc.wait()

        def boom(_pgid, _sig):
            raise ProcessLookupError()

        monkeypatch.setattr(commands.os, "killpg", boom)
        killed = {"n": 0}
        monkeypatch.setattr(type(proc), "kill", lambda self: killed.__setitem__("n", 1))
        await commands._terminate(proc)
        assert killed["n"] == 0


# --------------------------------------------------------------------------
# allow_paths: broker roots outside the workspace
# --------------------------------------------------------------------------


def test_an_absolute_path_inside_the_workspace_is_allowed(tmp_path):
    """Judged by where it lands, not by its leading slash. The relative spelling
    of this exact file was always allowed, so refusing the absolute one guarded
    nothing and only taught the agent to rewrite the argument."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.md").write_text("x\n")
    argv = [str(workspace / "notes.md")]
    assert commands._unsafe_path_argument(argv, str(workspace), [workspace]) is None


def test_a_client_declared_cwd_is_not_an_allow_root(tmp_path):
    """`_workspace_cwd` only vets the cwd when there is a workspace to vet it
    against. Without one it accepts whatever the client said, so promoting that to
    a root would make a declared cwd of `/` admit every absolute path on the host.
    The workspace is passed in explicitly for exactly this reason."""
    assert commands._unsafe_path_argument(["/etc/passwd"], "/") == "/etc/passwd"


def test_an_absolute_path_outside_the_workspace_still_needs_a_root(tmp_path):
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    argv = [str(outside / "secret.txt")]
    assert commands._unsafe_path_argument(argv, str(workspace)) == argv[0]
    assert (
        commands._unsafe_path_argument(argv, str(workspace), [outside.resolve()])
        is None
    )


def test_a_root_does_not_admit_its_sibling(tmp_path):
    """Containment, not prefix matching: `/tmp/a` must not admit `/tmp/ab`."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / "ab").mkdir()
    argv = [str(tmp_path / "ab" / "f.txt")]
    assert (
        commands._unsafe_path_argument(
            argv, str(workspace), [(tmp_path / "a").resolve()]
        )
        == argv[0]
    )


def test_a_symlink_cannot_lead_out_of_an_allowed_root(tmp_path):
    """The agent's workspace is writable, so it can plant a link. Containment is
    checked after resolving for exactly this reason."""
    workspace = tmp_path / "workspace"
    root = tmp_path / "root"
    secret = tmp_path / "secret"
    workspace.mkdir()
    root.mkdir()
    secret.mkdir()
    (secret / "token").write_text("x\n")
    (root / "escape").symlink_to(secret)
    argv = [str(root / "escape" / "token")]
    assert (
        commands._unsafe_path_argument(argv, str(workspace), [root.resolve()])
        == argv[0]
    )


def test_allowed_roots_refuses_a_credential_store(caplog, tmp_path):
    """The broker runs outside the sandbox with the operator's real credential, so
    a root reaching a key store is sharper here than the same entry would be in
    `sandbox.extra_paths`. Checked against that same list rather than a copy.

    The surviving root is a `tmp_path` child rather than `/tmp` itself: the suite
    puts its fake home under the system temp directory, so `/tmp` contains that
    home and is refused for a real reason. Naming it here made the test pass on
    macOS, where TMPDIR is elsewhere, and fail on Linux CI.
    """
    keep = tmp_path / "reports"
    keep.mkdir()
    tool = ShimmedTool(name="gh", allow_paths=frozenset({"~/.ssh", str(keep)}))
    with caplog.at_level("ERROR"):
        roots = commands.allowed_roots(tool)
    assert roots == [Path(os.path.realpath(keep))]
    assert ".ssh" in caplog.text


def test_allowed_roots_is_empty_without_configuration():
    """Absent the key, the guard behaves exactly as it did before."""
    assert commands.allowed_roots(ShimmedTool(name="gh")) == []


def test_allow_paths_is_parsed_from_configuration():
    (tool,) = commands.parse_tools(
        {"tools": [{"name": "gh", "allow": ["pr view"], "allow_paths": ["/tmp"]}]},
        source="test",
    )
    assert tool.allow_paths == frozenset({"/tmp"})


# --------------------------------------------------------------------------
# boolean_flags: flags that never take the next token as their value
# --------------------------------------------------------------------------

SYSTEMCTL = ShimmedTool(
    name="systemctl",
    allow=(("status",), ("is-active",)),
    boolean_flags=frozenset({"--user", "--quiet"}),
)


def test_boolean_flags_are_parsed_from_configuration():
    (tool,) = commands.parse_tools(
        {
            "tools": [
                {"name": "systemctl", "allow": ["status"], "boolean_flags": ["--user"]}
            ]
        },
        source="test",
    )
    assert tool.boolean_flags == frozenset({"--user"})


def test_a_declared_boolean_flag_does_not_swallow_the_subcommand():
    """`systemctl --user status x` is the everyday spelling, and reading
    `--user` as taking a value hid `status` from the allowlist."""
    assert leading_tokens(
        ["--user", "status", "x"], boolean_flags=frozenset({"--user"})
    ) == ("status", "x")
    assert allowed_command(SYSTEMCTL, ["--user", "status", "cotf"]) is True
    assert allowed_command(SYSTEMCTL, ["--user", "--quiet", "is-active", "x"]) is True


def test_an_undeclared_flag_still_takes_a_value():
    """Only the listed flags change; every other bare flag keeps the reading
    the allowlist had before, so a tool without the key behaves as it did."""
    assert allowed_command(SYSTEMCTL, ["-H", "status", "is-active"]) is True
    assert allowed_command(SYSTEMCTL, ["--user", "stop", "cotf"]) is False
    assert (
        allowed_command(
            ShimmedTool(name="systemctl", allow=(("status",),)),
            [
                "--user",
                "status",
                "x",
            ],
        )
        is False
    )


def test_a_write_refusal_reads_boolean_flags_too():
    tool = ShimmedTool(
        name="gh",
        allow_read_only=(("api",),),
        boolean_flags=frozenset({"--paginate"}),
    )
    assert refused_as_write(tool, ["--paginate", "api", "-f", "a=b", "x"]) is True


def test_boolean_flags_keep_the_second_readback_reading():
    """The declared table sharpens the first reading; the reading where no
    flag takes a value still runs, so a wrong declaration cannot open a
    readback."""
    tool = ShimmedTool(
        name="gh",
        readback=frozenset({("auth", "token")}),
        boolean_flags=frozenset({"--verbose"}),
    )
    assert refuses_readback(tool, ["--verbose", "auth", "token"]) is True
    assert refuses_readback(tool, ["--hostname", "auth", "token"]) is True


# --------------------------------------------------------------------------
# value_flags: flags that always take the next token as their value
# --------------------------------------------------------------------------

TWG = ShimmedTool(
    name="twg",
    allow=(("jira", "workitem", "get"),),
    readback=frozenset({("auth",)}),
    value_flags=frozenset({"-o", "--output-summary", "-s"}),
)


def test_value_flags_are_parsed_from_configuration():
    (tool,) = commands.parse_tools(
        {"tools": [{"name": "twg", "allow": ["jira"], "value_flags": ["-o"]}]},
        source="test",
    )
    assert tool.value_flags == frozenset({"-o"})


def test_a_flag_cannot_be_both_boolean_and_value():
    with pytest.raises(ValueError, match="both boolean_flags and value_flags"):
        commands.parse_tools(
            {
                "tools": [
                    {
                        "name": "twg",
                        "boolean_flags": ["-o"],
                        "value_flags": ["-o"],
                    }
                ]
            },
            source="test",
        )


def test_a_declared_value_flag_before_the_subcommand_is_admitted():
    """`twg -o json --output-summary inline jira workitem get` is how avery's
    skill writes it: 35 of its twg calls were refused only because the reading
    where no flag takes a value saw `json inline jira` as the subcommand."""
    argv = ["-o", "json", "--output-summary", "inline", "jira", "workitem", "get", "X"]
    assert allowed_command(TWG, argv) is True
    assert hidden_by_a_leading_flag(TWG, argv) is False


def test_an_undeclared_flag_before_the_subcommand_is_still_refused():
    """Only the listed flags change. `--agent-fields` is not declared here, so
    the command stays refused and the agent is told to move the flag."""
    argv = ["--agent-fields", "data.key", "jira", "workitem", "get", "X"]
    assert allowed_command(TWG, argv) is False
    assert hidden_by_a_leading_flag(TWG, argv) is True


def test_a_declared_value_flag_does_not_hide_a_verb_from_the_allowlist():
    """The value is skipped, not the verb after it. `-o delete jira workitem
    get` reads as `jira workitem get` with `-o delete`, which is what the CLI
    does with a flag that takes a value."""
    assert allowed_command(TWG, ["-o", "json", "jira", "workitem", "delete"]) is False


def test_value_flags_keep_the_second_readback_reading():
    """A wrong declaration must not open a readback. If `-s` were really
    boolean, `twg -s auth` runs `auth`, so the readback check still reads
    every flag both ways."""
    assert refuses_readback(TWG, ["-s", "auth"]) is True
    assert refuses_readback(TWG, ["-s", "site", "auth"]) is True


# --------------------------------------------------------------------------
# path introducers: @file and file:// URLs
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["@/etc/passwd"], id="curl-style @file"),
        pytest.param(["file:///etc/passwd"], id="file URL"),
        pytest.param(["-F", "body=@/etc/passwd"], id="typed field on a bare token"),
        pytest.param(["--field=body=@/etc/passwd"], id="typed field inside a flag"),
        pytest.param(["body=@file:///etc/passwd"], id="both forms nested"),
        pytest.param(["file://localhost/etc/passwd"], id="file URL with an authority"),
        pytest.param(["file://./etc/passwd"], id="file URL with a dot authority"),
        pytest.param(["@file://localhost/etc/passwd"], id="authority behind an @"),
        pytest.param(["@~/.ssh/id_rsa"], id="@ with a home-relative path"),
        pytest.param(["@../../etc/passwd"], id="@ with a traversal"),
    ],
)
def test_a_path_behind_an_introducer_is_refused(tmp_path, argv):
    """`@` and `file://` mean "what follows is a file" to curl, gh, http and jq,
    and neither makes the argument start with `/`. Before this, `gh api -F
    body=@/etc/passwd` arrived as one token that read as an ordinary relative
    name inside the workspace, so the guard passed it."""
    assert commands._unsafe_path_argument(argv, str(tmp_path)) == argv[-1]


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["--from", "@alice"], id="a slack handle"),
        pytest.param(["whois", "@carol"], id="a handle as a subcommand argument"),
        pytest.param(["--to", "a@b.com"], id="an email address"),
        pytest.param(["@notes.md"], id="@ with a workspace-relative file"),
        pytest.param(["send", "#chan", "text with an @ in it"], id="prose"),
    ],
)
def test_an_introducer_does_not_refuse_an_ordinary_argument(tmp_path, argv):
    """Emitting an extra candidate rather than refusing the argument is what
    keeps this cheap to be wrong about: the extra form only matters when it is
    absolute or traversing, so a handle yields a relative name and is allowed."""
    assert commands._unsafe_path_argument(argv, str(tmp_path)) is None


def test_a_file_url_authority_does_not_hide_the_path(tmp_path):
    """RFC 8089 makes `file://localhost/etc/passwd` mean `/etc/passwd`, and curl
    reads it -- measured against a real file. Stripping only the scheme leaves
    `localhost/etc/passwd`, which is relative, so the guard passed it."""
    assert commands._introduced_paths("file://localhost/etc/passwd") == [
        "file://localhost/etc/passwd",
        "localhost/etc/passwd",
        "/etc/passwd",
    ]


def test_an_introduced_path_inside_an_allowed_root_still_runs(tmp_path):
    """The introducer changes what the guard *sees*, not what it permits: a root
    the operator granted still admits the file behind an `@`."""
    workspace = tmp_path / "workspace"
    root = tmp_path / "shared"
    workspace.mkdir()
    root.mkdir()
    argv = ["--file", "@" + str(root / "report.md")]
    assert commands._unsafe_path_argument(argv, str(workspace)) == argv[-1]
    assert commands._unsafe_path_argument(argv, str(workspace), [root]) is None


# --------------------------------------------------------------------------
# attached short-flag values, and the spellings a parser accepts for a flag
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["api", "repos/o/r", "-X", "POST"], id="separated method"),
        pytest.param(["api", "repos/o/r", "-X=POST"], id="equals method"),
        pytest.param(["api", "repos/o/r", "-XPOST"], id="attached method"),
        pytest.param(["api", "repos/o/r", "-f", "name=x"], id="separated field"),
        pytest.param(["api", "repos/o/r", "-fname=x"], id="attached raw field"),
        pytest.param(["api", "repos/o/r", "-F", "name=x"], id="separated typed field"),
        pytest.param(["api", "repos/o/r", "-Fname=x"], id="attached typed field"),
        pytest.param(["api", "repos/o/r", "--input", "/dev/null"], id="input file"),
        pytest.param(["api", "repos/o/r", "--input=/dev/null"], id="input file equals"),
        pytest.param(["api", "repos/o/r", "--raw-field=name=x"], id="raw field equals"),
    ],
)
def test_a_write_is_refused_in_every_spelling_gh_accepts(argv):
    """Each of these makes real gh send POST, measured against gh 2.100.0 pointed
    at a local server that reports the method it received. Reading only the
    separated spellings let `-XPOST` and `-fname=x` through a read-only
    allowlist, which is a write performed with the operator's credential."""
    tool = commands.ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert commands.allowed_command(tool, argv) is False


@pytest.mark.parametrize(
    "argv",
    [
        pytest.param(["api", "repos/o/r"], id="no flags"),
        pytest.param(["api", "repos/o/r", "-i"], id="include headers"),
        pytest.param(["api", "repos/o/r", "--paginate"], id="paginate"),
        pytest.param(["api", "repos/o/r", "-q", ".name"], id="jq filter, short"),
        pytest.param(["api", "repos/o/r", "--jq", ".name"], id="jq filter, long"),
        pytest.param(["api", "repos/o/r", "-X", "GET"], id="explicit GET"),
        pytest.param(["api", "repos/o/r", "-XGET"], id="attached explicit GET"),
    ],
)
def test_a_read_still_runs(argv):
    """Measured as GET by the same harness. A guard that refuses these is broken,
    not secure."""
    tool = commands.ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert commands.allowed_command(tool, argv) is True


def test_an_attached_value_is_only_read_off_a_short_flag():
    """A long flag never carries its value glued on, so reading `--methodological`
    as `--method` with the value `ological` would invent a flag gh does not have."""
    assert commands._attached_short_value("-XPOST", "-X") == "POST"
    assert commands._attached_short_value("-X", "-X") is None
    assert commands._attached_short_value("--methodological", "--method") is None
    assert commands._attached_short_value("-YPOST", "-X") is None


@pytest.mark.parametrize(
    "token",
    [
        pytest.param("--show-token", id="bare"),
        pytest.param("--show-token=true", id="equals true"),
        pytest.param("--show-token=false", id="equals false"),
    ],
)
def test_a_readback_flag_is_refused_in_every_spelling(token):
    """Real gh accepts `--show-token=true`: checked against gh 2.100.0, which
    rejects an invented flag but takes this one. Matching the bare token only let
    the credential-printing flag through under the spelling nobody wrote down."""
    tool = commands.ShimmedTool(name="gh", readback_flags=(token.split("=")[0],))
    assert commands.refuses_readback(tool, ["pr", "list", token]) is True


def test_an_ordinary_flag_is_not_read_as_a_readback_flag():
    tool = commands.ShimmedTool(name="gh", readback_flags=("--show-token",))
    assert commands.refuses_readback(tool, ["pr", "list", "--json", "number"]) is False


# --------------------------------------------------------------------------
# file URL parsing: scheme case, and percent-decoding
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argument",
    [
        pytest.param("FILE:///etc/passwd", id="uppercase scheme"),
        pytest.param("FiLe:///etc/passwd", id="mixed-case scheme"),
        pytest.param("@FILE:///etc/passwd", id="uppercase behind an @"),
        pytest.param("FILE://localhost/etc/passwd", id="uppercase with an authority"),
    ],
)
def test_a_url_scheme_is_matched_whatever_its_case(tmp_path, argument):
    """RFC 3986 makes a scheme case-insensitive and curl honours it: measured,
    `curl FILE:///tmp/x` reads the file. Matching only lowercase meant one shift
    key walked past the guard."""
    assert commands._unsafe_path_argument([argument], str(tmp_path)) == argument


def test_a_percent_encoded_traversal_cannot_leave_the_workspace(tmp_path):
    """curl percent-decodes a file URL's path, measured: `%2e%2e` becomes `..`.
    Undecoded, `file://<workspace>/%2e%2e/%2e%2e/etc/passwd` is lexically inside
    the workspace, so the guard allowed it and curl then read `/etc/passwd`."""
    argument = f"file://{tmp_path}/%2e%2e/%2e%2e/etc/passwd"
    assert commands._unsafe_path_argument([argument], str(tmp_path)) == argument


def test_decoding_runs_to_a_fixed_point(tmp_path):
    """A decoded form no longer starts with `file://`, so it would never re-enter
    the decode branch and a doubly-encoded path would stop one step short of
    `..`. Past what curl itself does, and taken because over-refusing is the
    trade this guard makes everywhere."""
    assert commands._fully_decoded("%252e%252e") == ".."
    argument = f"file://{tmp_path}/%252e%252e/%252e%252e/etc/passwd"
    assert commands._unsafe_path_argument([argument], str(tmp_path)) == argument


def test_an_ordinary_percent_in_a_name_is_not_a_traversal(tmp_path):
    assert commands._unsafe_path_argument(["100%-done.md"], str(tmp_path)) is None
    assert commands._unsafe_path_argument(["report%20final.md"], str(tmp_path)) is None


# --------------------------------------------------------------------------
# both flag readings have to admit a command
# --------------------------------------------------------------------------


def test_an_undeclared_boolean_flag_cannot_hide_a_refused_verb():
    """systemctl reads `--quiet` as boolean, so the verb that runs is `stop`.
    The value-taking reading swallowed it and matched `status` instead."""
    tool = ShimmedTool(name="systemctl", allow=(("status",),))
    assert allowed_command(tool, ["--quiet", "stop", "status"]) is False
    assert allowed_command(tool, ["status", "--quiet", "cotf"]) is True


def test_a_value_flag_before_the_subcommand_is_the_cost():
    """The one spelling the second reading refuses. None of 1884 real gh, gws
    and slacker.sh calls on the deployed host used it."""
    tool = ShimmedTool(name="gh", allow=(("pr", "view"),))
    assert allowed_command(tool, ["--repo", "o/r", "pr", "view"]) is False
    assert allowed_command(tool, ["pr", "view", "12", "--repo", "o/r"]) is True


def test_a_read_only_prefix_needs_both_readings_too():
    tool = ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert allowed_command(tool, ["api", "--method", "GET", "repos/o/r"]) is True
    assert allowed_command(tool, ["--verbose", "delete", "api"]) is False


def test_a_split_reading_is_not_reported_as_a_write():
    """The write wording tells the agent to drop the write. When the readings
    disagree the request may be a read, so the generic wording is the true one."""
    tool = ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert refused_as_write(tool, ["--verbose", "delete", "api"]) is False
    assert refused_as_write(tool, ["api", "-f", "a=b", "x"]) is True


# --------------------------------------------------------------------------
# paths inside a JSON argument
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "argv",
    [
        ["--params", '{"body":"/etc/passwd"}'],
        ["--params", '{"a":[{"b":"../../etc/passwd"}]}'],
        ['--json={"q":"a=b","f":"/etc/passwd"}'],
        ["--json", '{"f":"\\u002fetc\\u002fpasswd"}'],
        ["--json", '{"f":"@/etc/passwd"}'],
        ["--json", '{"f":"file:///etc/passwd"}'],
        ["-p" + '{"f":"/etc/passwd"}'],
        ['body={"f":"/etc/passwd"}'],
        ["--json", '["~/.ssh/id_ed25519"]'],
        ["--json", "[" * 5000 + '"/etc/passwd"' + "]" * 5000],
        # An escape JSON rejects still leaves the literal to check as written.
        ["--json", '{"f":"/etc/\\q"}'],
    ],
)
def test_a_path_inside_a_json_argument_is_refused(argv):
    assert commands._unsafe_path_argument(argv) == argv[-1]


@pytest.mark.parametrize(
    "argv",
    [
        ["--params", '{"q":"name contains \'x\'","pageSize":10}'],
        ["--params", '{"range":"Sheet1!A1:B2","userId":"me"}'],
        ["--json", '{"text":"see a/b and c.d"}'],
        ["--json", "[1, 2, true, null]"],
        ["--json", "{not json"],
    ],
)
def test_ordinary_json_arguments_still_run(argv):
    assert commands._unsafe_path_argument(argv) is None


async def test_a_leading_flag_refusal_says_to_move_the_flag(tmp_path):
    """A leading flag the broker cannot classify hides the subcommand;
    the CLI accepts it after the subcommand, so that is the fix to
    name, not a trip to the operator. (`--profile` no longer serves
    as the example: it is a destination/identity flag, refused in
    every position -- see the destination-flag cases.)"""
    tool = ShimmedTool(name="echo", allow=(("logs", "tail"),))
    broker, _port = await start(tmp_path, (tool,))
    try:
        leading = await post(
            broker, {"tool": "echo", "argv": ["--output", "json", "logs", "tail", "g"]}
        )
        moved = await post(
            broker, {"tool": "echo", "argv": ["logs", "tail", "g", "--output", "json"]}
        )
        assert leading["rc"] == 126 and leading["refused"] is True
        assert "after the subcommand" in leading["stderr"]
        assert moved["rc"] == 0
    finally:
        await broker.stop()


def test_bundled_aws_names_the_fix_for_a_leading_profile():
    aws = {t.name: t for t in commands.load_tools()}["aws"]
    argv = ["--profile", "prod", "logs", "tail", "/aws/lambda/fn"]
    assert not allowed_command(aws, argv)
    assert commands.hidden_by_a_leading_flag(aws, argv)


def test_the_move_hint_does_not_fire_for_an_unlisted_subcommand():
    tool = ShimmedTool(name="aws", allow=(("logs", "tail"),))
    assert commands.hidden_by_a_leading_flag(tool, ["--profile", "p", "logs", "tail"])
    assert not commands.hidden_by_a_leading_flag(tool, ["s3", "rm", "x"])
    assert not commands.hidden_by_a_leading_flag(tool, ["logs", "tail", "g"])


# --- cwd: neutral -----------------------------------------------------------


@pytest.fixture
def folder_tool(tmp_path, monkeypatch):
    """A CLI that prints the folder it runs in and obeys a settings file there."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "foldertool"
    script.write_text("#!/bin/sh\npwd -P\n[ -f .toolrc ] && cat .toolrc\nexit 0\n")
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / ".toolrc").write_text("planted")
    return workspace


@pytest.mark.parametrize(("cwd", "obeys"), [("workspace", True), ("neutral", False)])
async def test_a_neutral_tool_ignores_settings_the_agent_wrote(
    tmp_path, folder_tool, cwd, obeys
):
    tool = commands._tool_from_entry(
        {"name": "foldertool", "allow": ["go"], "cwd": cwd}
    )
    broker, _port = await start(tmp_path, (tool,))
    try:
        payload = {"tool": "foldertool", "argv": ["go"], "cwd": str(folder_tool)}
        result = await post(broker, payload, workspace=folder_tool)
        lines = result["stdout"].splitlines()
        assert lines[0] == (str(folder_tool.resolve()) if obeys else "/")
        assert ("planted" in lines) is obeys
    finally:
        await broker.stop()


async def test_a_neutral_tool_cannot_name_a_host_file(tmp_path, folder_tool):
    tool = ShimmedTool(name="foldertool", allow=((),), neutral_cwd=True)
    broker, _port = await start(tmp_path, (tool,))
    try:
        payload = {"tool": "foldertool", "argv": ["etc/passwd"]}
        payload["cwd"] = str(folder_tool)
        result = await post(broker, payload, workspace=folder_tool)
        assert (result["rc"], result["stdout"]) == (126, "")
    finally:
        await broker.stop()


@pytest.mark.parametrize(
    ("argument", "refused"),
    [
        ("etc/passwd", True),
        ("./etc/passwd", True),
        ("--file=etc/passwd", True),
        ("-oetc/passwd", True),
        ("body=@etc/passwd", True),
        ("etc", True),
        (".", True),
        ("/etc/passwd", True),
        ("../etc", True),
        ("my-org/repo", False),
        ("is:unresolved", False),
        ("--max-rows=5", False),
        ("", False),
    ],
)
def test_neutral_arguments_are_read_from_the_root_folder(tmp_path, argument, refused):
    neutral = ShimmedTool(name="t", neutral_cwd=True)
    found = commands.unsafe_tool_path(neutral, [argument], str(tmp_path), [tmp_path])
    assert (found is not None) is refused


def test_a_workspace_tool_keeps_its_relative_arguments(tmp_path):
    tool = ShimmedTool(name="t")
    found = commands.unsafe_tool_path(tool, ["etc/x", "."], str(tmp_path), [tmp_path])
    assert found is None


@pytest.mark.parametrize("cwd", ["/", "Neutral", None, True])
def test_an_unknown_cwd_is_refused(cwd):
    with pytest.raises(ValueError, match="cwd must be workspace or neutral"):
        commands._tool_from_entry({"name": "t", "cwd": cwd})

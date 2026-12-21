"""Tests for cotf-brokerd: the privsep process boundary.

Load-bearing properties, in order: an unauthorized caller (wrong uid or
wrong token) gets nothing; a credential injected by brokerd never
crosses back to the caller, even when the upstream echoes it; command
argv policy is the existing allowlist/readback policy; and pid identity
verification rejects a reused pid (wrong start time) instead of waving
the TUI through to kill an innocent process.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import sys
import tempfile
from pathlib import Path

import pytest

from claude_on_the_fly import brokerd
from claude_on_the_fly.brokerd import (
    Brokerd,
    BrokerdClient,
    BrokerdConfig,
    BrokerdError,
    CredentialRoute,
    PeerCredentials,
)
from claude_on_the_fly.commands import ShimmedTool

SECRET = "sk-test-credential-value-12345"
TOKEN = "test-token-value"


@pytest.fixture
def tmp_path():
    """Short data dir: macOS caps AF_UNIX at 104 bytes and pytest's basetemp
    under /var/folders is longer than that once brokerd.sock is appended."""
    path = Path(tempfile.mkdtemp(prefix="cotf-bd-", dir="/tmp"))
    try:
        yield path
    finally:
        shutil.rmtree(path, ignore_errors=True)


def make_config(tmp_path: Path, **overrides) -> BrokerdConfig:
    config = BrokerdConfig(
        data_dir=tmp_path,
        token=TOKEN,
        workspace_roots=(tmp_path,),
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


@pytest.fixture
def running(tmp_path):
    servers = []

    def start(**overrides):
        server = brokerd.serve(make_config(tmp_path, **overrides))
        servers.append(server)
        client = BrokerdClient(server.socket_path, TOKEN)
        return server, client

    yield start
    for server in servers:
        server.shutdown_and_close()


# --- transport, permissions, authentication ---------------------------------


def test_socket_round_trip_and_permissions(running, tmp_path):
    server, client = running()
    result = client.ping()
    assert result["pong"] is True
    assert result["pid"] == os.getpid()
    assert result["peer_uid"] == os.getuid()
    if sys.platform.startswith("linux"):
        assert result["peer_mechanism"] == "so_peercred"
    if sys.platform == "darwin":
        # No SO_PEERCRED on macOS: getpeereid gives uid/gid and no pid.
        assert result["peer_mechanism"] == "getpeereid"
    assert stat.S_IMODE(server.socket_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(server.socket_path.parent.stat().st_mode) == 0o700
    assert server.socket_path == tmp_path / "brokerd" / "brokerd.sock"


def test_wrong_token_refused(running):
    server, _ = running()
    client = BrokerdClient(server.socket_path, "not-the-token")
    with pytest.raises(BrokerdError) as excinfo:
        client.ping()
    assert excinfo.value.code == "unauthorized"


def test_missing_token_refused(running):
    server, _ = running()
    with pytest.raises(BrokerdError) as excinfo:
        BrokerdClient(server.socket_path).ping()
    assert excinfo.value.code == "unauthorized"


def test_unauthorized_uid_refused_even_with_valid_token(running):
    # We cannot change our own uid in a test, so invert the allowlist:
    # our real uid is now the unauthorized one. SO_PEERCRED reports it
    # from the kernel, so this exercises the same refusal a foreign
    # uid would hit.
    _, client = running(allowed_uids=frozenset({os.getuid() + 4242}))
    with pytest.raises(BrokerdError) as excinfo:
        client.ping()
    assert excinfo.value.code == "unauthorized"


def test_authorize_without_peer_credentials_needs_token(tmp_path):
    peer = PeerCredentials(pid=None, uid=None, gid=None, mechanism="unavailable")
    broker = Brokerd(make_config(tmp_path, token=""))
    with pytest.raises(BrokerdError):
        broker.authorize(peer, None, "ping")
    broker = Brokerd(make_config(tmp_path))
    broker.authorize(peer, TOKEN, "ping")  # token alone admits, logged
    with pytest.raises(BrokerdError):
        broker.authorize(peer, "wrong", "ping")


def test_unknown_op_refused(running):
    _, client = running()
    with pytest.raises(BrokerdError) as excinfo:
        client.call("read_credential", {"route": "anthropic"})
    assert excinfo.value.code == "unknown_op"


def test_malformed_line_gets_error_not_disconnect(running):
    server, _ = running()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.connect(str(server.socket_path))
        conn.sendall(b"this is not json\n")
        response = json.loads(conn.recv(65536).split(b"\n")[0])
        assert response["ok"] is False
        # The connection survives: a valid request still answers.
        conn.sendall(json.dumps({"op": "ping", "token": TOKEN}).encode() + b"\n")
        response = json.loads(conn.recv(65536).split(b"\n")[0])
        assert response["ok"] is True


def test_second_brokerd_refuses_live_socket(running, tmp_path):
    running()
    with pytest.raises(RuntimeError, match="already running"):
        brokerd.serve(make_config(tmp_path))


# --- credential_route --------------------------------------------------------


def echo_transport(seen: dict):
    """Upstream that records what it received and echoes the credential
    back, the worst case for leaking it to the caller."""

    def transport(method, url, headers, body, timeout):
        seen.update(method=method, url=url, headers=dict(headers), body=body)
        return (
            200,
            {
                "Content-Type": "application/json",
                "X-Echo": headers.get("x-api-key", ""),
            },
            json.dumps({"echo": headers.get("x-api-key", "")}).encode(),
        )

    return transport


def test_credential_injected_upstream_and_never_returned(running):
    seen: dict = {}
    route = CredentialRoute(
        name="anthropic",
        upstream="https://api.example.test",
        header="x-api-key",
        secret=SECRET,
        allowed_tails=frozenset({"/v1/messages"}),
    )
    _, client = running(
        routes={"anthropic": route}, upstream_transport=echo_transport(seen)
    )
    result = client.credential_route(
        "anthropic",
        "/v1/messages",
        method="POST",
        headers={
            "x-api-key": "caller-supplied-key",
            "Content-Type": "application/json",
        },
        body=b'{"model": "x"}',
    )
    # Brokerd injected its own credential; the caller's was stripped.
    assert seen["headers"]["x-api-key"] == SECRET
    assert seen["url"] == "https://api.example.test/v1/messages"
    assert seen["body"] == b'{"model": "x"}'
    assert result["status"] == 200
    # Neither body nor headers hand the credential back, even echoed.
    assert SECRET.encode() not in result["body"]
    assert SECRET not in json.dumps(result["headers"])
    assert b"<redacted>" in result["body"]


def test_credential_from_env_var(running):
    seen: dict = {}
    route = CredentialRoute(
        name="openai",
        upstream="https://api.example.test",
        header="authorization",
        value_prefix="Bearer ",
        env_var="OPENAI_API_KEY",
    )
    _, client = running(
        routes={"openai": route},
        upstream_transport=echo_transport(seen),
        environ={"OPENAI_API_KEY": SECRET},
    )
    client.credential_route("openai", "/v1/models")
    assert seen["headers"]["authorization"] == f"Bearer {SECRET}"


def test_credential_route_refusals(running):
    route = CredentialRoute(
        name="anthropic",
        upstream="https://api.example.test",
        header="x-api-key",
        secret=SECRET,
        methods=frozenset({"POST"}),
        allowed_tails=frozenset({"/v1/messages"}),
    )
    _, client = running(routes={"anthropic": route})
    with pytest.raises(BrokerdError) as excinfo:
        client.credential_route("nope", "/v1/messages", method="POST")
    assert excinfo.value.code == "unknown_route"
    with pytest.raises(BrokerdError) as excinfo:
        client.credential_route("anthropic", "/v1/messages", method="GET")
    assert excinfo.value.code == "method_not_allowed"
    with pytest.raises(BrokerdError) as excinfo:
        client.credential_route("anthropic", "/v1/admin", method="POST")
    assert excinfo.value.code == "path_not_allowed"
    with pytest.raises(BrokerdError):
        client.credential_route("anthropic", "//evil.example/x", method="POST")


def test_plain_http_upstream_refused(running):
    route = CredentialRoute(
        name="local",
        upstream="http://api.example.test",
        header="x-api-key",
        secret=SECRET,
    )
    _, client = running(routes={"local": route})
    with pytest.raises(BrokerdError) as excinfo:
        client.credential_route("local", "/v1/messages", method="POST")
    assert excinfo.value.code == "bad_route"


def test_missing_credential_is_an_error_not_an_empty_header(running):
    route = CredentialRoute(
        name="anthropic",
        upstream="https://api.example.test",
        header="x-api-key",
        env_var="DEFINITELY_NOT_SET_XYZ",
    )
    _, client = running(routes={"anthropic": route}, environ={})
    with pytest.raises(BrokerdError) as excinfo:
        client.credential_route("anthropic", "/v1/messages", method="POST")
    assert excinfo.value.code == "credential_unavailable"
    assert SECRET not in excinfo.value.message


# --- command_run -------------------------------------------------------------


@pytest.fixture
def fake_tool(tmp_path, monkeypatch):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    script = bindir / "faketool"
    script.write_text(
        '#!/bin/sh\necho "ran: $@"\necho "secret-env: ${BROKERD_TEST_SECRET:-absent}"\n'
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    monkeypatch.setenv("BROKERD_TEST_SECRET", SECRET)
    return ShimmedTool(
        name="faketool",
        allow=(("hello",),),
        readback=frozenset({("auth", "token")}),
    )


def test_command_run_allowlisted(running, fake_tool, tmp_path):
    _, client = running(tools=(fake_tool,))
    result = client.command_run("faketool", ["hello", "world"], cwd=tmp_path)
    assert result["rc"] == 0
    assert result["refused"] is False
    assert "ran: hello world" in result["stdout"]
    # Brokerd's environment does not leak into the subprocess.
    assert "secret-env: absent" in result["stdout"]
    assert SECRET not in result["stdout"]


def test_command_run_refusals(running, fake_tool, tmp_path):
    _, client = running(tools=(fake_tool,))
    readback = client.command_run("faketool", ["auth", "token"], cwd=tmp_path)
    assert readback["refused"] is True
    assert readback["rc"] == 1
    not_allowed = client.command_run("faketool", ["delete", "everything"], cwd=tmp_path)
    assert not_allowed["refused"] is True
    assert not_allowed["rc"] == 126
    unknown = client.command_run("rm", ["-rf", "/"], cwd=tmp_path)
    assert unknown["refused"] is True
    assert unknown["rc"] == 127
    outside = client.command_run("faketool", ["hello"], cwd="/")
    assert outside["refused"] is True
    assert outside["rc"] == 126


# --- approval_decide ---------------------------------------------------------


def test_approval_decide_fails_closed_without_channel(running, tmp_path):
    _, client = running()
    result = client.approval_decide(
        "Bash", {"command": "rm -rf /"}, source="claude", workspace=tmp_path
    )
    assert result["behavior"] == "deny"
    assert result["subject"].startswith("bash-exact:")


def test_approval_decide_below_threshold_and_handler(running, tmp_path):
    _, client = running()
    # cotf-sourced read-only git is below the ask threshold, mirroring
    # PermissionService.decide.
    result = client.approval_decide(
        "Bash", {"command": "git status"}, source="cotf", workspace=tmp_path
    )
    assert result["behavior"] == "allow"

    seen = []
    _, client = running(
        approval_handler=lambda record: seen.append(record) or True,
        decisions_path=tmp_path / "decisions.jsonl",
        socket_path=tmp_path / "brokerd2" / "brokerd.sock",
    )
    result = client.approval_decide(
        "Bash", {"command": "make deploy"}, source="claude", workspace=tmp_path
    )
    assert result["behavior"] == "allow"
    assert seen[0]["subject"] == result["subject"]
    recorded = json.loads((tmp_path / "decisions.jsonl").read_text().strip())
    assert recorded["behavior"] == "allow"
    assert stat.S_IMODE((tmp_path / "decisions.jsonl").stat().st_mode) == 0o600


def test_approval_decide_unnamed_call_denied(running):
    _, client = running()
    assert client.approval_decide("")["behavior"] == "deny"


# --- pid_identity ------------------------------------------------------------


def test_pid_identity_self_snapshot_and_verify(running):
    _, client = running()
    snapshot = client.pid_identity(os.getpid())
    assert snapshot["ok"] is True
    assert snapshot["pid"] == os.getpid()
    assert snapshot["cmdline"]
    if sys.platform.startswith("linux"):
        assert snapshot["start_time"] is not None
        verified = client.pid_identity(
            os.getpid(),
            expected_start_time=snapshot["start_time"],
            expected_cmdline_contains=snapshot["cmdline"].split()[0],
        )
        assert verified["ok"] is True


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="start time via /proc is Linux-only"
)
def test_pid_identity_rejects_reused_pid(running):
    _, client = running()
    snapshot = client.pid_identity(os.getpid())
    # A fake (earlier) start time is exactly what a reused pid looks
    # like: same pid, different process lifetime.
    result = client.pid_identity(
        os.getpid(), expected_start_time=snapshot["start_time"] - 3600
    )
    assert result["ok"] is False
    assert "reused" in result["reason"]
    result = client.pid_identity(
        os.getpid(), expected_cmdline_contains="definitely-not-this-process"
    )
    assert result["ok"] is False
    assert "cmdline" in result["reason"]


def test_pid_identity_missing_process(running):
    _, client = running()
    # A pid that cannot exist (above the usual pid_max ceiling is not
    # guaranteed, so spawn-and-reap a child and use its pid instead if
    # this one somehow resolves).
    result = client.pid_identity(2**30)
    assert result["ok"] is False
    assert result["reason"]


def test_pid_identity_local_helper():
    identity = brokerd.pid_identity(os.getpid())
    assert identity.pid == os.getpid()
    assert identity.cmdline
    with pytest.raises(ProcessLookupError):
        brokerd.pid_identity(2**30)


# --- config file / client plumbing -------------------------------------------


def test_routes_from_config_rejects_embedded_secret(tmp_path):
    config = tmp_path / "brokerd.json"
    config.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "name": "anthropic",
                        "upstream": "https://api.example.test",
                        "header": "x-api-key",
                        "secret": SECRET,
                    }
                ]
            }
        )
    )
    with pytest.raises(ValueError, match="must not contain credential"):
        brokerd._routes_from_config(config)

    config.write_text(
        json.dumps(
            {
                "routes": [
                    {
                        "name": "anthropic",
                        "upstream": "https://api.example.test",
                        "header": "x-api-key",
                        "env_var": "ANTHROPIC_API_KEY",
                        "allowed_tails": ["/v1/messages"],
                    }
                ]
            }
        )
    )
    routes = brokerd._routes_from_config(config)
    assert routes["anthropic"].env_var == "ANTHROPIC_API_KEY"
    assert routes["anthropic"].allowed_tails == frozenset({"/v1/messages"})
    assert SECRET not in repr(routes["anthropic"])


def test_client_from_data_dir_reads_token_file(running, tmp_path):
    running()
    token_path = tmp_path / "brokerd" / "token"
    token_path.write_text(TOKEN + "\n")
    client = BrokerdClient.from_data_dir(tmp_path)
    assert client.ping()["pong"] is True

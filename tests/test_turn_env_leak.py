"""A turn's per-session environment must not outlive the turn.

On 2026-12-18 an operator restarted the daemons from inside an agent turn. The
restarted jobs daemon inherited that turn's HTTPS_PROXY (a per-session egress
proxy). The proxy died with the old daemon, the jobs daemon then started cotf's
shared tmux server, and every later pane inherited the dead proxy from the
server's global environment: 11 chats and 3 jobs hung on "connection refused".
Two fixes, one test group each: daemons drop inherited turn variables at
start-up, and a codex pane sets or unsets every turn-scoped key explicitly.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox
from claude_on_the_fly.backends import codex as codex_mod

DEAD_PROXY = "http://127.0.0.1:62906"
BROKER_URL = "http://127.0.0.1:64585/_session/abc123/chatgpt"


def _turn_environ(**extra: str) -> dict[str, str]:
    environ = {
        "PATH": "/usr/bin",
        "HOME": "/home/op",
        "COTF_CMD_ENDPOINT": "http://127.0.0.1:64586",
        "COTF_CMD_TOKEN": "turn-token",
        "COTF_APPROVE_URL": "http://127.0.0.1:64587/decide",
        "COTF_APPROVE_TOKEN": "approve-token",
        "CODEX_THREAD_ID": "thread-1",
        "HTTPS_PROXY": DEAD_PROXY,
        "https_proxy": "http://cotf:tok@127.0.0.1:62906",
        "NO_PROXY": "localhost,127.0.0.1,::1",
        "COTF_CHATGPT_BASE_URL": BROKER_URL,
    }
    environ.update(extra)
    return environ


# --- daemon start-up ---------------------------------------------------------


def test_a_daemon_started_inside_a_turn_drops_the_turn_variables() -> None:
    environ = _turn_environ()
    dropped = sandbox.drop_inherited_turn_env(environ)
    assert sorted(dropped) == sorted(
        [
            "COTF_CMD_ENDPOINT",
            "COTF_CMD_TOKEN",
            "COTF_APPROVE_URL",
            "COTF_APPROVE_TOKEN",
            "CODEX_THREAD_ID",
            "HTTPS_PROXY",
            "https_proxy",
            "COTF_CHATGPT_BASE_URL",
        ]
    )
    assert environ == {
        "PATH": "/usr/bin",
        "HOME": "/home/op",
        "NO_PROXY": "localhost,127.0.0.1,::1",
    }


def test_the_operator_own_proxy_and_local_model_survive_a_turn_restart() -> None:
    environ = _turn_environ(
        HTTP_PROXY="http://proxy.corp.example:3128",
        ANTHROPIC_BASE_URL="http://localhost:11434",
    )
    sandbox.drop_inherited_turn_env(environ)
    assert environ["HTTP_PROXY"] == "http://proxy.corp.example:3128"
    assert environ["ANTHROPIC_BASE_URL"] == "http://localhost:11434"


def test_a_daemon_started_from_an_operator_shell_keeps_everything() -> None:
    environ = {
        "PATH": "/usr/bin",
        "HTTPS_PROXY": "http://127.0.0.1:8888",
        "CODEX_THREAD_ID": "operator-codex",
    }
    before = dict(environ)
    assert sandbox.drop_inherited_turn_env(environ) == []
    assert environ == before


def test_the_drop_is_logged_by_name_never_by_value(caplog) -> None:
    import logging

    with caplog.at_level(logging.WARNING, logger=sandbox.logger.name):
        sandbox.drop_inherited_turn_env(_turn_environ())
    assert "COTF_CMD_TOKEN" in caplog.text
    assert "turn-token" not in caplog.text
    assert "62906" not in caplog.text


def test_the_default_target_is_the_process_environment(monkeypatch) -> None:
    monkeypatch.setenv("COTF_CMD_TOKEN", "turn-token")
    monkeypatch.setenv("HTTPS_PROXY", DEAD_PROXY)
    sandbox.drop_inherited_turn_env()
    assert "COTF_CMD_TOKEN" not in os.environ
    assert "HTTPS_PROXY" not in os.environ


class _Started(Exception):
    pass


def _stop_at_scrub(monkeypatch) -> None:
    def scrub(environ=None):
        raise _Started

    monkeypatch.setattr(sandbox, "drop_inherited_turn_env", scrub)


@pytest.mark.parametrize(
    ("module", "argv"),
    [
        ("claude_on_the_fly.slack", ["cotf-slack"]),
        ("claude_on_the_fly.telegram", ["cotf-telegram"]),
        ("claude_on_the_fly.cron", ["cotf-cron"]),
        ("claude_on_the_fly.watchdog", None),
    ],
)
def test_every_daemon_scrubs_before_it_loads_settings(
    module, argv, monkeypatch
) -> None:
    import importlib

    from claude_on_the_fly import envfile

    target = importlib.import_module(module)
    _stop_at_scrub(monkeypatch)
    loaded: list[bool] = []
    monkeypatch.setattr(envfile, "load_into_process", lambda: loaded.append(True))
    if argv is not None:
        monkeypatch.setattr("sys.argv", argv)
    with pytest.raises(_Started):
        target.main() if argv is not None else target.main([])
    assert loaded == []


def test_the_jobs_worker_scrubs_but_its_other_commands_do_not(monkeypatch) -> None:
    from claude_on_the_fly.jobs import cli

    _stop_at_scrub(monkeypatch)
    with pytest.raises(_Started):
        cli._cmd_run()
    monkeypatch.setattr(cli, "_cmd_doctor", lambda: 0)
    monkeypatch.setattr("sys.argv", ["cotf-jobs", "doctor"])
    assert cli.main() == 0


# --- codex pane env file -----------------------------------------------------


def test_the_pane_file_unsets_turn_keys_this_turn_does_not_set(tmp_path) -> None:
    path = codex_mod._pane_env_file({"COTF_CMD_TOKEN": "t"}, tmp_path / "pane.env")
    assert path is not None
    body = path.read_text()
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "ALL_PROXY"):
        assert f"unset {key}\n" in body
    assert "unset COTF_CMD_TOKEN" not in body


def test_the_pane_file_sets_turn_keys_even_when_the_daemon_has_them(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.corp.example:3128")
    path = codex_mod._pane_env_file(
        {"HTTP_PROXY": "http://proxy.corp.example:3128"}, tmp_path / "pane.env"
    )
    assert path is not None
    assert "export HTTP_PROXY=http://proxy.corp.example:3128\n" in path.read_text()


@pytest.mark.skipif(shutil.which("tmux") is None, reason="needs tmux")
def test_a_pane_on_a_server_holding_a_dead_proxy_does_not_see_it(tmp_path) -> None:
    """The 2026-12-18 sequence on a real tmux server."""
    socket = Path("/tmp") / f"cotf-leak-{uuid.uuid4().hex[:8]}"
    poisoned = {**os.environ, "HTTPS_PROXY": DEAD_PROXY}
    clean = {k: v for k, v in os.environ.items() if k != "HTTPS_PROXY"}
    clean.pop("TMUX", None)
    poisoned.pop("TMUX", None)
    tmux = ["tmux", "-f", "/dev/null", "-S", str(socket)]
    try:
        subprocess.run(
            [*tmux, "new-session", "-d", "-s", "first"], env=poisoned, check=True
        )
        env_file = codex_mod._pane_env_file({}, tmp_path / "pane.env")
        assert env_file is not None
        out = tmp_path / "seen"
        subprocess.run(
            [
                *tmux,
                "new-session",
                "-d",
                "-s",
                "second",
                f". {env_file}; printf '%s' \"${{HTTPS_PROXY-unset}}\" > {out}",
            ],
            env=clean,
            check=True,
        )
        for _ in range(100):
            if out.exists() and out.read_text():
                break
            subprocess.run(["sleep", "0.05"], check=True)
        assert out.read_text() == "unset"
    finally:
        subprocess.run([*tmux, "kill-server"], capture_output=True)
        socket.unlink(missing_ok=True)


def test_a_malformed_proxy_url_is_not_read_as_loopback() -> None:
    environ = _turn_environ(HTTPS_PROXY="http://[::1")
    sandbox.drop_inherited_turn_env(environ)
    assert environ["HTTPS_PROXY"] == "http://[::1"

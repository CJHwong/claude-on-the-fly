"""Gap tests for backends/codex.py: pane staging failure, swapped codex home."""

from __future__ import annotations

import logging
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from claude_on_the_fly import tmux
from claude_on_the_fly.backends import codex as codex_mod


@pytest.fixture
def own_socket(monkeypatch: pytest.MonkeyPatch):
    """A shallow panes root: pytest's tmp_path overruns the 104-byte sun_path."""
    root = Path(tempfile.mkdtemp(prefix="cotf-t-", dir="/tmp"))
    monkeypatch.setattr(tmux, "panes_root", lambda: root)
    yield root
    shutil.rmtree(root, ignore_errors=True)


async def test_pane_output_that_cannot_be_staged_runs_the_turn_unhosted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    own_socket: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    pane = tmux.pane_for("cotf-job-gaps")
    assert pane is not None
    follower = codex_mod._RolloutFollower(tmp_path, None, None)
    created = MagicMock()
    created.returncode = 0
    created.communicate = AsyncMock(return_value=(b"", b""))
    real_write = tmux.write_turn_file

    def write_turn_file(path: Path, body: str, *args, **kwargs):
        if path.name.endswith("out"):
            raise PermissionError("tap directory is read-only")
        return real_write(path, body, *args, **kwargs)

    monkeypatch.setattr(tmux, "alive", lambda _pane: True)
    monkeypatch.setattr(tmux, "write_turn_file", write_turn_file)
    spawned = AsyncMock(return_value=created)

    with (
        patch("asyncio.create_subprocess_exec", spawned),
        caplog.at_level(logging.WARNING),
        pytest.raises(codex_mod._PaneUnavailable) as caught,
    ):
        await codex_mod._run_codex_in_pane(
            pane, ["codex", "p"], tmp_path, dict(os.environ), follower, timeout=5
        )

    assert isinstance(caught.value.__cause__, PermissionError)
    assert "could not stage pane output" in caplog.text
    # Only `new-session` ran: no pipe-pane tap was attempted after the refusal.
    assert spawned.await_count == 1
    tmux.kill(pane)


async def test_a_swapped_codex_home_refuses_to_spawn(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spawned = AsyncMock()
    real_verify = codex_mod.codex_state.verify_home
    checks: list[bool] = []

    def verify_home(workspace: Path, **kwargs: Any) -> bool:
        # `ensure_home` verifies its own links with `shared=`; the check under
        # test is the bare re-verification right before the spawn.
        if kwargs:
            return real_verify(workspace, **kwargs)
        checks.append(True)
        return False

    monkeypatch.setattr(codex_mod.codex_state, "verify_home", verify_home)

    with (
        patch("asyncio.create_subprocess_exec", spawned),
        pytest.raises(RuntimeError, match="refusing to run on a swapped home"),
    ):
        await codex_mod._run_codex_exec(
            tmp_path, ["codex", "exec", "prompt"], timeout=None
        )

    assert checks == [True]
    spawned.assert_not_called()

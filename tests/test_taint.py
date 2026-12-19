"""P1-3 taint gate: mark, refuse execution, digest-bound clear, re-taint."""

from __future__ import annotations

from pathlib import Path

import pytest

from claude_on_the_fly.taint import TaintRegistry, maybe_mark_fetch


@pytest.fixture()
def registry(tmp_path: Path) -> TaintRegistry:
    return TaintRegistry(tmp_path / "state" / "taint.json")


def test_mark_and_refuse_execution(
    registry: TaintRegistry, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_TAINT", "enforce")
    script = tmp_path / "downloaded.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    registry.mark(script, source="download")
    assert registry.is_tainted(script)
    assert registry.check_execution([str(script)]) is not None
    assert registry.check_execution(["bash", str(script)]) is not None
    assert registry.check_execution(["ls", "-la"], cwd=tmp_path) is None


def test_warn_mode_allows_but_logs(
    registry: TaintRegistry, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_TAINT", "warn")
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    registry.mark(script, source="download")
    assert registry.check_execution([str(script)]) is None


def test_digest_bound_clear_and_retaint(
    registry: TaintRegistry, tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_TAINT", "enforce")
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    entry = registry.mark(script, source="download")
    assert not registry.clear(script, "0" * 64, approver="op")
    assert registry.clear(script, entry.digest, approver="op")
    assert not registry.is_tainted(script)
    script.write_text("echo changed\n", encoding="utf-8")
    assert registry.is_tainted(script)


def test_directory_taint_covers_children(
    registry: TaintRegistry, tmp_path: Path
) -> None:
    repo = tmp_path / "cloned"
    repo.mkdir()
    (repo / "setup.py").write_text("x=1\n", encoding="utf-8")
    registry.mark(repo, source="git clone")
    assert registry.is_tainted(repo / "setup.py")


def test_maybe_mark_fetch_clone(tmp_path: Path, monkeypatch) -> None:
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("COTF_TAINT", "enforce")
    repo = tmp_path / "ws" / "proj"
    repo.mkdir(parents=True)
    (repo / "a.py").write_text("x=1\n", encoding="utf-8")
    maybe_mark_fetch(
        ["git", "clone", "https://example.invalid/proj.git"], tmp_path / "ws"
    )
    registry = TaintRegistry()
    assert registry.is_tainted(repo / "a.py")


def test_state_file_permissions(registry: TaintRegistry, tmp_path: Path) -> None:
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n", encoding="utf-8")
    registry.mark(script, source="download")
    assert oct(registry.state_path.stat().st_mode)[-3:] == "600"

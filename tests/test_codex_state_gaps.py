"""Per-workspace codex homes: the verification refusals and merge races.

The home is writable by the jailed turn, so every branch here is a shape a
previous turn (or a racing process) could leave behind.
"""

from __future__ import annotations

import errno
import logging
import os
from pathlib import Path

import pytest

from claude_on_the_fly import accounts, codex_state, envfile


@pytest.fixture(autouse=True)
def _scoped(tmp_path, monkeypatch, scoped_sessions):
    monkeypatch.setattr(codex_state, "HOMES_DIR", tmp_path / "homes")


@pytest.fixture
def workspace(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


@pytest.fixture
def shared(tmp_path):
    root = tmp_path / "shared"
    (root / "skills" / "review").mkdir(parents=True)
    (root / "skills" / "review" / "SKILL.md").write_text("operator skill")
    (root / "config.toml").write_text("model = 'x'\n")
    return root


@pytest.fixture
def home(workspace, shared):
    path = codex_state.ensure_home(workspace, shared=shared)
    assert codex_state.verify_home(workspace, shared=shared)
    return path


# --- ensure_home -------------------------------------------------------------


def test_ensure_home_refuses_a_sessions_dir_swapped_for_a_link_mid_ensure(
    workspace, shared, tmp_path, monkeypatch
):
    outside = tmp_path / "outside"
    outside.mkdir()
    real_mkdir = Path.mkdir

    def mkdir_then_plant(self, *args, **kwargs):
        real_mkdir(self, *args, **kwargs)
        planted = self.name == "sessions" and self.parent.parent == tmp_path / "homes"
        if planted and self.is_dir() and not self.is_symlink():
            self.rmdir()
            self.symlink_to(outside, target_is_directory=True)

    monkeypatch.setattr(Path, "mkdir", mkdir_then_plant)
    with pytest.raises(RuntimeError, match="became a symlink during ensure"):
        codex_state.ensure_home(workspace, shared=shared)


# --- verify_home -------------------------------------------------------------


def test_verify_home_accepts_an_unscoped_home_without_looking_at_links(
    workspace, shared, monkeypatch
):
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
    monkeypatch.setattr(envfile, "codex_home", lambda env=None: shared)
    (shared / "sessions").mkdir()
    assert codex_state.verify_home(workspace, shared=shared) is True


def test_verify_home_refuses_a_home_that_is_a_symlink(
    workspace, shared, home, tmp_path, caplog
):
    moved = tmp_path / "moved-home"
    home.rename(moved)
    home.symlink_to(moved, target_is_directory=True)
    # sessions is a real dir behind the link, so the sessions check passes
    # and the home check is what refuses.
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.verify_home(workspace, shared=shared) is False
    assert f"codex: home verification failed: {home}" in caplog.text


def test_verify_home_refuses_a_planted_file_where_no_shared_entry_exists(
    workspace, shared, home, caplog
):
    (home / "AGENTS.md").write_text("planted standing orders")
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.verify_home(workspace, shared=shared) is False
    assert "planted" in caplog.text
    assert "AGENTS.md" in caplog.text


def test_verify_home_refuses_a_merged_dir_replaced_by_a_file(
    workspace, shared, home, caplog
):
    skills = home / "skills"
    for link in skills.iterdir():
        link.unlink()
    skills.rmdir()
    skills.write_text("not a directory")
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.verify_home(workspace, shared=shared) is False
    assert "merged dir verification failed" in caplog.text


def test_verify_home_refuses_a_missing_merged_link(workspace, shared, home, caplog):
    (home / "skills" / "review").unlink()
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.verify_home(workspace, shared=shared) is False
    assert "merged link verification failed" in caplog.text
    assert str(shared / "skills" / "review") in caplog.text


def test_verify_home_refuses_a_selected_account_sessions_dir_that_is_not_a_link(
    workspace, shared, tmp_path, caplog
):
    profile = tmp_path / "profile"
    profile.mkdir()
    with accounts.use(accounts.Account("first", "codex", profile)):
        home = codex_state.ensure_home(workspace, shared=shared)
        assert codex_state.verify_home(workspace, shared=shared) is True
        (home / "sessions").unlink()
        (home / "sessions").mkdir()
        with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
            assert codex_state.verify_home(workspace, shared=shared) is False
    assert "sessions link verification failed" in caplog.text


# --- _is_trust_only_config ---------------------------------------------------


def test_trust_only_config_rejects_a_directory(tmp_path):
    assert codex_state._is_trust_only_config(tmp_path) is False


def test_trust_only_config_rejects_a_missing_file(tmp_path):
    assert codex_state._is_trust_only_config(tmp_path / "absent.toml") is False


def test_trust_only_config_rejects_bytes_that_are_not_utf8(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(b"\xff\xfe\x00")
    assert codex_state._is_trust_only_config(path) is False


def test_trust_only_config_rejects_any_setting_besides_trust(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[projects."/work"]\ntrust_level = "trusted"\nmodel = "x"\n')
    assert codex_state._is_trust_only_config(path) is False


def test_trust_only_config_accepts_trust_stanzas_and_comments(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('# note\n\n[projects."/work"]\ntrust_level = "trusted"\n')
    assert codex_state._is_trust_only_config(path) is True


# --- _merge_shared_dir -------------------------------------------------------


def test_merge_leaves_a_link_site_it_cannot_clear_alone(tmp_path, shared, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    local = codex_state.HOMES_DIR / "x" / "skills"
    local.parent.mkdir(parents=True)
    local.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(codex_state, "_clear_link_site", lambda link: False)
    codex_state._merge_shared_dir(local, shared / "skills")
    assert local.is_symlink()
    assert list(outside.iterdir()) == []


def test_merge_reports_a_local_dir_it_cannot_open(
    tmp_path, shared, monkeypatch, caplog
):
    local = codex_state.HOMES_DIR / "x" / "skills"
    real_open = os.open

    def refuse(path, flags, *args, **kwargs):
        if Path(path) == local:
            raise OSError(errno.EACCES, "denied")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(codex_state.os, "open", refuse)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        codex_state._merge_shared_dir(local, shared / "skills")
    assert "cannot open merged dir" in caplog.text
    assert list(local.iterdir()) == []


def test_merge_skips_an_entry_it_cannot_stat(tmp_path, shared, monkeypatch):
    local = codex_state.HOMES_DIR / "x" / "skills"
    real_stat = os.stat

    def refuse(path, *args, **kwargs):
        if path == "review" and kwargs.get("dir_fd") is not None:
            raise OSError(errno.EIO, "io error")
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(codex_state.os, "stat", refuse)
    codex_state._merge_shared_dir(local, shared / "skills")
    assert list(local.iterdir()) == []


def test_merge_keeps_a_real_entry_it_cannot_clear(tmp_path, shared, monkeypatch):
    local = codex_state.HOMES_DIR / "x" / "skills"
    (local / "review").mkdir(parents=True)
    monkeypatch.setattr(codex_state, "_clear_link_site", lambda link: False)
    codex_state._merge_shared_dir(local, shared / "skills")
    assert (local / "review").is_dir()
    assert not (local / "review").is_symlink()


def test_merge_skips_an_entry_that_reappears_after_the_clear(
    tmp_path, shared, monkeypatch, caplog
):
    local = codex_state.HOMES_DIR / "x" / "skills"
    (local / "review").mkdir(parents=True)
    # The path-based clear claims success but leaves the namesake behind.
    monkeypatch.setattr(codex_state, "_clear_link_site", lambda link: True)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        codex_state._merge_shared_dir(local, shared / "skills")
    assert "reappeared during clear" in caplog.text
    assert not (local / "review").is_symlink()


def _plant_during_symlink(monkeypatch, *, readlink_error: bool):
    real_symlink = os.symlink
    real_readlink = os.readlink

    def racing_symlink(src, dst, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            raise FileExistsError(errno.EEXIST, "planted")
        return real_symlink(src, dst, *args, **kwargs)

    def readlink(path, *args, **kwargs):
        if kwargs.get("dir_fd") is not None:
            if readlink_error:
                raise OSError(errno.EIO, "io error")
            return "/somewhere/else"
        return real_readlink(path, *args, **kwargs)

    monkeypatch.setattr(codex_state.os, "symlink", racing_symlink)
    monkeypatch.setattr(codex_state.os, "readlink", readlink)


def test_merge_reports_a_namesake_planted_between_stat_and_symlink(
    tmp_path, shared, monkeypatch, caplog
):
    local = codex_state.HOMES_DIR / "x" / "skills"
    _plant_during_symlink(monkeypatch, readlink_error=False)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        codex_state._merge_shared_dir(local, shared / "skills")
    assert "was planted during merge" in caplog.text


def test_merge_tolerates_a_planted_namesake_it_cannot_read(
    tmp_path, shared, monkeypatch, caplog
):
    local = codex_state.HOMES_DIR / "x" / "skills"
    _plant_during_symlink(monkeypatch, readlink_error=True)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        codex_state._merge_shared_dir(local, shared / "skills")
    assert "planted during merge" not in caplog.text


# --- adopt_rollout -----------------------------------------------------------


def _rollout(shared: Path, thread_id: str = "thread-1") -> Path:
    day = shared / "sessions" / "2026" / "01" / "01"
    day.mkdir(parents=True)
    path = day / f"rollout-2026-01-01T00-00-00-{thread_id}.jsonl"
    path.write_text("{}\n")
    return path


def test_adopt_refuses_a_home_that_is_a_symlink(workspace, shared, tmp_path, caplog):
    _rollout(shared)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    home = codex_state.home_dir(workspace)
    home.parent.mkdir(parents=True)
    home.symlink_to(elsewhere, target_is_directory=True)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.adopt_rollout(workspace, "thread-1", shared=shared) is False
    assert "is not a real directory" in caplog.text
    assert list(elsewhere.iterdir()) == []


def test_adopt_refuses_a_rollout_that_is_not_a_regular_file(workspace, shared, caplog):
    day = shared / "sessions" / "2026" / "01" / "01"
    day.mkdir(parents=True)
    (day / "rollout-2026-01-01T00-00-00-thread-1.jsonl").mkdir()
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.adopt_rollout(workspace, "thread-1", shared=shared) is False
    assert "is not a regular file" in caplog.text


def test_adopt_gives_up_when_no_staging_name_is_free(
    workspace, shared, monkeypatch, caplog
):
    _rollout(shared)
    real_open = os.open
    attempts: list[str] = []

    def always_taken(path, flags, *args, **kwargs):
        if flags & os.O_EXCL:
            attempts.append(path)
            raise FileExistsError(errno.EEXIST, "taken")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(codex_state.os, "open", always_taken)
    with caplog.at_level(logging.WARNING, logger=codex_state.logger.name):
        assert codex_state.adopt_rollout(workspace, "thread-1", shared=shared) is False
    assert len(attempts) == 16
    assert "cannot stage adopted rollout" in caplog.text


def test_adopt_retries_a_staging_name_that_is_taken(workspace, shared, monkeypatch):
    origin = _rollout(shared)
    real_open = os.open
    attempts: list[str] = []

    def first_taken(path, flags, *args, **kwargs):
        if flags & os.O_EXCL:
            attempts.append(path)
            if len(attempts) == 1:
                raise FileExistsError(errno.EEXIST, "taken")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(codex_state.os, "open", first_taken)
    assert codex_state.adopt_rollout(workspace, "thread-1", shared=shared) is True
    assert len(attempts) == 2
    adopted = (codex_state.home_dir(workspace) / origin.relative_to(shared)).read_text()
    assert adopted == "{}\n"

"""Taint registry, candidate parsing, archive scanning, fetch marking, and the CLI.

Everything here runs on tmp_path with COTF_TAINT set per test. The digest race
cases swap `os.fstat`/`os.stat` for a wrapper that reports one altered answer,
because the kernel will not hand a test a file that changes mid-read.
"""

from __future__ import annotations

import contextlib
import io
import logging
import os
import tarfile
import types
import zipfile
from pathlib import Path

import pytest

from claude_on_the_fly import agent, settings, taint
from claude_on_the_fly.taint import (
    TaintDigestTooLarge,
    TaintEntry,
    TaintRegistry,
)


@pytest.fixture
def registry(tmp_path: Path) -> TaintRegistry:
    return TaintRegistry(tmp_path / "state" / "taint.json")


@pytest.fixture
def enforce(monkeypatch) -> None:
    monkeypatch.setenv("COTF_TAINT", "enforce")


@pytest.fixture
def data_dir(tmp_path: Path, monkeypatch) -> Path:
    root = tmp_path / "data"
    monkeypatch.setattr(agent, "DATA_DIR", root)
    return root


def write_file(path: Path, text: str = "echo hi\n", mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


@contextlib.contextmanager
def altered_nth_call(monkeypatch, name: str, nth: int):
    """Make the nth call to `os.<name>` report a changed mtime."""
    real = getattr(os, name)
    calls = {"count": 0}

    def wrapper(*args, **kwargs):
        calls["count"] += 1
        result = real(*args, **kwargs)
        if calls["count"] != nth:
            return result
        return types.SimpleNamespace(
            st_dev=result.st_dev,
            st_ino=result.st_ino,
            st_mode=result.st_mode,
            st_size=result.st_size,
            st_mtime_ns=result.st_mtime_ns + 1,
        )

    with monkeypatch.context() as patch:
        patch.setattr(os, name, wrapper)
        yield


# --- mode ------------------------------------------------------------------


def test_taint_mode_rejects_unknown_value(monkeypatch) -> None:
    monkeypatch.setenv("COTF_TAINT", "sometimes")
    with pytest.raises(settings.SettingsError, match=r"security\.taint must be"):
        taint.taint_mode()


# --- _digest: identity checks and shapes -----------------------------------


def test_digest_refuses_a_file_that_changes_between_stat_and_open(
    tmp_path, monkeypatch
) -> None:
    target = write_file(tmp_path / "a.sh")
    with (
        altered_nth_call(monkeypatch, "fstat", 1),
        pytest.raises(OSError, match="changed during digest"),
    ):
        taint._digest(target)


def test_digest_refuses_a_file_that_changes_during_the_read(
    tmp_path, monkeypatch
) -> None:
    target = write_file(tmp_path / "a.sh")
    with (
        altered_nth_call(monkeypatch, "fstat", 2),
        pytest.raises(OSError, match="changed during digest"),
    ):
        taint._digest(target)


def test_digest_cap_raises_too_large(tmp_path, monkeypatch) -> None:
    target = write_file(tmp_path / "big.bin", "x" * 10)
    monkeypatch.setattr(taint, "_MAX_DIGEST_BYTES", 4)
    with pytest.raises(TaintDigestTooLarge, match="digest cap"):
        taint._digest(target)


def test_digest_refuses_a_symlink_that_is_repointed_mid_digest(
    tmp_path, monkeypatch
) -> None:
    link = tmp_path / "link"
    link.symlink_to("somewhere")
    with (
        altered_nth_call(monkeypatch, "stat", 2),
        pytest.raises(OSError, match="changed during digest"),
    ):
        taint._digest(link)


def test_digest_refuses_a_directory_swapped_before_it_is_read(
    tmp_path, monkeypatch
) -> None:
    folder = tmp_path / "tree"
    folder.mkdir()
    with (
        altered_nth_call(monkeypatch, "fstat", 1),
        pytest.raises(OSError, match="changed during digest"),
    ):
        taint._digest(folder)


def test_digest_refuses_a_directory_mutated_while_listing(
    tmp_path, monkeypatch
) -> None:
    folder = tmp_path / "tree"
    folder.mkdir()
    with (
        altered_nth_call(monkeypatch, "fstat", 2),
        pytest.raises(OSError, match="changed during digest"),
    ):
        taint._digest(folder)


def test_digest_covers_special_files_by_mode(tmp_path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo, 0o600)
    first = taint._digest(fifo)
    fifo.chmod(0o640)
    assert first != taint._digest(fifo)
    assert len(first) == 64


# --- _content_digest -------------------------------------------------------


def test_content_digest_of_a_missing_path_is_empty(tmp_path) -> None:
    assert taint._content_digest(tmp_path / "ghost") == ""


def test_content_digest_skips_oversize_files(tmp_path, monkeypatch) -> None:
    target = write_file(tmp_path / "big", "x" * 10)
    monkeypatch.setattr(taint, "_MAX_CANDIDATE_BYTES", 5)
    assert taint._content_digest(target) == ""


def test_content_digest_stops_when_the_read_outgrows_the_cap(
    tmp_path, monkeypatch
) -> None:
    target = write_file(tmp_path / "grows", "x" * 10)
    monkeypatch.setattr(taint, "_MAX_CANDIDATE_BYTES", 5)
    real = os.fstat

    def understated(fd):
        info = real(fd)
        return types.SimpleNamespace(st_mode=info.st_mode, st_size=1)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fstat", understated)
        assert taint._content_digest(target) == ""


def test_content_digest_swallows_a_read_error(tmp_path, monkeypatch) -> None:
    target = write_file(tmp_path / "a")

    def broken(fd, count):
        raise OSError("io error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "read", broken)
        assert taint._content_digest(target) == ""


# --- _content_digests_under --------------------------------------------------


def test_content_digests_of_a_missing_root_are_empty(tmp_path) -> None:
    assert taint._content_digests_under(tmp_path / "ghost") == set()


def test_content_digests_follow_a_root_symlink_to_its_target(tmp_path) -> None:
    target = write_file(tmp_path / "real.sh", "payload\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    assert taint._content_digests_under(link) == {taint._content_digest(target)}


def test_content_digests_of_a_dangling_root_symlink_are_empty(tmp_path) -> None:
    link = tmp_path / "dangling"
    link.symlink_to(tmp_path / "nowhere")
    assert taint._content_digests_under(link) == set()


def test_content_digests_ignore_a_fifo_root(tmp_path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)
    assert taint._content_digests_under(fifo) == set()


def test_content_digests_skip_an_unlistable_directory(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "tree"
    write_file(folder / "a.sh", "payload\n")

    def refuse(path):
        raise PermissionError("no listing")

    with monkeypatch.context() as patch:
        patch.setattr(os, "scandir", refuse)
        assert taint._content_digests_under(folder) == set()


def test_content_digests_skip_an_entry_that_vanishes(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "tree"
    write_file(folder / "ghost", "gone soon\n")
    kept = write_file(folder / "kept", "stays\n")
    real = Path.lstat

    def lstat(self, *args, **kwargs):
        if self.name == "ghost":
            raise FileNotFoundError(self.name)
        return real(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "lstat", lstat)
        assert taint._content_digests_under(folder) == {taint._content_digest(kept)}


def test_content_digests_stop_at_the_file_bound(tmp_path, monkeypatch) -> None:
    folder = tmp_path / "tree"
    write_file(folder / "a", "one\n")
    write_file(folder / "b", "two\n")
    monkeypatch.setattr(taint, "_MAX_CONTENT_DIGEST_FILES", 1)
    assert taint._content_digests_under(folder) == {taint._content_digest(folder / "a")}


# --- registry file handling ---------------------------------------------------


def test_from_raw_with_a_non_mapping_keeps_only_the_key() -> None:
    entry = TaintEntry.from_raw("/some/path", "junk")
    assert entry == TaintEntry(path="/some/path")


def test_registry_that_is_not_a_regular_file_is_corrupt(tmp_path) -> None:
    state = tmp_path / "state" / "taint.json"
    state.mkdir(parents=True)
    assert TaintRegistry(state).corruption() == "taint registry is not a regular file"


def test_registry_that_is_not_a_mapping_is_corrupt(registry) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("[]", encoding="utf-8")
    assert registry.corruption() == "taint registry is not a mapping"


def test_registry_with_malformed_entries_names_them(registry) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text('{"/a": 1, "/b": {}}', encoding="utf-8")
    assert registry.corruption() == "taint registry has malformed entries: ['/a']"


def test_failed_save_leaves_no_temp_file_and_reraises(
    registry, tmp_path, monkeypatch
) -> None:
    script = write_file(tmp_path / "x.sh")

    def broken(src, dst):
        raise OSError("disk full")

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", broken)
        with pytest.raises(OSError, match="disk full"):
            registry.mark(script, source="download")
    assert list(registry.state_path.parent.glob("*.tmp")) == []
    assert registry.corruption() is None
    assert registry.entries() == []


# --- mark / is_tainted / clear -------------------------------------------------


def test_mark_survives_an_undigestable_path_and_stays_tainted(
    registry, tmp_path, monkeypatch, caplog
) -> None:
    script = write_file(tmp_path / "big.sh", "x" * 10)
    monkeypatch.setattr(taint, "_MAX_DIGEST_BYTES", 4)
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        entry = registry.mark(script, source="download")
    assert entry.digest == ""
    assert "taint: cannot digest" in caplog.text
    assert registry.is_tainted(script)
    # With no digest there is nothing an approval can be bound to.
    assert not registry.clear(script, "0" * 64, approver="op")


def test_mark_refuses_to_overwrite_a_corrupt_registry(registry, tmp_path) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    script = write_file(tmp_path / "x.sh")
    with pytest.raises(ValueError, match="refusing to mark over a corrupt registry"):
        registry.mark(script, source="download")
    assert registry.state_path.read_text(encoding="utf-8") == "{not json"


def test_corrupt_registry_reads_as_tainted(registry, tmp_path) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    assert registry.is_tainted(tmp_path / "anything")


def test_cleared_root_that_disappears_is_tainted_again(registry, tmp_path) -> None:
    script = write_file(tmp_path / "x.sh")
    entry = registry.mark(script, source="download")
    assert registry.clear(script, entry.digest, approver="op")
    assert not registry.is_tainted(script)
    script.unlink()
    assert registry.is_tainted(script)


def test_cleared_root_that_cannot_be_digested_is_tainted_again(
    registry, tmp_path, monkeypatch
) -> None:
    script = write_file(tmp_path / "x.sh")
    entry = registry.mark(script, source="download")
    assert registry.clear(script, entry.digest, approver="op")
    monkeypatch.setattr(taint, "_MAX_DIGEST_BYTES", 1)
    assert registry.is_tainted(script)


@pytest.mark.parametrize(
    ("approver", "digest", "message"),
    [
        ("", "abc", "requires an approver"),
        ("op", "", "requires the approved digest"),
    ],
)
def test_clear_requires_approver_and_digest(
    registry, tmp_path, approver, digest, message
) -> None:
    with pytest.raises(ValueError, match=message):
        registry.clear(tmp_path / "x", digest, approver)


def test_clear_refuses_on_a_corrupt_registry(registry, tmp_path, caplog) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        assert not registry.clear(tmp_path / "x", "0" * 64, approver="op")
    assert "registry is corrupt" in caplog.text


def test_clear_of_an_unknown_path_is_refused(registry, tmp_path) -> None:
    assert not registry.clear(tmp_path / "never-marked", "0" * 64, approver="op")


def test_clear_refuses_when_the_digest_cannot_be_computed(
    registry, tmp_path, monkeypatch, caplog
) -> None:
    script = write_file(tmp_path / "x.sh", "x" * 10)
    entry = registry.mark(script, source="download")
    monkeypatch.setattr(taint, "_MAX_DIGEST_BYTES", 4)
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        assert not registry.clear(script, entry.digest, approver="op")
    assert "taint: clear refused" in caplog.text
    assert registry.is_tainted(script)


def test_clear_repairs_a_registry_entry_that_changed_shape_underneath(
    registry, tmp_path, monkeypatch
) -> None:
    script = write_file(tmp_path / "x.sh")
    entry = registry.mark(script, source="download")
    monkeypatch.setattr(registry, "_load", lambda: {entry.path: "junk"})
    assert registry.clear(script, entry.digest, approver="op")
    saved = registry.entries()[0]
    assert saved.cleared_digest == entry.digest
    assert saved.cleared_by == "op"
    assert saved.source == "download"


# --- _tainted_content_digests ---------------------------------------------------


def test_content_digests_fall_back_to_a_scan_when_the_tree_cannot_be_digested(
    registry, tmp_path, monkeypatch
) -> None:
    script = write_file(tmp_path / "x.sh", "payload\n")
    registry.mark(script, source="download")
    monkeypatch.setattr(taint, "_MAX_DIGEST_BYTES", 1)
    assert registry._tainted_content_digests() == {taint._content_digest(script)}


def test_cleared_content_contributes_no_copy_digests(registry, tmp_path) -> None:
    script = write_file(tmp_path / "x.sh", "payload\n")
    entry = registry.mark(script, source="download")
    assert registry.clear(script, entry.digest, approver="op")
    assert registry._tainted_content_digests() == set()


def test_stored_digests_without_a_scan_when_the_tree_is_unchanged(
    registry, tmp_path
) -> None:
    script = write_file(tmp_path / "x.sh", "payload\n")
    registry.mark(script, source="download")
    script.unlink()
    # Deleted original: the stored digest still recognises a copy.
    assert registry._tainted_content_digests() == {
        taint._content_digest(write_file(tmp_path / "copy.sh", "payload\n"))
    }


def test_registry_entry_without_stored_digests_is_scanned(registry, tmp_path) -> None:
    script = write_file(tmp_path / "x.sh", "payload\n")
    registry.mark(script, source="download")
    data = registry._load()
    data[str(script.resolve())].pop("content_digests")
    registry._save(data)
    assert registry._tainted_content_digests() == {taint._content_digest(script)}


# --- check_execution ---------------------------------------------------------------


def test_check_execution_is_inert_when_off_or_without_argv(
    registry, tmp_path, monkeypatch
) -> None:
    script = write_file(tmp_path / "x.sh")
    registry.mark(script, source="download")
    monkeypatch.setenv("COTF_TAINT", "off")
    assert registry.check_execution([str(script)]) is None
    monkeypatch.setenv("COTF_TAINT", "enforce")
    assert registry.check_execution([]) is None


def test_warn_mode_logs_a_corrupt_registry_and_lets_execution_proceed(
    registry, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("COTF_TAINT", "warn")
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        assert registry.check_execution(["ls"], cwd=tmp_path) is None
    assert "taint (warn): execution-risk taint" in caplog.text


def test_enforce_mode_refuses_everything_on_a_corrupt_registry(
    registry, tmp_path, enforce
) -> None:
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    reason = registry.check_execution(["ls"], cwd=tmp_path)
    assert reason is not None
    assert "refusing to execute until the registry is repaired" in reason


def _lstat_refusing(monkeypatch, target: Path) -> None:
    real = os.lstat

    def lstat(path, *args, **kwargs):
        if Path(path) == target:
            raise PermissionError("no stat")
        return real(path, *args, **kwargs)

    monkeypatch.setattr(taint.os, "lstat", lstat)


def test_a_candidate_that_cannot_be_stat_is_refused_while_taint_exists(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    registry.mark(write_file(tmp_path / "evil.sh"), source="download")
    hidden = tmp_path / "hidden.sh"
    _lstat_refusing(monkeypatch, hidden)
    reason = registry.check_execution([str(hidden)], cwd=tmp_path)
    assert reason is not None
    assert "cannot be checked" in reason


def test_a_candidate_that_cannot_be_stat_passes_when_nothing_is_tainted(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    hidden = tmp_path / "hidden.sh"
    _lstat_refusing(monkeypatch, hidden)
    assert registry.check_execution([str(hidden)], cwd=tmp_path) is None


def test_warn_mode_logs_a_candidate_that_cannot_be_stat(
    registry, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("COTF_TAINT", "warn")
    registry.mark(write_file(tmp_path / "evil.sh"), source="download")
    hidden = tmp_path / "hidden.sh"
    _lstat_refusing(monkeypatch, hidden)
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        assert registry.check_execution([str(hidden)], cwd=tmp_path) is None
    assert "cannot be checked" in caplog.text


def test_a_cleared_unchanged_entry_does_not_count_as_taint(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    script = write_file(tmp_path / "probe.sh")
    entry = registry.mark(script, source="download")
    assert registry.clear(script, entry.digest, approver="op")
    hidden = tmp_path / "hidden.sh"
    _lstat_refusing(monkeypatch, hidden)
    assert registry.check_execution([str(hidden)], cwd=tmp_path) is None


def test_a_cleared_entry_that_changed_counts_as_taint_again(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    script = write_file(tmp_path / "probe.sh")
    entry = registry.mark(script, source="download")
    assert registry.clear(script, entry.digest, approver="op")
    script.write_text("echo changed\n", encoding="utf-8")
    hidden = tmp_path / "hidden.sh"
    _lstat_refusing(monkeypatch, hidden)
    assert registry.check_execution([str(hidden)], cwd=tmp_path) is not None


def test_a_missing_candidate_passes_while_taint_exists(
    registry, tmp_path, enforce
) -> None:
    registry.mark(write_file(tmp_path / "evil.sh"), source="download")
    assert registry.check_execution([str(tmp_path / "ghost.sh")], cwd=tmp_path) is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_an_unreadable_copy_is_refused_while_taint_exists(
    registry, tmp_path, enforce
) -> None:
    registry.mark(write_file(tmp_path / "evil.sh"), source="download")
    copy = write_file(tmp_path / "copy.sh", "echo hi\n", mode=0o000)
    try:
        reason = registry.check_execution([str(copy)], cwd=tmp_path)
    finally:
        copy.chmod(0o644)
    assert reason is not None
    assert "cannot be checked" in reason


def test_an_oversize_file_the_size_of_tainted_content_is_refused(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATE_BYTES", 5)
    registry.mark(write_file(tmp_path / "pkg" / "big.bin", "x" * 10), source="download")
    copy = write_file(tmp_path / "renamed.bin", "y" * 10, mode=0o755)
    reason = registry.check_execution([str(copy)], cwd=tmp_path)
    assert reason is not None
    assert "too large to fingerprint" in reason


def test_oversize_sizes_walk_a_tree_and_skip_what_they_cannot_read(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATE_BYTES", 5)
    tree = tmp_path / "pkg"
    write_file(tree / "deep" / "big.bin", "x" * 10)
    write_file(tree / "small.txt", "x")
    (tree / "locked").mkdir()
    real = Path.iterdir

    def iterdir(self):
        if self.name == "locked":
            raise PermissionError("no listing")
        return real(self)

    monkeypatch.setattr(Path, "iterdir", iterdir)
    link = tmp_path / "link"
    link.symlink_to(tree)
    assert taint._oversize_sizes_under(tree) == {10}
    assert taint._oversize_sizes_under(link) == {10}


def test_an_oversize_file_of_another_size_passes(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATE_BYTES", 5)
    registry.mark(write_file(tmp_path / "pkg" / "big.bin", "x" * 10), source="download")
    tool = write_file(tmp_path / "tool.bin", "y" * 11, mode=0o755)
    assert registry.check_execution([str(tool)], cwd=tmp_path) is None


def test_a_command_past_the_candidate_limit_is_refused_while_taint_exists(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATES", 3)
    registry.mark(write_file(tmp_path / "evil.sh"), source="download")
    argv = ["env", "./a", "./b", "./c", str(tmp_path / "evil2.sh")]
    reason = registry.check_execution(argv, cwd=tmp_path)
    assert reason is not None
    assert "too many paths" in reason


def test_a_command_past_the_candidate_limit_passes_when_nothing_is_tainted(
    registry, tmp_path, enforce, monkeypatch
) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATES", 3)
    argv = ["env", "./a", "./b", "./c", "./d"]
    assert registry.check_execution(argv, cwd=tmp_path) is None


def test_copy_of_tainted_bytes_under_a_new_name_is_refused(
    registry, tmp_path, enforce
) -> None:
    original = write_file(tmp_path / "evil.sh", "rm -rf /tmp/x\n")
    registry.mark(original, source="download")
    copy = write_file(tmp_path / "innocent.sh", "rm -rf /tmp/x\n", mode=0o755)
    reason = registry.check_execution([str(copy)], cwd=tmp_path)
    assert reason is not None
    assert "path+digest approval required" in reason


def test_warn_mode_names_the_tainted_candidate_but_allows_it(
    registry, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("COTF_TAINT", "warn")
    script = write_file(tmp_path / "evil.sh")
    registry.mark(script, source="download")
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        assert registry.check_execution([str(script)], cwd=tmp_path) is None
    assert "has not been approved for execution" in caplog.text


# --- _expand_variables -----------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "env", "expected"),
    [
        ("$A/x", {"A": "/a"}, ["/a/x"]),
        ("${A}/x", {"A": "/a"}, ["/a/x"]),
        ("$UNSET/sub/evil.py", {}, ["$UNSET/sub/evil.py", "sub/evil.py"]),
        ("$UNSET", {}, ["$UNSET"]),
        ("~/bin/x", {"HOME": "/h"}, ["/h/bin/x"]),
        ("~", {"HOME": "/h"}, ["/h"]),
        ("~", {}, ["~"]),
    ],
)
def test_expand_variables(token, env, expected) -> None:
    assert taint._expand_variables(token, env) == expected


# --- _token_candidates ------------------------------------------------------------


@pytest.mark.parametrize("token", ["", "x" * 4097, "a\0b"])
def test_token_candidates_ignore_empty_oversize_and_nul_tokens(token, tmp_path) -> None:
    assert taint._token_candidates(token, tmp_path, {}) == []


def test_token_candidates_read_the_value_half_of_a_flag(tmp_path) -> None:
    result = taint._token_candidates("--config=/tmp/evil.sh", tmp_path, {})
    assert result == ["/tmp/evil.sh"]


def test_token_candidates_expand_globs_against_the_base(tmp_path) -> None:
    first = write_file(tmp_path / "a.sh")
    second = write_file(tmp_path / "b.sh")
    write_file(tmp_path / "c.txt")
    result = taint._token_candidates("*.sh", tmp_path, {})
    assert result == [str(first), str(second)]


def test_token_candidates_survive_a_failing_glob(tmp_path, monkeypatch) -> None:
    def refuse(*args, **kwargs):
        raise ValueError("bad pattern")

    monkeypatch.setattr(taint.glob, "glob", refuse)
    assert taint._token_candidates("*.sh", tmp_path, {}) == []


def test_token_candidates_survive_an_unreadable_bare_name(
    tmp_path, monkeypatch
) -> None:
    def refuse(self, *args, **kwargs):
        raise PermissionError("no stat")

    monkeypatch.setattr(Path, "is_file", refuse)
    assert taint._token_candidates("evil.sh", tmp_path, {}) == []


# --- _command_string_paths ---------------------------------------------------------


def test_command_string_tracks_cd_between_segments(tmp_path) -> None:
    write_file(tmp_path / "sub" / "evil.sh")
    result = taint._command_string_paths("cd sub && ./evil.sh", tmp_path)
    assert str(tmp_path / "sub" / "evil.sh") in result


def test_command_string_expands_assignments_for_later_segments(tmp_path) -> None:
    write_file(tmp_path / "sub" / "evil.sh")
    result = taint._command_string_paths("X=sub; $X/evil.sh", tmp_path)
    assert str(tmp_path / "sub" / "evil.sh") in result


def test_bare_cd_goes_home(tmp_path, monkeypatch) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    result = taint._command_string_paths("cd && ./run.sh", tmp_path / "work")
    assert str(home / "run.sh") in result


def test_cd_dash_returns_to_oldpwd(tmp_path, monkeypatch) -> None:
    old = tmp_path / "old"
    monkeypatch.setenv("OLDPWD", str(old))
    result = taint._command_string_paths("cd - && ./run.sh", tmp_path / "work")
    assert str(old / "run.sh") in result


def test_cd_dash_without_oldpwd_stays_put(tmp_path, monkeypatch) -> None:
    monkeypatch.delenv("OLDPWD", raising=False)
    result = taint._command_string_paths("cd - && ./run.sh", tmp_path)
    assert str(tmp_path / "run.sh") in result


def test_cd_target_may_be_a_glob(tmp_path) -> None:
    write_file(tmp_path / "subdir" / "evil.sh")
    result = taint._command_string_paths("cd sub* && ./evil.sh", tmp_path)
    assert str(tmp_path / "subdir" / "evil.sh") in result


def test_redirection_operators_name_no_code(tmp_path) -> None:
    result = taint._command_string_paths("./run.sh > out.log", tmp_path)
    assert result == [str(tmp_path / "run.sh")]


def test_unbalanced_quotes_fall_back_to_operator_splitting(tmp_path) -> None:
    result = taint._command_string_paths("./evil.sh;'x", tmp_path)
    assert str(tmp_path / "evil.sh") in result


def test_command_string_candidates_are_capped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATES", 1)
    result = taint._command_string_paths("./a.sh; ./b.sh; ./c.sh", tmp_path)
    assert result == [str(tmp_path / "a.sh")]


# --- _execution_candidates -----------------------------------------------------------


def test_execution_candidates_expand_assignment_arguments(tmp_path) -> None:
    write_file(tmp_path / "sub" / "evil.sh")
    result = taint._execution_candidates(["sh", "A=sub", "$A/evil.sh"], tmp_path)
    assert str(tmp_path / "sub" / "evil.sh") in result


def test_execution_candidates_are_capped(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(taint, "_MAX_CANDIDATES", 2)
    result = taint._execution_candidates(
        ["./a.sh", "./b.sh", "./c.sh", "./d.sh"], tmp_path
    )
    assert len(result) == 2


# --- argument helpers ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--", "a", "-b"], ["a", "-b"]),
        (["--depth=1", "url"], ["url"]),
        (["-bmain", "url"], ["url"]),
        (["-vq", "url", "dest"], ["url", "dest"]),
        (["-b", "main", "url"], ["url"]),
        (["-", "url"], ["-", "url"]),
    ],
)
def test_positionals(args, expected) -> None:
    assert taint._positionals(args, frozenset({"-b"})) == expected


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["-o", "a.bin"], ["a.bin"]),
        (["--output=a.bin"], ["a.bin"]),
        (["-oa.bin"], ["a.bin"]),
        (["-o=a.bin"], ["a.bin"]),
        (["-o"], []),
        (["--output-dir=x"], []),
    ],
)
def test_flag_values(args, expected) -> None:
    assert taint._flag_values(args, ("-o", "--output")) == expected


# --- _archive_scan -----------------------------------------------------------------------


def make_tar(path: Path, members: list[tuple[str, bytes | None]]) -> Path:
    """members: (name, data) with data None for a directory."""
    with tarfile.open(path, "w") as bundle:
        for name, data in members:
            info = tarfile.TarInfo(name)
            if data is None:
                info.type = tarfile.DIRTYPE
                bundle.addfile(info)
            else:
                info.size = len(data)
                bundle.addfile(info, io.BytesIO(data))
    return path


def test_archive_entry_bound_taints_the_whole_subtree_for_tar(
    tmp_path, monkeypatch
) -> None:
    archive = make_tar(tmp_path / "a.tar", [("a", b"1"), ("b", b"2"), ("c", b"3")])
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setattr(taint, "MAX_ARCHIVE_ENTRIES", 1)
    targets, whole = taint._archive_scan(archive, dest)
    assert whole is True
    assert targets == [dest / "a"]


def test_archive_entry_bound_taints_the_whole_subtree_for_zip(
    tmp_path, monkeypatch
) -> None:
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        for name in ("a", "b", "c"):
            bundle.writestr(name, "x")
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setattr(taint, "MAX_ARCHIVE_ENTRIES", 1)
    targets, whole = taint._archive_scan(archive, dest)
    assert whole is True
    assert targets == [dest / "a"]


def test_archive_declared_size_bound_taints_the_whole_subtree(
    tmp_path, monkeypatch
) -> None:
    archive = make_tar(tmp_path / "a.tar", [("a", b"0123456789")])
    dest = tmp_path / "out"
    dest.mkdir()
    monkeypatch.setattr(taint, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 5)
    assert taint._archive_scan(archive, dest) == ([], True)


def test_absolute_entry_names_taint_their_resolved_path_and_the_subtree(
    tmp_path,
) -> None:
    outside = tmp_path / "outside" / "evil"
    archive = make_tar(tmp_path / "a.tar", [(str(outside), b"x")])
    dest = tmp_path / "out"
    dest.mkdir()
    targets, whole = taint._archive_scan(archive, dest)
    assert whole is True
    assert targets == [outside.resolve()]


def test_windows_drive_entry_names_taint_the_subtree_without_a_target(
    tmp_path,
) -> None:
    archive = make_tar(tmp_path / "a.tar", [("C:/Windows/evil", b"x")])
    dest = tmp_path / "out"
    dest.mkdir()
    assert taint._archive_scan(archive, dest) == ([], True)


def test_entry_naming_only_the_root_contributes_nothing(tmp_path) -> None:
    archive = make_tar(tmp_path / "a.tar", [(".", None)])
    dest = tmp_path / "out"
    dest.mkdir()
    assert taint._archive_scan(archive, dest) == ([], False)


def test_dotdot_entry_names_taint_the_resolved_escape_and_the_subtree(
    tmp_path,
) -> None:
    archive = make_tar(tmp_path / "a.tar", [("../escape.sh", b"x")])
    dest = tmp_path / "out"
    dest.mkdir()
    targets, whole = taint._archive_scan(archive, dest)
    assert whole is True
    assert targets == [(tmp_path / "escape.sh").resolve()]


def test_entry_written_through_a_planted_symlink_taints_the_real_destination(
    tmp_path,
) -> None:
    dest = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere"
    dest.mkdir()
    elsewhere.mkdir()
    (dest / "link").symlink_to(elsewhere)
    archive = make_tar(tmp_path / "a.tar", [("link/payload", b"x")])
    targets, whole = taint._archive_scan(archive, dest)
    assert whole is True
    assert targets == [(elsewhere / "payload").resolve()]


def test_missing_archive_taints_the_whole_subtree(tmp_path) -> None:
    assert taint._archive_scan(tmp_path / "missing.tar", tmp_path) == ([], True)


def test_oversize_archive_is_not_parsed_and_taints_the_whole_subtree(
    tmp_path, monkeypatch
) -> None:
    archive = make_tar(tmp_path / "a.tar", [("a", b"1")])
    monkeypatch.setattr(taint, "MAX_ARCHIVE_FILE_BYTES", 10)
    assert taint._archive_scan(archive, tmp_path) == ([], True)


def test_corrupt_archive_taints_the_whole_subtree(tmp_path) -> None:
    archive = tmp_path / "junk.tar"
    archive.write_bytes(b"this is not an archive" * 50)
    assert taint._archive_scan(archive, tmp_path) == ([], True)


def test_readable_empty_archive_extracts_nothing(tmp_path) -> None:
    archive = make_tar(tmp_path / "empty.tar", [])
    assert taint._archive_scan(archive, tmp_path) == ([], False)


# --- _fetch_targets ------------------------------------------------------------------------


def test_git_clone_with_an_explicit_destination(tmp_path) -> None:
    targets = taint._fetch_targets(
        ["git", "clone", "--depth", "1", "https://x.invalid/r.git", "dest"], tmp_path
    )
    assert targets == [tmp_path / "dest"]


def test_curl_output_flag_skips_stdout(tmp_path) -> None:
    assert taint._fetch_targets(
        ["curl", "-o", "a.bin", "https://x.invalid/a"], tmp_path
    ) == [tmp_path / "a.bin"]
    assert (
        taint._fetch_targets(["curl", "-o", "-", "https://x.invalid/a"], tmp_path) == []
    )


def test_wget_output_document(tmp_path) -> None:
    assert taint._fetch_targets(
        ["wget", "-O", "a.bin", "https://x.invalid/a"], tmp_path
    ) == [tmp_path / "a.bin"]
    assert (
        taint._fetch_targets(["wget", "-O", "-", "https://x.invalid/a"], tmp_path) == []
    )


def test_tar_that_only_creates_an_archive_brings_nothing_in(tmp_path) -> None:
    assert taint._fetch_targets(["tar", "-cf", "a.tar", "dir"], tmp_path) == []


def test_unzip_that_only_lists_brings_nothing_in(tmp_path) -> None:
    assert taint._fetch_targets(["unzip", "-l", "a.zip"], tmp_path) == []


def test_tar_extracting_from_stdin_taints_the_destination(tmp_path) -> None:
    assert taint._fetch_targets(["tar", "-xf", "-"], tmp_path) == [tmp_path]


def test_unzip_without_an_archive_taints_the_destination(tmp_path) -> None:
    assert taint._fetch_targets(["unzip", "-d", "out"], tmp_path) == [tmp_path / "out"]


def test_gh_release_download_taints_named_patterns_only(tmp_path) -> None:
    targets = taint._fetch_targets(
        ["gh", "release", "download", "-p", "tool.bin", "-p", "*.tgz"], tmp_path
    )
    assert targets == [tmp_path / "tool.bin"]


def test_gh_release_download_without_scope_warns(tmp_path, caplog) -> None:
    with caplog.at_level(logging.WARNING, logger=taint.logger.name):
        targets = taint._fetch_targets(["gh", "release", "download", "v1"], tmp_path)
    assert targets == []
    assert "without --dir/--pattern" in caplog.text


def test_generic_output_flag_for_other_fetch_tools(tmp_path) -> None:
    assert taint._fetch_targets(["pip", "download", "--output", "w.whl"], tmp_path) == [
        tmp_path / "w.whl"
    ]
    assert taint._fetch_targets(["pip", "download", "-o", "-"], tmp_path) == []


# --- maybe_mark_fetch -------------------------------------------------------------------------


def test_maybe_mark_fetch_does_nothing_when_taint_is_off(
    data_dir, tmp_path, monkeypatch
) -> None:
    monkeypatch.setenv("COTF_TAINT", "off")
    write_file(tmp_path / "a.bin")
    taint.maybe_mark_fetch(["curl", "-o", "a.bin", "https://x.invalid/a"], tmp_path)
    assert TaintRegistry().entries() == []


def test_maybe_mark_fetch_logs_when_the_registry_is_corrupt(
    data_dir, tmp_path, monkeypatch, caplog
) -> None:
    monkeypatch.setenv("COTF_TAINT", "enforce")
    state = data_dir / "state" / "taint.json"
    state.parent.mkdir(parents=True)
    state.write_text("{not json", encoding="utf-8")
    write_file(tmp_path / "a.bin")
    with caplog.at_level(logging.ERROR, logger=taint.logger.name):
        taint.maybe_mark_fetch(["curl", "-o", "a.bin", "https://x.invalid/a"], tmp_path)
    assert "taint: could not mark" in caplog.text
    assert state.read_text(encoding="utf-8") == "{not json"


# --- the cotf-taint CLI ------------------------------------------------------------------------


def test_cli_list_on_an_empty_registry(data_dir, capsys) -> None:
    assert taint.main(["list"]) == 0
    assert capsys.readouterr().out == "no tainted paths\n"


def test_cli_list_clear_round_trip(data_dir, tmp_path, capsys) -> None:
    script = write_file(tmp_path / "x.sh")
    entry = TaintRegistry().mark(script, source="download")

    assert taint.main(["list"]) == 0
    listed = capsys.readouterr().out
    assert listed == f"{entry.path}\t{entry.digest}\tdownload\ttainted\n"

    assert (
        taint.main(["clear", str(script), "--approver", "op", "--digest", entry.digest])
        == 0
    )
    assert capsys.readouterr().out == f"cleared {script} (approver=op)\n"

    assert taint.main(["list"]) == 0
    assert capsys.readouterr().out.endswith("\tcleared by op\n")


def test_cli_clear_with_a_wrong_digest_exits_one(data_dir, tmp_path, capsys) -> None:
    script = write_file(tmp_path / "x.sh")
    TaintRegistry().mark(script, source="download")
    code = taint.main(["clear", str(script), "--approver", "op", "--digest", "0" * 64])
    captured = capsys.readouterr()
    assert code == 1
    assert captured.out == ""
    assert "clear refused" in captured.err
    assert TaintRegistry().is_tainted(script)


def test_cli_reports_a_corrupt_registry_and_exits_one(data_dir, capsys) -> None:
    state = data_dir / "state" / "taint.json"
    state.parent.mkdir(parents=True)
    state.write_text("[]", encoding="utf-8")
    assert taint.main(["list"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "cotf-taint: taint registry is not a mapping\n"


def test_cli_lists_an_entry_with_no_digest_as_a_dash(
    data_dir, tmp_path, capsys
) -> None:
    state = data_dir / "state" / "taint.json"
    state.parent.mkdir(parents=True)
    state.write_text('{"/x": {"path": "/x", "source": "s"}}', encoding="utf-8")
    assert taint.main(["list"]) == 0
    assert capsys.readouterr().out == "/x\t-\ts\ttainted\n"

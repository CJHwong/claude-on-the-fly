"""Gap coverage for cron: producer sanitising, admission gates, jail checks, files.

Each test pins a decision the daemon makes about untrusted producer data or about
what a configured shell command may reach.
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from claude_on_the_fly import agent
from claude_on_the_fly import cron as cron_mod
from claude_on_the_fly.cron import migrate_legacy_config, request_run_now

from .test_cron import STAMP, FakeQueue, _producer_entry, cfg, daemon

LOG = "claude_on_the_fly.cron"


# --- sensitive item keys ---


@pytest.mark.parametrize("key", ["", "---", "***", "  "])
def test_a_key_with_no_words_is_not_sensitive(key):
    assert cron_mod._is_sensitive_item_key(key) is False


@pytest.mark.parametrize("key", ["x_auth", "oauth_auth", "proxyAuth", "AUTH"])
def test_a_key_ending_in_auth_is_sensitive(key):
    assert cron_mod._is_sensitive_item_key(key) is True


@pytest.mark.parametrize("key", ["auth_status", "author", "authority"])
def test_auth_inside_a_key_is_not_enough(key):
    assert cron_mod._is_sensitive_item_key(key) is False


# --- sanitising a producer item ---


def test_a_float_that_is_not_finite_is_replaced():
    cleaned = cron_mod.sanitize_producer_item(
        {"a": float("nan"), "b": float("inf"), "c": float("-inf"), "d": 1.5}
    )
    assert cleaned == {
        "a": "[non-finite number]",
        "b": "[non-finite number]",
        "c": "[non-finite number]",
        "d": 1.5,
    }


def test_a_dict_nested_past_the_depth_cap_is_cut():
    item: dict = {"leaf": "x"}
    for _ in range(cron_mod._ITEM_MAX_DEPTH + 2):
        item = {"n": item}
    cleaned = cron_mod.sanitize_producer_item(item)
    node = cleaned
    for _ in range(cron_mod._ITEM_MAX_DEPTH):
        node = node["n"]
    assert node == "[nested too deep]"
    assert "leaf" not in repr(cleaned)


def test_a_list_nested_past_the_depth_cap_is_cut():
    nested: list = ["leaf"]
    for _ in range(cron_mod._ITEM_MAX_DEPTH + 2):
        nested = [nested]
    cleaned = cron_mod.sanitize_producer_item({"k": nested})
    node = cleaned["k"]
    for _ in range(cron_mod._ITEM_MAX_DEPTH - 1):
        node = node[0]
    assert node == "[nested too deep]"
    assert "leaf" not in repr(cleaned)


def test_keys_that_collide_after_sanitising_are_all_kept(caplog):
    item = {"a": "first", "a\x01": "second", "a\x02": "third"}
    with caplog.at_level(logging.WARNING, logger=LOG):
        cleaned = cron_mod.sanitize_producer_item(item)
    assert cleaned == {"a": "first", "a (2)": "second", "a (3)": "third"}
    assert "collides after sanitizing" in caplog.text


@pytest.mark.parametrize("raw", ["lots", "1e3", "", "99999999999999999999999"])
def test_a_bad_item_limit_falls_back_to_the_default(monkeypatch, caplog, raw):
    monkeypatch.setenv("CRON_PRODUCER_ITEM_MAX_CHARS", raw)
    with caplog.at_level(logging.WARNING, logger=LOG):
        limit = cron_mod._item_field_max_chars()
    assert limit == cron_mod.DEFAULT_ITEM_FIELD_MAX_CHARS
    assert ("is not an integer" in caplog.text) is (raw in ("lots", "1e3", ""))


def test_a_valid_item_limit_is_used(monkeypatch):
    monkeypatch.setenv("CRON_PRODUCER_ITEM_MAX_CHARS", "77")
    assert cron_mod._item_field_max_chars() == 77


def test_deeply_nested_json_is_refused_not_crashed():
    with pytest.raises(ValueError, match="nested too deeply"):
        cron_mod._loads_strict_json("[" * 200_000)


# --- the jail check on a configured command ---


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cron_mod, "DATA_DIR", tmp_path)
    return tmp_path


def test_an_unbalanced_quote_still_splits_into_tokens():
    assert cron_mod._shell_tokens("echo 'unterminated a") == [
        "echo",
        "'unterminated",
        "a",
    ]


def test_an_unbalanced_quote_does_not_hide_a_jail_path(data_dir):
    assert cron_mod._command_jail_path("cd 'workspaces/x && ./run.sh") is not None


@pytest.mark.parametrize("token", ["-", "--", "''", ""])
def test_a_bare_dash_names_no_path(data_dir, token):
    assert cron_mod._jail_hit(token, [data_dir]) is None


def test_the_chdir_equals_spelling_is_checked(data_dir):
    assert cron_mod._command_jail_path("tool --chdir=workspaces/x run") == (
        "workspaces/x"
    )
    assert cron_mod._command_jail_path("tool --chdir=/tmp/elsewhere run") is None


def test_the_search_stops_at_a_bounded_depth(data_dir):
    command = "bash -c 'cd workspaces/x; ./run.sh'"
    assert cron_mod._command_jail_path(command) is not None
    assert cron_mod._command_jail_path(command, 4) is None


def test_a_relative_env_path_is_resolved_against_the_data_dir(
    data_dir, monkeypatch, caplog
):
    monkeypatch.setenv("JOBS_QUEUE_KEY_FILE", "workspaces/ws/queue.key")
    monkeypatch.setenv("COTF_LIMITS_STATE_DIR", "state/limits")
    with caplog.at_level(logging.WARNING, logger=LOG):
        cron_mod.warn_jail_writable_env_paths()
    assert "JOBS_QUEUE_KEY_FILE=workspaces/ws/queue.key" in caplog.text
    assert "COTF_LIMITS_STATE_DIR" not in caplog.text


# --- config loading and the stamped read ---


def test_a_config_that_is_not_utf8_is_a_load_error(tmp_path):
    path = tmp_path / "cron.yaml"
    path.write_bytes(b"entries:\n  - name: \xff\xfe\n")
    with pytest.raises(ValueError, match="YAML parse error: UnicodeDecodeError"):
        cron_mod.load_config(path)


def test_a_config_that_changes_on_every_read_is_not_stamped(tmp_path, monkeypatch):
    config = cfg(tmp_path)
    cron = daemon(tmp_path, config)
    ticks = iter(range(1, 100))

    class Shifting:
        def stat(self):
            return SimpleNamespace(
                st_dev=1, st_ino=2, st_mtime_ns=next(ticks), st_size=1
            )

        def read_text(self, encoding="utf-8"):
            return "x"

        def __str__(self):
            return "cron.yaml"

    monkeypatch.setattr(cron, "_config_path", Shifting())
    with pytest.raises(ValueError, match=r"changed repeatedly.*keeping prior entries"):
        cron._read_config_stamped()


# --- migrating a legacy config ---


def _legacy(tmp_path: Path) -> Path:
    legacy = tmp_path / "jobs.yaml"
    legacy.write_text(
        "jobs:\n  - name: a\n    cron: '* * * * *'\n    prompt: hi\n", encoding="utf-8"
    )
    return legacy


def test_a_target_created_during_the_migration_is_not_overwritten(
    tmp_path, monkeypatch
):
    legacy = _legacy(tmp_path)
    target = tmp_path / "cron.yaml"
    real_open = os.open

    def raced(path, flags, mode=0o777, **kwargs):
        if Path(path) == target:
            target.write_text("entries: []\n")  # someone else won the race
            return real_open(path, flags, mode, **kwargs)
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(cron_mod.os, "open", raced)
    assert migrate_legacy_config(legacy=legacy, target=target) is None
    assert target.read_text() == "entries: []\n"
    assert legacy.exists()


def test_an_unwritable_target_leaves_the_legacy_file_in_place(
    tmp_path, monkeypatch, caplog
):
    legacy = _legacy(tmp_path)
    target = tmp_path / "cron.yaml"
    real_open = os.open

    def denied(path, flags, mode=0o777, **kwargs):
        if Path(path) == target:
            raise PermissionError("read-only")
        return real_open(path, flags, mode, **kwargs)

    monkeypatch.setattr(cron_mod.os, "open", denied)
    with caplog.at_level(logging.WARNING, logger=LOG):
        assert migrate_legacy_config(legacy=legacy, target=target) is None
    assert "cannot migrate" in caplog.text
    assert legacy.exists()
    assert not target.exists()


def test_an_earlier_kept_original_is_never_overwritten(tmp_path):
    legacy = _legacy(tmp_path)
    target = tmp_path / "cron.yaml"
    first = tmp_path / f"jobs.yaml{cron_mod.LEGACY_SUFFIX}"
    second = tmp_path / f"jobs.yaml{cron_mod.LEGACY_SUFFIX}.2"
    first.write_text("first original")
    second.write_text("second original")
    summary = migrate_legacy_config(legacy=legacy, target=target)
    assert summary is not None
    assert f"original kept as jobs.yaml{cron_mod.LEGACY_SUFFIX}.3" in summary
    assert first.read_text() == "first original"
    assert second.read_text() == "second original"
    assert (
        (tmp_path / f"jobs.yaml{cron_mod.LEGACY_SUFFIX}.3")
        .read_text()
        .startswith("jobs:")
    )
    assert not legacy.exists()


# --- the run-now trigger file ---


def test_a_trigger_lock_that_cannot_be_secured_is_not_held(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    closed: list[int] = []
    opened: list[int] = []
    real_open, real_close = os.open, os.close

    def spy_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        opened.append(fd)
        return fd

    def spy_close(fd):
        closed.append(fd)
        real_close(fd)

    def deny(_fd, _mode):
        raise PermissionError("no chmod")

    monkeypatch.setattr(cron_mod.os, "open", spy_open)
    monkeypatch.setattr(cron_mod.os, "close", spy_close)
    monkeypatch.setattr(cron_mod.os, "fchmod", deny)
    with pytest.raises(PermissionError):
        request_run_now("digest")
    assert opened[-1] in closed
    assert not (tmp_path / "state" / "cron.trigger").exists()


def test_a_failed_trigger_write_leaves_no_staging_file(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)

    def broken(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(Path, "replace", broken)
    with pytest.raises(OSError, match="disk full"):
        request_run_now("digest")
    state = tmp_path / "state"
    assert [p.name for p in state.glob(".cron-trigger-*")] == []
    assert not (state / "cron.trigger").exists()


# --- draining a command's output ---


async def test_draining_no_stream_keeps_nothing():
    assert await cron_mod._drain_capped(None, 10) == (b"", 0)


async def test_a_log_that_cannot_be_written_is_reported_not_raised(
    tmp_path, monkeypatch, caplog
):
    monkeypatch.setattr(cron_mod, "LOG_DIR", tmp_path / "logs")

    def refuse(_path):
        raise OSError("log volume is full")

    monkeypatch.setattr(cron_mod.logs, "open_private_append", refuse)
    stream = asyncio.StreamReader()
    stream.feed_data(b"some output")
    stream.feed_eof()
    with caplog.at_level(logging.WARNING, logger=LOG):
        kept, total = await cron_mod._drain_to_log(stream, "nightly", 1024)
    assert (kept, total) == (11, 11)
    assert "cron nightly: could not write its log: log volume is full" in caplog.text


# --- admitting producer items ---


class TestAdmitGates:
    def test_items_over_the_cap_are_dropped_and_said_so(
        self, tmp_path, monkeypatch, caplog
    ):
        monkeypatch.setattr(cron_mod, "MAX_PRODUCER_ITEMS", 3)
        queue = FakeQueue()
        cron = daemon(tmp_path, cfg(tmp_path), queue)
        items = [{"key": f"ACE-{n}"} for n in range(1, 6)]
        with caplog.at_level(logging.ERROR, logger=LOG):
            cron._admit(_producer_entry(max_concurrent=10), items, STAMP)
        assert [job.key for job in queue.jobs] == [
            "jira/ACE-1",
            "jira/ACE-2",
            "jira/ACE-3",
        ]
        assert "2 producer items over the 3 cap dropped" in caplog.text

    def test_an_item_with_an_unusable_key_is_skipped_and_counted(
        self, tmp_path, caplog
    ):
        queue = FakeQueue()
        cron = daemon(tmp_path, cfg(tmp_path), queue)
        items = [
            {"key": "bad key"},
            {"key": "../escape"},
            {"key": ""},
            {"key": 7},
            {"title": "no key at all"},
            {"key": "ACE-9"},
        ]
        with caplog.at_level(logging.INFO, logger=LOG):
            cron._admit(_producer_entry(max_concurrent=10), items, STAMP)
        assert [job.key for job in queue.jobs] == ["jira/ACE-9"]
        unusable = [r for r in caplog.records if "unusable key" in r.getMessage()]
        assert len(unusable) == 3, "only the first three are named"
        assert "admit summary: 1 enqueued" in caplog.text

    def test_an_item_already_in_the_queue_is_not_enqueued_twice(self, tmp_path, caplog):
        queue = FakeQueue()
        cron = daemon(tmp_path, cfg(tmp_path), queue)
        entry = _producer_entry(max_concurrent=10)
        cron._admit(entry, [{"key": "ACE-1"}, {"key": "ACE-2"}], STAMP)
        assert len(queue.jobs) == 2
        with caplog.at_level(logging.DEBUG, logger=LOG):
            cron._admit(
                entry, [{"key": "ACE-1"}, {"key": "ACE-2"}, {"key": "ACE-3"}], STAMP
            )
        assert [job.key for job in queue.jobs] == [
            "jira/ACE-1",
            "jira/ACE-2",
            "jira/ACE-3",
        ]
        assert "ACE-1 already queued" in caplog.text

    def test_a_flood_of_queued_items_is_summarised_not_listed(self, tmp_path, caplog):
        queue = FakeQueue()
        cron = daemon(tmp_path, cfg(tmp_path), queue)
        entry = _producer_entry(max_concurrent=20)
        items = [{"key": f"ACE-{n}"} for n in range(1, 6)]
        cron._admit(entry, items, STAMP)
        with caplog.at_level(logging.DEBUG, logger=LOG):
            cron._admit(entry, items, STAMP)
        assert len(queue.jobs) == 5
        named = [r for r in caplog.records if "already queued" in r.getMessage()]
        summary = [r for r in caplog.records if "admit summary" in r.getMessage()]
        assert len(named) == 4, "three named lines plus the summary mention"
        assert len(summary) == 1
        assert "5 already queued" in summary[0].getMessage()

    def test_an_item_that_cannot_be_fingerprinted_is_skipped(
        self, tmp_path, monkeypatch, caplog
    ):
        def too_deep(_item):
            raise RecursionError("deep")

        monkeypatch.setattr(cron_mod, "fingerprint", too_deep)
        queue = FakeQueue()
        cron = daemon(tmp_path, cfg(tmp_path), queue)
        with caplog.at_level(logging.WARNING, logger=LOG):
            cron._admit(_producer_entry(), [{"key": "ACE-1"}], STAMP)
        assert queue.jobs == []
        assert "skipping ACE-1: item too deeply nested to fingerprint" in caplog.text

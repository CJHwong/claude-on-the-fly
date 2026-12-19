"""Gap tests for agent.py: attachment containment, turn slots, compaction paths."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from claude_on_the_fly import agent, limits, settings

# -- reserved attachment names ---------------------------------------------------


@pytest.mark.parametrize(
    "name",
    [".env.production", ".ENV_local", "settings.custom.json", "Settings.Team.JSON"],
)
def test_env_and_settings_variants_are_reserved(name: str) -> None:
    assert agent.is_reserved_attachment_name(name)


@pytest.mark.parametrize("name", ["notes.txt", "settings.yaml", "my.env.txt"])
def test_ordinary_names_are_not_reserved(name: str) -> None:
    assert not agent.is_reserved_attachment_name(name)


# -- containment of the parent chain ---------------------------------------------


def test_open_contained_dir_refuses_a_parent_outside_the_root(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    with pytest.raises(OSError, match="outside workspace"):
        agent._open_contained_dir_fd(root, tmp_path / "other")


def test_check_contained_parent_accepts_real_and_missing_components(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    (root / "inbox").mkdir(parents=True)
    # An existing directory chain and a not-yet-created tail are both fine.
    assert agent._check_contained_parent(root, root / "inbox") is None
    assert (
        agent._check_contained_parent(root, root / "inbox" / "new" / "deeper") is None
    )


def test_check_contained_parent_refuses_a_parent_outside_the_root(
    tmp_path: Path,
) -> None:
    with pytest.raises(OSError, match="is outside workspace"):
        agent._check_contained_parent(tmp_path / "ws", tmp_path / "elsewhere")


def test_check_contained_parent_refuses_a_planted_symlink(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (tmp_path / "elsewhere").mkdir()
    (root / "inbox").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(OSError, match="symlinked or non-directory"):
        agent._check_contained_parent(root, root / "inbox")


def test_check_contained_parent_refuses_a_plain_file_component(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    (root / "inbox").write_text("not a directory")
    with pytest.raises(OSError, match="symlinked or non-directory"):
        agent._check_contained_parent(root, root / "inbox")


def test_check_contained_parent_refuses_a_resolved_escape(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = tmp_path / "ws"
    (root / "inbox").mkdir(parents=True)
    real_resolve = Path.resolve

    def resolve(self: Path, strict: bool = False) -> Path:
        if self.name == "inbox":
            return Path("/somewhere/else")
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", resolve)
    with pytest.raises(OSError, match="escapes workspace"):
        agent._check_contained_parent(root, root / "inbox")


@pytest.mark.parametrize("segment", ["", ".", "..", "a/b", "a\\b", "a\0b"])
def test_ensure_contained_dir_refuses_unsafe_segments(
    tmp_path: Path, segment: str
) -> None:
    with pytest.raises(ValueError, match="unsafe directory segment"):
        agent.ensure_contained_dir(tmp_path / "ws", "outbox", segment)
    assert not (tmp_path / "ws" / "outbox").exists()


# -- inbox accounting --------------------------------------------------------------


def test_inbox_usage_is_zero_without_an_inbox(tmp_path: Path) -> None:
    assert agent.inbox_usage(tmp_path) == agent.InboxUsage(0, 0)


def test_inbox_usage_counts_an_unopenable_subdirectory_as_a_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inbox = tmp_path / agent.INBOX_DIRNAME
    (inbox / "locked").mkdir(parents=True)
    (inbox / "a.txt").write_bytes(b"12345")
    real_open = os.open

    def open_refusing_locked(path, flags, *args, **kwargs):
        if path == "locked" and kwargs.get("dir_fd") is not None:
            raise PermissionError("locked")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(agent.os, "open", open_refusing_locked)

    assert agent.inbox_usage(tmp_path) == agent.InboxUsage(2, 5)


def test_inbox_usage_skips_an_entry_that_vanishes_mid_scan(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / agent.INBOX_DIRNAME).mkdir()

    class Vanished:
        name = "gone"

        def stat(self, follow_symlinks: bool = True) -> os.stat_result:
            raise FileNotFoundError("gone")

    monkeypatch.setattr(
        agent.os, "scandir", lambda fd: contextlib.nullcontext([Vanished()])
    )

    assert agent.inbox_usage(tmp_path) == agent.InboxUsage(0, 0)


def open_fd_count() -> int:
    return len(os.listdir("/dev/fd"))


def test_inbox_usage_stops_early_and_closes_directories_it_never_scanned(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inbox = tmp_path / agent.INBOX_DIRNAME
    for name in ("d1", "d2"):
        (inbox / name).mkdir(parents=True)
    for index in range(5):
        (inbox / f"f{index}.txt").write_bytes(b"x")
    monkeypatch.setattr(agent, "MAX_INBOX_FILES", 2)
    real_scandir = os.scandir

    def directories_first(fd: int):
        with real_scandir(fd) as entries:
            ordered = sorted(entries, key=lambda e: not e.is_dir(follow_symlinks=False))
        return contextlib.nullcontext(ordered)

    monkeypatch.setattr(agent.os, "scandir", directories_first)
    before = open_fd_count()

    usage = agent.inbox_usage(tmp_path)

    assert usage.files == 3  # first count past the cap ends the walk
    assert open_fd_count() == before


def test_inbox_usage_stops_early_on_the_byte_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inbox = tmp_path / agent.INBOX_DIRNAME
    inbox.mkdir()
    for index in range(3):
        (inbox / f"f{index}.bin").write_bytes(b"x" * 10)
    monkeypatch.setattr(agent, "MAX_INBOX_BYTES", 15)

    usage = agent.inbox_usage(tmp_path)

    assert usage.bytes == 20
    assert usage.files == 2


def test_check_inbox_quota_returns_usage_and_refuses_on_bytes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inbox = tmp_path / agent.INBOX_DIRNAME
    inbox.mkdir()
    (inbox / "a.bin").write_bytes(b"x" * 10)
    monkeypatch.setattr(agent, "MAX_INBOX_BYTES", 100)

    assert agent.check_inbox_quota(tmp_path, incoming_bytes=90) == agent.InboxUsage(
        1, 10
    )
    with pytest.raises(agent.InboxQuotaExceeded, match=r"size cap reached \(10/100"):
        agent.check_inbox_quota(tmp_path, incoming_bytes=91)


def test_check_inbox_quota_refuses_on_file_count(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    inbox = tmp_path / agent.INBOX_DIRNAME
    inbox.mkdir()
    (inbox / "a.bin").write_bytes(b"x")
    monkeypatch.setattr(agent, "MAX_INBOX_FILES", 1)
    with pytest.raises(agent.InboxQuotaExceeded, match=r"file cap reached \(1/1"):
        agent.check_inbox_quota(tmp_path)


# -- placeholders --------------------------------------------------------------------


def test_release_placeholder_of_a_missing_inbox_is_false(tmp_path: Path) -> None:
    ghost = tmp_path / "ws" / agent.INBOX_DIRNAME / "x.bin"
    assert agent.release_inbox_placeholder(ghost) is False


def test_release_placeholder_reports_false_when_unlink_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    placeholder = agent.inbox_path(workspace, "x.bin")
    assert placeholder.exists()

    def refuse(*args, **kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(agent.os, "unlink", refuse)

    assert agent.release_inbox_placeholder(placeholder) is False
    monkeypatch.undo()
    assert placeholder.exists()


# -- installing attachments ----------------------------------------------------------


@pytest.mark.parametrize("name", ["a\0b.txt"])
def test_write_attachment_refuses_a_nul_in_the_destination(
    tmp_path: Path, name: str
) -> None:
    with pytest.raises(ValueError, match="unsafe attachment destination"):
        agent.write_attachment(tmp_path / name, b"x")


def test_write_attachment_into_a_fresh_inbox_checks_the_file_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    workspace = tmp_path / "ws"
    first = agent.inbox_path(workspace, "first.txt")
    agent.write_attachment(first, b"one", workspace)
    assert first.read_bytes() == b"one"

    monkeypatch.setattr(agent, "MAX_INBOX_FILES", 1)
    second = workspace / agent.INBOX_DIRNAME / "second.txt"
    with pytest.raises(agent.InboxQuotaExceeded, match="file cap reached"):
        agent.write_attachment(second, b"two", workspace)
    assert not second.exists()
    # Replacing the existing file adds no new file, so the cap allows it.
    agent.write_attachment(first, b"uno", workspace)
    assert first.read_bytes() == b"uno"


def test_install_temp_retries_when_the_random_name_is_taken(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    (tmp_path / ".cotf-attach-taken").write_text("squatter")
    names = iter(["taken", "fresh"])
    monkeypatch.setattr(agent.secrets, "token_hex", lambda n: next(names))
    dir_fd = os.open(tmp_path, os.O_RDONLY)
    try:
        fd, name = agent._open_install_temp(dir_fd)
        os.close(fd)
    finally:
        os.close(dir_fd)

    assert name == ".cotf-attach-fresh"
    assert (tmp_path / ".cotf-attach-taken").read_text() == "squatter"


def growing_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A download that passed the size check, then grows while it is read."""
    source = tmp_path / "download.bin"
    source.write_bytes(b"1234")
    real_read = os.read

    def over_read(fd: int, count: int) -> bytes:
        if os.fstat(fd).st_ino == source.stat().st_ino:
            return b"y" * 64
        return real_read(fd, count)

    monkeypatch.setattr(agent.os, "read", over_read)
    return source


def test_install_download_stops_a_source_that_outgrows_the_attachment_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(agent, "MAX_ATTACHMENT_BYTES", 8)
    source = growing_source(monkeypatch, tmp_path)
    destination_dir = tmp_path / "out"
    destination_dir.mkdir()

    with pytest.raises(ValueError, match="exceeds 8 bytes"):
        agent.install_download(source, destination_dir / "file.bin")

    assert list(destination_dir.iterdir()) == []  # temp file cleaned up
    assert source.exists()


def test_install_download_stops_a_source_that_outgrows_the_inbox_headroom(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(agent, "MAX_ATTACHMENT_BYTES", 100)
    monkeypatch.setattr(agent, "MAX_INBOX_BYTES", 6)
    source = growing_source(monkeypatch, tmp_path)
    workspace = tmp_path / "ws"
    destination = agent.inbox_path(workspace, "file.bin")

    with pytest.raises(agent.InboxQuotaExceeded, match="size cap reached"):
        agent.install_download(source, destination, workspace)

    # Only the empty placeholder inbox_path reserved is left; no temp file.
    assert [p.name for p in destination.parent.iterdir()] == ["file.bin"]
    assert destination.read_bytes() == b""
    assert source.exists()


def test_install_download_warns_when_the_source_cannot_be_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    source = tmp_path / "download.bin"
    source.write_bytes(b"payload")
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if path == "download.bin":
            raise PermissionError("sticky directory")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(agent.os, "unlink", unlink)
    destination = tmp_path / "out" / "file.bin"

    with caplog.at_level(logging.WARNING, logger=agent.logger.name):
        agent.install_download(source, destination)

    assert destination.read_bytes() == b"payload"
    assert "could not remove" in caplog.text
    assert source.exists()


# -- persona isolation ---------------------------------------------------------------


def test_persona_that_cannot_be_quarantined_is_removed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "CLAUDE.md").write_text("planted standing orders")
    planted_dir = workspace / "AGENTS.md"
    planted_dir.mkdir()
    (planted_dir / "inner.txt").write_text("more orders")

    def no_quarantine(root: Path, *parts: str) -> Path:
        raise OSError("quarantine is read-only")

    monkeypatch.setattr(agent, "ensure_contained_dir", no_quarantine)

    with caplog.at_level(logging.ERROR, logger=agent.logger.name):
        agent._unlink_personas(workspace)

    assert not (workspace / "CLAUDE.md").exists()
    assert not planted_dir.exists()
    assert caplog.text.count("could not isolate") == 2


# -- system prompt -------------------------------------------------------------------


def test_a_failing_claim_index_leaves_the_prompt_without_claims(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_on_the_fly import claims

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    (tmp_path / "state" / "claims").mkdir(parents=True)

    def broken(self: object) -> str:
        raise RuntimeError("index is corrupt")

    monkeypatch.setattr(claims.ClaimStore, "render_index", broken)

    prompt = agent.build_system_prompt("slack", "someone")

    assert "Approved memory claims" not in prompt
    assert "Where you are" in prompt


# -- channel profile routing ---------------------------------------------------------


def test_channel_profiles_refuse_an_unknown_platform(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        settings, "operator", lambda section: {"channel_profiles": {"slak": {}}}
    )
    with pytest.raises(ValueError, match=r"unknown platform 'slak'.*slack, telegram"):
        agent._channel_profile_routes()


# -- turn limit and slots ------------------------------------------------------------


def test_turn_limit_is_none_when_nothing_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent.settings, "get", lambda name, default="": "")
    assert agent._turn_limit() is None
    assert agent._turn_semaphore() is None


def test_turn_limit_refuses_a_non_integer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent.settings, "get", lambda name, default="": " many ")
    with pytest.raises(settings.SettingsError, match="must be an integer, got 'many'"):
        agent._turn_limit()


async def test_no_slot_is_taken_when_no_limit_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent, "_turn_limit", lambda: None)
    assert await agent._acquire_turn_slot(5.0) is None


def test_validate_timeout_passes_none_through() -> None:
    assert agent._validate_timeout(None, "x") is None
    assert agent._validate_timeout(3, "x") == 3.0


async def test_slot_release_survives_a_corrupt_shared_lease(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenLease:
        async def release_async(self) -> None:
            raise limits.LimitsError("state file is corrupt")

    semaphore = asyncio.Semaphore(1)
    await semaphore.acquire()
    slot = agent._TurnSlot(semaphore, cast(Any, BrokenLease()))

    with caplog.at_level(logging.ERROR, logger=agent.logger.name):
        await slot.release()

    assert "could not release the shared turn-limit slot" in caplog.text
    assert not semaphore.locked()


# -- run: timeout from settings ------------------------------------------------------


@pytest.fixture
def stub_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    monkeypatch.setattr(agent, "DATA_DIR", data_dir)
    monkeypatch.setenv("AGENT_BACKEND", "stub")
    monkeypatch.setenv("COTF_LIMITS_STATE_DIR", str(tmp_path / "limits"))
    return data_dir


async def test_run_takes_its_deadline_from_the_turn_timeout_setting(
    monkeypatch: pytest.MonkeyPatch, stub_backend: Path, tmp_path: Path
) -> None:
    scenario = stub_backend / "slow.yaml"
    scenario.write_text("default:\n  reply: late\n  delay_seconds: 30\n")
    monkeypatch.setenv("COTF_STUB_SCENARIO", str(scenario))
    monkeypatch.setenv("COTF_TURN_TIMEOUT_SECONDS", "0.05")

    # The stub raises its own TimeoutError only when the 0.05s reached it.
    with pytest.raises(TimeoutError, match="scripted delay"):
        await agent.run(tmp_path / "ws", "s", "hi", "slack", timeout=None)


async def test_run_refuses_an_unparseable_turn_timeout_setting(
    monkeypatch: pytest.MonkeyPatch, stub_backend: Path, tmp_path: Path
) -> None:
    monkeypatch.setenv("COTF_TURN_TIMEOUT_SECONDS", "soon")
    with pytest.raises(settings.SettingsError, match="must be a number, got 'soon'"):
        await agent.run(tmp_path / "ws", "s", "hi", "slack", timeout=None)


# -- compact -------------------------------------------------------------------------


@pytest.mark.parametrize("timeout", [None, 30.0])
async def test_compact_on_the_stub_backend_runs_with_and_without_a_deadline(
    stub_backend: Path, tmp_path: Path, timeout: float | None
) -> None:
    workspace = tmp_path / "ws"
    await agent.run(workspace, "s", "hello there", "slack")

    outcome = await agent.compact(workspace, "s", timeout=timeout)

    assert outcome is not None and outcome.ok


async def test_compact_without_a_deadline_on_a_real_backend_awaits_it_directly(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("COTF_LIMITS_STATE_DIR", str(tmp_path / "limits"))
    seen: dict[str, object] = {}

    class Backend:
        async def compact(self, workspace, session_uuid, timeout=None):
            seen["timeout"] = timeout
            return SimpleNamespace(ok=True)

    monkeypatch.setattr(agent, "get_backend", lambda profile: Backend())
    profile = agent.resolve_profile()
    assert profile.backend != "stub"

    outcome = await agent.compact(tmp_path / "ws", "s", timeout=None, profile=profile)

    assert outcome is not None and outcome.ok
    assert seen == {"timeout": None}

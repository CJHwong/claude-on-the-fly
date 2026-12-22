"""Round-2 attachment-interface regressions (F1/F2/F4/F5/F6/F8/F10/F11).

F1 sender-chosen name cannot forge prompt structure or escape the inbox;
F2 reserved instruction/config/credential names never land verbatim;
F4 per-workspace inbox quota (count + bytes, nested bulk counted);
F5 placeholder reservation makes concurrent same-name uploads distinct
   and releases only an empty placeholder;
F6 install paths refuse non-normalized destinations and oversize data;
F8 install_download refuses a swapped/hard-linked/non-regular source;
F10 outbox collection/read refuse symlink, hard link and oversize;
F11 retention sweeps inbox by age and by capacity, oldest first.
"""

from __future__ import annotations

import os
import stat
import time
from pathlib import Path

import pytest

from claude_on_the_fly import agent, workspace_retention

# --- F1: name normalization -------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "passwd"),
        (r"C:\x\passwd", "passwd"),
        ("a\nb]c.txt", "a_b_c.txt"),
        ("[File saved: x]", "_File saved_ x_"),
        ("report\u202egnp.txt", "report_gnp.txt"),
        ("a\x00b.txt", "a_b.txt"),
        ("", "attachment"),
        ("...", "attachment"),
        (None, "attachment"),
        ("CLAUDE.md.", "attachment-CLAUDE.md"),
        ("  spaced name.txt  ", "spaced name.txt"),
    ],
)
def test_normalize_attachment_name_whitelist(raw, expected):
    assert agent.normalize_attachment_name(raw) == expected


def test_normalize_is_idempotent_and_byte_bounded():
    long_name = "é" * 300 + ".pdf"
    once = agent.normalize_attachment_name(long_name)
    assert len(once.encode("utf-8")) <= agent.MAX_ATTACHMENT_NAME_BYTES
    assert once.endswith(".pdf")
    assert agent.normalize_attachment_name(once) == once
    for raw in ("CLAUDE.md", ".env", "a/b/c.txt", "x" * 500):
        normalized = agent.normalize_attachment_name(raw)
        assert agent.normalize_attachment_name(normalized) == normalized


# --- F2: reserved names -------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "CLAUDE.md",
        "agents.md",
        ".env",
        ".env.local",
        "settings.json",
        "settings.local.json",
        ".mcp.json",
        "config.toml",
        "id_rsa",
        "credentials.json",
        "nul.txt",
        "CON",
        ".hidden",
    ],
)
def test_reserved_names_never_land_verbatim(raw):
    normalized = agent.normalize_attachment_name(raw)
    assert normalized != raw
    assert normalized.startswith(agent.ATTACHMENT_NAME_PREFIX)
    assert not agent.is_reserved_attachment_name(normalized)


def test_inbox_path_applies_reserved_prefix(tmp_path):
    dest = agent.inbox_path(tmp_path, "CLAUDE.md")
    assert dest == tmp_path / "inbox" / "attachment-CLAUDE.md"


# --- F4: inbox quota ----------------------------------------------------------


def test_inbox_quota_count_and_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "MAX_INBOX_FILES", 2)
    monkeypatch.setattr(agent, "MAX_INBOX_BYTES", 10)
    first = agent.inbox_path(tmp_path, "a.txt")
    agent.write_attachment(first, b"12345", workspace=tmp_path)
    second = agent.inbox_path(tmp_path, "b.txt")
    # Byte cap: 5 used + 6 incoming > 10, placeholder already counted.
    with pytest.raises(agent.InboxQuotaExceeded):
        agent.write_attachment(second, b"123456", workspace=tmp_path)
    agent.write_attachment(second, b"12345", workspace=tmp_path)
    # File cap reached: a third reservation is refused outright.
    with pytest.raises(agent.InboxQuotaExceeded):
        agent.inbox_path(tmp_path, "c.txt")
    with pytest.raises(agent.InboxQuotaExceeded):
        agent.check_inbox_quota(tmp_path, incoming_bytes=1)


def test_inbox_usage_counts_nested_bulk(tmp_path):
    nested = tmp_path / "inbox" / "deep" / "deeper"
    nested.mkdir(parents=True)
    (nested / "bulk.bin").write_bytes(b"x" * 7)
    (tmp_path / "inbox" / "top.txt").write_bytes(b"yy")
    usage = agent.inbox_usage(tmp_path)
    assert usage.files == 2
    assert usage.bytes == 9


def test_inbox_usage_refuses_planted_symlink(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "inbox").symlink_to(outside, target_is_directory=True)
    with pytest.raises(OSError):
        agent.inbox_usage(workspace)


# --- F5: placeholder reservation ----------------------------------------------


def test_reservation_makes_same_name_uploads_distinct(tmp_path):
    one = agent.inbox_path(tmp_path, "report.pdf")
    two = agent.inbox_path(tmp_path, "report.pdf")
    assert one.name == "report.pdf"
    assert two.name == "report-2.pdf"
    assert one.stat().st_size == 0
    assert stat.S_IMODE(one.stat().st_mode) == 0o600
    agent.write_attachment(one, b"first", workspace=tmp_path)
    agent.write_attachment(two, b"second", workspace=tmp_path)
    assert one.read_bytes() == b"first"
    assert two.read_bytes() == b"second"


def test_release_placeholder_only_removes_empty_file(tmp_path):
    placeholder = agent.inbox_path(tmp_path, "gone.txt")
    assert agent.release_inbox_placeholder(placeholder) is True
    assert not placeholder.exists()
    assert agent.release_inbox_placeholder(placeholder) is False
    real = agent.inbox_path(tmp_path, "real.txt")
    agent.write_attachment(real, b"content", workspace=tmp_path)
    assert agent.release_inbox_placeholder(real) is False
    assert real.read_bytes() == b"content"


# --- F6: destination validation + size caps -----------------------------------


@pytest.mark.parametrize("name", ["CLAUDE.md", ".env", "a\nb.txt", "[x].txt"])
def test_write_attachment_refuses_non_normalized_inbox_name(tmp_path, name):
    with pytest.raises(ValueError, match="not normalized"):
        agent.write_attachment(tmp_path / "inbox" / name, b"data", workspace=tmp_path)
    assert not (tmp_path / "inbox" / name).exists()


def test_write_attachment_oversize_refused(tmp_path):
    dest = agent.inbox_path(tmp_path, "big.bin")
    with pytest.raises(ValueError, match="exceeds"):
        agent.write_attachment(
            dest, b"x" * (agent.MAX_ATTACHMENT_BYTES + 1), workspace=tmp_path
        )
    assert dest.stat().st_size == 0  # placeholder untouched


def test_write_attachment_mode_0600(tmp_path):
    dest = agent.inbox_path(tmp_path, "note.txt")
    agent.write_attachment(dest, b"hi", workspace=tmp_path)
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


# --- F8: install_download source validation -----------------------------------


def test_install_download_happy_path_removes_source(tmp_path):
    source = tmp_path / "download.bin"
    source.write_bytes(b"payload")
    dest = agent.inbox_path(tmp_path / "ws", "file.bin")
    agent.install_download(source, dest, workspace=tmp_path / "ws")
    assert dest.read_bytes() == b"payload"
    assert not source.exists()
    assert stat.S_IMODE(dest.stat().st_mode) == 0o600


def test_install_download_refuses_symlink_and_hardlink_source(tmp_path):
    secret = tmp_path / "secret.txt"
    secret.write_text("credential")
    link = tmp_path / "link.bin"
    link.symlink_to(secret)
    dest = agent.inbox_path(tmp_path / "ws", "a.bin")
    with pytest.raises(OSError):
        agent.install_download(link, dest, workspace=tmp_path / "ws")
    hard = tmp_path / "hard.bin"
    os.link(secret, hard)
    with pytest.raises(OSError, match="hard-linked"):
        agent.install_download(hard, dest, workspace=tmp_path / "ws")
    assert secret.read_text() == "credential"
    assert dest.stat().st_size == 0


def test_install_download_refuses_directory_and_oversize(tmp_path):
    dest = agent.inbox_path(tmp_path / "ws", "a.bin")
    with pytest.raises(OSError):
        agent.install_download(tmp_path, dest, workspace=tmp_path / "ws")
    big = tmp_path / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(agent.MAX_ATTACHMENT_BYTES + 1)
    with pytest.raises(ValueError, match="exceeds"):
        agent.install_download(big, dest, workspace=tmp_path / "ws")
    assert big.exists()  # refusal leaves the source in place


# --- F10: outbox collection / read ---------------------------------------------


def test_collect_and_read_refuse_symlink_hardlink_oversize(tmp_path):
    outbox = tmp_path / "outbox"
    outbox.mkdir()
    secret = tmp_path / "secret.txt"
    secret.write_text("credential")
    (outbox / "link.txt").symlink_to(secret)
    os.link(secret, outbox / "hard.txt")
    big = outbox / "big.bin"
    with big.open("wb") as handle:
        handle.truncate(agent.MAX_ATTACHMENT_BYTES + 1)
    (outbox / "ok.txt").write_text("fine")
    assert [p.name for p in agent.collect_outbox(outbox)] == ["ok.txt"]
    for name in ("link.txt", "hard.txt"):
        with pytest.raises(OSError):
            agent.read_attachment(outbox / name)
    with pytest.raises(ValueError, match="exceeds"):
        agent.read_attachment(big)
    assert agent.read_attachment(outbox / "ok.txt") == b"fine"


# --- F11: retention sweeps inbox -----------------------------------------------


def _workspace(tmp_path: Path) -> Path:
    workspace = tmp_path / "workspaces" / "slack" / "ws"
    (workspace / "inbox").mkdir(parents=True)
    return workspace


def _age(path: Path, days: float) -> None:
    when = time.time() - days * 86400
    os.utime(path, (when, when))


def test_retention_age_sweeps_inbox_but_not_memory_or_outbox(tmp_path):
    workspace = _workspace(tmp_path)
    old_upload = workspace / "inbox" / "old.txt"
    old_upload.write_bytes(b"old!!")
    _age(old_upload, 40)
    fresh = workspace / "inbox" / "fresh.txt"
    fresh.write_bytes(b"new")
    for protected in ("memory/note.md", "outbox/report.txt"):
        path = workspace / protected
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"keep!")
        _age(path, 40)
    assert workspace_retention.sweep(tmp_path, 30) == (1, 5)  # preview
    assert old_upload.exists()
    assert workspace_retention.sweep(tmp_path, 30, apply=True) == (1, 5)
    assert not old_upload.exists()
    assert fresh.exists()
    assert (workspace / "memory" / "note.md").exists()
    assert (workspace / "outbox" / "report.txt").exists()


def test_retention_inbox_capacity_evicts_oldest_first(tmp_path):
    workspace = _workspace(tmp_path)
    names = []
    for index, age_days in enumerate((3, 2, 1)):
        path = workspace / "inbox" / f"f{index}.bin"
        path.write_bytes(b"x" * 10)
        _age(path, age_days)
        names.append(path)
    # 30 bytes over a 15-byte cap: evict the two oldest, keep the newest,
    # even though all three are inside the 30-day age window.
    assert workspace_retention.sweep(tmp_path, 30, inbox_max_bytes=15) == (2, 20)
    assert all(path.exists() for path in names)  # preview deletes nothing
    assert workspace_retention.sweep(tmp_path, 30, apply=True, inbox_max_bytes=15) == (
        2,
        20,
    )
    assert not names[0].exists()
    assert not names[1].exists()
    assert names[2].exists()


def test_retention_inbox_file_cap_and_nested_bulk(tmp_path):
    workspace = _workspace(tmp_path)
    nested = workspace / "inbox" / "memory"  # planted to hide bulk
    nested.mkdir()
    hidden = nested / "bulk.bin"
    hidden.write_bytes(b"x" * 4)
    _age(hidden, 2)
    top = workspace / "inbox" / "top.bin"
    top.write_bytes(b"y" * 4)
    _age(top, 1)
    # Cap 2, target 1 after headroom: the oldest goes.
    assert workspace_retention.sweep(tmp_path, 30, apply=True, inbox_max_files=2) == (
        1,
        4,
    )
    assert not hidden.exists()  # oldest, and nested memory/ is not protected
    assert top.exists()


def test_retention_inbox_link_names_age_out_but_targets_do_not(tmp_path):
    # A link name inside the inbox is planted bulk: it ages out like an
    # upload, or enough planted links fill the inbox past reclaiming.
    # Unlinking the name never touches the target.
    workspace = _workspace(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    _age(outside, 40)
    (workspace / "inbox" / "link.txt").symlink_to(outside)
    when = time.time() - 40 * 86400
    os.utime(workspace / "inbox" / "link.txt", (when, when), follow_symlinks=False)
    os.link(outside, workspace / "inbox" / "hard.txt")
    assert workspace_retention.sweep(tmp_path, 30, apply=True) == (2, 7)
    assert outside.read_bytes() == b"outside"
    assert not (workspace / "inbox" / "link.txt").is_symlink()
    assert not (workspace / "inbox" / "hard.txt").exists()

import os
import sys

import pytest

from claude_on_the_fly import workspace_retention as retention


def test_preview_and_apply(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("COTF_DATA_DIR", str(tmp_path))
    root = tmp_path / "workspaces/slack/channel"
    work = root / "source"
    for name in [
        "stale",
        "fresh",
        "memory/note",
        "checkout/.git/HEAD",
        "checkout/work",
        "bare/refs/main",
        "bare/objects/a",
        "bare/HEAD",
        "inbox/upload",
        "outbox/output",
        "AGENTS.md",
        "CLAUDE.md",
        ".claude/settings.json",
    ]:
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"content")
        if name != "fresh":
            os.utime(path, (1, 1))
    other = tmp_path / "external"
    other.write_bytes(b"outside")
    os.utime(other, (1, 1))
    (work / "link").symlink_to(other)
    os.link(other, work / "hardlink")
    (work / "linked-dir").symlink_to(tmp_path)
    monkeypatch.setattr(sys, "argv", ["sweep"])
    assert retention.main() == 0
    assert "Eligible: 1 files, 7 bytes" in capsys.readouterr().out
    assert (work / "stale").exists()
    monkeypatch.setattr(sys, "argv", ["sweep", "--apply"])
    assert retention.main() == 0
    assert "Removed: 1 files, 7 bytes" in capsys.readouterr().out
    assert not (work / "stale").exists()
    assert (work / "checkout/work").exists()
    assert retention.sweep(tmp_path, 30, apply=True) == (0, 0)


def test_invalid_or_missing_root(tmp_path, monkeypatch):
    assert retention.sweep(tmp_path, 30) == (0, 0)
    with pytest.raises(ValueError):
        retention.sweep(tmp_path, 0)
    monkeypatch.setattr(sys, "argv", ["sweep", "--days", "-1"])
    with pytest.raises(SystemExit):
        retention.main()
    root = tmp_path / "workspaces/slack/channel"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        retention.sweep(tmp_path, 30, apply=True)


def test_native_cron_entry(tmp_path):
    import shlex

    from claude_on_the_fly.cron import load_config

    config = tmp_path / "cron.yaml"
    entry = 'entries:\n  - name: maintenance\n    cron: "30 3 * * *"\n    workspace_retention_days: '
    config.write_text(entry + "40\n")
    (job,) = load_config(config)
    assert job.kind == "command"
    assert shlex.split(job.command or "") == [
        sys.executable,
        "-I",
        "-m",
        "claude_on_the_fly.workspace_retention",
        "--days",
        "40",
        "--apply",
    ]
    for bad in ("0", "true", "30\n    prompt: wrong", "30\n    command: wrong"):
        config.write_text(entry + bad + "\n")
        with pytest.raises(ValueError):
            load_config(config)


def test_file_disappears_or_changes_during_scan(tmp_path, monkeypatch):
    folder = tmp_path / "workspaces/slack/channel" / "source"
    folder.mkdir(parents=True)
    for name in ("modified", "gone"):
        (folder / name).touch()
        os.utime(folder / name, (1, 1))
    real_stat = os.stat
    reads = 0

    def changing_stat(path, *args, **kwargs):
        nonlocal reads
        if path == "gone" and kwargs.get("dir_fd") is not None:
            raise FileNotFoundError
        if path == "modified" and kwargs.get("dir_fd") is not None:
            reads += 1
            if reads == 2:
                os.utime(folder / "modified", None)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(os, "stat", changing_stat)
    assert retention.sweep(tmp_path, 30, apply=True) == (0, 0)
    assert (folder / "modified").exists()


def test_unreadable_directory_surfaces_error(tmp_path, monkeypatch):
    (tmp_path / "workspaces/slack/channel").mkdir(parents=True)

    def inaccessible(root, *, onerror):
        onerror(FileNotFoundError())
        onerror(PermissionError())

    monkeypatch.setattr(os, "fwalk", inaccessible)
    with pytest.raises(PermissionError):
        retention.sweep(tmp_path, 30)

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
    # stale, the settings-class .claude/settings.json (eligible
    # immediately: planted execution-control config), and inbox/upload
    # (inbox is retention-swept by age, no longer protected wholesale).
    assert "Eligible: 3 files, 21 bytes" in capsys.readouterr().out
    assert (work / "stale").exists()
    monkeypatch.setattr(sys, "argv", ["sweep", "--apply"])
    assert retention.main() == 0
    assert "Removed: 3 files, 21 bytes" in capsys.readouterr().out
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
    root = tmp_path / "workspaces"
    root.parent.mkdir(parents=True, exist_ok=True)
    root.symlink_to(tmp_path)
    with pytest.raises(ValueError):
        retention.sweep(tmp_path, 30, apply=True)


async def test_engine_inserts_and_runs_daily_job(tmp_path, monkeypatch):
    import asyncio

    from claude_on_the_fly import agent, cron
    from claude_on_the_fly.tui.state import _job_preview
    from tests.test_cron import WHEN, daemon

    config = tmp_path / "cron.yaml"
    config.write_text("workspace_retention_days: 40\n")
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    folder = tmp_path / "workspaces/slack/channel/sample"
    folder.mkdir(parents=True)
    old = folder / "old"
    old.touch()
    os.utime(old, (1, 1))
    engine = daemon(tmp_path, config)
    engine.reload()
    job = engine._state["workspace-retention"].entry
    assert job.kind == "retention" and job.cron == "30 3 * * *"
    assert "40 days" in _job_preview(job)
    assert job.command is None
    await engine._fire(job, WHEN)
    await engine._fire(job, WHEN)
    assert len(engine._command_tasks) == 1
    await asyncio.gather(*engine._command_tasks)
    assert not old.exists()
    config.write_text("workspace_retention_days: 0\n")
    assert engine.reload()[1] == {job.name}
    config.write_text(
        'workspace_retention_days: 3\nentries:\n  - name: workspace-retention\n    cron: "1 * * * *"\n    command: date\n'
    )
    with pytest.raises(ValueError, match="conflicts"):
        cron.load_config(config)


def test_stop_before_deletion(tmp_path):
    folder = tmp_path / "workspaces/slack/channel/sample"
    folder.mkdir(parents=True)
    old = folder / "old"
    old.touch()
    os.utime(old, (1, 1))
    for replies in ([True], [False] * 4 + [True]):
        assert retention.sweep(
            tmp_path, 30, apply=True, stopping=iter(replies).__next__
        ) == (0, 0)
    assert old.exists()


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


@pytest.mark.parametrize(
    "layout",
    [
        "slack/channel/C",
        "slack/dm/U",
        "slack/mpim/G",
        "slack/canary",
        "telegram/123",
        "cron/ticket",
        "jobs/stable-key",
        "jobs/__runs/run-id",
    ],
)
def test_all_workspace_layouts_only_expire_old_task_output(tmp_path, layout):
    work = tmp_path / "workspaces" / layout
    stale = work / "artifact.txt"
    protected = [
        work / "memory/notes.md",
        work / "outbox/.sent/file",
        tmp_path / "jobs/cur/claimed.json",
        tmp_path / "state/session.json",
        tmp_path / "memory/knowledge/index.md",
        tmp_path / ".env",
    ]
    for item in [stale, *protected]:
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_bytes(b"saved")
        os.utime(item, (1, 1))
    assert retention.sweep(tmp_path, 30, apply=True) == (1, 5)
    assert not stale.exists() and work.is_dir()
    assert all(item.exists() for item in protected)


def test_trim_inboxes_only_trims_an_inbox_over_its_cap(tmp_path):
    # The age sweep can be off (workspace_retention_days: 0); the trim must
    # still hold each inbox to the upload caps, and touch nothing else.
    ws = tmp_path / "workspaces/slack/dm/U1"
    full, small = ws / "inbox", tmp_path / "workspaces/slack/dm/U2/inbox"
    for folder in (full, small):
        folder.mkdir(parents=True)
    for age, name in enumerate(["c", "b", "a"]):
        (full / name).write_bytes(b"x" * 10)
        os.utime(full / name, (1 + age, 1 + age))
    (small / "keep").write_bytes(b"x")
    os.utime(small / "keep", (1, 1))
    for name in ["old-output", ".claude/settings.json"]:
        path = ws / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
        os.utime(path, (1, 1))
    # Trimming to exactly the cap would leave the inbox still full, so
    # the target is one below it: two of the three go, oldest first.
    assert retention.trim_inboxes(tmp_path, inbox_max_files=2) == (2, 20)
    assert (full / "c").exists()
    assert retention.trim_inboxes(tmp_path, apply=True, inbox_max_files=2) == (2, 20)
    assert not (full / "c").exists() and not (full / "b").exists()
    assert (full / "a").exists()
    assert (small / "keep").exists()
    assert (ws / "old-output").exists()
    assert (ws / ".claude/settings.json").exists()


async def test_engine_trims_inboxes_when_the_age_sweep_is_off(tmp_path, monkeypatch):
    import asyncio

    from claude_on_the_fly import agent, cron
    from claude_on_the_fly.tui.state import _job_preview
    from tests.test_cron import WHEN, daemon

    config = tmp_path / "cron.yaml"
    config.write_text("workspace_retention_days: 0\nscratch_retention_days: 0\n")
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path)
    monkeypatch.setattr(retention, "MAX_INBOX_FILES", 1)
    inbox = tmp_path / "workspaces/slack/dm/U1/inbox"
    inbox.mkdir(parents=True)
    for age, name in enumerate(["older", "newer"]):
        (inbox / name).write_bytes(b"x")
        os.utime(inbox / name, (1 + age, 1 + age))
    engine = daemon(tmp_path, config)
    engine.reload()
    assert set(engine._state) == {"inbox-trim"}
    job = engine._state["inbox-trim"].entry
    assert job.kind == "retention" and job.cron == "30 3 * * *"
    assert "inbox" in _job_preview(job)
    await engine._fire(job, WHEN)
    await asyncio.gather(*engine._command_tasks)
    # Cap 1 trims to empty: one slot of headroom is the whole cap, and
    # an inbox left at the cap would refuse the next upload forever.
    assert not (inbox / "older").exists() and not (inbox / "newer").exists()
    # With the age sweep on, that sweep already trims: no second job.
    config.write_text("workspace_retention_days: 30\nscratch_retention_days: 0\n")
    engine.reload()
    assert set(engine._state) == {"workspace-retention"}
    config.write_text(
        "workspace_retention_days: 0\nentries:\n  - name: inbox-trim\n"
        '    cron: "1 * * * *"\n    command: date\n'
    )
    with pytest.raises(ValueError, match="inbox-trim"):
        cron.load_config(config)

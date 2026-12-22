"""Regression tests for cut cron runs: what is fired again, and what is not."""

from __future__ import annotations

import asyncio
from datetime import datetime

from claude_on_the_fly import cron as cron_module
from tests.test_cron import _cut_entry, _missed_daemon, _next_start, _start_and_stop


async def test_a_cut_run_is_not_refired_under_a_changed_definition(tmp_path):
    scheduled = datetime(2026, 1, 1, 18, 40)
    await _start_and_stop(tmp_path, _cut_entry(catch_up="30m"), scheduled)
    changed = {**_cut_entry(catch_up="30m"), "command": "sleep 31"}
    assert await _next_start(tmp_path, changed, datetime(2026, 1, 1, 18, 43)) == []
    # The record was dropped, not kept for the old definition to return.
    assert (
        await _next_start(
            tmp_path, _cut_entry(catch_up="30m"), datetime(2026, 1, 1, 18, 44)
        )
        == []
    )


async def test_a_future_cut_record_is_dropped_not_fired(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="2h"))
    entry = cron._state["a"].entry
    cron._record_schedule(entry, datetime(2026, 1, 1, 18, 40))
    cron._record_running(entry, "tok", "2026-01-01T20:40:00", 0)
    fired: list[datetime] = []

    async def record(_entry, scheduled, **_kwargs):
        fired.append(scheduled)
        return True

    cron._fire = record  # type: ignore[method-assign]
    await cron._catch_up_missed(datetime(2026, 1, 1, 18, 43))
    assert fired == []
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert cuts == []


async def test_the_running_record_exists_before_the_task_runs(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="30m"))
    entry = cron._state["a"].entry
    cron._spawn_command(entry, "2026-01-01T18:40:00")
    # No await yet: the record is already written, so cancelling the
    # task before its first step cannot lose the cut run.
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert [cut.scheduled for cut in cuts] == [datetime(2026, 1, 1, 18, 40)]
    for task in list(cron._command_tasks):
        task.cancel()
    await asyncio.gather(*list(cron._command_tasks), return_exceptions=True)
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert len(cuts) == 1


async def test_concurrent_runs_do_not_clear_each_others_records(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="30m"))
    entry = cron._state["a"].entry
    cron._record_running(entry, "first", "2026-01-01T18:40:00", 0)

    async def work(_entry, scheduled_at):
        return None

    await cron._marked_run(
        entry, work=work, scheduled_at="2026-01-01T19:40:00", token="second"
    )
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 19, 43))
    assert [cut.token for cut in cuts] == ["first"]


async def test_refire_attempts_are_capped(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="2h"))
    entry = cron._state["a"].entry
    cron._record_schedule(entry, datetime(2026, 1, 1, 18, 40))
    cron._record_running(entry, "tok", "2026-01-01T18:40:00", 3)
    fired: list[datetime] = []

    async def record(_entry, scheduled, **_kwargs):
        fired.append(scheduled)
        return True

    cron._fire = record  # type: ignore[method-assign]
    await cron._catch_up_missed(datetime(2026, 1, 1, 18, 43))
    assert fired == []
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert cuts == []


async def test_late_grace_does_not_swallow_the_cut_run(tmp_path):
    scheduled = datetime(2026, 1, 1, 18, 40)
    await _start_and_stop(tmp_path, _cut_entry(catch_up="2h"), scheduled)
    # Restart 30s after the 19:40 fire: late grace fires that one, and
    # the cut 18:40 run fires too instead of being discarded.
    restart = datetime(2026, 1, 1, 19, 40, 30)
    assert await _next_start(tmp_path, _cut_entry(catch_up="2h"), restart) == [
        datetime(2026, 1, 1, 19, 40),
        scheduled,
    ]


async def test_a_skipped_refire_keeps_its_record(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="30m"))
    entry = cron._state["a"].entry
    cron._record_schedule(entry, datetime(2026, 1, 1, 18, 40))
    cron._record_running(entry, "tok", "2026-01-01T18:40:00", 0)

    async def refuse(_entry, _scheduled, **_kwargs):
        return False  # paused / refused / producer already running

    cron._fire = refuse  # type: ignore[method-assign]
    await cron._catch_up_missed(datetime(2026, 1, 1, 18, 43))
    cuts, _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert [cut.token for cut in cuts] == ["tok"]


async def test_a_record_from_the_previous_version_fires_once(tmp_path):
    scheduled = datetime(2026, 1, 1, 18, 40)
    entry = _cut_entry(catch_up="30m")
    cron, _queue = _missed_daemon(tmp_path, entry)
    parsed = cron._state["a"].entry
    cron._record_schedule(parsed, scheduled)
    cron._key_state.update(
        cron._running_key(parsed),
        lambda state: setattr(state, "extras", {"scheduled_at": "2026-01-01T18:40:00"}),
    )
    restart = datetime(2026, 1, 1, 18, 43)
    assert await _next_start(tmp_path, entry, restart) == [scheduled]
    assert await _next_start(tmp_path, entry, restart) == []


async def test_a_replay_of_the_same_scheduled_time_consumes_the_cut_record(tmp_path):
    """The schedule record is older than the cut run, so the replay covers it."""
    scheduled = datetime(2026, 1, 1, 18, 40)
    entry = _cut_entry(catch_up="30m")
    cron, _queue = _missed_daemon(tmp_path, entry)
    parsed = cron._state["a"].entry
    cron._record_schedule(parsed, datetime(2026, 1, 1, 17, 40))
    cron._record_running(parsed, "tok", "2026-01-01T18:40:00", 0)
    restart = datetime(2026, 1, 1, 18, 43)
    assert await _next_start(tmp_path, entry, restart) == [scheduled]
    assert await _next_start(tmp_path, entry, restart) == []


async def test_a_started_repeat_replaces_the_record_it_came_from(tmp_path):
    cron, _queue = _missed_daemon(tmp_path, _cut_entry(catch_up="30m"))
    entry = cron._state["a"].entry
    cron._record_running(entry, "old", "2026-01-01T18:40:00", 0)
    assert cron._spawn_command(
        entry, "2026-01-01T18:40:00", attempt=1, replaces_token="old"
    )
    for task in list(cron._command_tasks):
        task.cancel()
    await asyncio.gather(*list(cron._command_tasks), return_exceptions=True)
    (cut,), _lines = cron._peek_cut_runs(entry, datetime(2026, 1, 1, 18, 43))
    assert cut.token != "old" and cut.attempt == 1


def test_an_edited_prompt_file_changes_the_definition(tmp_path):
    prompt = tmp_path / "prompt.md"
    prompt.write_text("first")
    entry = {
        "name": "a",
        "cron": "40 * * * *",
        "command": "true",
        "prompt_file": str(prompt),
        "catch_up": "30m",
    }
    cron, _queue = _missed_daemon(tmp_path, entry)
    parsed = cron._state["a"].entry
    first = cron_module._entry_fingerprint(parsed)
    prompt.write_text("second")
    second = cron_module._entry_fingerprint(parsed)
    prompt.unlink()
    assert len({first, second, cron_module._entry_fingerprint(parsed)}) == 3

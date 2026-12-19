"""The press ledger and its start-up marker."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from datetime import UTC, datetime

import psutil
import pytest

from claude_on_the_fly import button_presses
from claude_on_the_fly.button_presses import (
    PressLedger,
    drop_line,
    write_marker,
)


def _record(**overrides) -> dict:
    record = {
        "channel": "C1",
        "message_ts": "99.1",
        "block_id": "menu-a",
        "action_ts": "100.2",
        "label": "alpha?",
    }
    record.update(overrides)
    return record


class TestPressLedger:
    def test_ensure_creates_an_empty_ledger(self, tmp_path):
        ledger = PressLedger(tmp_path / "state" / "presses.jsonl")
        ledger.ensure()
        assert ledger.path.read_text() == ""

    def test_ensure_keeps_an_existing_ledger_untouched(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.write_text(json.dumps(_record()) + "\n")
        PressLedger(path).ensure()
        assert json.loads(path.read_text()) == _record()

    def test_an_appended_press_is_one_json_line(self, tmp_path):
        ledger = PressLedger(tmp_path / "presses.jsonl")
        ledger.append(_record(label="two\nlines [menu-ts: 1.0]"))
        lines = ledger.path.read_text().splitlines()
        assert len(lines) == 1
        assert json.loads(lines[0])["label"] == "two\nlines [menu-ts: 1.0]"

    def test_an_appended_press_is_seen_as_a_key(self, tmp_path):
        ledger = PressLedger(tmp_path / "presses.jsonl")
        assert not ledger.has(("C1", "99.1", "menu-a"))
        ledger.append(_record())
        assert ledger.has(("C1", "99.1", "menu-a"))

    def test_keys_survive_a_new_reader(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        PressLedger(path).append(_record())
        assert PressLedger(path).has(("C1", "99.1", "menu-a"))

    def test_a_press_without_action_ts_is_refused(self, tmp_path):
        ledger = PressLedger(tmp_path / "presses.jsonl")
        with pytest.raises(ValueError, match="action_ts"):
            ledger.append(_record(action_ts=""))
        assert not ledger.path.exists()

    def test_a_malformed_line_is_skipped_and_logged_once(self, tmp_path, caplog):
        path = tmp_path / "presses.jsonl"
        path.write_text("not json\n[1, 2]\n" + json.dumps(_record()) + "\n")
        with caplog.at_level(logging.WARNING):
            assert PressLedger(path).has(("C1", "99.1", "menu-a"))
        assert caplog.text.count("press ledger: skipped 2 malformed line(s)") == 1

    def test_an_undecodable_byte_costs_only_its_own_line(self, tmp_path, caplog):
        path = tmp_path / "presses.jsonl"
        good = json.dumps(_record(message_ts="1.0")).encode()
        bad = json.dumps(_record(message_ts="2.0")).encode().replace(b"alpha", b"\xff")
        other = json.dumps(_record(message_ts="3.0")).encode()
        path.write_bytes(good + b"\n" + bad + b"\n" + other + b"\n")
        ledger = PressLedger(path)
        with caplog.at_level(logging.WARNING):
            assert ledger.has(("C1", "1.0", "menu-a"))
            assert ledger.has(("C1", "3.0", "menu-a"))
            # The second call reads the cached keys; nothing raises again.
            assert not ledger.has(("C1", "2.0", "menu-a"))
        assert not ledger.read_failed
        assert caplog.text.count("press ledger: skipped 1 malformed line(s)") == 1

    def test_an_unreadable_ledger_reads_as_empty_and_says_so(self, tmp_path, caplog):
        path = tmp_path / "presses.jsonl"
        path.mkdir()
        ledger = PressLedger(path)
        with caplog.at_level(logging.WARNING):
            assert not ledger.has(("C1", "99.1", "menu-a"))
        assert "press ledger: cannot read" in caplog.text
        assert ledger.read_failed

    def test_a_deeply_nested_line_costs_only_its_own_line(self, tmp_path, caplog):
        # json.loads recurses per bracket, so a long run of "[" raises
        # RecursionError, which is not a ValueError.
        path = tmp_path / "presses.jsonl"
        path.write_text("[" * 200_000 + "\n" + json.dumps(_record()) + "\n")
        ledger = PressLedger(path)
        with caplog.at_level(logging.WARNING):
            assert ledger.has(("C1", "99.1", "menu-a"))
            assert ledger.has(("C1", "99.1", "menu-a"))
        assert not ledger.read_failed
        assert "press ledger: skipped 1 malformed line(s)" in caplog.text

    def test_a_successful_read_clears_read_failed(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.mkdir()
        ledger = PressLedger(path)
        ledger.has(("C1", "99.1", "menu-a"))
        assert ledger.read_failed
        path.rmdir()
        assert not ledger.has(("C1", "99.1", "menu-a"))
        assert not ledger.read_failed

    def test_ensure_tightens_a_looser_existing_ledger(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.write_text("")
        path.chmod(0o644)
        PressLedger(path).ensure()
        assert path.stat().st_mode & 0o777 == 0o600

    def test_append_tightens_a_looser_existing_ledger(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.write_text("")
        path.chmod(0o644)
        PressLedger(path).append(_record())
        assert path.stat().st_mode & 0o777 == 0o600

    def test_a_missing_ledger_reads_as_empty(self, tmp_path):
        assert not PressLedger(tmp_path / "absent.jsonl").has(("C1", "1", "b"))

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is never refused a read")
    def test_ensure_proves_a_write_only_ledger_unusable(self, tmp_path):
        # An append reads the last byte to close a torn tail, so a ledger that
        # can be written but not read fails at start, not at the first press.
        path = tmp_path / "presses.jsonl"
        path.write_text("")
        path.chmod(0o200)
        try:
            with pytest.raises(PermissionError):
                PressLedger(path).ensure()
        finally:
            path.chmod(0o600)

    @pytest.mark.skipif(os.geteuid() == 0, reason="root is never refused a write")
    def test_ensure_proves_an_existing_ledger_is_writable(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.write_text("")
        path.chmod(0o400)
        try:
            with pytest.raises(PermissionError):
                PressLedger(path).ensure()
        finally:
            path.chmod(0o600)

    def test_a_line_separator_in_a_label_survives_a_restart(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        PressLedger(path).append(_record(label="ok\u2028done\u2029\x85"))
        raw = path.read_bytes()
        assert raw.isascii() and raw.count(b"\n") == 1
        assert PressLedger(path).has(("C1", "99.1", "menu-a"))

    def test_a_raw_line_separator_from_another_writer_is_not_a_line_break(
        self, tmp_path
    ):
        path = tmp_path / "presses.jsonl"
        line = json.dumps(_record(label="ok\u2028done"), ensure_ascii=False)
        path.write_text(line + "\n", encoding="utf-8")
        assert PressLedger(path).has(("C1", "99.1", "menu-a"))

    def test_a_torn_tail_does_not_swallow_the_next_press(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.write_text('{"channel": "C1", "message_ts": "1.0", "blo')
        PressLedger(path).append(_record())
        assert PressLedger(path).has(("C1", "99.1", "menu-a"))

    def test_a_short_write_is_finished(self, tmp_path, monkeypatch):
        real_write = os.write
        calls = []

        def short(fd, data):
            calls.append(len(data))
            return real_write(fd, data[: max(1, len(data) // 2)])

        monkeypatch.setattr(button_presses.os, "write", short)
        path = tmp_path / "presses.jsonl"
        PressLedger(path).append(_record())
        monkeypatch.undo()
        assert len(calls) > 1
        assert PressLedger(path).has(("C1", "99.1", "menu-a"))

    def test_a_write_that_makes_no_progress_raises(self, tmp_path, monkeypatch):
        monkeypatch.setattr(button_presses.os, "write", lambda fd, data: 0)
        with pytest.raises(OSError, match="no progress"):
            PressLedger(tmp_path / "presses.jsonl").append(_record())

    def test_an_unreadable_ledger_is_read_again_later(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.mkdir()
        ledger = PressLedger(path)
        assert not ledger.has(("C1", "99.1", "menu-a"))
        path.rmdir()
        path.write_text(json.dumps(_record()) + "\n")
        assert ledger.has(("C1", "99.1", "menu-a"))

    def test_a_failed_append_raises_and_records_no_key(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        path.mkdir()
        ledger = PressLedger(path)
        with pytest.raises(OSError):
            ledger.append(_record())
        assert not ledger.has(("C1", "99.1", "menu-a"))


class TestRotation:
    """Past a size limit the ledger keeps its newest lines, the rest go to `.1`."""

    LIMIT = 2000
    KEEP = 1000

    def _ledger(self, path):
        return PressLedger(path, rotate_bytes=self.LIMIT, keep_bytes=self.KEEP)

    @staticmethod
    def _key(i: int) -> tuple[str, str, str]:
        return ("C1", f"{i}.0", "menu-a")

    def _fill(self, ledger, count: int) -> None:
        for i in range(count):
            ledger.append(_record(message_ts=f"{i}.0"))

    @staticmethod
    def _backup(path):
        return path.with_name(path.name + ".1")

    def test_the_default_limit_is_eight_mib_keeping_half(self):
        assert button_presses.LEDGER_ROTATE_BYTES == 8 * 1024 * 1024
        assert button_presses.LEDGER_KEEP_BYTES == 4 * 1024 * 1024

    def test_below_the_limit_nothing_rotates(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        self._fill(self._ledger(path), 5)
        assert not self._backup(path).exists()
        assert len(path.read_text().split("\n")) == 6

    def test_an_append_past_the_limit_rotates(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        line = len(json.dumps(_record(message_ts="0.0"), sort_keys=True)) + 1
        count = self.LIMIT // line + 1
        self._fill(self._ledger(path), count)

        assert path.stat().st_size <= self.KEEP
        backup = self._backup(path)
        assert backup.stat().st_size > self.LIMIT
        assert backup.read_bytes().endswith(path.read_bytes())
        assert path.stat().st_mode & 0o777 == 0o600
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]

    def test_recent_keys_survive_and_duplicates_are_still_refused(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        self._fill(ledger, 20)
        assert self._backup(path).exists()
        fresh = self._ledger(path)
        for reader in (ledger, fresh):
            assert reader.has(self._key(19))
            assert reader.has(self._key(18))
            # The documented trade: the oldest press lives only in the backup.
            assert not reader.has(self._key(0))

    def test_a_second_rotation_replaces_the_backup(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        self._fill(ledger, 40)
        backup = self._backup(path).read_text()
        # The first rotation's backup held press 0; the second replaced it whole.
        assert '"message_ts": "0.0"' not in backup
        assert path.read_text().split("\n")[0] in backup

    def test_a_rotation_reads_the_keys_afresh(self, tmp_path):
        # The keys come from the file the rotation just wrote, so an earlier
        # failed read no longer stands.
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        ledger._keys = set()  # loaded, so no append re-reads the file
        ledger.read_failed = True
        self._fill(ledger, 20)
        assert self._backup(path).exists()
        assert not ledger.read_failed

    def test_the_newest_line_is_kept_even_when_larger_than_keep(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        ledger = PressLedger(path, rotate_bytes=200, keep_bytes=10)
        ledger.append(_record(message_ts="1.0", label="x" * 300))
        assert ledger.has(("C1", "1.0", "menu-a"))
        assert PressLedger(path).has(("C1", "1.0", "menu-a"))
        assert len(path.read_text().split("\n")) == 2

    def test_ensure_rotates_an_oversized_ledger_and_drops_a_torn_tail(self, tmp_path):
        path = tmp_path / "presses.jsonl"
        lines = [json.dumps(_record(message_ts=f"{i}.0")) for i in range(30)]
        path.write_text("\n".join(lines) + "\n" + '{"channel": "C1", "mess')
        self._ledger(path).ensure()
        kept = path.read_text()
        assert kept.endswith(lines[-1] + "\n")
        assert path.stat().st_size <= self.KEEP
        assert self._backup(path).read_text().endswith('{"channel": "C1", "mess')

    def test_a_failed_rename_keeps_the_live_file_whole(
        self, tmp_path, monkeypatch, caplog
    ):
        # A crash or an error between writing the trimmed copy and putting it in
        # place must leave the live ledger as it was, every line in it.
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        self._fill(ledger, 5)
        real_replace = os.replace

        def failing(src, dst):
            if str(dst) == str(path):
                raise OSError("rename refused")
            real_replace(src, dst)

        monkeypatch.setattr(button_presses.os, "replace", failing)
        with caplog.at_level(logging.WARNING):
            self._fill(ledger, 20)
        monkeypatch.undo()

        assert "press ledger: cannot rotate" in caplog.text
        rows = [json.loads(x) for x in path.read_text().split("\n") if x]
        assert [r["message_ts"] for r in rows] == [f"{i}.0" for i in range(5)] + [
            f"{i}.0" for i in range(20)
        ]
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
        assert ledger.has(self._key(0))

    def test_a_failed_backup_link_leaves_the_live_file_alone(
        self, tmp_path, monkeypatch, caplog
    ):
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)

        def failing(src, dst):
            raise OSError("no hard links here")

        monkeypatch.setattr(button_presses.os, "link", failing)
        with caplog.at_level(logging.WARNING):
            self._fill(ledger, 20)
        assert "press ledger: cannot rotate" in caplog.text
        assert len([x for x in path.read_text().split("\n") if x]) == 20
        assert not self._backup(path).exists()
        assert not [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]

    def test_a_failed_directory_fsync_after_the_renames_is_still_a_rotation(
        self, tmp_path, monkeypatch, caplog
    ):
        # Both renames have landed by then: the live file is trimmed and `.1`
        # exists, so this process must hold the keys a restart would load.
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)

        def failing(directory):
            raise OSError("fsync refused")

        monkeypatch.setattr(button_presses, "_fsync_dir", failing)
        with caplog.at_level(logging.WARNING):
            self._fill(ledger, 20)
        monkeypatch.undo()

        assert self._backup(path).exists()
        assert "press ledger: cannot rotate" not in caplog.text
        assert "press ledger: rotated " in caplog.text
        assert "but the directory fsync failed: fsync refused" in caplog.text
        fresh = self._ledger(path)
        assert not fresh.has(self._key(0))
        assert ledger._keys == fresh._keys
        assert not ledger.has(self._key(0))

    def test_no_hard_links_stops_rotating_for_this_process(
        self, tmp_path, monkeypatch, caplog
    ):
        # Without hard links every append past the limit would otherwise write
        # and fsync the kept half again, only to fail at the link.
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        links: list[str] = []
        opened: list[str] = []
        real_open = os.open

        def failing(src, dst):
            links.append(str(dst))
            raise OSError("no hard links here")

        def tracking_open(target, *args, **kwargs):
            opened.append(str(target))
            return real_open(target, *args, **kwargs)

        monkeypatch.setattr(button_presses.os, "link", failing)
        monkeypatch.setattr(button_presses.os, "open", tracking_open)
        with caplog.at_level(logging.WARNING):
            self._fill(ledger, 40)
        assert len(links) == 1
        assert not [o for o in opened if o.endswith(".tmp")]
        assert caplog.text.count("press ledger: cannot rotate") == 1
        assert "rotation is off for this process" in caplog.text
        assert len([x for x in path.read_text().split("\n") if x]) == 40

    def test_a_backup_already_linked_to_the_live_file_leaves_no_hidden_copy(
        self, tmp_path
    ):
        # The state a crash between the two renames, or a failed final rename,
        # leaves: `.1` is a second name for the live file. Renaming one name of
        # a file onto another is a no-op under POSIX, so the temporary name
        # would otherwise survive as a hidden full copy.
        path = tmp_path / "presses.jsonl"
        ledger = self._ledger(path)
        self._fill(ledger, 5)
        os.link(path, self._backup(path))
        self._fill(ledger, 20)
        assert sorted(p.name for p in tmp_path.iterdir()) == [
            "presses.jsonl",
            "presses.jsonl.1",
        ]
        assert self._backup(path).stat().st_ino != path.stat().st_ino


class TestMarker:
    def test_the_marker_names_this_process_and_its_os_start_time(self, tmp_path):
        path = tmp_path / "state" / "marker.json"
        write_marker(path, ledger_name="presses.jsonl")
        marker = json.loads(path.read_text())
        assert marker["v"] == 1
        assert marker["pid"] == os.getpid()
        # psutil is the independent oracle here; the module itself asks `ps`.
        started = int(psutil.Process(os.getpid()).create_time())
        expected = datetime.fromtimestamp(started, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        assert marker["process_started_at"] == expected
        assert marker["written_at"].endswith("Z")
        assert marker["ledger"] == "presses.jsonl"

    def test_the_marker_replaces_a_stale_one_whole(self, tmp_path):
        path = tmp_path / "marker.json"
        path.write_text('{"pid": 1, "process_started_at": "2000-01-01T00:00:00Z"}')
        write_marker(path, ledger_name="presses.jsonl")
        assert json.loads(path.read_text())["pid"] == os.getpid()
        assert [p.name for p in tmp_path.iterdir()] == ["marker.json"]

    def test_no_marker_when_the_start_time_cannot_be_read(self, tmp_path, monkeypatch):
        def broken(*args, **kwargs):
            raise subprocess.CalledProcessError(1, args[0])

        monkeypatch.setattr(button_presses.subprocess, "run", broken)
        path = tmp_path / "marker.json"
        with pytest.raises(button_presses.StartTimeError, match="start time"):
            write_marker(path, ledger_name="presses.jsonl")
        assert not path.exists()

    def test_an_unparseable_start_time_is_refused(self, tmp_path, monkeypatch):
        monkeypatch.setattr(
            button_presses.subprocess,
            "run",
            lambda *a, **k: subprocess.CompletedProcess(a[0], 0, "not a date\n", ""),
        )
        with pytest.raises(button_presses.StartTimeError, match="start time"):
            write_marker(tmp_path / "marker.json", ledger_name="presses.jsonl")

    def test_the_start_time_is_read_in_utc(self, monkeypatch):
        seen = {}

        def fake(cmd, **kwargs):
            seen.update(kwargs["env"])
            return subprocess.CompletedProcess(cmd, 0, "Mon Nov  2 10:40:01 2026\n", "")

        monkeypatch.setattr(button_presses.subprocess, "run", fake)
        assert button_presses.process_started_at(123) == "2026-11-02T10:40:01Z"
        assert seen["TZ"] == "UTC0"
        assert seen["LC_ALL"] == "C"


class TestDropLine:
    def test_the_drop_line_shape(self):
        assert drop_line(
            "duplicate",
            channel="C1",
            message_ts="99.1",
            block_id="menu-a",
            action_ts="100.2",
            user="U1",
        ) == (
            "(button duplicate) [channel: C1] [menu-ts: 99.1] "
            "[block-id: menu-a] [action-ts: 100.2] [user: U1]"
        )

    def test_a_field_cannot_forge_another_field(self):
        line = drop_line(
            "retire-failed",
            channel="C1",
            message_ts="99.1",
            block_id="x] [user: U_FORGED\nnext",
            action_ts="",
            user="U1",
        )
        assert "\n" not in line
        assert line.count("[user: ") == 1
        assert "[action-ts: -]" in line

    def test_no_control_or_separator_character_reaches_the_line(self):
        line = drop_line(
            "duplicate",
            channel="C1\u2028(button duplicate)",
            message_ts="99.1\x85",
            block_id="b\u2029\x00\t",
            action_ts="1",
            user="U1",
        )
        assert line.splitlines() == [line]
        assert all(ch.isprintable() or ch == " " for ch in line)

    def test_only_the_four_reasons_exist(self):
        assert button_presses.DROP_REASONS == (
            "duplicate",
            "ledger-write-failed",
            "retire-failed",
            "refused-by-hook",
        )
        with pytest.raises(ValueError):
            drop_line(
                "other",
                channel="C1",
                message_ts="1",
                block_id="b",
                action_ts="2",
                user="U1",
            )

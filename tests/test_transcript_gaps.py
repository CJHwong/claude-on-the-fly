"""Gap tests for transcript.py: over-long trailing line, non-object messages."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from claude_on_the_fly import transcript


def test_an_overlong_last_line_without_a_newline_is_dropped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(transcript, "_MAX_LINE_BYTES", 16)
    path = tmp_path / "log.jsonl"
    # A good record, then a line far past the cap that ends at EOF with no
    # newline, so draining it runs into the end of the file.
    path.write_bytes(b'{"ok": 1}\n' + b'{"pad": "' + b"x" * 100)

    assert list(transcript._iter_jsonl(path)) == [{"ok": 1}]


def test_an_overlong_line_is_skipped_and_the_next_record_still_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(transcript, "_MAX_LINE_BYTES", 16)
    path = tmp_path / "log.jsonl"
    path.write_bytes(b'{"pad": "' + b"x" * 100 + b'"}\n{"after": 2}\n')

    assert list(transcript._iter_jsonl(path)) == [{"after": 2}]


def test_extract_claude_skips_records_whose_message_is_not_an_object(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    session = tmp_path / "abc.jsonl"
    session.write_text(
        "\n".join(
            [
                json.dumps({"type": "user", "message": "a bare string"}),
                json.dumps({"type": "assistant", "message": ["not", "a", "dict"]}),
                json.dumps({"type": "user"}),
                json.dumps(
                    {"type": "user", "message": {"role": "user", "content": "real"}}
                ),
            ]
        )
        + "\n"
    )
    monkeypatch.setattr(transcript, "claude_session_dir", lambda workspace: tmp_path)

    turns = transcript.extract_claude(tmp_path / "workspace", "abc")

    assert turns is not None
    assert [(t.role, t.text) for t in turns] == [("user", "real")]

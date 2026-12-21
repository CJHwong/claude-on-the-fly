"""claude_on_the_fly.audit on codex rollouts.

Codex in code mode records each step as a JavaScript cell (`custom_tool_call`
named `exec`) that calls `tools.exec_command({cmd: ...})`. Only a `cmd` written
as a plain string literal can be replayed without running the script; the rest
is counted as not replayed, so a report never looks cleaner than the history.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

from claude_on_the_fly import audit, commands


def _tool(**fields):
    return commands._tool_from_entry({"name": "gh", **fields})


def _grants(home: Path) -> dict:
    return {"opaque": [home], "read_write": [home / "ws"]}


def _meta(cwd: Path) -> str:
    return json.dumps({"type": "session_meta", "payload": {"id": "s", "cwd": str(cwd)}})


def _cell(script: str) -> str:
    return json.dumps(
        {
            "type": "response_item",
            "payload": {"type": "custom_tool_call", "name": "exec", "input": script},
        }
    )


@pytest.fixture(autouse=True)
def _restore_audit_environment(monkeypatch):
    """`audit.main` writes COTF_DATA_DIR and COTF_SANDBOX into `os.environ`.
    Recording both here lets monkeypatch remove them after each test; a leaked
    COTF_DATA_DIR changes which branch every later test takes."""
    monkeypatch.setenv("COTF_DATA_DIR", "unset")
    monkeypatch.setenv("COTF_SANDBOX", "unset")


def _rollout(directory: Path, *lines: str, name: str = "rollout-a.jsonl") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    path.write_text("\n".join(lines))
    return path


# --- reading cmd out of a code-mode cell ---


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ('await tools.exec_command({cmd: "gh pr list"})', "gh pr list"),
        (
            "await tools.exec_command({ cmd: 'gh pr list', yield_time_ms: 10 })",
            "gh pr list",
        ),
        ("await tools.exec_command({cmd: `gh pr list`})", "gh pr list"),
        ('await tools.exec_command({"cmd": "echo \\"a b\\"\\n"})', 'echo "a b"\n'),
        ("tools.exec_command({cmd: 'it\\'s'})", "it's"),
        ("tools.exec_command({cmd: 'caf\\u00e9'})", "caf\u00e9"),
        ('tools.exec_command({max_output_tokens: 9, cmd: "ls"})', "ls"),
    ],
)
def test_a_literal_cmd_is_read(script, expected):
    assert [call.command for call in audit.exec_commands(script)] == [expected]


@pytest.mark.parametrize(
    "script",
    [
        "const c = 'ls'; await tools.exec_command({cmd: c})",
        "await tools.exec_command({cmd: `gh pr view ${n}`})",
        'await tools.exec_command({cmd: "gh pr view " + n})',
        'await tools.exec_command({cmd: "ls".trim()})',
        "const cmd = 'ls'; await tools.exec_command({cmd})",
        "await tools.exec_command({...options})",
        "await tools.exec_command(options)",
    ],
)
def test_a_cmd_that_is_not_a_literal_is_not_replayed(script):
    assert [call.command for call in audit.exec_commands(script)] == [None]


def test_every_call_in_a_cell_is_read_and_a_key_inside_a_string_is_ignored():
    script = (
        'const a = await tools.exec_command({workdir: "x cmd: y", cmd: "ls"});\n'
        "const b = await tools.exec_command({cmd: 'gh pr list', workdir: '/srv'});\n"
        "await tools.write_stdin({session_id: 1, chars: 'q'});"
    )
    calls = audit.exec_commands(script)
    assert [(c.command, c.workdir) for c in calls] == [
        ("ls", "x cmd: y"),
        ("gh pr list", "/srv"),
    ]


def test_a_dynamic_workdir_is_not_replayed():
    """A workdir built at run time moves where the command's relative paths
    land, so judging the literal cmd from the session directory would
    judge a different command. The whole call is not replayed."""
    (call,) = audit.exec_commands("tools.exec_command({cmd: 'ls', workdir: dir})")
    assert call.command is None
    assert call.workdir is None


@pytest.mark.parametrize(
    "script",
    ["tools.exec_command({cmd: 'ls'", "tools.exec_command({cmd: 'ls})"],
)
def test_an_unclosed_cell_or_string_is_not_replayed(script):
    assert [c.command for c in audit.exec_commands(script)] == [None]


# The lexer reads code position only, and marks rather than guesses: every
# shape below either spells a call the audit cannot read exactly (counted
# once as not replayed) or spells no call at all (inside a string,
# template, comment or regex literal).


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        # Escapes decode exactly, in values and in keys alike.
        (r"tools.exec_command({cmd: '\x67h pr list'})", ["gh pr list"]),
        (r"tools.exec_command({cmd: '\u{67}h pr list'})", ["gh pr list"]),
        (r"tools.exec_command({cmd: 'echo \ud83d\ude00'})", ["echo \U0001f600"]),
        (r"tools.exec_command({'cm\u0064': 'ls'})", ["ls"]),
        (r"tools.exec_command({cm\u0064: 'ls'})", ["ls"]),
        ("tools.exec_command({cmd: 'gh \\\npr list'})", ["gh pr list"]),
        ("tools.exec_command({cmd: 'gh \\\r\npr list'})", ["gh pr list"]),
        ("tools.exec_command({cmd: `gh\r\npr list`})", ["gh\npr list"]),
        (r"tools.exec_command({cmd: `echo \${HOME}`})", ["echo ${HOME}"]),
        # A nested cmd is not this call's, wherever it sits.
        ("tools.exec_command({opts: {cmd: 'rm'}, cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({cmd: 'ls', opts: {cmd: 'rm'}})", ["ls"]),
        ("tools.exec_command({opts: {cmd: 'ls'}})", [None]),
        # Other fields may be methods/accessors; only cmd/workdir may not.
        ("tools.exec_command({get x() { return 1; }, cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({async x() {}, cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({1: 'x', cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({x: 1, x: 2, cmd: 'ls'})", ["ls"]),
        # Division is not a regex, and a regex is not a call.
        ("const q = x / 2 / y; tools.exec_command({cmd: 'ls'})", ["ls"]),
        ("if (/exec_command/.test(s)) tools.exec_command({cmd: 'ls'})", ["ls"]),
        ("const r = /tools\\.exec_command\\(\\{cmd:'ls'\\}\\)/;", []),
        # Fake calls in data positions spell no call.
        ("const s = \"tools.exec_command({cmd: 'ls'})\";", []),
        ("const s = `tools.exec_command({cmd: 'ls'})`;", []),
        (
            "// tools.exec_command({cmd: 'ls'})\ntools.exec_command({cmd: 'pwd'})",
            ["pwd"],
        ),
        (
            "/* tools.exec_command({cmd: 'ls'}) */ tools.exec_command({cmd: 'pwd'})",
            ["pwd"],
        ),
        ("await tools.write_stdin({session_id: 1, chars: 'q'});", []),
        # Real rollout shapes keep reading: extra literal fields, a
        # trailing comma, parallel calls, an interpolated note field.
        (
            'const r = await tools.exec_command({cmd: "git status",'
            ' workdir: "/repo", yield_time_ms: 30000,'
            " max_output_tokens: 4000}); text(r.output);",
            ["git status"],
        ),
        ("tools.exec_command({cmd: 'ls',});", ["ls"]),
        (
            "await Promise.all([tools.exec_command({cmd: 'a'}),"
            " tools.exec_command({cmd: 'b'})]);",
            ["a", "b"],
        ),
        ("tools.exec_command({cmd: 'ls', note: `hi ${name}`})", ["ls"]),
        ("const re = /}/g; tools.exec_command({cmd: 'ls'});", ["ls"]),
        (
            "const o = {a: 1}; const y = o.a / 2; tools.exec_command({cmd: 'ls'});",
            ["ls"],
        ),
        # Lexer edges: hashbang, trailing comment/space, regex in statement
        # position (start, after a keyword, a block, a control paren), a
        # character class, an exponent, a class body, other-field shapes.
        ("#!/usr/bin/env node\ntools.exec_command({cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({cmd: 'ls'}) // tail", ["ls"]),
        ("tools.exec_command({cmd: 'ls'}) ", ["ls"]),
        ("/exec_command/.test(s); tools.exec_command({cmd: 'ls'})", ["ls"]),
        (
            "function f() { return /exec_command/; } tools.exec_command({cmd: 'ls'})",
            ["ls"],
        ),
        ("if (x) {} /exec_command/.test(s); tools.exec_command({cmd: 'ls'})", ["ls"]),
        ("if (x) /exec_command/.test(s); tools.exec_command({cmd: 'ls'})", ["ls"]),
        ("const re = /[/]/; tools.exec_command({cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({cmd: 'ls', timeout: 1e+3})", ["ls"]),
        ("class A { m() { tools.exec_command({cmd: 'ls'}); } }", ["ls"]),
        ("tools.exec_command({async *x() {}, cmd: 'ls'})", ["ls"]),
        ("tools.exec_command({x, cmd: 'ls'})", ["ls"]),
        (r"tools.exec_command({cmd: 'a\0b'})", ["a\x00b"]),
        ("{ tools.exec_command({cmd: 'ls'}); }", ["ls"]),
        ("const y = a[0] / 2; tools.exec_command({cmd: 'ls'})", ["ls"]),
        # A keyword-named property is a value, so `/` after it divides. Read
        # as a regex, the span to the next `/` hid a real call.
        ("const r = obj.in / 2; tools.exec_command({cmd: 'ls'}); r / 3", ["ls"]),
        ("x.return / 2; tools.exec_command({cmd: 'ls'}); y / 3", ["ls"]),
        ("x?.of / 2; tools.exec_command({cmd: 'ls'}); y / 3", ["ls"]),
        ("x.typeof / 2; tools.exec_command({cmd: 'ls'}); y / 3", ["ls"]),
        # A raw U+2028/U+2029 is legal inside a string (ES2019).
        ("const s = 'a\u2028b\u2029c'; tools.exec_command({cmd: 'ls'})", ["ls"]),
    ],
)
def test_the_lexer_reads_code_position_only(script, expected):
    assert [c.command for c in audit.exec_commands(script)] == expected


@pytest.mark.parametrize(
    "script",
    [
        # Duplicate cmd/workdir, in either order, quoted or escaped: the
        # later value wins at run time, so neither reading is the call.
        "tools.exec_command({cmd: 'ls', cmd: 'pwd'})",
        "tools.exec_command({workdir: '/a', cmd: 'ls', workdir: '/b'})",
        "tools.exec_command({'cmd': 'ls', cmd: 'pwd'})",
        r"tools.exec_command({'cm\u0064': 'ls', cmd: 'pwd'})",
        # A spread or computed key can carry or override cmd/workdir.
        "tools.exec_command({...options, cmd: 'ls'})",
        "tools.exec_command({cmd: 'ls', ...options})",
        "tools.exec_command({['cmd']: 'ls'})",
        "tools.exec_command({[key]: 'ls', cmd: 'pwd'})",
        # Accessor/method/shorthand in place of a literal value.
        "tools.exec_command({get cmd() { return 'ls'; }})",
        "tools.exec_command({set cmd(v) {}, workdir: '/a'})",
        "tools.exec_command({cmd() { return 'ls'; }})",
        "tools.exec_command({async cmd() { return 'ls'; }})",
        "tools.exec_command({*cmd() { yield 'ls'; }})",
        "tools.exec_command({cmd: 'ls', workdir})",
        # Escapes that cannot be read exactly.
        r"tools.exec_command({cmd: '\x6gh'})",
        r"tools.exec_command({cmd: '\u12'})",
        r"tools.exec_command({cmd: '\u{110000}'})",
        r"tools.exec_command({cmd: '\ud83d'})",
        r"tools.exec_command({cmd: '\ude00'})",
        r"tools.exec_command({cmd: '\147h'})",
        # A dynamic or duplicated workdir refuses the whole call.
        "tools.exec_command({cmd: 'ls', workdir: `/${dir}`})",
        "tools.exec_command({cmd: 'ls', workdir: '/a', workdir: '/a'})",
        # Other namings of the tool.
        "mytools.exec_command({cmd: 'ls'})",
        "x.tools.exec_command({cmd: 'ls'})",
        "tools?.exec_command({cmd: 'ls'})",
        "tools['exec_command']({cmd: 'ls'})",
        "tools[`exec_command`]({cmd: 'ls'})",
        "exec_command({cmd: 'ls'})",
        "const run = tools.exec_command;",
        "const {exec_command: run} = tools; run({cmd: 'ls'})",
        # A call inside a template interpolation is not evaluated.
        "`${tools.exec_command({cmd: 'ls'})}`",
        # Argument shapes that are not one plain object.
        "tools.exec_command()",
        "tools.exec_command({cmd: 'ls'}, extra)",
        "tools.exec_command('ls')",
        # Malformed cells and field grammar the lexer/parser refuse.
        r"tools.exec_command({cmd: '\u{}'})",
        r"tools.exec_command({cmd: '\ud83d\u12'})",
        r"tools.exec_command({cmd: '\ud83d\u0041'})",
        "`${x",
        "const x = \\;",
        "} /re/.test(s)",
        "`${'unterminated}`",
        "const r = /abc\ndef/;",
        r"tools.exec\u12command({cmd: 'ls'})",
        'x["exec_command"]({cmd: "ls"})',
        "tools.exec_command({cmd: 'ls'], workdir: '/a'})",
        "tools.exec_command({x() { return 1; })",
        "tools.exec_command({x()})",
        "tools.exec_command({cmd: ['ls', workdir: '/a'})",
        "tools.exec_command({x() 1, cmd: 'ls'})",
        "tools.exec_command({*})",
        "tools.exec_command({, cmd: 'ls'})",
        "tools.exec_command({`cmd`: 'ls'})",
        r"tools.exec_command({'\u12': 'x', cmd: 'ls'})",
        "tools.exec_command({*x: 1, cmd: 'ls'})",
        "tools.exec_command({cmd: ('ls', workdir: '/a'})",
        "tools.exec_command({cmd = 'ls'})",
        "tools.exec_command({x() {} cmd: 'ls'})",
    ],
)
def test_a_shape_that_cannot_be_read_exactly_is_not_replayed(script):
    assert [c.command for c in audit.exec_commands(script)] == [None]


@pytest.mark.parametrize(
    "script",
    [
        # A call nested in another call's argument refuses both: the inner
        # is not read in place, and the outer argument is not plain.
        "tools.exec_command({cmd: 'ls', other: tools.exec_command({cmd: 'pwd'})})",
        "tools.exec_command({cmd: tools.exec_command({cmd: 'ls'})})",
        "tools.exec_command({cmd: `x${tools.exec_command({cmd: 'ls'})}`})",
    ],
)
def test_a_nested_call_refuses_both_calls(script):
    assert [c.command for c in audit.exec_commands(script)] == [None, None]


@pytest.mark.parametrize(
    ("script", "expected"),
    [
        # An unreadable tail counts once; calls before it still read.
        ("tools.exec_command({cmd: 'ls'}); const s = 'unterminated", ["ls", None]),
        ("const s = 'a\nb'; tools.exec_command({cmd: 'ls'})", [None]),
        ("/* unterminated", [None]),
        ("const r = /unterminated", [None]),
        ("const s = `unterminated ${x}", [None]),
        (r"const s = '\u12'; tools.exec_command({cmd: 'ls'})", ["ls"]),
        # `of`, `yield` and `await` are keywords or plain names by context.
        # Either reading of the `/` after one can hide a call, so the rest of
        # the cell is unreadable rather than guessed.
        (
            "let of = 4; const r = of / 2; tools.exec_command({cmd: 'ls'}); r / 3",
            [None],
        ),
        ("for (x of /'/) tools.exec_command({cmd: 'ls'})", [None]),
        ("const r = yield / 2; tools.exec_command({cmd: 'ls'}); r / 3", [None]),
        ("const r = await / 2; tools.exec_command({cmd: 'ls'}); r / 3", [None]),
    ],
)
def test_an_unreadable_tail_is_counted_once(script, expected):
    assert [c.command for c in audit.exec_commands(script)] == expected


def test_unescape_refuses_a_trailing_backslash():
    # The lexer never hands over such a body (the backslash would escape
    # the closing quote), but the decoder refuses rather than guesses.
    assert audit._unescape_js("abc\\", "'") is None


# --- replaying a rollout ---


def test_a_codex_rollout_is_tallied(tmp_path):
    home = tmp_path / "home"
    ws = home / "ws"
    ws.mkdir(parents=True)
    rollout = _rollout(
        tmp_path / "sessions",
        _meta(ws),
        _cell("await tools.exec_command({cmd: 'gh pr list; gh pr create'})"),
        _cell(f"await tools.exec_command({{cmd: 'echo x > {home}/out.md'}})"),
        _cell("await tools.exec_command({cmd: c})"),
        "not json",
    )
    tally = audit.Tally()
    first = audit.replay(
        rollout,
        {"gh": _tool(allow=["pr list"])},
        lambda _cwd: _grants(home),
        tally,
        home=home,
    )
    assert first == ws
    assert tally.calls["gh"] == {"bare": 2}
    assert tally.refused["gh"] == {"not allowlisted: pr create": 1}
    assert tally.blocked_writes == {"~/out.md": 1}
    assert tally.not_replayed == {"codex cmd is not a string literal": 1}


def test_a_relative_workdir_is_resolved_against_the_session(tmp_path):
    home = tmp_path / "home"
    ws = home / "ws"
    (ws / "sub").mkdir(parents=True)
    rollout = _rollout(
        tmp_path / "s",
        _meta(ws),
        _cell("tools.exec_command({cmd: 'echo x > a.md', workdir: 'sub'})"),
        _cell("tools.exec_command({cmd: 'echo x > b.md', workdir: '/elsewhere'})"),
    )
    tally = audit.Tally()
    audit.replay(rollout, {}, lambda _cwd: _grants(home), tally, home=home)
    assert tally.blocked_writes == {"/elsewhere/b.md": 1}


def test_a_turn_context_moves_the_session_directory(tmp_path):
    home = tmp_path / "home"
    (home / "ws").mkdir(parents=True)
    turn = json.dumps({"type": "turn_context", "payload": {"cwd": str(home / "other")}})
    rollout = _rollout(
        tmp_path / "s",
        _meta(home / "ws"),
        turn,
        _cell("tools.exec_command({cmd: 'echo x > a.md'})"),
    )
    tally = audit.Tally()
    audit.replay(rollout, {}, lambda _cwd: _grants(home), tally, home=home)
    assert tally.blocked_writes == {"~/other/a.md": 1}


@pytest.mark.parametrize(
    "payload",
    [
        {
            "type": "function_call",
            "name": "exec_command",
            "arguments": json.dumps({"cmd": "gh pr create"}),
        },
        {
            "type": "function_call",
            "name": "shell",
            "arguments": json.dumps({"command": ["gh", "pr", "create"]}),
        },
        {"type": "local_shell_call", "action": {"command": ["gh", "pr", "create"]}},
    ],
)
def test_the_older_codex_call_shapes_are_replayed(tmp_path, payload):
    home = tmp_path / "home"
    (home / "ws").mkdir(parents=True)
    line = json.dumps({"type": "response_item", "payload": payload})
    rollout = _rollout(tmp_path / "s", _meta(home / "ws"), line)
    tally = audit.Tally()
    audit.replay(
        rollout,
        {"gh": _tool(allow=["pr list"])},
        lambda _c: _grants(home),
        tally,
        home=home,
    )
    assert tally.refused["gh"] == {"not allowlisted: pr create": 1}


def test_an_unreadable_older_call_is_not_replayed(tmp_path):
    home = tmp_path / "home"
    (home / "ws").mkdir(parents=True)
    bad = json.dumps(
        {
            "type": "response_item",
            "payload": {"type": "function_call", "name": "shell", "arguments": "{oops"},
        }
    )
    rollout = _rollout(tmp_path / "s", _meta(home / "ws"), bad)
    tally = audit.Tally()
    audit.replay(rollout, {}, lambda _c: _grants(home), tally, home=home)
    assert tally.not_replayed == {"codex call arguments are not readable": 1}


def test_a_rollout_with_no_calls_reports_no_directory(tmp_path):
    rollout = _rollout(tmp_path / "s", _meta(tmp_path / "ws"))
    assert (
        audit.replay(rollout, {}, lambda _c: {}, audit.Tally(), home=tmp_path) is None
    )


# --- per-workspace view ---


@pytest.mark.parametrize(
    ("relative", "expected"),
    [
        ("workspaces/slack/channel/C1/1797.1", "slack/channel/C1"),
        ("workspaces/slack/dm/U1", "slack/dm/U1"),
        ("workspaces/cron/__runs/abc", "cron/__runs"),
        ("workspaces/cron", "cron"),
    ],
)
def test_a_workspace_is_labelled_by_its_chat_or_job(tmp_path, relative, expected):
    assert audit.workspace_label(tmp_path / relative, tmp_path, tmp_path) == expected


def test_a_directory_outside_the_workspaces_is_labelled_from_home(tmp_path):
    home = tmp_path / "home"
    assert (
        audit.workspace_label(home / "repo" / "x", tmp_path / "data", home) == "~/repo"
    )
    assert audit.workspace_label(None, tmp_path, home) == "unknown"
    assert audit.workspace_label(Path("/srv/a/b"), tmp_path, home) == "/srv/a"


def test_tallies_merge():
    first, second = audit.Tally(), audit.Tally()
    first.calls["gh"]["bare"] = 1
    second.calls["gh"]["bare"] = 2
    second.refused["gh"]["x"] = 1
    second.blocked_writes["~/a"] = 1
    second.blocked_reads["~/b"] = 1
    second.not_replayed["r"] = 1
    first.merge(second)
    assert first.calls["gh"] == {"bare": 3}
    assert first.refused["gh"] == {"x": 1}
    assert (first.blocked_writes, first.blocked_reads, first.not_replayed) == (
        {"~/a": 1},
        {"~/b": 1},
        {"r": 1},
    )


def test_the_report_lists_each_workspace_and_what_was_not_replayed():
    clean, risky = audit.Tally(), audit.Tally()
    clean.calls["gh"]["bare"] = 4
    risky.calls["gh"]["bare"] = 2
    risky.refused["gh"]["x"] = 1
    risky.blocked_writes["~/a"] = 2
    risky.not_replayed["codex cmd is not a string literal"] = 3
    total = audit.Tally()
    total.merge(clean)
    total.merge(risky)
    report = audit.render(
        total,
        transcripts=2,
        workspaces={"slack/dm/U1": clean, "slack/channel/C1": risky},
    )
    assert "| slack/channel/C1 | 2 | 1 | 2 | 0 | 3 |" in report
    assert "| slack/dm/U1 | 4 | 0 | 0 | 0 | 0 |" in report
    assert "| codex cmd is not a string literal | 3 |" in report
    # Riskiest first, so the channels to fix before jailing lead the table.
    assert report.index("slack/channel/C1") < report.index("slack/dm/U1")


# --- the command line ---


def _main_env(monkeypatch, tmp_path):
    # setenv, not delenv: only setenv records "absent" and undoes what main() writes.
    monkeypatch.setenv("COTF_DATA_DIR", "unset")
    monkeypatch.setenv("COTF_SANDBOX", "env")
    data = tmp_path / "data"
    data.mkdir()
    (data / "config.yaml").write_text("")
    from claude_on_the_fly import sandbox

    monkeypatch.setattr(sandbox, "_linux_grants", lambda _ws, **_kw: {})
    return data


def test_main_reads_codex_sessions_by_default(monkeypatch, tmp_path, capsys):
    data = _main_env(monkeypatch, tmp_path)
    home = tmp_path / "home"
    ws = data / "workspaces" / "slack" / "dm" / "U1"
    ws.mkdir(parents=True)
    _rollout(home / ".codex" / "sessions" / "2026" / "12", _meta(ws))
    (home / ".claude" / "projects" / "p").mkdir(parents=True)
    (home / ".claude" / "projects" / "p" / "one.jsonl").write_text("")
    assert audit.main(["--data-dir", str(data), "--home", str(home)]) == 0
    report = capsys.readouterr().out
    assert "2 transcripts" in report


def test_main_groups_by_workspace_and_skips_old_files(monkeypatch, tmp_path, capsys):
    data = _main_env(monkeypatch, tmp_path)
    home = tmp_path / "home"
    ws = data / "workspaces" / "slack" / "channel" / "C1"
    ws.mkdir(parents=True)
    cell = _cell("tools.exec_command({cmd: 'echo x > /etc/out'})")
    sessions = tmp_path / "sessions"
    _rollout(sessions, _meta(ws), cell, name="rollout-new.jsonl")
    old = _rollout(sessions, _meta(ws), cell, name="rollout-old.jsonl")
    stale = time.time() - 30 * 86400
    os.utime(old, (stale, stale))
    audit.main(
        ["--data-dir", str(data), "--home", str(home), "--since", "14", str(sessions)]
    )
    report = capsys.readouterr().out
    assert "1 transcripts" in report
    assert "| slack/channel/C1 | 0 | 0 | 1 | 0 | 0 |" in report


# --- hidden dotenv files ---


def test_any_dotenv_file_counts_as_hidden():
    """The audit models the macOS rule: `.env*` is hidden by name wherever it is."""
    grants = {"read_write": [Path("/w")]}
    assert not audit.readable(Path("/w/.env"), grants)
    assert not audit.readable(Path("/w/app/.env.local"), grants)
    assert audit.readable(Path("/w/.envrc.md"), grants) is False
    assert audit.readable(Path("/w/env.txt"), grants)


def test_main_runs_when_an_extra_path_holds_too_many_dotenvs(
    operator_settings, tmp_path, capsys, monkeypatch
):
    """The Linux jail refuses such a grant rather than hide part of it. The audit
    must still judge the history, so it skips that search and hides by name."""
    monkeypatch.setenv("COTF_DATA_DIR", "unset")
    monkeypatch.setenv("COTF_SANDBOX", "env")
    home = tmp_path / "home"
    repo = home / "repo"
    for index in range(70):
        (repo / f"d{index}").mkdir(parents=True)
        (repo / f"d{index}" / ".env").write_text("X=1")
    operator_settings.write_text(f"sandbox:\n  extra_paths: [{repo}]\n")
    data = operator_settings.parent
    ws = data / "workspaces" / "slack" / "dm" / "U1"
    ws.mkdir(parents=True)
    cell = _cell("tools.exec_command({cmd: 'echo x > out.md'})")
    sessions = tmp_path / "sessions"
    _rollout(sessions, _meta(ws), cell)
    assert (
        audit.main(["--data-dir", str(data), "--home", str(home), str(sessions)]) == 0
    )
    report = capsys.readouterr().out
    assert "1 transcripts" in report
    assert "`.env*` files are counted as hidden" in report


def test_a_directory_the_jail_refuses_is_not_replayed_and_the_run_goes_on(tmp_path):
    from claude_on_the_fly import sandbox

    home = tmp_path / "home"
    (home / "big").mkdir(parents=True)
    (home / "ws").mkdir()
    rollout_big = _rollout(
        tmp_path / "s", _meta(home / "big"), _cell("tools.exec_command({cmd: 'ls'})")
    )
    rollout_ok = _rollout(
        tmp_path / "s",
        _meta(home / "ws"),
        _cell(f"tools.exec_command({{cmd: 'echo x > {home}/out.md'}})"),
        name="rollout-b.jsonl",
    )

    def grants(cwd):
        if cwd.name == "big":
            raise sandbox.SandboxBoundaryError("too many directories")
        return _grants(home)

    tally = audit.Tally()
    for rollout in (rollout_big, rollout_ok):
        audit.replay(rollout, {}, grants, tally, home=home)
    assert tally.not_replayed == {"the jail refuses this directory": 1}
    assert tally.blocked_writes == {"~/out.md": 1}


def test_the_jail_is_built_from_the_session_workspace_not_each_workdir(tmp_path):
    """A codex turn runs in one jail, built for its workspace. `workdir` only
    moves where a relative path lands; it must not build a jail of its own."""
    home = tmp_path / "home"
    ws = home / "ws"
    (ws / "sub").mkdir(parents=True)
    rollout = _rollout(
        tmp_path / "s",
        _meta(ws),
        _cell(f"tools.exec_command({{cmd: 'echo x > a.md', workdir: '{home}/repo'}})"),
        _cell("tools.exec_command({cmd: 'echo x > b.md', workdir: 'sub'})"),
    )
    built: list[Path] = []

    def grants(cwd):
        built.append(cwd)
        return {"read_write": [ws]}

    tally = audit.Tally()
    first = audit.replay(rollout, {}, grants, tally, home=home)
    assert built == [ws, ws]
    assert first == ws
    assert tally.blocked_writes == {"~/repo/a.md": 1}


def test_a_refused_workspace_is_walked_once():
    """The refusal costs a walk of thousands of directories; one session can
    make hundreds of calls in the same refused workspace."""
    from claude_on_the_fly import sandbox

    walks: list[Path] = []

    def build(cwd):
        walks.append(cwd)
        raise sandbox.SandboxBoundaryError("too many directories")

    grants_for = audit.memoized_grants(build)
    for _ in range(3):
        with pytest.raises(sandbox.SandboxBoundaryError):
            grants_for(Path("/big"))
    assert walks == [Path("/big")]


def test_memoized_grants_builds_each_workspace_once():
    walks: list[Path] = []

    def build(cwd):
        walks.append(cwd)
        return {"read_write": [cwd]}

    grants_for = audit.memoized_grants(build)
    assert (
        grants_for(Path("/a")) == grants_for(Path("/a")) == {"read_write": [Path("/a")]}
    )
    grants_for(Path("/b"))
    assert walks == [Path("/a"), Path("/b")]


def test_main_does_not_warn_about_the_sandbox_mode_it_sets_itself(
    operator_settings, tmp_path, caplog, monkeypatch
):
    """The audit sets COTF_SANDBOX to judge as if jailed. The settings layer must
    not then tell the operator to move a variable they never set."""
    from claude_on_the_fly import settings

    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    monkeypatch.setattr(settings, "_LEGACY_WARNED", set())
    data = operator_settings.parent
    sessions = tmp_path / "sessions"
    workspace = data / "workspaces" / "slack" / "dm" / "U1"
    workspace.mkdir(parents=True)
    _rollout(sessions, _meta(workspace), _cell("tools.exec_command({cmd: 'ls'})"))
    with caplog.at_level("WARNING"):
        assert audit.main(["--data-dir", str(data), str(sessions)]) == 0
    assert "COTF_SANDBOX is set in the environment" not in caplog.text


def test_a_raw_line_separator_in_a_record_does_not_hide_its_call(tmp_path):
    # JSON allows U+2028 unescaped. Split there, the record failed to parse
    # and was skipped, so its call never reached the audit.
    home = tmp_path / "home"
    ws = home / "ws"
    ws.mkdir(parents=True)
    cell = json.dumps(
        {
            "type": "response_item",
            "payload": {
                "type": "custom_tool_call",
                "name": "exec",
                "input": "// note\u2028\nawait tools.exec_command({cmd: 'gh pr create'})",
            },
        },
        ensure_ascii=False,
    )
    rollout = _rollout(tmp_path / "sessions", _meta(ws), cell)
    tally = audit.Tally()
    audit.replay(
        rollout,
        {"gh": _tool(allow=["pr list"])},
        lambda _cwd: _grants(home),
        tally,
        home=home,
    )
    assert tally.refused["gh"] == {"not allowlisted: pr create": 1}

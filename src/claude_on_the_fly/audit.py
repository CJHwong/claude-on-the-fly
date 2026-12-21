"""Replay past tool calls against a config, as if the agent ran under the jail.

    python -m claude_on_the_fly.audit --data-dir DIR [TRANSCRIPT_OR_DIR ...]

Reads claude transcripts (`*.jsonl`, default `~/.claude/projects`) and codex rollouts
(`rollout-*.jsonl`, default `~/.codex/sessions`) and judges every recorded call
against the `config.yaml` in DIR with `sandbox.mode: jail` forced:

- each brokered tool call, by the broker's own checks, and whether it reached the
  shim at all (a bare name) or bypassed it (a path, or a variable holding one);
- each file write (Write, Edit, a `>` redirect) against the jail's write grants;
- each file read (Read) against the jail's read grants.

Run it with the Python that has cotf installed, so the policy judged is the one
that ships. The counts are what the history did, not what an agent will do next:
a refusal the agent never hit before can still happen.

A codex command is replayed only when its `cmd` is a plain string literal; one built
at run time is counted under "Not replayed", so the report never looks cleaner than
the history it read.
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import re
import shlex
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# sandbox.LinuxGrants (a TypedDict) satisfies this read-only shape.
Grants = Mapping[str, Any]

_CONTROL = {";", "&&", "||", "|", "|&", "&", "(", ")", ";;", "{", "}"}
_WRITE_REDIRECTS = {">", ">>", "&>", "&>>", ">|"}
_INPUT_REDIRECTS = {"<", "<<", "<<<", "<&", ">&"}
# Words that run the next word as the command. `timeout` also takes a duration.
_WRAPPERS = {"env", "command", "exec", "nohup", "time", "sudo", "nice"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")
_ASSIGNMENTS = re.compile(
    r"(?:^|[\s;&|])([A-Za-z_][A-Za-z0-9_]*)=(\"[^\"]*\"|'[^']*'|[^\s;&|]+)"
)
_DEFAULT_EXPANSION = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*:?-([^}]*)\}")
_FILE_WRITERS = {
    "Write": "file_path",
    "Edit": "file_path",
    "NotebookEdit": "notebook_path",
}


@dataclass
class Command:
    """One simple command: its words, and where its output redirects write."""

    argv: list[str]
    writes: list[str] = field(default_factory=list)


@dataclass
class Tally:
    calls: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    refused: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    blocked_writes: Counter[str] = field(default_factory=Counter)
    blocked_reads: Counter[str] = field(default_factory=Counter)
    not_replayed: Counter[str] = field(default_factory=Counter)

    def merge(self, other: Tally) -> None:
        for name, kinds in other.calls.items():
            self.calls[name].update(kinds)
        for name, reasons in other.refused.items():
            self.refused[name].update(reasons)
        for mine, theirs in (
            (self.blocked_writes, other.blocked_writes),
            (self.blocked_reads, other.blocked_reads),
            (self.not_replayed, other.not_replayed),
        ):
            mine.update(theirs)


# --- splitting a Bash call into commands ---

_OPERATOR_CHARS = ";&|()<>"


def _without_heredocs(script: str) -> list[str]:
    """The lines of `script` with every heredoc body removed.

    A body is data. Read as commands, an earlier replay reported `SELECT` and
    `f.write` as missing binaries.
    """
    kept: list[str] = []
    pending: list[str] = []
    for line in script.splitlines():
        if pending:
            if line.strip() == pending[0]:
                pending.pop(0)
            continue
        kept.append(line)
        pending = [match.group(2) for match in _HEREDOC.finditer(line)]
    return kept


def _starts_comment(char: str, previous: str) -> bool:
    """bash reads `#` as a comment only where a word starts. `p#frag` is a word."""
    return char == "#" and (previous.isspace() or previous in _OPERATOR_CHARS)


def _scan(line: str, quote: str) -> tuple[str, str]:
    """`line` without its comments, and the quote still open at its end.

    `quote` is the one open at its start ("" for none). A comment runs to the
    newline, so the apostrophe in `# don't` opens nothing. shlex cut at any
    unquoted `#`, so `curl https://a.com/p#frag > out` lost its redirect and the
    write was never judged.
    """
    kept: list[str] = []
    escaped = False
    previous = " "
    in_comment = False
    for char in line:
        if in_comment:
            in_comment = char != "\n"
            if in_comment:
                continue
        elif escaped:
            escaped = False
        elif char == "\\" and quote != "'":
            escaped = True
        elif quote:
            quote = "" if char == quote else quote
        elif char in "'\"":
            quote = char
        elif _starts_comment(char, previous):
            in_comment = True
            continue
        kept.append(char)
        previous = char
    return "".join(kept), quote


def _logical_lines(script: str) -> list[str]:
    """The script's lines, with a quoted argument that spans lines kept whole.

    Split at every newline, the body of `python3 -c "..."` read as commands.
    """
    text = "\n".join(_without_heredocs(script)).replace("\\\n", " ")
    lines: list[str] = []
    pending: list[str] = []
    quote = ""
    for line in text.splitlines():
        pending.append(line)
        quote = _scan(line, quote)[1]
        if not quote:
            lines.append("\n".join(pending))
            pending = []
    if pending:
        lines.append("\n".join(pending))
    return lines


def _tokens(line: str) -> list[str]:
    lexer = shlex.shlex(
        _scan(line, "")[0], posix=True, punctuation_chars=_OPERATOR_CHARS
    )
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return []


def _command_word(argv: list[str]) -> list[str]:
    """`argv` from its real command word: past assignments and wrappers."""
    words = list(argv)
    while words:
        if _ASSIGNMENT.match(words[0]) or words[0] in _WRAPPERS:
            words.pop(0)
        elif words[0] == "timeout":
            words = words[2:]
        else:
            break
    return words


def _commands_on(line: str) -> list[Command]:
    found: list[Command] = []
    current = Command(argv=[])
    tokens = iter(_tokens(line))
    for token in tokens:
        if token in _CONTROL:
            found.append(current)
            current = Command(argv=[])
        elif token in _WRITE_REDIRECTS or token in _INPUT_REDIRECTS:
            _redirect(current, token, next(tokens, ""))
        else:
            current.argv.append(token)
    found.append(current)
    return found


def _redirect(command: Command, operator: str, target: str) -> None:
    # `2> err` tokenises as `2`, `>`, `err`: the digit is the fd, not an argument.
    if command.argv and command.argv[-1].isdigit():
        command.argv.pop()
    if operator in _WRITE_REDIRECTS and target:
        command.writes.append(target)


def commands_in(script: str) -> list[Command]:
    """Every simple command in a Bash tool call, heredoc bodies excluded."""
    found: list[Command] = []
    for line in _logical_lines(script):
        for command in _commands_on(line):
            command.argv = _command_word(command.argv)
            if command.argv:
                found.append(command)
    return found


def assignments_in(script: str) -> dict[str, str]:
    """`NAME=value` assignments in the script, quotes stripped."""
    body = "\n".join(_without_heredocs(script))
    return {name: value.strip("\"'") for name, value in _ASSIGNMENTS.findall(body)}


# --- which invocations reach the broker ---


def _variable_target(word: str, variables: dict[str, str]) -> str | None:
    name = word.strip("${}")
    value = variables.get(name)
    if value is None:
        return None
    default = _DEFAULT_EXPANSION.search(value)
    return default.group(1) if default else value


def invocation(
    command: Command, names: set[str], variables: dict[str, str]
) -> tuple[str, str] | None:
    """(tool, how it was named) when `command` runs a brokered tool, else None.

    `bare` resolves through PATH to the shim. `path` and `variable` name a file,
    which bypasses the shim and runs the real binary with its real credential.
    """
    word = command.argv[0]
    if word.startswith("$"):
        target = _variable_target(word, variables)
        base = os.path.basename(target) if target else ""
        return (base, "variable") if base in names else None
    if "/" in word:
        base = os.path.basename(word)
        return (base, "path") if base in names else None
    return (word, "bare") if word in names else None


def verdict(tool: Any, args: list[str], cwd: Path | str) -> str:
    """What the broker answers for `args`, checked in the order `_run` checks."""
    from claude_on_the_fly import commands

    if not commands.allowed_command(tool, args):
        if commands.refused_as_write(tool, args):
            return "write on read-only"
        if commands.hidden_by_a_leading_flag(tool, args):
            return "flag before subcommand"
        return "not allowlisted"
    if commands.refuses_readback(tool, args):
        return "credential readback"
    roots = [*commands.allowed_roots(tool), Path(cwd)]
    if commands._unsafe_path_argument(args, str(cwd), roots) is not None:
        return "path argument"
    return "allowed"


def _refusal_key(tool: Any, args: list[str], reason: str) -> str:
    """The reason and the subcommand path, never an argument value.

    Leading tokens alone cannot tell `repo delete` from the repo name after it,
    so the path is cut at the depth the tool's own policy ever looks: its
    deepest allow, read-only or readback prefix.
    """
    from claude_on_the_fly import commands

    prefixes = [*tool.allow, *tool.allow_read_only, *tool.readback]
    depth = max((len(prefix) for prefix in prefixes), default=1)
    path = commands.leading_tokens(args, boolean_flags=tool.boolean_flags)
    return f"{reason}: {' '.join(path[:depth])}".rstrip(": ")


# --- file access against the jail's grants ---


def _under(path: Path, roots: Iterable[Path]) -> bool:
    return any(path == root or root in path.parents for root in roots)


def writable(path: Path, grants: Grants) -> bool:
    if _under(path, grants.get("write_denied", [])):
        return False
    return _under(path, grants.get("read_write", []))


def readable(path: Path, grants: Grants) -> bool:
    # By name, as macOS hides them, so a tree too big for the Linux sweep still
    # counts every `.env*` read inside it as blocked.
    if path.name.startswith(".env") or _under(path, grants.get("masked", [])):
        return False
    if _under(path, [*grants.get("read_only", []), *grants.get("read_write", [])]):
        return True
    return not _under(path, grants.get("opaque", []))


def group(path: Path, home: Path) -> str:
    """The directory a blocked path is reported under: two levels deep."""
    if path == home or home in path.parents:
        return "~/" + "/".join(path.relative_to(home).parts[:2])
    return "/" + "/".join(path.parts[1:3])


def _resolve(target: str, cwd: Path, home: Path) -> Path:
    """Where the write lands. Resolved through links, because the kernel follows
    them before the jail's mounts decide: a link the jail mounts or recreates
    points at the same place inside it as out here."""
    expanded = re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", str(home), target)
    return Path(os.path.realpath(cwd / expanded))


# --- one transcript ---


def _claude_tool_uses(transcript: Path) -> Iterator[tuple[str | None, str, dict]]:
    # JSONL records end at \n only: JSON allows U+2028 raw inside a string,
    # and splitlines() there would hide the record's call from the audit.
    for line in transcript.read_text(errors="replace").split("\n"):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if record.get("type") != "assistant":
            continue
        for item in record.get("message", {}).get("content", []) or []:
            if isinstance(item, dict) and item.get("type") == "tool_use":
                yield record.get("cwd"), item.get("name", ""), item.get("input") or {}


# --- reading codex rollouts ---

# The tool name a rollout's unreplayable call is reported under; `replay` counts
# it instead of judging it.
_NOT_REPLAYED = "<not replayed>"
_NOT_LITERAL = "codex cmd is not a string literal"
_UNREADABLE = "codex call arguments are not readable"
_JAIL_REFUSES = "the jail refuses this directory"
_EXEC_CALL = re.compile(r"tools\.exec_command\s*\(")
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


@dataclass
class ExecCall:
    """One `tools.exec_command` call; `command` is None when it is not a literal."""

    command: str | None
    workdir: str | None = None


def _string_end(text: str, start: int) -> int:
    """Index just past the JS string literal opening at `start`, or -1."""
    quote = text[start]
    index = start + 1
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text[index] == quote:
            return index + 1
        index += 1
    return -1


def _object_at(text: str, start: int) -> tuple[str, list[tuple[int, int]]] | None:
    """The `{...}` source opening at `start`, and where its strings sit in it."""
    depth = 0
    strings: list[tuple[int, int]] = []
    index = start
    while index < len(text):
        char = text[index]
        if char in "'\"`":
            end = _string_end(text, index)
            if end < 0:
                return None
            strings.append((index - start, end - start))
            index = end
            continue
        depth += {"{": 1, "}": -1}.get(char, 0)
        if depth == 0:
            return text[start : index + 1], strings
        index += 1
    return None


def _unescape(body: str) -> str:
    out: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\" or index + 1 == len(body):
            out.append(char)
            index += 1
            continue
        code = body[index + 1]
        if code == "u" and re.fullmatch(r"[0-9a-fA-F]{4}", body[index + 2 : index + 6]):
            out.append(chr(int(body[index + 2 : index + 6], 16)))
            index += 6
            continue
        out.append(_ESCAPES.get(code, code))
        index += 2
    return "".join(out)


def _literal_field(source: str, strings: list[tuple[int, int]], key: str) -> object:
    """A key's value if it is a lone string literal, None if absent, else ...

    `...` (Ellipsis) marks a value built at run time: a variable, a template with
    `${}`, a concatenation or a method call.
    """
    pattern = re.compile(rf"(?<![\w$])[\"']?{key}[\"']?(?=\s*[:,}}])")
    for match in pattern.finditer(source):
        # A quoted key is a string of its own; any other match inside one is text.
        key_string = (match.start(), match.end())
        if any(
            start <= match.start() < end and (start, end) != key_string
            for start, end in strings
        ):
            continue
        rest = source[match.end() :].lstrip()
        if not rest.startswith(":"):
            return ...  # shorthand `{cmd}`
        value_at = len(source) - len(rest[1:].lstrip())
        if source[value_at : value_at + 1] not in ("'", '"', "`"):
            return ...
        end = _string_end(source, value_at)
        body = source[value_at + 1 : end - 1]
        if source[value_at] == "`" and "${" in body:
            return ...
        if source[end:].lstrip()[:1] not in (",", "}"):
            return ...
        return _unescape(body)
    return None


def exec_commands(script: str) -> list[ExecCall]:
    """Every `tools.exec_command` call in a codex code-mode cell."""
    calls: list[ExecCall] = []
    for match in _EXEC_CALL.finditer(script):
        brace = (
            match.end()
            + len(script[match.end() :])
            - len(script[match.end() :].lstrip())
        )
        found = _object_at(script, brace) if script[brace : brace + 1] == "{" else None
        if found is None:
            calls.append(ExecCall(None))
            continue
        command = _literal_field(*found, "cmd")
        workdir = _literal_field(*found, "workdir")
        calls.append(
            ExecCall(
                command if isinstance(command, str) else None,
                workdir if isinstance(workdir, str) else None,
            )
        )
    return calls


def _older_call(payload: dict) -> tuple[str | None, str | None]:
    """(command, workdir) from a pre-code-mode call; command None if unreadable."""
    if payload.get("type") == "local_shell_call":
        action = payload.get("action") or {}
        arguments = {
            "command": action.get("command"),
            "workdir": action.get("working_directory"),
        }
    else:
        try:
            arguments = json.loads(payload.get("arguments") or "")
        except json.JSONDecodeError:
            return None, None
    command = arguments.get("cmd") or arguments.get("command")
    if isinstance(command, list):
        command = shlex.join(str(word) for word in command)
    return (command if isinstance(command, str) else None), arguments.get("workdir")


def _codex_calls(payload: dict) -> Iterator[tuple[str | None, str | None, str]]:
    """(command, workdir, reason) per shell call in one rollout item."""
    kind = payload.get("type")
    if kind == "custom_tool_call" and payload.get("name") == "exec":
        for call in exec_commands(str(payload.get("input") or "")):
            yield call.command, call.workdir, _NOT_LITERAL
    elif kind == "local_shell_call" or (
        kind == "function_call" and payload.get("name") in ("exec_command", "shell")
    ):
        command, workdir = _older_call(payload)
        yield command, workdir, _UNREADABLE


def _codex_tool_uses(rollout: Path) -> Iterator[tuple[str | None, str, dict]]:
    cwd: str | None = None
    # JSONL records end at \n only: JSON allows U+2028 raw inside a string,
    # and splitlines() there would hide the record's call from the audit.
    for line in rollout.read_text(errors="replace").split("\n"):
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        payload = record.get("payload") or {}
        if record.get("type") in ("session_meta", "turn_context") and payload.get(
            "cwd"
        ):
            cwd = str(payload["cwd"])
            continue
        for command, workdir, reason in _codex_calls(payload):
            if command is None:
                yield cwd, _NOT_REPLAYED, {"reason": reason}
                continue
            # The jail is built once, for the session's workspace; `workdir`
            # only moves where the command's relative paths land.
            yield cwd, "Bash", {"command": command, "workdir": workdir}


def _tool_uses(transcript: Path) -> Iterator[tuple[str | None, str, dict]]:
    if transcript.name.startswith("rollout-"):
        return _codex_tool_uses(transcript)
    return _claude_tool_uses(transcript)


def _replay_bash(
    script: str,
    cwd: Path,
    tools: dict[str, Any],
    grants: Grants,
    tally: Tally,
    home: Path,
) -> None:
    variables = assignments_in(script)
    for command in commands_in(script):
        for target in command.writes:
            _check_write(_resolve(target, cwd, home), grants, tally, home)
        found = invocation(command, set(tools), variables)
        if found is None:
            continue
        name, kind = found
        tally.calls[name][kind] += 1
        args = command.argv[1:]
        reason = verdict(tools[name], args, cwd)
        if reason != "allowed":
            tally.refused[name][_refusal_key(tools[name], args, reason)] += 1


def _check_write(path: Path, grants: Grants, tally: Tally, home: Path) -> None:
    if path.parts[:2] == ("/", "dev"):
        return
    if not writable(path, grants):
        tally.blocked_writes[group(path, home)] += 1


def _check_read(path: Path, grants: Grants, tally: Tally, home: Path) -> None:
    if not readable(path, grants):
        tally.blocked_reads[group(path, home)] += 1


def memoized_grants(
    build: Callable[[Path], Grants],
) -> Callable[[Path], Grants]:
    """`build` once per workspace, refusals included.

    `functools.cache` keeps no record of a call that raised. A refused workspace
    costs a walk of thousands of directories, and one session can make hundreds
    of calls in it, so the refusal is kept and raised again.
    """
    built: dict[Path, Grants | RuntimeError] = {}

    def grants_for(cwd: Path) -> Grants:
        if cwd not in built:
            try:
                built[cwd] = build(cwd)
            except RuntimeError as refusal:
                built[cwd] = refusal
        found = built[cwd]
        if isinstance(found, RuntimeError):
            raise found
        return found

    return grants_for


def replay(
    transcript: Path,
    tools: dict[str, Any],
    grants_for: Callable[[Path], Grants],
    tally: Tally,
    *,
    home: Path,
) -> Path | None:
    """Add one transcript's calls to `tally`; return the first call's directory."""
    first: Path | None = None
    for raw_cwd, name, tool_input in _tool_uses(transcript):
        cwd = Path(raw_cwd) if raw_cwd else home
        first = first or cwd
        if name == _NOT_REPLAYED:
            tally.not_replayed[tool_input["reason"]] += 1
            continue
        try:
            grants = grants_for(cwd)
        except RuntimeError:
            # SandboxBoundaryError and the dotenv sweep refusal: the jail would
            # not start in this directory at all, so there is no call to judge.
            tally.not_replayed[_JAIL_REFUSES] += 1
            continue
        if name == "Bash":
            runs_in = cwd / tool_input["workdir"] if tool_input.get("workdir") else cwd
            _replay_bash(
                str(tool_input.get("command", "")), runs_in, tools, grants, tally, home
            )
        elif name in _FILE_WRITERS and tool_input.get(_FILE_WRITERS[name]):
            _check_write(
                _resolve(tool_input[_FILE_WRITERS[name]], cwd, home),
                grants,
                tally,
                home,
            )
        elif name == "Read" and tool_input.get("file_path"):
            _check_read(
                _resolve(tool_input["file_path"], cwd, home), grants, tally, home
            )
    return first


def workspace_label(cwd: Path | None, data_dir: Path, home: Path) -> str:
    """The chat or job a directory belongs to, for the per-workspace table.

    `slack/channel/C1` for a channel (its threads folded in), `slack/dm/U1`, and
    `cron/<entry>`; anything else by its first two levels under home or root.
    """
    if cwd is None:
        return "unknown"
    try:
        parts = cwd.relative_to(data_dir / "workspaces").parts
    except ValueError:
        parts = ()
    if parts:
        return "/".join(parts[: 2 if parts[0] == "cron" else 3])
    try:
        return "~/" + "/".join(cwd.relative_to(home).parts[:1])
    except ValueError:
        return "/".join(cwd.parts[:3]).replace("//", "/")


# --- the report ---


def _table(header: str, rows: list[str]) -> list[str]:
    if not rows:
        return ["None.", ""]
    return [header, "|" + "---|" * header.count("|", 1), *rows, ""]


def _risk(tally: Tally) -> tuple[int, int]:
    blocked = (
        sum(sum(reasons.values()) for reasons in tally.refused.values())
        + sum(tally.blocked_writes.values())
        + sum(tally.blocked_reads.values())
    )
    return blocked, sum(tally.not_replayed.values())


def _workspace_rows(workspaces: Mapping[str, Tally]) -> list[str]:
    ordered = sorted(workspaces.items(), key=lambda item: (*_risk(item[1]), item[0]))
    rows = []
    for label, tally in reversed(ordered):
        calls = sum(sum(kinds.values()) for kinds in tally.calls.values())
        refused = sum(sum(reasons.values()) for reasons in tally.refused.values())
        rows.append(
            f"| {label} | {calls} | {refused} | {sum(tally.blocked_writes.values())} "
            f"| {sum(tally.blocked_reads.values())} | {sum(tally.not_replayed.values())} |"
        )
    return rows


def render(
    tally: Tally,
    *,
    transcripts: int,
    workspaces: Mapping[str, Tally] | None = None,
) -> str:
    lines = [
        "# Transcript audit",
        "",
        f"{transcripts} transcripts, judged as if `sandbox.mode: jail`.",
        "`.env*` files are counted as hidden wherever they are, as macOS hides them.",
        "",
        "## Brokered tools",
        "",
        "A `path` or `variable` call names the binary's file, so it bypasses the shim.",
        "",
    ]
    lines += _table(
        "| Tool | Bare | Path | Variable | Refused |",
        [
            f"| {tool} | {kinds.get('bare', 0)} | {kinds.get('path', 0)} "
            f"| {kinds.get('variable', 0)} | {sum(tally.refused[tool].values())} |"
            for tool, kinds in sorted(tally.calls.items())
        ],
    )
    lines += ["## Refusals", ""]
    lines += _table(
        "| Tool | Refusal | Calls |",
        [
            f"| {tool} | {reason} | {count} |"
            for tool, reasons in sorted(tally.refused.items())
            for reason, count in Counter(reasons).most_common()
        ],
    )
    if workspaces:
        lines += [
            "## By workspace",
            "",
            "Most blocked first. A workspace with only zeros switches to the jail",
            "without a refusal its history would have hit.",
            "",
        ]
        lines += _table(
            "| Workspace | Brokered calls | Refused | Blocked writes | Blocked reads "
            "| Not replayed |",
            _workspace_rows(workspaces),
        )
    for title, blocked in (
        ("Blocked writes", tally.blocked_writes),
        ("Blocked reads", tally.blocked_reads),
        ("Not replayed", tally.not_replayed),
    ):
        lines += [f"## {title}", ""]
        lines += _table(
            "| Target | Calls |",
            [
                f"| {target} | {count} |"
                for target, count in Counter(blocked).most_common()
            ],
        )
    return "\n".join(lines)


def _transcripts(paths: list[Path], since_days: float | None = None) -> list[Path]:
    found: list[Path] = []
    for path in paths:
        found += sorted(path.rglob("*.jsonl")) if path.is_dir() else [path]
    if since_days is None:
        return found
    cutoff = time.time() - since_days * 86400
    return [path for path in found if path.stat().st_mtime >= cutoff]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m claude_on_the_fly.audit", description=__doc__.split("\n")[0]
    )
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--home", type=Path, default=Path.home())
    parser.add_argument(
        "--since", type=float, metavar="DAYS", help="Only files changed in this window"
    )
    parser.add_argument("paths", nargs="*", type=Path)
    args = parser.parse_args(argv)
    # Before any cotf module reads them: DATA_DIR is fixed at import, and the
    # grants below are the jail's whatever the file says.
    os.environ["COTF_DATA_DIR"] = str(args.data_dir)
    os.environ["COTF_SANDBOX"] = "jail"
    from claude_on_the_fly import commands, sandbox, settings

    # The audit sets this itself to judge as if jailed, so the settings layer's
    # "move it to config.yaml" warning would send the operator after a variable
    # they never set.
    settings._LEGACY_WARNED.add("COTF_SANDBOX")

    tools = {tool.name: tool for tool in commands.load_tools()}
    grants_for = memoized_grants(
        functools.partial(sandbox._linux_grants, sweep_dotenvs=False)
    )
    defaults = [
        path
        for path in (
            args.home / ".claude" / "projects",
            args.home / ".codex" / "sessions",
        )
        if path.exists()
    ]
    transcripts = _transcripts(args.paths or defaults, args.since)
    total = Tally()
    workspaces: dict[str, Tally] = defaultdict(Tally)
    for transcript in transcripts:
        one = Tally()
        first = replay(transcript, tools, grants_for, one, home=args.home)
        workspaces[workspace_label(first, args.data_dir, args.home)].merge(one)
        total.merge(one)
    print(render(total, transcripts=len(transcripts), workspaces=workspaces))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

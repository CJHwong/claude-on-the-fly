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

    if commands.refused_destination(tool, args) is not None:
        return "destination flag"
    if not commands.allowed_command(tool, args):
        if commands.refused_as_write(tool, args):
            return "write on read-only"
        if commands.hidden_by_a_leading_flag(tool, args):
            return "flag before subcommand"
        return "not allowlisted"
    if commands.refuses_readback(tool, args):
        return "credential readback"
    roots = [*commands.allowed_roots(tool), Path(cwd)]
    if commands.unsafe_tool_path(tool, args, str(cwd), roots) is not None:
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
# --- reading a code-mode cell ---
#
# A cell is JavaScript the audit must not run, so it is lexed, never
# regex-scanned: text inside a string, template, comment or regex literal
# is data, and a `tools.exec_command(` spelled there is not a call. The
# rule throughout is mark-not-replayed rather than guess -- any shape the
# lexer cannot read exactly (an alias, a computed member, a spread, a
# duplicate key, a cmd built at run time) is counted, not judged.
#
# What this does not prove is reachability: a call in a branch that never
# ran, or after a `return`, is still read and judged, and a call reached
# through a name bound elsewhere (`const t = tools; t.exec_command(...)`)
# is only counted not-replayed. The counts bound the history; they do not
# reconstruct it.
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v"}
_HEX = set("0123456789abcdefABCDEF")
# After these keywords a `/` opens a regex literal, not a division.
_REGEX_AFTER = {
    "return",
    "typeof",
    "case",
    "delete",
    "void",
    "in",
    "of",
    "instanceof",
    "new",
    "yield",
    "await",
    "do",
    "else",
    "throw",
}
# Keywords in one context and plain names in another (`let of = 4`). Either
# reading of a `/` after one can hide a call -- as division, `for (x of /'/)`
# opens a fake string; as a regex, `of / 2; call(); r / 3` swallows the call
# -- so a `/` after one ends what the lexer can read exactly.
_CONTEXTUAL = {"of", "yield", "await"}
# Keywords after which a `{` is a statement block, not an object literal;
# the distinction decides regex-versus-division after the matching `}`.
_BLOCK_AFTER = {"else", "do", "try", "finally", "class"}
_PUNCTUATORS = (
    ">>>=",
    "...",
    "===",
    "!==",
    ">>>",
    "<<=",
    ">>=",
    "**=",
    "&&=",
    "||=",
    "??=",
    "=>",
    "==",
    "!=",
    "<=",
    ">=",
    "&&",
    "||",
    "??",
    "?.",
    "++",
    "--",
    "+=",
    "-=",
    "*=",
    "/=",
    "%=",
    "&=",
    "|=",
    "^=",
    "<<",
    ">>",
    "**",
)


@dataclass
class ExecCall:
    """One `tools.exec_command` call; `command` is None when it is not a literal."""

    command: str | None
    workdir: str | None = None


@dataclass(frozen=True)
class _Token:
    kind: str  # ident, string, template, number, regex, punct, error
    # Raw source for ident/punct/number/regex; the decoded value for a
    # string/template whose escapes read exactly.
    text: str
    decoded: bool = True
    interpolated: bool = False  # a template with ${...}
    # Lexed from inside a template interpolation. Such tokens are emitted
    # after their template token so a call spelled there is counted, but
    # the argument parser skips them: they are inside the template value.
    in_template: bool = False


def _unescape_js(body: str, quote: str) -> str | None:
    """The exact value of a JS string/template body, or None if any escape
    cannot be read exactly: a malformed `\\x`/`\\u`, an octal escape, or a
    lone surrogate. Guessing here would judge a command that never ran."""
    if quote == "`":
        # Template literals normalise CRLF and CR to LF in the raw text.
        body = body.replace("\r\n", "\n").replace("\r", "\n")
    out: list[str] = []
    index = 0
    while index < len(body):
        char = body[index]
        if char != "\\":
            out.append(char)
            index += 1
            continue
        if index + 1 == len(body):
            return None
        code = body[index + 1]
        if code in "\n\r\u2028\u2029":  # a line continuation contributes nothing
            index += 2
            if code == "\r" and body[index : index + 1] == "\n":
                index += 1
            continue
        if code == "x":
            digits = body[index + 2 : index + 4]
            if len(digits) != 2 or not set(digits) <= _HEX:
                return None
            out.append(chr(int(digits, 16)))
            index += 4
            continue
        if code == "u":
            read = _unicode_escape(body, index)
            if read is None:
                return None
            out.append(read[0])
            index = read[1]
            continue
        if code.isdigit():
            # `\0` alone is NUL; any other digit escape is octal (or a
            # legacy extension), whose value depends on strictness.
            if code != "0" or body[index + 2 : index + 3].isdigit():
                return None
            out.append("\0")
            index += 2
            continue
        # \n and friends, plus identity escapes: \\, \', \", \`, \${, \$.
        out.append(_ESCAPES.get(code, code))
        index += 2
    return "".join(out)


def _unicode_escape(body: str, index: int) -> tuple[str, int] | None:
    """(character, next index) for the `\\u...` escape at `index`, or None."""
    if body[index + 2 : index + 3] == "{":
        end = body.find("}", index + 3)
        digits = body[index + 3 : end] if end >= 0 else ""
        if not digits or not set(digits) <= _HEX:
            return None
        value = int(digits, 16)
        if value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
            return None
        return chr(value), end + 1
    digits = body[index + 2 : index + 6]
    if len(digits) != 4 or not set(digits) <= _HEX:
        return None
    value = int(digits, 16)
    index += 6
    if 0xD800 <= value <= 0xDBFF:
        # A high surrogate is only readable as half of a pair.
        if body[index : index + 2] != "\\u":
            return None
        low_digits = body[index + 2 : index + 6]
        if len(low_digits) != 4 or not set(low_digits) <= _HEX:
            return None
        low = int(low_digits, 16)
        if not 0xDC00 <= low <= 0xDFFF:
            return None
        return chr(0x10000 + (value - 0xD800) * 0x400 + low - 0xDC00), index + 6
    if 0xDC00 <= value <= 0xDFFF:
        return None
    return chr(value), index


def _ident_start(char: str) -> bool:
    return char.isalpha() or char in "_$" or ord(char) > 127


def _ident_part(char: str) -> bool:
    return char.isalnum() or char in "_$\u200c\u200d" or ord(char) > 127


class _Lexer:
    """One pass over a cell. Lexing stops at the first construct that
    cannot be read exactly (an unterminated string, template, comment or
    regex, a `/` that is neither clearly regex nor division); the caller
    counts that tail as not replayed instead of scanning it for calls."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0
        self.failed = False

    def lex(self) -> list[_Token]:
        if self.text.startswith("#!"):
            end = self.text.find("\n")
            self.pos = len(self.text) if end < 0 else end
        tokens: list[_Token] = []
        self._run(tokens, stop_at_brace=False, in_template=False)
        if self.failed:
            tokens.append(_Token("error", ""))
        return tokens

    def _run(
        self, out: list[_Token], *, stop_at_brace: bool, in_template: bool
    ) -> bool:
        """Lex into `out` until EOF, or the `}` closing an interpolation.
        Returns whether that closing brace was found."""
        prev: _Token | None = None
        before_prev: _Token | None = None  # for `obj.in / 2`: a property
        braces: list[str] = []  # "object" or "block", for regex-vs-division
        parens: list[str] = []  # "control" or "expression", likewise
        closed: str | None = None  # kind of the bracket `prev` just closed
        while self.pos < len(self.text) and not self.failed:
            if not self._skip_space_and_comments():
                break
            if self.pos >= len(self.text):
                break
            char = self.text[self.pos]
            if stop_at_brace and char == "}" and not braces:
                self.pos += 1
                return True
            after_dot = (
                before_prev is not None
                and before_prev.kind == "punct"
                and before_prev.text in (".", "?.")
            )
            token, inner = self._token(prev, closed, in_template, after_dot)
            if token is None:
                break
            out.append(token)
            out.extend(inner)
            closed = None
            if token.kind == "punct" and token.text == "{":
                braces.append(_brace_kind(prev))
            elif token.kind == "punct" and token.text == "}":
                closed = braces.pop() if braces else None
            elif token.kind == "punct" and token.text == "(":
                control = (
                    prev is not None
                    and prev.kind == "ident"
                    and prev.text
                    in (
                        "if",
                        "for",
                        "while",
                        "with",
                        "switch",
                        "catch",
                    )
                )
                parens.append("control" if control else "expression")
            elif token.kind == "punct" and token.text == ")":
                closed = parens.pop() if parens else None
            before_prev, prev = prev, token
        if stop_at_brace and not self.failed:
            self.failed = True  # EOF inside a ${...}
        return False

    def _skip_space_and_comments(self) -> bool:
        text = self.text
        while self.pos < len(text):
            char = text[self.pos]
            if char.isspace() or char in "\ufeff\u2028\u2029":
                self.pos += 1
            elif text.startswith("//", self.pos):
                ends = [
                    found
                    for found in (
                        text.find(mark, self.pos) for mark in "\n\r\u2028\u2029"
                    )
                    if found >= 0
                ]
                self.pos = min(ends) if ends else len(text)
            elif text.startswith("/*", self.pos):
                end = text.find("*/", self.pos + 2)
                if end < 0:
                    self.failed = True
                    return False
                self.pos = end + 2
            else:
                return True
        return True

    def _token(
        self,
        prev: _Token | None,
        closed: str | None,
        in_template: bool,
        after_dot: bool = False,
    ) -> tuple[_Token | None, list[_Token]]:
        text, char = self.text, self.text[self.pos]
        if char in "'\"":
            return self._string(char, in_template), []
        if char == "`":
            return self._template(in_template)
        if char == "/" and self._regex_allowed(prev, closed, after_dot):
            return self._regex(in_template), []
        if char == "#" and _ident_start(text[self.pos + 1 : self.pos + 2] or " "):
            # A private name (`this.#in`, `#count = 0`, `#x in obj`) is
            # one identifier. Lexed as `#` + `in`, the keyword reading
            # made a following `/` open a regex and swallow the calls
            # after it -- an undercount in exactly the cells private
            # fields appear in.
            start = self.pos
            self.pos += 2
            while self.pos < len(text) and _ident_part(text[self.pos]):
                self.pos += 1
            return _Token("ident", text[start : self.pos], in_template=in_template), []
        if _ident_start(char) or text.startswith("\\u", self.pos):
            return self._ident(in_template), []
        if char.isdigit() or (
            char == "." and text[self.pos + 1 : self.pos + 2].isdigit()
        ):
            return self._number(in_template), []
        for punct in _PUNCTUATORS:
            if text.startswith(punct, self.pos) and not (
                punct == "?." and text[self.pos + 2 : self.pos + 3].isdigit()
            ):
                self.pos += len(punct)
                return _Token("punct", punct, in_template=in_template), []
        if char in "(){}[],:;.?~!<>+-*%&|^=#@/":
            self.pos += 1
            return _Token("punct", char, in_template=in_template), []
        # A stray backslash or anything else unlexable: stop rather than
        # guess where the next token boundary is.
        self.failed = True
        return None, []

    def _regex_allowed(
        self, prev: _Token | None, closed: str | None, after_dot: bool = False
    ) -> bool:
        """Whether a `/` here opens a regex literal. After a value it is
        division; after an operator, opener or keyword it is a regex. A
        closing bracket is decided by what it closed -- a block or a
        control paren leaves a statement position, an object or an
        expression paren leaves a value. With no matching opener in this
        stretch the cell cannot be read exactly, so lexing fails."""
        if prev is None:
            return True
        if prev.kind in ("string", "template", "number", "regex"):
            return False
        if prev.kind == "ident" and after_dot:
            return False  # `obj.in`: a keyword-named property is a value
        if prev.kind == "ident" and prev.text in _CONTEXTUAL:
            self.failed = True
            return False
        if prev.kind == "ident":
            return prev.text in _REGEX_AFTER
        if prev.text in ("]", "++", "--"):
            return False
        if prev.text in (")", "}"):
            if closed is None:
                self.failed = True
                return False
            return closed in ("block", "control")
        return True

    def _string(self, quote: str, in_template: bool) -> _Token | None:
        text = self.text
        index = self.pos + 1
        while index < len(text):
            char = text[index]
            if char == "\\":
                index += 2
                if text[index - 1 : index] == "\r" and text[index : index + 1] == "\n":
                    index += 1  # a CRLF line continuation is one escape
                continue
            if char == quote:
                body = text[self.pos + 1 : index]
                self.pos = index + 1
                value = _unescape_js(body, quote)
                return _Token(
                    "string",
                    value or "",
                    decoded=value is not None,
                    in_template=in_template,
                )
            if char in "\n\r":
                # An unescaped newline breaks a string. U+2028/U+2029 do not
                # (ES2019): stopping there undercounted every call after one.
                break
            index += 1
        self.failed = True
        return None

    def _template(self, in_template: bool) -> tuple[_Token | None, list[_Token]]:
        text = self.text
        index = self.pos + 1
        segments: list[str] = []
        inner: list[_Token] = []
        interpolated = False
        while index < len(text):
            char = text[index]
            if char == "\\":
                index += 2
                continue
            if char == "`":
                segments.append(text[self.pos + 1 : index] if not interpolated else "")
                self.pos = index + 1
                value = None if interpolated else _unescape_js(segments[0], "`")
                token = _Token(
                    "template",
                    value or "",
                    decoded=value is not None,
                    interpolated=interpolated,
                    in_template=in_template,
                )
                return token, inner
            if text.startswith("${", index):
                interpolated = True
                self.pos = index + 2
                # The interpolation is code, but code this audit does not
                # evaluate: its tokens ride along marked in_template so a
                # call spelled there is counted not-replayed, and the
                # closing brace is found by lexing, not by counting --
                # a `}` inside a nested string or regex closes nothing.
                if not self._run(inner, stop_at_brace=True, in_template=True):
                    return None, []
                index = self.pos
                continue
            index += 1
        self.failed = True
        return None, []

    def _regex(self, in_template: bool) -> _Token | None:
        text = self.text
        index = self.pos + 1
        in_class = False
        while index < len(text):
            char = text[index]
            if char == "\\":
                index += 2
                continue
            if char in "\n\r\u2028\u2029":
                break
            if char == "[":
                in_class = True
            elif char == "]":
                in_class = False
            elif char == "/" and not in_class:
                index += 1
                while index < len(text) and _ident_part(text[index]):
                    index += 1  # flags
                token = _Token("regex", text[self.pos : index], in_template=in_template)
                self.pos = index
                return token
            index += 1
        self.failed = True
        return None

    def _ident(self, in_template: bool) -> _Token | None:
        text = self.text
        index = self.pos
        value: list[str] = []
        while index < len(text):
            if text.startswith("\\u", index):
                read = _unicode_escape(text, index)
                if read is None:
                    self.failed = True
                    return None
                value.append(read[0])
                index = read[1]
            elif _ident_part(text[index]) and (value or _ident_start(text[index])):
                value.append(text[index])
                index += 1
            else:
                break
        self.pos = index
        return _Token("ident", "".join(value), in_template=in_template)

    def _number(self, in_template: bool) -> _Token:
        text = self.text
        index = self.pos
        while index < len(text):
            char = text[index]
            if char.isalnum() or char in "._":
                index += 1
                if char in "eE" and text[index : index + 1] in ("+", "-"):
                    index += 1
            else:
                break
        token = _Token("number", text[self.pos : index], in_template=in_template)
        self.pos = index
        return token


def _brace_kind(prev: _Token | None) -> str:
    """Whether a `{` after `prev` opens an object literal or a block."""
    if prev is None:
        return "block"
    if prev.kind == "ident":
        if prev.text in _REGEX_AFTER or prev.text in ("const", "let", "var"):
            return "object"
        return "block"
    if prev.kind == "punct" and prev.text not in (";", "{", "}", ")", "=>"):
        return "object"
    return "block"


@dataclass
class _Site:
    """One place a cell names exec_command. Only the canonical
    `tools.exec_command(` shape is read; every other shape is a site
    counted not-replayed."""

    start: int
    canonical: bool
    in_template: bool
    arg_open: int | None = None  # token index of the call's `(`
    arg_close: int | None = None  # matching `)`, or len(tokens) if unclosed


def _matching(tokens: list[_Token], opening: int) -> int:
    """Index of the `)` matching the `(` at `opening`, or len(tokens)."""
    depth = 0
    for index in range(opening, len(tokens)):
        token = tokens[index]
        if token.kind != "punct":
            continue
        if token.text == "(":
            depth += 1
        elif token.text == ")":
            depth -= 1
            if depth == 0:
                return index
    return len(tokens)


def _sites(tokens: list[_Token]) -> list[_Site]:
    sites: list[_Site] = []
    claimed: set[int] = set()  # exec_command tokens already part of a site

    def at(index: int) -> _Token | None:
        return tokens[index] if 0 <= index < len(tokens) else None

    def is_punct(index: int, text: str) -> bool:
        token = at(index)
        return token is not None and token.kind == "punct" and token.text == text

    def is_ident(index: int, text: str) -> bool:
        token = at(index)
        return token is not None and token.kind == "ident" and token.text == text

    for index, token in enumerate(tokens):
        if index in claimed:
            continue
        if is_ident(index, "tools") and not (
            is_punct(index - 1, ".") or is_punct(index - 1, "?.")
        ):
            if (
                is_punct(index + 1, ".")
                and is_ident(index + 2, "exec_command")
                and is_punct(index + 3, "(")
            ):
                sites.append(
                    _Site(
                        index,
                        canonical=True,
                        in_template=token.in_template,
                        arg_open=index + 3,
                        arg_close=_matching(tokens, index + 3),
                    )
                )
                claimed.add(index + 2)
                continue
            if is_punct(index + 1, "["):
                # tools[expr] can reach exec_command whatever expr spells;
                # a literal key inside is the same site, not a second one.
                key = at(index + 2)
                if key is not None and key.kind in ("string", "template"):
                    claimed.add(index + 2)
                site = _Site(index, canonical=False, in_template=token.in_template)
                if is_punct(index + 3, "]") and is_punct(index + 4, "("):
                    site.arg_open = index + 4
                    site.arg_close = _matching(tokens, index + 4)
                sites.append(site)
                continue
        if is_ident(index, "exec_command"):
            # An alias call, mytools.exec_command, tools?.exec_command, a
            # destructuring, a bare reference: each names the tool in a
            # shape whose argument this audit does not read.
            site = _Site(index, canonical=False, in_template=token.in_template)
            if is_punct(index + 1, "("):
                site.arg_open = index + 1
                site.arg_close = _matching(tokens, index + 1)
            sites.append(site)
            continue
        if (
            token.kind in ("string", "template")
            and token.decoded
            and token.text == "exec_command"
            and is_punct(index - 1, "[")
            and is_punct(index + 1, "]")
        ):
            site = _Site(index, canonical=False, in_template=token.in_template)
            if is_punct(index + 2, "("):
                site.arg_open = index + 2
                site.arg_close = _matching(tokens, index + 2)
            sites.append(site)
    return sites


def _literal_value(value: list[_Token]) -> str | None:
    """A field value's exact string, when it is one string literal or one
    uninterpolated template literal and nothing else."""
    if len(value) != 1:
        return None
    token = value[0]
    if (
        token.kind in ("string", "template")
        and token.decoded
        and not token.interpolated
    ):
        return token.text
    return None


def _argument_fields(tokens: list[_Token]) -> ExecCall | None:
    """The call an argument token list spells, or None to not replay it.

    Only the argument object's depth-1 fields are read; a nested value is
    skipped balanced and a nested `cmd` is not this call's. Anything that
    could change what cmd/workdir mean at run time -- a spread, a computed
    key, a duplicate cmd/workdir, an accessor or method or shorthand in
    their place, a non-literal value for either -- refuses the whole
    call rather than reading the half that looks plain."""
    # Interpolation tokens ride inside their template token's value; the
    # field grammar never sees them.
    tokens = [token for token in tokens if not token.in_template]
    if (
        len(tokens) < 2
        or tokens[0].kind != "punct"
        or tokens[0].text != "{"
        or tokens[-1].kind != "punct"
        or tokens[-1].text != "}"
    ):
        return None
    fields: dict[str, list[_Token]] = {}
    index = 1
    last = len(tokens) - 1  # the closing brace

    def skip_value(start: int) -> int | None:
        """Index of the `,` or closing `}` ending the value at `start`."""
        depth = 0
        cursor = start
        while cursor < last:
            token = tokens[cursor]
            if token.kind == "punct":
                if token.text in ("(", "[", "{"):
                    depth += 1
                elif token.text in (")", "]", "}"):
                    if depth == 0:
                        return None
                    depth -= 1
                elif token.text == "," and depth == 0:
                    return cursor
            cursor += 1
        return cursor if depth == 0 else None

    def skip_balanced(start: int, opening: str, closing: str) -> int | None:
        depth = 0
        cursor = start
        while cursor < last:
            token = tokens[cursor]
            if token.kind == "punct" and token.text == opening:
                depth += 1
            elif token.kind == "punct" and token.text == closing:
                depth -= 1
                if depth == 0:
                    return cursor + 1
            cursor += 1
        return None

    def skip_method(start: int) -> int | None:
        """Past a method's `(params) {body}` starting at its `(`."""
        after_params = skip_balanced(start, "(", ")")
        if after_params is None or after_params >= last:
            return None
        if tokens[after_params].kind != "punct" or tokens[after_params].text != "{":
            return None
        return skip_balanced(after_params, "{", "}")

    while index < last:
        token = tokens[index]
        if token.kind == "punct" and token.text == "...":
            return None  # a spread can carry or override cmd/workdir
        if token.kind == "punct" and token.text == "[":
            return None  # a computed key can spell cmd/workdir
        # Accessor / async / generator method: get|set|async [*] key (...
        key_at = index
        if token.kind == "ident" and token.text in ("get", "set", "async"):
            probe = index + 1
            if (
                probe < last
                and tokens[probe].kind == "punct"
                and tokens[probe].text == "*"
            ):
                probe += 1
            if probe < last and tokens[probe].kind in ("ident", "string", "number"):
                after = probe + 1
                if (
                    after < last
                    and tokens[after].kind == "punct"
                    and tokens[after].text == "("
                ):
                    key_at = probe
        elif token.kind == "punct" and token.text == "*":
            key_at = index + 1
            if key_at >= last or tokens[key_at].kind not in (
                "ident",
                "string",
                "number",
            ):
                return None
        key_token = tokens[key_at] if key_at < last else None
        if key_token is None or key_token.kind not in ("ident", "string", "number"):
            return None
        if key_token.kind == "string" and not key_token.decoded:
            return None  # an unreadable key could spell cmd/workdir
        key = key_token.text
        after_key = key_at + 1
        following = tokens[after_key] if after_key < last else None
        if key_at != index or (
            following is not None
            and following.kind == "punct"
            and following.text == "("
        ):
            # A method/accessor in place of a value.
            if key in ("cmd", "workdir"):
                return None
            if following is None or following.text != "(":
                return None
            end = skip_method(after_key)
            if end is None:
                return None
            index = end
        elif (
            following is not None
            and following.kind == "punct"
            and following.text == ":"
        ):
            end = skip_value(after_key + 1)
            if end is None:
                return None
            if key in ("cmd", "workdir"):
                if key in fields:
                    return None  # a duplicate: the later value wins at run time
                fields[key] = tokens[after_key + 1 : end]
            index = end
        elif following is None or (following.kind == "punct" and following.text == ","):
            # Shorthand {cmd}: the value is whatever the name holds.
            if key in ("cmd", "workdir"):
                return None
            index = after_key
        else:
            return None
        if index < last:
            separator = tokens[index]
            if separator.kind != "punct" or separator.text != ",":
                return None
            index += 1
    if "cmd" not in fields:
        return None
    command = _literal_value(fields["cmd"])
    if command is None:
        return None
    workdir = None
    if "workdir" in fields:
        workdir = _literal_value(fields["workdir"])
        if workdir is None:
            return None
    return ExecCall(command, workdir)


def exec_commands(script: str) -> list[ExecCall]:
    """Every `tools.exec_command` call in a codex code-mode cell.

    A call is replayed only in the canonical shape with a literal cmd (and
    a literal workdir, when one is written). Every other naming of the
    tool, a call nested inside another call's argument, a call inside a
    template interpolation, and an unreadable tail of the cell each count
    once as not replayed."""
    tokens = _Lexer(script).lex()
    sites = _sites(tokens)
    calls: list[ExecCall] = []
    for site in sites:
        nested = any(
            other is not site
            and other.canonical
            and other.arg_open is not None
            and other.arg_close is not None
            and other.arg_open < site.start < other.arg_close
            for other in sites
        )
        poisoned = nested or site.in_template or not site.canonical
        if not poisoned:
            # Another naming of the tool inside this call's argument, or
            # the unreadable tail inside it, refuses the outer call too:
            # its argument is not the plain object it looks like.
            poisoned = any(
                other is not site
                and site.arg_open is not None
                and site.arg_close is not None
                and site.arg_open < other.start < site.arg_close
                for other in sites
            ) or any(
                token.kind == "error"
                and site.arg_open is not None
                and site.arg_close is not None
                and site.arg_open < position < site.arg_close
                for position, token in enumerate(tokens)
            )
        if poisoned or site.arg_open is None or site.arg_close is None:
            calls.append(ExecCall(None))
            continue
        call = _argument_fields(tokens[site.arg_open + 1 : site.arg_close])
        calls.append(call if call is not None else ExecCall(None))
    # The unreadable tail counts once, unless a site already counted the
    # stretch it sits in.
    for position, token in enumerate(tokens):
        if token.kind != "error":
            continue
        if not any(
            site.arg_open is not None
            and site.arg_close is not None
            and site.arg_open < position < site.arg_close
            for site in sites
        ):
            calls.append(ExecCall(None))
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

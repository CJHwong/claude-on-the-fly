"""Verified-version contract for the agent CLIs cotf shells out to.

cotf's parsers encode the output shapes of three external CLIs — `claude`
(stream-json envelopes, session JSONL), `codex` (rollout JSONL, hook-trust
flags) and `ollama` (`ollama launch` wrapping either of the other two).
Those shapes drift when a CLI upgrades, and the first symptom is a turn
failing at 3am rather than anything naming the upgrade. This module is the
drift tripwire: it records which versions the shapes in this repo were
actually measured against, probes the installed CLI, and reports whether
the installed version sits inside that verified range.

Out of range is a warning, never a refusal. A newer CLI usually still
works, and blocking startup on an unmeasured version would punish the
operator for upgrading; preflight already hard-blocks the one floor that
is a real requirement (codex >= 0.163.0 for `--dangerously-bypass-hook-
trust`, see `preflight._check_codex_version`). What this module adds is
the other end — "newer than anything we have measured" — plus a record
that makes the next drift investigation start from evidence instead of
guesswork. The nightly live-contract CI job installs the real CLIs and
fails when this check warns, which is where drift gets caught before an
operator's upgrade catches it instead.

Fixture markers: a test fixture that encodes a CLI's output shape should
say which CLI version the shape came from, as a comment anywhere in the
file:

    # cotf-cli-fixture: claude@2.1.220

`check_fixture_markers` verifies every marker names a known CLI and a
version inside the verified range, so a fixture captured from an
unmeasured release — or left behind after the range moves — is visible
rather than silently authoritative.

Version range alone cannot see a shape change inside the range, so the
second half of this module is the shape contract proper: `SHAPE_SPECS`
names, per CLI, the event types and nested fields cotf's parsers
actually read (each spec cites the reading code), and
`parse_shape_sample` checks a sample output against it, raising
`ContractDrift` — field, expected type, actual value — instead of
letting a renamed event or a retyped field degrade into a silent
default downstream. `RECORDED_SAMPLES` holds representative samples
built from the shapes the parsers and existing test fixtures encode.

What can be checked live without credentials is narrower, and the
module says so rather than pretending otherwise: `--version` and
`--help` shapes for all three CLIs, plus `ollama list` when a server
answers. The model-call shapes (claude stream-json, codex rollout
JSONL) need an authenticated turn to produce, so live mode verifies
them against the recorded samples only. The nightly job runs
`python -m claude_on_the_fly.cli_contract check-shapes --live
--require-live`; preflight runs the live half as a warning.
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

Version = tuple[int, int, int]


@dataclass(frozen=True)
class CliContract:
    """The version range one CLI's output shapes were verified against.

    `floor` is the oldest version with recorded evidence behind the
    shapes this repo parses (or a hard requirement, for codex);
    `verified_through` is the newest version anyone has measured.
    Either may be None when no evidence is recorded yet — an open end
    warns about nothing, which is honest, and the nightly job's version
    printout is how the evidence to close it accumulates.
    """

    name: str
    floor: Version | None
    verified_through: Version | None
    evidence: str


# Evidence, not aspiration. Bump `verified_through` only after measuring
# the new release (the nightly job going red is the prompt to do so), and
# say in `evidence` where the measurement lives.
CLI_CONTRACTS: dict[str, CliContract] = {
    "claude": CliContract(
        name="claude",
        # 2.1.150 changed the --resume error wording backends/claude.py
        # matches on; older shapes are unmeasured. Measured since:
        # trust-dialog behaviour on 2.1.220 (docs/agent/backends.md),
        # session-file handling on 2.1.276 and the --system-prompt-file
        # flag's presence in 2.1.276/2.1.281 (backends/claude.py).
        # 2.1.353 (2026-12-21): a real `claude -p` turn's stream-json and
        # its session file after a /compact both parsed against the live
        # specs; --help and --version live probes ok.
        floor=(2, 1, 150),
        verified_through=(2, 1, 353),
        evidence="docs/agent/backends.md (2.1.220); backends/claude.py (2.1.150, 2.1.276, 2.1.281); live turn + /compact session file (2.1.353)",
    ),
    "codex": CliContract(
        name="codex",
        # Hard floor, enforced by preflight: --dangerously-bypass-hook-
        # trust needs 0.163.0 (docs/agent/backends.md, "Codex hook
        # trust"). Newest shape in the test suite is 0.167.0
        # (tests/test_preflight.py version-probe cases).
        # 0.179.0 (2026-12-21): 433 production rollouts on one deployment
        # checked against the live spec; 428 ok, 23 of them with
        # compaction. The 5 others are turns cut off before task_complete
        # (daemon restarts), not drift. --help and --version probes ok.
        floor=(0, 163, 0),
        verified_through=(0, 179, 0),
        evidence="docs/agent/backends.md + preflight._CODEX_MIN_VERSION (0.163.0); tests/test_preflight.py (0.167.0); production rollouts (0.179.0)",
    ),
    "ollama": CliContract(
        name="ollama",
        # No ollama version is recorded anywhere in the repo: every
        # measurement says "`ollama launch` worked" without naming the
        # release. The range stays open until the nightly job's
        # printout (or an operator report) gives a version to pin;
        # inventing bounds here would manufacture confidence.
        floor=None,
        verified_through=None,
        evidence="none recorded yet; nightly live-contract job prints the installed version",
    ),
}


@dataclass(frozen=True)
class CliVersion:
    """One parsed `--version` answer."""

    name: str
    version: Version
    # Semver prerelease suffix without the dash ("alpha.1"), or None for
    # a release build. A prerelease of the floor is below the floor —
    # the same rule preflight applies to codex 0.163.0-alpha.1.
    prerelease: str | None
    raw: str

    def __str__(self) -> str:
        text = format_version(self.version)
        if self.prerelease:
            text += f"-{self.prerelease}"
        return text


def format_version(version: Version) -> str:
    return ".".join(str(part) for part in version)


# One pattern per CLI, anchored so trailing garbage ("0.166.0garbage",
# which preflight rejects) does not parse, while the suffixes real
# builds carry do: "-alpha.1", "+build.1", " (build 1)", " (Claude
# Code)". Groups: major, minor, patch, prerelease-or-None.
_VERSION_PATTERNS: dict[str, re.Pattern[str]] = {
    # `claude --version` prints "2.1.220 (Claude Code)".
    "claude": re.compile(
        r"^(?:claude(?:-code)?\s+)?(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?=$|[+\s(])"
    ),
    # `codex --version` prints "codex-cli 0.163.0".
    "codex": re.compile(
        r"^codex(?:-cli)?\s+(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?=$|[+\s(])"
    ),
    # `ollama --version` prints "ollama version is 0.9.0" (older builds
    # omit "is"); a "Warning: could not connect..." line may precede it,
    # which is why parsing scans line by line.
    "ollama": re.compile(
        r"^ollama version(?: is)?\s+(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?=$|[+\s(])"
    ),
}


def _contract(name: str) -> CliContract:
    try:
        return CLI_CONTRACTS[name]
    except KeyError:
        known = ", ".join(sorted(CLI_CONTRACTS))
        raise ValueError(f"unknown CLI {name!r}; known: {known}") from None


def parse_version_output(name: str, text: str) -> CliVersion | None:
    """Parse one CLI's `--version` output, or None if no line matches.

    Scanning line by line rather than matching the whole blob is what
    lets a warning line ahead of the version (ollama without a running
    server) parse instead of reading as drift.
    """
    _contract(name)
    pattern = _VERSION_PATTERNS[name]
    for line in text.splitlines():
        match = pattern.match(line.strip())
        if match:
            major, minor, patch, prerelease = match.groups()
            return CliVersion(
                name=name,
                version=(int(major), int(minor), int(patch)),
                prerelease=prerelease,
                raw=line.strip(),
            )
    return None


def probe_cli_version(name: str, *, timeout: float = 10.0) -> CliVersion | None:
    """Run `<name> --version` and parse it; None when that fails.

    Never raises for a missing binary, a timeout, a non-zero exit or
    unparseable output — each is "version unknown", and the caller
    (preflight, the nightly job) decides what unknown means. An unknown
    CLI *name* is a programming error and does raise.
    """
    _contract(name)
    if shutil.which(name) is None:
        return None
    try:
        result = subprocess.run(
            [name, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return None
    if result.returncode != 0:
        return None
    # Some builds print the version to stderr; either stream counts.
    return parse_version_output(name, result.stdout) or parse_version_output(
        name, result.stderr
    )


@dataclass(frozen=True)
class ContractCheck:
    """The verdict on one installed CLI. `warn` never blocks startup."""

    name: str
    status: Literal["ok", "warn"]
    version: CliVersion | None
    message: str

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def check_version_range(name: str, version: CliVersion | None) -> ContractCheck:
    """Judge a parsed version against the verified range.

    Below the floor and above `verified_through` both warn: the first
    is a shape this repo no longer measures, the second is drift nobody
    has measured yet. Neither refuses — see the module docstring.
    """
    contract = _contract(name)
    if version is None:
        return ContractCheck(
            name=name,
            status="warn",
            version=None,
            message=(
                f"{name}: could not determine the installed version; "
                "output shapes are unverified against whatever is installed"
            ),
        )
    if contract.floor is not None and (
        version.version < contract.floor
        or (version.version == contract.floor and version.prerelease)
    ):
        return ContractCheck(
            name=name,
            status="warn",
            version=version,
            message=(
                f"{name} {version} is older than the oldest verified "
                f"version {format_version(contract.floor)}; output shapes "
                "may differ from what cotf parses"
            ),
        )
    if (
        contract.verified_through is not None
        and version.version > contract.verified_through
    ):
        return ContractCheck(
            name=name,
            status="warn",
            version=version,
            message=(
                f"{name} {version} is newer than the newest verified "
                f"version {format_version(contract.verified_through)}; "
                "output shapes may have drifted — measure it and bump "
                "CLI_CONTRACTS in cli_contract.py"
            ),
        )
    if contract.floor is None and contract.verified_through is None:
        detail = "no verified range recorded yet"
    else:
        floor = format_version(contract.floor) if contract.floor else "?"
        through = (
            format_version(contract.verified_through)
            if contract.verified_through
            else "?"
        )
        detail = f"verified range {floor}..{through}"
    return ContractCheck(
        name=name,
        status="ok",
        version=version,
        message=f"{name} {version} ({detail})",
    )


def check_cli_contract(name: str, *, timeout: float = 10.0) -> ContractCheck:
    """Probe the installed CLI and judge it in one call.

    This is the entry point preflight wiring wants: log `message` at
    info when `ok`, at warning otherwise, and start either way.
    """
    return check_version_range(name, probe_cli_version(name, timeout=timeout))


# ---------------------------------------------------------------------------
# Fixture markers
# ---------------------------------------------------------------------------

# `# cotf-cli-fixture: claude@2.1.220` — the comment prefix is whatever
# the host file uses; only the marker itself is matched.
FIXTURE_MARKER_RE = re.compile(
    r"cotf-cli-fixture:\s*([A-Za-z][A-Za-z0-9_-]*)@(\d+)\.(\d+)\.(\d+)"
    r"(?:-([0-9A-Za-z.-]+))?(?=$|[\s#\]])"
)


@dataclass(frozen=True)
class FixtureMarker:
    cli: str
    version: CliVersion
    line_no: int


def find_fixture_markers(text: str) -> list[FixtureMarker]:
    """Every `cotf-cli-fixture:` marker in `text`, in file order."""
    markers = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in FIXTURE_MARKER_RE.finditer(line):
            cli, major, minor, patch, prerelease = match.groups()
            markers.append(
                FixtureMarker(
                    cli=cli,
                    version=CliVersion(
                        name=cli,
                        version=(int(major), int(minor), int(patch)),
                        prerelease=prerelease,
                        raw=match.group(0),
                    ),
                    line_no=line_no,
                )
            )
    return markers


def check_fixture_text(
    text: str, *, source: str = "<text>", require_marker: bool = False
) -> list[str]:
    """Problems with the fixture markers in one file's text.

    A marker is a problem when it names an unknown CLI or a version
    outside that CLI's verified range — the fixture then claims a shape
    nobody has measured, or one the range has moved past. With
    `require_marker`, a file carrying no marker at all is also a
    problem; leave it off for files that merely may contain fixtures.
    """
    markers = find_fixture_markers(text)
    problems = []
    if require_marker and not markers:
        problems.append(
            f"{source}: no cotf-cli-fixture marker; record which CLI "
            "version this fixture's shape came from, e.g. "
            "'# cotf-cli-fixture: claude@2.1.220'"
        )
    for marker in markers:
        where = f"{source}:{marker.line_no}"
        if marker.cli not in CLI_CONTRACTS:
            known = ", ".join(sorted(CLI_CONTRACTS))
            problems.append(
                f"{where}: fixture marker names unknown CLI "
                f"{marker.cli!r}; known: {known}"
            )
            continue
        verdict = check_version_range(marker.cli, marker.version)
        if not verdict.ok:
            problems.append(f"{where}: {verdict.message}")
    return problems


def check_fixture_markers(
    paths: Iterable[Path | str], *, require_marker: bool = False
) -> list[str]:
    """`check_fixture_text` over files, problems in path order.

    An unreadable path is reported as a problem rather than raised:
    the caller is a lint-style sweep, and one vanished file should not
    hide the verdicts on the rest.
    """
    problems: list[str] = []
    for path in paths:
        try:
            text = Path(path).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            problems.append(f"{path}: cannot read fixture file: {exc}")
            continue
        problems.extend(
            check_fixture_text(text, source=str(path), require_marker=require_marker)
        )
    return problems


def check_all_cli_contracts(
    names: Sequence[str] = ("claude", "codex", "ollama"),
) -> list[ContractCheck]:
    """Probe and judge several CLIs; the nightly job's whole smoke test."""
    return [check_cli_contract(name) for name in names]


# ---------------------------------------------------------------------------
# Output shape contracts
# ---------------------------------------------------------------------------
#
# The specs below are deliberately only what cotf reads. Every field is
# here because a parser dereferences it, defaults it, or branches on it;
# `source` on each shape/event names that reader. A field cotf merely
# passes through is not contracted, and a field whose absence cotf
# already handles as a legitimate variant is optional — required means
# "if this stops arriving, some reading silently degrades" (a zeroed
# token count, an empty reply, a compaction misread as a dead turn),
# which is exactly the failure this contract exists to name instead.


class ContractDrift(ValueError):
    """A sample output no longer matches its recorded shape.

    Carries every problem found, not just the first: a drifted CLI
    usually breaks several fields at once, and fixing them one nightly
    run at a time is how a week of red happens. Each problem names the
    field, the expected shape, and what actually arrived.
    """

    def __init__(self, cli: str, shape: str, problems: Sequence[str]) -> None:
        self.cli = cli
        self.shape = shape
        self.problems = tuple(problems)
        bullets = "\n".join(f"  - {problem}" for problem in self.problems)
        super().__init__(f"{cli}/{shape} output shape drift:\n{bullets}")


@dataclass(frozen=True)
class FieldSpec:
    """One nested field a parser reads: dotted path, type, requiredness.

    Path segments are dict keys, `name[]` for "every element of the list
    at `name`", and `*` for "every value of the dict here" (claude's
    `modelUsage` is keyed by model name). Type names are JSON types,
    `|`-joined for the nullable variants the parsers accept. `int`
    excludes `bool`, which Python would otherwise accept as one.
    """

    path: str
    type_name: str
    required: bool = True


def _req(path: str, type_name: str) -> FieldSpec:
    return FieldSpec(path, type_name, required=True)


def _opt(path: str, type_name: str) -> FieldSpec:
    return FieldSpec(path, type_name, required=False)


@dataclass(frozen=True)
class EventSpec:
    """The fields contracted for one event type within a JSONL shape."""

    key: str
    fields: tuple[FieldSpec, ...] = ()
    source: str = ""


@dataclass(frozen=True)
class ShapeSpec:
    """One output shape of one CLI, and what cotf depends on in it.

    `kind` selects the parser: `jsonl` (one JSON object per line,
    discriminated into events), `help` (required tokens in `--help`
    text), `version` (the `--version` line), `ollama-list` (the
    `ollama list` table). For `jsonl`, `discriminator` is the chain of
    dotted paths whose string values name the event (`type` then
    `subtype` for claude, `type` then `payload.type` for codex), and
    `required_events` are the events whose absence — by rename or
    removal — is drift even when every line present is well-formed.
    """

    cli: str
    name: str
    kind: Literal["jsonl", "help", "version", "ollama-list"]
    source: str
    discriminator: tuple[str, ...] = ()
    common_fields: tuple[FieldSpec, ...] = ()
    events: tuple[EventSpec, ...] = ()
    required_events: frozenset[str] = frozenset()
    required_tokens: tuple[str, ...] = ()

    @property
    def event_specs(self) -> dict[str, EventSpec]:
        return {event.key: event for event in self.events}


# Token counts claude reports in both the assistant message usage and
# the result envelope usage; backends/claude.py sums exactly these.
_CLAUDE_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
)
# backends/codex.py `_CODEX_USAGE_FIELDS`, read off token_count events.
_CODEX_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _usage_fields(prefix: str, names: Sequence[str], *, required: bool) -> tuple:
    make = _req if required else _opt
    return tuple(make(f"{prefix}.{name}", "int") for name in names)


SHAPE_SPECS: dict[tuple[str, str], ShapeSpec] = {
    (spec.cli, spec.name): spec
    for spec in (
        # -- claude ---------------------------------------------------
        ShapeSpec(
            cli="claude",
            name="stream-json",
            kind="jsonl",
            source=(
                "agent._fold / agent.InterimRelay / agent._consume parse "
                "`claude -p --output-format stream-json`; "
                "backends/claude.py consumes the result envelope and "
                "_probe_skills reads the system/init line"
            ),
            discriminator=("type", "subtype"),
            common_fields=(_req("type", "str"), _opt("subtype", "str")),
            required_events=frozenset({"system:init", "assistant", "result"}),
            events=(
                EventSpec(
                    "system:init",
                    fields=(
                        _req("skills", "list"),
                        _req("skills[]", "str"),
                        _req("plugins", "list"),
                        _req("plugins[].name", "str"),
                        _req("plugins[].path", "str"),
                    ),
                    source="backends/claude.py _probe_skills/_skill_descriptions",
                ),
                EventSpec(
                    "system:status",
                    fields=(
                        _req("status", "str|null"),
                        _opt("compact_result", "str"),
                        _opt("compact_error", "str"),
                    ),
                    source="agent._fold compaction bookends",
                ),
                EventSpec(
                    "assistant",
                    fields=(
                        _opt("parent_tool_use_id", "str|null"),
                        _req("message", "dict"),
                        _opt("message.model", "str"),
                        _req("message.content", "list"),
                        _opt("message.usage", "dict"),
                    ),
                    source=(
                        "agent._fold (usage/model/text/tool_use blocks) and "
                        "agent.InterimRelay (parent_tool_use_id, text blocks); "
                        "content-block fields are conditional and checked in "
                        "_claude_block_problems"
                    ),
                ),
                EventSpec(
                    "user",
                    fields=(_req("message", "dict"), _opt("message.content", "list")),
                    source="tool-result lines the fold steps over",
                ),
                EventSpec(
                    "result",
                    fields=(
                        _req("subtype", "str"),
                        _req("result", "str"),
                        _req("is_error", "bool"),
                        _req("total_cost_usd", "number"),
                        _req("duration_ms", "int"),
                        _req("usage", "dict"),
                        *_usage_fields("usage", _CLAUDE_USAGE_FIELDS, required=True),
                        _req("modelUsage", "dict"),
                        _req("modelUsage.*.contextWindow", "int"),
                        _req("modelUsage.*.inputTokens", "int"),
                        _req("modelUsage.*.outputTokens", "int"),
                        _req("modelUsage.*.cacheReadInputTokens", "int"),
                    ),
                    source=(
                        "backends/claude.py run/_billable_usage/"
                        "_native_context_fields/_extract_tokens; quota.claude_error "
                        "(is_error/subtype)"
                    ),
                ),
            ),
        ),
        ShapeSpec(
            cli="claude",
            name="session-jsonl",
            kind="jsonl",
            source=(
                "backends/claude.py _last_compact_boundary scans the session "
                "transcript for the compact_boundary record"
            ),
            discriminator=("type", "subtype"),
            common_fields=(_req("type", "str"), _opt("subtype", "str")),
            required_events=frozenset({"system:compact_boundary"}),
            events=(
                EventSpec(
                    "system:compact_boundary",
                    fields=(
                        _req("compactMetadata", "dict"),
                        _opt("compactMetadata.trigger", "str"),
                        _req("compactMetadata.preTokens", "int"),
                        _opt("compactMetadata.postTokens", "int"),
                        _opt("compactMetadata.durationMs", "int"),
                    ),
                    source="backends/claude.py _compaction_from",
                ),
                EventSpec(
                    "user",
                    fields=(
                        _req("message", "dict"),
                        _opt("message.content", "list|str"),
                    ),
                    source="ordinary transcript lines the scan steps over",
                ),
                EventSpec(
                    "assistant",
                    fields=(_req("message", "dict"),),
                    source="ordinary transcript lines the scan steps over",
                ),
            ),
        ),
        ShapeSpec(
            cli="claude",
            name="help",
            kind="help",
            source=(
                "flags cotf passes that claude documents in --help "
                "(backends/claude.py _native_base_argv, permissions.claude_argv); "
                "--system-prompt-file is deliberately absent: it is hidden "
                "from --help (see _system_prompt_args)"
            ),
            required_tokens=(
                "--output-format",
                "--verbose",
                "--permission-mode",
                "--model",
                "--resume",
                "--effort",
            ),
        ),
        ShapeSpec(
            cli="claude",
            name="version",
            kind="version",
            source="cli_contract.parse_version_output / preflight version probe",
        ),
        # -- codex ----------------------------------------------------
        ShapeSpec(
            cli="codex",
            name="rollout-jsonl",
            kind="jsonl",
            source=(
                "backends/codex.py parse_codex_rollout/_quota_evidence/"
                "_RolloutFollower/_CompactionWatch read the rollout JSONL; "
                "transcript.extract_codex* read turn_context and the "
                "user/agent message events"
            ),
            discriminator=("type", "payload.type"),
            common_fields=(_req("type", "str"), _req("payload", "dict")),
            required_events=frozenset(
                {
                    "session_meta",
                    "turn_context",
                    "response_item:message",
                    "event_msg:item_completed",
                    "event_msg:token_count",
                    "event_msg:task_complete",
                }
            ),
            events=(
                EventSpec(
                    "session_meta",
                    fields=(
                        _req("payload.session_id", "str"),
                        _opt("payload.cwd", "str"),
                    ),
                    source="parse_codex_rollout thread id; transcript rollout lookup",
                ),
                EventSpec(
                    "turn_context",
                    fields=(_req("payload.model", "str"),),
                    source="transcript.extract_codex_model",
                ),
                EventSpec(
                    "compacted",
                    source="backends/codex.py _CompactionWatch success evidence",
                ),
                EventSpec(
                    "response_item:message",
                    fields=(
                        _req("payload.role", "str"),
                        _req("payload.content", "list"),
                        _req("payload.content[].type", "str"),
                        _req("payload.content[].text", "str"),
                    ),
                    source="parse_codex_rollout last-assistant text",
                ),
                EventSpec(
                    "response_item:function_call",
                    fields=(
                        _req("payload.name", "str"),
                        _req("payload.call_id", "str"),
                    ),
                    source="parse_codex_rollout/_quota_evidence tool calls",
                ),
                EventSpec(
                    "response_item:custom_tool_call",
                    fields=(
                        _req("payload.name", "str"),
                        _req("payload.call_id", "str"),
                    ),
                    source="parse_codex_rollout/_quota_evidence tool calls",
                ),
                EventSpec(
                    "response_item:local_shell_call",
                    fields=(_req("payload.call_id", "str"),),
                    source="pre-0.149 spelling; carries no name (backends/codex.py)",
                ),
                EventSpec(
                    "response_item:function_call_output",
                    fields=(_req("payload.call_id", "str"),),
                    source="_quota_evidence resume readiness",
                ),
                EventSpec(
                    "response_item:custom_tool_call_output",
                    fields=(_req("payload.call_id", "str"),),
                    source="_quota_evidence resume readiness",
                ),
                EventSpec(
                    "response_item:reasoning",
                    source="stepped over by parse_codex_rollout",
                ),
                EventSpec(
                    "event_msg:item_started",
                    fields=(
                        _req("payload.item", "dict"),
                        _req("payload.item.type", "str"),
                        _opt("payload.item.id", "str"),
                    ),
                    source="_quota_evidence tools-started",
                ),
                EventSpec(
                    "event_msg:item_completed",
                    fields=(
                        _req("payload.item", "dict"),
                        _req("payload.item.type", "str"),
                        _opt("payload.item.id", "str"),
                        _opt("payload.item.phase", "str"),
                        _opt("payload.item.content", "list"),
                    ),
                    source=(
                        "parse_codex_rollout tool counts; _RolloutFollower "
                        "AgentMessage narration (conditional fields in "
                        "_codex_item_problems)"
                    ),
                ),
                EventSpec(
                    "event_msg:token_count",
                    fields=(
                        _req("payload.info", "dict"),
                        _req("payload.info.last_token_usage", "dict"),
                        *_usage_fields(
                            "payload.info.last_token_usage",
                            _CODEX_USAGE_FIELDS,
                            required=True,
                        ),
                        _opt("payload.info.total_token_usage", "dict"),
                        *_usage_fields(
                            "payload.info.total_token_usage",
                            _CODEX_USAGE_FIELDS,
                            required=False,
                        ),
                    ),
                    source="parse_codex_rollout usage; transcript.extract_codex_usage_events",
                ),
                EventSpec(
                    "event_msg:task_complete",
                    fields=(
                        _req("payload.last_agent_message", "str"),
                        _opt("payload.error", "dict|str|null"),
                    ),
                    source="parse_codex_rollout completion/body/error",
                ),
                EventSpec(
                    "event_msg:turn_aborted",
                    fields=(_req("payload.reason", "str"),),
                    source="parse_codex_rollout terminal failure",
                ),
                EventSpec(
                    "event_msg:error",
                    fields=(_opt("payload.message", "str"),),
                    source="_quota_evidence via quota.provider_exhausted(payload)",
                ),
                EventSpec(
                    "event_msg:user_message",
                    fields=(_req("payload.message", "str"),),
                    source="transcript.extract_codex",
                ),
                EventSpec(
                    "event_msg:agent_message",
                    fields=(_req("payload.message", "str"),),
                    source="transcript.extract_codex",
                ),
            ),
        ),
        ShapeSpec(
            cli="codex",
            name="help",
            kind="help",
            source=(
                "subcommands and flags cotf passes to the interactive entry "
                "point (backends/codex.py _interactive_argv, permissions.codex_argv)"
            ),
            required_tokens=(
                "exec",
                "resume",
                "--dangerously-bypass-approvals-and-sandbox",
                "--dangerously-bypass-hook-trust",
                "--model",
                "--cd",
            ),
        ),
        ShapeSpec(
            cli="codex",
            name="exec-help",
            kind="help",
            source=(
                "flags cotf passes to `codex exec` (backends/codex.py "
                "_base_argv); --yolo is deliberately absent: it is not in "
                "exec --help, so requiring it would fail a healthy CLI"
            ),
            required_tokens=(
                "resume",
                "--skip-git-repo-check",
                "--dangerously-bypass-hook-trust",
                "--model",
                "--cd",
            ),
        ),
        ShapeSpec(
            cli="codex",
            name="version",
            kind="version",
            source="cli_contract.parse_version_output / preflight._check_codex_version",
        ),
        # -- ollama ---------------------------------------------------
        # cotf never parses an ollama model response: `ollama launch`
        # wraps claude/codex, whose shapes are contracted above. What
        # cotf reads from ollama itself is the version line, the help
        # surface naming the subcommands it invokes, and the `ollama
        # list` table whose first column is the model name.
        ShapeSpec(
            cli="ollama",
            name="list",
            kind="ollama-list",
            source=(
                "preflight.check_ollama_mode and model_command._ollama_models "
                "skip the header line and read column 1 of each row as a "
                "model name"
            ),
        ),
        ShapeSpec(
            cli="ollama",
            name="help",
            kind="help",
            source="subcommands cotf invokes: agent.OllamaLauncher, preflight list probe",
            required_tokens=("launch", "list"),
        ),
        ShapeSpec(
            cli="ollama",
            name="version",
            kind="version",
            source="cli_contract.parse_version_output",
        ),
    )
}


# Representative samples, built from the shapes the parsers read and
# the fixtures already in the test suite — not captured from a live
# authenticated turn, and not invented beyond those sources:
#
# - claude/stream-json: event/field shapes from agent._fold and
#   tests/test_agent.py (_result_line, _assistant_line, compaction
#   status events), system/init from backends/claude.py _probe_skills,
#   result usage/modelUsage from backends/claude.py's readers.
# - claude/session-jsonl: tests/test_claude_backend.py _write_transcript.
# - codex/rollout-jsonl: tests/test_codex_backend.py record builders
#   (_session_meta, _item, _tool_call, _assistant_text, _token_count,
#   _task_complete) plus turn_context from transcript.extract_codex_model.
# - ollama/list: tests/test_model_command.py OLLAMA_LIST and
#   tests/test_preflight.py's NAME/ID/SIZE/MODIFIED table.
#
# Help/version text is not recorded here: a hand-written help page
# would only ever agree with itself. Those shapes are checked live.
RECORDED_SAMPLES: dict[tuple[str, str], str] = {
    ("claude", "stream-json"): (
        '{"type": "system", "subtype": "init", "skills": ["cq"],'
        ' "plugins": [{"name": "demo", "path": "/tmp/demo-plugin"}]}\n'
        '{"type": "assistant", "parent_tool_use_id": null, "message":'
        ' {"model": "claude-sonnet-5", "content":'
        ' [{"type": "text", "text": "working on it"}],'
        ' "usage": {"input_tokens": 1200, "output_tokens": 40,'
        ' "cache_read_input_tokens": 800, "cache_creation_input_tokens": 100}}}\n'
        '{"type": "assistant", "parent_tool_use_id": null, "message":'
        ' {"model": "claude-sonnet-5", "content":'
        ' [{"type": "tool_use", "id": "toolu_1", "name": "Skill",'
        ' "input": {"skill": "cq"}}],'
        ' "usage": {"input_tokens": 1500, "output_tokens": 60,'
        ' "cache_read_input_tokens": 900, "cache_creation_input_tokens": 0}}}\n'
        '{"type": "user", "message": {"content": []}}\n'
        '{"type": "system", "subtype": "status", "status": "compacting"}\n'
        '{"type": "system", "subtype": "status", "status": null,'
        ' "compact_result": "success"}\n'
        '{"type": "result", "subtype": "success", "result": "done",'
        ' "is_error": false, "total_cost_usd": 0.0123, "duration_ms": 4321,'
        ' "usage": {"input_tokens": 2700, "output_tokens": 100,'
        ' "cache_read_input_tokens": 1700, "cache_creation_input_tokens": 100},'
        ' "modelUsage": {"claude-sonnet-5": {"contextWindow": 200000,'
        ' "inputTokens": 2700, "outputTokens": 100,'
        ' "cacheReadInputTokens": 1700}}}\n'
    ),
    ("claude", "session-jsonl"): (
        '{"type": "user", "message": {"content": "hi"}}\n'
        '{"type": "system", "subtype": "compact_boundary",'
        ' "compactMetadata": {"trigger": "manual", "preTokens": 48939,'
        ' "postTokens": 5162, "durationMs": 10842}}\n'
    ),
    ("codex", "rollout-jsonl"): (
        '{"type": "session_meta", "payload":'
        ' {"session_id": "thread-abc", "cwd": "/tmp/ws"}}\n'
        '{"type": "turn_context", "payload": {"model": "gpt-5.6-luna"}}\n'
        '{"type": "response_item", "payload": {"type": "message",'
        ' "role": "assistant", "content":'
        ' [{"type": "output_text", "text": "pong"}]}}\n'
        '{"type": "response_item", "payload": {"type": "function_call",'
        ' "name": "exec", "call_id": "call-1"}}\n'
        '{"type": "response_item", "payload":'
        ' {"type": "function_call_output", "call_id": "call-1"}}\n'
        '{"type": "event_msg", "payload": {"type": "item_completed",'
        ' "item": {"type": "CommandExecution", "id": "exec-1"}}}\n'
        '{"type": "event_msg", "payload": {"type": "item_completed",'
        ' "item": {"type": "AgentMessage", "id": "msg-1",'
        ' "phase": "final_answer",'
        ' "content": [{"type": "Text", "text": "pong"}]}}}\n'
        '{"type": "event_msg", "payload": {"type": "token_count", "info":'
        ' {"last_token_usage": {"input_tokens": 100,'
        ' "cached_input_tokens": 20, "cache_write_input_tokens": 10,'
        ' "output_tokens": 5, "reasoning_output_tokens": 3},'
        ' "total_token_usage": {"input_tokens": 100,'
        ' "cached_input_tokens": 20, "cache_write_input_tokens": 10,'
        ' "output_tokens": 5, "reasoning_output_tokens": 3}}}}\n'
        '{"type": "event_msg", "payload": {"type": "task_complete",'
        ' "last_agent_message": "pong"}}\n'
    ),
    ("ollama", "list"): (
        "NAME            ID              SIZE      MODIFIED\n"
        "qwen3:8b        111222333444    4.7 GB    2 days ago\n"
    ),
}


@dataclass(frozen=True)
class ShapeParseResult:
    """A sample that matched its shape, and what was seen in it.

    `unknown_events` is the not-silent part for events cotf does not
    read: they are named here rather than dropped, so a caller feeding
    a real stream can see the vocabulary growing. They only become
    drift under `strict_unknown` (the recorded-sample check, where the
    sample is curated and an unknown event means spec and sample have
    parted ways) or when a required event goes missing alongside them,
    which is what a rename looks like.
    """

    cli: str
    shape: str
    counts: dict[str, int] = field(default_factory=dict)
    unknown_events: tuple[str, ...] = ()
    detail: str = ""


def _describe(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return f"bool {value}"
    if isinstance(value, str):
        text = value if len(value) <= 40 else value[:37] + "..."
        return f"str {text!r}"
    if isinstance(value, (int, float)):
        return f"{type(value).__name__} {value}"
    if isinstance(value, list):
        return f"list ({len(value)} items)"
    if isinstance(value, dict):
        keys = ", ".join(sorted(str(k) for k in value)[:6])
        return f"dict (keys: {keys})" if keys else "dict (empty)"
    return type(value).__name__


def _type_matches(value: Any, type_name: str) -> bool:
    for alternative in type_name.split("|"):
        if alternative == "null" and value is None:
            return True
        if alternative == "str" and isinstance(value, str):
            return True
        if alternative == "bool" and isinstance(value, bool):
            return True
        if (
            alternative == "int"
            and isinstance(value, int)
            and not isinstance(value, bool)
        ):
            return True
        if (
            alternative == "number"
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        ):
            return True
        if alternative == "dict" and isinstance(value, dict):
            return True
        if alternative == "list" and isinstance(value, list):
            return True
    return False


# One resolved field location: (found, value, concrete path). `found`
# is False both for a missing key and for a parent of the wrong type;
# in the latter case `value` is the parent, so the problem can say
# what was actually there instead of just "missing".
_Resolved = tuple[bool, Any, str]


def _resolve(value: Any, segments: Sequence[str], path: str) -> list[_Resolved]:
    if not segments:
        return [(True, value, path)]
    segment, rest = segments[0], segments[1:]
    if segment == "*":
        if not isinstance(value, dict):
            return [(False, value, path)]
        resolved: list[_Resolved] = []
        for key in sorted(value, key=str):
            resolved.extend(_resolve(value[key], rest, f"{path}.{key}"))
        return resolved
    if segment.endswith("[]"):
        name = segment[:-2]
        if name:
            if not isinstance(value, dict) or name not in value:
                return [(False, value, f"{path}.{name}" if path else name)]
            value = value[name]
            path = f"{path}.{name}" if path else name
        if not isinstance(value, list):
            return [(False, value, path)]
        resolved = []
        for index, element in enumerate(value):
            resolved.extend(_resolve(element, rest, f"{path}[{index}]"))
        return resolved
    child_path = f"{path}.{segment}" if path else segment
    if not isinstance(value, dict) or segment not in value:
        return [(False, value, child_path)]
    return _resolve(value[segment], rest, child_path)


def _field_problems(record: dict, fields: Sequence[FieldSpec], where: str) -> list[str]:
    """Problems for one record's fields, ancestors checked first.

    When an ancestor field already failed (say `message` arrived as a
    string), its descendants are skipped: one problem naming the break
    beats five restating it. An empty list/dict expansion (`skills[]`
    over `[]`) is vacuously satisfied — no elements, nothing to type.
    """
    problems: list[str] = []
    failed: list[str] = []
    for spec in sorted(fields, key=lambda f: (f.path.count("."), f.path)):
        if any(
            spec.path.startswith(prefix + ".") or spec.path.startswith(prefix + "[")
            for prefix in failed
        ):
            continue
        field_failed = False
        for found, value, concrete in _resolve(record, spec.path.split("."), ""):
            if not found:
                if spec.required:
                    actual = (
                        "missing"
                        if isinstance(value, dict)
                        else f"unreachable under {_describe(value)}"
                    )
                    problems.append(
                        f"{where}: field '{concrete}' expected "
                        f"{spec.type_name}, got {actual}"
                    )
                    field_failed = True
            elif not _type_matches(value, spec.type_name):
                problems.append(
                    f"{where}: field '{concrete}' expected "
                    f"{spec.type_name}, got {_describe(value)}"
                )
                field_failed = True
        if field_failed:
            failed.append(spec.path)
    return problems


def _dig(record: dict, dotted: str) -> Any:
    value: Any = record
    for segment in dotted.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(segment)
    return value


def _event_key(spec: ShapeSpec, record: dict) -> str:
    parts: list[str] = []
    for dotted in spec.discriminator:
        value = _dig(record, dotted)
        if not isinstance(value, str) or not value:
            break
        parts.append(value)
    return ":".join(parts) if parts else "<no-type>"


# Item types backends/codex.py observed across local rollouts. An
# unknown item type is counted as a tool there on purpose, so here it
# is reported as unknown vocabulary, never as drift.
_CODEX_ITEM_TYPES = frozenset(
    {
        "AgentMessage",
        "CollabAgentToolCall",
        "CommandExecution",
        "ContextCompaction",
        "Extension",
        "FileChange",
        "ImageView",
        "Reasoning",
        "UserMessage",
    }
)
# Content-block types agent._fold / InterimRelay branch on. Thinking
# blocks carry their payload under `thinking`, which transcript.py
# relies on; the relay's text filter is what keeps them out of chat.
_CLAUDE_BLOCK_TYPES = frozenset({"text", "thinking", "tool_use"})


def _conditional_problems(
    spec: ShapeSpec,
    events: Sequence[tuple[str, dict, int]],
) -> tuple[list[str], list[str]]:
    """Field checks that depend on a sibling discriminator value.

    These do not fit the flat FieldSpec list (a text block owes `text`,
    a tool_use block owes `name`/`input`), so they live here, keyed by
    shape, with the same expected-vs-actual problem wording. Returns
    (problems, unknown vocabulary).
    """
    problems: list[str] = []
    unknown: list[str] = []
    for key, record, line_no in events:
        where = f"line {line_no} event {key}"
        if (spec.cli, spec.name) == ("claude", "stream-json"):
            if key == "assistant":
                usage = _dig(record, "message.usage")
                if isinstance(usage, dict):
                    problems.extend(
                        _field_problems(
                            usage,
                            tuple(_req(name, "int") for name in _CLAUDE_USAGE_FIELDS),
                            f"{where} field 'message.usage'",
                        )
                    )
                content = _dig(record, "message.content")
                if isinstance(content, list):
                    for index, block in enumerate(content):
                        block_where = f"{where} field 'message.content[{index}]'"
                        if not isinstance(block, dict):
                            problems.append(
                                f"{block_where} expected dict, got {_describe(block)}"
                            )
                            continue
                        block_type = block.get("type")
                        if not isinstance(block_type, str) or not block_type:
                            actual = (
                                _describe(block_type) if "type" in block else "missing"
                            )
                            problems.append(
                                f"{where} field "
                                f"'message.content[{index}].type' expected "
                                f"str, got {actual}"
                            )
                        elif block_type == "text":
                            problems.extend(
                                _field_problems(
                                    block, (_req("text", "str"),), block_where
                                )
                            )
                        elif block_type == "thinking":
                            problems.extend(
                                _field_problems(
                                    block, (_req("thinking", "str"),), block_where
                                )
                            )
                        elif block_type == "tool_use":
                            problems.extend(
                                _field_problems(
                                    block,
                                    (_req("name", "str"), _req("input", "dict")),
                                    block_where,
                                )
                            )
                        elif block_type not in _CLAUDE_BLOCK_TYPES:
                            unknown.append(f"assistant block:{block_type}")
            if key == "result":
                model_usage = record.get("modelUsage")
                if isinstance(model_usage, dict) and not model_usage:
                    problems.append(
                        f"{where}: field 'modelUsage' expected a non-empty "
                        "dict keyed by model, got dict (empty)"
                    )
        if (spec.cli, spec.name) == ("codex", "rollout-jsonl"):
            if key in ("event_msg:item_started", "event_msg:item_completed"):
                item = _dig(record, "payload.item")
                if isinstance(item, dict):
                    item_type = item.get("type")
                    if isinstance(item_type, str) and item_type:
                        if item_type not in _CODEX_ITEM_TYPES:
                            unknown.append(f"item:{item_type}")
                        if item_type == "AgentMessage" and key.endswith(
                            "item_completed"
                        ):
                            # _RolloutFollower narrates from content and
                            # suppresses the final answer by phase; either
                            # field going missing silently changes what
                            # the chat sees.
                            problems.extend(
                                _field_problems(
                                    item,
                                    (
                                        _req("phase", "str"),
                                        _req("content", "list"),
                                        _req("content[].type", "str"),
                                        _req("content[].text", "str"),
                                    ),
                                    f"{where} field 'payload.item'",
                                )
                            )
            if key == "event_msg:task_complete":
                failure = _dig(record, "payload.error")
                if isinstance(failure, dict):
                    problems.extend(
                        _field_problems(
                            failure,
                            (_opt("message", "str"),),
                            f"{where} field 'payload.error'",
                        )
                    )
    return problems, unknown


def _parse_jsonl_shape(
    spec: ShapeSpec, text: str, *, strict_unknown: bool
) -> ShapeParseResult:
    problems: list[str] = []
    unknown: list[str] = []
    counts: dict[str, int] = {}
    events: list[tuple[str, dict, int]] = []
    # JSONL records end at \n only. JSON allows U+2028 and U+0085 raw inside a
    # string, and str.splitlines() would break the record there.
    lines = [line for line in text.split("\n") if line.strip()]
    if not lines:
        problems.append(
            f"expected JSONL with at least the required events "
            f"{sorted(spec.required_events)}, got empty output"
        )
    for line_no, line in enumerate(text.split("\n"), start=1):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError as exc:
            problems.append(
                f"line {line_no}: expected one JSON object per line, "
                f"got invalid JSON ({exc.msg})"
            )
            continue
        if not isinstance(record, dict):
            problems.append(
                f"line {line_no}: expected a JSON object, got {_describe(record)}"
            )
            continue
        key = _event_key(spec, record)
        # The discriminator chain is a maximum, not a requirement: a
        # claude result line carries subtype "success" but is contracted
        # as plain "result", so fall back to the longest known prefix.
        # An unknown subtype on a known type (system:api_retry) stays
        # unknown in full, which is what makes a rename visible.
        parts = key.split(":")
        for end in range(len(parts), 0, -1):
            candidate = ":".join(parts[:end])
            if candidate in spec.event_specs:
                key = candidate
                break
        counts[key] = counts.get(key, 0) + 1
        events.append((key, record, line_no))
        where = f"line {line_no} event {key}"
        problems.extend(_field_problems(record, spec.common_fields, where))
        event_spec = spec.event_specs.get(key)
        if event_spec is None:
            unknown.append(key)
        else:
            problems.extend(_field_problems(record, event_spec.fields, where))
    extra_problems, extra_unknown = _conditional_problems(spec, events)
    problems.extend(extra_problems)
    unknown.extend(extra_unknown)
    for required in sorted(spec.required_events):
        if counts.get(required, 0) == 0:
            present = ", ".join(sorted(counts)) or "none"
            problems.append(
                f"expected at least one '{required}' event, got none "
                f"(events present: {present})"
            )
    if strict_unknown:
        known = ", ".join(sorted(spec.event_specs))
        # Codex item types are exempt: backends/codex.py counts an
        # unknown item type as a tool on purpose, so a new one is
        # vocabulary growth to report, never drift — even in a sample.
        for name in sorted({u for u in unknown if not u.startswith("item:")}):
            problems.append(
                f"unknown event '{name}' is not in the shape spec "
                f"(known: {known}); a renamed critical event looks "
                "exactly like this"
            )
    if problems:
        raise ContractDrift(spec.cli, spec.name, problems)
    detail = f"{len(lines)} lines, events: " + ", ".join(
        f"{key}x{count}" for key, count in sorted(counts.items())
    )
    return ShapeParseResult(
        cli=spec.cli,
        shape=spec.name,
        counts=counts,
        unknown_events=tuple(sorted(set(unknown))),
        detail=detail,
    )


def _parse_help_shape(spec: ShapeSpec, text: str) -> ShapeParseResult:
    if not text.strip():
        raise ContractDrift(
            spec.cli,
            spec.name,
            [
                f"expected --help text containing "
                f"{list(spec.required_tokens)}, got empty output"
            ],
        )
    problems = []
    for token in spec.required_tokens:
        # Flag tokens must not match as a prefix of a longer flag
        # (--model must not be satisfied by --model-provider); bare
        # subcommand words match on word boundaries.
        if not re.search(rf"(?<![\w-]){re.escape(token)}(?![\w-])", text):
            problems.append(
                f"expected --help text to contain '{token}' "
                "(a surface cotf invokes), got help text without it"
            )
    if problems:
        raise ContractDrift(spec.cli, spec.name, problems)
    return ShapeParseResult(
        cli=spec.cli,
        shape=spec.name,
        counts={token: 1 for token in spec.required_tokens},
        detail=f"help names {', '.join(spec.required_tokens)}",
    )


_VERSION_EXAMPLES = {
    "claude": "2.1.220 (Claude Code)",
    "codex": "codex-cli 0.163.0",
    "ollama": "ollama version is 0.9.0",
}


def _parse_version_shape(spec: ShapeSpec, text: str) -> ShapeParseResult:
    parsed = parse_version_output(spec.cli, text)
    if parsed is None:
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        got = f"str {first!r}" if first else "empty output"
        raise ContractDrift(
            spec.cli,
            spec.name,
            [
                f"expected a --version line shaped like "
                f"{_VERSION_EXAMPLES[spec.cli]!r}, got {got}"
            ],
        )
    return ShapeParseResult(
        cli=spec.cli,
        shape=spec.name,
        counts={"version": 1},
        detail=f"{spec.cli} {parsed}",
    )


def _parse_ollama_list_shape(spec: ShapeSpec, text: str) -> ShapeParseResult:
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        raise ContractDrift(
            spec.cli,
            spec.name,
            [
                "expected an `ollama list` table headed by "
                "'NAME ... ID ... SIZE ...', got empty output"
            ],
        )
    problems: list[str] = []
    header = lines[0].split()
    # The readers skip line 1 unconditionally and take column 1 of the
    # rest as model names, so the header being first, and NAME being
    # its first column, is the whole contract. ID/SIZE presence is the
    # evidence this is the table and not some other first line (a
    # warning, an error) that would eat a model or invent one.
    if not header or header[0] != "NAME" or "ID" not in header or "SIZE" not in header:
        problems.append(
            f"line 1: expected table header starting 'NAME' and naming "
            f"'ID' and 'SIZE', got str {lines[0].strip()!r}"
        )
    models = 0
    for line_no, line in enumerate(lines[1:], start=2):
        columns = line.split()
        if len(columns) < 3:
            problems.append(
                f"line {line_no}: expected a model row with at least "
                f"NAME/ID/SIZE columns, got str {line.strip()!r}"
            )
        else:
            models += 1
    if problems:
        raise ContractDrift(spec.cli, spec.name, problems)
    return ShapeParseResult(
        cli=spec.cli,
        shape=spec.name,
        counts={"models": models},
        detail=f"header ok, {models} model row(s)",
    )


def shape_spec(cli: str, shape: str) -> ShapeSpec:
    """The spec for one CLI shape; unknown names are programming errors."""
    _contract(cli)
    try:
        return SHAPE_SPECS[(cli, shape)]
    except KeyError:
        known = ", ".join(sorted(name for owner, name in SHAPE_SPECS if owner == cli))
        raise ValueError(f"unknown shape {shape!r} for {cli}; known: {known}") from None


def parse_shape_sample(
    cli: str, shape: str, text: str, *, strict_unknown: bool = False
) -> ShapeParseResult:
    """Check one sample output against its shape contract.

    Raises `ContractDrift` listing every mismatch (missing field,
    retyped field, missing/renamed required event, empty or non-JSON
    output) with expected vs actual. Unknown non-critical events are
    returned in `unknown_events`, not silently dropped; pass
    `strict_unknown=True` for curated samples, where any unknown event
    is itself drift.
    """
    spec = shape_spec(cli, shape)
    if spec.kind == "jsonl":
        return _parse_jsonl_shape(spec, text, strict_unknown=strict_unknown)
    if spec.kind == "help":
        return _parse_help_shape(spec, text)
    if spec.kind == "version":
        return _parse_version_shape(spec, text)
    return _parse_ollama_list_shape(spec, text)


@dataclass(frozen=True)
class ShapeCheckResult:
    """The verdict on one shape from one source.

    `drift` means the output arrived and did not match. `unavailable`
    means the live probe could not run at all (CLI not installed, or
    `ollama list` with no server answering) — kept distinct so a
    missing binary is never reported as a shape change, and so the
    caller decides whether unavailable is a skip (a developer laptop)
    or a failure (the nightly job, which just installed the CLIs).
    """

    cli: str
    shape: str
    source: Literal["recorded", "live"]
    status: Literal["ok", "drift", "unavailable"]
    problems: tuple[str, ...] = ()
    detail: str = ""
    unknown_events: tuple[str, ...] = ()

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def check_shape_sample(
    cli: str,
    shape: str,
    text: str,
    *,
    source: Literal["recorded", "live"] = "recorded",
    strict_unknown: bool = False,
) -> ShapeCheckResult:
    """`parse_shape_sample` as a verdict instead of an exception."""
    try:
        parsed = parse_shape_sample(cli, shape, text, strict_unknown=strict_unknown)
    except ContractDrift as drift:
        return ShapeCheckResult(
            cli=cli,
            shape=shape,
            source=source,
            status="drift",
            problems=drift.problems,
        )
    return ShapeCheckResult(
        cli=cli,
        shape=shape,
        source=source,
        status="ok",
        detail=parsed.detail,
        unknown_events=parsed.unknown_events,
    )


def check_recorded_shapes(
    clis: Sequence[str] = ("claude", "codex", "ollama"),
) -> list[ShapeCheckResult]:
    """Every recorded sample against its spec, strict about unknowns.

    This is the half that covers the model-call shapes. It proves the
    specs and samples still agree with each other — it cannot prove a
    new CLI release still emits them, which is what the live half and
    the version range are for.
    """
    return [
        check_shape_sample(cli, shape, sample, strict_unknown=True)
        for (cli, shape), sample in sorted(RECORDED_SAMPLES.items())
        if cli in clis
    ]


# Live probes that need no credentials and spend no tokens: version
# and help surfaces for all three CLIs, plus `ollama list`. There is
# deliberately no live stream-json/rollout probe — producing one takes
# an authenticated model turn, and a nightly job holding real agent
# credentials to test output shapes would be a liability (see ci.yml).
_LIVE_PROBES: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
    "claude": (("version", ("--version",)), ("help", ("--help",))),
    "codex": (
        ("version", ("--version",)),
        ("help", ("--help",)),
        ("exec-help", ("exec", "--help")),
    ),
    "ollama": (
        ("version", ("--version",)),
        ("help", ("--help",)),
        ("list", ("list",)),
    ),
}

_Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def check_live_shapes(
    name: str,
    *,
    timeout: float = 15.0,
    runner: _Runner | None = None,
    which: Callable[[str], str | None] | None = None,
    include_version_range: bool = True,
    include_list: bool = True,
) -> list[ShapeCheckResult]:
    """Probe the installed CLI's credential-free output shapes.

    A missing binary is one `unavailable` verdict, not drift. A probe
    that runs and answers wrongly (unparseable version, help text
    missing a flag cotf passes, a reshaped `ollama list` table) is
    drift. `ollama list` failing to run is `unavailable` rather than
    drift: no server answering says nothing about the table shape.
    With `include_version_range`, an out-of-range version is drift
    here too, which is what makes the nightly command a superset of
    the old version-only smoke; preflight turns it off because it
    already warns on the range separately.
    """
    _contract(name)
    run = runner if runner is not None else subprocess.run
    find = which if which is not None else shutil.which
    if find(name) is None:
        return [
            ShapeCheckResult(
                cli=name,
                shape="live",
                source="live",
                status="unavailable",
                detail=f"{name} not found on PATH; live shapes not probed",
            )
        ]
    results: list[ShapeCheckResult] = []
    for shape, args in _LIVE_PROBES[name]:
        if shape == "list" and not include_list:
            continue
        argv = [name, *args]
        shown = " ".join(argv)
        try:
            completed = run(
                argv,
                capture_output=True,
                text=True,
                errors="replace",
                timeout=timeout,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            results.append(
                ShapeCheckResult(
                    cli=name,
                    shape=shape,
                    source="live",
                    status="unavailable",
                    problems=(f"expected `{shown}` to run, got {exc}",),
                )
            )
            continue
        if completed.returncode != 0:
            first = next(
                (
                    line.strip()
                    for line in (completed.stderr or completed.stdout).splitlines()
                    if line.strip()
                ),
                "",
            )
            if shape == "list":
                results.append(
                    ShapeCheckResult(
                        cli=name,
                        shape=shape,
                        source="live",
                        status="unavailable",
                        detail=(
                            f"`{shown}` exited {completed.returncode}"
                            + (f": {first}" if first else "")
                            + "; table shape not probed (server down?)"
                        ),
                    )
                )
            else:
                results.append(
                    ShapeCheckResult(
                        cli=name,
                        shape=shape,
                        source="live",
                        status="drift",
                        problems=(
                            f"expected `{shown}` to exit 0, got exit "
                            f"{completed.returncode}" + (f": {first}" if first else ""),
                        ),
                    )
                )
            continue
        # Some builds print version/help to stderr; either stream is
        # the surface cotf would read.
        text = completed.stdout or completed.stderr
        if shape == "help" or shape == "exec-help":
            text = completed.stdout + completed.stderr
        result = check_shape_sample(name, shape, text, source="live")
        if shape == "version" and result.ok and include_version_range:
            verdict = check_version_range(name, parse_version_output(name, text))
            if not verdict.ok:
                result = ShapeCheckResult(
                    cli=name,
                    shape=shape,
                    source="live",
                    status="drift",
                    problems=(verdict.message,),
                    detail=result.detail,
                )
        results.append(result)
    return results


def check_shapes(
    clis: Sequence[str] = ("claude", "codex", "ollama"),
    *,
    live: bool = False,
) -> list[ShapeCheckResult]:
    """Recorded-sample shapes, plus live probes when asked."""
    results = check_recorded_shapes(clis)
    if live:
        for name in clis:
            results.extend(check_live_shapes(name))
    return results


def main(argv: Sequence[str] | None = None) -> int:
    """`python -m claude_on_the_fly.cli_contract check-shapes [--live]`.

    Exit 1 on any drift, and on an unavailable live probe only under
    `--require-live` (the nightly job installs the CLIs first, so
    unavailable there means the install or the probe broke; on a
    laptop it is an honest skip, printed as one).
    """
    parser = argparse.ArgumentParser(
        prog="python -m claude_on_the_fly.cli_contract",
        description="Verified-version and output-shape contract for the agent CLIs.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)
    shapes = subparsers.add_parser(
        "check-shapes",
        help="check recorded output samples, and with --live the installed CLIs",
    )
    shapes.add_argument(
        "--live",
        action="store_true",
        help="also probe installed CLIs (--version/--help, ollama list); "
        "no credentials are used and no model turn is run",
    )
    shapes.add_argument(
        "--require-live",
        action="store_true",
        help="fail when a live probe is unavailable instead of skipping it",
    )
    shapes.add_argument(
        "--cli",
        action="append",
        choices=sorted(CLI_CONTRACTS),
        dest="clis",
        help="limit to one CLI (repeatable); default is all three",
    )
    args = parser.parse_args(argv)

    clis = tuple(args.clis) if args.clis else ("claude", "codex", "ollama")
    live = args.live or args.require_live
    results = check_shapes(clis, live=live)
    failed = False
    for result in results:
        label = {"ok": "ok", "drift": "DRIFT", "unavailable": "SKIP"}[result.status]
        body = result.detail
        if result.problems:
            body = "; ".join(result.problems)
        if result.unknown_events:
            body += f" (unknown events: {', '.join(result.unknown_events)})"
        print(f"{label} {result.cli}/{result.shape} ({result.source}): {body}")
        if result.status == "drift":
            failed = True
        if result.status == "unavailable" and args.require_live:
            failed = True
    if live:
        print(
            "note: live probes cover --version/--help"
            + (" and `ollama list`" if "ollama" in clis else "")
            + " only; stream-json/rollout shapes need an authenticated "
            "model turn, so they are verified against the recorded "
            "samples above, not against the installed CLI."
        )
    if failed:
        print(
            "shape contract failed: measure the installed CLI, fix the "
            "parser or the spec in cli_contract.py, and bump "
            "CLI_CONTRACTS if the version moved.",
            file=sys.stderr,
        )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())

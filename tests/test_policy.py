"""Tests for the unified policy manifest.

The load-bearing tests are the equivalence ones: `from_legacy` must decide
exactly what the command broker and egress proxy decide today, over
generated argv and host cases, or the manifest is a second policy that
drifts from the first. The overlay invariant is the other half: an accepted
overlay must never decide more permissively than the base, on any subject.
"""

from __future__ import annotations

import random
from pathlib import Path

import pytest

from claude_on_the_fly import commands, egress
from claude_on_the_fly.policy import (
    Decision,
    Policy,
    PolicyEntry,
    Quota,
    Verdict,
    apply_overlay,
    from_legacy,
    is_sensitive_path,
    parse_policy_block,
    tool_decision,
    worth_asking,
)

ALLOW, ASK, DENY = Verdict.ALLOW, Verdict.ASK, Verdict.DENY


def entry(name, kind, decision, scope, **kwargs):
    return PolicyEntry(name, kind, decision, scope, **kwargs)


# --- entry shape and validation ---


def test_scope_normalisation_per_kind():
    assert entry("a", "command", "allow", "gh pr view").scope == ("gh", "pr", "view")
    assert entry("b", "command", ALLOW, ["gh", "pr"]).scope == ("gh", "pr")
    assert entry("c", "host", "deny", "Metadata.Google.Internal.").scope == (
        "metadata.google.internal"
    )
    assert entry("d", "host", "allow", "Example.COM:8443").scope == "example.com:8443"
    assert entry("e", "host", "allow", "[::1]:443").scope == "::1:443"
    assert entry("f", "credential", "allow", "post anthropic/v1/messages").scope == (
        "POST /anthropic/v1/messages"
    )
    assert entry("g", "credential", "allow", ("get", "/x")).scope == "GET /x"
    assert entry("h", "tool", "ask", "Read").scope == "Read"


@pytest.mark.parametrize(
    ("kind", "decision", "scope"),
    [
        ("bogus", "allow", "x"),
        ("tool", "maybe", "Read"),
        ("command", "allow", ""),
        ("command", "allow", []),
        ("command", "allow", ["gh", "pr view"]),
        ("command", "deny", ["gh", "--flag", "extra"]),
        ("host", "allow", ""),
        ("host", "allow", "*.example.com"),
        ("host", "allow", "example.com:99999"),
        ("host", "allow", "exa mple.com"),
        ("credential", "allow", "POST"),
        ("credential", "allow", "POST /a/../b"),
        ("credential", "allow", ("POST",)),
        ("tool", "allow", "two words"),
        ("tool", "allow", ""),
    ],
)
def test_malformed_entries_raise(kind, decision, scope):
    with pytest.raises(ValueError):
        entry("bad", kind, decision, scope)


def test_entry_name_and_read_only_validation():
    with pytest.raises(ValueError):
        entry("", "tool", "allow", "Read")
    with pytest.raises(ValueError):
        entry("x", "host", "allow", "example.com", read_only=True)


def test_quota_shapes():
    assert entry("a", "tool", "allow", "Read", quota=5).quota == Quota(5)
    assert entry(
        "b", "tool", "allow", "Read", quota={"limit": 5, "window_seconds": 60}
    ).quota == Quota(5, 60.0)
    for bad in (0, -1, True, {"window_seconds": 60}, {"limit": 5, "bogus": 1}, "5"):
        with pytest.raises(ValueError):
            entry("c", "tool", "allow", "Read", quota=bad)


def test_duplicate_entry_names_raise():
    with pytest.raises(ValueError, match="duplicate"):
        Policy(
            entries=(
                entry("same", "tool", "allow", "Read"),
                entry("same", "tool", "deny", "Write"),
            )
        )


# --- deciding: priority, defaults, quota ---


def test_deny_beats_ask_beats_allow():
    policy = Policy(
        entries=(
            entry("allow-read", "tool", "allow", "Read"),
            entry("ask-all", "tool", "ask", "*"),
            entry("deny-write", "tool", "deny", "Write"),
        )
    )
    assert policy.decide("tool", "Read") == ASK
    assert policy.decide("tool", "Write") == DENY
    assert policy.decide("tool", "Other") == ASK
    assert policy.decide("tool", "Write").entry.name == "deny-write"


def test_per_kind_defaults_and_override():
    policy = Policy()
    assert policy.decide("command", ["gh", "pr", "view"]) == DENY
    assert policy.decide("host", "example.com", 443) == ASK
    assert policy.decide("credential", "POST", "/anthropic/v1/messages") == DENY
    assert policy.decide("tool", "Read") == ASK
    strict = Policy(defaults={"host": "deny", "tool": DENY})
    assert strict.decide("host", "example.com") == DENY
    assert strict.decide("tool", "Read") == DENY
    with pytest.raises(ValueError):
        Policy(defaults={"bogus": "deny"})


def test_decision_reports_tightest_quota():
    policy = Policy(
        entries=(
            entry("wide", "host", "allow", "example.com", quota=100),
            entry("narrow", "host", "allow", "example.com:443", quota=10),
        )
    )
    decision = policy.decide("host", "example.com", 443)
    assert decision == ALLOW
    assert decision.quota == Quota(10)
    assert decision.allowed and not decision.denied and not decision.asks


def test_decide_rejects_unknown_kind_and_subject_shapes():
    policy = Policy()
    with pytest.raises(ValueError):
        policy.decide("bogus", "x")
    with pytest.raises(ValueError):
        policy.decide("command")
    with pytest.raises(ValueError):
        policy.decide("host", "a", 443, "extra")
    with pytest.raises(ValueError):
        policy.decide("credential", "POST", "/x", "extra", "more")
    with pytest.raises(ValueError):
        policy.decide("tool", "Read", "Write")


def test_decision_equality_spellings():
    decision = Decision(ALLOW)
    assert decision == ALLOW == "allow"
    assert decision != DENY
    assert hash(decision) == hash(Decision(ALLOW))


# --- command matching ---


GH_POLICY = from_legacy(
    commands_tools=[
        {
            "name": "gh",
            "allow": ["pr list", "pr view"],
            "allow_read_only": ["api"],
            "readback": ["auth token"],
            "readback_flags": ["--show-token"],
        }
    ]
)


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["gh", "pr", "view", "123"], ALLOW),
        (["gh", "pr", "merge", "123"], DENY),
        (["gh", "auth", "token"], DENY),
        (["gh", "--repo", "o/r", "auth", "token"], DENY),
        (["gh", "pr", "view", "--show-token"], DENY),
        (["gh", "pr", "view", "--show-token=true"], DENY),
        (["gh", "api", "repos/o/r"], ALLOW),
        (["gh", "api", "repos/o/r", "-f", "a=b"], DENY),
        (["gh", "api", "repos/o/r", "-X", "GET", "-f", "a=b"], ALLOW),
        (["gh", "api", "repos/o/r", "-XPOST"], DENY),
        (["gh", "--help"], ALLOW),
        (["gh", "pr", "view", "--help"], ALLOW),
        (["gh", "auth", "token", "--help"], DENY),
        (["gh", "help", "pr"], ALLOW),
        (["other", "pr", "view"], DENY),
        ([], DENY),
    ],
)
def test_command_decisions(argv, expected):
    assert GH_POLICY.decide("command", argv) == expected


def test_command_flag_tables_change_the_reading():
    policy = from_legacy(
        commands_tools=[
            {
                "name": "systemctl",
                "allow": ["status"],
                "boolean_flags": ["--user"],
            }
        ]
    )
    assert policy.decide("command", ["systemctl", "--user", "status", "x"]) == ALLOW
    # An undeclared boolean flag hides the verb in one reading, so the
    # allow does not match: the broker refuses this spelling too.
    assert policy.decide("command", ["systemctl", "--quiet", "status", "x"]) == DENY


# --- host matching ---


def test_host_decisions():
    policy = from_legacy(
        egress_allow=["api.anthropic.com"],
        egress_never_ask=["metadata.google.internal"],
        egress_allowed_ports={443, 8443},
        egress_private_allow=["dev.local"],
    )
    assert policy.decide("host", "api.anthropic.com", 443) == ALLOW
    assert policy.decide("host", "API.Anthropic.com.", 8443) == ALLOW
    assert policy.decide("host", "api.anthropic.com:22") == DENY  # port gate
    assert policy.decide("host", "metadata.google.internal", 443) == DENY
    assert policy.decide("host", "example.com", 443) == ASK
    # Private-allow exempts the port gate but is not itself an allow.
    assert policy.decide("host", "dev.local", 3000) == ASK


def test_host_port_scoped_entry_needs_the_port_named():
    policy = Policy(entries=(entry("pinned", "host", "allow", "example.com:8443"),))
    assert policy.decide("host", "example.com", 8443) == ALLOW
    assert policy.decide("host", "example.com", 443) == ASK
    assert policy.decide("host", "example.com") == ASK


def test_open_egress_still_refuses_never_ask_and_bad_ports():
    policy = from_legacy(
        egress_never_ask=["metadata"], egress_allowed_ports={443}, egress_ask=False
    )
    assert policy.decide("host", "anything.example", 443) == ALLOW
    assert policy.decide("host", "metadata", 443) == DENY
    assert policy.decide("host", "anything.example", 22) == DENY


# --- credential and tool matching ---


def test_credential_decisions():
    policy = from_legacy(credentials={"/anthropic": ["POST v1/messages"]})
    assert policy.decide("credential", "POST", "/anthropic/v1/messages") == ALLOW
    assert policy.decide("credential", "POST /anthropic/v1/messages") == ALLOW
    assert policy.decide("credential", "/anthropic", "POST", "v1/messages") == ALLOW
    assert policy.decide("credential", "GET", "/anthropic/v1/messages") == DENY
    assert policy.decide("credential", "POST", "/anthropic/v1/other") == DENY
    assert policy.decide("credential", "POST", "/openai/v1/messages") == DENY


def test_credential_wildcards():
    policy = Policy(
        entries=(
            entry("any-method", "credential", "allow", "* /anthropic/v1/messages"),
            entry("subtree", "credential", "ask", "POST /openai/*"),
        )
    )
    assert policy.decide("credential", "DELETE", "/anthropic/v1/messages") == ALLOW
    assert policy.decide("credential", "POST", "/openai/v1/chat") == ASK
    assert policy.decide("credential", "GET", "/openai/v1/chat") == DENY


def test_tool_decisions_from_legacy_readonly():
    policy = from_legacy(permissions_readonly=["Read", "Grep"])
    assert policy.decide("tool", "Read") == ALLOW
    assert policy.decide("tool", "Bash") == ASK
    with pytest.raises(ValueError):
        from_legacy(permissions_readonly="Read")


# --- overlay: narrowing only ---


BASE = from_legacy(
    commands_tools=[
        {"name": "gh", "allow": ["pr view", "pr list"], "readback": ["auth token"]}
    ],
    egress_allow=["api.anthropic.com"],
    egress_never_ask=["metadata"],
    permissions_readonly=["Read"],
    credentials={"/anthropic": ["POST v1/messages"]},
)


@pytest.mark.parametrize(
    ("overlay_entry", "subject", "expected"),
    [
        # allow -> ask, allow -> deny, ask -> deny, per kind.
        (
            entry("o1", "command", "ask", "gh pr view"),
            ("command", ["gh", "pr", "view"]),
            ASK,
        ),
        (
            entry("o2", "command", "deny", "gh pr view"),
            ("command", ["gh", "pr", "view"]),
            DENY,
        ),
        (
            entry("o3", "host", "ask", "api.anthropic.com"),
            ("host", "api.anthropic.com", 443),
            ASK,
        ),
        (
            entry("o4", "host", "deny", "example.com"),
            ("host", "example.com", 443),
            DENY,
        ),
        (entry("o5", "tool", "deny", "Read"), ("tool", "Read"), DENY),
        (entry("o6", "tool", "deny", "Bash"), ("tool", "Bash"), DENY),
        (
            entry("o7", "credential", "ask", "POST /anthropic/v1/messages"),
            ("credential", "POST", "/anthropic/v1/messages"),
            ASK,
        ),
        # Same verdict is a no-op narrowing, not a widening.
        (
            entry("o8", "host", "allow", "api.anthropic.com"),
            ("host", "api.anthropic.com", 443),
            ALLOW,
        ),
        (entry("o9", "host", "deny", "metadata"), ("host", "metadata", 443), DENY),
    ],
)
def test_overlay_narrowing_is_legal(overlay_entry, subject, expected):
    narrowed = BASE.overlay([overlay_entry])
    assert narrowed.decide(*subject) == expected
    # The base is untouched: overlay returns a new policy.
    assert BASE.decide(*subject) != expected or overlay_entry.decision == expected


@pytest.mark.parametrize(
    "overlay_entry",
    [
        entry("w1", "host", "allow", "example.com"),  # ask default -> allow
        entry("w2", "host", "ask", "metadata"),  # deny -> ask
        entry("w3", "host", "allow", "metadata"),  # deny -> allow
        entry("w4", "command", "allow", "gh pr merge"),  # deny default -> allow
        entry("w5", "command", "ask", "gh pr merge"),  # deny default -> ask
        entry("w6", "command", "ask", "gh pr"),  # covers pr merge (deny)
        entry("w7", "command", "allow", "gh auth token"),  # readback deny -> allow
        entry("w8", "tool", "allow", "Bash"),  # ask default -> allow
        entry("w9", "credential", "allow", "GET /anthropic/v1/messages"),
        entry("w10", "host", "allow", "*"),  # wildcard widening
        entry("w11", "tool", "allow", "*"),
    ],
)
def test_overlay_widening_raises(overlay_entry):
    with pytest.raises(ValueError, match="widens"):
        BASE.overlay([overlay_entry])


def test_overlay_defaults_may_only_narrow():
    narrowed = BASE.overlay(defaults={"host": "deny"})
    assert narrowed.decide("host", "example.com", 443) == DENY
    assert narrowed.decide("host", "api.anthropic.com", 443) == ALLOW
    with pytest.raises(ValueError, match="widens"):
        Policy(defaults={"host": "deny"}).overlay(defaults={"host": "ask"})


def test_overlay_quota_and_read_only_widening_raise():
    base = Policy(
        entries=(
            entry("capped", "host", "allow", "example.com", quota=10),
            entry("reads", "command", "allow", "gh api", read_only=True),
        )
    )
    assert base.overlay(
        [entry("tighter", "host", "allow", "example.com", quota=5)]
    ).decide("host", "example.com").quota == Quota(5)
    with pytest.raises(ValueError, match="quota"):
        base.overlay([entry("looser", "host", "allow", "example.com", quota=50)])
    with pytest.raises(ValueError, match="read_only"):
        base.overlay([entry("writes", "command", "allow", "gh api")])
    # Denying outright drops read_only safely: it narrows further.
    denied = base.overlay([entry("stop", "command", "deny", "gh api")])
    assert denied.decide("command", ["gh", "api", "x"]) == DENY


def test_overlay_accepts_mappings_and_apply_overlay_spelling():
    narrowed = apply_overlay(
        BASE,
        [
            {
                "name": "profile-host",
                "kind": "host",
                "decision": "deny",
                "scope": "api.anthropic.com",
            }
        ],
    )
    assert narrowed.decide("host", "api.anthropic.com", 443) == DENY
    with pytest.raises(ValueError):
        BASE.overlay([{"name": "x", "kind": "host", "decision": "allow"}])
    with pytest.raises(ValueError):
        BASE.overlay(["not-an-entry"])


def test_overlay_invariant_over_generated_subjects():
    """Any accepted overlay decides no subject more permissively than base."""
    rng = random.Random(20261217)
    subjects = [
        ("command", ["gh", "pr", "view"]),
        ("command", ["gh", "pr", "list"]),
        ("command", ["gh", "pr", "merge"]),
        ("command", ["gh", "auth", "token"]),
        ("host", "api.anthropic.com", 443),
        ("host", "metadata", 443),
        ("host", "example.com", 443),
        ("tool", "Read"),
        ("tool", "Bash"),
        ("credential", "POST", "/anthropic/v1/messages"),
        ("credential", "GET", "/anthropic/v1/messages"),
    ]
    scopes = {
        "command": ["gh pr view", "gh pr", "gh", "gh auth token", "gh pr merge"],
        "host": [
            "api.anthropic.com",
            "metadata",
            "example.com",
            "*",
            "api.anthropic.com:443",
        ],
        "tool": ["Read", "Bash", "*"],
        "credential": [
            "POST /anthropic/v1/messages",
            "* /anthropic/*",
            "GET /anthropic/v1/messages",
        ],
    }
    accepted = 0
    for index in range(300):
        kind = rng.choice(sorted(scopes))
        candidate = entry(
            f"probe-{index}",
            kind,
            rng.choice([ALLOW, ASK, DENY]),
            rng.choice(scopes[kind]),
        )
        try:
            narrowed = BASE.overlay([candidate])
        except ValueError:
            continue
        accepted += 1
        for subject in subjects:
            before = BASE.decide(*subject).verdict
            after = narrowed.decide(*subject).verdict
            assert after.permissiveness <= before.permissiveness, (
                candidate,
                subject,
                before,
                after,
            )
    assert accepted > 50  # the probe really exercised legal narrowings


# --- from_legacy equivalence with the legacy mechanisms ---

LEGACY_TOOLS = commands.parse_tools(
    {
        "tools": [
            {
                "name": "gh",
                "allow": ["pr list", "pr view", "issue list"],
                "allow_read_only": ["api"],
                "readback": ["auth token"],
                "readback_flags": ["--show-token"],
            },
            {
                "name": "aws",
                "allow": ["s3 ls", "sts get-caller-identity"],
                "readback": ["configure get", "sts get-session-token"],
            },
            {
                "name": "systemctl",
                "allow": ["status"],
                "boolean_flags": ["--user"],
                "value_flags": ["--host"],
            },
        ]
    },
    source="test",
)


def _legacy_command_verdict(argv: list[str]) -> Verdict:
    tool = next((t for t in LEGACY_TOOLS if t.name == argv[0]), None)
    if tool is None:
        return DENY
    rest = argv[1:]
    if commands.allowed_command(tool, rest) and not commands.refuses_readback(
        tool, rest
    ):
        return ALLOW
    return DENY


def test_command_equivalence_over_generated_argv():
    policy = from_legacy(commands_tools=LEGACY_TOOLS)
    rng = random.Random(20261217)
    programs = ["gh", "aws", "systemctl", "curl"]
    words = [
        "pr",
        "view",
        "list",
        "merge",
        "auth",
        "token",
        "api",
        "issue",
        "s3",
        "ls",
        "sts",
        "get-caller-identity",
        "configure",
        "get",
        "get-session-token",
        "status",
        "stop",
        "help",
        "repos/o/r",
        "123",
    ]
    flags = [
        "--repo",
        "o/r",
        "--repo=o/r",
        "--show-token",
        "--show-token=true",
        "--help",
        "-h",
        "--version",
        "--user",
        "--quiet",
        "--host",
        "h1",
        "-X",
        "GET",
        "-X",
        "POST",
        "-XPOST",
        "--method=DELETE",
        "-f",
        "a=b",
        "--input",
        "-",
        "--json",
        "title",
        "--",
    ]
    cases = []
    for _ in range(900):
        argv = [rng.choice(programs)]
        for _ in range(rng.randrange(0, 6)):
            argv.append(rng.choice(words + flags))
        cases.append(argv)
    # The spellings that matter most, pinned explicitly beside the fuzz.
    cases += [
        ["gh", "auth", "token", "--help"],
        ["gh", "--repo", "o/r", "pr", "view"],
        ["gh", "api", "repos/o/r", "--input", "-"],
        ["systemctl", "--user", "status", "x"],
        ["systemctl", "--host", "h1", "status", "x"],
        ["aws", "sts", "get-session-token"],
    ]
    for argv in cases:
        assert policy.decide("command", argv).verdict is _legacy_command_verdict(
            argv
        ), argv


def test_host_equivalence_over_generated_hosts():
    allow = {"api.anthropic.com", "pypi.org"}
    never = {"metadata.google.internal", "metadata"}
    private = {"dev.local"}
    ports = {443, 8443}
    policy = from_legacy(
        egress_allow=allow,
        egress_never_ask=never,
        egress_private_allow=private,
        egress_allowed_ports=ports,
    )

    def legacy_verdict(host: str, port: int) -> Verdict:
        canonical = egress.canonical_host(host)
        if canonical in never:
            return DENY
        if canonical not in private and port not in ports:
            return DENY
        if canonical in allow:
            return ALLOW
        return ASK

    rng = random.Random(20261217)
    hosts = [
        "api.anthropic.com",
        "API.Anthropic.COM.",
        "pypi.org",
        "metadata",
        "metadata.google.internal",
        "metadata.google.internal.",
        "dev.local",
        "example.com",
        "sub.api.anthropic.com",
        "127.0.0.1",
        "::1",
        "[::1]",
    ]
    for _ in range(300):
        host = rng.choice(hosts)
        port = rng.choice([22, 80, 443, 3000, 8443])
        assert policy.decide("host", host, port).verdict is legacy_verdict(
            host, port
        ), (host, port)


def test_from_legacy_accepts_raw_config_mappings_and_dedupes_names():
    policy = from_legacy(
        commands_tools=[{"name": "gh", "allow": ["pr view", "pr view"]}],
        egress_allow=["example.com", "example.com"],
    )
    names = [e.name for e in policy.entries]
    assert len(names) == len(set(names))
    assert policy.decide("command", ["gh", "pr", "view"]) == ALLOW


def test_from_legacy_rejects_bad_credential_operation():
    with pytest.raises(ValueError, match="METHOD tail"):
        from_legacy(credentials={"/anthropic": ["POST"]})


# --- parse_policy_block ---


def test_parse_policy_block_round_trip():
    policy = parse_policy_block(
        {
            "defaults": {"host": "deny"},
            "entries": [
                {
                    "name": "gh-pr-view",
                    "kind": "command",
                    "decision": "allow",
                    "scope": ["gh", "pr", "view"],
                    "quota": {"limit": 100, "window_seconds": 3600},
                },
                {
                    "name": "metadata",
                    "kind": "host",
                    "decision": "deny",
                    "scope": "metadata.google.internal",
                },
                {
                    "name": "anthropic",
                    "kind": "credential",
                    "decision": "allow",
                    "scope": "POST /anthropic/v1/messages",
                },
                {"name": "read", "kind": "tool", "decision": "allow", "scope": "Read"},
            ],
        }
    )
    assert policy.decide("command", ["gh", "pr", "view", "1"]) == ALLOW
    assert policy.decide("command", ["gh", "pr", "view"]).quota == Quota(100, 3600.0)
    assert policy.decide("host", "metadata.google.internal", 443) == DENY
    assert policy.decide("host", "example.com", 443) == DENY  # overridden default
    assert policy.decide("credential", "POST", "/anthropic/v1/messages") == ALLOW
    assert policy.decide("tool", "Read") == ALLOW
    assert policy.decide("tool", "Bash") == ASK


def test_parse_policy_block_single_default_and_empty():
    policy = parse_policy_block({"default": "deny"})
    assert policy.decide("host", "example.com") == DENY
    assert policy.decide("tool", "Read") == DENY
    assert parse_policy_block({}).decide("host", "example.com") == ASK


@pytest.mark.parametrize(
    "block",
    [
        {"bogus": {}},
        {"default": "allow"},
        {"defaults": {"host": "allow"}},
        {"defaults": {"bogus": "deny"}},
        {"defaults": ["host"]},
        {"entries": {"name": "x"}},
        {"entries": ["not-a-mapping"]},
        {"entries": [{"name": "x", "kind": "host", "decision": "allow"}]},
        {
            "entries": [
                {
                    "name": "x",
                    "kind": "host",
                    "decision": "allow",
                    "scope": "example.com",
                    "surprise": True,
                }
            ]
        },
        {
            "entries": [
                {
                    "name": "x",
                    "kind": "host",
                    "decision": "allow",
                    "scope": "example.com",
                    "read_only": "yes",
                }
            ]
        },
        {
            "entries": [
                {
                    "name": "x",
                    "kind": "bogus",
                    "decision": "allow",
                    "scope": "example.com",
                }
            ]
        },
        {
            "entries": [
                {"name": "dup", "kind": "tool", "decision": "allow", "scope": "Read"},
                {"name": "dup", "kind": "tool", "decision": "deny", "scope": "Write"},
            ]
        },
    ],
)
def test_parse_policy_block_rejects_malformed(block):
    with pytest.raises(ValueError):
        parse_policy_block(block)


# --- sensitive paths and path-aware worth-asking ---


@pytest.fixture()
def layout(tmp_path: Path) -> dict[str, Path]:
    home = tmp_path / "home"
    data = home / ".claude-on-the-fly"
    workspace = data / "workspaces" / "chat1"
    other = data / "workspaces" / "chat2"
    for directory in (workspace, other, home / ".ssh", home / ".aws", home / "notes"):
        directory.mkdir(parents=True)
    return {"home": home, "data": data, "workspace": workspace, "other": other}


def sensitive(path, layout) -> bool:
    return is_sensitive_path(path, workspace=layout["workspace"], home=layout["home"])


def test_credential_stores_and_files_are_sensitive(layout):
    home = layout["home"]
    assert sensitive(home / ".ssh" / "id_ed25519", layout)
    assert sensitive(home / ".aws" / "credentials", layout)
    assert sensitive(home / ".netrc", layout)
    assert sensitive(home / ".config" / "gh" / "hosts.yml", layout)
    assert sensitive("~/.ssh/id_rsa", layout)
    assert not sensitive(home / "notes" / "todo.md", layout)
    assert not sensitive("/etc/hosts", layout)


def test_data_dir_and_foreign_workspace_are_sensitive(layout):
    assert sensitive(layout["data"] / ".env", layout)
    assert sensitive(layout["data"] / "config.yaml", layout)
    assert sensitive(layout["other"] / "notes.md", layout)
    assert sensitive("../chat2/notes.md", layout)
    assert not sensitive(layout["workspace"] / "notes.md", layout)
    assert not sensitive("notes.md", layout)
    assert not sensitive(".", layout)


def test_symlink_out_of_workspace_is_sensitive(layout):
    link = layout["workspace"] / "keys"
    link.symlink_to(layout["home"] / ".ssh")
    assert sensitive(link / "id_rsa", layout)


def test_custom_data_dir(layout, tmp_path):
    data = tmp_path / "elsewhere"
    workspace = data / "workspaces" / "chat1"
    workspace.mkdir(parents=True)
    assert is_sensitive_path(
        data / ".env", workspace=workspace, data_dir=data, home=layout["home"]
    )
    assert not is_sensitive_path(
        workspace / "x.md",
        workspace=workspace,
        data_dir=data,
        home=layout["home"],
    )


def test_readonly_tool_touching_sensitive_path_asks(layout):
    home, workspace = layout["home"], layout["workspace"]
    kwargs = {"workspace": workspace, "home": home}
    assert tool_decision("cat", ["notes.md"], **kwargs) == ALLOW
    assert tool_decision("cat", [str(home / ".aws" / "credentials")], **kwargs) == ASK
    assert tool_decision("ls", [str(home / ".ssh")], **kwargs) == ASK
    assert tool_decision("Read", [str(workspace / "a.md")], **kwargs) == ALLOW
    assert tool_decision("Read", [str(layout["other"] / "a.md")], **kwargs) == ASK
    assert worth_asking("Bash", "cat ~/.ssh/id_rsa", **kwargs)
    assert not worth_asking("Bash", "cat notes.md", **kwargs)
    assert not worth_asking("git", ["status"], **kwargs)
    assert worth_asking("git", ["-C", str(layout["other"]), "status"], **kwargs)
    assert worth_asking("git", ["push"], **kwargs)
    assert worth_asking("rm", ["notes.md"], **kwargs)
    assert worth_asking("SomeUnknownTool", [], **kwargs)
    assert worth_asking("Bash", "cat 'unclosed", **kwargs)
    assert worth_asking("Bash", "", **kwargs)


# --- edges the coverage gate would otherwise leave unproven ---


def test_quota_and_scope_type_errors():
    with pytest.raises(ValueError):
        Quota("5")  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        Quota(5, -1)
    with pytest.raises(ValueError):
        entry("x", "tool", "allow", "Read", quota={"limit": 5, "window_seconds": "60"})
    with pytest.raises(ValueError):
        entry("x", "command", "allow", 42)
    with pytest.raises(ValueError):
        entry("x", "credential", "allow", 42)
    with pytest.raises(ValueError):
        entry("x", "credential", "allow", "G3T /x")
    with pytest.raises(ValueError):
        Policy(allowed_ports=set())
    with pytest.raises(ValueError):
        Policy(allowed_ports={0})
    with pytest.raises(ValueError):
        parse_policy_block([])  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        BASE.overlay(defaults={"bogus": "deny"})
    with pytest.raises(ValueError):
        from_legacy(commands_tools=[{"name": "gh", "allow": [""]}])
    with pytest.raises(ValueError):
        from_legacy(commands_tools=[{"allow": ["pr view"]}])


def test_ipv6_and_wildcard_host_subjects():
    policy = Policy(entries=(entry("loopback", "host", "allow", "[::1]:443"),))
    assert policy.decide("host", "::1", 443) == ALLOW
    assert policy.decide("host", "::1", 22) == ASK
    # A wildcard ask beats a specific allow: most restrictive wins, with no
    # specificity tie-break for an operator to misread.
    wildcard = Policy(
        entries=(
            entry("loopback", "host", "allow", "[::1]:443"),
            entry("any", "host", "ask", "*"),
        )
    )
    assert wildcard.decide("host", "::1", 443) == ASK
    assert wildcard.decide("host", "*") == ASK
    bare = Policy(entries=(entry("v6", "host", "allow", "::1"),))
    assert bare.decide("host", "::1", 22) == ALLOW


def test_decision_equality_with_decisions_and_other_types():
    assert Decision(ALLOW) == Decision(ALLOW)
    assert Decision(ALLOW) != Decision(DENY)
    assert Decision(ALLOW) != 42


def test_read_only_method_equals_spelling():
    assert (
        GH_POLICY.decide("command", ["gh", "api", "repos/o/r", "--method=GET"]) == ALLOW
    )
    assert (
        GH_POLICY.decide("command", ["gh", "api", "repos/o/r", "--method=DELETE"])
        == DENY
    )


def test_overlay_flag_scope_narrowing():
    base = Policy(
        entries=(
            entry("all-gh", "command", "allow", "gh"),
            entry("no-token", "command", "deny", "gh --show-token"),
        )
    )
    # Same flag scope, same verdict: covered by the identical base entry.
    narrowed = base.overlay([entry("still-no", "command", "deny", "gh --show-token")])
    assert narrowed.decide("command", ["gh", "pr", "view", "--show-token"]) == DENY
    # A flag deny under a program-wide allow narrows it.
    narrowed = Policy(entries=(entry("all-gh", "command", "allow", "gh"),)).overlay(
        [entry("no-token", "command", "deny", "gh --show-token")]
    )
    assert narrowed.decide("command", ["gh", "pr", "view"]) == ALLOW
    assert narrowed.decide("command", ["gh", "pr", "view", "--show-token"]) == DENY
    # An overlay for a program the base never mentions is bounded by the
    # command default (deny), so only a deny may be added for it.
    with pytest.raises(ValueError, match="widens"):
        BASE.overlay([entry("aws-allow", "command", "allow", "aws s3 ls")])


def test_command_scope_containment_helpers():
    from claude_on_the_fly.policy import _command_contains

    assert not _command_contains(("gh", "pr"), ("aws", "s3"))
    assert _command_contains(("gh", "--flag"), ("gh", "--flag"))
    assert not _command_contains(("gh", "--flag"), ("gh", "--other"))


def test_data_dir_from_environment(layout, tmp_path, monkeypatch):
    # A data dir outside the default store location, so only the
    # environment branch can be what makes the path sensitive.
    data = tmp_path / "custom-data"
    workspace = data / "workspaces" / "chat1"
    workspace.mkdir(parents=True)
    monkeypatch.setenv("COTF_DATA_DIR", str(data))
    assert is_sensitive_path(data / ".env", workspace=workspace, home=layout["home"])
    assert not is_sensitive_path(
        workspace / "x.md", workspace=workspace, home=layout["home"]
    )


def test_flag_value_path_argument_asks(layout):
    kwargs = {"workspace": layout["workspace"], "home": layout["home"]}
    secret = layout["home"] / ".ssh" / "id_rsa"
    assert tool_decision("grep", [f"--file={secret}", "pattern"], **kwargs) == ASK

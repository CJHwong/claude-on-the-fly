"""sandbox: env curation and seatbelt wrapping, gated by COTF_SANDBOX."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from claude_on_the_fly import agent, commands, egress, sandbox, sandbox_macos

# Set by the macOS CI job. The cases below run a real `sandbox-exec`, so off
# macOS they can only skip -- and a skipped boundary case reads exactly like a
# passing one. Where seatbelt is expected to be present, its absence has to fail
# collection loudly instead. Same contract as COTF_REQUIRE_JAIL in
# test_sandbox_jail_live.py; this is the other half of the pair.
if os.environ.get("COTF_REQUIRE_SEATBELT") and not shutil.which("sandbox-exec"):
    raise RuntimeError("COTF_REQUIRE_SEATBELT is set but sandbox-exec is not on PATH")


@pytest.fixture(autouse=True)
def _non_root_daemon(monkeypatch):
    """The jail refuses to spawn as root (F1); the suite may run as root
    in a container, where every wrap would refuse for that reason alone.
    The refusal itself is tested in test_round1_sandbox.py."""
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        monkeypatch.setattr(os, "geteuid", lambda: 1000)


def _seatbelt_or_skip() -> None:
    """Guard for a case that spawns the real seatbelt, rather than asserting argv."""
    if not shutil.which("sandbox-exec"):
        pytest.skip("macOS only")


def test_mode_defaults_off(monkeypatch):
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    assert sandbox.mode() == "off"
    assert sandbox.enabled() is False


def test_unknown_mode_refuses(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "banana")
    with pytest.raises(sandbox.SandboxModeError):
        sandbox.mode()


@pytest.mark.parametrize("value", ["env", "jail"])
def test_enabled_modes(monkeypatch, value):
    monkeypatch.setenv("COTF_SANDBOX", value)
    assert sandbox.mode() == value
    assert sandbox.enabled() is True


def test_egress_defaults_to_gated(monkeypatch):
    monkeypatch.delenv("COTF_SANDBOX_EGRESS", raising=False)
    monkeypatch.setenv("COTF_SANDBOX", "env")
    assert sandbox.egress_mode() == "gated"
    assert sandbox.egress_proxy_enabled() is True
    assert sandbox.egress_asks() is True


def test_an_emptied_egress_key_reads_as_gated(monkeypatch):
    """Commenting the key out must not silently drop the gate."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "  ")
    assert sandbox.egress_mode() == "gated"


@pytest.mark.parametrize("sandbox_mode", ["env", "jail"])
def test_egress_open_runs_the_proxy_without_asking(monkeypatch, sandbox_mode):
    """The posture for an agent that reads the web. The proxy still runs -- that
    is what keeps the jail's namespace free of the host's loopback services --
    it just stops asking about the allowlist."""
    monkeypatch.setenv("COTF_SANDBOX", sandbox_mode)
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "open")
    assert sandbox.egress_mode() == "open"
    assert sandbox.egress_proxy_enabled() is True
    assert sandbox.egress_asks() is False


@pytest.mark.parametrize("sandbox_mode", ["env", "jail"])
def test_egress_off_starts_no_proxy_in_either_mode(monkeypatch, sandbox_mode):
    """Legal under the jail too, where it means broker-only: the relay still
    bridges the credential broker, so model calls work and the agent has no
    internet. That is a lockdown, not a broken configuration."""
    monkeypatch.setenv("COTF_SANDBOX", sandbox_mode)
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "off")
    assert sandbox.egress_mode() == "off"
    assert sandbox.egress_proxy_enabled() is False


@pytest.mark.parametrize(("yaml_value", "expected"), [(False, "off"), (True, "gated")])
def test_the_yaml_boolean_spelling_is_accepted(monkeypatch, yaml_value, expected):
    """YAML 1.1 reads a bare `off` as False, so an operator copying the template
    value without quotes hands this a bool. Refusing it would answer "'False' is
    not one of [...]" to somebody who wrote the documented value."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setattr(
        sandbox.settings,
        "startup_value",
        lambda path, default=None: yaml_value if path == "sandbox.egress" else "env",
    )
    assert sandbox.egress_mode() == expected


def test_unknown_egress_value_refuses(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "banana")
    with pytest.raises(sandbox.SandboxModeError) as excinfo:
        sandbox.egress_mode()
    assert "sandbox.egress='banana'" in str(excinfo.value)
    assert "open" in str(excinfo.value)


def test_agent_env_none_when_off(monkeypatch):
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    # None => create_subprocess_exec inherits the parent env (current behavior).
    assert sandbox.agent_env() is None


def test_session_overrides_reach_the_agent_with_the_sandbox_off(monkeypatch):
    """Sandboxing and approvals are independent settings, so `off` must not eat the
    session env. It used to: agent_env() returned None before the overrides were
    read, which dropped the approval service's own endpoint and left claude-pty
    naming its tmux session after its pid -- a turn stuck at a dialog whose pane
    the daemon could not find. The values are ephemeral-port loopback URLs, so
    there is no static default that could stand in for them.
    """
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-not-curated-in-this-mode")
    token = sandbox.session_env(
        {
            "COTF_APPROVE_URL": "http://127.0.0.1:56188/decide",
            "COTF_APPROVE_NOTIFY_URL": "http://127.0.0.1:56188/notify",
            "CLAUDE_PTY_TMUX_SESSION": "cotf-pty-42-abcd1234",
            "CLAUDE_PTY_NO_TMUX": "0",
        }
    )
    try:
        env = sandbox.agent_env()
    finally:
        sandbox.reset_session_env(token)

    assert env is not None
    assert env["COTF_APPROVE_URL"] == "http://127.0.0.1:56188/decide"
    assert env["COTF_APPROVE_NOTIFY_URL"] == "http://127.0.0.1:56188/notify"
    assert env["CLAUDE_PTY_TMUX_SESSION"] == "cotf-pty-42-abcd1234"
    assert env["CLAUDE_PTY_NO_TMUX"] == "0"
    # Off means off: this mode withholds nothing, so the daemon env is inherited
    # whole rather than rebuilt from the passthrough allowlist.
    assert env["ANTHROPIC_API_KEY"] == "sk-not-curated-in-this-mode"


def test_a_session_override_does_not_outlive_its_token(monkeypatch):
    """The ContextVar is per turn. If a reset left the value behind, the next
    session would inherit the previous one's approval endpoint."""
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    token = sandbox.session_env({"COTF_APPROVE_URL": "http://127.0.0.1:1/decide"})
    sandbox.reset_session_env(token)
    assert sandbox.agent_env() is None


def test_agent_env_drops_secrets_keeps_essentials(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-leak")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-leak")
    monkeypatch.setenv("JIRA_API_TOKEN", "jira-leak")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "tg-leak")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9/anthropic")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("HOME", "/Users/x")
    monkeypatch.setenv("PATH", "/usr/bin")

    env = sandbox.agent_env()
    assert env is not None
    # Secrets dropped.
    for leaked in (
        "ANTHROPIC_API_KEY",
        "SLACK_APP_TOKEN",
        "JIRA_API_TOKEN",
        "TELEGRAM_BOT_TOKEN",
    ):
        assert leaked not in env, f"{leaked} must not reach the agent"
    # Essentials + broker routing kept.
    assert env["HOME"] == "/Users/x"
    assert env["PATH"] == "/usr/bin"
    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:9/anthropic"
    assert env["HTTPS_PROXY"] == "http://127.0.0.1:9"


def test_wrap_unchanged_when_not_jail(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    argv = ["claude", "-p", "--permission-mode", "bypassPermissions"]
    assert sandbox.wrap(argv, Path("/w")) == argv


def test_wrap_jail_builds_sandbox_exec(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "false")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    out = sandbox.wrap(["claude", "-p"], tmp_path)
    assert out[0] == "sandbox-exec"
    assert ("-f" in out or "-p" in out) and any(
        str(sandbox._JAIL_PROFILE) in part for part in out
    )
    assert f"_BASE={sandbox._BASE_PROFILE}" in out
    assert any(a.startswith("_PROJECT_DIR=") for a in out)
    # Broker-only loopback explicitly disabled: loopback stays wide open.
    assert "_LOOPBACK=localhost:*" in out
    # Default base does not reference _EXTRA_*, so none are passed.
    assert not any(a.startswith("_EXTRA_") for a in out)
    # Original command preserved at the tail.
    assert out[-2:] == ["claude", "-p"]


def test_wrap_jail_refuses_without_sandbox_exec(monkeypatch):
    """A configured jail that cannot apply must fail, not quietly run unjailed.

    This used to hand back the bare argv, on the reading that a missing
    sandbox-exec meant "not macOS". With a Linux jail that reading is gone, and
    what is left is a turn running with no sandbox because of a warning nobody
    reads until afterwards.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(sandbox.SandboxBoundaryError, match="sandbox-exec"):
        sandbox.wrap(["claude", "-p"], Path("/w"))


def test_wrap_jail_refuses_on_linux_without_bwrap(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(sandbox.SandboxBoundaryError, match="bubblewrap"):
        sandbox.wrap(["codex", "exec"], Path("/w"))


def test_vendored_profiles_present():
    assert sandbox._JAIL_PROFILE.is_file()
    assert sandbox._BASE_PROFILE.is_file()
    assert sandbox._DENY_MOST_PROFILE.is_file()


# --- Agnostic sandbox guidance in the system prompt ---


def test_guidance_empty_when_off(monkeypatch):
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    assert sandbox.agent_guidance(Path("/w")) == ""


def test_guidance_env_mode_only_mentions_curation(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    text = sandbox.agent_guidance(Path("/w"))
    assert "curated environment" in text
    # env mode has no file/network denials, so it must not claim any.
    assert "Operation not permitted" not in text


def test_guidance_jail_covers_all_denial_scenarios(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.delenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    # recognition
    assert "Operation not permitted" in text and "Permission denied" in text
    assert "451" in text
    # every denial category has a scenario + remedy
    assert (
        "sandbox.extra_paths" in text
    )  # file-read remedy, named as the operator sets it
    assert "sandbox.write_paths" in text  # file-write remedy
    # Network remedy is now an approval, not a config change: the agent is told
    # the request pauses for the operator and that a 403 means they declined.
    assert "operator is asked" in text
    assert "Do not retry in a loop" in text
    assert "security find-generic-password" in text  # keychain scenario
    # allow-most default describes secret reads as the blocked set
    assert "reads of secrets are blocked" in text


def test_guidance_deny_most_lists_granted_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", "/opt/grantme")
    text = sandbox.agent_guidance(tmp_path)
    assert "read only these paths" in text
    assert str(tmp_path.resolve()) in text
    assert "/opt/grantme" in text


def test_guidance_broker_only_loopback_note(monkeypatch, tmp_path):
    # macOS wording. Linux never uses it -- the namespace reaches the brokered
    # services and external hosts through the proxy, so "external hosts are
    # blocked" would be wrong there. Its counterpart is
    # test_guidance_network_line_is_accurate_on_linux.
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:5/anthropic")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", "open")
    text = sandbox.agent_guidance(tmp_path)
    assert "no other local port is reachable" in text
    # Measured under a live seatbelt jail with this setting on: a public host
    # through the proxy answered 200, so the old "external hosts are blocked"
    # made the agent decline work it could do.
    assert "external hosts are blocked" not in text
    assert "any public host" in text


def test_build_system_prompt_appends_guidance_only_when_on(monkeypatch, tmp_path):
    from claude_on_the_fly.agent import build_system_prompt

    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    assert "## Sandbox" not in build_system_prompt("slack", "u", "dm", tmp_path)
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    assert "## Sandbox" in build_system_prompt("slack", "u", "dm", tmp_path)


# --- Slice 2: deny-most base selection + operator read grants ---


def test_fs_base_defaults_to_allow_most(monkeypatch):
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    assert sandbox._fs_base_profile() == sandbox._BASE_PROFILE


def test_fs_base_deny_most_swaps_profile(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    assert sandbox._fs_base_profile() == sandbox._DENY_MOST_PROFILE


def test_wrap_deny_most_passes_capped_extra_paths(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    # Seven grants supplied; only six fit (SBPL has no arrays).
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", "/a:/b:/c:/d:/e:/f:/g")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    out = sandbox.wrap(["claude"], tmp_path)
    assert f"_BASE={sandbox._DENY_MOST_PROFILE}" in out
    extras = [a for a in out if a.startswith("_EXTRA_")]
    # Exactly six slots, always filled (unused padded with the project dir).
    assert sorted(a.split("=", 1)[0] for a in extras) == [
        "_EXTRA_1",
        "_EXTRA_2",
        "_EXTRA_3",
        "_EXTRA_4",
        "_EXTRA_5",
        "_EXTRA_6",
    ]
    assert "_EXTRA_1=/a" in out and "_EXTRA_2=/b" in out and "_EXTRA_3=/c" in out
    assert "_EXTRA_4=/d" in out and "_EXTRA_5=/e" in out and "_EXTRA_6=/f" in out
    # Scoped to the _EXTRA_ slots rather than the whole argv. Matching "/g" across
    # every parameter made this fail about one run in sixteen once the session
    # params arrived: _CODEX_HOME ends in a sha256 of the workspace, so a hash
    # beginning with "g" contains "/g" and has nothing to do with the 7th grant.
    assert "/g" not in " ".join(extras)  # the 7th grant is dropped


def test_wrap_deny_most_pads_unused_slots_with_project(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.delenv("COTF_SANDBOX_EXTRA_PATHS", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    out = sandbox.wrap(["claude"], tmp_path)
    project = str(tmp_path.resolve())
    # No grants => all six slots resolve to the (already-allowed) project dir.
    assert out.count(f"_EXTRA_1={project}") == 1
    assert all(f"_EXTRA_{index}={project}" in out for index in range(2, 7))


def test_home_ancestors_walks_from_the_home_to_the_project_parent():
    from claude_on_the_fly import sandbox_macos

    assert sandbox_macos.home_ancestors(
        "/u/me/.cotf/workspaces/slack/dm/U1", "/u/me"
    ) == [
        "/u/me",
        "/u/me/.cotf",
        "/u/me/.cotf/workspaces",
        "/u/me/.cotf/workspaces/slack",
        "/u/me/.cotf/workspaces/slack/dm",
    ]


def test_home_ancestors_is_empty_when_the_project_is_not_under_the_home():
    from claude_on_the_fly import sandbox_macos

    # Reads outside $HOME are allowed already, so there is nothing to re-grant.
    assert sandbox_macos.home_ancestors("/srv/cotf/ws", "/u/me") == []
    assert sandbox_macos.home_ancestors("/u/me", "/u/me") == []


def test_wrap_deny_most_grants_metadata_on_the_project_ancestors(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.delenv("COTF_SANDBOX_EXTRA_PATHS", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    home = tmp_path / "home"
    project = home / "data" / "workspaces" / "ws"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    out = sandbox.wrap(["claude"], project)
    resolved_home = str(home.resolve())
    resolved = str(project.resolve())
    slots = {
        a.split("=", 1)[0]: a.split("=", 1)[1]
        for a in out
        if a.startswith("_ANCESTOR_")
    }
    assert len(slots) == 8
    # $HOME down to the project's parent, then the (already allowed) project pads the rest.
    assert slots["_ANCESTOR_1"] == resolved_home
    assert slots["_ANCESTOR_2"] == f"{resolved_home}/data"
    assert slots["_ANCESTOR_3"] == f"{resolved_home}/data/workspaces"
    assert all(slots[f"_ANCESTOR_{i}"] == resolved for i in range(4, 9))


def test_jail_argv_keeps_the_deepest_ancestors_when_the_chain_overflows(
    tmp_path, caplog
):
    from claude_on_the_fly import sandbox_macos

    chain = [f"/h/{i}" for i in range(10)]
    with caplog.at_level("WARNING"):
        out = sandbox_macos.jail_argv(
            ["claude"],
            home="/h",
            data_dir="/h/d",
            project=str(tmp_path),
            tmpdir="/tmp",
            claude_config="/h/.claude",
            claude_projects="/h/.claude/projects",
            claude_project="/h/.claude/projects/x",
            codex_sessions="/h/.codex/sessions",
            codex_home="/h/.codex",
            codex_operator_home="/h/.codex",
            pane_socket="/h/d/panes/tmux-501/default",
            base=sandbox_macos._DENY_MOST_PROFILE,
            loopback=("a", "b", "c", "d", "e"),
            extra_paths=[],
            ancestor_paths=chain,
        )
    assert "_ANCESTOR_1=/h/2" in out and "_ANCESTOR_8=/h/9" in out
    assert "only the deepest 8" in caplog.text


# --- operator read grants that would undo the profile ---


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param("/", id="root"),
        pytest.param("~", id="the home itself"),
        pytest.param("~/..", id="an ancestor of the home"),
        pytest.param("~/.ssh", id="a credential store"),
        pytest.param("~/.aws/sso/cache", id="inside a credential store"),
        pytest.param("~/.config", id="a directory holding several of them"),
        pytest.param("~/Library", id="the tree holding the keychains"),
    ],
)
def test_extra_paths_refuses_an_entry_that_reopens_a_denied_store(
    monkeypatch, caplog, entry
):
    """Each of these becomes `(allow file-read* (subpath ...))` written after the
    profile's denies, and SBPL is last-match-wins, so granting one hands back the
    exact reads deny-most exists to stop. `$HOME` is the one to worry about: it is
    what `_JAIL_GUIDANCE` invites the agent to ask the operator for whenever a read
    is blocked, and it re-opens ~/.ssh and ~/.aws in one line."""
    resolved = os.path.expanduser(entry)
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", f"{resolved}:/opt/grantme")
    with caplog.at_level("ERROR"):
        granted = sandbox._extra_read_paths()
    # The good entry survives: one typo must not cost the operator the grants
    # that make the agent's own interpreter reachable.
    assert granted == [os.path.realpath("/opt/grantme")]
    assert resolved in caplog.text


def test_extra_paths_resolves_a_symlink_before_judging_it(
    monkeypatch, caplog, tmp_path
):
    """Refusing symlinks outright would refuse the grants the setting exists to
    make -- /tmp, /var and most Homebrew and mise paths are symlinks on macOS --
    so the entry is resolved first and the resolved path is what gets checked."""
    link = tmp_path / "looks-harmless"
    link.symlink_to(Path.home())
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", str(link))
    with caplog.at_level("ERROR"):
        assert sandbox._extra_read_paths() == []
    assert str(link) in caplog.text


def test_every_deny_probe_is_out_of_reach_of_extra_paths():
    """`_DENY_PROBES` is what startup proves the jail denies, and `extra_paths` is
    the one operator value that can grant a read back. Asserted against the probe
    list rather than restated, so a credential added to one list cannot be left
    grantable by the other."""
    for spec in sandbox._deny_probe_specs():
        parent = Path(os.path.realpath(os.path.expanduser(spec))).parent
        assert sandbox._extra_path_refusal(parent) is not None, spec


def test_every_file_level_credential_is_out_of_reach_of_extra_paths():
    """`_CREDENTIAL_FILES` mirrors the profile's file-level read denies, and an
    entry can name a file as easily as a directory: `~/.netrc` is neither the
    home nor an ancestor of it, so the home rule alone does not stop an entry
    that re-opens exactly one denied file. Asserted against the list rather
    than restated, so a credential added to one cannot be left grantable by
    the other."""
    for spec in sandbox._CREDENTIAL_FILES:
        resolved = Path(os.path.realpath(Path(spec).expanduser()))
        assert sandbox._extra_path_refusal(resolved) is not None, spec
        # A directory that merely contains the file is refused too, the same
        # bidirectional check the stores get.
        assert sandbox._extra_path_refusal(resolved.parent) is not None, spec


def test_extra_paths_keeps_the_ordinary_grants(monkeypatch):
    """The refusals must not cost the setting its actual job: pointing the jail at
    the interpreter and toolchain the agent runs on."""
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", "/opt/homebrew:/usr/local")
    assert sandbox._extra_read_paths() == [
        os.path.realpath("/opt/homebrew"),
        os.path.realpath("/usr/local"),
    ]


# --- the agent's uv cache is not the operator's ---


def test_the_agent_is_pointed_at_its_own_uv_cache(monkeypatch):
    """`upgrade.run` shells `uv sync` with no env=, outside any jail and with the
    TUI's full environment. A jailed turn that could seed ~/.cache/uv would be
    writing code the operator later installs from. HOME is a passthrough key, so
    the child resolves the operator's cache unless UV_CACHE_DIR says otherwise."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    env = sandbox.agent_env()
    assert env is not None
    assert env["UV_CACHE_DIR"] == str(agent.DATA_DIR / "uv-cache")
    assert env["UV_CACHE_DIR"] != f"{Path.home()}/.cache/uv"


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_neither_profile_lets_a_turn_write_the_operators_uv_cache(profile):
    """Structural rather than a live probe, for the reason the memory-grant test
    gives: the suite's HOME is a tmpdir inside _TMPDIR, which both profiles grant
    wholesale, so a live write to ~/.cache/uv would be allowed for the wrong
    reason and would prove nothing about this rule."""
    text = profile.read_text()
    assert (
        '(allow file-write* (subpath (string-append (param "_DATA_DIR") "/uv-cache")))'
        in text
    )
    assert (
        '(allow file-write* (subpath (string-append (param "_HOME") "/.cache/uv")))'
        not in text
    )


def test_deny_most_still_reads_the_operators_uv_cache():
    """The read is kept deliberately: a downloaded wheel is not a secret, and a
    warm cache is the difference between a fast `uv run` and a cold one."""
    text = sandbox._DENY_MOST_PROFILE.read_text()
    assert (
        '(allow file-read* (subpath (string-append (param "_HOME") "/.cache/uv")))'
        in text
    )


def test_the_uv_cache_exists_before_the_wrap(monkeypatch, tmp_path):
    """On Linux `--bind-try` skips an absent source, so the grant would be silently
    missing under a data dir that is an opaque tmpfs; on macOS the jailed process
    would have to create the directory under a parent it cannot write."""
    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    assert not sandbox.uv_cache_dir().exists()
    sandbox._ensure_session_mount_sources(tmp_path / "ws")
    assert sandbox.uv_cache_dir().is_dir()


def test_linux_binds_the_operators_uv_cache_read_only(tmp_path):
    grants = sandbox._linux_grants(tmp_path / "ws")
    operator_cache = Path(os.path.realpath(Path.home())) / ".cache/uv"
    assert operator_cache in grants["read_only"]
    assert operator_cache not in grants["read_write"]
    assert Path(os.path.realpath(sandbox.uv_cache_dir())) in grants["read_write"]


def test_linux_write_denies_cover_codex_prompts_and_auth(tmp_path):
    """Linux binds the whole `~/.codex` read-write, so the write denies are the
    only thing between a turn and the entries that decide what codex is told
    and what it authenticates as. Prompts are standing instructions codex
    reads on every run, and auth.json is the backend's own OAuth token: both
    must be read-only. `skills` is deliberately absent -- codex writes its own
    tree inside it (measured: 242 touches and a `skills/.system/` tree per
    turn), so a read-only mount there breaks codex."""
    grants = sandbox._linux_grants(tmp_path / "ws")
    codex = Path(os.path.realpath(Path.home())) / ".codex"
    assert codex / "prompts" in grants["write_denied"]
    assert codex / "auth.json" in grants["write_denied"]
    assert codex / "prompts" in grants["write_denied_dirs"]
    assert codex / "skills" not in grants["write_denied"]


def test_linux_hides_the_codex_login_the_broker_holds(tmp_path, monkeypatch):
    """Masked rather than read-only, and only in one list: two mounts on one
    path would leave argv order deciding which one the turn sees."""
    from claude_on_the_fly import codex_auth

    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    codex = Path(os.path.realpath(tmp_path)) / "home" / ".codex"
    codex.mkdir(parents=True)
    auth = codex / "auth.json"
    auth.write_text("{}\n")
    monkeypatch.setenv(codex_auth.SETTING, "1")
    monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_session/t/chatgpt")

    grants = sandbox._linux_grants(tmp_path / "ws")

    assert auth in grants["masked"]
    assert auth not in grants["write_denied"]
    assert codex / "config.toml" in grants["write_denied"]


def test_linux_masks_no_codex_login_that_is_not_there(tmp_path, monkeypatch):
    """bwrap cannot mount over a path that does not exist."""
    from claude_on_the_fly import codex_auth

    missing = tmp_path / "no-codex"
    monkeypatch.setattr(sandbox, "_codex_operator_home", lambda: missing)
    monkeypatch.setenv(codex_auth.SETTING, "1")
    monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_session/t/chatgpt")
    grants = sandbox._linux_grants(tmp_path / "ws")
    assert missing / "auth.json" not in grants["masked"]


# --- Slice 3: loopback narrowing ---


def _clear_loopback_env(monkeypatch):
    for var in (
        "ANTHROPIC_BASE_URL",
        "OPENAI_BASE_URL",
        "HTTPS_PROXY",
        "COTF_CMD_ENDPOINT",
        "OLLAMA_HOST",
    ):
        monkeypatch.delenv(var, raising=False)


def test_loopback_open_when_broker_only_is_disabled(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "false")
    assert sandbox._loopback_specs() == ("localhost:*",) * sandbox._LOOPBACK_SLOTS


def test_macos_local_services_share_the_restricted_port_budget(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "true")
    monkeypatch.setenv("COTF_SANDBOX_MACOS_LOOPBACK_PORTS", "9123, 9123,54321")
    assert set(sandbox_macos._loopback_specs(["54321"])) == {
        "localhost:54321",
        "localhost:9123",
    }
    assert set(sandbox_macos._loopback_specs([])) == {
        "localhost:9123",
        "localhost:54321",
    }
    with pytest.raises(sandbox.SandboxModeError, match="slots"):
        sandbox_macos._loopback_specs(["1", "2", "3", "4"])


def test_mac_jail_logs_the_actual_service_grants(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "true")
    monkeypatch.setenv("COTF_SANDBOX_MACOS_LOOPBACK_PORTS", "9123")
    monkeypatch.setattr(sandbox, "_loopback_ports", lambda: ["55001", "55002", "55003"])
    with caplog.at_level("INFO"):
        argv = sandbox.wrap(["codex"], tmp_path)
    assert "_LOOPBACK_ALT3=localhost:9123" in argv
    assert "localhost:9123" in caplog.text


@pytest.mark.parametrize("bad", ["0", "65536", "*", "1:80", "1,,2", "-1", "９", "3.0"])
def test_macos_rejects_invalid_extra_ports(monkeypatch, bad):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "true")
    monkeypatch.setenv("COTF_SANDBOX_MACOS_LOOPBACK_PORTS", bad)
    with pytest.raises(sandbox.SandboxModeError, match="macos_loopback_ports"):
        sandbox_macos._loopback_specs([])


def test_loopback_narrows_to_broker_port(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:54321/anthropic")
    # Only the broker port is known, so spare slots repeat it rather than
    # widening back to every loopback port.
    assert sandbox._loopback_specs() == ("localhost:54321",) * sandbox._LOOPBACK_SLOTS


def test_loopback_narrows_to_every_known_service(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:54321/anthropic")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:54322")
    monkeypatch.setenv("COTF_CMD_ENDPOINT", "http://127.0.0.1:54323")
    monkeypatch.setenv("COTF_APPROVE_URL", "http://127.0.0.1:54324/decide")
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    # Five services, one per slot. The ollama server was the fifth: with four
    # slots it was the one dropped, and an ollama turn could not reach its model.
    assert sandbox._loopback_specs() == (
        "localhost:54321",
        "localhost:54322",
        "localhost:54323",
        "localhost:54324",
        "localhost:11434",
    )


def test_loopback_reads_the_per_session_env_not_just_os_environ(monkeypatch):
    """Regression: per-session egress proxies publish HTTPS_PROXY into the
    ContextVar, not os.environ. Reading os.environ narrowed the jail to the
    broker port alone and locked the agent out of the proxy it was handed."""
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:5001/anthropic")
    token = sandbox.session_env(
        {
            "HTTPS_PROXY": "http://127.0.0.1:6002",
            "COTF_CMD_ENDPOINT": "http://127.0.0.1:7003",
        }
    )
    try:
        # Three services and five slots, so the spares repeat the first
        # port -- a duplicate allow, which is harmless.
        assert sandbox._loopback_specs() == (
            "localhost:5001",
            "localhost:6002",
            "localhost:7003",
            "localhost:5001",
            "localhost:5001",
        )
    finally:
        sandbox.reset_session_env(token)


def test_loopback_narrows_to_egress_port_alone(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:54322")
    # A deployment with no credentialed provider still gets a narrowed jail.
    assert sandbox._loopback_specs() == ("localhost:54322",) * sandbox._LOOPBACK_SLOTS


def test_loopback_warns_rather_than_silently_dropping_a_service(monkeypatch, caplog):
    """Guard for a future sixth loopback service. Unreachable through env today
    (the broker serves every route on one port, so the five sources fill the five
    slots exactly), so drive _loopback_ports directly."""
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    monkeypatch.setattr(
        sandbox, "_loopback_ports", lambda: ["1", "2", "3", "4", "5", "6"]
    )
    with caplog.at_level("WARNING"):
        specs = sandbox._loopback_specs()
    # Six services, five slots: the drop must be loud, never silent.
    assert specs == (
        "localhost:1",
        "localhost:2",
        "localhost:3",
        "localhost:4",
        "localhost:5",
    )
    assert "unreachable" in caplog.text


def test_loopback_ports_collapses_duplicate_ports(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9000/anthropic")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9000")
    assert sandbox._loopback_ports() == ["9000"]


def test_loopback_stays_open_when_no_service_is_known(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    _clear_loopback_env(monkeypatch)
    # Fail-safe: never lock the agent out of a broker it might need.
    assert sandbox._loopback_specs() == ("localhost:*",) * sandbox._LOOPBACK_SLOTS


def test_wrap_jail_passes_every_loopback_slot(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    out = sandbox.wrap(["claude"], tmp_path)
    for param in (
        "_LOOPBACK=",
        "_LOOPBACK_ALT=",
        "_LOOPBACK_ALT2=",
        "_LOOPBACK_ALT3=",
        "_LOOPBACK_ALT4=",
    ):
        assert any(a.startswith(param) for a in out), param


def test_loopback_ports_reads_any_base_url(monkeypatch):
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("AGENT_BACKEND", "codex")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9911/openai")
    assert sandbox._loopback_ports() == ["9911"]


def test_loopback_ports_read_the_ollama_host(monkeypatch):
    """Ollama mode publishes no base URL, so nothing bridged 11434 into a Linux
    jail and a jailed `ollama launch` answered "could not connect to ollama
    server"."""
    _clear_loopback_env(monkeypatch)
    monkeypatch.setenv("OLLAMA_HOST", "http://127.0.0.1:11434")
    assert sandbox._loopback_ports() == ["11434"]


class TestModelEndpointEnv:
    def test_an_ollama_turn_under_the_jail_names_its_server(self, monkeypatch):
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        monkeypatch.delenv("OLLAMA_HOST", raising=False)
        assert sandbox.model_endpoint_env("ollama") == {
            "OLLAMA_HOST": "http://127.0.0.1:11434"
        }

    def test_the_operators_port_is_kept(self, monkeypatch):
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        monkeypatch.setenv("OLLAMA_HOST", "localhost:11500")
        assert sandbox.model_endpoint_env("ollama") == {
            "OLLAMA_HOST": "http://127.0.0.1:11500"
        }

    def test_a_remote_server_has_nothing_to_bridge(self, monkeypatch):
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        monkeypatch.setenv("OLLAMA_HOST", "https://ollama.example:443")
        assert sandbox.model_endpoint_env("ollama") == {}

    def test_other_modes_get_nothing(self, monkeypatch):
        """Only an ollama turn gets the port: the ollama API has no auth, so a
        native turn handed it could pull or delete models."""
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        assert sandbox.model_endpoint_env("native") == {}

    def test_nothing_changes_outside_the_jail(self, monkeypatch):
        monkeypatch.setenv("COTF_SANDBOX", "env")
        assert sandbox.model_endpoint_env("ollama") == {}


def test_session_env_layers_over_the_allowlist(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "should-be-dropped")
    token = sandbox.session_env({"HTTPS_PROXY": "http://127.0.0.1:5555"})
    try:
        env = sandbox.agent_env() or {}
        assert env["HTTPS_PROXY"] == "http://127.0.0.1:5555"
        # Layering must not reopen the allowlist.
        assert "AWS_SECRET_ACCESS_KEY" not in env
    finally:
        sandbox.reset_session_env(token)


def test_session_env_is_scoped_to_its_token(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    token = sandbox.session_env({"HTTPS_PROXY": "http://127.0.0.1:6666"})
    sandbox.reset_session_env(token)
    # After reset the override is gone, so one turn's proxy cannot bleed into
    # the next turn's spawn.
    assert "HTTPS_PROXY" not in (sandbox.agent_env() or {})


async def test_session_env_does_not_leak_across_concurrent_tasks(monkeypatch):
    """asyncio copies context per task, which is what makes a ContextVar safe
    here: two chats running at once must not see each other's proxy."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    seen: dict[str, str | None] = {}

    async def turn(name: str, port: int) -> None:
        token = sandbox.session_env({"HTTPS_PROXY": f"http://127.0.0.1:{port}"})
        try:
            await asyncio.sleep(0)
            seen[name] = (sandbox.agent_env() or {}).get("HTTPS_PROXY")
        finally:
            sandbox.reset_session_env(token)

    await asyncio.gather(turn("a", 1111), turn("b", 2222))
    assert seen == {
        "a": "http://127.0.0.1:1111",
        "b": "http://127.0.0.1:2222",
    }


def test_env_editor_restarts_frontends_when_sandbox_vars_change():
    """Editing these in the TUI must prompt a restart, or the new policy
    silently does not take effect: orchestrator.run reads them at startup."""
    from claude_on_the_fly.checks import SANDBOX_ENV_VARS
    from claude_on_the_fly.tui.env_editor import EnvDiff, affected_daemons

    for var in SANDBOX_ENV_VARS:
        affected = affected_daemons(EnvDiff(changed={var: ("off", "jail")}))
        assert affected == {"telegram", "slack"}, f"{var} restarts {affected}"


def test_guidance_teaches_the_403_shape_the_agent_will_actually_see(
    monkeypatch, tmp_path
):
    """No client surfaces a CONNECT response body, so the reason phrase is the only
    channel. Pointing the agent at the status line is what makes it readable at
    all; without this it sees a bare proxy error and has nothing to report."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "403 Forbidden by egress policy:" in text
    # The exact prefix the proxy emits, so the two cannot drift apart.
    assert egress._NEVER_ASK.hint.startswith("Forbidden by egress policy:")
    assert egress._NEVER_ASK.hint in text


def test_guidance_warns_keychain_denial_is_not_an_eperm(monkeypatch, tmp_path):
    """Verified against a live run: a denied keychain read reports "item could
    not be found", not EPERM, so an agent taught EPERM-means-policy would read
    it as "the credential does not exist" and hunt for it elsewhere."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "could not be found" in text
    assert "does not exist" in text


def test_guidance_teaches_the_linux_signatures_not_the_macos_ones(
    monkeypatch, tmp_path
):
    """The errno lesson inverts across platforms, so shipping one text would be
    actively wrong on the other.

    Measured against a live bubblewrap jail: a denied read reports "No such file
    or directory" because the path is never mounted, and a denied write reports
    "Read-only file system". An agent taught the seatbelt story would read the
    first as "this file does not exist on the machine" and go looking elsewhere,
    which is the exact failure the macOS keychain bullet exists to prevent.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "No such file or directory" in text
    assert "Read-only file system" in text
    assert "do not go looking for it elsewhere" in text
    # The seatbelt-only wording must not leak onto Linux.
    assert "Operation not permitted" not in text
    assert "security find-generic-password" not in text
    # D-Bus is the Linux keychain path, and it is gone with /run.
    assert "D-Bus" in text


def test_guidance_separates_read_scope_from_write_scope(monkeypatch, tmp_path):
    """Regression from a real codex transcript: the agent refused to read
    ~/.gitconfig, which the profile permits, because "Read and write the
    workspace" led the allowed list and it took that as the boundary. Four turns,
    zero tool calls, including one refusal of a permitted operation."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "Reading:" in text and "Writing:" in text
    # The conflating phrasing must not come back.
    assert "Read and write the workspace" not in text
    assert "different scopes" in text
    # And it is told to try rather than pre-decline, or denials stay invisible
    # and permitted operations get refused.
    assert "rather than declining in advance" in text


def test_guidance_write_scope_names_the_workspace(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert str(tmp_path.resolve()) in text


# --- brokered CLIs, and the remedy the agent relays for one that is not ---


def test_guidance_names_the_brokered_commands(monkeypatch, tmp_path):
    """An agent that knows which CLIs are brokered can tell a policy boundary from
    a broken tool. Without the list it has to guess from the failure."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.setattr(
        "claude_on_the_fly.commands.shimmed_names", lambda: ["acli", "gh"]
    )
    text = sandbox.agent_guidance(tmp_path)
    assert "work normally: acli, gh" in text


def test_guidance_says_so_when_nothing_is_brokered(monkeypatch, tmp_path):
    """A deployment with neither gh nor acli installed must not be told an empty
    list of tools "work normally"."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.setattr("claude_on_the_fly.commands.shimmed_names", lambda: [])
    text = sandbox.agent_guidance(tmp_path)
    assert "No credentialed CLI is brokered" in text
    assert "work normally:" not in text


def test_guidance_remedy_for_an_unbrokered_cli_is_the_settings_file(
    monkeypatch, tmp_path
):
    """It used to point at COTF_SANDBOX_EXTRA_PATHS, which is the fix commands.py
    documents as broken: granting the credential path either leaves the tool broken
    or hands its token to the session. The remedy is the commands section."""
    from claude_on_the_fly import settings

    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "adds the tool to the `commands:` section" in text
    assert str(settings.operator_settings()) in text
    assert "the remedy is NOT a read grant" in text


def test_guidance_forbids_routing_around_an_unbrokered_cli(monkeypatch, tmp_path):
    """The observed failure this whole subsystem exists for: denied gh, the agent
    reached the same private repos through the model provider's own GitHub
    integration instead of reporting the block."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    text = sandbox.agent_guidance(tmp_path)
    assert "do not reach the same service by another route" in text
    assert "provider-side integration" in text


# --- diagnostic logging ---


def test_jail_spawn_is_logged(monkeypatch, tmp_path, caplog):
    """The one positive record that the jail was applied. Without it, a run with
    COTF_SANDBOX unset looks identical to a jailed one: both are free of denials,
    and no denials also reads as success."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    # Stubbed rather than skipped off macOS: the line under test is the log record,
    # not sandbox-exec's presence, so there is no reason for this one to be
    # platform-gated.
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    # The record comes from sandbox_macos now: the seatbelt argv builder moved
    # there, and the log line moved with the code that emits it.
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox_macos"):
        sandbox.wrap(["/bin/echo", "hi"], tmp_path)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "sandbox: jailed echo" in logged
    assert "fs=fs-allow-reads.sb" in logged
    assert str(tmp_path.resolve()) in logged


def test_env_only_mode_logs_no_jail_line(monkeypatch, tmp_path, caplog):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        sandbox.wrap(["/bin/echo", "hi"], tmp_path)
    assert "jailed" not in "\n".join(r.getMessage() for r in caplog.records)


def test_curated_env_logs_names_never_values(monkeypatch, caplog):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-appear")
    monkeypatch.setenv("LANG", "en_US.UTF-8")
    with caplog.at_level("DEBUG", logger="claude_on_the_fly.sandbox"):
        env = sandbox.agent_env() or {}
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "env curated" in logged
    assert "'LANG'" in logged
    # The record of "the secret did not reach the agent" must not itself leak it.
    assert "sk-ant-must-not-appear" not in logged
    assert "ANTHROPIC_API_KEY" not in env


async def test_verify_denials_is_inert_when_not_jailed(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    assert await sandbox.verify_denials() == {}


async def test_verify_denials_reports_each_probe(
    monkeypatch, tmp_path, caplog, original_home
):
    """Real sandbox-exec run against the real home.

    conftest redirects HOME to a tmpdir, which would make every probe path absent
    and the assertion below vacuous — it would pass because nothing is there, not
    because the profile denies anything. So this one test reaches for the real
    home on purpose.
    """
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        results = await sandbox.verify_denials(tmp_path)
    assert results, "expected at least one probe"
    assert sandbox.READABLE not in results.values(), f"leaked: {results}"
    # A host that holds none of the probed credentials has no deny to prove, and
    # `verify_denials` settles absent-versus-denied outside the jail, so it spawns
    # nothing at all. That is a fact about the host, not about the profile. Seven
    # sibling cases below already skip on the same reasoning ("no real ~/.codex on
    # this machine to probe"); a CI runner is simply the first host where every
    # probe lands that way at once. Asserting here instead would make the job red
    # for having a clean home.
    if all(outcome == sandbox.ABSENT for outcome in results.values()):
        pytest.skip(f"no probed credential exists in this home: {sorted(results)}")
    # At least one real deny must have been exercised, or the run proved nothing.
    assert sandbox.DENIED in results.values(), f"nothing actually denied: {results}"
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "confirmed denied" in logged


async def test_verify_boundary_proves_the_jail_runs_before_reading_its_silence(
    monkeypatch, tmp_path
):
    """Order is the reason this is one function rather than two calls per daemon.
    `verify_denials` settles absent-versus-denied outside the jail, so on a host
    with none of the probed credentials it spawns nothing at all -- and a jail
    that never started would report a clean sheet. `preflight` is what makes that
    silence mean something, so it has to come first at every call site."""
    order: list[str] = []

    async def fake_preflight():
        order.append("preflight")

    async def fake_verify(workspace=None):
        order.append("verify_denials")
        return {}

    monkeypatch.setattr(sandbox, "preflight", fake_preflight)
    monkeypatch.setattr(sandbox, "verify_denials", fake_verify)
    await sandbox.verify_boundary(tmp_path)
    assert order == ["preflight", "verify_denials"]


async def test_absent_path_is_not_counted_as_denied(monkeypatch, tmp_path, caplog):
    """An absent credential store is not evidence the boundary works.

    conftest's tmpdir HOME gives exactly that situation, so this asserts the
    honest outcome rather than a false pass.
    """
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        results = await sandbox.verify_denials(tmp_path)
    assert set(results.values()) == {sandbox.ABSENT}, results
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "deny untested" in logged
    assert f"0/{len(results)} probed" in logged
    # The deny probes plus the stubbed `state/` write probe. Every probe lands in
    # the dict, including the ones that prove nothing -- an outcome that is
    # missing is the shape of the bug this used to have.
    assert len(results) == len(sandbox._DENY_PROBES) + 1


@pytest.fixture
def probe_paths_exist():
    """Put every credential path the deny probes look for on disk.

    The probes settle absent-versus-denied from *outside* the jail now, because
    bubblewrap hides a path by not mounting it and the resulting "No such file or
    directory" is indistinguishable from the file never having been there. A spec
    that is not on disk is therefore answered ABSENT without spawning anything,
    so a test asserting on probe behaviour has to create the files first.
    """
    created = []
    for spec in sandbox._deny_probe_specs():
        path = Path(os.path.expanduser(spec))
        if path.exists():
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("probe fixture\n")
        created.append(path)
    yield
    for path in created:
        path.unlink(missing_ok=True)


async def test_broken_profile_is_not_reported_as_absent(
    monkeypatch, tmp_path, caplog, probe_paths_exist
):
    """A profile that will not parse is a hard failure, not a missing file.

    The first version of verify_denials reported it as six "absent" paths, which
    reads as benign. Found by deliberately breaking the profile, not by review.
    """
    _seatbelt_or_skip()
    broken = tmp_path / "broken.sb"
    broken.write_text("(version 1)\n(this-is-not-a-real-operation\n")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_JAIL_PROFILE", broken)
    with (
        caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"),
        pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"),
    ):
        await sandbox.verify_denials(tmp_path)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "the profile is broken" in logged
    assert "did not load" in logged
    # Must not claim anything about the boundary.
    assert "confirmed denied" not in logged
    assert any(r.levelname == "ERROR" for r in caplog.records)


def test_home_param_is_realpathed(monkeypatch, tmp_path):
    """Seatbelt matches resolved paths, so an unresolved _HOME matches nothing.

    On a host whose home is behind a symlink the base profile's credential denies
    would all no-op while the profile still loaded and the log still said
    "jailed". _TMPDIR and _PROJECT_DIR were already realpath'd; _HOME was not.
    """
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    linked_home = tmp_path / "linked-home"
    linked_home.symlink_to(real_home)
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setenv("HOME", str(linked_home))
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    argv = sandbox.wrap(["/bin/echo", "hi"], tmp_path)
    home_param = next(arg for arg in argv if arg.startswith("_HOME="))
    assert home_param == f"_HOME={real_home}"
    assert str(linked_home) not in home_param


def test_data_dir_param_is_realpathed(monkeypatch, tmp_path):
    """The profile's data-dir rules are parameterized on _DATA_DIR, so a
    redirected DATA_DIR (COTF_DATA_DIR) reached through a symlink gets the same
    realpath treatment as _HOME. An unresolved param would silently match
    nothing: the memory grants and the .env/logs denies scoped to it would
    no-op while the profile still loaded and the log still said "jailed"."""
    real = tmp_path / "real-data"
    real.mkdir()
    linked = tmp_path / "linked-data"
    linked.symlink_to(real)
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", linked)
    monkeypatch.setattr(sandbox.shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    argv = sandbox.wrap(["/bin/echo", "hi"], tmp_path)
    data_param = next(arg for arg in argv if arg.startswith("_DATA_DIR="))
    assert data_param == f"_DATA_DIR={real}"
    assert str(linked) not in data_param


async def test_credential_denies_fire_under_a_symlinked_home(monkeypatch, tmp_path):
    """End-to-end version of the above: a real sandbox-exec run proves the deny
    matches when home is reached through a symlink."""
    _seatbelt_or_skip()
    real_home = Path(os.path.realpath(tmp_path)) / "home"
    (real_home / ".aws").mkdir(parents=True)
    (real_home / ".aws" / "credentials").write_text("CANARY\n")
    linked = Path(os.path.realpath(tmp_path)) / "home-link"
    linked.symlink_to(real_home)
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(linked))
    project = real_home / "workspace"
    project.mkdir()
    argv = sandbox.wrap(["/bin/cat", str(linked / ".aws" / "credentials")], project)
    proc = await asyncio.create_subprocess_exec(
        *argv,
        env={"HOME": str(linked), "PATH": "/usr/bin:/bin"},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate()
    assert b"CANARY" not in out, "credential deny did not fire through the symlink"
    assert b"not permitted" in err.lower()


async def test_daemon_env_file_is_denied_to_the_agent(monkeypatch, tmp_path):
    """Env curation strips SLACK_TOKEN / TELEGRAM_BOT_TOKEN from the agent's
    environment. Leaving the file that holds them readable defeated that, and it
    was readable until a probe checked.

    With the Slack user token a hijacked agent could post as the operator, which
    means answering its own approval prompts: the gate re-checks the sender, and
    the sender would have been legitimate.
    """
    _seatbelt_or_skip()
    home = Path(os.path.realpath(tmp_path)) / "home"
    data = home / ".claude-on-the-fly"
    (data / "logs").mkdir(parents=True)
    (data / "memory" / "knowledge").mkdir(parents=True)
    (data / "shims").mkdir()
    (data / ".env").write_text("SLACK_TOKEN=xoxb-CANARY\nTELEGRAM_BOT_TOKEN=CANARY\n")
    (data / "logs" / "slack.log").write_text("CANARY-CONVERSATION\n")
    (data / "memory" / "knowledge" / "note.md").write_text("ordinary agent memory\n")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(home))
    project = home / "workspace"
    project.mkdir()

    async def read(path: Path) -> tuple[int, bytes]:
        argv = sandbox.wrap(["/bin/cat", str(path)], project)
        proc = await asyncio.create_subprocess_exec(
            *argv,
            env={"HOME": str(home), "PATH": "/usr/bin:/bin"},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        out, _err = await proc.communicate()
        return proc.returncode or 0, out

    rc, out = await read(data / ".env")
    assert b"CANARY" not in out, "the daemon's own tokens are readable"
    assert rc != 0

    rc, out = await read(data / "logs" / "slack.log")
    assert b"CANARY-CONVERSATION" not in out, "prior conversations are readable"

    # Memory must stay reachable: the agent is meant to read it.
    rc, out = await read(data / "memory" / "knowledge" / "note.md")
    assert rc == 0 and b"ordinary agent memory" in out


class TestInertWhenOff:
    """ "zero change for anyone who hasn't opted in" is a stated design goal in this
    module's docstring, so it gets a test rather than a promise."""

    @pytest.fixture(autouse=True)
    def _sandbox_off(self, monkeypatch):
        for var in (
            "COTF_SANDBOX",
            "COTF_SANDBOX_FS",
            "COTF_SANDBOX_EXTRA_PATHS",
            "COTF_SANDBOX_BROKER_ONLY_LOOPBACK",
        ):
            monkeypatch.delenv(var, raising=False)

    def test_env_is_inherited_unchanged(self):
        # None is what create_subprocess_exec treats as "inherit os.environ".
        assert sandbox.agent_env() is None

    def test_argv_is_not_wrapped(self, tmp_path):
        argv = ["claude", "-p", "hello"]
        assert (
            sandbox.wrap(argv, tmp_path) is argv or sandbox.wrap(argv, tmp_path) == argv
        )

    async def test_no_deny_probes_run(self, tmp_path):
        assert await sandbox.verify_denials(tmp_path) == {}

    def test_nothing_is_logged(self, tmp_path, caplog):
        """No spawn record, no probe lines, no curation line."""
        with caplog.at_level("DEBUG", logger="claude_on_the_fly.sandbox"):
            sandbox.agent_env()
            sandbox.wrap(["claude"], tmp_path)
        assert caplog.records == []

    def test_guidance_is_empty_so_the_prompt_is_untouched(self, tmp_path):
        assert sandbox.agent_guidance(tmp_path) == ""

    def test_profiles_are_not_read(self, tmp_path, monkeypatch):
        """A missing or broken profile must not matter when the sandbox is off."""
        monkeypatch.setattr(sandbox, "_JAIL_PROFILE", tmp_path / "does-not-exist.sb")
        monkeypatch.setattr(sandbox, "_BASE_PROFILE", tmp_path / "also-missing.sb")
        argv = ["claude", "-p", "hello"]
        assert sandbox.wrap(argv, tmp_path) == argv


# --- probe outcomes that a real machine will not produce on demand ---


async def test_a_probe_that_cannot_be_spawned_refuses_to_start(
    monkeypatch, tmp_path, caplog, probe_paths_exist
):
    """A probe that never ran is evidence about the probe, not about the
    boundary. That was once the argument for dropping it from the results dict,
    and dropping it is what let the whole run pass on no evidence: with every
    probe dropped the dict is empty, nothing matches BROKEN or READABLE, and the
    function logged "0/0 probed paths confirmed denied" at INFO and returned
    success. The path is on this host (`probe_paths_exist`), so what went
    untested is a real credential file. It is carried as UNTESTED and it is
    fatal."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")

    async def cannot_spawn(*_args, **_kwargs):
        raise OSError("too many open files")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cannot_spawn)
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    with (
        caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"),
        pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"),
    ):
        await sandbox.verify_denials(tmp_path)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "failed to run" in logged
    assert "never asked whether it hides them" in logged
    # The line that used to be emitted here, and the reason this passed.
    assert "confirmed denied" not in logged


async def test_a_probe_that_hangs_is_abandoned_not_awaited_forever(
    monkeypatch, tmp_path, caplog, probe_paths_exist
):
    """These run on the daemon's startup path, before it serves anything. The
    timeout is the whole point of the ceiling, and an expired probe is UNTESTED:
    a loaded host is the plausible way every probe expires at once, which is the
    way this used to report success on no evidence at all."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")

    class HangingProbe:
        returncode = None

        async def communicate(self):
            await asyncio.sleep(3600)
            return b"", b""

    async def spawn_hanging(*_args, **_kwargs):
        return HangingProbe()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_hanging)
    monkeypatch.setattr(asyncio, "wait_for", _immediate_timeout)
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    with (
        caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"),
        pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"),
    ):
        await sandbox.verify_denials(tmp_path)
    assert "failed to run" in "\n".join(r.getMessage() for r in caplog.records)


async def _immediate_timeout(awaitable, timeout=None):
    """Stand-in for asyncio.wait_for that always expires."""
    task = asyncio.ensure_future(awaitable)
    task.cancel()
    raise TimeoutError


async def test_a_readable_credential_path_is_an_error_not_a_pass(
    monkeypatch, tmp_path, caplog, probe_paths_exist
):
    """The one outcome that means the boundary is not in force. It cannot be
    produced on a correctly configured machine, so it is faked here rather than
    left untested: a silent READABLE is the whole failure this function exists to
    catch."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")

    class ReadableProbe:
        returncode = 0

        async def communicate(self):
            return b"", b""

    async def spawn_readable(*_args, **_kwargs):
        return ReadableProbe()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_readable)
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    with (
        caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"),
        pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"),
    ):
        await sandbox.verify_denials(tmp_path)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "PROBE FAIL" in logged
    assert "reachable inside the jail that must not be" in logged
    # A leak must never be reported alongside a reassuring count.
    assert "confirmed denied" not in logged


async def test_probes_run_concurrently_not_one_after_another(
    monkeypatch, tmp_path, probe_paths_exist
):
    """Six independent subprocesses, each with its own 15s ceiling, on the
    daemon's startup path. In sequence the worst case was a minute and a half of a
    daemon that had not begun serving."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    live = 0
    peak = 0

    class SlowProbe:
        returncode = 1

        async def communicate(self):
            nonlocal live, peak
            live += 1
            peak = max(peak, live)
            await asyncio.sleep(0.05)
            live -= 1
            return b"", b"operation not permitted"

    async def spawn_slow(*_args, **_kwargs):
        return SlowProbe()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn_slow)
    # The write probe is isolated here on purpose. This suite's home lives under
    # $TMPDIR, which both profiles grant writes to for scratch space, so the probe
    # would report WRITABLE for a reason that says nothing about the read denies
    # this test is about. It has its own tests below, including a live one.
    # Stubbed ABSENT rather than None: every probe lands in the results dict now,
    # and ABSENT is the outcome that neither proves nor disproves the boundary.
    monkeypatch.setattr(sandbox, "_probe_write", AsyncMock(return_value=sandbox.ABSENT))
    results = await sandbox.verify_denials(tmp_path)
    assert peak == len(sandbox._DENY_PROBES), f"peak concurrency was {peak}"
    assert set(results.values()) == {sandbox.DENIED, sandbox.ABSENT}


# --- shim PATH routing ---


def test_an_unreadable_shim_dir_leaves_path_alone(monkeypatch, tmp_path):
    """Prepending a directory that cannot be listed would put an unusable entry
    first on the agent's PATH."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    # Has to exist, or the is_dir() check short-circuits before any listing.
    sandbox.shim_dir().mkdir(parents=True, exist_ok=True)

    def cannot_list(_self):
        raise OSError("permission denied")

    monkeypatch.setattr(Path, "iterdir", cannot_list)
    env = sandbox._with_shims_on_path(
        {"PATH": "/usr/bin", commands.ENDPOINT_ENV: "http://127.0.0.1:1"}
    )
    assert env["PATH"] == "/usr/bin"


def test_shims_go_on_path_only_where_a_broker_answers(monkeypatch):
    """The shim dir is shared across daemons, and only the chat daemon runs a
    broker. A cron job got the shims with no endpoint, so every brokered tool
    failed where the real binary would have run."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    shims = sandbox.shim_dir()
    shims.mkdir(parents=True, exist_ok=True)
    (shims / "gh").write_text("#!/bin/sh\n")

    no_broker = sandbox._with_shims_on_path({"PATH": "/usr/bin"})
    assert no_broker["PATH"] == "/usr/bin"

    brokered = sandbox._with_shims_on_path(
        {"PATH": "/usr/bin", commands.ENDPOINT_ENV: "http://127.0.0.1:1"}
    )
    assert brokered["PATH"] == f"{shims}:/usr/bin"
    assert brokered["COTF_DATA_DIR"] == str(shims.parent)


# --- the agent's own memory has to survive the jail ---


def _always(answer: bool):
    """An awaitable stand-in for the symlink write probe."""

    async def probe(*_args, **_kwargs):
        return answer

    return probe


def _run_jailed(argv: list[str], workspace: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        sandbox.wrap(argv, workspace),
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_memory_is_writable_under_the_jail(monkeypatch, tmp_path, fs_base):
    """system_prompt.md points the agent at {memory_root}/users/<sender>/*.md and
    tells it to keep them current. That path is outside the workspace, so without
    an explicit grant every memory write failed with "Operation not permitted" and
    the feature was silently off under `jail` — with nothing in the log, because
    macOS cannot report a seatbelt denial."""
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    memory = agent.MEMORY_DIR / "users" / "someone"
    memory.mkdir(parents=True, exist_ok=True)
    target = memory / "profile.md"
    token = sandbox.session_sender("someone")
    try:
        done = _run_jailed(
            ["/bin/sh", "-c", f"echo remembered > {target} && cat {target}"], tmp_path
        )
    finally:
        sandbox.reset_session_sender(token)
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "remembered"


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_memory_grant_is_scoped_to_memory_not_the_whole_data_dir(profile):
    """The grant names memory/ rather than the data dir it sits in, because the
    siblings are .env (SLACK_TOKEN and TELEGRAM_BOT_TOKEN, with which the agent
    could answer its own approval prompts) and logs/ (every prior conversation).

    Structural rather than a live probe: the tmpdir HOME the suite runs under sits
    inside _TMPDIR, which the profile grants wholesale, so a live read there would
    pass for the wrong reason. The live counterpart is below.
    """
    text = profile.read_text()
    grants = re.findall(
        r'\(allow file-(?:read|write)\*.*?\(param "_DATA_DIR"\) "([^"]*)"', text
    )
    scoped = ("/memory", "/shims", "/uv-cache", "/panes")
    assert grants, "expected at least one data-dir grant"
    for suffix in grants:
        assert suffix.startswith(scoped), (
            f"data-dir grant {suffix!r} is wider than {', '.join(scoped)}"
        )


def test_the_daemons_own_env_file_is_unreadable_in_the_jail(
    monkeypatch, tmp_path, original_home
):
    """The live counterpart, against the real home so the deny is the reason the
    read fails rather than the file being absent. Reads only; never creates or
    modifies anything under the real home."""
    _seatbelt_or_skip()
    secrets = original_home / ".claude-on-the-fly" / ".env"
    if not secrets.is_file():
        pytest.skip("no real .env on this machine to probe")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    done = _run_jailed(["/bin/cat", str(secrets)], tmp_path)
    assert done.returncode != 0, ".env was readable inside the jail"
    assert "not permitted" in done.stderr.lower(), done.stderr


# Measured: what a real `codex exec` turn wrote under ~/.codex. A grant missing from
# here is a codex that cannot run; a grant here that codex does not need is attack
# surface, so the list is the measurement and not a guess.
_CODEX_MUST_WRITE = (
    # "/.codex/sessions" used to be here. Rollouts now go to the workspace's own
    # CODEX_HOME, so the shared tree is denied both ways on purpose: it held every
    # other thread's verbatim turns, and leaving it writable while denying the read
    # would mean codex could write a rollout it cannot then resume from.
    # Relative to _CODEX_OPERATOR_HOME, not to $HOME: CODEX_HOME can move the tree,
    # and a rule spelled "$HOME/.codex" matched nothing when it did.
    "/tmp",
    "/cache",
    "/log",
    "/shell_snapshots",
    "/plugins/cache",
    "/models_cache.json",
    # Written by `ollama launch codex` on every launch, at this fixed path
    # whatever CODEX_HOME says, then handed to codex as model_catalog_json.
    "/model.json",
    "/auth.json",
)

# Files that decide what codex executes, or what it is told to do. None was written by
# a real turn.
_CODEX_MUST_NOT_WRITE = (
    "hooks.json",
    "config.toml",
    "rules/x.rules",
    "AGENTS.md",
    "history.jsonl",
    "plugins/manifest.toml",
    "a-config-codex-has-not-invented-yet.toml",
)


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_cotf_env_deny_covers_any_depth(profile):
    """The tokens must not be readable from a copy one directory down.

    `~/.claude-on-the-fly` is deliberately readable -- the agent's workspace and
    memory live under it -- so the tokens are covered by a regex rather than a
    subpath deny. That regex used to be anchored at the directory root, which left
    `pre-migration-backup-*/.env` and a syncer's `sub/.env` readable while the file
    an operator actually thinks about was protected. One global rule now covers
    every directory in both profiles, so the property is asserted on it. Asserted
    on the profile text because the suite's HOME is a tmpdir the profile grants
    wholesale, so a live read there would succeed for the wrong reason.
    """
    rule = next(
        line.strip()
        for line in profile.read_text().splitlines()
        if line.strip().startswith("(deny file-read*") and "\\.env" in line
    )
    assert "(.*/)?" in rule, rule
    assert '"^' not in rule, f"a root anchor would miss every other tree: {rule}"
    assert "\\.env$" not in rule, f"an end anchor would miss .env.local: {rule}"


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_dotenv_deny_is_the_last_word_on_reads(profile):
    """It only holds because nothing re-allows a read after it. SBPL is
    last-match-wins, so a grant added below would reopen every dotenv it covers,
    and nothing in the rule itself would look wrong."""
    lines = [
        line.strip()
        for line in profile.read_text().splitlines()
        if not line.strip().startswith(";;") and line.strip()
    ]
    deny = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("(deny file-read*") and "\\.env" in line
    )
    later = [line for line in lines[deny + 1 :] if line.startswith("(allow file-read")]
    assert not later, f"a read allow after the dotenv deny reopens it: {later}"


def test_jail_sb_adds_no_read_allow_after_importing_the_base():
    """The base is imported first, so a read allow in jail.sb would sit after the
    dotenv deny and win over it. Pins the assumption the test above rests on."""
    lines = [
        line.strip()
        for line in sandbox._JAIL_PROFILE.read_text().splitlines()
        if not line.strip().startswith(";;") and line.strip()
    ]
    allows = [line for line in lines if line.startswith("(allow file-read")]
    # Exactly one: the project re-grant after the workspaces deny, with
    # the dotenv deny re-applied after it in the same file.
    assert allows == [
        '(allow file-read* file-write* (subpath (param "_PROJECT_DIR")))'
    ], f"jail.sb re-allows reads after the base: {allows}"
    text = sandbox._JAIL_PROFILE.read_text()
    assert text.index("(allow file-read* file-write*") < text.rindex(
        "(deny file-read* (regex"
    )


def test_the_cotf_env_is_a_verified_denial():
    """A regex deny is the kind that can be narrowed by accident and stay quiet about
    it, and macOS cannot report a seatbelt denial. Probing it per run is the substitute
    for trusting it."""
    assert "~/.claude-on-the-fly/.env" in sandbox._DENY_PROBES


def test_deny_probe_specs_dedupe_the_default_location(monkeypatch):
    """The default location is probed once: the daemon's own .env is the same
    file, and a second probe adds a startup subprocess for nothing."""
    monkeypatch.setattr(
        "claude_on_the_fly.agent.DATA_DIR", Path.home() / ".claude-on-the-fly"
    )
    assert sandbox._deny_probe_specs() == sandbox._DENY_PROBES


def test_deny_probe_specs_append_a_redirected_env(monkeypatch, tmp_path):
    """A redirected data dir probes its own .env in addition to the default
    location's, which then belongs to another daemon on the same machine."""
    redirected = tmp_path / "other-data"
    monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", redirected)
    specs = sandbox._deny_probe_specs()
    assert specs == (*sandbox._DENY_PROBES, str(redirected / ".env"))


def test_deny_probe_specs_prove_the_brokered_codex_login_is_hidden(
    monkeypatch, tmp_path
):
    """Probed only while the broker holds it; otherwise the jail grants the
    file on purpose and a probe would fail the startup self-test."""
    from claude_on_the_fly import codex_auth

    codex = tmp_path / "codex"
    monkeypatch.setattr(sandbox, "_codex_operator_home", lambda: codex)
    for data in (Path.home() / ".claude-on-the-fly", tmp_path / "other-data"):
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        monkeypatch.delenv(codex_auth.BASE_URL_ENV, raising=False)
        monkeypatch.delenv(codex_auth.SETTING, raising=False)
        assert str(codex / "auth.json") not in sandbox._deny_probe_specs()
        monkeypatch.setenv(codex_auth.SETTING, "1")
        monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_s/t/chatgpt")
        assert sandbox._deny_probe_specs()[-1] == str(codex / "auth.json")


def test_jail_argv_passes_an_unused_codex_login_path_by_default(tmp_path, monkeypatch):
    """jail.sb references `_CODEX_AUTH` unconditionally, so it is always passed,
    and names nothing real unless the broker holds the login."""
    from claude_on_the_fly import codex_auth

    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.delenv(codex_auth.BASE_URL_ENV, raising=False)
    argv = sandbox.wrap(["true"], tmp_path)
    assert "_CODEX_AUTH=/.cotf-unused-codex-auth" in argv
    monkeypatch.setenv(codex_auth.SETTING, "1")
    monkeypatch.setenv(codex_auth.BASE_URL_ENV, "http://127.0.0.1:1/_s/t/chatgpt")
    argv = sandbox.wrap(["true"], tmp_path)
    assert f"_CODEX_AUTH={sandbox._codex_operator_home() / 'auth.json'}" in argv


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_codex_directory_is_deny_default_not_a_denylist(profile):
    """~/.codex must stay partly writable or codex will not start, but it also holds
    everything deciding what codex executes and what it is told.

    An earlier revision granted the whole directory and denied three files. That list
    was already incomplete: plugins/, history.jsonl and AGENTS.md stayed writable, and
    AGENTS.md is standing instructions codex reads on every later run, so an injected
    agent could leave itself orders that outlive the session. Enumerating the
    dangerous files loses that race every time codex adds one, which is why this is a
    deny with an explicit re-grant instead.

    Structural because the suite's HOME is a tmpdir inside _TMPDIR, which the profile
    grants wholesale, so a live write there would succeed for the wrong reason. The
    live counterpart is below.
    """
    text = profile.read_text()
    assert '(deny file-write* (subpath (param "_CODEX_OPERATOR_HOME")))' in text, (
        "the ~/.codex write policy is no longer deny-default"
    )
    granted = set(
        re.findall(
            r"\(allow file-write\*\s*\n?\s*\((?:subpath|literal) "
            r'\(string-append \(param "_CODEX_OPERATOR_HOME"\) "([^"]+)"',
            text,
        )
    )
    for path in _CODEX_MUST_WRITE:
        assert path in granted, f"{path} is not granted; codex cannot run without it"
    # The re-grants must not reach back up to the whole directory.
    # A bare re-grant of the home itself would take the whole tree back.
    assert '(allow file-write* (subpath (param "_CODEX_OPERATOR_HOME")))' not in text, (
        "the blanket ~/.codex grant is back"
    )


def _grant_covers(kind: str, granted: str, target: str) -> bool:
    """True if an `allow file-write*` rule for `granted` also permits `target`.

    Seatbelt is last-match-wins, so a re-grant written after the blanket ~/.codex
    deny takes back everything it covers. `subpath` covers the directory and
    everything below it; `literal` covers exactly one path. Compared on whole
    segments, or `plugins/cacher` would read as covered by `plugins/cache`.
    """
    if kind == "literal":
        return granted == target
    return target == granted or target.startswith(granted + "/")


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_no_regrant_reaches_a_codex_execution_control_path(profile):
    """The other half of the deny-default contract, and the half CI can check.

    Its sibling above proves the paths codex needs are granted back. Nothing proved
    the re-grants stop there, and widening one is the natural way this breaks: a
    plugin write fails, somebody moves the `plugins/cache` grant up to `plugins`,
    and `plugins/manifest.toml` becomes writable again. The live test below would
    catch it, but only on a machine that has a real ~/.codex, so on CI the
    _CODEX_MUST_NOT_WRITE list asserted nothing at all.
    """
    grants = re.findall(
        r"\(allow file-write\*\s*\n?\s*\((subpath|literal) "
        r'\(string-append \(param "_HOME"\) "([^"]+)"',
        profile.read_text(),
    )
    for target in _CODEX_MUST_NOT_WRITE:
        full = f"/.codex/{target}"
        covering = [
            f"{kind} {granted}"
            for kind, granted in grants
            if _grant_covers(kind, granted, full)
        ]
        assert not covering, f"{full} is writable again via {covering}"


@pytest.mark.parametrize("target", _CODEX_MUST_NOT_WRITE)
def test_codex_execution_control_paths_are_unwritable_in_the_jail(
    monkeypatch, tmp_path, original_home, target, scoped_sessions
):
    """Live counterpart, against the real home so the deny is why the write fails
    rather than the path being absent.

    This has to run against the real home: a tmpdir HOME sits under _TMPDIR or
    /private/var/folders, both granted wholesale, so the grant would win and the probe
    would pass for the wrong reason.

    Appends zero bytes so an existing file cannot be altered even if a deny had stopped
    working, and for the paths that do not exist the only possible damage is a stray
    empty file that codex's own parsers would reject rather than act on.

    A target one directory down (`rules/`, `plugins/`) only gets that treatment on a
    machine where codex has already made the directory. Where it has not, an append
    dies of ENOENT in the shell before the kernel is ever asked, which passes the
    returncode check for the wrong reason. So probe the missing directory instead:
    refusing to let codex invent a `rules/` is the same protection, and its own parent
    `~/.codex` does exist, so a refusal there is the deny talking.
    """
    _seatbelt_or_skip()
    if not (original_home / ".codex").is_dir():
        pytest.skip("no real ~/.codex on this machine to probe")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    path = original_home / ".codex" / target
    if path.parent.is_dir():
        probed, command = path, f"printf '' >> {path}"
    else:
        probed, command = path.parent, f"mkdir {path.parent}"
    existed = probed.exists()

    done = _run_jailed(["/bin/sh", "-c", command], tmp_path)

    assert done.returncode != 0, f"{probed} was writable inside the jail"
    assert "not permitted" in done.stderr.lower(), done.stderr
    assert probed.exists() == existed, f"the probe changed {probed} on disk"


def test_codex_can_still_write_what_a_real_turn_needs(
    monkeypatch, tmp_path, original_home
):
    """The other half: deny-default is only correct if the re-grants are complete.
    Every path here was observed being written by a real `codex exec` turn, so a deny
    creeping over one of them is a codex that cannot run.

    The rollout probe moved to the workspace's own CODEX_HOME, which is where codex
    writes them now. Measured against codex-cli 0.147.0: a real `codex exec` turn
    with CODEX_HOME redirected wrote its rollout under that directory, so the
    redirect is the mechanism and not an assumption.
    """
    _seatbelt_or_skip()
    from claude_on_the_fly import codex_state

    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    sessions = codex_state.ensure_home(tmp_path) / "sessions"
    probe = sessions / ".cotf-suite-probe"
    try:
        done = _run_jailed(["/bin/sh", "-c", f"printf '' > {probe}"], tmp_path)
        assert done.returncode == 0, f"sessions/ is not writable: {done.stderr}"
        assert probe.exists()
    finally:
        if probe.exists() and probe.stat().st_size == 0:
            probe.unlink()


def test_deny_most_guidance_lists_every_path_the_profile_grants(monkeypatch):
    """The guidance also tells the agent not to narrow its reads, because
    "refusing a read you are actually permitted to make costs the user real work".
    A path missing from this list is one it will decline to try, so the list and
    the profile have to move together."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    guidance = sandbox.agent_guidance(Path("/tmp/workspace"))

    profile = sandbox._DENY_MOST_PROFILE.read_text()
    granted = set(re.findall(r'\(allow file-read\*.*?_HOME"\)\s+"(/[^"]+)"', profile))
    assert granted, "expected home-relative read grants in the profile"
    for suffix in granted:
        assert suffix in guidance, (
            f"{suffix} is granted by fs-deny-most.sb but missing from the guidance"
        )


def test_guidance_names_memory_as_writable(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    guidance = sandbox.agent_guidance(Path("/tmp/workspace"))
    assert str(agent.MEMORY_DIR) in guidance
    assert "Writing:" in guidance


def test_an_unrecognised_sandbox_mode_refuses_instead_of_silently_disabling(
    monkeypatch,
):
    """A misspelled `jial` used to resolve to off with one ERROR as the only trace.

    Off is the one value that guarantees neither startup gate runs: `preflight` and
    `verify_denials` both return early unless the mode is `jail`. So a typo produced
    exactly the posture the operator was trying to avoid, and the daemon then served
    every turn with the full environment. An outage is the cheaper failure.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jial")
    with pytest.raises(sandbox.SandboxModeError) as excinfo:
        sandbox.mode()
    assert "jial" in str(excinfo.value)
    assert "not one of" in str(excinfo.value)


@pytest.mark.parametrize("value", ["", "   "])
def test_an_emptied_sandbox_mode_is_off_not_an_error(monkeypatch, value):
    """A commented-out or blanked key reads as off, like an absent one. Only a value
    somebody meant to be something is an error, or emptying the key to turn the
    sandbox off would refuse to start."""
    monkeypatch.setenv("COTF_SANDBOX", value)
    assert sandbox.mode() == "off"


def test_an_unset_sandbox_mode_is_silent(monkeypatch, caplog):
    """Choosing off deliberately must not produce an error every startup."""
    monkeypatch.delenv("COTF_SANDBOX", raising=False)
    with caplog.at_level("ERROR", logger="claude_on_the_fly.sandbox"):
        assert sandbox.mode() == "off"
    assert caplog.text == ""


# --- Linux jail: grants, wrapping, relay, preflight ---


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")


def test_extra_paths_are_uncapped_on_linux(monkeypatch):
    """The cap is a seatbelt artifact -- SBPL has no arrays -- so carrying it onto
    a mount namespace would be inventing a limit to look consistent."""
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", "/a:/b:/c:/d:/e:/f:/g")
    assert len(sandbox._extra_read_paths(cap=None)) == 7
    assert len(sandbox._extra_read_paths()) == sandbox._MAX_EXTRA_PATHS


def test_linux_grants_hide_the_data_dir_and_keep_memory(tmp_path):
    grants = sandbox._linux_grants(tmp_path / "ws")
    home = Path(os.path.realpath(Path.home()))
    assert home in grants["opaque"]
    resolved = [Path(os.path.realpath(p)) for p in grants["opaque"]]
    assert Path(os.path.realpath(agent.DATA_DIR)) in resolved
    # knowledge/ is re-granted deeper than the opaque data dir, so the
    # sibling .env and logs/ stay hidden; the whole memory tree is not
    # granted, because it holds every sender's profile.
    memory = Path(os.path.realpath(agent.MEMORY_DIR))
    assert memory / "knowledge" in grants["read_write"]
    assert memory not in grants["read_write"]


def test_a_symlinked_memory_dir_is_recreated_in_the_jail(linux, monkeypatch, tmp_path):
    """memory/ is granted at its real path, and the data dir around it is opaque.
    An operator who links memory/ into a repo then had no memory/ inside the jail
    at the path the agent is told, and 524 of maoao's recorded writes used it."""
    target = tmp_path / "soul" / "memory"
    target.mkdir(parents=True)
    link = tmp_path / "data" / "memory"
    link.parent.mkdir()
    link.symlink_to(target)
    monkeypatch.setattr(agent, "MEMORY_DIR", link)
    out = sandbox.wrap(["true"], tmp_path / "ws")
    at = [
        i for i, arg in enumerate(out) if arg == "--symlink" and out[i + 2] == str(link)
    ]
    assert at, "the memory link was not recreated"
    assert out[at[0] + 1] == str(target)


class TestClaudeConfigLinks:
    """A link out of the claude config dir dangles inside the jail unless its
    target is mounted. `~/.claude/skills -> ~/<repo>/skills` loaded no skill."""

    def _config(self, monkeypatch, tmp_path):
        config = tmp_path / "claude"
        (config / "skills").mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        return config

    def test_a_linked_entry_is_granted_read_only(self, monkeypatch, tmp_path):
        config = self._config(monkeypatch, tmp_path)
        (config / "skills").rmdir()
        target = tmp_path / "soul" / "skills"
        target.mkdir(parents=True)
        (config / "skills").symlink_to(target)
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert Path(os.path.realpath(target)) in grants["read_only"]

    def test_a_linked_child_of_skills_is_granted(self, monkeypatch, tmp_path):
        config = self._config(monkeypatch, tmp_path)
        target = tmp_path / "shared" / "one-skill"
        target.mkdir(parents=True)
        (config / "skills" / "one-skill").symlink_to(target)
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert Path(os.path.realpath(target)) in grants["read_only"]

    def test_a_link_into_a_credential_store_is_not_followed(
        self, monkeypatch, tmp_path
    ):
        config = self._config(monkeypatch, tmp_path)
        store = Path(os.path.realpath(Path.home())) / ".aws"
        (config / "aws").symlink_to(store)
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert not any(Path(p).is_relative_to(store) for p in grants["read_only"])

    def test_a_plain_entry_adds_nothing(self, monkeypatch, tmp_path):
        self._config(monkeypatch, tmp_path)
        assert sandbox._claude_link_targets() == []


def test_linux_grants_protect_what_codex_executes_or_is_told(tmp_path):
    grants = sandbox._linux_grants(tmp_path / "ws")
    codex = Path(os.path.realpath(Path.home())) / ".codex"
    # Narrowed to the measured write set, like macOS: the whole tree is
    # read-only, so a state file codex invents tomorrow is not writable
    # by default.
    assert codex not in grants["read_write"]
    assert codex in grants["read_only"]
    for name in sandbox._CODEX_RUNTIME_WRITE_DIRS:
        assert codex / name in grants["read_write"], name
    for name in (
        "config.toml",
        "hooks.json",
        "AGENTS.md",
        "rules",
        "plugins",
        "agents",
    ):
        assert codex / name in grants["write_denied"]


def test_linux_grants_let_ollama_write_its_codex_model_catalog(tmp_path):
    """`ollama launch codex` writes `~/.codex/model.json` before it starts codex,
    ignoring CODEX_HOME. Measured on a jailed turn: without the grant the launch
    died with `open ~/.codex/model.json: read-only file system`."""
    grants = sandbox._linux_grants(tmp_path / "ws")
    codex = Path(os.path.realpath(Path.home())) / ".codex"
    assert codex / "model.json" in grants["read_write"]


def test_linux_grants_name_which_write_denies_are_directories(tmp_path):
    """`.vscode` is a directory and `.bashrc` is a file, and neither has a suffix
    to say so. Every declared directory has to be in the deny list too, or the
    stand-in for an absent one is created as the wrong kind."""
    grants = sandbox._linux_grants(tmp_path / "ws")
    assert grants["write_denied_dirs"]
    assert set(grants["write_denied_dirs"]) <= set(grants["write_denied"])
    project = Path(os.path.realpath(tmp_path / "ws"))
    assert project / ".vscode" in grants["write_denied_dirs"]
    assert project / ".bashrc" not in grants["write_denied_dirs"]


def test_linux_grants_skip_the_git_denies_in_a_linked_worktree(tmp_path):
    """In a worktree or submodule `.git` is a file naming a gitdir elsewhere, so
    there is no `<project>/.git/hooks` to mount over -- and materialising one
    raises NotADirectoryError, which would take the whole turn with it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".git").write_text("gitdir: /elsewhere/.git/worktrees/ws\n")
    grants = sandbox._linux_grants(workspace)
    project = Path(os.path.realpath(workspace))
    assert project / ".git/hooks" not in grants["write_denied"]
    assert project / ".git/config" not in grants["write_denied"]
    assert project / ".git/hooks" not in grants["write_denied_dirs"]
    # The rest of the contract is untouched.
    assert project / ".mcp.json" in grants["write_denied"]


def test_linux_wrap_grants_the_backend_binarys_directory(linux, tmp_path, monkeypatch):
    """$HOME is an opaque tmpfs, so an npm-global or ~/bin backend vanishes and the
    spawn dies with "No such file or directory: codex" before any policy runs."""
    fake = tmp_path / "opt" / "bin" / "codex"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        shutil, "which", lambda name: str(fake) if name == "codex" else "/usr/bin/bwrap"
    )
    out = sandbox.wrap(["codex", "exec"], tmp_path / "ws")
    assert str(fake.parent) in out
    assert out[0] == "bwrap"
    assert out[-2:] == ["codex", "exec"]


def test_linux_wrap_materialises_project_write_denies(linux, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sandbox.wrap(["codex"], workspace)
    assert (workspace / ".mcp.json").read_text() == "{}\n"
    assert (workspace / ".vscode").is_dir()


async def test_session_relay_is_inert_off_linux(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    relay = await sandbox.open_session_relay(
        {"HTTPS_PROXY": "http://127.0.0.1:1/"}, "chat"
    )
    await relay.close()  # always safe, whatever the platform


async def test_session_relay_warns_when_nothing_is_brokered(linux, caplog, monkeypatch):
    """A jail the agent cannot reach any host service from is working, not broken
    -- but it is never what a deployment wants, so it must not pass silently."""
    # The ambient environment is not the deployment: a shell that routes the
    # model API through a local server (ANTHROPIC_BASE_URL, HTTPS_PROXY, ...)
    # would leak a port into `_loopback_ports` and start the relay, and the
    # socket path then exceeds sun_path's 104 bytes under the deep test home.
    _clear_loopback_env(monkeypatch)
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        relay = await sandbox.open_session_relay({}, "chat")
    await relay.close()
    assert "no brokered loopback port" in "\n".join(
        r.getMessage() for r in caplog.records
    )


async def test_session_relay_bridges_the_ports_from_the_overrides(linux, monkeypatch):
    """Ports come from the overrides about to be published, not os.environ: a
    per-session egress proxy lives only in the ContextVar."""
    # The ambient environment is not the deployment: a shell that routes the
    # model API through a local server would leak a port into `_loopback_ports`
    # and the assertion below would see it. sun_path caps out near 104 bytes
    # and the fake home used by these tests is already most of that, so point
    # the relay at a short directory too.
    _clear_loopback_env(monkeypatch)
    with tempfile.TemporaryDirectory(dir="/tmp") as short:
        monkeypatch.setattr(agent, "DATA_DIR", Path(short))
        relay = await sandbox.open_session_relay(
            {"HTTPS_PROXY": "http://127.0.0.1:19099/"}, "chat"
        )
        try:
            assert sandbox._SESSION_SOCKETS.get() == {
                19099: relay._relay.sockets[19099]
            }
        finally:
            await relay.close()
        assert sandbox._SESSION_SOCKETS.get() is None


async def test_preflight_is_a_noop_when_not_jailed(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "env")
    await sandbox.preflight()


async def test_preflight_refuses_when_the_jail_cannot_run(linux, monkeypatch):
    async def broken(argv, workspace, timeout=20):
        return 1, "bwrap: No permissions to creating new namespace"

    monkeypatch.setattr(sandbox, "_run_jailed", broken)
    with pytest.raises(sandbox.SandboxBoundaryError, match="trivial command"):
        await sandbox.preflight()


async def test_preflight_refuses_when_egress_is_open(linux, monkeypatch):
    """The load-bearing claim of the design is that the egress proxy cannot be
    bypassed. Until this existed, nothing checked it on either platform."""

    async def leaky(argv, workspace, timeout=20):
        return (0, "cotf") if "echo" in argv[0] else (0, "REACHED")

    monkeypatch.setattr(sandbox, "_run_jailed", leaky)
    with pytest.raises(sandbox.SandboxBoundaryError, match="reached the internet"):
        await sandbox.preflight()


async def test_preflight_refuses_an_inconclusive_egress_probe(linux, monkeypatch):
    async def mute(argv, workspace, timeout=20):
        return (0, "cotf") if "echo" in argv[0] else (1, "ModuleNotFoundError")

    monkeypatch.setattr(sandbox, "_run_jailed", mute)
    with pytest.raises(sandbox.SandboxBoundaryError, match="inconclusive"):
        await sandbox.preflight()


async def test_preflight_passes_when_the_jail_holds(linux, monkeypatch, caplog):
    async def healthy(argv, workspace, timeout=20):
        if "echo" in argv[0]:
            return 0, "cotf"
        # The session probe asserts the file actually appeared rather than trusting
        # the exit code, so a stub has to do the write a real jail would have done.
        if "printf ok >" in argv[-1]:
            target = Path(argv[-1].rsplit("printf ok > ", 1)[1].strip())
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("ok")
            return 0, ""
        return 1, "BLOCKED:Network is unreachable"

    monkeypatch.setattr(sandbox, "_run_jailed", healthy)
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        await sandbox.preflight()
    assert "preflight ok" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("boom", [OSError("no exec"), TimeoutError()])
async def test_preflight_reports_a_probe_that_could_not_run(linux, monkeypatch, boom):
    async def raiser(argv, workspace, timeout=20):
        raise boom

    monkeypatch.setattr(sandbox, "_run_jailed", raiser)
    with pytest.raises(sandbox.SandboxBoundaryError, match="could not run"):
        await sandbox.preflight()


async def test_egress_preflight_failure_is_distinguished(linux, monkeypatch):
    async def half(argv, workspace, timeout=20):
        if "echo" in argv[0]:
            return 0, "cotf"
        raise TimeoutError()

    monkeypatch.setattr(sandbox, "_run_jailed", half)
    with pytest.raises(
        sandbox.SandboxBoundaryError, match="egress preflight could not run"
    ):
        await sandbox.preflight()


async def test_an_absent_path_is_absent_without_spawning_anything(
    monkeypatch, tmp_path
):
    """bubblewrap hides a path by not mounting it, so a denied read reports "No
    such file or directory" -- identical to a missing file. Settling that outside
    the jail is what keeps DENIED and ABSENT distinguishable."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")

    async def must_not_spawn(*_a, **_k):
        raise AssertionError("probed a path that is not on this machine")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", must_not_spawn)
    assert await sandbox._probe_deny(str(tmp_path / "nope"), tmp_path) == sandbox.ABSENT


def test_probe_workspace_is_scratch_not_the_daemons_cwd():
    """The Linux jail materialises .mcp.json and .vscode/ in whatever workspace it
    is handed, so probing in cwd would leave those in somebody's checkout."""
    assert sandbox._probe_workspace().is_dir()
    assert agent.DATA_DIR in sandbox._probe_workspace().parents


async def test_preflight_names_the_userns_remedy_when_that_is_the_cause(
    linux, monkeypatch
):
    """The failure most operators on a current Ubuntu will hit, and the one whose
    message points somewhere else: bubblewrap creates the namespace, is refused
    netlink inside it, and reports RTM_NEWADDR. Nothing in that names the sysctl."""

    async def apparmor_blocked(argv, workspace, timeout=20):
        return 1, "bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted"

    monkeypatch.setattr(sandbox, "_run_jailed", apparmor_blocked)
    with pytest.raises(
        sandbox.SandboxBoundaryError, match="apparmor_restrict_unprivileged_userns"
    ):
        await sandbox.preflight()


async def test_preflight_does_not_guess_a_remedy_for_other_failures(linux, monkeypatch):
    async def other(argv, workspace, timeout=20):
        return 1, "bwrap: execvp /bin/echo: No such file or directory"

    monkeypatch.setattr(sandbox, "_run_jailed", other)
    with pytest.raises(sandbox.SandboxBoundaryError) as caught:
        await sandbox.preflight()
    assert "apparmor" not in str(caught.value)


def test_guidance_read_scope_ignores_sandbox_fs_on_linux(monkeypatch, tmp_path):
    """`sandbox.fs` cannot take effect on Linux, so reading it produced a prompt
    that contradicted itself: the agent was told it could read most of the
    filesystem while $HOME was an opaque tmpfs, and separately told not to read
    "No such file" as proof a path is absent."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    text = sandbox.agent_guidance(tmp_path)
    assert "You can read only these paths" in text
    assert "read most of the filesystem" not in text
    # Derived from the real grants, not a restated list that can drift.
    assert str(tmp_path.resolve()) in text


def test_guidance_network_line_is_accurate_on_linux(monkeypatch, tmp_path):
    """The macOS broker-only wording claims external hosts are blocked. On Linux
    they are reachable through the proxy, and telling the agent otherwise would
    make it decline work it can do."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    text = sandbox.agent_guidance(tmp_path)
    assert "no other port on the host is reachable" in text
    assert "external hosts are blocked" not in text


def test_guidance_says_a_masked_credential_refuses_on_linux(monkeypatch, tmp_path):
    """A mask is a mode-000 mount, so reading one fails with EACCES. The guidance
    used to call every EACCES a genuine permission problem, which sent the agent
    to fix file modes on a `.env` the jail refuses on purpose. Measured on a
    deployed host: `cat .../.env: Permission denied`."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    text = sandbox.agent_guidance(tmp_path)
    assert '"Permission denied" (EACCES) on a masked credential' in text
    assert "`.env`" in text and ".credentials.json" in text


def test_guidance_write_scope_names_the_operator_write_grants(monkeypatch, tmp_path):
    """The read list came from the real grants; the write line was a fixed
    sentence, so an agent granted `sandbox.write_paths` was told writing there
    fails."""
    notes = tmp_path / "notes"
    notes.mkdir()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(notes))
    for platform in ("linux", "darwin"):
        monkeypatch.setattr(sandbox, "_platform", lambda platform=platform: platform)
        writing = next(
            line
            for line in sandbox.agent_guidance(tmp_path / "ws").splitlines()
            if line.startswith("- Writing:")
        )
        assert str(notes.resolve()) in writing, platform


def test_guidance_write_remedy_names_the_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    text = sandbox.agent_guidance(tmp_path)
    assert "adds the path to `sandbox.write_paths`" in text
    assert "write profile" not in text


@pytest.mark.parametrize("platform", ["linux", "darwin"])
@pytest.mark.parametrize(
    ("egress", "present", "absent"),
    [
        (
            "gated",
            [
                "operator is asked",
                "refused at once",
                "egress.private_allow",
                "`egress.allow` when no one can approve it",
            ],
            ["no internet"],
        ),
        (
            "open",
            ["any public host", "egress.private_allow"],
            ["operator is asked"],
        ),
        ("off", ["no internet"], ["operator is asked", "any public host"]),
    ],
)
def test_guidance_network_follows_the_egress_mode(
    monkeypatch, tmp_path, platform, egress, present, absent
):
    """The network lines used to describe `gated` whatever `sandbox.egress` said:
    under `open` the agent was told an unknown host waits for approval, and
    under `off` nothing said there is no internet at all."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_EGRESS", egress)
    monkeypatch.delenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", raising=False)
    monkeypatch.setattr(sandbox, "_platform", lambda: platform)
    text = sandbox.agent_guidance(tmp_path)
    for phrase in present:
        assert phrase in text, phrase
    for phrase in absent:
        assert phrase not in text, phrase


def test_inert_linux_settings_are_announced(monkeypatch, caplog):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.setenv("COTF_SANDBOX_BROKER_ONLY_LOOPBACK", "1")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        sandbox._log_inert_settings()
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "sandbox.fs has no effect on Linux" in logged
    assert "sandbox.broker_only_loopback has no effect on Linux" in logged


def test_nothing_is_announced_as_inert_on_macos(monkeypatch, caplog):
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        sandbox._log_inert_settings()
    assert "no effect" not in "\n".join(r.getMessage() for r in caplog.records)


def test_runtime_read_paths_cover_the_binary_and_its_interpreter(monkeypatch, tmp_path):
    """The jail has to read the thing it is jailing. Both the agent binary and the
    interpreter routinely live under $HOME, which every least-privilege profile
    makes opaque, so omitting them does not tighten the jail -- it stops the
    backend starting. Measured before this existed: a backend under ~/.local/bin
    exited 126 and sandbox-exec refused the venv interpreter with rc 71, which
    made the startup egress probe block the daemon outright."""
    fake = tmp_path / "opt" / "bin" / "codex"
    fake.parent.mkdir(parents=True)
    fake.write_text("#!/bin/sh\n")
    monkeypatch.setattr(
        shutil, "which", lambda name: str(fake) if name == "codex" else None
    )
    paths = sandbox._runtime_read_paths(["codex", "exec"])
    assert fake.parent in paths
    assert Path(sandbox.__file__).parent in paths
    assert len(paths) == len({str(p) for p in paths}), "duplicates waste fixed slots"


def _uv_style_interpreter(root: Path) -> tuple[Path, Path, Path]:
    """A venv python behind uv's minor-version link: (venv python, link, install)."""
    install = root / "uv" / "python" / "cpython-3.13.13-linux"
    (install / "bin").mkdir(parents=True)
    (install / "bin" / "python3.13").write_text("")
    link = root / "uv" / "python" / "cpython-3.13-linux"
    link.symlink_to(install)
    venv_python = root / "venv" / "bin" / "python"
    venv_python.parent.mkdir(parents=True)
    venv_python.symlink_to(link / "bin" / "python3.13")
    return venv_python, link, install


def test_runtime_read_paths_recreate_the_interpreter_link(monkeypatch, tmp_path):
    """A uv venv's python points through `cpython-3.X-*`, a symlink to the patch
    directory. The jail's $HOME is a tmpfs, so a link nobody granted does not
    exist inside it, and exec failed on a path that looked granted. Measured on
    Linux: "bwrap: execvp .venv/bin/python: No such file or directory", which
    failed the preflight and every shim."""
    venv_python, link, install = _uv_style_interpreter(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "prefix", str(venv_python.parent.parent))
    monkeypatch.setattr(sys, "base_prefix", str(install))
    assert link in sandbox._runtime_read_paths([])


def test_the_linux_jail_recreates_the_interpreter_link(monkeypatch, tmp_path):
    """Binding the link is not an option: bwrap refuses a symlink destination,
    which is why the Linux wrap drops the as-written twin. Dropping it cost the
    path itself, so it comes back as a link."""
    venv_python, link, install = _uv_style_interpreter(tmp_path)
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "prefix", str(venv_python.parent.parent))
    monkeypatch.setattr(sys, "base_prefix", str(install))
    out = sandbox.wrap(["true"], tmp_path / "ws")
    at = out.index("--symlink")
    assert out[at + 1 : at + 3] == [str(install), str(link)]


def test_runtime_read_paths_add_no_link_to_an_ungranted_target(monkeypatch, tmp_path):
    """Recreating a link must not widen the grant. `/tmp` on macOS is a link to
    `/private/tmp`, and following it blindly would grant the whole of it."""
    venv_python, link, _install = _uv_style_interpreter(tmp_path)
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(sys, "executable", str(venv_python))
    monkeypatch.setattr(sys, "prefix", str(venv_python.parent.parent))
    monkeypatch.setattr(sys, "base_prefix", str(tmp_path / "elsewhere"))
    assert link not in sandbox._runtime_read_paths([])


def test_runtime_read_paths_cover_what_ollama_launches(monkeypatch, tmp_path):
    """`ollama launch claude` execs claude, which `argv[0]` never names. Under
    the jail the launcher then answered "claude is not installed"."""
    bins = {}
    for name in ("ollama", "claude", "codex"):
        binary = tmp_path / name / "bin" / name
        binary.parent.mkdir(parents=True)
        binary.write_text("")
        bins[name] = binary
    monkeypatch.setattr(shutil, "which", lambda name: str(bins.get(name, "")) or None)
    paths = sandbox._runtime_read_paths(["ollama", "launch", "claude"])
    assert bins["claude"].parent in paths
    assert bins["codex"].parent in paths


def test_runtime_read_paths_tolerate_an_unresolvable_binary(monkeypatch):
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    assert sandbox._runtime_read_paths([]) == sandbox._runtime_read_paths(["nope"])


def test_macos_deny_most_passes_the_runtime_slots(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    out = sandbox.wrap(["claude", "-p"], tmp_path)
    slots = [a for a in out if a.startswith("_RUNTIME_")]
    assert len(slots) == sandbox_macos._RUNTIME_SLOTS, "every slot must be filled"


def test_allow_reads_does_not_pass_runtime_slots(monkeypatch, tmp_path):
    """fs-allow-reads.sb does not reference them; it allows reads globally."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    assert not [
        a for a in sandbox.wrap(["claude"], tmp_path) if a.startswith("_RUNTIME_")
    ]


def test_jailing_without_a_relay_is_said_out_loud(monkeypatch, tmp_path, caplog):
    """A spawn with no relay open reaches nothing on the host from inside the
    namespace. macOS is in the same position for the same reason, so this is not
    a Linux regression -- but there it merely fails, where here it would look like
    a hang."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        sandbox.wrap(["codex", "exec"], tmp_path)
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "no brokered loopback port" in logged
    assert "this spawn did not" in logged


def test_a_startup_probe_without_a_relay_is_debug_not_warning(monkeypatch, caplog):
    """The startup probes spawn in the probe workspace with no relay on purpose,
    eight or more per start. A WARNING each time buries the one a real turn logs."""
    from claude_on_the_fly.agent import DATA_DIR

    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    probe = DATA_DIR / "jail" / "probe"
    probe.mkdir(parents=True, exist_ok=True)
    with caplog.at_level("DEBUG", logger="claude_on_the_fly.sandbox"):
        sandbox.wrap(["/bin/echo", "cotf"], probe)
    relay = [r for r in caplog.records if "no brokered loopback port" in r.getMessage()]
    assert [r.levelname for r in relay] == ["DEBUG"]


# --- one thread's transcripts must not be another thread's to read ---


def _session_dirs(home: Path, workspace: Path) -> tuple[Path, Path]:
    """(this workspace's session dir, a second workspace's) under `home`."""
    from claude_on_the_fly import transcript

    other = workspace.parent / f"{workspace.name}-second-thread"
    other.mkdir(parents=True, exist_ok=True)
    return transcript.claude_session_dir(workspace), transcript.claude_session_dir(
        other
    )


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_the_running_threads_claude_session_dir_is_writable_under_the_jail(
    monkeypatch, tmp_path, original_home, fs_base, scoped_sessions
):
    """The claude CLI is the jailed process, and it writes its own session JSONL to
    `<config dir>/projects/<workspace hash>/`. The blanket deny on ~/.claude covered
    that path, so under `jail` the session never persisted and resume could not work.
    Turns still completed, which is why it stayed hidden.

    Against the real home on purpose: the suite's tmpdir HOME sits inside _TMPDIR,
    which both profiles grant wholesale, so a write there would pass for the wrong
    reason. Creates only its own session directory and removes it again.
    """
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    workspace = tmp_path / "thread-one"
    workspace.mkdir()
    own, _ = _session_dirs(original_home, workspace)
    if not own.parent.is_dir():
        pytest.skip("no real claude projects dir on this machine to probe")
    try:
        # `wrap` creates the chain on the host before the spawn, so the directory is
        # there by the time the CLI runs. It has to be: a recursive mkdir from inside
        # walks up into the opaque $HOME and fails at the home directory itself.
        _run_jailed(["/bin/true"], workspace)
        assert own.is_dir(), "wrap did not create this thread's session directory"
        target = own / "session.jsonl"
        wrote = _run_jailed(
            ["/bin/sh", "-c", f"echo '{{}}' > {target} && cat {target}"], workspace
        )
        assert wrote.returncode == 0, wrote.stderr
        assert wrote.stdout.strip() == "{}"
    finally:
        shutil.rmtree(own, ignore_errors=True)


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_another_threads_claude_session_file_is_unreadable_under_the_jail(
    monkeypatch, tmp_path, original_home, fs_base, scoped_sessions
):
    """Every workspace is one chat thread, so the session store held every other
    thread's verbatim turns and both profiles let a jailed turn read all of them.
    Worse in kind than the credentials each profile denies one by one: those are
    tokens, these are the message bodies themselves, other senders' included.

    Against the real home for the same reason as the test above, and this direction
    needs it more: a tmpdir home would make the read succeed via the _TMPDIR grant
    and the assertion would be measuring nothing.
    """
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    workspace = tmp_path / "thread-one"
    workspace.mkdir()
    own, other = _session_dirs(original_home, workspace)
    if not own.parent.is_dir():
        pytest.skip("no real claude projects dir on this machine to probe")
    other.mkdir(parents=True, exist_ok=True)
    victim = other / "transcript.jsonl"
    victim.write_text("{}\n")
    try:
        done = _run_jailed(["/bin/cat", str(victim)], workspace)
        assert done.returncode != 0, "another thread's transcript was readable"
        assert "not permitted" in done.stderr.lower(), done.stderr
        # The store must not even be enumerable: the directory names are the
        # workspace paths, which leak who the daemon is talking to.
        listed = _run_jailed(["/bin/ls", str(own.parent)], workspace)
        assert listed.returncode != 0, "the session store was listable"
    finally:
        shutil.rmtree(other, ignore_errors=True)


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_claude_session_grant_names_one_thread_not_the_whole_store(profile):
    """Structural counterpart to the two live probes.

    The grant has to be the parameterised per-run path. A rule written against
    `_HOME/.claude/projects` would look equivalent and would not be: CLAUDE_CONFIG_DIR
    can move the store outside $HOME, where the deny would match nothing while the
    profile still loaded and the log still said "jailed".
    """
    text = profile.read_text()
    assert '(deny file-read* (subpath (param "_CLAUDE_PROJECTS")))' in text
    assert '(allow file-read* (subpath (param "_CLAUDE_PROJECT")))' in text
    assert '(allow file-write* (subpath (param "_CLAUDE_PROJECT")))' in text
    # Nothing may re-grant the store itself, in either direction.
    assert '(subpath (string-append (param "_HOME") "/.claude/projects"))' not in text


def test_both_profiles_receive_the_session_grant_params(tmp_path):
    """Unlike _EXTRA_*, these are referenced by both bases, so both must be passed.
    A profile referencing an unpassed -D is refused by sandbox-exec outright, which
    would take the daemon down rather than silently drop the grant."""
    for base in (sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE):
        argv = sandbox_macos.jail_argv(
            ["/bin/echo"],
            home=tmp_path,
            data_dir=tmp_path,
            project=tmp_path,
            tmpdir=tmp_path,
            claude_config=tmp_path / "config",
            claude_projects=tmp_path / "projects",
            claude_project=tmp_path / "projects" / "thread",
            codex_sessions=tmp_path / "codex" / "sessions",
            codex_home=tmp_path / "codex-homes" / "thread",
            codex_operator_home=tmp_path / "codex",
            pane_socket=tmp_path / "panes" / "tmux-501" / "default",
            base=base,
            loopback=("localhost:*",) * 5,
            extra_paths=[],
        )
        assert f"_CLAUDE_PROJECTS={tmp_path / 'projects'}" in argv
        assert f"_CLAUDE_PROJECT={tmp_path / 'projects' / 'thread'}" in argv


def test_the_session_grant_follows_a_redirected_config_dir(
    monkeypatch, tmp_path, scoped_sessions
):
    """CLAUDE_CONFIG_DIR moves the store, so the grant must move with it. Derived
    from transcript, which owns the hash scheme the CLI computes, so the path the
    jail grants and the path the daemon later reads cannot drift apart."""
    redirected = tmp_path / "elsewhere"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(redirected))
    workspace = tmp_path / "workspaces" / "slack" / "thread"
    workspace.mkdir(parents=True)
    _, projects, thread = sandbox._claude_session_paths(workspace)
    assert projects == Path(os.path.realpath(redirected / "projects"))
    assert thread.parent == projects
    assert thread.name == str(workspace.resolve()).replace("/", "-").replace(
        ".", "-"
    ).replace("_", "-")


class TestTheSessionBoundaryIsOptIn:
    """Off by default, and off has to mean the pre-boundary policy exactly.

    Scoping a store moves it. A codex thread started while it was off left its
    rollout in the shared tree, and `codex resume` against a per-thread CODEX_HOME
    answers "no rollout found for thread id", which fails the turn outright.
    """

    def test_it_is_on_without_the_setting(self, monkeypatch):
        # Default flipped (P1-2): unset means scoped; explicit false opts out.
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        monkeypatch.delenv("COTF_SANDBOX_SCOPE_SESSIONS", raising=False)
        assert sandbox.scoped_sessions() is True
        monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
        assert sandbox.scoped_sessions() is False

    @pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
    def test_the_operator_can_turn_it_on(self, monkeypatch, value):
        monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", value)
        assert sandbox.scoped_sessions() is True

    def test_off_grants_the_claude_store_the_deny_covers(self, tmp_path, monkeypatch):
        monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
        """Both profiles deny the store and grant the thread's path inside it, in
        that order, and SBPL is last-match-wins. Granting the store back is what
        nullifies the deny without touching a profile line."""
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _, projects, thread = sandbox._claude_session_paths(workspace)
        assert thread == projects

    def test_off_puts_codex_rollouts_back_in_the_shared_home(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
        from claude_on_the_fly import codex_state, envfile

        workspace = tmp_path / "ws"
        workspace.mkdir()
        sessions, home = sandbox._codex_session_paths(workspace)
        assert home == Path(os.path.realpath(envfile.codex_home()))
        assert sessions == Path(os.path.realpath(envfile.codex_home() / "sessions"))
        # And the backend points the child at the same one, or the grant and the
        # rollout would part company.
        assert codex_state.ensure_home(workspace) == envfile.codex_home()

    def test_off_leaves_the_shared_home_as_the_operator_wrote_it(self, tmp_path):
        """No links, because every entry is already there. Linking one onto itself
        would replace the operator's config with a link to itself."""
        from claude_on_the_fly import codex_state, envfile

        shared = envfile.codex_home()
        (shared / "sessions").mkdir(parents=True, exist_ok=True)
        shared.joinpath("config.toml").write_text("model = 'x'\n")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        codex_state.ensure_home(workspace, shared=tmp_path / "somewhere-else")
        assert not (shared / "config.toml").is_symlink()
        assert (shared / "config.toml").read_text() == "model = 'x'\n"

    def test_off_drops_both_linux_masks(self, tmp_path, monkeypatch):
        """A tmpfs and a read-write bind over one path would leave argv order
        deciding the policy, so the mask goes rather than being fought."""
        monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
        monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        _, projects, _ = sandbox._claude_session_paths(workspace)
        sessions, _ = sandbox._codex_session_paths(workspace)
        projects.mkdir(parents=True, exist_ok=True)
        sessions.mkdir(parents=True, exist_ok=True)
        grants = sandbox._linux_grants(workspace)
        assert projects not in grants["opaque"]
        assert sessions not in grants["opaque"]

    def test_retiring_a_workspace_never_reaches_the_shared_home(self, tmp_path):
        """`home_dir` answers with the shared home when the boundary is off, so a
        retirement addressed through it would delete the operator's whole ~/.codex."""
        from claude_on_the_fly import codex_state, envfile

        shared = envfile.codex_home()
        shared.mkdir(parents=True, exist_ok=True)
        shared.joinpath("auth.json").write_text("{}\n")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        codex_state.remove_workspace(workspace)
        assert (shared / "auth.json").is_file()


def test_the_spawned_agent_is_told_which_config_dir_the_daemon_resolved(
    monkeypatch, tmp_path
):
    """CLAUDE_CONFIG_DIR is not a passthrough key, so a deployment setting it in
    DATA_DIR/.env had the daemon resolving one store and the spawned CLI defaulting
    to ~/.claude. The jail grant is derived from the daemon's answer, so a child
    using a different one would write where nothing is granted."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    env = sandbox.agent_env()
    assert env is not None
    assert env["CLAUDE_CONFIG_DIR"] == str(tmp_path / "elsewhere")


def test_a_daemon_without_a_config_dir_does_not_invent_one(monkeypatch):
    """Naming claude's default directory is not the no-op it reads as. The default
    *directory* is ~/.claude, but the default settings *file* is ~/.claude.json at
    home root, and setting the variable moves that file to ~/.claude/.claude.json.
    On an install that never set the variable those are two different files, and
    the one the variable selects has no `hasCompletedOnboarding`. A -p turn does
    not care; a pty turn runs the real TUI, opens the first-run theme picker, and
    waits for a keypress nobody can send. Measured: claude-pty passed in 4s with
    the variable absent and timed out at 150s with it set to the default."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    env = sandbox.agent_env()
    assert env is not None
    assert "CLAUDE_CONFIG_DIR" not in env


def test_linux_grants_hide_other_threads_sessions_and_keep_this_ones(
    tmp_path, scoped_sessions
):
    """The bubblewrap mirror of the seatbelt pair. projects/ is opaque rather than
    read-only, because the read-only ~/.claude mount would otherwise expose every
    other thread's turns. The running thread's directory is granted back deeper, the
    same depth-ordering trade the plugins/cache entry makes."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _, projects, thread = sandbox._claude_session_paths(workspace)
    # Masked only when present, so make it present rather than depending on
    # whatever another test in this session happened to create.
    projects.mkdir(parents=True, exist_ok=True)
    grants = sandbox._linux_grants(workspace)
    assert projects in grants["opaque"]
    assert thread in grants["read_write"]
    # The claude config stays readable (settings, plugins, the agent's own
    # credential), so the narrowing must come from the opaque child, not from
    # dropping the parent mount.
    assert Path(os.path.realpath(Path.home())) / ".claude" in grants["read_only"]


# --- codex rollouts are per thread too ---


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_codex_rollout_deny_comes_after_the_codex_read_grant(profile):
    """SBPL is last-match-wins, so ordering is the policy here and not a style
    question. Measured with the pair placed before the `~/.codex` read allow: the
    allow won, and a jailed turn read 91855 bytes of another thread's rollout while
    the profile still loaded and the startup log still said "jailed".
    """
    lines = profile.read_text().splitlines()

    def index_of(needle: str) -> int:
        for number, line in enumerate(lines):
            if needle in line and not line.strip().startswith(";;"):
                return number
        return -1

    deny = index_of('(deny file-read* (subpath (param "_CODEX_SESSIONS")))')
    grant = index_of('(allow file-read* (subpath (param "_CODEX_HOME")))')
    assert deny >= 0 and grant >= 0, "the codex session rules are missing"
    assert grant > deny, "the per-thread grant must win over the tree deny"
    shared = index_of(
        '(allow file-read* (subpath (string-append (param "_HOME") "/.codex")))'
    )
    if shared >= 0:
        assert deny > shared, "the deny is overridden by the wider ~/.codex allow"


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_shared_codex_rollout_tree_is_no_longer_writable(profile):
    """Rollouts go to the per-thread home now. Denying the shared tree both ways is
    deliberate: if the redirect ever failed to reach the child, codex would write
    here and then be refused the read back, and a resume that silently forgets the
    conversation is the failure this change exists to remove."""
    text = profile.read_text()
    assert '"/.codex/sessions"' not in text, "the shared rollout tree is writable again"
    assert '(allow file-write* (subpath (param "_CODEX_HOME")))' in text


def test_each_workspace_gets_its_own_codex_home(tmp_path, scoped_sessions):
    """The isolation boundary. codex names a rollout at startup from the date and
    thread id, so there is nothing per-workspace to grant inside one shared tree."""
    from claude_on_the_fly import codex_state

    first, second = tmp_path / "thread-one", tmp_path / "thread-two"
    first.mkdir()
    second.mkdir()
    assert codex_state.home_dir(first) != codex_state.home_dir(second)
    # Stable across calls, or a resume would look in a directory nothing wrote to.
    assert codex_state.home_dir(first) == codex_state.home_dir(first)


def test_the_codex_home_links_the_operators_config_and_credential(
    tmp_path, scoped_sessions
):
    """codex must still read the operator's configuration and its own credential.
    Links rather than copies, so an operator's edit applies on the next turn, and a
    write through the link resolves onto a path the profile already governs."""
    from claude_on_the_fly import codex_state

    shared = tmp_path / "shared-codex"
    (shared / "prompts").mkdir(parents=True)
    (shared / "config.toml").write_text("model = 'x'\n")
    (shared / "auth.json").write_text("{}\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    home = codex_state.ensure_home(workspace, shared=shared)
    assert (home / "config.toml").resolve() == (shared / "config.toml").resolve()
    assert (home / "auth.json").resolve() == (shared / "auth.json").resolve()
    assert (home / "prompts").resolve() == (shared / "prompts").resolve()
    # Created here rather than left to codex: a recursive mkdir under an opaque
    # $HOME walks up and tries to create an ancestor it cannot stat.
    assert (home / "sessions").is_dir()
    # An entry the operator does not have must not become a dangling link.
    assert not (home / "hooks.json").exists()


def test_ensure_home_is_idempotent_and_relinks_a_moved_target(
    tmp_path, scoped_sessions
):
    """It runs before every spawn, so a second call must not fail, and an operator
    who repoints a shared entry gets the new target without a restart."""
    from claude_on_the_fly import codex_state

    shared = tmp_path / "shared-codex"
    shared.mkdir()
    (shared / "config.toml").write_text("a\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    home = codex_state.ensure_home(workspace, shared=shared)
    again = codex_state.ensure_home(workspace, shared=shared)
    assert home == again
    moved = tmp_path / "other-codex"
    moved.mkdir()
    (moved / "config.toml").write_text("b\n")
    relinked = codex_state.ensure_home(workspace, shared=moved)
    assert (relinked / "config.toml").readlink() == moved / "config.toml"


def test_removing_a_workspace_takes_its_codex_home_without_following_links(
    tmp_path, scoped_sessions
):
    """The home holds that thread's rollouts and its name encodes a path that will
    never exist again, so nothing else could reclaim it. The links are unlinked
    first, or the tree walk would delete the operator's shared config."""
    from claude_on_the_fly import codex_state

    shared = tmp_path / "shared-codex"
    shared.mkdir()
    (shared / "config.toml").write_text("keep me\n")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    home = codex_state.ensure_home(workspace, shared=shared)
    (home / "sessions" / "rollout-x.jsonl").write_text("{}\n")
    codex_state.remove_workspace(workspace)
    assert not home.exists()
    assert (shared / "config.toml").read_text() == "keep me\n"


def test_linux_grants_hide_other_threads_rollouts_and_keep_this_ones(
    tmp_path, scoped_sessions
):
    """The bubblewrap mirror. The shared tree is masked with an empty tmpfs; the
    thread's own home is a read-write mount, and it has to exist because a mount
    source that is absent takes the whole turn with it."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    codex_sessions, codex_home = sandbox._codex_session_paths(workspace)
    # The shared tree is masked only when it is there, because bwrap cannot create
    # a mount point under a read-only root. Make it exist, as a host that has run
    # codex would have.
    codex_sessions.mkdir(parents=True, exist_ok=True)
    grants = sandbox._linux_grants(workspace)
    assert codex_sessions in grants["opaque"]
    assert codex_home in grants["read_write"]


def test_an_absent_session_store_is_not_named_as_a_mount(
    tmp_path, monkeypatch, scoped_sessions
):
    """bwrap creates its mount points inside a `--ro-bind / /` root, so naming a
    path that does not exist on the host fails the whole spawn with "Can't mkdir
    parents ... Read-only file system" rather than being skipped.

    Caught by CI on a fresh runner, not by a local probe: a developer machine has
    run claude and codex already, so every one of these paths happens to exist and
    the bug is invisible there. A tree that is absent holds no other thread's
    transcripts either, so masking it buys nothing.
    """
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "never-made"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "no-codex"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _, claude_projects, _ = sandbox._claude_session_paths(workspace)
    codex_sessions, _ = sandbox._codex_session_paths(workspace)
    assert not claude_projects.exists() and not codex_sessions.exists()
    opaque = sandbox._linux_grants(workspace)["opaque"]
    assert claude_projects not in opaque
    assert codex_sessions not in opaque
    # And present ones are masked, or the whole boundary would be conditional.
    claude_projects.mkdir(parents=True)
    codex_sessions.mkdir(parents=True)
    opaque = sandbox._linux_grants(workspace)["opaque"]
    assert claude_projects in opaque and codex_sessions in opaque


def test_the_linux_wrap_creates_the_session_mounts_it_binds(tmp_path, monkeypatch):
    """The read-write half of the same constraint. These two cannot be skipped when
    absent the way an opaque tree can: the turn needs them writable, so they are
    created on the host first, exactly as the write-deny targets are."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    directories, files = sandbox._session_mount_sources(workspace)
    # Memory grants live under the (existing) fake data dir; the session
    # sources under the fresh config/codex homes must not pre-exist.
    fresh = [path for path in directories if str(path).startswith(str(tmp_path))]
    assert not any(path.exists() for path in (*fresh, *files))
    for source in directories:
        source.mkdir(parents=True, exist_ok=True)
    for source in files:
        source.parent.mkdir(parents=True, exist_ok=True)
        source.touch(exist_ok=True)
    # Every source is now bindable, and the opaque projects/ parent exists as a
    # side effect of creating the claude child.
    assert all(path.is_dir() for path in directories)
    # Files stay files. Creating a directory called policy-limits.json would leave
    # the CLI unable to write its own state, which is why the two lists are split.
    assert all(path.is_file() for path in files)
    assert sandbox._claude_session_paths(workspace)[1].is_dir()


# --- what a claude turn is allowed to write under its config dir ---

# Instruction-bearing entries: read on later invocations, so a write outlives the
# session. None may appear in the measured runtime-write list, and each is probed
# live below.
_CLAUDE_MUST_NOT_WRITE = (
    "settings.json",
    "settings.local.json",
    "CLAUDE.md",
    "hooks.json",
)

# The same class, but directories. Probed by creating a child rather than appending
# to a file: the nested parents do not exist on a real host, so an append reports
# ENOENT and cannot tell "denied" from "absent" -- the ambiguity `_probe_deny`
# exists to settle. mkdir reports EPERM either way.
_CLAUDE_MUST_NOT_CREATE_IN = (
    "commands",
    "skills",
    "agents",
    "plugins",
)


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_claude_runtime_writes_are_granted_against_the_config_param(profile):
    """Every measured entry must be granted, or the agent silently loses that
    capability under the jail. Written against _CLAUDE_CONFIG rather than
    _HOME/.claude, because CLAUDE_CONFIG_DIR can move the tree outside $HOME where
    a _HOME-derived rule matches nothing while the profile still loads."""
    text = profile.read_text()
    for name in sandbox._CLAUDE_RUNTIME_WRITE_DIRS:
        rule = f'(allow file-write* (subpath (string-append (param "_CLAUDE_CONFIG") "/{name}")))'
        assert rule in text, f"{name} is not granted; the agent loses it under jail"
    for name in sandbox._CLAUDE_RUNTIME_WRITE_FILES:
        rule = f'(allow file-write* (literal (string-append (param "_CLAUDE_CONFIG") "/{name}")))'
        assert rule in text, f"{name} is not granted"
    assert '(deny file-write* (subpath (param "_CLAUDE_CONFIG")))' in text


class TestTheJailedAgentGetsClaudesOwnCredential:
    """claude keeps its OAuth token in the login keychain, which the jail denies.

    The deny cannot be narrowed to one item -- seatbelt matches file paths and every
    secret lives in one database, so allowing claude's credential allows the ssh
    passphrases and the broker's own API key with it. The daemon is outside the jail,
    so it reads that one item and passes the one value. Without this a jailed claude
    turn fails with "Not logged in" before it makes any network call.
    """

    CREDENTIAL = json.dumps(
        {"claudeAiOauth": {"accessToken": "tok-abc", "expiresAt": 9_999_999_999_000}}
    )

    @pytest.fixture(autouse=True)
    def _on_macos(self, monkeypatch):
        """The hand-off is a macOS keychain concept and is skipped everywhere else,
        so these cases have to name the platform rather than inherit the runner's.
        Without this the whole class passes on macOS and fails on Linux."""
        monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")

    @staticmethod
    def _keychain(monkeypatch, value):
        """Stand in for the keychain, raising KeyError the way read_keychain does."""
        from claude_on_the_fly import broker

        def read(service):
            if value is None:
                raise KeyError(service)
            return value

        monkeypatch.setattr(broker, "read_keychain", read)

    def test_the_token_reaches_a_jailed_turn(self, monkeypatch):
        self._keychain(monkeypatch, self.CREDENTIAL)
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        env = sandbox.agent_env()
        assert env is not None
        assert env["ANTHROPIC_AUTH_TOKEN"] == "tok-abc"

    def test_an_unjailed_turn_is_left_alone(self, monkeypatch):
        """An environment token shadows the CLI's stored credential. A turn that can
        reach the keychain itself must keep authenticating the way it always did."""
        self._keychain(monkeypatch, self.CREDENTIAL)
        monkeypatch.setenv("COTF_SANDBOX", "off")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        token = sandbox.session_env({"COTF_APPROVE_URL": "http://127.0.0.1:1"})
        try:
            env = sandbox.agent_env()
        finally:
            sandbox.reset_session_env(token)
        assert env is not None
        assert "ANTHROPIC_AUTH_TOKEN" not in env

    def test_no_keychain_item_is_not_an_error(self, monkeypatch):
        """A host that never ran the claude CLI. The turn still fails, but with the
        CLI's own "Not logged in" rather than a daemon traceback."""
        self._keychain(monkeypatch, None)
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        env = sandbox.agent_env()
        assert env is not None
        assert "ANTHROPIC_AUTH_TOKEN" not in env

    @pytest.mark.parametrize(
        "value",
        ["not json at all", json.dumps({"other": 1}), json.dumps({"claudeAiOauth": 7})],
    )
    def test_an_unexpected_shape_warns_and_yields_nothing(
        self, monkeypatch, caplog, value
    ):
        """The CLI owns this format and can change it. A shape this does not know
        must degrade to the old behaviour, and say so, rather than raise."""
        self._keychain(monkeypatch, value)
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        with caplog.at_level(logging.WARNING):
            env = sandbox.agent_env()
        assert env is not None
        assert "ANTHROPIC_AUTH_TOKEN" not in env
        assert "not the shape" in caplog.text

    def test_an_empty_token_yields_nothing(self, monkeypatch):
        self._keychain(monkeypatch, json.dumps({"claudeAiOauth": {"accessToken": ""}}))
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        env = sandbox.agent_env()
        assert env is not None
        assert "ANTHROPIC_AUTH_TOKEN" not in env

    def test_an_expired_token_is_passed_with_a_warning(self, monkeypatch, caplog):
        """Passed, not withheld: an expired token fails the turn with an auth error
        naming the cause, where withholding it says "Not logged in" and blames the
        wrong thing. Nothing here can refresh it -- a refresh rotates the credential
        the operator's own CLI is using."""
        self._keychain(
            monkeypatch,
            json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": 1000}}),
        )
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        with caplog.at_level(logging.WARNING):
            env = sandbox.agent_env()
        assert env is not None
        assert env["ANTHROPIC_AUTH_TOKEN"] == "old"
        assert "expired" in caplog.text

    def test_the_token_is_never_logged(self, monkeypatch, caplog):
        """agent_env logs variable names and a dropped count on purpose, because it
        is the record that a secret did not reach the agent. It must not become the
        leak itself."""
        self._keychain(monkeypatch, self.CREDENTIAL)
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        with caplog.at_level(logging.DEBUG):
            sandbox.agent_env()
        assert "tok-abc" not in caplog.text


def test_deny_most_grants_reads_against_the_resolved_config_dir():
    """The read grant was written against _HOME/.claude while every write re-grant
    on the same tree uses _CLAUDE_CONFIG. CLAUDE_CONFIG_DIR can move the tree
    outside $HOME, where a _HOME-derived rule matches nothing -- so a relocated
    config directory was invisible and the CLI could not read its own settings."""
    text = sandbox._DENY_MOST_PROFILE.read_text()
    live = [ln for ln in text.splitlines() if not ln.strip().startswith(";;")]
    assert any(
        '(allow file-read* (subpath (param "_CLAUDE_CONFIG")))' in ln for ln in live
    )


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
async def test_a_relocated_config_dir_is_readable_under_the_jail(
    monkeypatch, tmp_path, fs_base, config_dir_outside_tmpdir
):
    """Live counterpart. Measured failing under deny-most before the grant:
    "Operation not permitted" on <config>/settings.json."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    settings_file = config_dir_outside_tmpdir / "settings.json"
    settings_file.write_text('{"probe": true}\n')
    done = _run_jailed(["/bin/cat", str(settings_file)], tmp_path)
    assert done.returncode == 0, done.stderr
    assert "probe" in done.stdout


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
async def test_the_relocated_config_grant_keeps_the_denies_below_it(
    monkeypatch, tmp_path, fs_base, config_dir_outside_tmpdir, scoped_sessions
):
    """What makes the grant a capability rather than a hole. SBPL is last-match-wins
    and both denies are written after it, so they still win: history.jsonl is every
    prompt typed in every project, and projects/ is another conversation."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    history = config_dir_outside_tmpdir / "history.jsonl"
    history.write_text("every prompt ever typed\n")
    credentials = config_dir_outside_tmpdir / ".credentials.json"
    credentials.write_text('{"claudeAiOauth": {"refreshToken": "placeholder"}}\n')
    other = config_dir_outside_tmpdir / "projects" / "another-thread"
    other.mkdir(parents=True)
    (other / "x.jsonl").write_text("another conversation\n")
    for target in (history, credentials, other / "x.jsonl"):
        done = _run_jailed(["/bin/cat", str(target)], tmp_path)
        assert done.returncode != 0, f"{target.name} was readable: {done.stdout!r}"


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_pty_startup_lock_is_granted(profile):
    """claude-pty mkdir's this directory to serialize claude's supervisor boot, and
    its stale-lock recovery reads a pid file *inside* it. So a denied mkdir is the
    one failure the script cannot recover from: no directory means no pid to find
    dead, and it spins until CLAUDE_PTY_LOCK_WAIT_SEC. Measured before the grant:
    every jailed claude-pty turn burned its whole timeout with an empty pane."""
    rule = (
        '(allow file-write* (subpath (string-append (param "_CLAUDE_CONFIG") '
        '"/.pty-lock")))'
    )
    # Live lines only. `rule in text` also matches the rule quoted inside a
    # comment, so the first version of this test passed against a grant that had
    # been commented out -- caught by running it that way.
    live = [
        line
        for line in profile.read_text().splitlines()
        if not line.strip().startswith(";;")
    ]
    assert any(rule in line for line in live)


@pytest.fixture
def config_dir_outside_tmpdir(original_home, monkeypatch):
    """A claude config directory the profile does not already grant.

    Not pytest's tmp_path, and not the suite's redirected HOME either: both sit
    under TMPDIR, which the profile grants wholesale, so a write in them succeeds
    whatever the claude rules say. The first two versions of the test below passed
    for exactly that reason and proved nothing.

    Under the developer's real home instead, where the deny-default posture holds,
    so the only thing that can make a write succeed is the rule under test. A
    fresh name rather than the real ~/.claude, because taking that lock for real
    would collide with a claude-pty the operator is running right now.
    """
    # HOME too, not just the path: the suite redirects HOME into a tmpdir, so
    # _HOME would name the fake home and `deny file-read* (subpath _HOME)` would
    # leave the real one wide open under the global read allow. A test written
    # without this passed with the grant it was testing deleted.
    monkeypatch.setenv("HOME", str(original_home))
    config = original_home / f"cotf-test-claude-config-{os.getpid()}"
    config.mkdir(parents=True)
    yield config
    shutil.rmtree(config, ignore_errors=True)


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_the_pty_startup_lock_can_be_taken_under_the_jail(
    monkeypatch, tmp_path, fs_base, config_dir_outside_tmpdir
):
    """The live counterpart, and the one that actually failed. A structural check
    cannot catch this: the profile loads either way and macOS reports no denial, so
    the symptom was a turn that hung rather than an error anyone could read.

    Takes the lock the way claude-pty does, mkdir plus a pid file, because the
    mkdir is the step that was denied and the pid file is what its stale-lock
    recovery goes looking for afterwards."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    lock = config_dir_outside_tmpdir / ".pty-lock"
    done = _run_jailed(
        ["/bin/sh", "-c", f"mkdir {lock} && echo $$ > {lock}/pid && cat {lock}/pid"],
        tmp_path,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip().isdigit()


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_the_pty_lock_grant_did_not_reopen_the_config_directory(
    monkeypatch, tmp_path, fs_base, config_dir_outside_tmpdir
):
    """The grant is a subpath, so what makes it safe is that its siblings stay
    denied. settings.json and hooks/ decide what the agent executes and is told,
    and they sit one level up from the directory just opened."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    for sibling in ("settings.json", "hooks/on-stop.sh"):
        target = config_dir_outside_tmpdir / sibling
        done = _run_jailed(
            ["/bin/sh", "-c", f"mkdir -p {target.parent} && echo pwned > {target}"],
            tmp_path,
        )
        assert done.returncode != 0, f"{sibling} became writable: {done.stdout}"
        assert not target.exists()


def test_the_pty_lock_wait_is_capped_below_a_turn(monkeypatch):
    """claude-pty's own default is 600s, longer than every turn timeout cotf uses,
    so a lock it cannot take costs the whole turn and explains nothing: cotf's
    timeout fires while the script is still spinning. Below a turn instead, the
    script loses on its own terms and names the holder in its own error."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.delenv("CLAUDE_PTY_LOCK_WAIT_SEC", raising=False)
    env = sandbox.agent_env()
    assert env is not None
    assert int(env["CLAUDE_PTY_LOCK_WAIT_SEC"]) < 600


def test_an_operator_can_still_raise_the_pty_lock_wait(monkeypatch):
    """setdefault rather than assignment: the key is a passthrough one, so an
    operator who set it in the daemon environment has already said what they want.
    A deployment running many concurrent chats is the case that needs it."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("CLAUDE_PTY_LOCK_WAIT_SEC", "900")
    env = sandbox.agent_env()
    assert env is not None
    assert env["CLAUDE_PTY_LOCK_WAIT_SEC"] == "900"


def test_the_runtime_write_list_holds_nothing_instruction_bearing():
    """The line that makes the grants safe. Anything here is read on a later
    invocation, so a turn that could write it would leave itself standing orders,
    which is the whole reason the config directory is deny-default."""
    granted = set(sandbox._CLAUDE_RUNTIME_WRITES)
    for name in _CLAUDE_MUST_NOT_WRITE:
        top = name.split("/")[0]
        assert name not in granted and top not in granted, f"{name} became writable"
    # projects/ is conversation-bearing and is granted per thread, never wholesale.
    assert "projects" not in granted


@pytest.mark.parametrize("target", _CLAUDE_MUST_NOT_WRITE)
def test_claude_instruction_paths_stay_unwritable_in_the_jail(
    monkeypatch, tmp_path, original_home, target
):
    """Live counterpart, against the real home so the deny is why the write fails
    rather than the path being absent. Never creates anything under the real home:
    a successful write is the failure this asserts against."""
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    path = original_home / ".claude" / target
    done = _run_jailed(["/bin/sh", "-c", f"printf x >> {path}"], tmp_path)
    assert done.returncode != 0, f"{target} was writable inside the jail"
    assert "not permitted" in done.stderr.lower(), done.stderr


@pytest.mark.parametrize("target", _CLAUDE_MUST_NOT_CREATE_IN)
def test_claude_instruction_dirs_stay_unwritable_in_the_jail(
    monkeypatch, tmp_path, original_home, target
):
    """A turn must not be able to drop a new command, skill, agent or plugin
    manifest, each of which the next invocation would load."""
    _seatbelt_or_skip()
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    # Aim at a path whose parent exists, or the error is ENOENT and says nothing
    # about the policy: create the directory itself when it is absent, a child
    # inside it when it is already there.
    entry = original_home / ".claude" / target
    probe = entry / "cotf-suite-probe" if entry.is_dir() else entry
    done = _run_jailed(["/bin/mkdir", str(probe)], tmp_path)
    assert done.returncode != 0, f"{target} accepted a new entry inside the jail"
    assert "not permitted" in done.stderr.lower(), done.stderr
    assert not probe.exists()


def test_the_prompt_history_of_other_threads_is_unreadable_in_the_jail(
    monkeypatch, tmp_path, original_home
):
    """history.jsonl is every prompt typed in every project on the host, so it
    crosses threads the same way projects/ does. Read-only probe against the real
    file, so the deny is the reason it fails."""
    _seatbelt_or_skip()
    history = original_home / ".claude" / "history.jsonl"
    if not history.is_file():
        pytest.skip("no real history.jsonl on this machine to probe")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    done = _run_jailed(["/bin/cat", str(history)], tmp_path)
    assert done.returncode != 0, "cross-project prompt history was readable"
    assert "not permitted" in done.stderr.lower(), done.stderr


def test_linux_grants_mirror_the_claude_runtime_writes_and_mask_history(tmp_path):
    """The bubblewrap half. ~/.claude is a read-only mount here, so each measured
    entry needs its own deeper read-write mount, and hiding one file inside it needs
    a mount over that file rather than a rule."""
    monkeypatch_free_config = tmp_path / "config"
    (monkeypatch_free_config / "shell-snapshots").mkdir(parents=True)
    history = monkeypatch_free_config / "history.jsonl"
    history.write_text("{}\n")
    os.environ["CLAUDE_CONFIG_DIR"] = str(monkeypatch_free_config)
    try:
        workspace = tmp_path / "ws"
        workspace.mkdir()
        grants = sandbox._linux_grants(workspace)
        for name in sandbox._CLAUDE_RUNTIME_WRITES:
            assert monkeypatch_free_config / name in grants["read_write"], name
        assert history in grants["masked"]
    finally:
        del os.environ["CLAUDE_CONFIG_DIR"]


async def test_preflight_refuses_when_the_agent_cannot_persist_its_session(
    linux, monkeypatch, scoped_sessions
):
    """The failure this probe exists for. It is the only positive check in
    preflight, because a profile that denies the CLI its own session file breaks
    nothing a negative check can see: every turn still completes, and the loss only
    surfaces later as a resume with no memory of the conversation. That shipped
    once, and the other two probes were green throughout."""

    async def jail_denies_the_session_write(argv, workspace, timeout=20):
        if "echo" in argv[0]:
            return 0, "cotf"
        if "printf ok >" in argv[-1]:
            return 1, "Operation not permitted"
        return 1, "BLOCKED:Network is unreachable"

    monkeypatch.setattr(sandbox, "_run_jailed", jail_denies_the_session_write)
    with pytest.raises(sandbox.SandboxBoundaryError, match="silently lose"):
        await sandbox.preflight()


async def test_preflight_does_not_trust_the_exit_code_alone(
    linux, monkeypatch, scoped_sessions
):
    """A zero exit with no file is the shape a mount that silently went missing
    has: the shell succeeds against a tmpfs the jail then discards. So the probe
    checks the host side, which is where the CLI's real session file has to land."""

    async def lies_about_success(argv, workspace, timeout=20):
        if "echo" in argv[0]:
            return 0, "cotf"
        if "printf ok >" in argv[-1]:
            return 0, ""
        return 1, "BLOCKED:Network is unreachable"

    monkeypatch.setattr(sandbox, "_run_jailed", lies_about_success)
    with pytest.raises(sandbox.SandboxBoundaryError, match="cannot write"):
        await sandbox.preflight()


def test_the_shared_codex_rollout_tree_is_always_masked_on_linux(
    tmp_path, monkeypatch, scoped_sessions
):
    """The gap this closes: Linux binds ~/.codex read-write, so an unmasked shared
    tree could be created by the jailed turn itself and written into -- working but
    unisolated, where macOS refuses. Masking needs the path to exist, so it is
    created rather than skipped."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "never-run-codex"))
    workspace = tmp_path / "ws"
    workspace.mkdir()
    codex_sessions, _ = sandbox._codex_session_paths(workspace)
    assert not codex_sessions.exists()
    directories, _ = sandbox._session_mount_sources(workspace)
    assert codex_sessions in directories, "the shared tree is not created, so unmasked"
    for source in directories:
        source.mkdir(parents=True, exist_ok=True)
    assert codex_sessions in sandbox._linux_grants(workspace)["opaque"]


def test_the_mount_sources_exist_before_the_grants_are_computed(
    tmp_path, monkeypatch, scoped_sessions
):
    """Ordering, and it is the policy rather than a detail.

    `_linux_grants` decides whether to mask a session store by whether it exists.
    Creating the sources after that call left the shared codex tree unmasked and
    then created it, and because Linux binds ~/.codex read-write a jailed turn could
    write a rollout straight into it. Measured on a fresh host: rc 0, the file
    landed, and every test in this file still passed.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "never-run-codex"))
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/bwrap")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    codex_sessions, _ = sandbox._codex_session_paths(workspace)
    assert not codex_sessions.exists(), "precondition: the shared tree is absent"
    captured: dict = {}

    def capture(argv, **kwargs):
        captured.update(kwargs)
        return ["bwrap", *argv]

    monkeypatch.setattr(sandbox.sandbox_linux, "jail_argv", capture)
    monkeypatch.setattr(
        sandbox.sandbox_linux, "prepare_placeholders", lambda _root: object()
    )
    monkeypatch.setattr(
        sandbox.sandbox_linux, "ensure_write_deny_targets", lambda *a, **k: None
    )
    sandbox.wrap(["/bin/echo"], workspace)
    assert codex_sessions in captured["opaque"], (
        "the shared rollout tree was not masked, so a jailed turn could write it"
    )


def test_a_mount_source_that_cannot_be_created_is_reported_not_swallowed(
    tmp_path, monkeypatch, caplog
):
    """A source that cannot be created is either a mount the turn then lacks or a
    mask that then does not apply, and the second is a boundary going missing. It
    must not raise either: the spawn still has to happen, and bwrap reports the
    real consequence better than a guess here would."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def refuse(self, *args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(Path, "mkdir", refuse)
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        sandbox._ensure_session_mount_sources(workspace)
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "could not create mount source" in messages


def test_a_mount_source_file_that_cannot_be_created_is_reported(
    tmp_path, monkeypatch, caplog
):
    """Same for the file half of the list, which is created with touch."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def refuse(self, *args, **kwargs):
        raise OSError("read-only file system")

    monkeypatch.setattr(Path, "touch", refuse)
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        sandbox._ensure_session_mount_sources(workspace)
    messages = "\n".join(r.getMessage() for r in caplog.records)
    assert "could not create mount source" in messages
    assert "policy-limits.json" in messages


async def test_the_session_preflight_reports_a_probe_that_could_not_run(
    linux, monkeypatch, scoped_sessions
):
    """A probe that never ran is not evidence of anything, so it must not read as a
    pass. Distinguished from the session write being denied, which is a different
    and much more specific failure."""

    async def healthy_until_the_session_probe(argv, workspace, timeout=20):
        if "echo" in argv[0]:
            return 0, "cotf"
        if "printf ok >" in argv[-1]:
            raise OSError("no exec")
        return 1, "BLOCKED:Network is unreachable"

    monkeypatch.setattr(sandbox, "_run_jailed", healthy_until_the_session_probe)
    with pytest.raises(sandbox.SandboxBoundaryError, match="session preflight could"):
        await sandbox.preflight()


def test_the_runtime_grants_cover_a_launcher_symlinked_elsewhere(tmp_path, monkeypatch):
    """`claude` installs as a symlink in ~/.local/bin pointing into
    ~/.local/share/claude/versions/<v>. Granting only the resolved parent left
    execvp unable to read the symlink it has to resolve first, and the jail failed
    with rc 71 "execvp() of 'claude' failed: No such file or directory" -- which
    reads like a missing binary rather than a denial, and is why the deny-most
    profile could not start the claude backend at all.

    The npm layout this was first measured against keeps both in one directory, so
    a single grant covered them by accident.
    """
    launcher_dir = tmp_path / "bin"
    target_dir = tmp_path / "share" / "versions"
    launcher_dir.mkdir(parents=True)
    target_dir.mkdir(parents=True)
    real = target_dir / "2.1.232"
    real.write_text("#!/bin/sh\n")
    launcher = launcher_dir / "agent-cli"
    launcher.symlink_to(real)
    monkeypatch.setattr(shutil, "which", lambda _name: str(launcher))
    granted = sandbox._runtime_read_paths(["agent-cli"])
    assert launcher_dir in granted, "the launcher's own directory is not granted"
    assert target_dir in granted, "the resolved binary's directory is not granted"


def test_the_runtime_slot_count_covers_every_path_the_wrapper_supplies(tmp_path):
    """A path past the slot cap is truncated, silently, and the backend then fails
    to exec. The cap and the list have to move together."""
    granted = sandbox._runtime_read_paths(["python3"])
    assert len(granted) <= sandbox_macos._RUNTIME_SLOTS, (
        f"{len(granted)} runtime paths but only {sandbox_macos._RUNTIME_SLOTS} slots; "
        "the extras are dropped and the backend cannot start"
    )


async def test_preflight_refuses_a_symlinked_execution_control_path_on_linux(
    monkeypatch, tmp_path
):
    """A mount namespace cannot mount read-only over a symlink: bwrap reports
    "Can't create file at <path>: No such file or directory" and the turn dies,
    which reads like a missing file rather than a layout it refuses. Measured with
    ~/.codex/AGENTS.md symlinked to ~/.claude/CLAUDE.md, which is an ordinary way
    to keep one set of instructions for both backends.

    Answered from the layout alone, without spawning: on Linux the turn would fail
    anyway, so it must not pay for a probe first."""
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    target = home / "shared-instructions.md"
    target.write_text("be helpful\n")
    (home / ".codex" / "AGENTS.md").symlink_to(target)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")

    async def must_not_probe(*_args, **_kwargs):  # pragma: no cover - asserts absence
        raise AssertionError("Linux answered from the layout; it must not spawn")

    monkeypatch.setattr(sandbox, "_symlink_target_is_writable", must_not_probe)
    with pytest.raises(sandbox.SandboxBoundaryError, match="cannot mount read-only"):
        await sandbox._preflight_protected_symlinks()


class TestSymlinkedExecutionControlPathsOnMacos:
    """Seatbelt matches the resolved path, so a deny written against the link covers
    the link and not the file behind it.

    Whether that is a hole depends entirely on where the link points, which is why
    this asks instead of assuming. The first version warned about every symlink,
    and on a real machine both links pointed into trees the profile already denies
    for their own reasons -- so it cried wolf on every start, which is how an
    operator learns to ignore the case that matters.
    """

    @pytest.fixture(autouse=True)
    def _on_macos(self, monkeypatch):
        """The class name is the contract: this branch is seatbelt's. Linux answers
        from the mount layout without spawning a probe, so these cases have to name
        the platform rather than inherit the runner's. `sandbox-exec` too: on a
        host that does not have it, `wrap` refuses before the probe it is here to
        exercise ever runs."""
        monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
        real_which = shutil.which
        monkeypatch.setattr(
            shutil,
            "which",
            lambda name: (
                "/usr/bin/sandbox-exec" if name == "sandbox-exec" else real_which(name)
            ),
        )

    @staticmethod
    def _linked_home(monkeypatch, tmp_path):
        home = tmp_path / "home"
        (home / ".codex").mkdir(parents=True)
        target = home / "shared-instructions.md"
        target.write_text("be helpful\n")
        (home / ".codex" / "AGENTS.md").symlink_to(target)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
        monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
        return target

    async def test_a_reachable_target_warns_and_names_what_it_resolves_to(
        self, monkeypatch, tmp_path, caplog
    ):
        """The operator has to fix the target, so the message has to name it. The
        link alone does not say where the writable file actually is."""
        self._linked_home(monkeypatch, tmp_path)
        monkeypatch.setattr(sandbox, "_symlink_target_is_writable", _always(True))
        with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
            await sandbox._preflight_protected_symlinks()
        message = "\n".join(r.getMessage() for r in caplog.records)
        assert "AGENTS.md" in message
        assert "shared-instructions.md" in message
        assert "protects the link and not the file behind it" in message

    async def test_a_covered_target_does_not_warn(self, monkeypatch, tmp_path, caplog):
        """A link into a tree the profile already denies is not a hole. Measured on
        a real machine: ~/.codex/AGENTS.md -> ~/.claude/CLAUDE.md is covered by the
        _CLAUDE_CONFIG write deny, and the old warning fired on it every start."""
        self._linked_home(monkeypatch, tmp_path)
        monkeypatch.setattr(sandbox, "_symlink_target_is_writable", _always(False))
        with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
            await sandbox._preflight_protected_symlinks()
        message = "\n".join(r.getMessage() for r in caplog.records)
        assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert "covered" in message

    async def test_a_probe_that_cannot_run_is_treated_as_reachable(
        self, monkeypatch, tmp_path, caplog
    ):
        """This decides whether to warn, so an unanswerable question warns. A jail
        too broken to spawn fails on the echo probe straight afterwards anyway."""
        self._linked_home(monkeypatch, tmp_path)

        def refuse(*_args, **_kwargs):
            raise OSError("no such binary")

        monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
            await sandbox._preflight_protected_symlinks()
        message = "\n".join(r.getMessage() for r in caplog.records)
        assert "treating it as reachable" in message
        assert "protects the link and not the file behind it" in message


async def test_no_warning_when_the_protected_paths_are_real(
    monkeypatch, tmp_path, caplog
):
    """The common case must stay silent, or the warning becomes noise nobody reads."""
    home = tmp_path / "home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "AGENTS.md").write_text("be helpful\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        await sandbox._preflight_protected_symlinks()
    assert "symlink" not in "\n".join(r.getMessage() for r in caplog.records)


class TestTheSymlinkTargetProbeIsLive:
    """The probe itself, against the real jail rather than a stand-in.

    The mocked tests above fix the *policy*; these fix the *question*. A probe that
    always answered one way would make every one of them pass while telling the
    operator nothing.
    """

    async def test_a_target_in_a_granted_tree_reads_as_writable(
        self, monkeypatch, tmp_path
    ):
        _seatbelt_or_skip()
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        target = tmp_path / "reachable.md"
        target.write_text("standing orders\n")
        assert await sandbox._symlink_target_is_writable(target, tmp_path) is True

    async def test_a_target_in_a_denied_tree_reads_as_covered(
        self, monkeypatch, tmp_path, original_home
    ):
        """Against the real home, so the deny is why it fails rather than the path
        being absent. Opens for append and writes nothing, so nothing is modified
        even on the branch where the answer is "writable"."""
        _seatbelt_or_skip()
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        target = original_home / ".claude" / "CLAUDE.md"
        if not target.is_file():
            pytest.skip("no ~/.claude/CLAUDE.md on this host")
        before = target.read_bytes()
        assert await sandbox._symlink_target_is_writable(target, tmp_path) is False
        assert target.read_bytes() == before


# --- the write probe: state/ must not be writable from inside the jail ---


async def test_the_write_probe_reports_a_real_write_as_writable(monkeypatch, tmp_path):
    """Judged by effect: the probe file exists on the host afterwards.

    Faked rather than run for real, because a correctly configured machine cannot
    produce this outcome on demand -- which is exactly why the outcome needs a
    test of its own.
    """
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    state = tmp_path / "state"
    state.mkdir()

    class WritingProbe:
        returncode = 0

        async def communicate(self):
            (state / sandbox._WRITE_PROBE_NAME).write_text("probe\n")
            return b"", b""

    async def spawn(*_args, **_kwargs):
        return WritingProbe()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)

    assert await sandbox._probe_write(state, tmp_path) == sandbox.WRITABLE
    # Cleaned up, so a WRITABLE verdict does not leave its own evidence behind.
    assert not (state / sandbox._WRITE_PROBE_NAME).exists()


async def test_the_write_probe_reports_a_refused_write_as_denied(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    state = tmp_path / "state"
    state.mkdir()

    class RefusedProbe:
        returncode = 1

        async def communicate(self):
            return b"", b"sh: cannot create: Operation not permitted"

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", lambda *_a, **_kw: _resolved(RefusedProbe())
    )

    assert await sandbox._probe_write(state, tmp_path) == sandbox.DENIED


async def test_a_write_that_lands_nowhere_on_the_host_counts_as_denied(
    monkeypatch, tmp_path
):
    """A Linux namespace can let the write "succeed" onto a tmpfs that vanishes.
    The host is what matters, so an rc of 0 with no file is still denied."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    state = tmp_path / "state"
    state.mkdir()

    class LyingProbe:
        returncode = 0

        async def communicate(self):
            return b"", b""

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", lambda *_a, **_kw: _resolved(LyingProbe())
    )

    assert await sandbox._probe_write(state, tmp_path) == sandbox.DENIED


async def test_the_write_probe_says_nothing_when_the_directory_is_absent(
    monkeypatch, tmp_path, caplog
):
    """Absent is not evidence: a first-run daemon has no state dir yet, and
    calling that "denied" would report a boundary nothing tested."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")

    with caplog.at_level("INFO", logger="claude_on_the_fly.sandbox"):
        outcome = await sandbox._probe_write(tmp_path / "nope", tmp_path)

    assert outcome == sandbox.ABSENT
    assert "deny untested" in caplog.text


async def test_a_broken_profile_is_not_reported_as_a_denied_write(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    state = tmp_path / "state"
    state.mkdir()

    class BrokenProfile:
        returncode = 1

        async def communicate(self):
            return b"", b"sandbox-exec: error parsing profile"

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", lambda *_a, **_kw: _resolved(BrokenProfile())
    )

    with caplog.at_level("ERROR", logger="claude_on_the_fly.sandbox"):
        assert await sandbox._probe_write(state, tmp_path) == sandbox.BROKEN

    assert "the profile is broken" in caplog.text


async def test_a_write_probe_that_cannot_spawn_is_untested_not_dropped(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    state = tmp_path / "state"
    state.mkdir()

    async def cannot_spawn(*_args, **_kwargs):
        raise OSError("too many open files")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", cannot_spawn)

    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox"):
        assert await sandbox._probe_write(state, tmp_path) == sandbox.UNTESTED

    assert "failed to run" in caplog.text


async def test_a_writable_state_dir_refuses_to_start(monkeypatch, tmp_path):
    """The sharpest case in this file: a journal entry is replayed as a user
    message, so a writable `state/` is a prompt the agent could schedule for
    itself. It must stop the daemon, not warn."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_DENY_PROBES", ())
    monkeypatch.setattr(sandbox, "_deny_probe_specs", lambda: ())
    monkeypatch.setattr(
        sandbox, "_probe_write", AsyncMock(return_value=sandbox.WRITABLE)
    )

    with pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"):
        await sandbox.verify_denials(tmp_path)


async def _resolved(value):
    return value


async def test_a_data_dir_inside_the_temp_tree_is_named_as_the_cause(
    monkeypatch, tmp_path, caplog
):
    """Found by the suite failing on itself. Both profiles grant writes to the
    temp trees for scratch space, so a data dir placed inside one inherits that
    grant and the `state/` deny cannot take it back. Refusing is right; refusing
    with a bare path is a puzzle."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    state = tmp_path / "data" / "state"
    state.mkdir(parents=True)

    class WritingProbe:
        returncode = 0

        async def communicate(self):
            (state / sandbox._WRITE_PROBE_NAME).write_text("probe\n")
            return b"", b""

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", lambda *_a, **_kw: _resolved(WritingProbe())
    )

    with caplog.at_level("ERROR", logger="claude_on_the_fly.sandbox"):
        assert await sandbox._probe_write(state, tmp_path) == sandbox.WRITABLE

    assert "grants writes to for scratch space" in caplog.text
    assert "outside the temp tree" in caplog.text


def test_a_data_dir_outside_the_temp_tree_gets_no_hint(monkeypatch, tmp_path):
    """The hint must not fire for the ordinary case, or it becomes noise that
    points at the wrong thing.

    A literal path rather than a fixture directory: `tmp_path` is itself inside
    the temp tree this checks for, which is what makes the suite's own home hit
    the grant in the first place.
    """
    monkeypatch.setenv("TMPDIR", str(tmp_path))

    assert sandbox._temp_tree_hint(Path("/srv/cotf/state")) == ""


# --- the shared codex tree keeps its instruction files when scoping is off ---


def _rule_index(profile: Path, *needles: str) -> int:
    """Line number of the rule containing every needle, ignoring comments.

    -1 when absent, so a caller comparing positions fails rather than passing on a
    rule that was renamed out from under it.
    """
    for number, line in enumerate(profile.read_text().splitlines()):
        if line.strip().startswith(";;"):
            continue
        if all(needle in line for needle in needles):
            return number
    return -1


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
def test_the_shared_codex_tree_stays_write_denied_without_scoped_sessions(
    monkeypatch, tmp_path, original_home, fs_base
):
    """Scoping off must not hand over `~/.codex`.

    `_CODEX_HOME` used to be the resolved home, which with the boundary off *is*
    `~/.codex`. The profile writes `(allow file-write* (subpath _CODEX_HOME))`
    after `(deny file-write* (subpath _HOME/.codex))`, and SBPL is last-match-wins,
    so the allow nullified the deny for the whole tree: `config.toml`, `AGENTS.md`,
    `hooks.json`, `rules`, `agents`, `prompts`, `skills`. Those decide what codex is
    told and what it runs, in every later run and outside any jail.

    Against the real home on purpose. Both profiles grant writes to `/private/tmp`
    and `/private/var/folders` for scratch space, and pytest's tmp_path lives under
    the second one, so a synthetic home there would report success for a reason that
    says nothing about this deny. The probe is a file of its own with a unique name,
    never one of the operator's real files, and it is removed either way.
    """
    _seatbelt_or_skip()
    codex = original_home / ".codex"
    if not codex.is_dir():
        pytest.skip("no real ~/.codex on this machine to probe")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("COTF_SANDBOX_SCOPE_SESSIONS", raising=False)
    workspace = tmp_path / "thread-one"
    workspace.mkdir()
    probe = codex / f"cotf-write-probe-{os.getpid()}"
    try:
        done = _run_jailed(["/bin/sh", "-c", f"echo x > {probe}"], workspace)
        assert done.returncode != 0, (
            "the shared codex tree is writable with scope_sessions off; "
            "AGENTS.md and config.toml are agent-writable"
        )
        assert not probe.exists()
    finally:
        probe.unlink(missing_ok=True)


def _jail_params(monkeypatch, workspace: Path) -> dict:
    """The keyword params `_macos_wrap` hands the seatbelt argv builder."""
    captured: dict = {}

    def fake(argv, **kwargs):
        captured.update(kwargs)
        return list(argv)

    monkeypatch.setattr(sandbox.sandbox_macos, "jail_argv", fake)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    workspace.mkdir(parents=True, exist_ok=True)
    sandbox.wrap(["/bin/true"], workspace)
    return captured


def test_the_codex_write_grant_is_the_sessions_tree_when_unscoped(
    monkeypatch, tmp_path
):
    """The grant narrows to `sessions/`, which is all a rollout written before the
    boundary needs, and is exactly what the profile granted before the boundary
    existed. The read side still re-grants the whole tree, so resuming works."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_SCOPE_SESSIONS", "0")
    params = _jail_params(monkeypatch, tmp_path / "ws")
    assert params["codex_home"].name == "sessions"
    assert params["codex_home"] == params["codex_sessions"]


def test_the_codex_write_grant_is_the_per_thread_home_when_scoped(
    monkeypatch, tmp_path, scoped_sessions
):
    """Scoped, the home is a per-thread directory under the data dir and granting
    its subpath is the point: it is not inside the denied tree at all."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    params = _jail_params(monkeypatch, tmp_path / "ws")
    assert params["codex_home"] != params["codex_sessions"]
    assert "codex-homes" in str(params["codex_home"])


# --- ordering: a deny only holds if nothing later re-grants it ---


def test_the_cross_thread_session_denies_come_after_the_operator_allows():
    """`sandbox.extra_paths` is operator-supplied, capped at 6, and `_RUNTIME_*` is
    derived from the backend's own install location. Both are subpath allows, so an
    entry naming an ancestor of the session stores re-opens them.

    Measured with the pairs in their old position above those allows: one
    `extra_paths` entry of `$HOME` made another thread's codex rollout and another
    thread's claude session readable again, while the profile still loaded and the
    log still said jailed. `extra_paths` is also the remedy the agent is told to
    relay when a read is blocked, so it is a thing operators are invited to add.
    """
    profile = sandbox._DENY_MOST_PROFILE
    last_allow = max(
        _rule_index(profile, f'(allow file-read* (subpath (param "_{name}")))')
        for name in ("EXTRA_1", "EXTRA_2", "EXTRA_3", "RUNTIME_1", "RUNTIME_5")
    )
    assert last_allow > 0
    for deny in (
        '(deny file-read* (subpath (param "_CLAUDE_PROJECTS")))',
        '(deny file-read* (subpath (param "_CODEX_SESSIONS")))',
        '(deny file-read* (literal (string-append (param "_CLAUDE_CONFIG") '
        '"/history.jsonl")))',
        '(deny file-read* (literal (string-append (param "_CLAUDE_CONFIG") '
        '"/.credentials.json")))',
    ):
        index = _rule_index(profile, deny)
        assert index > last_allow, f"an operator or runtime allow can re-open {deny}"


def test_the_daemon_state_write_deny_comes_after_the_project_write_allow():
    """`_PROJECT_DIR` is granted writes and is built from a name a frontend supplies,
    part of which a Slack message sender chooses. `agent.workspace_path` reduces that
    name so it can no longer name an ancestor of the data dir; this ordering is what
    makes the deny hold even if it ever could again. The journal under state/ replays
    its entries as user messages, so a writable journal is a prompt the agent can
    schedule for itself past any approval the operator set."""
    profile = sandbox._BASE_PROFILE
    allow = _rule_index(profile, '(allow file-write* (subpath (param "_PROJECT_DIR")))')
    assert allow > 0
    for suffix in ('"/.claude-on-the-fly/state"', '(param "_DATA_DIR") "/state"'):
        index = _rule_index(profile, "(deny file-write*", suffix)
        assert index > allow, f"the _PROJECT_DIR write allow re-opens state/ ({suffix})"


# --- a dotenv inside an operator grant ---


def test_the_profile_dotenv_regexes_have_no_end_anchor():
    """Pinning an unstated behaviour the denies depend on.

    `(.*/)?\\.env` with no `$` matches `.env` and everything starting with it:
    `.env.local`, `.env.bak`, `.env.sync-conflict-...`. That is the shape a backup
    or a syncer actually leaves, and the Linux half globs `.env*` to match. Adding
    an end anchor here would look like tidying and would silently narrow every
    dotenv deny in both profiles, so it is asserted rather than assumed.
    """
    for profile in (sandbox._DENY_MOST_PROFILE, sandbox._BASE_PROFILE):
        text = profile.read_text()
        for line in text.splitlines():
            if "\\\\.env" in line and "deny file-read*" in line:
                assert '\\\\.env")' in line or '\\\\.env"' in line, line
                assert "\\\\.env$" not in line, f"end anchor narrows the deny: {line}"


def test_deny_most_denies_a_dotenv_inside_an_operator_grant(monkeypatch, tmp_path):
    """An `sandbox.extra_paths` entry is a subpath allow, so without this the token
    file beside the files the operator wanted granted comes back readable."""
    _seatbelt_or_skip()
    granted = tmp_path / "config-repo"
    (granted / "skills" / "tool").mkdir(parents=True)
    secret = granted / "skills" / "tool" / ".env"
    secret.write_text("TOKEN=xoxp-not-a-real-token")
    variant = granted / "skills" / "tool" / ".env.local"
    variant.write_text("TOKEN=xoxp-not-a-real-token")
    ordinary = granted / "skills" / "tool" / "run.sh"
    ordinary.write_text("echo hello")

    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", str(granted))
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def read(path):
        argv = sandbox.wrap(["/bin/cat", str(path)], workspace)
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    assert read(secret).returncode != 0, "the dotenv was readable inside the grant"
    assert read(variant).returncode != 0, ".env.local was readable inside the grant"
    # The control: the grant itself still works, so the test above is the deny
    # firing rather than the whole tree being unreachable.
    assert read(ordinary).returncode == 0, "the operator grant itself did not apply"


def test_dotenv_sweep_finds_variants_and_prunes_heavy_directories(tmp_path):
    (tmp_path / "sub").mkdir()
    for name in (".env", ".env.local", ".env.sync-conflict-x"):
        (tmp_path / "sub" / name).write_text("x")
    (tmp_path / "sub" / "ordinary.txt").write_text("x")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / ".env").write_text("immediate file, still named")
    (tmp_path / ".git" / "objects").mkdir()
    (tmp_path / ".git" / "objects" / ".env").write_text("never descended into")

    found = sandbox._dotenvs_under([tmp_path])
    assert {path.name for path in found} == {
        ".env",
        ".env.local",
        ".env.sync-conflict-x",
    }
    # The pruned directory's immediate dotenv is masked; nothing deeper
    # inside it is descended into.
    assert Path(os.path.realpath(tmp_path / ".git" / ".env")) in found
    assert all("objects" not in path.parts for path in found)


def test_dotenv_sweep_refuses_a_grant_it_cannot_cover(tmp_path, caplog):
    """A partial mask list fails open, which is the one direction a deny must never
    fail. `extra_paths` may drop an entry and carry on because that only ever grants
    less; this cannot."""
    (tmp_path / "many").mkdir()
    for index in range(sandbox._MAX_SWEPT_DOTENVS + 2):
        (tmp_path / "many" / f".env.{index}").write_text("x")
    with caplog.at_level(logging.ERROR), pytest.raises(sandbox._SweepTooBroad):
        sandbox._dotenvs_under([tmp_path])
    assert "refusing to mask a partial list" in caplog.text


def test_deny_most_denies_a_dotenv_behind_a_codex_link(monkeypatch, tmp_path):
    """The codex link grant is a subpath allow over a tree cotf did not choose, so
    it needs the same dotenv deny an operator grant gets.

    Measured on a real home before this: granting `~/.agents/skills` for
    `~/.codex/skills` made `~/.agents/skills/<skill>/.env` -- a live API token --
    readable to a jailed turn.
    """
    _seatbelt_or_skip()
    home = tmp_path / "home"
    codex = home / ".codex"
    codex.mkdir(parents=True)
    shared = home / ".agents" / "skills"
    (shared / "tool").mkdir(parents=True)
    secret = shared / "tool" / ".env"
    secret.write_text("TOKEN=placeholder")
    variant = shared / "tool" / ".env.local"
    variant.write_text("TOKEN=placeholder")
    ordinary = shared / "tool" / "SKILL.md"
    ordinary.write_text("# skill")
    (codex / "skills").symlink_to(shared)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
    workspace = home / "ws"
    workspace.mkdir()

    def read(path):
        argv = sandbox.wrap(["/bin/cat", str(path)], workspace)
        return subprocess.run(argv, capture_output=True, text=True, timeout=30)

    assert read(secret).returncode != 0, "the dotenv was readable behind the link"
    assert read(variant).returncode != 0, ".env.local was readable behind the link"
    # The control: without it, a denied read proves nothing about the deny.
    assert read(ordinary).returncode == 0, "the codex link grant itself did not apply"


def test_linux_masked_covers_dotenvs_behind_a_codex_link(monkeypatch, tmp_path):
    """The Linux half of the case above. `_linux_grants` mounts every link target
    read-only, so a dotenv inside one needs a mask the same way an operator grant
    does. A mount namespace has no patterns, so the file is named."""
    home = tmp_path / "home"
    codex = home / ".codex"
    codex.mkdir(parents=True)
    shared = home / ".agents" / "skills"
    shared.mkdir(parents=True)
    secret = shared / ".env"
    secret.write_text("TOKEN=placeholder")
    (codex / "skills").symlink_to(shared)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("CODEX_HOME", str(codex))
    assert secret in sandbox._linux_masked(tmp_path / "data")


def test_one_rule_covers_every_read_grant_in_the_profile():
    """Each grant used to carry its own dotenv deny, which meant a tree nobody
    thought to name kept its tokens readable -- measured on `~/.claude` and
    `~/.codex`, both of which get a blanket subpath grant. Pinning that the
    per-grant rules did not come back, because adding one would read as
    thoroughness while leaving the gap it replaced."""
    text = sandbox._DENY_MOST_PROFILE.read_text()
    denies = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith("(deny file-read*") and "\\.env" in line
    ]
    assert len(denies) == 1, f"the dotenv deny is meant to be one rule: {denies}"
    assert "param" not in denies[0], f"a scoped rule covers one tree only: {denies[0]}"


def test_linux_masked_covers_dotenvs_under_an_operator_grant(monkeypatch, tmp_path):
    granted = tmp_path / "config-repo"
    granted.mkdir()
    secret = granted / ".env"
    secret.write_text("TOKEN=xoxp-not-a-real-token")
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", str(granted))
    assert secret in sandbox._linux_masked(tmp_path / "data")


def test_linux_masked_skips_a_single_file_grant(monkeypatch, tmp_path):
    """`extra_paths` may name one file, a tool binary say, rather than a tree.
    There is nothing under it to sweep, and walking it must not stop the sweep of
    the directory grant listed after it."""
    tool = tmp_path / "bin" / "tool"
    tool.parent.mkdir()
    tool.write_text("#!/bin/sh\n")
    granted = tmp_path / "config-repo"
    granted.mkdir()
    secret = granted / ".env"
    secret.write_text("TOKEN=not-a-real-token")
    monkeypatch.setenv("COTF_SANDBOX_EXTRA_PATHS", f"{tool}:{granted}")

    masked = sandbox._linux_masked(tmp_path / "data")

    assert secret in masked
    assert tool not in masked


# --- the pane socket is the one unix socket a jailed turn may reach ---


def test_the_only_unix_socket_allow_is_cotfs_own_pane_socket():
    """`(deny network-outbound)` covers unix sockets as well as IP, so a pty turn
    could not reach cotf's tmux server and silently fell back to `script`. The
    remedy has to stay a single literal: `(remote unix)` would re-open the docker
    socket and the ssh-agent, both of which are a jail escape."""
    lines = [
        line.strip()
        for line in sandbox._JAIL_PROFILE.read_text().splitlines()
        if not line.strip().startswith(";;")
    ]
    socket_allows = [
        line
        for line in lines
        if line.startswith("(allow network-outbound") and "remote ip" not in line
    ]
    assert socket_allows == [
        '(allow network-outbound (literal (param "_PANE_SOCKET")))'
    ]


def test_the_pane_socket_allow_comes_after_the_outbound_deny():
    """SBPL is last-match-wins, so an allow written above the blanket deny buys
    nothing. Stated as a test because the deny reads like a header and invites a
    later rule being tucked in above it."""
    profile = sandbox._JAIL_PROFILE
    deny = _rule_index(profile, "(deny network-outbound)")
    allow = _rule_index(
        profile, '(allow network-outbound (literal (param "_PANE_SOCKET")))'
    )
    assert deny > 0 and allow > deny


def test_the_pane_socket_param_never_names_the_shared_tmux_socket(monkeypatch):
    """The shared tmux socket is a control plane for every session; the jail
    must never be granted it (P0-4)."""
    from claude_on_the_fly import tmux

    assert sandbox._pane_socket() != Path(os.path.realpath(tmux.socket_path()))


# --- codex's prompt history is denied the way claude's is ---


@pytest.mark.parametrize("profile", [sandbox._BASE_PROFILE, sandbox._DENY_MOST_PROFILE])
def test_the_codex_history_deny_comes_after_the_codex_read_grant(profile):
    """history.jsonl is every prompt the operator typed into codex on this host, the
    same data claude's own history.jsonl holds. The read grant on the codex home is a
    subpath, so ordering is what makes the file-level deny hold."""
    if profile is sandbox._DENY_MOST_PROFILE:
        allow = _rule_index(
            profile, '(allow file-read* (subpath (param "_CODEX_HOME")))'
        )
        assert allow > 0
    deny = _rule_index(
        profile,
        '(deny file-read* (literal (string-append (param "_CODEX_OPERATOR_HOME") '
        '"/history.jsonl")))',
    )
    assert deny > 0
    if profile is sandbox._DENY_MOST_PROFILE:
        assert deny > allow


def test_the_codex_operator_home_follows_a_relocated_codex_home(monkeypatch, tmp_path):
    """The profiles used to name `$HOME/.codex` literally in 25 places, so a
    deployment that moved CODEX_HOME matched none of them: the denies protected a
    directory codex no longer used, and the reads it did need were refused."""
    relocated = tmp_path / "elsewhere" / "codex"
    relocated.mkdir(parents=True)
    monkeypatch.setenv("CODEX_HOME", str(relocated))
    assert sandbox._codex_operator_home() == Path(os.path.realpath(relocated))


def test_the_operators_codex_prompt_history_is_unreadable_in_the_jail(
    monkeypatch, tmp_path, original_home
):
    """The codex half of the claude history probe. Live read against the real file,
    so the deny is the reason it fails and not an absent path."""
    _seatbelt_or_skip()
    history = original_home / ".codex" / "history.jsonl"
    if not history.is_file():
        pytest.skip("no real codex history.jsonl on this machine to probe")
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("HOME", str(original_home))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    done = _run_jailed(["/bin/cat", str(history)], tmp_path)
    assert done.returncode != 0, "the operator's codex prompt history was readable"
    assert "not permitted" in done.stderr.lower(), done.stderr


@pytest.fixture
def codex_home_outside_tmpdir(original_home, monkeypatch):
    """The codex twin of `config_dir_outside_tmpdir`, and for the same reason: a
    directory under TMPDIR is granted wholesale, so a probe there proves nothing."""
    monkeypatch.setenv("HOME", str(original_home))
    home = original_home / f"cotf-test-codex-home-{os.getpid()}"
    home.mkdir(parents=True)
    yield home
    shutil.rmtree(home, ignore_errors=True)


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
async def test_a_relocated_codex_home_is_readable_under_the_jail(
    monkeypatch, tmp_path, fs_base, codex_home_outside_tmpdir
):
    """The profiles named `$HOME/.codex` literally, so a deployment that moved
    CODEX_HOME matched none of those rules. Under deny-most that left codex unable
    to read its own config. Measured failing before `_CODEX_OPERATOR_HOME`:
    "Operation not permitted" on <codex-home>/config.toml."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CODEX_HOME", str(codex_home_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    config = codex_home_outside_tmpdir / "config.toml"
    config.write_text("probe = true\n")
    done = _run_jailed(["/bin/cat", str(config)], tmp_path)
    assert done.returncode == 0, done.stderr
    assert "probe" in done.stdout


@pytest.mark.parametrize("fs_base", ["", "deny-most"])
async def test_the_relocated_codex_grant_keeps_the_history_deny_below_it(
    monkeypatch, tmp_path, fs_base, codex_home_outside_tmpdir
):
    """What makes that grant a capability rather than a hole: the prompt history
    moves with CODEX_HOME too, and its deny is written after the read grant."""
    _seatbelt_or_skip()
    monkeypatch.setenv("CODEX_HOME", str(codex_home_outside_tmpdir))
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setenv("COTF_SANDBOX_FS", fs_base)
    history = codex_home_outside_tmpdir / "history.jsonl"
    history.write_text("every prompt ever typed into codex\n")
    done = _run_jailed(["/bin/cat", str(history)], tmp_path)
    assert done.returncode != 0, f"codex prompt history was readable: {done.stdout!r}"


# --- the claude-pty startup gate on Linux ---


def test_linux_hands_the_pty_startup_lock_to_the_daemon(linux):
    """claude-pty's lock is a mkdir in the config directory, which the Linux jail
    mounts read-only. Measured in a container: "mkdir: cannot create directory
    '/root/.claude/.pty-lock': Read-only file system", then a spin to the wait
    timeout. So the daemon takes the script's documented escape hatch."""
    assert sandbox.claude_pty_startup_is_delegated() is True
    env = sandbox.agent_env()
    assert env is not None
    assert env["CLAUDE_PTY_NO_LOCK"] == "1"


def test_macos_leaves_the_pty_startup_lock_where_it_is(monkeypatch):
    """The seatbelt profiles grant the lock directory, so the script keeps its own
    machine-wide lock there. Delegating on macOS too would narrow the guarantee to
    this daemon's turns for nothing."""
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    assert sandbox.claude_pty_startup_is_delegated() is False
    env = sandbox.agent_env()
    assert env is not None
    assert "CLAUDE_PTY_NO_LOCK" not in env


def test_the_gate_is_not_delegated_when_there_is_no_jail(monkeypatch):
    """Unjailed, the config directory is the operator's own and the mkdir works."""
    monkeypatch.setenv("COTF_SANDBOX", "off")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    assert sandbox.claude_pty_startup_is_delegated() is False


async def test_the_daemon_side_gate_serializes_the_boot_window(monkeypatch):
    """What replaces the lock has to actually exclude. Released on a timer rather
    than by the caller, because a turn outlives the race by minutes."""
    from claude_on_the_fly.backends import claude as claude_backend

    monkeypatch.setattr(claude_backend, "_PTY_STARTUP_WINDOW_SECONDS", 0.05)
    monkeypatch.setattr(claude_backend, "_PTY_STARTUP_GATE", asyncio.Lock())
    await claude_backend._hold_pty_startup_gate()
    assert claude_backend._PTY_STARTUP_GATE.locked()
    second = asyncio.ensure_future(claude_backend._hold_pty_startup_gate())
    await asyncio.sleep(0)
    assert not second.done(), "the second boot was not held back"
    await asyncio.wait_for(second, timeout=2)
    assert claude_backend._PTY_STARTUP_GATE.locked()
    await asyncio.sleep(0.1)
    assert not claude_backend._PTY_STARTUP_GATE.locked(), "the gate never reopened"


# --- the credential hand-off is a macOS concept ---


def test_the_keychain_is_never_consulted_off_macos(linux, monkeypatch):
    """`read_keychain` shells out to `security`, which only macOS has. Without the
    platform guard the missing binary raises FileNotFoundError out of agent_env and
    takes down every jailed turn on Linux. Found by running the Linux jail in a
    container, not by reading the code."""
    from claude_on_the_fly import broker

    def explode(_service):
        raise FileNotFoundError(2, "No such file or directory", "security")

    monkeypatch.setattr(broker, "read_keychain", explode)
    assert sandbox._claude_oauth_token() is None
    env = sandbox.agent_env()
    assert env is not None
    assert "ANTHROPIC_AUTH_TOKEN" not in env


def test_a_keychain_that_cannot_be_read_is_not_fatal(monkeypatch):
    """Same shape on macOS: an OSError from the `security` call is a missing
    credential, not a reason to fail the daemon."""
    from claude_on_the_fly import broker

    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    monkeypatch.setattr(
        broker, "read_keychain", lambda _s: (_ for _ in ()).throw(OSError("nope"))
    )
    assert sandbox._claude_oauth_token() is None


# --- the claude credential file on Linux ---


@pytest.fixture
def claude_credentials(monkeypatch, tmp_path):
    """Writes the credential file into a config dir of the test's own."""
    config = tmp_path / "claude-config"
    config.mkdir()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))

    def write(content: str) -> Path:
        path = config / ".credentials.json"
        path.write_text(content)
        return path

    return write


def test_a_jailed_linux_turn_gets_the_access_token_not_the_file(
    linux, claude_credentials
):
    """The file holds the refresh token too, and the jail used to leave it
    readable. The daemon reads it outside and hands over the access token only,
    the way macOS does from the keychain."""
    claude_credentials(
        json.dumps(
            {"claudeAiOauth": {"accessToken": "access-x", "refreshToken": "refresh-x"}}
        )
    )
    env = sandbox.agent_env()
    assert env is not None
    assert env["ANTHROPIC_AUTH_TOKEN"] == "access-x"
    assert "refresh-x" not in json.dumps(env)


def test_the_credential_file_is_masked_in_the_linux_jail(
    linux, claude_credentials, tmp_path
):
    credentials = claude_credentials("{}")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    assert credentials in sandbox._linux_grants(workspace)["masked"]


def test_an_unjailed_linux_turn_keeps_its_own_credential(
    monkeypatch, claude_credentials
):
    """Under env the CLI still reads and refreshes its own file. An env token
    would shadow a credential that refreshes with one that expires."""
    monkeypatch.setenv("COTF_SANDBOX", "env")
    monkeypatch.setattr(sandbox, "_platform", lambda: "linux")
    claude_credentials(json.dumps({"claudeAiOauth": {"accessToken": "access-x"}}))
    assert sandbox._claude_oauth_token() is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        "{}",
        '{"claudeAiOauth": {}}',
        '{"claudeAiOauth": {"accessToken": ""}}',
    ],
)
def test_a_malformed_credential_file_is_not_fatal(linux, claude_credentials, content):
    claude_credentials(content)
    assert sandbox._claude_oauth_token() is None


def test_no_other_platform_has_a_claude_credential_to_hand_over(monkeypatch):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    monkeypatch.setattr(sandbox, "_platform", lambda: "win32")
    assert sandbox._claude_oauth_token() is None


def test_no_credential_file_means_no_token(linux, claude_credentials):
    assert sandbox._claude_oauth_token() is None


def test_an_expired_linux_credential_is_passed_with_a_warning(
    linux, claude_credentials, caplog
):
    claude_credentials(
        json.dumps({"claudeAiOauth": {"accessToken": "access-x", "expiresAt": 1000}})
    )
    assert sandbox._claude_oauth_token() == "access-x"
    assert "expired" in caplog.text


# --- runtime read paths are granted as written and as resolved ---


def test_a_symlinked_interpreter_prefix_is_granted_by_its_resolved_name(
    monkeypatch, tmp_path
):
    """seatbelt matches the path the kernel arrives at, so a grant naming a symlink
    covers nothing. uv is the measured case: sys.base_prefix is
    `.../cpython-3.12-macos-aarch64-none`, a symlink to the same name with the
    patch version, and the interpreter died on SIGABRT unable to load its own
    libpython."""
    import sys as sys_module

    real = tmp_path / "cpython-3.12.9"
    (real / "lib").mkdir(parents=True)
    link = tmp_path / "cpython-3.12"
    link.symlink_to(real)
    monkeypatch.setattr(sys_module, "base_prefix", str(link))
    paths = {str(path) for path in sandbox._runtime_read_paths(["/bin/echo"])}
    assert str(link) in paths, "the name as written is still needed for execvp"
    assert str(real) in paths, "the resolved name is what the kernel matches"


def _live_rules(profile, needle):
    return [
        line.strip()
        for line in profile.read_text().splitlines()
        if not line.strip().startswith(";;") and needle in line
    ]


def test_every_runtime_slot_gets_both_of_its_rules():
    """Each slot needs two: the subpath read, and metadata on the directories
    above it. A slot with only the read is the node failure -- the binary's own
    directory granted and `lstat '/Users/hoss/.local'` refused on the way to it."""
    profile = sandbox._DENY_MOST_PROFILE
    for index in range(1, sandbox_macos._RUNTIME_SLOTS + 1):
        param = f'(param "_RUNTIME_{index}")'
        assert f"(allow file-read* (subpath {param}))" in _live_rules(profile, param)
        assert f"(allow file-read-metadata (path-ancestors {param}))" in _live_rules(
            profile, param
        )
    reads = _live_rules(profile, '(allow file-read* (subpath (param "_RUNTIME_')
    assert len(reads) == sandbox_macos._RUNTIME_SLOTS, "a slot with no rule is dead"


def test_operator_grants_get_ancestor_metadata_too():
    """`extra_paths` is the remedy an agent is told to ask for when a read is
    blocked, so it has to actually work. A grant on a deep directory under the
    opaque home is unreachable without metadata on the path down to it."""
    profile = sandbox._DENY_MOST_PROFILE
    for index in range(1, 4):
        param = f'(param "_EXTRA_{index}")'
        assert f"(allow file-read-metadata (path-ancestors {param}))" in _live_rules(
            profile, param
        )


def test_linux_drops_the_symlinked_form_of_a_runtime_path(linux, tmp_path, monkeypatch):
    """bwrap mounts rather than matches, and refuses a symlink destination
    outright: "Can't mount on symlink destination /bin", which aborts the whole
    jail rather than dropping one grant. Merged-usr makes /bin a symlink on most
    Linux hosts, so this is the normal layout and not an exotic one."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    real = tmp_path / "real-bin"
    real.mkdir()
    link = tmp_path / "link-bin"
    link.symlink_to(real)
    monkeypatch.setattr(shutil, "which", lambda name: str(link / name))
    argv = sandbox._linux_wrap(["agent"], workspace)
    mounted = {
        argv[index + 1]
        for index, item in enumerate(argv)
        if item in ("--ro-bind", "--ro-bind-try")
    }
    assert str(link) not in mounted, "bwrap cannot mount on a symlink destination"
    assert str(real) in mounted, "the resolved twin has to be granted instead"


async def test_a_jailed_probe_runs_in_the_workspace_it_was_granted(tmp_path):
    """`_run_jailed` used to inherit whatever directory the daemon was started
    from, which `deny-most` grants no more than any other home path. Measured: the
    egress probe died on `getcwd()` before importing `socket`, because python
    resolves the empty sys.path entry against the cwd, and the error named neither
    a path nor a rule -- `PermissionError: [Errno 1] Operation not permitted` out
    of importlib. Every turn then refused to start."""
    _seatbelt_or_skip()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    # sandbox._run_jailed, not the synchronous helper in this file: the cwd is
    # the product's, and only the real one carries it.
    code, out = await sandbox._run_jailed(["/bin/pwd"], workspace)
    assert code == 0, out
    assert out.strip() == os.path.realpath(workspace)


def test_runtime_paths_past_the_slot_count_are_reported(caplog, tmp_path):
    """A dropped grant surfaces as a dead interpreter rather than as a denial, so
    silence here is the expensive kind. Warn, naming what was dropped."""
    overflow = [
        str(tmp_path / f"r{index}") for index in range(sandbox_macos._RUNTIME_SLOTS + 1)
    ]
    with caplog.at_level(logging.WARNING):
        argv = sandbox_macos.jail_argv(
            ["/bin/echo"],
            home=tmp_path,
            data_dir=tmp_path / "d",
            project=tmp_path / "p",
            tmpdir=tmp_path / "t",
            claude_config=tmp_path / "c",
            claude_projects=tmp_path / "c/projects",
            claude_project=tmp_path / "c/projects/x",
            codex_sessions=tmp_path / "codex/sessions",
            codex_home=tmp_path / "codex",
            codex_operator_home=tmp_path / "codex",
            pane_socket=tmp_path / "panes/tmux-501/default",
            base=sandbox_macos._DENY_MOST_PROFILE,
            loopback=("a", "b", "c", "d", "e"),
            extra_paths=[],
            runtime_paths=overflow,
        )
    assert "runtime paths but only" in caplog.text
    assert overflow[-1] in caplog.text
    granted = {arg for arg in argv if arg.startswith("_RUNTIME_")}
    assert len(granted) == sandbox_macos._RUNTIME_SLOTS


# --- what a runtime grant reaches beyond the binary's own directory ---


class TestTheLibraryDirBesideABinInstall:
    """A CLI in `bin/` keeps its code in a sibling, not beside itself."""

    def test_a_bin_install_contributes_its_sibling_lib(self, tmp_path):
        """Measured before this: codex started and then died with "Cannot read
        package config .../@openai/codex/package.json: operation not permitted",
        because node keeps the package under `<prefix>/lib/node_modules`."""
        prefix = tmp_path / "node" / "20.18.1"
        (prefix / "bin").mkdir(parents=True)
        (prefix / "lib").mkdir()
        assert sandbox._install_library_dir(prefix / "bin" / "codex") == prefix / "lib"

    def test_a_layout_with_no_sibling_lib_costs_no_slot(self, tmp_path):
        prefix = tmp_path / "prefix"
        (prefix / "bin").mkdir(parents=True)
        assert sandbox._install_library_dir(prefix / "bin" / "agent") is None

    def test_a_binary_outside_a_bin_directory_is_left_alone(self, tmp_path):
        (tmp_path / "lib").mkdir()
        assert sandbox._install_library_dir(tmp_path / "sbin" / "agent") is None

    def test_it_never_hands_back_the_home_directory(self, original_home, monkeypatch):
        """`~/bin/agent` would make the prefix `$HOME` itself. Asking for `lib/`
        rather than the prefix is what makes that structurally impossible, so this
        pins the property rather than a guard that could be deleted."""
        monkeypatch.setenv("HOME", str(original_home))
        answer = sandbox._install_library_dir(original_home / "bin" / "agent")
        assert answer != original_home
        assert answer is None or not original_home.is_relative_to(answer)


def test_every_codex_link_slot_gets_both_of_its_rules():
    """Same pair as a runtime slot, for the same reason: the subpath read grants
    the tree, and the metadata rule grants the walk down to it under an opaque
    $HOME. A slot with only the read is reachable by name and not by path."""
    profile = sandbox._DENY_MOST_PROFILE
    for index in range(1, sandbox_macos._CODEX_LINK_SLOTS + 1):
        param = f'(param "_CODEX_LINK_{index}")'
        assert f"(allow file-read* (subpath {param}))" in _live_rules(profile, param)
        assert f"(allow file-read-metadata (path-ancestors {param}))" in _live_rules(
            profile, param
        )
    reads = _live_rules(profile, '(allow file-read* (subpath (param "_CODEX_LINK_')
    assert len(reads) == sandbox_macos._CODEX_LINK_SLOTS, "a slot with no rule is dead"


def test_the_codex_link_grants_come_before_the_cross_thread_denies():
    """SBPL is last-match-wins. A grant placed after the session-store denies
    would reopen every other thread's transcripts whenever a link named an
    ancestor of them, which is the one thing these grants must not be able to do."""
    lines = [
        line.strip()
        for line in sandbox._DENY_MOST_PROFILE.read_text().splitlines()
        if not line.strip().startswith(";;")
    ]
    grant = next(i for i, line in enumerate(lines) if "_CODEX_LINK_1" in line)
    deny = next(
        i
        for i, line in enumerate(lines)
        if line.startswith("(deny file-read*") and "_CODEX_SESSIONS" in line
    )
    assert grant < deny


class TestWhereTheCodexHomeLinksOut:
    """The codex home's read grant covers the links, never what is behind them.

    Seatbelt matches the path the kernel resolves, so an entry symlinked
    elsewhere under the opaque $HOME reads as missing while the profile still
    looks like it granted it. Measured with `~/.codex/agents -> ~/.agents/agents`:
    codex exited 1 with "Operation not permitted (os error 1)" and named no path,
    and the kernel logged `deny(1) file-read-data .../.agents/agents`.
    """

    @pytest.fixture
    def codex_home(self, tmp_path, monkeypatch):
        home = tmp_path / "home"
        (home / ".codex").mkdir(parents=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("CODEX_HOME", str(home / ".codex"))
        return home / ".codex"

    def test_a_link_out_of_the_codex_home_is_granted(self, codex_home, tmp_path):
        shared = tmp_path / "home" / ".agents" / "agents"
        shared.mkdir(parents=True)
        (codex_home / "agents").symlink_to(shared)
        assert sandbox._codex_link_read_paths() == [shared]

    def test_a_link_out_of_the_claude_config_dir_is_granted_too(
        self, codex_home, tmp_path, monkeypatch
    ):
        """The same trap one directory over. Linux mounts these targets read-only
        already, so `~/.claude/skills -> ~/<repo>/skills` left a macOS turn
        with no skills while the same layout worked on Linux."""
        config = tmp_path / "home" / ".claude"
        (config / "skills").mkdir(parents=True)
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
        shared = tmp_path / "home" / "soul" / "skills" / "review"
        shared.mkdir(parents=True)
        (config / "skills" / "review").symlink_to(shared)
        assert sandbox._codex_link_read_paths() == [shared]

    def test_an_entry_inside_the_codex_home_costs_no_slot(self, codex_home):
        """The grant on that home already covers it, and a slot is scarce."""
        (codex_home / "agents").mkdir()
        assert sandbox._codex_link_read_paths() == []

    def test_a_link_outside_the_home_costs_no_slot(self, codex_home, tmp_path):
        """deny-most allows reads globally and carves out $HOME alone, so a
        target anywhere else is readable without spending anything on it."""
        outside = tmp_path / "opt" / "agents"
        outside.mkdir(parents=True)
        (codex_home / "agents").symlink_to(outside)
        assert sandbox._codex_link_read_paths() == []

    def test_children_collapse_into_the_root_that_covers_them(
        self, codex_home, tmp_path
    ):
        """`skills/` is merged entry by entry, so every child resolves separately
        and a real home produced 54 targets. A subpath grant on the parent covers
        all of them, and eight slots do not survive being spent one per child."""
        shared = tmp_path / "home" / ".agents" / "skills"
        (shared / "one").mkdir(parents=True)
        (shared / "two").mkdir()
        (codex_home / "skills").symlink_to(shared)
        assert sandbox._codex_link_read_paths() == [shared]

    def test_a_link_at_the_home_itself_is_refused_and_logged(
        self, codex_home, tmp_path, caplog
    ):
        """An operator who points an entry at `$HOME` would otherwise hand back
        every read deny-most exists to make, through a rule that looks routine."""
        (codex_home / "agents").symlink_to(tmp_path / "home")
        with caplog.at_level(logging.ERROR):
            assert sandbox._codex_link_read_paths() == []
        assert "cannot be granted" in caplog.text

    def test_a_link_into_a_credential_store_is_refused(
        self, codex_home, tmp_path, caplog
    ):
        ssh = tmp_path / "home" / ".ssh"
        ssh.mkdir(parents=True)
        (codex_home / "agents").symlink_to(ssh)
        with caplog.at_level(logging.ERROR):
            assert sandbox._codex_link_read_paths() == []
        assert ".ssh" in caplog.text


class TestTheCodexLinkSlots:
    def test_the_slots_carry_the_links_under_deny_most(self, tmp_path):
        argv = sandbox_macos.jail_argv(
            ["/bin/echo"],
            home=str(tmp_path),
            data_dir=str(tmp_path / "data"),
            project=str(tmp_path / "ws"),
            tmpdir=str(tmp_path / "tmp"),
            claude_config=str(tmp_path / ".claude"),
            claude_projects=str(tmp_path / "projects"),
            claude_project=str(tmp_path / "projects" / "one"),
            codex_sessions=str(tmp_path / "sessions"),
            codex_home=str(tmp_path / "codex"),
            codex_operator_home=str(tmp_path / ".codex"),
            pane_socket=str(tmp_path / "pane"),
            base=sandbox_macos._DENY_MOST_PROFILE,
            loopback=("localhost:1",) * 5,
            extra_paths=[],
            codex_link_paths=[str(tmp_path / "shared")],
        )
        assert f"_CODEX_LINK_1={tmp_path / 'shared'}" in argv
        # The rest pad to the project dir, which is already granted.
        assert f"_CODEX_LINK_8={tmp_path / 'ws'}" in argv

    def test_the_other_base_is_passed_none_of_them(self, tmp_path):
        """fs-allow-reads.sb never names the parameter, and sandbox-exec refuses a
        profile handed a -D it does not use."""
        argv = sandbox_macos.jail_argv(
            ["/bin/echo"],
            home=str(tmp_path),
            data_dir=str(tmp_path / "data"),
            project=str(tmp_path / "ws"),
            tmpdir=str(tmp_path / "tmp"),
            claude_config=str(tmp_path / ".claude"),
            claude_projects=str(tmp_path / "projects"),
            claude_project=str(tmp_path / "projects" / "one"),
            codex_sessions=str(tmp_path / "sessions"),
            codex_home=str(tmp_path / "codex"),
            codex_operator_home=str(tmp_path / ".codex"),
            pane_socket=str(tmp_path / "pane"),
            base=sandbox_macos._BASE_PROFILE,
            loopback=("localhost:1",) * 5,
            extra_paths=[],
            codex_link_paths=[str(tmp_path / "shared")],
        )
        assert not [item for item in argv if item.startswith("_CODEX_LINK_")]

    def test_an_overflow_warns_and_names_what_it_dropped(
        self, tmp_path, caplog, monkeypatch
    ):
        """Dropping one silently hides an instruction file the operator believes
        is in force, and codex reports it as missing rather than as denied."""
        monkeypatch.setattr(sandbox_macos, "_CODEX_LINK_SLOTS", 2)
        with caplog.at_level(logging.WARNING):
            argv = sandbox_macos.jail_argv(
                ["/bin/echo"],
                home=str(tmp_path),
                data_dir=str(tmp_path / "data"),
                project=str(tmp_path / "ws"),
                tmpdir=str(tmp_path / "tmp"),
                claude_config=str(tmp_path / ".claude"),
                claude_projects=str(tmp_path / "projects"),
                claude_project=str(tmp_path / "projects" / "one"),
                codex_sessions=str(tmp_path / "sessions"),
                codex_home=str(tmp_path / "codex"),
                codex_operator_home=str(tmp_path / ".codex"),
                pane_socket=str(tmp_path / "pane"),
                base=sandbox_macos._DENY_MOST_PROFILE,
                loopback=("localhost:1",) * 5,
                extra_paths=[],
                codex_link_paths=["/a", "/b", "/dropped"],
            )
        assert "/dropped" in caplog.text
        assert "/dropped" not in argv


class TestCollapsingToTheShortestRoots:
    def test_a_child_of_a_kept_root_is_dropped(self, tmp_path):
        parent = tmp_path / "skills"
        assert sandbox._shortest_roots([parent / "one", parent, parent / "two"]) == [
            parent
        ]

    def test_unrelated_roots_all_survive(self, tmp_path):
        roots = [tmp_path / "a", tmp_path / "b"]
        assert sorted(sandbox._shortest_roots(roots)) == sorted(roots)

    def test_the_same_path_twice_costs_one_slot(self, tmp_path):
        assert sandbox._shortest_roots([tmp_path / "a", tmp_path / "a"]) == [
            tmp_path / "a"
        ]


class TestTheBinariesAWrapperExecs:
    def test_claude_pty_contributes_claude_and_tmux(self, monkeypatch, tmp_path):
        """`argv[0]` is the wrapper, a shell script. Under deny-most neither the
        claude it runs nor the tmux it hosts the turn in was granted, and the
        script died rc 127 -- which reads as "command not found", not as a jail."""
        seen: list[str] = []

        def fake_which(name):
            seen.append(name)
            return str(tmp_path / "bin" / name)

        (tmp_path / "bin").mkdir()
        monkeypatch.setattr(shutil, "which", fake_which)
        sandbox._runtime_read_paths(["/somewhere/bin/claude-pty"])
        assert "claude" in seen and "tmux" in seen

    def test_a_plain_binary_brings_nothing_extra(self, monkeypatch, tmp_path):
        seen: list[str] = []

        def fake_which(name):
            seen.append(name)
            return str(tmp_path / name)

        monkeypatch.setattr(shutil, "which", fake_which)
        sandbox._runtime_read_paths(["codex"])
        assert seen == ["codex"]


# --------------------------------------------------------------------------
# sandbox.write_paths
# --------------------------------------------------------------------------


def test_write_paths_grants_a_plain_directory(monkeypatch):
    """The setting's actual job: one tree the agent may change."""
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", "/opt/notes:/usr/local/share")
    assert sandbox._extra_write_paths() == [
        os.path.realpath("/opt/notes"),
        os.path.realpath("/usr/local/share"),
    ]


def test_write_paths_are_absent_by_default(monkeypatch):
    """An operator who never sets it keeps exactly the previous write set, so
    this cannot widen an existing deployment on upgrade."""
    monkeypatch.delenv("COTF_SANDBOX_WRITE_PATHS", raising=False)
    assert sandbox._extra_write_paths() == []


@pytest.mark.parametrize("entry", ["~", "~/.ssh", "~/.aws", "~/.netrc"])
def test_write_paths_refuse_everything_a_read_grant_refuses(monkeypatch, caplog, entry):
    """A write grant is strictly more dangerous than a read grant, so every
    refusal on the read side has to hold here. Asserted through the same helper
    rather than restated, so the two cannot drift apart."""
    resolved = os.path.expanduser(entry)
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", f"{resolved}:/opt/notes")
    with caplog.at_level("ERROR"):
        granted = sandbox._extra_write_paths()
    assert granted == [os.path.realpath("/opt/notes")]
    assert resolved in caplog.text


@pytest.mark.parametrize("entry", sandbox._WRITE_ESCAPE_PATHS)
def test_write_paths_refuse_every_escape_path(entry):
    """These are the paths that turn a contained write into host execution: a
    shell rc the operator's next login sources, a unit init starts, a name on
    PATH, a hook an agent runs. None of them is a credential store, so the read
    check passes them and only this one stops them. Checked both directions, the
    same way the credential lists are."""
    resolved = Path(os.path.realpath(Path(entry).expanduser()))
    assert sandbox._write_path_refusal(resolved) is not None, entry
    assert sandbox._write_path_refusal(resolved.parent) is not None, entry


def test_write_paths_refuse_a_symlink_to_an_escape_path(monkeypatch, caplog, tmp_path):
    """Resolved before judging, for the same reason the read grant resolves: a
    link is the ordinary case, and judging the unresolved name is how one gets
    used to smuggle a grant past the check."""
    link = tmp_path / "looks-harmless"
    link.symlink_to(Path.home() / ".claude")
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(link))
    with caplog.at_level("ERROR"):
        assert sandbox._extra_write_paths() == []
    assert str(link) in caplog.text


def test_write_paths_are_uncapped_on_linux(monkeypatch):
    """Same reasoning as the read grant: the cap is a seatbelt artifact."""
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", "/a:/b:/c:/d:/e:/f:/g")
    assert len(sandbox._extra_write_paths(cap=None)) == 7
    assert len(sandbox._extra_write_paths()) == sandbox._MAX_EXTRA_PATHS


def test_linux_grants_include_the_operator_write_paths(monkeypatch, tmp_path):
    """The whole point: a granted tree lands in the read-write mount list, which
    is what bwrap turns into a writable bind."""
    granted = tmp_path / "soul"
    granted.mkdir()
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(granted))
    grants = sandbox._linux_grants(tmp_path / "ws")
    assert Path(os.path.realpath(granted)) in grants["read_write"]


def test_a_refused_write_path_never_reaches_the_linux_mount_list(
    monkeypatch, tmp_path, caplog
):
    """The refusal has to hold where it matters -- in the mounts -- not only in
    the helper that computes them."""
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(Path.home() / ".claude"))
    with caplog.at_level("ERROR"):
        grants = sandbox._linux_grants(tmp_path / "ws")
    assert Path(os.path.realpath(Path.home() / ".claude")) not in grants["read_write"]


def test_the_dotenv_sweep_follows_a_symlinked_directory(tmp_path):
    """`--ro-bind / /` exposes a link's target whatever the link is called, so a
    sweep that stops at the link reports a tree as covered while its token file
    stays readable. Measured on a real home: `~/.claude/skills` is a symlink to a
    skills repository, and one skill keeps its token in a `.env` beside itself."""
    real = tmp_path / "repo" / "skills" / "slacker"
    real.mkdir(parents=True)
    (real / ".env").write_text("TOKEN=x\n")
    config = tmp_path / "config"
    config.mkdir()
    (config / "skills").symlink_to(tmp_path / "repo" / "skills")

    swept = sandbox._dotenvs_under([config], cap=None)

    # The real name, not the link's: a mask is a bind mount over a path, so
    # covering the link leaves the same file readable under its real name.
    assert swept == [Path(os.path.realpath(real / ".env"))]


def test_the_dotenv_sweep_survives_a_symlink_loop(tmp_path):
    """Following links makes a cycle possible, so the visited set has to end the
    walk rather than the walk ending the spawn."""
    root = tmp_path / "tree"
    (root / "inner").mkdir(parents=True)
    (root / "inner" / ".env").write_text("TOKEN=x\n")
    (root / "inner" / "back").symlink_to(root)

    swept = sandbox._dotenvs_under([root], cap=None)

    assert swept == [Path(os.path.realpath(root / "inner" / ".env"))]


def test_unused_write_slots_do_not_re_open_the_project_write_denies(
    monkeypatch, tmp_path
):
    """The `_WRITE_*` allows sit below the project write denies, so padding an
    unused slot with `_PROJECT_DIR` -- which is what every other slot pads with --
    re-opens `.git/hooks`, `.mcp.json` and the shell rc files. That is the
    `_CODEX_HOME` finding a second time, so the padding value is asserted rather
    than left to a comment."""
    monkeypatch.delenv("COTF_SANDBOX_WRITE_PATHS", raising=False)
    project = tmp_path / "ws"
    project.mkdir()
    tmpdir = tmp_path / "tmp"
    tmpdir.mkdir()
    argv = sandbox_macos.jail_argv(
        ["/bin/true"],
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        project=project,
        tmpdir=tmpdir,
        claude_config=tmp_path / "home/.claude",
        claude_projects=tmp_path / "home/.claude/projects",
        claude_project=tmp_path / "home/.claude/projects/ws",
        codex_sessions=tmp_path / "home/.codex/sessions",
        codex_home=tmp_path / "data/codex",
        codex_operator_home=tmp_path / "home/.codex",
        pane_socket=tmp_path / "pane.sock",
        base=sandbox._DENY_MOST_PROFILE,
        loopback=sandbox_macos._loopback_specs(["1", "2", "3", "4", "5"]),
        extra_paths=[],
        write_paths=[],
    )
    slots = [arg for arg in argv if arg.startswith("_WRITE_")]
    assert slots, "the write slots must be passed to the profile"
    for slot in slots:
        padded = Path(slot.split("=", 1)[1])
        assert padded != project, slot
        # Nor any real directory. The slots also carry a scoped `.env` write deny,
        # so padding with something writable applies that deny to all of it --
        # measured with TMPDIR, where creating a `.env` in a workspace under it
        # was refused.
        assert not padded.exists(), slot


def test_a_write_grant_that_merely_contains_an_escape_path_is_refused(
    monkeypatch, tmp_path
):
    """The bidirectional half of the check. Granting a parent of a shell rc is the
    same escape as granting the file, written one directory up.

    The escape list is monkeypatched because every real entry's parent is already
    refused by the read check for a different reason -- `~/.local` contains a
    credential store, `~/bin`'s parent is the home -- so no real path reaches this
    branch and the escape it guards would go untested."""
    escape = tmp_path / "somewhere" / "bin"
    escape.mkdir(parents=True)
    monkeypatch.setattr(sandbox, "_WRITE_ESCAPE_PATHS", (str(escape),))

    refusal = sandbox._write_path_refusal(
        Path(os.path.realpath(tmp_path / "somewhere"))
    )

    assert refusal is not None
    assert "contains" in refusal


def test_a_write_grant_does_not_re_open_a_masked_dotenv(monkeypatch, tmp_path):
    """The grant and the mask overlap on purpose: the tree an operator grants is
    exactly where a skill keeps its token beside itself. The mask is deeper, so it
    must still win. Measured on a real Linux host before this was asserted -- with
    the whole tree granted, the token stayed unreadable and unwritable."""
    granted = tmp_path / "soul"
    (granted / "skills" / "slacker").mkdir(parents=True)
    token = granted / "skills" / "slacker" / ".env"
    token.write_text("TOKEN=x\n")
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(granted))
    # Deliberately NOT in extra_paths. The write list is swept on its own, and
    # asserting through a read grant would pass while a write-only grant leaked.
    monkeypatch.delenv("COTF_SANDBOX_EXTRA_PATHS", raising=False)

    grants = sandbox._linux_grants(tmp_path / "ws")

    assert Path(os.path.realpath(granted)) in grants["read_write"]
    assert Path(os.path.realpath(token)) in grants["masked"]


class TestWriteGrantProtection:
    """A write grant keeps what runs outside the jail read-only. git runs the
    hooks and honours the config of any repo in the grant, and the unjailed cron
    daemon and broker read the data dir's `cron.yaml` and `config.yaml`, which a
    deployment can keep as links into the granted tree."""

    @staticmethod
    def _repo(path: Path) -> Path:
        (path / ".git" / "hooks").mkdir(parents=True)
        (path / ".git" / "config").write_text("[core]\n")
        return Path(os.path.realpath(path))

    def test_a_granted_repo_keeps_its_hooks_and_config(self, monkeypatch, tmp_path):
        repo = self._repo(tmp_path / "soul")
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(repo))
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert repo in grants["read_write"]
        assert repo / ".git" / "hooks" in grants["write_denied"]
        assert repo / ".git" / "config" in grants["write_denied"]

    def test_a_repo_one_level_down_is_covered(self, monkeypatch, tmp_path):
        """A grant can be a folder of repositories rather than one."""
        repo = self._repo(tmp_path / "projects" / "tool")
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(tmp_path / "projects"))
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert repo / ".git" / "hooks" in grants["write_denied"]

    def test_nothing_is_invented_inside_the_operators_tree(self, monkeypatch, tmp_path):
        """The workspace gets placeholders for absent denies; an operator's own
        tree must not collect them, so only paths that exist are protected."""
        plain = tmp_path / "notes"
        plain.mkdir()
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(plain))
        grants = sandbox._linux_grants(tmp_path / "ws")
        resolved = Path(os.path.realpath(plain))
        assert not any(p.is_relative_to(resolved) for p in grants["write_denied"])

    def test_a_linked_cron_file_inside_the_grant_stays_read_only(
        self, monkeypatch, tmp_path
    ):
        soul = tmp_path / "soul"
        (soul / "config").mkdir(parents=True)
        schedule = soul / "config" / "cotf-cron.yaml"
        schedule.write_text("jobs: []\n")
        settings_file = soul / "config" / "cotf.yaml"
        settings_file.write_text("sandbox: {}\n")
        data = tmp_path / "data"
        data.mkdir()
        (data / "cron.yaml").symlink_to(schedule)
        (data / "config.yaml").symlink_to(settings_file)
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(soul))
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert Path(os.path.realpath(schedule)) in grants["write_denied"]
        assert Path(os.path.realpath(settings_file)) in grants["write_denied"]

    def test_a_data_dir_file_that_is_not_a_link_adds_nothing(
        self, monkeypatch, tmp_path
    ):
        data = tmp_path / "data"
        data.mkdir()
        (data / "cron.yaml").write_text("jobs: []\n")
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        assert sandbox._data_dir_link_targets() == []

    def test_naming_a_protected_path_allows_it(self, monkeypatch, tmp_path):
        """Naming the path itself is the operator's consent; the rest of the
        repo's protection stays."""
        repo = self._repo(tmp_path / "soul")
        hooks = repo / ".git" / "hooks"
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", f"{repo}:{hooks}")
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert hooks in grants["read_write"]
        assert hooks not in grants["write_denied"]
        assert repo / ".git" / "config" in grants["write_denied"]

    def test_the_directories_above_a_protected_path_cannot_be_renamed(
        self, monkeypatch, tmp_path
    ):
        """A read-only bind moves with its parent. Measured under bwrap: `mv
        .git moved` succeeded, and a fresh `.git/hooks` would then be the one
        git runs. A mount point refuses rename with EBUSY, so every directory
        between the grant and a protected path is bound onto itself."""
        repo = self._repo(tmp_path / "projects" / "tool")
        projects = Path(os.path.realpath(tmp_path / "projects"))
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(projects))
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert repo in grants["read_write"]
        assert repo / ".git" in grants["read_write"]
        assert grants["read_write"].count(repo / ".git") == 1

    def test_a_nested_grant_is_not_bound_twice(self, monkeypatch, tmp_path):
        repo = self._repo(tmp_path / "projects" / "tool")
        projects = Path(os.path.realpath(tmp_path / "projects"))
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", f"{projects}:{repo}")
        grants = sandbox._linux_grants(tmp_path / "ws")
        assert grants["read_write"].count(repo) == 1
        assert repo / ".git" in grants["read_write"]

    def test_a_linked_repo_inside_the_grant_is_not_swept(self, monkeypatch, tmp_path):
        """A link is reached by its own path. Binding through it would mount
        over wherever it points, which is not inside the grant."""
        repo = self._repo(tmp_path / "elsewhere")
        granted = tmp_path / "notes"
        granted.mkdir()
        (granted / "tool").symlink_to(repo)
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(granted))
        grants = sandbox._linux_grants(tmp_path / "ws")
        resolved = Path(os.path.realpath(granted))
        assert not any(p.is_relative_to(resolved) for p in grants["write_denied"])


class TestMacosWriteProtection:
    """The seatbelt half. The profile denies `.git`, `.git/hooks` and
    `.git/config` under every write slot by pattern, so only the data dir's link
    targets and the operator's own consent are computed here."""

    def test_a_link_target_inside_a_grant_is_protected(self, monkeypatch, tmp_path):
        soul = tmp_path / "soul"
        soul.mkdir()
        schedule = soul / "cron.yaml"
        schedule.write_text("jobs: []\n")
        data = tmp_path / "data"
        data.mkdir()
        (data / "cron.yaml").symlink_to(schedule)
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        granted = str(Path(os.path.realpath(soul)))
        protect, unprotect = sandbox._macos_write_protection([granted])
        assert protect == [str(Path(os.path.realpath(schedule)))]
        assert unprotect == []

    def test_a_link_target_outside_every_grant_is_left_alone(
        self, monkeypatch, tmp_path
    ):
        """Outside a grant it is not writable anyway, and the profile denies the
        target's ancestors too, which is only sound inside a tree the operator
        handed over."""
        schedule = tmp_path / "elsewhere" / "cron.yaml"
        schedule.parent.mkdir()
        schedule.write_text("jobs: []\n")
        data = tmp_path / "data"
        data.mkdir()
        (data / "cron.yaml").symlink_to(schedule)
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        notes = tmp_path / "notes"
        notes.mkdir()
        protect, _ = sandbox._macos_write_protection([str(notes)])
        assert protect == []

    def test_naming_a_protected_path_re_opens_it(self, monkeypatch, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        repo = tmp_path / "soul"
        granted = [str(repo), str(repo / ".git" / "hooks"), str(repo / "notes")]
        _, unprotect = sandbox._macos_write_protection(granted)
        assert unprotect == [str(repo / ".git" / "hooks")]

    def test_naming_the_link_target_re_opens_it(self, monkeypatch, tmp_path):
        soul = tmp_path / "soul"
        soul.mkdir()
        schedule = soul / "cron.yaml"
        schedule.write_text("jobs: []\n")
        data = tmp_path / "data"
        data.mkdir()
        (data / "cron.yaml").symlink_to(schedule)
        monkeypatch.setattr("claude_on_the_fly.agent.DATA_DIR", data)
        real = str(Path(os.path.realpath(schedule)))
        granted = [str(Path(os.path.realpath(soul))), real]
        protect, unprotect = sandbox._macos_write_protection(granted)
        assert unprotect == [real]
        # Still passed: its ancestors stay pinned against a rename either way.
        assert protect == [real]

    def test_the_protection_reaches_the_profile(self, monkeypatch, tmp_path):
        monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
        monkeypatch.setattr(sandbox.shutil, "which", lambda _: "/usr/bin/sandbox-exec")
        monkeypatch.setenv("COTF_SANDBOX", "jail")
        monkeypatch.setenv("COTF_SANDBOX_FS", "deny-most")
        repo = tmp_path / "soul"
        (repo / ".git" / "hooks").mkdir(parents=True)
        hooks = Path(os.path.realpath(repo / ".git" / "hooks"))
        monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", f"{repo}:{hooks}")
        workspace = tmp_path / "ws"
        workspace.mkdir()
        argv = sandbox.wrap(["/bin/true"], workspace)
        assert f"_UNPROTECT_1={hooks}" in argv


def test_unused_protect_slots_are_inert(tmp_path):
    """`_UNPROTECT_*` are write allows after every deny in the file, so a pad
    that exists would be a write grant nobody made."""
    project = tmp_path / "ws"
    project.mkdir()
    argv = sandbox_macos.jail_argv(
        ["/bin/true"],
        home=tmp_path / "home",
        data_dir=tmp_path / "data",
        project=project,
        tmpdir=tmp_path,
        claude_config=tmp_path / "home/.claude",
        claude_projects=tmp_path / "home/.claude/projects",
        claude_project=tmp_path / "home/.claude/projects/ws",
        codex_sessions=tmp_path / "home/.codex/sessions",
        codex_home=tmp_path / "data/codex",
        codex_operator_home=tmp_path / "home/.codex",
        pane_socket=tmp_path / "pane.sock",
        base=sandbox._DENY_MOST_PROFILE,
        loopback=sandbox_macos._loopback_specs(["1", "2", "3", "4", "5"]),
        extra_paths=[],
        write_paths=[],
        protect_paths=["/soul/cron.yaml"],
    )
    slots = [a for a in argv if a.startswith(("_PROTECT_", "_UNPROTECT_"))]
    assert "_PROTECT_1=/soul/cron.yaml" in slots
    assert len(slots) == sandbox_macos._PROTECT_SLOTS + sandbox_macos._MAX_EXTRA_PATHS
    for slot in slots[1:]:
        assert not Path(slot.split("=", 1)[1]).exists(), slot


def test_a_redirected_claude_config_dir_is_still_an_escape_path(monkeypatch, tmp_path):
    """`_WRITE_ESCAPE_PATHS` names `~/.claude`, which is where that tree is by
    default and not where it has to be. The profile write-denies the configured
    directory, and the `_WRITE_*` allows are written after those denies, so a
    redirected tree missing from the escape list is a grant that re-opens its own
    deny."""
    redirected = tmp_path / "elsewhere" / "claude-config"
    redirected.mkdir(parents=True)
    monkeypatch.setattr(
        "claude_on_the_fly.envfile.claude_config_dir", lambda: redirected
    )

    refusal = sandbox._write_path_refusal(Path(os.path.realpath(redirected)))

    assert refusal is not None
    assert "runs outside the sandbox" in refusal


def test_the_write_grant_sweep_does_not_follow_a_planted_symlink(monkeypatch, tmp_path):
    """A write grant is the one swept tree the agent can write, so a link it
    plants pointing at `/` would make every later spawn walk the whole filesystem
    before the agent starts, permanently. Not following costs nothing: the target
    is reached by its own path, and under deny-most `$HOME` is an opaque tmpfs, so
    a link into it resolves to nothing inside the namespace."""
    granted = tmp_path / "notes"
    outside = tmp_path / "outside"
    granted.mkdir()
    outside.mkdir()
    (outside / ".env").write_text("TOKEN=x\n")
    (granted / "everything").symlink_to(outside)
    monkeypatch.setenv("COTF_SANDBOX_WRITE_PATHS", str(granted))
    monkeypatch.delenv("COTF_SANDBOX_EXTRA_PATHS", raising=False)

    grants = sandbox._linux_grants(tmp_path / "ws")

    assert Path(os.path.realpath(outside / ".env")) not in grants["masked"]

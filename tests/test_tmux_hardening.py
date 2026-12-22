"""The shared tmux socket stays out of the jail, and doctor states the posture.

One tmux server hosts every turn, so its socket is a full command channel to
every session -- capture, send-keys, kill, and new panes outside the jail.
These cases pin the two halves of keeping it out: the macOS profile parameter
names an inert path and the appended rules deny the panes subtree outright,
and the Linux grant lists never name the socket or its directory. The posture
cases pin what doctor reports for each combination an operator can actually
be running, since the defaults are the exposed ones.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

import pytest

from claude_on_the_fly import checks, sandbox, tmux


def _macos_wrap(monkeypatch, tmp_path: Path, fs: str | None = None) -> list[str]:
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    if fs is None:
        monkeypatch.delenv("COTF_SANDBOX_FS", raising=False)
    else:
        monkeypatch.setenv("COTF_SANDBOX_FS", fs)
    monkeypatch.setattr(shutil, "which", lambda _name: "/usr/bin/sandbox-exec")
    monkeypatch.setattr(sandbox, "_platform", lambda: "darwin")
    # A jail refuses to spawn as root; this case is about the profile,
    # so model the operator user the daemon is meant to run as.
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    return sandbox.wrap(["claude", "-p"], tmp_path)


@pytest.mark.parametrize("fs", [None, "deny-most"])
def test_macos_jail_never_grants_the_shared_tmux_socket(monkeypatch, tmp_path, fs):
    """Both bases: the `_PANE_SOCKET` allow must name a path nothing uses, and
    the rules appended after the imported profile must deny the panes subtree
    and the real socket, overriding the bases' file grants on panes/."""
    out = _macos_wrap(monkeypatch, tmp_path, fs)
    socket = os.path.realpath(tmux.socket_path())
    panes = os.path.realpath(tmux.panes_root())

    params = [arg for arg in out if arg.startswith("_PANE_SOCKET=")]
    assert params == [f"_PANE_SOCKET={sandbox._pane_socket()}"]
    assert socket not in params[0]

    profile = out[out.index("-p") + 1]
    assert f'(deny file-read* file-write* (subpath "{panes}"))' in profile
    assert f'(deny network-outbound (literal "{socket}"))' in profile
    assert f'(allow network-outbound (literal "{socket}"))' not in profile
    assert f'(allow file-read* (subpath "{panes}"))' not in profile


def test_the_pane_socket_parameter_is_inert():
    """The slot jail.sb declares still has to be filled -- sandbox-exec refuses
    an unfilled parameter -- but the value must not be the server's address."""
    assert sandbox._pane_socket() != Path(os.path.realpath(tmux.socket_path()))
    assert not sandbox._pane_socket().is_relative_to(tmux.panes_root())


def test_linux_grants_never_name_the_panes_tree(tmp_path, monkeypatch):
    """No grant list may reach the socket or the staged pane files beside it;
    the opaque data dir is what keeps them out, so nothing may re-grant a
    path at or under panes/ at greater depth."""
    from claude_on_the_fly import agent

    # A short data dir: macOS caps a unix socket path at 104 bytes and the
    # suite's HOME under /var/folders pushes panes/tmux-<uid>/default past it.
    short = Path(tempfile.mkdtemp(prefix="cotf-t-", dir="/tmp"))
    monkeypatch.setattr(agent, "DATA_DIR", short)
    try:
        assert tmux.ensure_root()
        grants = sandbox._linux_grants(tmp_path / "ws")
        panes = Path(os.path.realpath(tmux.panes_root()))
        socket = Path(os.path.realpath(tmux.socket_path()))
        for kind in ("read_only", "read_write"):
            for granted in grants[kind]:
                resolved = Path(os.path.realpath(granted))
                assert not resolved.is_relative_to(panes), (kind, granted)
                assert resolved != socket
        # Masked by name, deeper than the opaque data dir and than any TMPDIR or
        # workspace grant a redirected data dir might sit under: panes/ is not
        # granted back the way memory/ and shims/ are.
        opaque = [Path(os.path.realpath(p)) for p in grants["opaque"]]
        assert panes.parent in opaque
        assert panes in opaque
    finally:
        shutil.rmtree(short, ignore_errors=True)


def test_jail_guidance_tells_the_agent_the_socket_is_unreachable(monkeypatch, tmp_path):
    monkeypatch.setenv("COTF_SANDBOX", "jail")
    text = sandbox.agent_guidance(tmp_path)
    assert "tmux server hosting this turn's pane is not reachable" in text


def _posture(env, permissions_mode="off"):
    return {r.name: r for r in checks.check_posture(env, permissions_mode)}


def test_posture_reports_every_boundary_absent_by_default():
    results = _posture({})
    # Doctor posture covers every boundary, not just the original six:
    # strict config, taint, sanitize, policy, privsep, signed jobs,
    # namespaces, route/fs/write grants, egress allowlist, claude mode,
    # senders, limits, config file hygiene and env precedence.
    assert [r.name for r in checks.check_posture({}, "off")] == [
        "sandbox.mode",
        "permissions.mode",
        "sandbox.egress",
        "sandbox.scope_sessions",
        "approvers",
        "slack.bot_approvals",
        "broker.scope_enforce",
        "security.strict_config",
        "security.taint",
        "security.output_sanitize",
        "policy.mode",
        "broker.privsep",
        "jobs.require_signed",
        "sandbox.strict_namespaces",
        "sandbox.routes_weakest",
        "sandbox.fs",
        "sandbox.write_paths",
        "egress.allowlist",
        "permissions.claude_mode",
        "slack.allowed_senders",
        "limits",
        "config.permissions",
        "config.symlinks",
        "env.precedence",
    ]
    assert results["sandbox.mode"].status == "invalid"
    assert results["permissions.mode"].status == "invalid"
    assert results["sandbox.egress"].status == "warn"
    assert "inert" in results["sandbox.egress"].detail
    assert results["sandbox.scope_sessions"].status == "warn"
    assert results["approvers"].status == "warn"
    # Unset broker scope reads as enforce (warn is an explicit opt-in),
    # so this row is green even in the otherwise-exposed default.
    assert results["broker.scope_enforce"].status == "ok"
    assert all(r.fix_hint for r in results.values() if r.status != "ok")


def test_posture_env_mode_is_the_partial_boundary():
    results = _posture({"COTF_SANDBOX": "env"}, permissions_mode="ask")
    assert results["sandbox.mode"].status == "warn"
    assert results["permissions.mode"].status == "ok"
    # Egress gating and session scoping are jail mechanisms; env mode must
    # not let either read as in force.
    assert results["sandbox.egress"].status == "warn"
    assert results["sandbox.scope_sessions"].status == "warn"


def test_posture_fully_contained_is_green(monkeypatch):
    # Root-in-jail is its own invalid row; model the operator user.
    monkeypatch.setattr(os, "geteuid", lambda: 1000, raising=False)
    # config.permissions reads the real data dir modes; model the
    # private-by-default install doctor expects.
    from claude_on_the_fly.agent import DATA_DIR

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DATA_DIR.chmod(0o700)
    for name in ("config.yaml", ".env", "cron.yaml"):
        candidate = DATA_DIR / name
        if candidate.is_file() and not candidate.is_symlink():
            candidate.chmod(0o600)
    results = _posture(
        {
            "COTF_SANDBOX": "jail",
            "COTF_SANDBOX_EGRESS": "gated",
            "COTF_SANDBOX_SCOPE_SESSIONS": "1",
            "COTF_BROKER_ROUTE_SCOPE": "enforce",
            "COTF_TAINT": "enforce",
            "COTF_POLICY_MODE": "enforce",
            "COTF_SANDBOX_FS": "deny-most",
            "COTF_MAX_CONCURRENT_TURNS": "4",
            "SLACK_ALLOWED_SENDER_IDS": "U1,U2",
        },
        permissions_mode="ask",
    )
    assert all(r.status == "ok" for r in results.values()), results


@pytest.mark.parametrize(
    ("egress", "status"),
    [
        ("gated", "ok"),
        ("open", "warn"),
        ("off", "ok"),
        ("0", "ok"),
        ("banana", "invalid"),
    ],
)
def test_posture_egress_under_the_jail(egress, status):
    results = _posture({"COTF_SANDBOX": "jail", "COTF_SANDBOX_EGRESS": egress})
    assert results["sandbox.egress"].status == status


def test_posture_scope_sessions_on_but_unjailed_is_inert():
    results = _posture({"COTF_SANDBOX": "env", "COTF_SANDBOX_SCOPE_SESSIONS": "true"})
    assert results["sandbox.scope_sessions"].status == "warn"
    assert "inert" in results["sandbox.scope_sessions"].detail


def test_posture_everyone_can_approve_is_red():
    """`*` may trigger but no longer means anyone may approve: with no
    named approvers, runtime denies every approval. Safe but surprising,
    so doctor warns (nobody can approve) rather than the old red."""
    results = _posture({"SLACK_ALLOWED_SENDER_IDS": "*"}, permissions_mode="ask")
    assert results["approvers"].status == "warn"
    assert "nobody can approve" in results["approvers"].detail


def test_posture_ask_with_nobody_to_answer_is_red():
    results = _posture({}, permissions_mode="ask")
    assert results["approvers"].status == "invalid"


def test_posture_approvers_count_both_frontends_without_naming_them():
    results = _posture(
        {
            "SLACK_ALLOWED_SENDER_IDS": "U1",
            "TELEGRAM_ALLOWED_USER_ID": "42",
        },
        permissions_mode="ask",
    )
    assert results["approvers"].status == "ok"
    assert "U1" not in results["approvers"].detail
    assert "42" not in results["approvers"].detail


@pytest.mark.parametrize(
    ("env", "permissions_mode", "name"),
    [
        ({"COTF_SANDBOX": "banana"}, "off", "sandbox.mode"),
        ({}, "banana", "permissions.mode"),
    ],
)
def test_posture_unknown_values_are_invalid_not_silent(env, permissions_mode, name):
    assert _posture(env, permissions_mode)[name].status == "invalid"


def test_posture_reads_permissions_mode_from_settings(monkeypatch):
    """No env spelling exists for permissions.mode, so the default path reads
    it the way permissions.configured does."""
    from claude_on_the_fly import settings

    monkeypatch.setattr(
        settings,
        "startup_value",
        lambda path, default=None: "ask" if path == "permissions.mode" else default,
    )
    results = {r.name: r for r in checks.check_posture({})}
    assert results["permissions.mode"].status == "ok"


def test_check_all_carries_the_posture_group_first(monkeypatch):
    monkeypatch.setattr(checks.shutil, "which", lambda _name: "/usr/bin/claude")
    results = checks.check_all({})
    assert next(iter(results)) == "posture"
    assert len(results["posture"]) == 24


# --- pane turn files: O_NOFOLLOW + fchmod -------------------------------------


def test_write_turn_file_refuses_planted_symlink(tmp_path):
    from claude_on_the_fly import tmux

    target = tmp_path / "victim"
    target.write_text("original")
    planted = tmp_path / "cotf-x.env"
    planted.symlink_to(target)
    with pytest.raises(OSError):
        tmux.write_turn_file(planted, "export TOKEN=secret\n")
    assert target.read_text() == "original"


def test_write_turn_file_tightens_existing_mode(tmp_path):
    import stat as stat_mod

    from claude_on_the_fly import tmux

    path = tmp_path / "cotf-x.sh"
    path.write_text("old")
    path.chmod(0o644)
    tmux.write_turn_file(path, "new body")
    assert path.read_text() == "new body"
    assert stat_mod.S_IMODE(path.stat().st_mode) == 0o600


def test_write_turn_file_refuses_hardlink(tmp_path):
    import os as os_mod

    from claude_on_the_fly import tmux

    victim = tmp_path / "victim"
    victim.write_text("original")
    planted = tmp_path / "cotf-x.out"
    os_mod.link(victim, planted)
    with pytest.raises(OSError, match="hard-linked"):
        tmux.write_turn_file(planted, "overwrite")
    assert victim.read_text() == "original"

"""Namespace hardening: Linux pid/ipc/uts/cgroup, macOS signal/mach narrowing.

Two evidence levels, kept apart on purpose:

  * Linux argv and the live bubblewrap jail. The live cases run the real
    argv where the host permits it and skip with a named reason where it
    does not -- a skipped boundary must never read as a passing one.
  * macOS seatbelt is a *text contract only*. There is no Mac in this
    environment, so nothing here proves sandbox-exec accepts these rules or
    that a real claude/codex turn still starts under them. What it pins is
    that the global grants are gone and the allowlist is exactly the one
    reviewed, so widening either is a deliberate, visible edit. Verify on a
    Mac before trusting it as a boundary.

The scoped-session cases pin the mechanism half of `sandbox.scope_sessions`
on both platforms: with the boundary on, the shared transcript store is
denied and only the running thread's directory is granted back. Which
default the setting ships with is policy, decided elsewhere.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from itertools import pairwise
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox_linux, sandbox_macos, settings

SEATBELT_DIR = Path(sandbox_macos.__file__).parent / "seatbelt"
BASE_PROFILES = ("fs-allow-reads.sb", "fs-deny-most.sb")


@pytest.fixture
def places(tmp_path):
    return sandbox_linux.prepare_placeholders(tmp_path / "jail")


def _argv(**kwargs):
    base = {
        "opaque": [],
        "read_only": [],
        "read_write": [],
        "write_denied": [],
        "masked": [],
        "sockets": {},
    }
    base.update(kwargs)
    return base


# --- Linux: strict namespaces in the argv ---


def test_strict_namespaces_are_in_the_default_argv(places):
    """Default on, with a fresh procfs: without --unshare-pid that procfs
    lists every host process, and without --proc the pid namespace would
    still be reading the host's."""
    out = sandbox_linux.jail_argv(["true"], **_argv(), placeholders=places)
    for flag in sandbox_linux.STRICT_NAMESPACE_FLAGS:
        assert flag in out
    assert out[out.index("--proc") : out.index("--proc") + 2] == ["--proc", "/proc"]
    assert "--unshare-net" in out
    # Every namespace flag is a bwrap option, so all of them precede the
    # separator that starts the agent's own argv.
    separator = out.index("--")
    assert all(
        out.index(flag) < separator for flag in sandbox_linux.STRICT_NAMESPACE_FLAGS
    )


def test_no_namespace_flag_uses_the_silent_try_spelling(places):
    """`-try` skips a namespace the host cannot provide and says nothing.
    That is the degrade this boundary must not do quietly: an unsupported
    host has to fail the spawn loudly, naming the flag."""
    out = sandbox_linux.jail_argv(["true"], **_argv(), placeholders=places)
    assert [a for a in out if a.startswith("--unshare") and a.endswith("-try")] == []
    assert "--unshare-cgroup" in out


def test_strict_namespaces_off_is_explicit_and_keeps_the_rest(places):
    """Turning strict off drops exactly the four strict namespaces. The
    network namespace and the fresh procfs are not part of the bargain."""
    out = sandbox_linux.jail_argv(
        ["true"], **_argv(), placeholders=places, strict_namespaces=False
    )
    for flag in sandbox_linux.STRICT_NAMESPACE_FLAGS:
        assert flag not in out
    assert "--unshare-net" in out
    assert "--proc" in out


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", True),  # unset: the default is on
        ("true", True),
        ("1", True),
        ("yes", True),
        ("on", True),
        ("false", False),
        ("0", False),
        ("no", False),
        ("off", False),
        (" FALSE ", False),
    ],
)
def test_strict_namespaces_setting(monkeypatch, raw, expected):
    seen = []

    def fake_get(name, default=""):
        seen.append(name)
        return raw

    monkeypatch.setattr(settings, "get", fake_get)
    assert sandbox_linux.strict_namespaces_enabled() is expected
    assert seen == ["COTF_SANDBOX_STRICT_NAMESPACES"]


def test_an_unrecognised_strict_value_keeps_strict_on(monkeypatch, caplog):
    """A typo in the one setting that widens the jail must not widen it."""
    monkeypatch.setattr(settings, "get", lambda name, default="": "banana")
    with caplog.at_level("ERROR", logger="claude_on_the_fly.sandbox_linux"):
        assert sandbox_linux.strict_namespaces_enabled() is True
    assert "COTF_SANDBOX_STRICT_NAMESPACES" in caplog.text


# --- Linux: the scoped-session mount mechanism ---


def test_scoped_session_store_is_opaque_and_only_this_thread_returns(places):
    """The mount half of scope_sessions, as sandbox.py assembles it when the
    boundary is on: the shared claude store and the shared codex rollout
    tree are opaque, this thread's directories are granted back at greater
    depth. Depth ordering is what makes the grant restore exactly one
    thread; a shallower grant on the config parent must not re-expose the
    store, and no mount may name another thread's directory."""
    config = Path("/home/me/.claude")
    store = config / "projects"
    own = store / "thread-a"
    codex_sessions = Path("/home/me/.codex/sessions")
    codex_home = Path("/home/me/.claude-on-the-fly/codex-homes/thread-a")
    out = sandbox_linux.jail_argv(
        ["true"],
        **_argv(
            opaque=[store, codex_sessions],
            read_only=[config],
            read_write=[own, codex_home],
        ),
        placeholders=places,
    )

    def mount_at(flag, target):
        return next(
            i for i, a in enumerate(out) if a == flag and out[i + 1] == str(target)
        )

    # Parent grant first, opaque store over it, own thread back on top.
    assert mount_at("--ro-bind-try", config) < mount_at("--tmpfs", store)
    assert mount_at("--tmpfs", store) < mount_at("--bind-try", own)
    assert mount_at("--tmpfs", codex_sessions) < mount_at("--bind-try", codex_home)
    # Nothing grants the store itself, or any other thread inside it.
    assert str(store / "thread-b") not in out
    assert ("--bind-try", str(store)) not in pairwise(out)
    assert ("--ro-bind-try", str(store)) not in pairwise(out)
    assert ("--bind-try", str(codex_sessions)) not in pairwise(out)


# --- macOS seatbelt: text contract (NOT live-tested; no Mac here) ---


def _profile_text(name: str) -> str:
    """Profile source with comments stripped, so a comment explaining a
    removed grant cannot satisfy -- or trip -- an assertion about rules."""
    lines = (SEATBELT_DIR / name).read_text().splitlines()
    return "\n".join(line for line in lines if not line.lstrip().startswith(";;"))


# The exact mach-lookup allowlist both bases grant. Pinned as a set so
# adding a service -- granting the turn a channel to that daemon -- is a
# deliberate edit to this test as well as to the profile.
MACH_LOOKUP_ALLOWLIST = {
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership",
    "com.apple.system.DirectoryService.libinfo_v1",
    "com.apple.bsd.dirhelper",
    "com.apple.cfprefsd.agent",
    "com.apple.system.logger",
    "com.apple.logd",
    "com.apple.diagnosticd",
    "com.apple.trustd.agent",
    "com.apple.SystemConfiguration.configd",
}

# Services whose absence is the point: each is a channel out of the jail.
MACH_LOOKUP_DENIED = {
    "com.apple.coreservices.launchservicesd",  # opens apps unsandboxed
    "com.apple.CoreServices.coreservicesd",
    "com.apple.SecurityServer",  # keychain queries
    "com.apple.securityd.xpc",
    "com.apple.FSEvents",  # host-wide filesystem monitoring
    "com.apple.mDNSResponder",  # DNS names around the egress deny
    "com.apple.system.notification_center",  # cross-sandbox signalling
    "com.apple.pasteboard.1",
    "com.apple.tccd",
}


@pytest.mark.parametrize("name", BASE_PROFILES)
def test_seatbelt_base_has_no_global_process_or_mach_grant(name):
    text = _profile_text(name)
    assert not re.search(r"\(allow\s+mach\*", text)
    assert not re.search(r"\(allow\s+signal\s*\)", text)
    assert not re.search(r"\(allow\s+process-info\*\s*\)", text)
    # The privileged mach operations stay denied by omission.
    for operation in ("mach-register", "mach-priv", "mach-task", "mach-host"):
        assert f"(allow {operation}" not in text


@pytest.mark.parametrize("name", BASE_PROFILES)
def test_seatbelt_signal_and_process_info_are_scoped(name):
    text = _profile_text(name)
    assert "(allow signal (target self))" in text
    assert "(allow signal (target same-sandbox))" in text
    assert "(allow process-info* (target self))" in text


@pytest.mark.parametrize("name", BASE_PROFILES)
def test_seatbelt_mach_lookup_is_exactly_the_allowlist(name):
    text = _profile_text(name)
    granted = set(re.findall(r'\(global-name\s+"([^"]+)"\)', text))
    assert granted == MACH_LOOKUP_ALLOWLIST
    assert granted.isdisjoint(MACH_LOOKUP_DENIED)
    # Every global-name sits inside a mach-lookup rule, and there is one
    # such rule: a second, wider one further down would win by position.
    assert text.count("(allow mach-lookup") == 1


def test_jail_overlay_does_not_regrant_process_or_mach_access():
    """jail.sb is imported after the base and wins by position, so a grant
    there would silently undo the narrowing above."""
    text = _profile_text("jail.sb")
    for operation in ("mach", "signal", "process-info"):
        assert f"(allow {operation}" not in text


@pytest.mark.parametrize("name", BASE_PROFILES)
def test_seatbelt_scoped_session_store_is_denied_then_one_thread_granted(name):
    """The seatbelt half of scope_sessions: deny the shared store, grant
    only the running thread's directory, in that order -- SBPL is
    last-match-wins, so the order is the boundary. No rule may grant the
    store itself back."""
    text = _profile_text(name)
    for store, own in (
        ("_CLAUDE_PROJECTS", "_CLAUDE_PROJECT"),
        ("_CODEX_SESSIONS", "_CODEX_HOME"),
    ):
        deny = f'(deny file-read* (subpath (param "{store}")))'
        grant = f'(allow file-read* (subpath (param "{own}")))'
        assert deny in text
        assert grant in text
        assert text.index(deny) < text.index(grant)
        assert f'(allow file-read* (subpath (param "{store}")))' not in text
        assert f'(allow file-write* (subpath (param "{store}")))' not in text


# --- Linux live jail (skips with a named reason where it cannot run) ---


@pytest.fixture
def strict_jail(places):
    """A runner for the real strict argv, or a named skip.

    The probe is the production shape itself -- strict namespaces, fresh
    procfs, network namespace -- because a host that can start some other
    jail proves nothing about this one. A probe failure here is a skip with
    bwrap's own words in the reason; in production the same failure is the
    loud spawn error STRICT_NAMESPACE_FLAGS exists to produce.
    """
    if not sys.platform.startswith("linux"):
        pytest.skip("the bubblewrap jail is Linux-only")
    if not shutil.which("bwrap"):
        pytest.skip("bubblewrap is not installed")

    def build(shell, **grants):
        return sandbox_linux.jail_argv(
            ["/bin/sh", "-c", shell], **_argv(**grants), placeholders=places
        )

    probe = subprocess.run(build("true"), capture_output=True, text=True, timeout=60)
    if probe.returncode != 0:
        pytest.skip(
            "strict bubblewrap jail unavailable on this host: "
            f"{probe.stderr.strip()[:200]}"
        )

    def run(shell, **grants):
        return subprocess.run(
            build(shell, **grants), capture_output=True, text=True, timeout=60
        )

    return run


def test_live_strict_jail_hides_host_processes_and_daemon_environ(strict_jail):
    """A host process standing in for the daemon: inside the pid namespace
    it is not listed, its environ and cmdline cannot be read, and the
    agent's own pid is a namespace pid rather than a host one."""
    secret = "cotf-test-daemon-secret"
    daemon = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        env={**os.environ, "COTF_TEST_DAEMON_SECRET": secret},
    )
    try:
        out = strict_jail(
            "echo shellpid=$$; ls /proc; "
            f"cat /proc/{daemon.pid}/environ; echo environ_rc=$?; "
            f"cat /proc/{daemon.pid}/cmdline; echo cmdline_rc=$?"
        )
    finally:
        daemon.kill()
        daemon.wait()
    assert secret not in out.stdout
    assert "environ_rc=0" not in out.stdout
    assert "cmdline_rc=0" not in out.stdout
    listed = {line.strip() for line in out.stdout.splitlines()}
    assert str(daemon.pid) not in listed
    shell_pid = int(
        next(
            line.split("=", 1)[1]
            for line in out.stdout.splitlines()
            if line.startswith("shellpid=")
        )
    )
    assert shell_pid != daemon.pid
    assert shell_pid < 100


def test_live_scoped_session_store_hides_other_thread_transcripts(
    strict_jail, tmp_path
):
    """With the scoped grants assembled the way sandbox.py assembles them,
    this thread's transcript reads back and another thread's -- claude and
    codex both -- does not."""
    store = tmp_path / "claude" / "projects"
    own = store / "thread-a"
    other = store / "thread-b"
    own.mkdir(parents=True)
    other.mkdir(parents=True)
    (own / "session.jsonl").write_text("OWN-TRANSCRIPT\n")
    (other / "session.jsonl").write_text("OTHER-TRANSCRIPT\n")
    codex_sessions = tmp_path / "codex" / "sessions"
    codex_sessions.mkdir(parents=True)
    (codex_sessions / "rollout.jsonl").write_text("OTHER-ROLLOUT\n")
    codex_home = tmp_path / "data" / "codex-homes" / "thread-a"
    codex_home.mkdir(parents=True)

    out = strict_jail(
        f"cat {own}/session.jsonl; "
        f"cat {other}/session.jsonl; echo other_rc=$?; "
        f"cat {codex_sessions}/rollout.jsonl; echo rollout_rc=$?",
        opaque=[store, codex_sessions],
        read_write=[own, codex_home],
    )
    assert "OWN-TRANSCRIPT" in out.stdout
    assert "OTHER-TRANSCRIPT" not in out.stdout
    assert "OTHER-ROLLOUT" not in out.stdout
    assert "other_rc=0" not in out.stdout
    assert "rollout_rc=0" not in out.stdout

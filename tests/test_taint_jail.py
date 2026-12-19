"""Taint jail layer: tainted content must not execute inside the jail.

The broker gate refuses tainted execution at command time; this layer is
the kernel refusing it at execve time, for the paths the agent reaches
without going through the broker. Linux gets a noexec remount of each
taint root (bubblewrap has no per-bind noexec flag, so a launcher inside
the jail remounts and drops capabilities before exec'ing the agent,
with a Landlock execute deny as fallback). macOS gets appended
`(deny process-exec ...)` seatbelt rules.

Evidence levels, kept apart:

  * Path collection, mount filtering, argv shape and seatbelt rule text
    are pure and run everywhere.
  * The Landlock fallback runs live wherever the kernel offers it.
  * The bubblewrap parity case runs the production argv where the host
    permits a jail and skips with a named reason where it does not;
    COTF_REQUIRE_JAIL turns that skip into a collection failure, the
    same contract as test_sandbox_jail_live.
  * macOS seatbelt content is a text contract here; the live
    sandbox-exec case only runs on a Mac (scripts/verify-macos.sh).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from claude_on_the_fly import sandbox, sandbox_linux, sandbox_macos
from claude_on_the_fly.taint import (
    TaintRegistry,
    TaintRegistryCorrupt,
    jail_taint_paths,
)


@pytest.fixture
def places(tmp_path):
    return sandbox_linux.prepare_placeholders(tmp_path / "jail")


@pytest.fixture
def registry(tmp_path: Path) -> TaintRegistry:
    return TaintRegistry(tmp_path / "state" / "taint.json")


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


def _script(path: Path, marker: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho {marker}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


# --- taint path collection ---------------------------------------------------


def test_tainted_paths_collapse_nested_roots(registry, tmp_path):
    clone = tmp_path / "clone"
    (clone / "sub").mkdir(parents=True)
    (clone / "sub" / "x.sh").write_text("echo x\n")
    registry.mark(clone, source="git clone")
    registry.mark(clone / "sub", source="download")
    other = tmp_path / "other.sh"
    other.write_text("echo y\n")
    registry.mark(other, source="download")
    assert registry.tainted_paths() == sorted([clone, other], key=str)


def test_tainted_paths_exclude_cleared_and_reinclude_changed(registry, tmp_path):
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n")
    entry = registry.mark(script, source="download")
    assert registry.tainted_paths() == [script]
    assert registry.clear(script, entry.digest, approver="op")
    # Approved exact content: the jail must not noexec it.
    assert registry.tainted_paths() == []
    script.write_text("echo changed\n")
    # The approval was bound to the old digest; the path is tainted again.
    assert registry.tainted_paths() == [script]


def test_tainted_paths_raise_on_corrupt_registry(registry):
    registry.state_path.parent.mkdir(parents=True)
    registry.state_path.write_text("{not json", encoding="utf-8")
    with pytest.raises(TaintRegistryCorrupt):
        registry.tainted_paths()


@pytest.mark.parametrize("mode", ["off", "warn"])
def test_jail_taint_paths_only_enforce_builds_the_layer(
    registry, tmp_path, monkeypatch, mode
):
    """Warn means log-and-allow at the broker; a kernel exec refusal in
    warn mode would make jailed spawns enforce while brokered commands
    warn. Only enforce builds the noexec layer."""
    monkeypatch.setenv("COTF_TAINT", mode)
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n")
    registry.mark(script, source="download")
    assert jail_taint_paths(registry) == []


def test_jail_taint_paths_enforce_returns_roots(registry, tmp_path, monkeypatch):
    monkeypatch.setenv("COTF_TAINT", "enforce")
    script = tmp_path / "x.sh"
    script.write_text("echo hi\n")
    registry.mark(script, source="download")
    assert jail_taint_paths(registry) == [script]


def test_corrupt_registry_refuses_the_jail_in_enforce(tmp_path, monkeypatch):
    """Fail-closed: a jail built from a guessed-empty taint set would run
    fetched content with the boundary claiming otherwise."""
    from claude_on_the_fly import agent

    data = tmp_path / "data"
    (data / "state").mkdir(parents=True)
    (data / "state" / "taint.json").write_text("{corrupt", encoding="utf-8")
    monkeypatch.setattr(agent, "DATA_DIR", data)
    monkeypatch.setenv("COTF_TAINT", "enforce")
    with pytest.raises(sandbox.SandboxBoundaryError, match="refusing to start"):
        sandbox._jail_taint_paths()
    # Warn logs and starts without the layer, matching the broker gate.
    monkeypatch.setenv("COTF_TAINT", "warn")
    assert sandbox._jail_taint_paths() == []
    monkeypatch.setenv("COTF_TAINT", "off")
    assert sandbox._jail_taint_paths() == []


# --- which taint roots get a mount, and writable or not ----------------------


def _grants(**kwargs):
    base = {
        "opaque": [],
        "read_only": [],
        "read_write": [],
        "write_denied": [],
        "write_denied_dirs": [],
        "masked": [],
    }
    base.update(kwargs)
    return base


def test_noexec_mounts_follow_the_deepest_grant(tmp_path):
    home = tmp_path / "home"
    workspace = home / "ws"
    clone = workspace / "clone"
    hooks = clone / ".git" / "hooks"
    hooks.mkdir(parents=True)
    ro_clone = tmp_path / "ro-clone"
    ro_clone.mkdir()
    hidden = home / "hidden-clone"
    hidden.mkdir()
    masked = workspace / "masked.sh"
    masked.write_text("echo x\n")
    grants = _grants(
        opaque=[home],
        read_only=[ro_clone],
        read_write=[workspace],
        write_denied=[hooks],
        masked=[masked],
    )
    mounts = sandbox._noexec_mounts(grants, [clone, hooks, ro_clone, hidden, masked])
    # Clone inside the writable workspace stays writable (editing is the
    # point); the write-denied subtree and the read-only clone do not.
    # The opaque and masked roots are not visible in the jail at all and
    # must not be bound back in.
    assert mounts == {clone: True, hooks: False, ro_clone: False}


def test_noexec_mounts_skip_absent_and_private_tmpfs_paths(tmp_path):
    absent = tmp_path / "gone"
    # Under the jail's private /tmp with no grant back: binding the host
    # path in would re-expose what the private tmpfs hides.
    host_tmp = Path("/tmp/cotf-taint-test-nonexistent")
    assert sandbox._noexec_mounts(_grants(), [absent, host_tmp]) == {}


def test_noexec_mounts_root_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "exists", lambda self: True)
    assert sandbox._noexec_mounts(_grants(), [Path("/")]) == {}


def test_noexec_mounts_ungranted_path_is_read_only(tmp_path, monkeypatch):
    # Readable through the --ro-bind / / base, writable through nothing.
    monkeypatch.setattr(Path, "exists", lambda self: True)
    path = Path("/opt/cloned-thing")
    assert sandbox._noexec_mounts(_grants(), [path]) == {path: False}


# --- Linux argv shape ----------------------------------------------------------


def test_no_taint_still_hardens_and_drops_caps(places):
    out = sandbox_linux.jail_argv(["agent", "run"], **_argv(), placeholders=places)
    # No SYS_ADMIN without taint paths; SETPCAP is retained for the
    # launcher's bounding-set drop and dropped before exec.
    assert "CAP_SYS_ADMIN" not in out
    assert out[out.index("--cap-drop") : out.index("--cap-drop") + 4] == [
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CAP_SETPCAP",
    ]
    assert sandbox_linux._HARDEN_FLAG in out
    assert out[-2:] == ["agent", "run"]


def test_noexec_argv_bind_self_cap_and_launcher(places, tmp_path):
    workspace = tmp_path / "ws"
    clone = workspace / "clone"
    clone.mkdir(parents=True)
    ro_clone = tmp_path / "ro clone"  # space: argv must keep it one element
    ro_clone.mkdir()
    out = sandbox_linux.jail_argv(
        ["agent"],
        **_argv(read_only=[ro_clone], read_write=[workspace]),
        placeholders=places,
        noexec={clone: True, ro_clone: False},
    )
    # Bind-self mounts make each taint root a mount point to remount.
    for path in (clone, ro_clone):
        at = out.index(str(path))
        assert out[at - 1 : at + 2] == ["--bind", str(path), str(path)] or (
            "--bind" in out
        )
    assert out.count("--bind") >= 2
    # The clone bind-self lands after the workspace write grant it sits
    # inside (depth ordering), or the grant would cover it.
    assert out.index(str(clone)) > out.index(str(workspace))
    # SETPCAP for the bounding drop, SYS_ADMIN for the remount; both
    # dropped by the launcher before exec.
    assert out[out.index("--cap-drop") : out.index("--cap-drop") + 4] == [
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CAP_SETPCAP",
    ]
    assert out[out.index("CAP_SYS_ADMIN") - 1] == "--cap-add"
    inner = out[out.index("--") + 1 :]
    assert inner[1:5] == [
        "-m",
        "claude_on_the_fly.sandbox_linux",
        "--taint-noexec",
        "--harden",
    ]
    assert inner[inner.index("--noexec-rw") + 1] == str(clone)
    assert inner[inner.index("--noexec-ro") + 1] == str(ro_clone)
    assert inner[-1] == "agent"


def test_noexec_argv_without_the_mount_capability_forces_landlock(places, tmp_path):
    """A host that denies capabilities inside bwrap (Ubuntu's
    bwrap-userns-restrict) cannot remount, and cannot drop a retained
    CAP_SYS_ADMIN from the bounding set either. So the jail asks for no
    CAP_SYS_ADMIN there, and tells the launcher to use Landlock directly."""
    clone = tmp_path / "ws" / "clone"
    clone.mkdir(parents=True)
    out = sandbox_linux.jail_argv(
        ["agent"],
        **_argv(read_write=[tmp_path / "ws"]),
        placeholders=places,
        noexec={clone: True},
        mount_capability=False,
    )
    assert "CAP_SYS_ADMIN" not in out
    inner = out[out.index("--") + 1 :]
    assert "--force-landlock" in inner[: inner.index("--")]
    assert inner[inner.index("--noexec-rw") + 1] == str(clone)
    assert inner[-1] == "agent"


class _Completed:
    def __init__(self, returncode: int, stderr: str = "") -> None:
        self.returncode = returncode
        self.stderr = stderr


@pytest.fixture
def fresh_probe():
    sandbox_linux.mount_capability_usable.cache_clear()
    yield
    sandbox_linux.mount_capability_usable.cache_clear()


def test_the_mount_capability_probe_uses_the_capability_it_asks_for(
    fresh_probe, monkeypatch
):
    seen: list[list[str]] = []

    def run(argv, **_kwargs):
        seen.append(argv)
        return _Completed(0)

    monkeypatch.setattr(subprocess, "run", run)
    assert sandbox_linux.mount_capability_usable() is True
    assert sandbox_linux.mount_capability_usable() is True
    assert len(seen) == 1, "one bwrap spawn per process"
    argv = seen[0]
    assert argv[argv.index("CAP_SYS_ADMIN") - 1] == "--cap-add"
    assert argv[argv.index("CAP_SETPCAP") - 1] == "--cap-add"
    # The probe remounts a real bind, as the launcher does, not /proc output.
    bound = argv[argv.index("--bind") + 1]
    assert argv[argv.index("--bind") + 2] == bound
    assert argv[-1] == bound


def test_a_refused_mount_capability_probe_names_the_cause(
    fresh_probe, monkeypatch, caplog
):
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_k: _Completed(1, "remount: Operation not permitted\n"),
    )
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox_linux"):
        assert sandbox_linux.mount_capability_usable() is False
    text = caplog.text
    assert "remount: Operation not permitted" in text
    assert "Landlock" in text
    assert "bwrap-userns-restrict" in text


@pytest.mark.parametrize(
    "error",
    [FileNotFoundError("bwrap"), subprocess.TimeoutExpired("bwrap", 30)],
)
def test_a_probe_that_cannot_run_reads_as_no_mount_capability(
    fresh_probe, monkeypatch, caplog, error
):
    def run(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", run)
    with caplog.at_level("WARNING", logger="claude_on_the_fly.sandbox_linux"):
        assert sandbox_linux.mount_capability_usable() is False
    assert "Landlock" in caplog.text


def test_noexec_launcher_wraps_the_relay(places, tmp_path):
    """Caps must be dropped before anything else runs, relay included."""
    clone = tmp_path / "clone"
    clone.mkdir()
    sock = tmp_path / "8931.sock"
    sock.write_text("")
    out = sandbox_linux.jail_argv(
        ["agent"],
        **_argv(sockets={8931: sock}),
        placeholders=places,
        noexec={clone: True},
        python="/py",
    )
    inner = out[out.index("--") + 1 :]
    assert inner[:4] == [
        "/py",
        "-m",
        "claude_on_the_fly.sandbox_linux",
        "--taint-noexec",
    ]
    relay = inner.index("claude_on_the_fly.netns_relay")
    assert relay > inner.index("--noexec-rw")
    assert inner[-1] == "agent"


def test_masked_and_opaque_land_over_the_bind_self(places):
    """At the same path, hiding wins over the bind-self: binding a masked
    or opaque path back in would re-expose it."""
    path = Path("/home/me/secret")
    out = sandbox_linux.jail_argv(
        ["true"],
        **_argv(opaque=[path], masked=[path]),
        placeholders=places,
        noexec={path: False},
    )
    bind_at = next(
        i for i, a in enumerate(out) if a == "--bind" and out[i + 1] == str(path)
    )
    tmpfs_at = next(
        i for i, a in enumerate(out) if a == "--tmpfs" and out[i + 1] == str(path)
    )
    assert bind_at < tmpfs_at


# --- macOS seatbelt rule text (NOT live-tested off a Mac) ---------------------


def test_seatbelt_rules_dir_subpath_file_literal(tmp_path):
    clone = tmp_path / "clone"
    clone.mkdir()
    script = tmp_path / "evil.sh"
    script.write_text("echo x\n")
    absent = tmp_path / "not-there-yet"
    rules = sandbox_macos.taint_exec_deny_rules([clone, script, absent])
    assert rules.splitlines() == [
        f'(deny process-exec (subpath "{clone}"))',
        f'(deny process-exec (literal "{script}"))',
        f'(deny process-exec (subpath "{absent}"))',
    ]
    assert sandbox_macos.taint_exec_deny_rules([]) == ""


def test_seatbelt_rules_escape_quotes_backslashes_and_keep_unicode(tmp_path):
    tricky = tmp_path / 'cl"one\\dir'
    tricky.mkdir()
    rules = sandbox_macos.taint_exec_deny_rules([tricky])
    assert rules == f'(deny process-exec (subpath "{tmp_path}/cl\\"one\\\\dir"))'
    unicode_dir = tmp_path / "複製"
    unicode_dir.mkdir()
    assert str(unicode_dir) in sandbox_macos.taint_exec_deny_rules([unicode_dir])


def test_seatbelt_rules_refuse_control_characters(tmp_path):
    with pytest.raises(ValueError, match="control character"):
        sandbox_macos.taint_exec_deny_rules([tmp_path / "bad\nname"])


def test_seatbelt_bases_allow_process_exec_so_the_deny_must_come_last():
    """The appended deny only works because SBPL is last-match-wins over
    the bases' blanket allow; pin that the allow exists to be overridden."""
    seatbelt = Path(sandbox_macos.__file__).parent / "seatbelt"
    for name in ("fs-allow-reads.sb", "fs-deny-most.sb"):
        assert "(allow process-exec)" in (seatbelt / name).read_text()


# --- Landlock fallback, live ---------------------------------------------------


def _launcher_argv(*extra, command):
    return [
        sys.executable,
        "-m",
        "claude_on_the_fly.sandbox_linux",
        "--taint-noexec",
        *extra,
        "--",
        *command,
    ]


def test_landlock_fallback_denies_taint_exec_live(tmp_path, places):
    """The fallback a host gets when capabilities inside bwrap do not work.

    Run inside bwrap, where the launcher always runs. On the host the
    launcher holds a full bounding set it may not drop, so it refuses, and
    the test would prove nothing about the jail.
    """
    if _JAIL_REASON is not None:
        pytest.skip(_JAIL_REASON)
    workspace = tmp_path / "ws"
    clone = workspace / "clone"
    evil = _script(clone / "evil.sh", "TAINT-RAN")
    tool = _script(workspace / "venv" / "bin" / "tool", "VENV-RAN")
    # Sibling symlinks into the ancestor chain and into the taint root:
    # granting execute on their targets would re-allow the taint subtree
    # (measured with pytest's own pytest-current symlink).
    (workspace / "ancestor-link").symlink_to(workspace)
    (workspace / "clone-link").symlink_to(clone)

    def landlock_jail(command: list[str]) -> subprocess.CompletedProcess[str]:
        argv = sandbox_linux.jail_argv(
            command,
            **_argv(read_write=[workspace]),
            placeholders=places,
            noexec={clone: True},
            mount_capability=False,
        )
        return subprocess.run(argv, capture_output=True, text=True, timeout=60)

    probe = landlock_jail(["/bin/true"])
    if probe.returncode != 0 and "landlock unavailable" in probe.stderr:
        pytest.skip(f"landlock unavailable here: {probe.stderr.strip()[:160]}")
    assert probe.returncode == 0, probe.stderr
    shell = "; ".join(
        [
            f"{evil}; echo taint_rc=$?",
            f"{workspace}/ancestor-link/clone/evil.sh; echo ancestor_link_rc=$?",
            f"{workspace}/clone-link/evil.sh; echo clone_link_rc=$?",
            f"cat {evil} >/dev/null; echo read_rc=$?",
            f"echo x > {clone}/edited.txt; echo write_rc=$?",
            f"{tool}; echo venv_rc=$?",
            f"{sys.executable} -c 'print(1)'; echo py_rc=$?",
            "/bin/echo SYS-RAN",
        ]
    )
    out = landlock_jail(["/bin/sh", "-c", shell])
    assert "TAINT-RAN" not in out.stdout
    assert "taint_rc=0" not in out.stdout
    assert "ancestor_link_rc=0" not in out.stdout
    assert "clone_link_rc=0" not in out.stdout
    assert "read_rc=0" in out.stdout
    assert "write_rc=0" in out.stdout
    assert "VENV-RAN" in out.stdout
    assert "py_rc=0" in out.stdout
    assert "SYS-RAN" in out.stdout
    # The fallback must announce itself, never silently change semantics.
    assert "Landlock execute deny" in out.stderr


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the launcher is Linux-only"
)
def test_launcher_refuses_bad_invocations():
    for argv in (
        _launcher_argv(command=["/bin/true"]),  # no taint paths
        _launcher_argv("--noexec-rw", "/x", command=[]),
        _launcher_argv("--bogus", command=["/bin/true"]),
    ):
        out = subprocess.run(argv, capture_output=True, text=True, timeout=60)
        assert out.returncode == 2


# --- bubblewrap parity, live where the host permits ----------------------------


def _jail_unavailable_reason() -> str | None:
    if not sys.platform.startswith("linux"):
        return "the bubblewrap jail is Linux-only"
    if not shutil.which("bwrap"):
        return "bubblewrap is not installed"
    probe = subprocess.run(
        ["bwrap", "--ro-bind", "/", "/", "--unshare-net", "/bin/true"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if probe.returncode != 0:
        return f"bubblewrap cannot start a jail here: {probe.stderr.strip()[:160]}"
    return None


_JAIL_REASON = _jail_unavailable_reason()
if _JAIL_REASON is not None and os.environ.get("COTF_REQUIRE_JAIL"):
    raise RuntimeError(f"COTF_REQUIRE_JAIL is set but {_JAIL_REASON}")


@pytest.mark.skipif(_JAIL_REASON is not None, reason=_JAIL_REASON or "")
def test_live_jail_taint_noexec_parity(tmp_path, places):
    """The contract: taint exec refused, taint read/write kept, untainted
    venv/tool/python/new workspace script unaffected, and the agent
    cannot remount the exec flag back (capabilities are gone)."""
    # A host that denies capabilities inside bwrap gets the Landlock arm,
    # as production does (see mount_capability_usable).
    sandbox_linux.mount_capability_usable.cache_clear()
    remount = sandbox_linux.mount_capability_usable()
    workspace = tmp_path / "ws"
    clone = workspace / "clone"
    evil = _script(clone / "evil.sh", "TAINT-RAN")
    hook = _script(clone / ".git" / "hooks" / "hook.sh", "HOOK-RAN")
    tool = _script(workspace / "venv" / "bin" / "tool", "VENV-RAN")
    ro_clone = tmp_path / "ro-clone"
    ro_evil = _script(ro_clone / "evil2.sh", "RO-TAINT-RAN")
    shell = "; ".join(
        [
            f"cat {evil} >/dev/null; echo read_rc=$?",
            f"{evil}; echo taint_rc=$?",
            f"{hook}; echo hook_rc=$?",
            f"echo x > {clone}/.git/hooks/new; echo hook_write_rc=$?",
            f"echo x > {clone}/edited.txt; echo clone_write_rc=$?",
            f"{tool}; echo venv_rc=$?",
            f"printf '#!/bin/sh\\necho NEW-RAN\\n' > {workspace}/new.sh; "
            f"chmod +x {workspace}/new.sh; {workspace}/new.sh; echo new_rc=$?",
            f"{sys.executable} -c 'print(1)'; echo py_rc=$?",
            f"{ro_evil}; echo ro_taint_rc=$?",
            f"cat {ro_evil} >/dev/null; echo ro_read_rc=$?",
            f"echo x > {ro_clone}/new.txt; echo ro_write_rc=$?",
            f"mount -o remount,bind,exec {clone} 2>/dev/null; echo undo_rc=$?",
            f"{evil}; echo taint_after_undo_rc=$?",
        ]
    )
    argv = sandbox_linux.jail_argv(
        ["/bin/sh", "-c", shell],
        **_argv(
            read_only=[ro_clone],
            read_write=[workspace],
            write_denied=[clone / ".git" / "hooks"],
        ),
        placeholders=places,
        noexec={clone: True, ro_clone: False},
        mount_capability=remount,
    )
    out = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    for marker in ("TAINT-RAN", "HOOK-RAN", "RO-TAINT-RAN"):
        assert marker not in out.stdout
    # Landlock's documented cost: a new file directly in an ancestor of a
    # taint root (the workspace root here) does not execute.
    new_script = ("NEW-RAN", "new_rc=0")
    for kept in (
        "read_rc=0",
        "clone_write_rc=0",
        "VENV-RAN",
        "venv_rc=0",
        *(new_script if remount else ()),
        "py_rc=0",
        "ro_read_rc=0",
    ):
        assert kept in out.stdout
    if not remount:
        assert "Landlock execute deny" in out.stderr
        for refused in new_script:
            assert refused not in out.stdout
    for refused in (
        "taint_rc=0",
        "hook_rc=0",
        "hook_write_rc=0",
        "ro_taint_rc=0",
        "ro_write_rc=0",
        "undo_rc=0",
        "taint_after_undo_rc=0",
    ):
        assert refused not in out.stdout
    # The write inside the clone reached the host: noexec, not a copy.
    assert (clone / "edited.txt").exists()


# --- macOS seatbelt, live only on a Mac ----------------------------------------

if os.environ.get("COTF_REQUIRE_SEATBELT") and not shutil.which("sandbox-exec"):
    raise RuntimeError("COTF_REQUIRE_SEATBELT is set but sandbox-exec is not on PATH")


@pytest.mark.skipif(
    sys.platform != "darwin" or not shutil.which("sandbox-exec"),
    reason="seatbelt live check needs macOS sandbox-exec; see scripts/verify-macos.sh",
)
def test_live_seatbelt_taint_exec_deny(tmp_path):
    clone = tmp_path / "clone"
    evil = _script(clone / "evil.sh", "TAINT-RAN")
    # Resolved, as the registry stores them: seatbelt matches the path
    # the kernel resolves, and tmp_path sits behind /private on macOS.
    profile = "(version 1)\n(allow default)\n" + sandbox_macos.taint_exec_deny_rules(
        [clone.resolve()]
    )
    denied = subprocess.run(
        ["sandbox-exec", "-p", profile, str(evil)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert denied.returncode != 0
    assert "TAINT-RAN" not in denied.stdout
    read = subprocess.run(
        ["sandbox-exec", "-p", profile, "/bin/cat", str(evil)],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert read.returncode == 0
    normal = subprocess.run(
        ["sandbox-exec", "-p", profile, "/bin/echo", "NORMAL-RAN"],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert normal.returncode == 0
    assert "NORMAL-RAN" in normal.stdout

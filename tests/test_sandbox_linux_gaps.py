"""sandbox_linux: the in-jail launcher, and the filesystem refusals around it.

The launcher is the code that runs inside the namespace right before the agent
is exec'd: noexec remount, Landlock fallback, rlimits, seccomp, capability drop.
It only does anything on Linux, so these tests drive it on any host through a
fake libc and assert the security outcomes: which flags the remount asks for,
which grants Landlock receives, in which order the hardening runs, and that every
failure path refuses to exec the agent rather than running it half-jailed.
"""

from __future__ import annotations

import builtins
import ctypes
import errno
import os
import resource
import struct
from pathlib import Path
from typing import Any

import pytest

from claude_on_the_fly import sandbox_linux


class FakeLibc:
    """Records every call; results are set per test."""

    def __init__(self, order: list[str] | None = None):
        self.order = order if order is not None else []
        self.mount_calls: list[tuple] = []
        self.mount_result = 0
        self.prctl_calls: list[tuple] = []
        self.prctl_results: dict[int, int] = {}
        self.capset_result = 0
        self.syscalls: list[tuple] = []
        self.abi = 3
        self.ruleset_fd = -1
        self.add_rule_result = 0
        self.restrict_result = 0
        self.seccomp_blob: bytes | None = None
        self.seccomp_fprog_len: int | None = None

    def mount(self, *args):
        self.order.append("mount")
        self.mount_calls.append(args)
        return self.mount_result

    def prctl(self, option, *args):
        self.order.append(f"prctl:{option}")
        self.prctl_calls.append((option, *args))
        if option == 22:
            fprog = args[1]._obj
            self.seccomp_fprog_len = fprog.len
            self.seccomp_blob = ctypes.string_at(fprog.filter, fprog.len * 8)
        return self.prctl_results.get(option, 0)

    def capset(self, *_args):
        self.order.append("capset")
        return self.capset_result

    def syscall(self, number, *args):
        self.syscalls.append((number, *args))
        if number == sandbox_linux._SYS_LANDLOCK_CREATE_RULESET:
            return self.abi if args[0] is None else self.ruleset_fd
        if number == sandbox_linux._SYS_LANDLOCK_ADD_RULE:
            return self.add_rule_result
        return self.restrict_result


@pytest.fixture
def libc(monkeypatch) -> FakeLibc:
    fake = FakeLibc()
    monkeypatch.setattr(sandbox_linux, "_libc", lambda: fake)
    return fake


@pytest.fixture
def last_errno(monkeypatch):
    """ctypes.get_errno is thread-local state the fake libc never sets."""
    value = {"errno": errno.EPERM}
    monkeypatch.setattr(ctypes, "get_errno", lambda: value["errno"])
    return value


# --- the libc handle ---------------------------------------------------------


def test_libc_is_the_process_libc_and_tracks_errno():
    """`use_errno=True` is what lets the launcher report *why* a syscall failed;
    without it every failure message would carry a stale errno."""
    lib = sandbox_linux._libc()
    assert lib.getpid() == os.getpid()
    lib.close(-1)
    assert ctypes.get_errno() == errno.EBADF


# --- grant identities --------------------------------------------------------


def test_a_dangling_symlink_has_no_resolved_identity(tmp_path):
    """Swapping a grant for a link to a path that does not exist yet is still a
    change: the link text is recorded, and the resolved half stays None."""
    link = tmp_path / "grant"
    link.symlink_to(tmp_path / "missing")
    identity = sandbox_linux.grant_identity(link)
    assert identity is not None
    _lstat, link_target, resolved = identity
    assert link_target == str(tmp_path / "missing")
    assert resolved is None


def test_an_unreadable_link_target_is_recorded_as_empty(tmp_path, monkeypatch):
    link = tmp_path / "grant"
    link.symlink_to(tmp_path)

    def refuse(_path):
        raise OSError(errno.EACCES, "denied")

    monkeypatch.setattr(os, "readlink", refuse)
    identity = sandbox_linux.grant_identity(link)
    assert identity is not None
    assert identity[1] == ""
    # The resolved identity is still taken, so a repoint is still detected.
    assert identity[2] is not None


# --- write-deny materialisation: refusals ------------------------------------


@pytest.fixture
def places(tmp_path):
    return sandbox_linux.prepare_placeholders(tmp_path / "jail")


def test_a_regular_file_in_the_parent_chain_refuses_the_deny(tmp_path, places):
    """`ws/.vscode` is a file, so `ws/.vscode/tasks.json` cannot be mounted over.
    Creating around it would drop the deny silently; the spawn refuses."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".vscode").write_text("not a directory")
    with pytest.raises(ValueError, match="traverses the non-directory"):
        sandbox_linux.ensure_write_deny_targets(
            [workspace / ".vscode" / "tasks.json"], places
        )
    assert (workspace / ".vscode").read_text() == "not a directory"


def test_a_target_that_appears_after_the_check_is_left_alone(
    tmp_path, places, monkeypatch
):
    """The deny target is checked twice. If something creates it in between, the
    placeholder must not be written over the new file."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / ".mcp.json"
    target.write_text('{"real": true}')
    real_exists = Path.exists
    answers = iter([False, True])

    def flaky(self, **kwargs):
        if self == target:
            return next(answers)
        return real_exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", flaky)
    assert sandbox_linux.ensure_write_deny_targets([target], places) == []
    assert target.read_text() == '{"real": true}'


def test_a_directory_target_replaced_by_a_file_refuses(tmp_path, places, monkeypatch):
    """The directory deny is created with mkdir, never exist_ok: if the name is
    already taken by something that is not a real directory, it is a swap."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / ".vscode"
    target.write_text("planted")
    real_exists = Path.exists

    def blind(self, **kwargs):
        return False if self == target else real_exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", blind)
    with pytest.raises(ValueError, match="was replaced during materialisation"):
        sandbox_linux.ensure_write_deny_targets([target], places, [target])
    assert target.read_text() == "planted"


def test_a_real_directory_target_that_raced_in_is_accepted(
    tmp_path, places, monkeypatch
):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / ".vscode"
    target.mkdir()
    real_exists = Path.exists

    def blind(self, **kwargs):
        return False if self == target else real_exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", blind)
    made = sandbox_linux.ensure_write_deny_targets([target], places, [target])
    assert made == [target]
    assert target.is_dir()


# --- capability status -------------------------------------------------------


def test_status_lines_that_are_not_capability_sets_are_ignored():
    status = (
        "Name:\tpython\n"
        "no separator on this line\n"
        "CapInh:\t0000000000000000\n"
        "CapPrm:\t0000000000000000\n"
        "CapEff:\t0000000000000000\n"
        "CapBnd:\t0000000000000100\n"
        "CapAmb:\t0000000000000000\n"
        "NoNewPrivs:\t1\n"
    )
    assert sandbox_linux._capability_status_error(status) is None


def test_a_residual_capability_is_named_in_the_error():
    error = sandbox_linux._capability_status_error(
        "Name:\tx\nCapEff:\t0000000000200000\n"
    )
    assert error == "CapEff is not empty after the drop (CapEff:\t0000000000200000)"


# --- /proc/self/mountinfo ----------------------------------------------------


def test_mount_points_decode_escapes_and_writability(tmp_path, monkeypatch):
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "36 35 98:0 / /ws rw,relatime shared:1 - ext4 /dev/sda rw\n"
        "37 36 98:1 / /ws/read\\040only ro,relatime - ext4 /dev/sdb ro\n"
        "short line\n"
        "38 36 98:2 / /ws/back\\134slash rw - tmpfs tmpfs rw\n"
    )
    real_open = builtins.open

    def fake_open(path, *args, **kwargs):
        if path == "/proc/self/mountinfo":
            path = mountinfo
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", fake_open)
    assert sandbox_linux._mount_points() == {
        "/ws": True,
        "/ws/read only": False,
        "/ws/back\\slash": True,
    }


# --- noexec remount ----------------------------------------------------------

_BASE = (
    sandbox_linux._MS_BIND
    | sandbox_linux._MS_REMOUNT
    | sandbox_linux._MS_NOEXEC
    | sandbox_linux._MS_NOSUID
    | sandbox_linux._MS_NODEV
)


class _Statvfs:
    def __init__(self, flag: int):
        self.f_flag = flag


def _statvfs(flags: dict[str, int | Exception], monkeypatch):
    def fake(point):
        value = flags[point]
        if isinstance(value, Exception):
            raise value
        return _Statvfs(value)

    monkeypatch.setattr(os, "statvfs", fake)


def test_every_mount_under_a_taint_root_is_remounted_noexec(
    libc, monkeypatch, last_errno
):
    """A grant bind-mounted inside a tainted clone is its own mount with its own
    exec flag. Each mount keeps its own ro/rw; a read-only submount must not come
    back writable, and a sibling that merely shares the prefix is not touched."""
    monkeypatch.setattr(
        sandbox_linux,
        "_mount_points",
        lambda: {"/ws": True, "/ws/hooks": False, "/ws2": True, "/other": True},
    )
    noexec = sandbox_linux._MS_NOEXEC
    _statvfs(
        {"/ws": noexec, "/ws/hooks": noexec | sandbox_linux._MS_RDONLY}, monkeypatch
    )
    assert sandbox_linux._remount_noexec([("/ws", True)]) == []
    assert [call[1] for call in libc.mount_calls] == [b"/ws", b"/ws/hooks"]
    flags = [call[3].value for call in libc.mount_calls]
    assert flags == [_BASE, _BASE | sandbox_linux._MS_RDONLY]


def test_the_policy_decides_the_root_mounts_writability(libc, monkeypatch):
    """bwrap's bind-self of the root is read-write even where the policy says
    read-only, so the root takes the policy and only submounts take their own."""
    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/ro": True})
    _statvfs({"/ro": sandbox_linux._MS_NOEXEC | sandbox_linux._MS_RDONLY}, monkeypatch)
    assert sandbox_linux._remount_noexec([("/ro", False)]) == []
    assert libc.mount_calls[0][3].value == _BASE | sandbox_linux._MS_RDONLY

    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/rw": False})
    _statvfs({"/rw": sandbox_linux._MS_NOEXEC}, monkeypatch)
    libc.mount_calls.clear()
    assert sandbox_linux._remount_noexec([("/rw", True)]) == []
    assert libc.mount_calls[0][3].value == _BASE


def test_an_unreadable_mountinfo_is_a_failure_not_a_pass(libc, monkeypatch):
    def broken():
        raise OSError(errno.ENOENT, "no mountinfo")

    monkeypatch.setattr(sandbox_linux, "_mount_points", broken)
    failures = sandbox_linux._remount_noexec([("/ws", True)])
    assert len(failures) == 1
    assert failures[0].startswith("cannot read /proc/self/mountinfo")
    assert libc.mount_calls == []


def test_a_taint_root_that_is_not_a_mount_is_reported(libc, monkeypatch):
    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/other": True})
    failures = sandbox_linux._remount_noexec([("/ws", True)])
    assert failures == ["/ws is not a mount point inside the jail"]
    assert libc.mount_calls == []


def test_a_refused_remount_is_reported_and_the_rest_still_run(
    libc, monkeypatch, last_errno
):
    monkeypatch.setattr(
        sandbox_linux, "_mount_points", lambda: {"/ws": True, "/ws/sub": True}
    )
    libc.mount_result = -1
    failures = sandbox_linux._remount_noexec([("/ws", True)])
    assert failures == [
        "remount noexec /ws: Operation not permitted (errno 1)",
        "remount noexec /ws/sub: Operation not permitted (errno 1)",
    ]


def test_a_remount_that_cannot_be_verified_is_a_failure(libc, monkeypatch):
    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/ws": True})
    _statvfs({"/ws": OSError(errno.EIO, "gone")}, monkeypatch)
    failures = sandbox_linux._remount_noexec([("/ws", True)])
    assert len(failures) == 1
    assert failures[0].startswith("statvfs /ws after remount:")


def test_a_remount_that_reports_success_but_leaves_exec_open_is_a_failure(
    libc, monkeypatch
):
    """The silent-degrade shape: mount(2) returned 0 and nothing changed."""
    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/ws": True})
    _statvfs({"/ws": 0}, monkeypatch)
    assert sandbox_linux._remount_noexec([("/ws", True)]) == [
        "/ws still exec-allowed after remount"
    ]


def test_a_read_only_remount_that_leaves_the_mount_writable_is_a_failure(
    libc, monkeypatch
):
    monkeypatch.setattr(sandbox_linux, "_mount_points", lambda: {"/ws": True})
    _statvfs({"/ws": sandbox_linux._MS_NOEXEC}, monkeypatch)
    assert sandbox_linux._remount_noexec([("/ws", False)]) == [
        "/ws still writable after read-only remount"
    ]


# --- Landlock fallback -------------------------------------------------------


@pytest.fixture
def landlock_tree(tmp_path, monkeypatch):
    """tmp/a/{taint,sibling,vanished}, tmp/other: the taint root sits two levels
    down, so the grants are the siblings along its ancestor chain.

    Listing is confined to the tree (the real ancestors above it are somebody
    else's machine), and `os.open` is wrapped, not replaced: it records the
    flags each grant was opened with and can simulate a vanished entry."""
    (tmp_path / "a" / "taint").mkdir(parents=True)
    (tmp_path / "a" / "sibling").mkdir()
    (tmp_path / "a" / "vanished").mkdir()
    (tmp_path / "other").mkdir()
    real_listdir = os.listdir
    real_open = os.open
    opened: dict[str, int] = {}

    def listdir(path="."):
        if str(path) == str(tmp_path) or str(path).startswith(str(tmp_path) + "/"):
            return real_listdir(path)
        return []

    def opener(path, flags, *args, **kwargs):
        text = str(path)
        if text.startswith(str(tmp_path) + "/"):
            opened[text] = flags
            if text.endswith("/vanished"):
                raise FileNotFoundError(errno.ENOENT, "vanished", text)
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "listdir", listdir)
    monkeypatch.setattr(os, "open", opener)
    return tmp_path, opened


def _ruleset_fd(libc: FakeLibc) -> None:
    libc.ruleset_fd = os.open(os.devnull, os.O_RDONLY)


def _is_open(fd: int) -> bool:
    try:
        os.fstat(fd)
    except OSError:
        return False
    return True


def test_landlock_grants_execute_on_every_sibling_along_the_taint_path(
    libc, landlock_tree
):
    root, opened = landlock_tree
    _ruleset_fd(libc)
    ruleset = libc.ruleset_fd
    rules: list[Any] = []
    original = libc.syscall

    def syscall(number, *args):
        if number == sandbox_linux._SYS_LANDLOCK_ADD_RULE:
            rules.append(args[2]._obj)
        return original(number, *args)

    libc.syscall = syscall
    assert (
        sandbox_linux._landlock_deny_execute([(str(root / "a" / "taint"), True)])
        is None
    )

    # Granted: the siblings of the taint root and of each ancestor. Not granted:
    # the taint root itself and the ancestors, which is the whole point.
    assert sorted(path for path in opened) == sorted(
        [
            str(root / "a" / "sibling"),
            str(root / "a" / "vanished"),
            str(root / "other"),
        ]
    )
    assert all(
        r.allowed_access == sandbox_linux._LANDLOCK_ACCESS_FS_EXECUTE for r in rules
    )
    assert len(rules) == 2  # the vanished entry never got a rule
    # The ruleset handles execute and nothing else: reads and writes are unchanged.
    create = [c for c in libc.syscalls if c[1] is not None]
    assert (
        create[0][1]._obj.handled_access_fs == sandbox_linux._LANDLOCK_ACCESS_FS_EXECUTE
    )
    assert libc.syscalls[-1][0] == sandbox_linux._SYS_LANDLOCK_RESTRICT_SELF
    assert libc.syscalls[-1][1] == ruleset
    assert not _is_open(ruleset)


def test_landlock_grants_are_opened_without_following_symlinks(libc, landlock_tree):
    """A sibling link to an ancestor of the taint root would otherwise grant
    execute on that inode and re-allow the tainted subtree by union."""
    root, opened = landlock_tree
    _ruleset_fd(libc)
    sandbox_linux._landlock_deny_execute([(str(root / "a" / "taint"), True)])
    assert opened
    for flags in opened.values():
        assert flags & os.O_NOFOLLOW
        assert flags & os.O_CLOEXEC


def test_landlock_skips_an_unlistable_ancestor(libc, landlock_tree, monkeypatch):
    """Nothing under an ancestor that cannot be listed can be granted, so execute
    there stays denied. The other ancestors are still processed."""
    root, opened = landlock_tree
    _ruleset_fd(libc)
    listing = os.listdir

    def listdir(path="."):
        if str(path) == str(root / "a"):
            raise PermissionError(errno.EACCES, "denied")
        return listing(path)

    monkeypatch.setattr(os, "listdir", listdir)
    assert (
        sandbox_linux._landlock_deny_execute([(str(root / "a" / "taint"), True)])
        is None
    )
    assert sorted(opened) == [str(root / "other")]


def test_landlock_reports_a_kernel_without_it(libc, last_errno):
    libc.abi = -1
    last_errno["errno"] = errno.ENOSYS
    error = sandbox_linux._landlock_deny_execute([("/ws", True)])
    assert error is not None
    assert error.startswith(
        f"landlock unavailable ({os.strerror(errno.ENOSYS)}, errno {errno.ENOSYS})"
    )
    assert "kernel 5.13+" in error
    assert [c[0] for c in libc.syscalls] == [sandbox_linux._SYS_LANDLOCK_CREATE_RULESET]


def test_landlock_reports_a_refused_ruleset(libc, last_errno):
    libc.ruleset_fd = -1
    assert (
        sandbox_linux._landlock_deny_execute([("/ws", True)])
        == "landlock_create_ruleset: Operation not permitted (errno 1)"
    )


def test_landlock_reports_a_refused_rule_and_closes_what_it_opened(
    libc, landlock_tree, last_errno
):
    root, _opened = landlock_tree
    _ruleset_fd(libc)
    ruleset = libc.ruleset_fd
    libc.add_rule_result = -1
    error = sandbox_linux._landlock_deny_execute([(str(root / "a" / "taint"), True)])
    assert error is not None
    assert error.startswith("landlock_add_rule ")
    assert error.endswith("Operation not permitted (errno 1)")
    assert not any(
        c[0] == sandbox_linux._SYS_LANDLOCK_RESTRICT_SELF for c in libc.syscalls
    )
    assert not _is_open(ruleset)


def test_landlock_reports_a_refused_restrict_self(libc, landlock_tree, last_errno):
    """An unenforced ruleset is no boundary: the failure must surface."""
    root, _opened = landlock_tree
    _ruleset_fd(libc)
    libc.restrict_result = -1
    assert (
        sandbox_linux._landlock_deny_execute([(str(root / "a" / "taint"), True)])
        == "landlock_restrict_self: Operation not permitted (errno 1)"
    )
    assert not _is_open(libc.ruleset_fd)


# --- capability drop ---------------------------------------------------------


@pytest.fixture
def proc_status(monkeypatch):
    """Serve /proc/self/status from a variable; anything else reads for real."""
    state: dict[str, object] = {"text": "CapEff:\t0000000000000000\n"}
    real = Path.read_text

    def read_text(self, *args, **kwargs):
        if str(self) == "/proc/self/status":
            if isinstance(state["text"], Exception):
                raise state["text"]
            return state["text"]
        return real(self, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_text)
    return state


def test_the_bounding_set_is_dropped_before_capset_clears_effective(libc, proc_status):
    """Order is load-bearing: PR_CAPBSET_DROP needs CAP_SETPCAP in the effective
    set, so capset first made every bounding drop fail with EPERM."""
    assert sandbox_linux._drop_capabilities() is None
    drops = [c for c in libc.prctl_calls if c[0] == sandbox_linux._PR_CAPBSET_DROP]
    assert [c[1] for c in drops] == list(range(64))
    assert libc.prctl_calls[-1][:3] == (
        sandbox_linux._PR_CAP_AMBIENT,
        sandbox_linux._PR_CAP_AMBIENT_CLEAR_ALL,
        0,
    )
    assert libc.order[-1] == "capset"
    assert libc.order.index("capset") > max(
        i for i, name in enumerate(libc.order) if name.startswith("prctl")
    )


def test_a_refused_capset_is_reported(libc, proc_status, last_errno):
    libc.capset_result = -1
    assert (
        sandbox_linux._drop_capabilities()
        == "capset: Operation not permitted (errno 1)"
    )


def test_an_unreadable_proc_status_means_the_drop_is_unverified(libc, proc_status):
    proc_status["text"] = OSError(errno.ENOENT, "no /proc")
    error = sandbox_linux._drop_capabilities()
    assert error is not None
    assert error.startswith("cannot verify capability drop:")


def test_a_capability_left_after_the_drop_is_refused(libc, proc_status):
    proc_status["text"] = "CapPrm:\t0000000000200000\n"
    error = sandbox_linux._drop_capabilities()
    assert error == "CapPrm is not empty after the drop (CapPrm:\t0000000000200000)"


# --- seccomp installation ----------------------------------------------------


def test_the_seccomp_program_is_handed_to_the_kernel_intact(libc):
    assert sandbox_linux._install_seccomp() is None
    option, mode, _fprog, *rest = libc.prctl_calls[0]
    assert (option, mode, rest) == (22, 2, [0, 0])  # PR_SET_SECCOMP, FILTER
    program = sandbox_linux.seccomp_program()
    assert libc.seccomp_fprog_len == len(program)
    assert libc.seccomp_blob == b"".join(
        struct.pack("HBBI", code, jt, jf, k) for code, jt, jf, k in program
    )


def test_a_refused_seccomp_install_is_reported(libc, last_errno):
    libc.prctl_results[22] = -1
    assert (
        sandbox_linux._install_seccomp()
        == "prctl(PR_SET_SECCOMP): Operation not permitted (errno 1)"
    )


# --- rlimits -----------------------------------------------------------------


@pytest.fixture
def rlimits(monkeypatch):
    """A scripted resource module: name -> (soft, hard); records every set."""
    inf = resource.RLIM_INFINITY
    table = {
        resource.RLIMIT_CORE: (inf, inf),
        resource.RLIMIT_NOFILE: (100, inf),
        resource.RLIMIT_NPROC: (1_000_000, 4096),
        resource.RLIMIT_FSIZE: (1024, 2048),
    }
    sets: list[tuple[int, tuple[int, int]]] = []
    monkeypatch.setattr(resource, "getrlimit", lambda which: table[which])
    monkeypatch.setattr(
        resource, "setrlimit", lambda which, pair: sets.append((which, pair))
    )
    return table, sets


def test_soft_limits_are_lowered_to_the_ceiling_and_the_hard_limit_is_never_raised(
    rlimits, monkeypatch
):
    table, sets = rlimits
    monkeypatch.setattr(
        sandbox_linux,
        "_RLIMIT_CAPS",
        {
            "RLIMIT_CORE": 0,
            "RLIMIT_NOFILE": 8192,
            "RLIMIT_NPROC": 8192,
            "RLIMIT_FSIZE": 8 * 1024**3,
        },
    )
    assert sandbox_linux._apply_rlimits() == []
    inf = resource.RLIM_INFINITY
    assert dict(sets) == {
        # No core dumps, whatever the old soft limit was.
        resource.RLIMIT_CORE: (0, inf),
        # Unlimited hard: the cap is the ceiling.
        # (soft 100 is already below it, so NOFILE is left alone.)
        # Hard 4096 below the cap: the ceiling is the hard limit.
        resource.RLIMIT_NPROC: (4096, 4096),
    }
    # Already below the ceiling: untouched.
    assert resource.RLIMIT_NOFILE not in dict(sets)
    assert resource.RLIMIT_FSIZE not in dict(sets)
    assert all(pair[1] == table[which][1] for which, pair in sets)


def test_an_unlimited_soft_limit_is_capped_even_when_the_hard_one_is_unlimited(
    rlimits, monkeypatch
):
    table, sets = rlimits
    inf = resource.RLIM_INFINITY
    table[resource.RLIMIT_NOFILE] = (inf, inf)
    monkeypatch.setattr(sandbox_linux, "_RLIMIT_CAPS", {"RLIMIT_NOFILE": 8192})
    assert sandbox_linux._apply_rlimits() == []
    assert sets == [(resource.RLIMIT_NOFILE, (8192, inf))]


def test_a_limit_the_platform_lacks_is_skipped(rlimits, monkeypatch):
    _table, sets = rlimits
    monkeypatch.setattr(sandbox_linux, "_RLIMIT_CAPS", {"RLIMIT_NOT_A_REAL_ONE": 1})
    assert sandbox_linux._apply_rlimits() == []
    assert sets == []


def test_a_limit_that_cannot_be_set_is_listed_and_the_rest_continue(
    rlimits, monkeypatch
):
    table, sets = rlimits
    inf = resource.RLIM_INFINITY

    def getrlimit(which):
        if which == resource.RLIMIT_CORE:
            raise OSError(errno.EPERM, "no")
        return table[which]

    def setrlimit(which, pair):
        if which == resource.RLIMIT_NPROC:
            raise ValueError("current limit exceeds maximum limit")
        sets.append((which, pair))

    table[resource.RLIMIT_NOFILE] = (inf, inf)
    monkeypatch.setattr(resource, "getrlimit", getrlimit)
    monkeypatch.setattr(resource, "setrlimit", setrlimit)
    monkeypatch.setattr(
        sandbox_linux,
        "_RLIMIT_CAPS",
        {"RLIMIT_CORE": 0, "RLIMIT_NPROC": 1, "RLIMIT_NOFILE": 8192},
    )
    failures = sandbox_linux._apply_rlimits()
    assert failures == [
        "RLIMIT_CORE: [Errno 1] no",
        "RLIMIT_NPROC: current limit exceeds maximum limit",
    ]
    assert sets == [(resource.RLIMIT_NOFILE, (8192, inf))]


# --- the launcher ------------------------------------------------------------


class Launcher:
    """Every collaborator of `_noexec_launcher`, recording one shared call order."""

    def __init__(self, monkeypatch, capsys):
        self.order: list[str] = []
        self.capsys = capsys
        self.libc = FakeLibc(self.order)
        self.remount_result: list[str] = []
        self.landlock_result: str | None = None
        self.rlimit_result: list[str] = []
        self.seccomp_result: str | None = None
        self.caps_result: str | None = None
        self.exec_error: OSError | None = None
        self.remount_args: list[list[tuple[str, bool]]] = []
        self.landlock_args: list[list[tuple[str, bool]]] = []
        self.exec_calls: list[tuple[str, list[str]]] = []
        monkeypatch.setattr(sandbox_linux, "_libc", lambda: self.libc)
        monkeypatch.setattr(sandbox_linux, "_remount_noexec", self._remount)
        monkeypatch.setattr(sandbox_linux, "_landlock_deny_execute", self._landlock)
        monkeypatch.setattr(sandbox_linux, "_apply_rlimits", self._rlimits)
        monkeypatch.setattr(sandbox_linux, "_install_seccomp", self._seccomp)
        monkeypatch.setattr(sandbox_linux, "_drop_capabilities", self._caps)
        monkeypatch.setattr(os, "execvp", self._execvp)

    def _remount(self, paths):
        self.order.append("remount")
        self.remount_args.append(paths)
        return self.remount_result

    def _landlock(self, paths):
        self.order.append("landlock")
        self.landlock_args.append(paths)
        return self.landlock_result

    def _rlimits(self):
        self.order.append("rlimits")
        return self.rlimit_result

    def _seccomp(self):
        self.order.append("seccomp")
        return self.seccomp_result

    def _caps(self):
        self.order.append("caps")
        return self.caps_result

    def _execvp(self, file, argv):
        self.order.append("exec")
        self.exec_calls.append((file, argv))
        if self.exec_error is not None:
            raise self.exec_error

    def run(self, *argv: str) -> tuple[int, str]:
        code = sandbox_linux._noexec_launcher(list(argv))
        return code, self.capsys.readouterr().err


@pytest.fixture
def launcher(monkeypatch, capsys) -> Launcher:
    return Launcher(monkeypatch, capsys)


NNP = f"prctl:{sandbox_linux._PR_SET_NO_NEW_PRIVS}"


def test_the_full_hardening_runs_in_order_and_then_execs_the_agent(launcher):
    code, err = launcher.run(
        "--harden",
        "--noexec-rw",
        "/ws/clone",
        "--noexec-ro",
        "/ws/ro",
        "--",
        "claude",
        "-p",
    )
    # Returning at all means exec did not replace the process (it is faked).
    assert code == 126
    assert launcher.order == [NNP, "remount", "rlimits", "seccomp", "caps", "exec"]
    assert launcher.remount_args == [[("/ws/clone", True), ("/ws/ro", False)]]
    assert launcher.exec_calls == [("claude", ["claude", "-p"])]
    assert err == ""
    assert launcher.libc.prctl_calls[0] == (
        sandbox_linux._PR_SET_NO_NEW_PRIVS,
        1,
        0,
        0,
        0,
    )


def test_harden_alone_skips_the_remount(launcher):
    launcher.run("--harden", "--", "agent")
    assert launcher.order == [NNP, "rlimits", "seccomp", "caps", "exec"]


def test_taint_paths_alone_skip_seccomp_and_rlimits_but_still_drop_caps(launcher):
    launcher.run("--noexec-ro", "/ws/clone", "--", "agent")
    assert launcher.order == [NNP, "remount", "caps", "exec"]


def test_an_unknown_argument_is_refused_before_anything_is_applied(launcher):
    code, err = launcher.run("--harden", "--bogus", "--", "agent")
    assert code == 2
    assert "unknown noexec launcher argument '--bogus'" in err
    assert launcher.order == []


def test_a_noexec_flag_without_a_path_is_an_unknown_argument(launcher):
    code, err = launcher.run("--harden", "--noexec-rw")
    assert code == 2
    assert "unknown noexec launcher argument '--noexec-rw'" in err


@pytest.mark.parametrize(
    "argv",
    [
        ("--harden", "--"),
        ("--noexec-rw", "/ws"),
        ("--", "agent"),
        (),
    ],
    ids=["no-command", "no-separator", "no-boundary-asked-for", "empty"],
)
def test_a_launcher_that_would_claim_a_boundary_and_build_none_refuses(launcher, argv):
    code, err = launcher.run(*argv)
    assert code == 2
    assert "launcher needs --harden or taint paths, and a command" in err
    assert launcher.order == []


def test_no_new_privs_failure_refuses_to_start_the_agent(launcher, last_errno):
    launcher.libc.prctl_results[sandbox_linux._PR_SET_NO_NEW_PRIVS] = -1
    code, err = launcher.run("--harden", "--", "agent")
    assert code == 126
    assert "prctl(PR_SET_NO_NEW_PRIVS): Operation not permitted" in err
    assert "refusing to start the agent" in err
    assert launcher.order == [NNP]


def test_a_refused_remount_falls_back_to_landlock_and_says_so(launcher):
    launcher.remount_result = ["remount noexec /ws/clone: Operation not permitted"]
    code, err = launcher.run("--noexec-rw", "/ws/clone", "--", "agent")
    assert code == 126
    assert launcher.order == [NNP, "remount", "landlock", "caps", "exec"]
    assert launcher.landlock_args == [[("/ws/clone", True)]]
    assert "mount noexec unavailable" in err
    assert "remount noexec /ws/clone: Operation not permitted" in err
    assert "applied Landlock execute deny for ['/ws/clone']" in err


def test_no_way_to_deny_execute_means_the_agent_is_not_started(launcher):
    launcher.remount_result = ["/ws/clone is not a mount point inside the jail"]
    launcher.landlock_result = "landlock unavailable (errno 38)"
    code, err = launcher.run("--harden", "--noexec-rw", "/ws/clone", "--", "agent")
    assert code == 126
    assert "cannot make tainted paths non-executable inside the jail" in err
    assert "/ws/clone is not a mount point inside the jail" in err
    assert "landlock unavailable (errno 38)" in err
    assert "refusing to start the agent" in err
    # Nothing after the failed boundary ran, least of all the exec.
    assert launcher.order == [NNP, "remount", "landlock"]


def test_force_landlock_skips_the_mount_remount(launcher):
    launcher.run("--force-landlock", "--noexec-ro", "/ws/clone", "--", "agent")
    assert launcher.order == [NNP, "landlock", "caps", "exec"]
    assert launcher.landlock_args == [[("/ws/clone", False)]]


def test_a_rlimit_that_cannot_be_set_warns_and_the_agent_still_starts(launcher):
    launcher.rlimit_result = ["RLIMIT_NPROC: not permitted"]
    _code, err = launcher.run("--harden", "--", "agent")
    assert "could not apply rlimit RLIMIT_NPROC: not permitted" in err
    assert launcher.order[-1] == "exec"


def test_a_seccomp_failure_refuses_to_start_the_agent(launcher):
    launcher.seccomp_result = "prctl(PR_SET_SECCOMP): Invalid argument (errno 22)"
    code, err = launcher.run("--harden", "--", "agent")
    assert code == 126
    assert "cannot install the seccomp filter" in err
    assert "Invalid argument (errno 22)" in err
    assert launcher.order == [NNP, "rlimits", "seccomp"]


def test_a_capability_drop_failure_refuses_to_start_the_agent(launcher):
    launcher.caps_result = "CapEff is not empty after the drop (CapEff: 1)"
    code, err = launcher.run("--harden", "--", "agent")
    assert code == 126
    assert "cannot drop capabilities" in err
    assert "CAP_SYS_ADMIN over its mount namespace" in err
    assert "exec" not in launcher.order


def test_a_missing_binary_exits_127_and_other_exec_failures_126(launcher):
    launcher.exec_error = FileNotFoundError(errno.ENOENT, "No such file")
    code, err = launcher.run("--harden", "--", "ghost")
    assert code == 127
    assert "cannot exec ghost" in err

    launcher.exec_error = PermissionError(errno.EACCES, "Permission denied")
    code, err = launcher.run("--harden", "--", "locked")
    assert code == 126
    assert "cannot exec locked" in err


def _blind_to(target, monkeypatch):
    """Both existence checks miss `target`, as when a concurrent wrap of the
    same workspace creates it between the check and the create."""
    real_exists = Path.exists

    def blind(self, **kwargs):
        return False if self == target else real_exists(self, **kwargs)

    monkeypatch.setattr(Path, "exists", blind)


def test_a_real_file_target_that_raced_in_is_accepted(tmp_path, places, monkeypatch):
    """Two wraps of one workspace run at once (the wrap pool has 4 threads),
    and both materialise the same placeholder. The loser's O_EXCL create
    fails; the winner's regular file is exactly what it was making."""
    workspace = tmp_path / "ws"
    (workspace / ".claude").mkdir(parents=True)
    target = workspace / ".claude" / "settings.json"
    target.write_text("{}")
    _blind_to(target, monkeypatch)
    assert sandbox_linux.ensure_write_deny_targets([target], places) == []
    assert target.read_text() == "{}"


def test_a_file_target_replaced_by_a_link_refuses(tmp_path, places, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("theirs")
    target = workspace / ".mcp.json"
    target.symlink_to(outside)
    real_is_symlink = Path.is_symlink
    answers = iter([False])

    def late(self):
        # Not a link at the component check; a link after the create fails.
        if self == target:
            return next(answers, True)
        return real_is_symlink(self)

    monkeypatch.setattr(Path, "is_symlink", late)
    _blind_to(target, monkeypatch)
    with pytest.raises(ValueError, match="was replaced during materialisation"):
        sandbox_linux.ensure_write_deny_targets([target], places)
    assert outside.read_text() == "theirs"

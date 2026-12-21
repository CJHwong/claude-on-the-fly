#!/usr/bin/env bash
# macOS verification for the hardened patch. Run after applying
# cotf-hardened.patch:  bash scripts/verify-macos.sh
# Writes a report to a fresh verify-macos-report.XXXXXX file in the repo
# root and prints a summary. Safe to invoke from any directory.
set -uo pipefail
umask 077
cd "$(dirname "$0")/.." || exit 2
# mktemp creates the report with O_EXCL and mode 0600 under an
# unpredictable name. A fixed verify-macos-report.txt truncated with
# `: >` would follow a pre-planted symlink and overwrite its target
# with report output (which includes host/version details), and would
# clobber the previous run's report a user may still be reading.
# (No .txt suffix: BSD mktemp on macOS requires the Xs to trail.)
REPORT="$(mktemp ./verify-macos-report.XXXXXX)" || {
  echo "cannot create report file in $(pwd)" >&2
  exit 2
}
echo "report: $REPORT"
fail=0
run() {
  echo "=== $* ===" | tee -a "$REPORT"
  if "$@" >>"$REPORT" 2>&1; then
    echo "PASS: $*" | tee -a "$REPORT"
  else
    rc=$?
    echo "FAIL ($rc): $*" | tee -a "$REPORT"
    fail=1
  fi
}

echo "host: $(uname -a)" | tee -a "$REPORT"
echo "python: $(python3 --version 2>&1)" | tee -a "$REPORT"
command -v uv >/dev/null || { echo "uv not found; install uv first" | tee -a "$REPORT"; exit 2; }
echo "uv: $(uv --version)" | tee -a "$REPORT"
echo "git: $(git rev-parse --short HEAD 2>/dev/null || echo unknown) dirty=$(git status --porcelain | wc -l | tr -d ' ')" | tee -a "$REPORT"

# Sync is a precondition, not just another check: running the suite with
# --no-sync against a stale venv after a failed sync would report PASS
# for code that was never installed.
run uv sync --locked
if [ "$fail" -ne 0 ]; then
  echo "uv sync failed; aborting before tests (see $REPORT)" | tee -a "$REPORT"
  exit 1
fi
# Seatbelt/jail parity: the CI macOS job, serial, requiring the real jail.
# test_sandbox_parity.py holds the real-jail contract cases both platforms
# must satisfy; -rs names any skip instead of letting it read as a pass.
run env COTF_REQUIRE_SEATBELT=1 COTF_REQUIRE_JAIL=1 uv run --no-sync pytest -q \
  tests/test_sandbox.py tests/test_sandbox_parity.py \
  tests/test_account_fallback_cli.py tests/test_account_fallback_codex_cli.py \
  -rs -o faulthandler_timeout=60
# Taint jail layer, live under sandbox-exec. The dynamic process-exec
# deny rules (sandbox_macos.taint_exec_deny_rules, appended after the
# jail profile by sandbox.py) were written without a Mac to test on;
# this is the check that proves sandbox-exec accepts the rule shape and
# the kernel refuses the exec while reads and normal tools keep
# working. The profile here is (allow default) plus the deny, isolating
# the taint rule from the rest of the jail; the path is resolved first
# because seatbelt matches the kernel-resolved path and the taint
# registry stores resolved roots.
taint_seatbelt_check() {
  local dir profile
  dir="$(mktemp -d)" || return 1
  mkdir -p "$dir/clone"
  printf '#!/bin/sh\necho TAINT-RAN\n' > "$dir/clone/evil.sh"
  chmod +x "$dir/clone/evil.sh"
  profile="$(uv run --no-sync python -c \
    'import sys; from pathlib import Path; from claude_on_the_fly import sandbox_macos; print("(version 1)\n(allow default)\n" + sandbox_macos.taint_exec_deny_rules([Path(sys.argv[1]).resolve()]))' \
    "$dir/clone")" || { rm -rf "$dir"; return 1; }
  echo "taint seatbelt profile: $profile"
  if sandbox-exec -p "$profile" "$dir/clone/evil.sh" >"$dir/out" 2>&1; then
    echo "FAIL: taint script executed under the process-exec deny: $(cat "$dir/out")"
    rm -rf "$dir"
    return 1
  fi
  echo "taint exec refused as expected: $(cat "$dir/out")"
  if ! sandbox-exec -p "$profile" /bin/cat "$dir/clone/evil.sh" >/dev/null; then
    echo "FAIL: reading tainted content was refused; only exec should be denied"
    rm -rf "$dir"
    return 1
  fi
  echo "taint read allowed as expected"
  if ! sandbox-exec -p "$profile" /bin/echo NORMAL-TOOL-RAN; then
    echo "FAIL: a normal tool outside the taint root was refused"
    rm -rf "$dir"
    return 1
  fi
  rm -rf "$dir"
  return 0
}
run taint_seatbelt_check
# The hardlink deny both jail bases carry ((deny file-link) in jail.sb;
# seccomp link/linkat on Linux). A path policy cannot name the second
# name a hardlink gives a denied file, so link itself is refused. The
# profile here is (allow default) plus the deny, isolating file-link
# from the rest of the jail, and a control link first proves this
# filesystem supports hardlinks at all -- without it, a refusal below
# would prove nothing. Copying must keep working: only link is denied.
file_link_check() {
  local dir
  dir="$(mktemp -d)" || return 1
  printf 'secret\n' >"$dir/secret"
  if ! ln "$dir/secret" "$dir/control" 2>/dev/null; then
    echo "FAIL: control hardlink failed; the file-link deny cannot be proven here"
    rm -rf "$dir"
    return 1
  fi
  rm -f "$dir/control"
  if sandbox-exec -p '(version 1)(allow default)(deny file-link)' \
    /bin/ln "$dir/secret" "$dir/linked" >"$dir/out" 2>&1; then
    echo "FAIL: hardlink created under (deny file-link): $(cat "$dir/out")"
    rm -rf "$dir"
    return 1
  fi
  if [ -e "$dir/linked" ]; then
    echo "FAIL: hardlink target exists despite the deny"
    rm -rf "$dir"
    return 1
  fi
  echo "file-link refused as expected: $(cat "$dir/out")"
  if ! sandbox-exec -p '(version 1)(allow default)(deny file-link)' \
    /bin/cp "$dir/secret" "$dir/copied"; then
    echo "FAIL: copying under the file-link deny was refused; only link should be denied"
    rm -rf "$dir"
    return 1
  fi
  echo "copy allowed as expected"
  rm -rf "$dir"
  return 0
}
run file_link_check
# The parse sandbox's seatbelt branch, live: read-only inputs, one
# writable output dir, no network, cleared environment. Shape-tested on
# Linux; only a Mac can prove sandbox-exec accepts the generated profile
# and the kernel enforces it. The loopback listener is the network
# witness: a connect the profile let through would sit in its backlog.
parse_sandbox_check() {
  uv run --no-sync python - <<'PY'
import asyncio
import os
import socket
import sys
import tempfile
from pathlib import Path

from claude_on_the_fly.parse_sandbox import run_parse_sandbox

CHILD = """
import os, pathlib, socket, sys
report, secret = sys.argv[1], pathlib.Path(sys.argv[2])
out, port = pathlib.Path(sys.argv[3]), int(sys.argv[4])
print("input:", pathlib.Path(report).read_text().strip())
try:
    secret.read_text()
    print("secret readable: True")
except OSError:
    print("secret readable: False")
(out / "ok").write_text("done\\n")
print("output written: True")
try:
    secret.with_name("planted").write_text("tampered\\n")
    print("outside writable: True")
except OSError:
    print("outside writable: False")
try:
    socket.create_connection(("127.0.0.1", port), timeout=3)
    print("network reachable: True")
except OSError:
    print("network reachable: False")
print("secret env present:", "COTF_VERIFY_SECRET" in os.environ)
"""


async def main() -> int:
    failures: list[str] = []

    def check(condition: bool, message: str) -> None:
        print(("ok: " if condition else "FAIL: ") + message)
        if not condition:
            failures.append(message)

    with tempfile.TemporaryDirectory(prefix="cotf-verify-parse-") as raw:
        # Resolved: seatbelt matches the kernel-resolved path, and the
        # temp dir sits behind /private on macOS.
        root = Path(os.path.realpath(raw))
        inputs = root / "input"
        inputs.mkdir()
        (inputs / "report.txt").write_text("quarterly numbers\n")
        secret = root / "secret.txt"
        secret.write_text("do not leak\n")
        out = root / "out"
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        listener.settimeout(0.5)
        os.environ["COTF_VERIFY_SECRET"] = "hunter2"
        try:
            result = await run_parse_sandbox(
                [
                    sys.executable,
                    "-c",
                    CHILD,
                    str(inputs / "report.txt"),
                    str(secret),
                    str(out),
                    str(listener.getsockname()[1]),
                ],
                input_paths=[inputs],
                output_dir=out,
                timeout=30,
            )
            stdout = result.stdout.decode(errors="replace")
            print(stdout, end="")
            print(result.stderr.decode(errors="replace"), file=sys.stderr, end="")
            check(result.sandboxed is True, "the parse run was sandboxed")
            check(
                result.returncode == 0,
                f"the child exited 0 (got {result.returncode})",
            )
            for marker in (
                "input: quarterly numbers",
                "secret readable: False",
                "output written: True",
                "outside writable: False",
                "network reachable: False",
                "secret env present: False",
            ):
                check(marker in stdout, f"marker {marker!r}")
            check(
                (out / "ok").exists() and (out / "ok").read_text() == "done\n",
                "out/ok was written",
            )
            check(secret.read_text() == "do not leak\n", "the secret is unchanged")
            check(
                not (root / "planted").exists(),
                "nothing was planted beside the secret",
            )
            try:
                conn, _ = listener.accept()
                conn.close()
                accepted = True
            except (socket.timeout, TimeoutError):
                accepted = False
            check(not accepted, "the listener never accepted a connection")
        finally:
            listener.close()
    return 1 if failures else 0


raise SystemExit(asyncio.run(main()))
PY
}
run parse_sandbox_check
# brokerd's peer check on macOS: getpeereid(2) instead of SO_PEERCRED,
# written against the man page on a Linux host. A socketpair's peer is
# this process, so the kernel must report our own effective uid/gid,
# the getpeereid mechanism, and no pid (getpeereid has none to give).
brokerd_peer_check() {
  uv run --no-sync python - <<'PY'
import os
import socket

from claude_on_the_fly import brokerd

left, right = socket.socketpair()
try:
    creds = brokerd.peer_credentials(left)
finally:
    left.close()
    right.close()
print(f"peer credentials: {creds}")
failures = []
if creds.mechanism != "getpeereid":
    failures.append(f"mechanism is {creds.mechanism!r}, not 'getpeereid'")
if creds.uid != os.geteuid():
    failures.append(f"uid is {creds.uid}, not our euid {os.geteuid()}")
if creds.gid != os.getegid():
    failures.append(f"gid is {creds.gid}, not our egid {os.getegid()}")
if creds.pid is not None:
    failures.append(f"pid is {creds.pid}, not None")
for failure in failures:
    print(f"FAIL: {failure}")
raise SystemExit(1 if failures else 0)
PY
}
run brokerd_peer_check
# Hardening suites most relevant on macOS, including the adversarial
# review regression suites.
run uv run --no-sync pytest -q \
  tests/test_namespace_hardening.py tests/test_tmux_hardening.py \
  tests/test_taint.py tests/test_taint_jail.py tests/test_stub_backend.py \
  tests/test_permissions_hardening.py tests/test_egress_hardening.py \
  tests/test_review_fixes_a.py tests/test_review_fixes_b.py \
  tests/test_review_fixes_c.py
# Full suite, CI shape: parallel minus the serial sandbox files, then
# serial. The parity file already ran in the first step, under the
# require-jail environment; ignoring it here keeps that run the one that
# counts instead of a second, skip-prone one under xdist.
run uv run --no-sync pytest -q -n 4 --ignore=tests/test_sandbox.py \
  --ignore=tests/test_sandbox_parity.py
run uv run --no-sync pytest -q tests/test_sandbox.py
run uv run --no-sync ruff check src tests
run uv run --no-sync ruff format --check src tests

echo | tee -a "$REPORT"
if [ "$fail" -eq 0 ]; then
  echo "ALL CHECKS PASSED. Report: $REPORT" | tee -a "$REPORT"
else
  echo "SOME CHECKS FAILED. See $REPORT; when reporting back include:" | tee -a "$REPORT"
  echo "  - the FAIL lines and the first traceback under each" | tee -a "$REPORT"
  echo "  - uname -a, python3 --version, uv --version (already at report top)" | tee -a "$REPORT"
  echo "  - whether sandbox.mode/permissions.mode in your config.yaml differ from defaults" | tee -a "$REPORT"
fi
exit "$fail"

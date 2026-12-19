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
run env COTF_REQUIRE_SEATBELT=1 COTF_REQUIRE_JAIL=1 uv run --no-sync pytest -q \
  tests/test_sandbox.py tests/test_account_fallback_cli.py \
  tests/test_account_fallback_codex_cli.py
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
# Hardening suites most relevant on macOS, including the adversarial
# review regression suites.
run uv run --no-sync pytest -q \
  tests/test_namespace_hardening.py tests/test_tmux_hardening.py \
  tests/test_taint.py tests/test_taint_jail.py tests/test_stub_backend.py \
  tests/test_permissions_hardening.py tests/test_egress_hardening.py \
  tests/test_review_fixes_a.py tests/test_review_fixes_b.py \
  tests/test_review_fixes_c.py
# Full suite, CI shape: parallel minus the serial sandbox file, then serial.
run uv run --no-sync pytest -q -n 4 --ignore=tests/test_sandbox.py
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

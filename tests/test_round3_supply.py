"""Round-3 supply-chain regressions (I1-I10).

Workflow/config assertions parse the YAML rather than grepping for
incidental formatting, except where the shell text itself is the
contract (proto pinning, digest shape, mktemp report).
"""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from claude_on_the_fly import agent, pty_install
from claude_on_the_fly.backends.stub import StubBackend, stub_allowed

ROOT = Path(__file__).resolve().parents[1]
SEMVER = r"[0-9]+\.[0-9]+\.[0-9]+"


def _yaml(rel: str) -> dict:
    return yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))


def _steps(job: dict) -> list[dict]:
    return job.get("steps") or []


def _run_text(job: dict) -> str:
    return "\n".join(str(step.get("run", "")) for step in _steps(job))


# -- I1: nightly probe/issue split, ollama release + sha256 -----------------


def test_nightly_probe_is_readonly_and_tokenless() -> None:
    jobs = _yaml(".github/workflows/ci.yml")["jobs"]
    probe = jobs["live-cli-contract"]
    assert probe["permissions"] == {"contents": "read"}
    probe_text = yaml.safe_dump(probe)
    assert "github.token" not in probe_text
    assert "GH_TOKEN" not in probe_text
    assert "issues" not in probe_text
    setup_uv = [s for s in _steps(probe) if "setup-uv" in str(s.get("uses", ""))]
    assert len(setup_uv) == 1
    assert setup_uv[0]["with"]["enable-cache"] is False
    assert re.fullmatch(SEMVER, str(setup_uv[0]["with"]["version"]))
    checkout = [s for s in _steps(probe) if "checkout" in str(s.get("uses", ""))]
    assert checkout[0]["with"]["persist-credentials"] is False


def test_nightly_issue_job_only_receives_validated_versions() -> None:
    jobs = _yaml(".github/workflows/ci.yml")["jobs"]
    issue = jobs["live-cli-contract-issue"]
    assert issue["needs"] == "live-cli-contract"
    assert issue["permissions"] == {"issues": "write"}
    # No checkout, no third-party code in the token-holding job.
    assert all("uses" not in step for step in _steps(issue))
    env = _steps(issue)[0]["env"]
    for name in ("CLAUDE_VERSION", "CODEX_VERSION", "OLLAMA_VERSION"):
        assert "needs.live-cli-contract.outputs." in env[name]
    run = _run_text(issue)
    # Re-validation before interpolation into the issue body.
    assert SEMVER in run
    assert "unknown" in run
    # Versions reach the script via env, never ${{ }} interpolation.
    assert "${{" not in run


def test_ollama_installed_from_verified_release_not_install_script() -> None:
    run = _run_text(_yaml(".github/workflows/ci.yml")["jobs"]["live-cli-contract"])
    assert "ollama.com/install.sh" not in run
    assert not re.search(r"\|\s*(sh|bash)\b", run)
    assert "--proto '=https'" in run
    assert "--proto-redir '=https'" in run
    # GitHub release asset digest shape + checksum verification.
    assert "sha256:[0-9a-f]{64}" in run
    assert "sha256sum -c" in run
    assert "sha256sum.txt" in run
    assert "https://github.com/ollama/ollama/releases/download/" in run
    # Fail closed when no digest source is available.
    assert "refusing unverified download" in run


# -- I2/I3: README rev pin, build-system pin, setup-uv/prek pins ------------


def test_readme_installs_pin_a_reviewed_rev() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    uvx_lines = [line for line in readme.splitlines() if "uvx --from" in line]
    assert uvx_lines
    for line in uvx_lines:
        assert "git+https://github.com/CJHwong/claude-on-the-fly@$COTF_REV" in line
    assert "<reviewed-tag-or-full-commit-SHA>" in readme


def test_build_system_and_uv_versions_are_pinned() -> None:
    pyproject = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    requires = pyproject["build-system"]["requires"]
    assert requires
    for req in requires:
        assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.+-]*", req), req
    required = pyproject["tool"]["uv"]["required-version"]
    assert "0.13.16" in required and "<" in required


def test_setup_uv_and_prek_versions_are_pinned() -> None:
    jobs = _yaml(".github/workflows/ci.yml")["jobs"]
    for job in jobs.values():
        for step in _steps(job):
            if "setup-uv" in str(step.get("uses", "")):
                assert re.fullmatch(SEMVER, str(step["with"]["version"]))
    lint_run = _run_text(jobs["lint"])
    assert re.search(r"uv tool install prek==[0-9]+\.[0-9]+\.[0-9]+", lint_run)
    assert "uv tool install prek\n" not in lint_run


# -- I4/I10: pre-commit SHA revs, dependabot ecosystems ----------------------


def test_pre_commit_revs_are_full_shas() -> None:
    config = _yaml(".pre-commit-config.yaml")
    assert config["repos"]
    for repo in config["repos"]:
        if repo["repo"] == "local":
            continue  # system hook; its entry pins the tool version
        assert re.fullmatch(r"[0-9a-f]{40}", str(repo["rev"])), repo


def test_dependabot_covers_every_pinned_ecosystem() -> None:
    updates = _yaml(".github/dependabot.yml")["updates"]
    ecosystems = {u["package-ecosystem"] for u in updates}
    assert {"github-actions", "uv", "pre-commit", "npm"} <= ecosystems
    npm = next(u for u in updates if u["package-ecosystem"] == "npm")
    assert npm["directories"] == ["/.github/commitlint"]


# -- I5: commit-checks temp dir + lockfile -----------------------------------


def test_commit_checks_installs_from_lockfile_in_temp_dir() -> None:
    job = _yaml(".github/workflows/commit-checks.yml")["jobs"]["commit-checks"]
    run = _run_text(job)
    assert 'mktemp -d "$RUNNER_TEMP/' in run
    assert "npm ci" in run
    assert "npm install" not in run
    assert "--ignore-scripts" in run
    assert "--registry=https://registry.npmjs.org/" in run
    manifest = json.loads(
        (ROOT / ".github/commitlint/package.json").read_text(encoding="utf-8")
    )
    for version in manifest["dependencies"].values():
        assert re.fullmatch(SEMVER, version), version
    lock = json.loads(
        (ROOT / ".github/commitlint/package-lock.json").read_text(encoding="utf-8")
    )
    packages = [v for k, v in lock["packages"].items() if k]
    assert packages
    for package in packages:
        assert package.get("integrity", "").startswith("sha512-"), package
        assert package.get("resolved", "").startswith("https://registry.npmjs.org/"), (
            package
        )


# -- I6: retry judged by structured fields -----------------------------------


def test_retry_uses_runner_name_and_steps_not_annotations() -> None:
    workflow = _yaml(".github/workflows/retry-unavailable-macos.yml")
    assert "checks" not in workflow["permissions"]
    run = _run_text(workflow["jobs"]["retry"])
    assert ".runner_name == null" in run
    assert "(.steps | length) == 0" in run
    # GitHub sets started_at on a job that never got a runner.
    assert "select(.started_at" not in run
    assert "annotations" not in run
    assert "not acquired" not in run


# -- I7: stub gate sunk to construction + get_backend ------------------------


def test_stub_gate_requires_both_pytest_signals(monkeypatch) -> None:
    monkeypatch.delenv("COTF_ALLOW_STUB", raising=False)
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "")
    assert stub_allowed() is False
    with pytest.raises(ValueError, match="COTF_ALLOW_STUB"):
        StubBackend()
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    assert stub_allowed() is False
    with pytest.raises(ValueError, match="COTF_ALLOW_STUB"):
        StubBackend()
    monkeypatch.setenv("COTF_ALLOW_STUB", "1")
    assert stub_allowed() is True
    assert StubBackend().model == "stub"


def test_get_backend_gates_hand_built_stub_profile(monkeypatch) -> None:
    monkeypatch.delenv("COTF_ALLOW_STUB", raising=False)
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    profile = agent.AgentProfile(backend="stub", mode="native", model="stub", effort="")
    with pytest.raises(ValueError, match="COTF_ALLOW_STUB"):
        agent.get_backend(profile)


def test_stub_scenario_path_containment(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="data dir"):
        StubBackend(scenario_path=Path("/etc/passwd"))
    # A symlink inside an allowed root pointing out is refused by target.
    link = tmp_path / "escape.yaml"
    link.symlink_to("/etc/passwd")
    with pytest.raises(ValueError, match="data dir"):
        StubBackend(scenario_path=link)
    # Relative paths resolve against the data dir, not the cwd.
    backend = StubBackend(scenario_path=Path("scenario.yaml"))
    assert backend._scenario_path is not None
    assert backend._scenario_path.is_relative_to(agent.DATA_DIR.resolve())


# -- I8: pty installer env allowlist + proto ---------------------------------


def test_pty_installer_env_is_allowlisted(monkeypatch) -> None:
    monkeypatch.setenv("SLACK_TOKEN", "xoxb-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("CLAUDE_INTERACTIVE_P_REF", "evil-branch")
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/evil-ca.pem")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/somewhere/else")
    captured: dict = {}

    def runner(cmd, **kwargs):
        captured.update(kwargs)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok, _ = pty_install.run_installer(
        runner=runner,
        extra_env={"CLAUDE_PTY_YES": "1", "SLACK_TOKEN": "smuggled"},
    )
    assert ok is True
    env = captured["env"]
    assert "SLACK_TOKEN" not in env
    assert "ANTHROPIC_API_KEY" not in env
    assert "CLAUDE_INTERACTIVE_P_REF" not in env
    assert "SSL_CERT_FILE" not in env
    assert env["CLAUDE_CONFIG_DIR"] == "/somewhere/else"
    assert env["CLAUDE_PTY_YES"] == "1"
    assert "PATH" in env


def test_pty_installer_pins_https_proto_and_ref() -> None:
    assert "--proto '=https'" in pty_install.MANUAL_HINT
    assert "--proto-redir '=https'" in pty_install.MANUAL_HINT
    assert re.fullmatch(r"[0-9a-f]{40}", pty_install.PTY_INSTALL_COMMIT)
    assert pty_install.INSTALL_URL.startswith("https://raw.githubusercontent.com/")


def test_pty_installer_refuses_unpinned_url(monkeypatch) -> None:
    monkeypatch.setattr(pty_install, "PTY_INSTALL_COMMIT", "main")
    ok, message = pty_install.run_installer(
        runner=lambda *_a, **_k: pytest.fail("must not run")
    )
    assert ok is False
    assert "pinned" in message


# -- I9: verify report O_EXCL/mkstemp ----------------------------------------


def test_verify_macos_report_is_mkstemp_created() -> None:
    script = (ROOT / "scripts/verify-macos.sh").read_text(encoding="utf-8")
    assert "mktemp ./verify-macos-report.XXXXXX" in script
    assert ': > "$REPORT"' not in script
    assert 'REPORT="verify-macos-report.txt"' not in script


def test_verify_macos_runs_parity_first_and_the_live_probes() -> None:
    """The macOS-only boundaries -- the parity contract, the taint exec
    deny, (deny file-link), the parse sandbox's seatbelt branch and
    brokerd's getpeereid -- are only proven where sandbox-exec exists.
    The script is that proof's only runner, so its shape is pinned: the
    parity file in the first, require-jail step (as in CI), the four
    probes in order before the hardening suites, and no second parity
    run under xdist where its skips would read as passes."""
    script = (ROOT / "scripts/verify-macos.sh").read_text(encoding="utf-8")
    parity_at = script.index("tests/test_sandbox_parity.py")
    first_step = script[: script.index("taint_seatbelt_check()")]
    assert parity_at < len(first_step)
    assert "COTF_REQUIRE_SEATBELT=1" in first_step
    assert "COTF_REQUIRE_JAIL=1" in first_step
    assert "-rs -o faulthandler_timeout=60" in first_step
    probes = (
        "taint_seatbelt_check",
        "file_link_check",
        "parse_sandbox_check",
        "brokerd_peer_check",
    )
    run_at = []
    for probe in probes:
        assert f"{probe}()" in script
        run_at.append(script.index(f"run {probe}"))
    assert run_at == sorted(run_at)
    assert run_at[-1] < script.index("tests/test_namespace_hardening.py")
    assert "(deny file-link)" in script
    assert "run_parse_sandbox" in script
    assert "getpeereid" in script
    assert "--ignore=tests/test_sandbox_parity.py" in script


# -- docs/examples inline dependency pins -------------------------------------


def test_docs_examples_inline_dependencies_are_exactly_pinned() -> None:
    found = 0
    for path in (ROOT / "docs/examples").rglob("*.py"):
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"# dependencies = \[(.*)\]", line)
            if not match:
                continue
            found += 1
            for dep in re.findall(r'"([^"]+)"', match.group(1)):
                assert re.fullmatch(r"[A-Za-z0-9_.-]+==[0-9][0-9A-Za-z.+-]*", dep), (
                    path,
                    dep,
                )
    assert found >= 5

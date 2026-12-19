"""Tests for the verified-version CLI contract (cli_contract.py).

The version strings below are the shapes the real CLIs print; this file
carries a fixture marker for itself so the marker sweep has one real,
in-range example to find. Markers that are deliberately wrong are built
by concatenation so a sweep of this file stays clean.
"""

# cotf-cli-fixture: claude@2.1.220

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest

from claude_on_the_fly.cli_contract import (
    CLI_CONTRACTS,
    CliVersion,
    check_all_cli_contracts,
    check_cli_contract,
    check_fixture_markers,
    check_fixture_text,
    check_version_range,
    find_fixture_markers,
    format_version,
    parse_version_output,
    probe_cli_version,
)

_MARKER = "cotf-cli-" + "fixture:"


def _version(name: str, version: tuple[int, int, int], prerelease=None):
    return CliVersion(name=name, version=version, prerelease=prerelease, raw="test")


# ---------------------------------------------------------------------------
# The recorded contract itself
# ---------------------------------------------------------------------------


class TestContracts:
    def test_covers_the_three_clis(self):
        assert sorted(CLI_CONTRACTS) == ["claude", "codex", "ollama"]

    def test_codex_floor_matches_preflight_requirement(self):
        # preflight hard-blocks below 0.163.0 for hook-trust bypass;
        # the contract floor must not drift away from that number.
        assert CLI_CONTRACTS["codex"].floor == (0, 163, 0)

    def test_ranges_are_ordered_and_evidenced(self):
        for contract in CLI_CONTRACTS.values():
            assert contract.evidence
            if contract.floor and contract.verified_through:
                assert contract.floor <= contract.verified_through

    def test_format_version(self):
        assert format_version((0, 163, 0)) == "0.163.0"

    def test_cli_version_str(self):
        assert str(_version("codex", (0, 163, 0))) == "0.163.0"
        assert str(_version("codex", (0, 163, 0), "alpha.1")) == "0.163.0-alpha.1"


# ---------------------------------------------------------------------------
# Parsing --version output
# ---------------------------------------------------------------------------


class TestParseVersionOutput:
    @pytest.mark.parametrize(
        ("name", "text", "expected", "prerelease"),
        [
            ("claude", "2.1.220 (Claude Code)", (2, 1, 220), None),
            ("claude", "2.1.281", (2, 1, 281), None),
            ("claude", "claude 2.1.220", (2, 1, 220), None),
            ("claude", "claude-code 2.1.220", (2, 1, 220), None),
            ("codex", "codex-cli 0.163.0", (0, 163, 0), None),
            ("codex", "codex-cli 0.167.0-alpha.1", (0, 167, 0), "alpha.1"),
            ("codex", "codex-cli 0.167.0+build.1", (0, 167, 0), None),
            ("codex", "codex-cli 0.167.0 (build 1)", (0, 167, 0), None),
            ("ollama", "ollama version is 0.9.0", (0, 9, 0), None),
            ("ollama", "ollama version 0.9.0", (0, 9, 0), None),
            (
                "ollama",
                "Warning: could not connect to a running Ollama instance\n"
                "ollama version is 0.9.0",
                (0, 9, 0),
                None,
            ),
        ],
    )
    def test_real_shapes(self, name, text, expected, prerelease):
        parsed = parse_version_output(name, text)
        assert parsed is not None
        assert parsed.version == expected
        assert parsed.prerelease == prerelease
        assert parsed.name == name

    @pytest.mark.parametrize(
        ("name", "text"),
        [
            ("claude", ""),
            ("claude", "unknown"),
            ("codex", "codex-cli 0.166.0garbage"),
            ("codex", "0.163.0"),
            ("ollama", "ollama version is unknown"),
            ("ollama", "Warning: could not connect to a running Ollama instance"),
        ],
    )
    def test_unparseable(self, name, text):
        assert parse_version_output(name, text) is None

    def test_unknown_cli_raises(self):
        with pytest.raises(ValueError, match="unknown CLI"):
            parse_version_output("gemini", "1.0.0")


# ---------------------------------------------------------------------------
# Probing the installed CLI
# ---------------------------------------------------------------------------


def _completed(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(
        args=[], returncode=returncode, stdout=stdout, stderr=stderr
    )


class TestProbeCliVersion:
    @patch("claude_on_the_fly.cli_contract.shutil.which", return_value=None)
    def test_missing_binary_is_unknown_not_an_error(self, _which):
        assert probe_cli_version("claude") is None

    @patch("claude_on_the_fly.cli_contract.subprocess.run")
    @patch("claude_on_the_fly.cli_contract.shutil.which", return_value="/bin/codex")
    def test_parses_stdout(self, _which, run):
        run.return_value = _completed(stdout="codex-cli 0.166.0\n")
        parsed = probe_cli_version("codex")
        assert parsed is not None and parsed.version == (0, 166, 0)
        assert run.call_args.args[0] == ["codex", "--version"]

    @patch("claude_on_the_fly.cli_contract.subprocess.run")
    @patch("claude_on_the_fly.cli_contract.shutil.which", return_value="/bin/ollama")
    def test_falls_back_to_stderr(self, _which, run):
        run.return_value = _completed(stderr="ollama version is 0.9.0\n")
        parsed = probe_cli_version("ollama")
        assert parsed is not None and parsed.version == (0, 9, 0)

    @patch("claude_on_the_fly.cli_contract.subprocess.run")
    @patch("claude_on_the_fly.cli_contract.shutil.which", return_value="/bin/claude")
    def test_nonzero_exit_is_unknown(self, _which, run):
        run.return_value = _completed(stdout="2.1.220 (Claude Code)", returncode=1)
        assert probe_cli_version("claude") is None

    @pytest.mark.parametrize(
        "failure",
        [OSError("exec format error"), subprocess.TimeoutExpired("claude", 10)],
    )
    @patch("claude_on_the_fly.cli_contract.subprocess.run")
    @patch("claude_on_the_fly.cli_contract.shutil.which", return_value="/bin/claude")
    def test_spawn_failures_are_unknown(self, _which, run, failure):
        run.side_effect = failure
        assert probe_cli_version("claude") is None

    def test_unknown_cli_raises(self):
        with pytest.raises(ValueError, match="unknown CLI"):
            probe_cli_version("gemini")


# ---------------------------------------------------------------------------
# Range verdicts: warn, never block
# ---------------------------------------------------------------------------


class TestCheckVersionRange:
    @pytest.mark.parametrize(
        ("name", "version"),
        [
            ("claude", (2, 1, 150)),
            ("claude", (2, 1, 220)),
            ("claude", (2, 1, 281)),
            ("codex", (0, 163, 0)),
            ("codex", (0, 167, 0)),
            ("ollama", (0, 9, 0)),
            ("ollama", (99, 0, 0)),
        ],
    )
    def test_inside_range_is_ok(self, name, version):
        verdict = check_version_range(name, _version(name, version))
        assert verdict.ok
        assert verdict.status == "ok"
        assert format_version(version) in verdict.message

    def test_open_range_says_so(self):
        verdict = check_version_range("ollama", _version("ollama", (0, 9, 0)))
        assert "no verified range recorded yet" in verdict.message

    def test_bounded_range_is_named(self):
        verdict = check_version_range("codex", _version("codex", (0, 166, 0)))
        assert "verified range 0.163.0..0.167.0" in verdict.message

    @pytest.mark.parametrize(
        ("name", "version", "prerelease"),
        [
            ("claude", (2, 1, 149), None),
            ("claude", (2, 1, 150), "beta.1"),
            ("codex", (0, 162, 0), None),
            ("codex", (0, 163, 0), "alpha.1"),
        ],
    )
    def test_below_floor_warns(self, name, version, prerelease):
        verdict = check_version_range(name, _version(name, version, prerelease))
        assert not verdict.ok
        assert "older than the oldest verified" in verdict.message

    @pytest.mark.parametrize(
        ("name", "version"),
        [("claude", (2, 1, 282)), ("claude", (3, 0, 0)), ("codex", (0, 168, 0))],
    )
    def test_newer_than_verified_warns(self, name, version):
        verdict = check_version_range(name, _version(name, version))
        assert not verdict.ok
        assert "newer than the newest verified" in verdict.message
        assert "bump" in verdict.message

    def test_prerelease_of_verified_through_is_inside(self):
        verdict = check_version_range(
            "codex", _version("codex", (0, 167, 0), "alpha.1")
        )
        assert verdict.ok

    def test_unknown_version_warns(self):
        verdict = check_version_range("claude", None)
        assert not verdict.ok
        assert verdict.version is None
        assert "could not determine" in verdict.message

    def test_unknown_cli_raises(self):
        with pytest.raises(ValueError, match="unknown CLI"):
            check_version_range("gemini", None)


class TestCheckCliContract:
    @patch("claude_on_the_fly.cli_contract.probe_cli_version")
    def test_probe_and_judge_in_one_call(self, probe):
        probe.return_value = _version("codex", (0, 166, 0))
        verdict = check_cli_contract("codex")
        assert verdict.ok
        probe.assert_called_once_with("codex", timeout=10.0)

    @patch("claude_on_the_fly.cli_contract.check_cli_contract")
    def test_check_all_defaults_to_the_three_clis(self, check):
        check.side_effect = lambda name: name
        assert check_all_cli_contracts() == ["claude", "codex", "ollama"]


# ---------------------------------------------------------------------------
# Fixture markers
# ---------------------------------------------------------------------------


class TestFixtureMarkers:
    def test_finds_markers_with_line_numbers(self):
        text = f"# {_MARKER} claude@2.1.220\nplain\n# {_MARKER} codex@0.166.0\n"
        markers = find_fixture_markers(text)
        assert [(m.cli, m.version.version, m.line_no) for m in markers] == [
            ("claude", (2, 1, 220), 1),
            ("codex", (0, 166, 0), 3),
        ]

    def test_no_markers_no_problems(self):
        assert find_fixture_markers("nothing here") == []
        assert check_fixture_text("nothing here") == []

    def test_in_range_marker_is_clean(self):
        assert check_fixture_text(f"# {_MARKER} claude@2.1.220\n") == []

    def test_require_marker_flags_absence(self):
        problems = check_fixture_text("{}", source="f.json", require_marker=True)
        assert len(problems) == 1
        assert "f.json" in problems[0]
        assert "no cotf-cli-fixture marker" in problems[0]

    def test_unknown_cli_marker_is_a_problem(self):
        problems = check_fixture_text(f"# {_MARKER} gemini@1.0.0\n", source="f.py")
        assert len(problems) == 1
        assert "f.py:1" in problems[0]
        assert "unknown CLI 'gemini'" in problems[0]

    @pytest.mark.parametrize(
        "marker", ["claude@2.1.99", "claude@9.9.9", "codex@0.162.0", "codex@0.168.0"]
    )
    def test_out_of_range_marker_is_a_problem(self, marker):
        problems = check_fixture_text(f"# {_MARKER} {marker}\n", source="f.py")
        assert len(problems) == 1
        assert "f.py:1" in problems[0]

    def test_prerelease_marker_below_floor_is_a_problem(self):
        problems = check_fixture_text(f"# {_MARKER} codex@0.163.0-alpha.1\n")
        assert len(problems) == 1

    def test_sweep_over_files(self, tmp_path):
        good = tmp_path / "good.py"
        good.write_text(f"# {_MARKER} claude@2.1.220\n")
        bad = tmp_path / "bad.py"
        bad.write_text(f"# {_MARKER} codex@0.100.0\n")
        missing = tmp_path / "gone.py"
        problems = check_fixture_markers([good, bad, missing])
        assert len(problems) == 2
        assert str(bad) in problems[0]
        assert "cannot read fixture file" in problems[1]

    def test_this_file_sweeps_clean(self):
        # The marker at the top of this file is real and in range, and
        # every deliberately-wrong marker above is concatenated, so a
        # sweep of the file itself must find nothing to complain about.
        assert check_fixture_markers([Path(__file__)]) == []
        assert check_fixture_markers([Path(__file__)], require_marker=True) == []

"""`allow_api_writes`: the exact REST writes a read-only `gh api` may still make."""

import pytest

from claude_on_the_fly import audit, brokerd, commands, sandbox
from claude_on_the_fly.policy import Verdict, from_legacy

REACT = "POST repos/acme/*/issues/comments/*/reactions"
UNREACT = "DELETE repos/acme/*/issues/comments/*/reactions/*"
ENTRY = {
    "name": "gh",
    "allow_read_only": ["api"],
    "allow_api_writes": [REACT, UNREACT],
}
(TOOL,) = commands.parse_tools({"tools": [ENTRY]}, source="test")
PATH = "repos/acme/app/issues/comments/12/reactions"

ALLOWED = [
    ["api", "-X", "POST", PATH, "-f", "content=eyes"],
    ["api", PATH, "-f", "content=eyes"],
    ["api", f"/{PATH}", "--method=post", "--raw-field=content=eyes", "--silent"],
    ["api", "-XDELETE", f"{PATH}/99"],
    ["api", PATH, "-fcontent=eyes", "-q", ".id", "-H", "Accept: application/json"],
    ["api", PATH, "--input", "body.json", "-i"],
]
REFUSED = [
    ["api", "-X", "DELETE", PATH],
    ["api", "-X", "PUT", PATH],
    ["api", "-X", "POST", "repos/other/app/issues/comments/12/reactions"],
    ["api", "-X", "POST", "repos/acme/app/issues/12/comments"],
    ["api", "-X", "POST", f"{PATH}/99"],
    ["api", "-X", "POST", "repos/acme/../other/issues/comments/12/reactions"],
    ["api", "-X", "POST", "repos/acme/a%2fb/issues/comments/12/reactions"],
    ["api", "-X", "POST", f"{PATH}?x=1"],
    ["api", "-X", "POST", f"https://example.com/{PATH}"],
    ["api", "-X", "POST", "repos/acme/{repo}/issues/comments/12/reactions"],
    # The endpoint has to be the only word gh could read as one.
    ["api", "-X", "POST", PATH, "repos/acme/app"],
    ["api", "-X", "POST", "--jq", PATH],
    # A flag this check does not know could take the endpoint as its value.
    ["api", "-X", "POST", "--new-flag", PATH],
    ["api", "-iXDELETE", f"{PATH}/99"],
    ["api", "-X", "POST", PATH, "-H", "X-HTTP-Method-Override: DELETE"],
    ["api", "-X", "POST", PATH, "-X"],
    ["api", "-X", "POST", "-X", "DELETE", PATH],
]


def policy_allows(argv):
    decision = from_legacy(commands_tools=[TOOL]).decide_command(["gh", *argv])
    return decision.verdict is Verdict.ALLOW


@pytest.mark.parametrize("argv", ALLOWED, ids=" ".join)
def test_a_listed_write_runs(argv):
    assert commands.allowed_command(TOOL, argv)
    assert not commands.refused_as_write(TOOL, argv)
    assert policy_allows(argv)


@pytest.mark.parametrize("argv", REFUSED, ids=" ".join)
def test_any_other_write_is_refused(argv):
    assert not commands.allowed_command(TOOL, argv)
    assert commands.refused_as_write(TOOL, argv)
    assert not policy_allows(argv)


def test_reads_are_unchanged():
    assert commands.allowed_command(TOOL, ["api", "repos/other/app"])


def test_nothing_is_added_without_the_setting():
    plain = commands.ShimmedTool(name="gh", allow_read_only=(("api",),))
    assert not commands.allowed_command(plain, ALLOWED[0])


def test_brokerd_receives_the_setting():
    (copy,) = brokerd._tools_from_serialized(brokerd._serialize_tools([TOOL]))
    assert copy == TOOL


@pytest.mark.parametrize(
    "entry",
    ["GET repos/a", "POST", "POST /repos/a", "POST repos/a?b", "POST repos//a", 7],
)
def test_a_malformed_entry_is_an_error(entry):
    with pytest.raises(ValueError, match="allow_api_writes"):
        commands.parse_tools(
            {"tools": [{**ENTRY, "allow_api_writes": [entry]}]}, source="test"
        )


@pytest.mark.parametrize(
    "change",
    [{"name": "twg"}, {"allow_read_only": []}, {"allow_api_writes": "POST a/b"}],
)
def test_the_setting_needs_a_read_only_gh_api(change):
    with pytest.raises(ValueError, match="allow_api_writes"):
        commands.parse_tools({"tools": [{**ENTRY, **change}]}, source="test")


def test_the_audit_agrees(tmp_path):
    assert audit.verdict(TOOL, ALLOWED[0], tmp_path) == "allowed"
    assert audit.verdict(TOOL, REFUSED[0], tmp_path) == "write on read-only"


def test_the_audit_reports_a_destination_flag(tmp_path):
    """The broker checks it before the allowlist, so a replay must as well."""
    argv = ["api", "repos/acme/app", "--hostname", "example.com"]
    assert audit.verdict(TOOL, argv, tmp_path) == "destination flag"


def test_uv_can_read_the_pythons_it_installed(tmp_path, monkeypatch):
    pythons = tmp_path / "pythons"
    monkeypatch.setenv("UV_PYTHON_INSTALL_DIR", str(pythons))
    assert pythons not in sandbox._runtime_read_paths(["sh"])
    pythons.mkdir()
    assert pythons in sandbox._runtime_read_paths(["sh"])


@pytest.mark.parametrize("data_home", [None, "data"])
def test_the_default_uv_python_directory(tmp_path, monkeypatch, data_home):
    monkeypatch.delenv("UV_PYTHON_INSTALL_DIR", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    base = tmp_path / ".local/share"
    if data_home:
        base = tmp_path / data_home
        monkeypatch.setenv("XDG_DATA_HOME", str(base))
    (base / "uv/python").mkdir(parents=True)
    assert base / "uv/python" in sandbox._runtime_read_paths(["sh"])

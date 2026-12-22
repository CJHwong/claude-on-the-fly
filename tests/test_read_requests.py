"""What `allow_read_only` admits: the shapes gh was measured to send as a write
(gh 2.107.0 against a local server), and GraphQL reads."""

import pytest

from claude_on_the_fly.commands import ShimmedTool, allowed_command, refused_as_write
from claude_on_the_fly.policy import Verdict, from_legacy

GH = ShimmedTool(name="gh", allow_read_only=(("api",),))
URL = "repos/o/r"


def policy_verdict(program, argv):
    policy = from_legacy(commands_tools=[{"name": program, "allow_read_only": ["api"]}])
    return policy.decide_command([program, *argv]).verdict


WRITES = [
    ["api", URL, "-iXDELETE"],
    ["api", URL, "-iX", "DELETE"],
    ["api", URL, "-if", "a=b"],
    ["api", URL, "-ifa=b"],
    ["api", URL, "-iFa=b"],
    ["api", URL, "-XGET", "-iXPOST"],
    ["api", URL, "-q", "-XGET", "-f", "a=b"],
    ["api", URL, "--jq", "--method=GET", "-f", "a=b"],
    ["api", URL, "-iq", "-XGET", "-f", "a=b"],
]
READS = [
    ["api", URL, "-i"],
    ["api", URL, "--paginate", "-X", "GET", "-f", "a=b"],
    ["api", URL, "-i", "-XGET", "-f", "a=b"],
    ["api", URL, "--jq", ".fX", "-XGET", "-f", "a=b"],
    ["api", URL, "-q.fX"],
    ["api", URL, "--jq", "--method=GET"],
]
GRAPHQL_READS = [
    ["-f", "query=query { viewer { login } }"],
    ["-fquery={ viewer { login } }"],
    ["--raw-field=query=query($n:Int!){a(n:$n){b}}", "-F", "n=1"],
    ["-X", "POST", "-F", "query=# note\n query Q { a } fragment F on T { b }"],
    ["-f", 'query={ search(query: "mutation subscription") { a } }', "--jq", ".data"],
    ["-f", 'query={ a(b: """mutation "x" """) }'],
    ["-f", "query=fragment F on T { b } query Q { ...F }"],
]
GRAPHQL_WRITES = [
    ["-f", "query=mutation { a }"],
    ["-f", "query=query Q { a } mutation M { b }", "-f", "operationName=M"],
    ["-f", "query=subscription { a }"],
    ["-f", "query=# query\nmutation { a }"],
    ["-f", 'query={ a(b: "x) } mutation { c }'],
    ["-f", "query={ a }", "-f", "query=mutation { b }"],
    ["-f", "query={ a }", "-f", "query[]=mutation { b }"],
    ["-F", "query=@q.graphql"],
    ["-f", "query={ a }", "--input", "body.json"],
    ["-f", "a=b"],
    ["-f"],
    ["-X", "DELETE", "-f", "query={ a }"],
    ["-iXDELETE", "-f", "query={ a }"],
]


@pytest.mark.parametrize("argv", WRITES, ids=" ".join)
def test_a_write_gh_would_send_is_refused(argv):
    assert not allowed_command(GH, argv)
    assert refused_as_write(GH, argv)
    assert policy_verdict("gh", argv) is not Verdict.ALLOW


@pytest.mark.parametrize("argv", READS, ids=" ".join)
def test_a_read_stays_admitted(argv):
    assert allowed_command(GH, argv)
    assert not refused_as_write(GH, argv)
    assert policy_verdict("gh", argv) is Verdict.ALLOW


@pytest.mark.parametrize("extra", GRAPHQL_READS, ids=" ".join)
def test_a_graphql_query_is_a_read(extra):
    argv = ["api", "graphql", *extra]
    assert allowed_command(GH, argv)
    assert not refused_as_write(GH, argv)
    assert policy_verdict("gh", argv) is Verdict.ALLOW


@pytest.mark.parametrize("extra", GRAPHQL_WRITES, ids=" ".join)
def test_any_other_graphql_call_is_refused(extra):
    argv = ["api", "graphql", *extra]
    assert not allowed_command(GH, argv)
    assert refused_as_write(GH, argv)
    assert policy_verdict("gh", argv) is not Verdict.ALLOW


def test_a_query_parameter_elsewhere_is_still_a_post():
    assert not allowed_command(GH, ["api", URL, "-f", "query={ a }"])


def test_another_tool_gets_no_graphql_reading():
    argv = ["api", "graphql", "-f", "query={ a }"]
    assert not allowed_command(ShimmedTool(name="x", allow_read_only=(("api",),)), argv)
    assert policy_verdict("x", argv) is not Verdict.ALLOW

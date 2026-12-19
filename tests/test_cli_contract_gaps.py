"""Gap tests for cli_contract field resolution on wrongly-typed parents."""

from __future__ import annotations

from claude_on_the_fly import cli_contract
from claude_on_the_fly.cli_contract import FieldSpec


def test_describe_names_the_type_of_an_unexpected_value():
    assert cli_contract._describe((1, 2)) == "tuple"
    assert cli_contract._describe(b"x") == "bytes"


def test_star_over_a_non_dict_is_not_found_and_keeps_the_parent():
    assert cli_contract._resolve("text", ["*"], "modelUsage") == [
        (False, "text", "modelUsage")
    ]


def test_list_expansion_with_a_missing_name_reports_the_concrete_path():
    assert cli_contract._resolve({}, ["skills[]"], "") == [(False, {}, "skills")]
    assert cli_contract._resolve({"a": 1}, ["skills[]"], "msg") == [
        (False, {"a": 1}, "msg.skills")
    ]


def test_list_expansion_over_a_non_list_is_not_found():
    assert cli_contract._resolve({"skills": "nope"}, ["skills[]"], "") == [
        (False, "nope", "skills")
    ]


def test_bare_list_expansion_over_a_non_list_is_not_found():
    # `[]` alone (empty name) expands the value at the current path.
    assert cli_contract._resolve({"a": 1}, ["[]"], "root") == [
        (False, {"a": 1}, "root")
    ]


def test_a_required_field_under_a_non_dict_reports_unreachable():
    problems = cli_contract._field_problems(
        {"usage": "oops"},
        [FieldSpec("usage.input_tokens", "int")],
        "result",
    )
    assert problems == [
        "result: field 'usage.input_tokens' expected int, got "
        "unreachable under str 'oops'"
    ]

import hashlib
import json
import shlex

import pytest

from claude_on_the_fly import verified_reply as vr
from claude_on_the_fly.agent import Response


@pytest.fixture
def run(tmp_path):
    script = tmp_path / "format_confirmation.py"
    script.write_text("""import sys, hashlib
block = sys.argv[2] + "\\n\\nRendered block."
print(block + "\\n\\n[[cotf:verified-reply:" + hashlib.sha256(block.encode()).hexdigest() + "]]")
""")
    pin = vr.FormatterPin(script, hashlib.sha256(script.read_bytes()).hexdigest())
    argv = ("uv", "run", "--script", str(script), "--question", "Which document?")
    block = "Which document?\n\nRendered block."
    marker = (
        "[[cotf:verified-reply:" + hashlib.sha256(block.encode()).hexdigest() + "]]"
    )
    return (
        pin,
        vr.Execution("call-one", argv, f"{block}\n\n{marker}\n", 0),
        block,
        marker,
    )


class RecordingFrontend:
    def __init__(self):
        self.sent = []

    async def send(self, chat_id, response):
        self.sent.append((chat_id, response))
        return []


async def test_final_reply_preserves_sibling_and_carries_receipt(run):
    pin, execution, block, marker = run
    frontend = RecordingFrontend()
    response = Response(
        body="Sibling result.\n\n" + marker,
        verified_reply=vr.Delivery(pin, (execution,)),
    )
    await vr.send_verified(frontend, 123, response)
    actual = frontend.sent[0][1]
    assert actual.body == "Sibling result.\n\n" + block
    assert actual.delivery_receipt["call_ids"] == ["call-one"]
    assert actual.delivery_receipt["formatter_sha256"] == pin.sha256
    assert (
        actual.delivery_receipt["raw_sha256"]
        != actual.delivery_receipt["delivered_sha256"]
    )
    assert response.body.endswith(marker)


@pytest.mark.parametrize(
    "case", ["missing", "double", "stale", "inline", "bad_output", "changed_script"]
)
async def test_invalid_reply_never_reaches_frontend(run, case):
    pin, execution, block, marker = run
    body = marker
    executions = (execution,)
    if case == "missing":
        body = "Approximate prose."
    if case == "double":
        body = marker + "\n" + marker
    if case == "stale":
        executions = ()
    if case == "inline":
        body = "Read this: " + marker
    if case == "bad_output":
        executions = (
            vr.Execution(execution.call_id, execution.argv, block + "spoof", 0),
        )
    if case == "changed_script":
        pin.path.write_text('raise AssertionError("changed script must never execute")')
    frontend = RecordingFrontend()
    with pytest.raises(vr.DeliveryError):
        await vr.send_verified(
            frontend,
            123,
            Response(body=body, verified_reply=vr.Delivery(pin, executions)),
        )
    assert not frontend.sent


def test_canonical_block_is_idempotent(run):
    pin, execution, block, marker = run
    assert vr.compose(block, [execution], pin) == block
    assert vr.compose(block + "\n\n" + marker, [execution], pin) == block


def test_native_pair_rejects_untrusted_prose_and_javascript(run):
    pin, execution, _, _ = run
    start = {
        "type": "event_msg",
        "payload": {"type": "task_started", "turn_id": "turn-1"},
    }
    code = (
        "text(await tools.exec_command("
        + json.dumps({"cmd": shlex.join(execution.argv)})
        + "))"
    )

    def record(kind, **fields):
        return {
            "type": "response_item",
            "payload": {
                "type": kind,
                "call_id": execution.call_id,
                "internal_chat_message_metadata_passthrough": {"turn_id": "turn-1"},
                **fields,
            },
        }

    call = record("custom_tool_call", namespace="functions", name="exec", input=code)
    output = record(
        "custom_tool_call_output",
        output=[
            {
                "type": "input_text",
                "text": "Script completed\nWall time 0.0 seconds\nOutput:\n",
            },
            {
                "type": "input_text",
                "text": json.dumps({"exit_code": 0, "output": execution.stdout}),
            },
        ],
    )
    assert vr.observations([start, call, output], pin) == (execution,)
    with pytest.raises(vr.DeliveryError, match="no matching registered call"):
        vr.observations(
            [start, record("message", role="assistant", text=str(call)), output], pin
        )
    for bad in [
        code + "; text('spoof')",
        code.replace("text(await", "text('spoof'); text(await"),
    ]:
        with pytest.raises(vr.DeliveryError):
            vr.observations(
                [
                    start,
                    record(
                        "custom_tool_call",
                        namespace="functions",
                        name="exec",
                        input=bad,
                    ),
                    output,
                ],
                pin,
            )


def test_operator_pin(run, monkeypatch):
    pin, *_ = run
    monkeypatch.setattr(vr.settings, "operator", lambda key: {})
    assert vr.configured() is None
    monkeypatch.setattr(
        vr.settings,
        "operator",
        lambda key: {"path": str(pin.path), "sha256": pin.sha256},
    )
    assert vr.configured() == pin
    monkeypatch.setattr(vr.settings, "operator", lambda key: {"path": "./untrusted"})
    with pytest.raises(vr.DeliveryError, match="absolute"):
        vr.configured()


def test_errors_before_reproduction(run):
    from dataclasses import replace

    pin, execution, block, marker = run
    for argv in [
        ("python", *execution.argv[1:]),
        execution.argv[:4],
        (*execution.argv[:5], " "),
        (*execution.argv, "--language", "xx"),
    ]:
        with pytest.raises(vr.DeliveryError):
            vr.compose(marker, [replace(execution, argv=argv)], pin)
    with pytest.raises(vr.DeliveryError, match="failed"):
        vr.compose(marker, [replace(execution, exit_code=1)], pin)
    with pytest.raises(vr.DeliveryError, match="duplicate"):
        vr.compose(block, [execution, execution], pin)
    with pytest.raises(vr.DeliveryError, match="ambiguous"):
        vr.compose(block + "\nSibling\n" + marker, [execution], pin)
    explicit = replace(execution, argv=(*execution.argv, "--delivery-marker"))
    assert vr.compose(marker, [explicit], pin) == block
    pin.path.unlink()
    with pytest.raises(vr.DeliveryError, match="reproduction"):
        vr.compose(marker, [execution], pin)


def test_shell_forms_and_scope(run):
    pin, execution, *_ = run

    def parse(cmd, **kwargs):
        code = (
            "text(await tools.exec_command(" + json.dumps({"cmd": cmd, **kwargs}) + "))"
        )
        return vr._command_argv(code, pin)

    assert (
        parse(
            'uv run --script "$COTF_VERIFIED_REPLY_FORMATTER_PATH" --question "Which document?"'
        )
        == execution.argv
    )
    assert parse(shlex.join(execution.argv) + " --plain") is None
    assert parse("echo hello") is None
    for cmd in (
        shlex.join(execution.argv) + " ; true",
        shlex.join(execution.argv).replace("uv run", "echo uv run"),
    ):
        with pytest.raises(vr.DeliveryError):
            parse(cmd)
    with pytest.raises(vr.DeliveryError):
        parse(shlex.join(execution.argv), shell="/bin/invalid")
    installed = vr.FormatterPin(pin.path.parent / "scripts" / pin.path.name, pin.sha256)
    code = (
        "text(await tools.exec_command("
        + json.dumps(
            {
                "cmd": f'uv run --script "${{CLAUDE_PLUGIN_ROOT}}/scripts/{pin.path.name}" --question "Which field?"'
            }
        )
        + "))"
    )
    assert vr._command_argv(code, installed, str(installed.path.parent.parent))[
        3
    ] == str(installed.path)
    with pytest.raises(vr.DeliveryError):
        vr._command_argv(code, installed, "/other")


def test_foreign_turn_and_incomplete_tool_observation(run):
    pin, execution, *_ = run
    call = {
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call",
            "namespace": "functions",
            "name": "exec",
            "call_id": "c",
            "input": "text(await tools.exec_command("
            + json.dumps({"cmd": shlex.join(execution.argv)})
            + "))",
            "internal_chat_message_metadata_passthrough": {"turn_id": "t"},
        },
    }
    start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}}
    assert (
        vr.observations(
            [
                {
                    "type": "event_msg",
                    "payload": {"type": "task_started", "turn_id": "other"},
                },
                call,
            ],
            pin,
        )
        == ()
    )
    with pytest.raises(vr.DeliveryError, match="missing"):
        vr.observations([start, call], pin)
    with pytest.raises(vr.DeliveryError, match="identity"):
        vr.observations([start, call, call], pin)
    for output in (
        [],
        [{"type": "input_text", "text": "spoof"}, {"type": "input_text", "text": "{}"}],
        [
            {"type": "input_text", "text": "Script completed\n"},
            {"type": "input_text", "text": "{}"},
        ],
        [
            {"type": "input_text", "text": "Script completed\n"},
            {"type": "input_text", "text": '{"output":1,"exit_code":"0"}'},
        ],
    ):
        with pytest.raises(vr.DeliveryError, match="invalid native"):
            vr._output({"output": output})


def test_unmatched_marked_process_result_is_rejected_even_if_reply_omits_marker(run):
    pin, _, _, marker = run
    start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}}
    output = {
        "type": "response_item",
        "payload": {
            "type": "custom_tool_call_output",
            "internal_chat_message_metadata_passthrough": {"turn_id": "t"},
            "call_id": "foreign-call",
            "output": [{"type": "input_text", "text": marker}],
        },
    }
    with pytest.raises(vr.DeliveryError, match="no matching registered call"):
        vr.observations([start, output], pin)


async def test_repeated_pure_execution_preserves_all_receipts_and_delivers_one_block(
    run,
):
    from dataclasses import replace

    pin, execution, block, marker = run
    repeated = replace(execution, call_id="call-two")
    frontend = RecordingFrontend()
    raw = f"Sibling ask.\n\n{marker}"
    await vr.send_verified(
        frontend,
        1,
        Response(body=raw, verified_reply=vr.Delivery(pin, (execution, repeated))),
    )
    delivered = frontend.sent[0][1]
    assert delivered.body == f"Sibling ask.\n\n{block}"
    assert delivered.delivery_receipt["call_ids"] == ["call-one", "call-two"]
    assert (
        delivered.delivery_receipt["stdout_sha256"] == [vr.digest(execution.stdout)] * 2
    )


def test_shared_marker_still_requires_equivalent_calls_and_unambiguous_placement(run):
    from dataclasses import replace

    pin, execution, block, marker = run
    repeated = replace(execution, call_id="call-two")
    for body, other in [
        (marker + "\n" + marker, repeated),
        (block + "\n" + block, repeated),
        (marker, replace(repeated, argv=(*execution.argv, "--language", "en"))),
        (marker, replace(repeated, stdout=execution.stdout + "changed")),
    ]:
        with pytest.raises(vr.DeliveryError):
            vr.compose(body, [execution, other], pin)


@pytest.fixture
def complete_run(tmp_path):
    script = tmp_path / "formatter.py"
    script.write_text("""import argparse, hashlib
p = argparse.ArgumentParser()
p.add_argument('--question')
p.add_argument('--reply-before')
p.add_argument('--reply-after')
p.add_argument('--delivery-marker', action='store_true')
a = p.parse_args()
parts = [a.reply_before, a.question, 'Open the document and confirm the selection.', a.reply_after]
body = '\\n\\n'.join(part.strip() for part in parts if part)
print(body + '\\n\\n[[cotf:verified-reply:' + hashlib.sha256(body.encode()).hexdigest() + ']]')
""")
    pin = vr.FormatterPin(script, hashlib.sha256(script.read_bytes()).hexdigest())
    before = "## First request\n\nTwo asks.\n\nThe document is awaiting review."
    after = "## Second ask\n\nThe second document stays open."
    question = "Which document?"
    body = "\n\n".join(
        [
            before,
            question,
            "Open the document and confirm the selection.",
            after,
        ]
    )
    argv = (
        "uv",
        "run",
        "--script",
        str(script),
        "--question",
        question,
        "--reply-before",
        before,
        "--reply-after",
        after,
    )
    stdout = body + "\n\n" + vr.MARKER + vr.digest(body) + "]]\n"
    return pin, vr.Execution("whole", argv, stdout, 0), body


async def test_complete_submission_delivers_verified_body_without_marker(complete_run):
    from dataclasses import replace

    pin, call, body = complete_run
    raw = "The document can open after confirmation."
    frontend = RecordingFrontend()
    repeated = replace(call, call_id="equivalent")
    initial = Response(body=raw, verified_reply=vr.Delivery(pin, (call, repeated)))
    await vr.send_verified(frontend, 1, initial)
    actual = frontend.sent[0][1]
    assert actual.body == body
    assert actual.delivery_receipt["delivery_mode"] == "complete_reply"
    assert actual.delivery_receipt["call_ids"] == ["whole", "equivalent"]
    assert initial.body == raw
    assert actual.delivery_receipt["raw_sha256"] == vr.digest(raw)


def test_whole_response_requires_a_unique_verified_commit(complete_run):
    from dataclasses import replace

    pin, call, body = complete_run
    legacy_argv = call.argv[:6]
    legacy_body = "Which document?\n\nOpen the document and confirm the selection."
    legacy = vr.Execution(
        "legacy",
        legacy_argv,
        legacy_body + "\n\n" + vr.MARKER + vr.digest(legacy_body) + "]]\n",
        0,
    )
    for calls in ((legacy, call), (call, legacy)):
        with pytest.raises(vr.DeliveryError):
            vr.compose(legacy_body, calls, pin)
    second_body = body.replace("Two asks.", "Other assessment.")
    second = replace(
        call,
        call_id="other",
        argv=(
            *call.argv[:7],
            call.argv[7].replace("Two asks.", "Other assessment."),
            *call.argv[8:],
        ),
        stdout=second_body + "\n\n" + vr.MARKER + vr.digest(second_body) + "]]\n",
    )
    with pytest.raises(vr.DeliveryError):
        vr.compose("", [call, second], pin)
    for invalid in (
        ["--reply-before", ""],
        ["--reply-before", "ok", "--reply-before", "again"],
        ["--reply-before", "x\x7f"],
        ["--reply-before", "ok", "--reply-after", ""],
        ["--reply-before", "x" * 10000, "--reply-after", "y" * 10000],
        ["--reply-after", "orphan"],
    ):
        with pytest.raises(vr.DeliveryError):
            vr.compose("", [replace(call, argv=(*legacy_argv, *invalid))], pin)


def test_multiline_native_submission_and_turn_freshness(complete_run):
    pin, call, _ = complete_run
    start = {"type": "event_msg", "payload": {"type": "task_started", "turn_id": "t"}}

    def item(kind, identity, **fields):
        return {
            "type": "response_item",
            "payload": {
                "type": kind,
                "call_id": identity,
                "internal_chat_message_metadata_passthrough": {"turn_id": "t"},
                **fields,
            },
        }

    def native(cmd):
        return "text(await tools.exec_command(" + json.dumps({"cmd": cmd}) + "))"

    execute = item(
        "custom_tool_call",
        "whole",
        namespace="functions",
        name="exec",
        input=native(shlex.join(call.argv)),
    )
    output = item(
        "custom_tool_call_output",
        "whole",
        output=[
            {"type": "input_text", "text": "Script completed\n"},
            {
                "type": "input_text",
                "text": json.dumps({"exit_code": 0, "output": call.stdout}),
            },
        ],
    )
    other = item("function_call", "update", name="another_tool")
    done = item("function_call_output", "update", output="OK")
    assert vr.observations([start, other, done, execute, output], pin) == (call,)
    for records in (
        [start, other, execute, output, done],
        [start, execute, other, output, done],
        [start, execute, output, other, done],
    ):
        with pytest.raises(vr.DeliveryError):
            vr.observations(records, pin)
    with pytest.raises(vr.DeliveryError):
        vr._command_argv(native(shlex.join(call.argv) + "\ngit status"), pin)

    late_input = item("message", None, role="user", content="Updated answer.")
    with pytest.raises(vr.DeliveryError, match="user input"):
        vr.observations([start, execute, output, late_input], pin)
    for event in (other, done):
        del event["payload"]["internal_chat_message_metadata_passthrough"]
    with pytest.raises(vr.DeliveryError, match="unscoped"):
        vr.observations([start, execute, output, other], pin)
    assert vr.observations([start, other, done, execute, output], pin) == (call,)
    with pytest.raises(vr.DeliveryError, match="invalid formatter arguments"):
        vr.compose(
            "",
            [vr.Execution("wrong", (*call.argv, "--unexpected"), call.stdout, 0)],
            pin,
        )

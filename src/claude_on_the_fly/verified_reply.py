"""Verify an opt-in formatter result before sending the current Codex reply."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import shlex
import subprocess
import sys
import tempfile
import threading
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from claude_on_the_fly import settings

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from claude_on_the_fly.agent import Response
    from claude_on_the_fly.protocol import Frontend

MARKER = "[[cotf:verified-reply:"
DIGEST_ENV = "COTF_VERIFIED_REPLY_FORMATTER_SHA256"
PATH_ENV = "COTF_VERIFIED_REPLY_FORMATTER_PATH"

# Shell concatenation of literal fragments is safe (including shlex.quote's
# apostrophe spelling). Dollar expansion, backticks, redirection and operators
# have no literal meaning outside single quotes.
_LITERAL = r"""(?>[a-zA-Z0-9_@%+=:,./-]+|'[^'\r]*'|"[^"\\$`!\r]*")+"""
_LITERAL_COMMAND = re.compile(rf"{_LITERAL}(?:[ \t]+{_LITERAL})*")


class DeliveryError(ValueError):
    public_message = "I could not verify the pending confirmation block. The response is withheld. The host recorded a delivery error."


@dataclass(frozen=True)
class FormatterPin:
    path: Path
    sha256: str


@dataclass(frozen=True)
class Execution:
    call_id: str
    argv: tuple[str, ...]
    stdout: str
    exit_code: int


@dataclass(frozen=True)
class Delivery:
    pin: FormatterPin
    executions: tuple[Execution, ...]


def configured() -> FormatterPin | None:
    config = settings.operator("verified_reply")
    if not config:
        return None
    path = Path(str(config.get("path", "")))
    digest = str(config.get("sha256", ""))
    if not path.is_absolute() or not re.fullmatch("[0-9a-f]{64}", digest):
        raise DeliveryError(
            "verified_reply needs an absolute path and lowercase SHA-256"
        )
    return FormatterPin(path, digest)


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _options(argv: tuple[str, ...]) -> dict[str, str]:
    options = {}
    args = iter(argv[4:])
    for flag in args:
        if flag in options:
            raise DeliveryError("duplicate formatter argument")
        if flag == "--delivery-marker":
            options[flag] = ""
            continue
        value = next(args, None)
        if (
            flag not in {"--question", "--language", "--reply-before", "--reply-after"}
            or value is None
        ):
            raise DeliveryError("invalid formatter arguments")
        options[flag] = value
    return options


def _reproduce(script: bytes, args: tuple[str, ...]) -> str:
    """Re-run the pinned formatter bytes, in the parse sandbox when possible.

    The digest pin already proves these are the approved bytes; the sandbox
    is defense in depth so a formatter that is not as pure as claimed cannot
    read the host or reach the network during reproduction. Sync wrapper:
    compose() is synchronous (and may be called from a thread with a running
    loop), so the async sandbox runs in its own thread.

    When no sandbox mechanism exists on this host, fall back to the previous
    host shape -- empty env, cwd=/, `python -I -S` -- with a warning, rather
    than withholding every verified reply on such a host. The pin, empty env
    and isolated interpreter still bound that path; the warning names the
    missing layer.
    """
    from claude_on_the_fly.parse_sandbox import (
        ParseSandboxUnavailable,
        run_parse_sandbox,
    )

    argv = [sys.executable, "-I", "-S", "-", *args]
    outcome: dict[str, object] = {}

    def run_in_thread() -> None:
        async def run() -> str:
            with tempfile.TemporaryDirectory(prefix="cotf-formatter-") as scratch:
                result = await run_parse_sandbox(
                    argv,
                    output_dir=Path(scratch) / "out",
                    timeout=5,
                    max_output_bytes=65536,
                    stdin_bytes=script,
                )
            if result.timed_out or result.returncode != 0:
                raise DeliveryError("formatter reproduction failed")
            return result.stdout.decode()

        try:
            outcome["value"] = asyncio.run(run())
        except BaseException as exc:  # re-raised in the caller thread
            outcome["error"] = exc

    thread = threading.Thread(target=run_in_thread, daemon=True)
    thread.start()
    thread.join(timeout=15)
    if thread.is_alive():
        raise DeliveryError("formatter reproduction timed out")
    error = outcome.get("error")
    if error is None:
        return str(outcome["value"])
    if not isinstance(error, ParseSandboxUnavailable):
        cause = error if isinstance(error, BaseException) else None
        raise DeliveryError("formatter reproduction failed") from cause
    logger.warning(
        "verified_reply: parse sandbox unavailable (%s); reproducing the "
        "pinned formatter on the host with an empty environment",
        error,
    )
    result = subprocess.run(
        argv,
        input=script,
        capture_output=True,
        env={},
        cwd="/",
        timeout=5,
        check=True,
    )
    return result.stdout.decode()


def _verified_block(call: Execution, pin: FormatterPin) -> tuple[str, str]:
    argv = call.argv
    if argv[:3] != ("uv", "run", "--script") or argv[3:4] != (str(pin.path),):
        raise DeliveryError("unregistered formatter invocation")
    options = _options(argv)
    question = options.get("--question", "")
    if (
        not question.strip()
        or len(question.encode()) > 8192
        or MARKER in question
        or any(ord(c) < 32 for c in question)
    ):
        raise DeliveryError("invalid pending question")
    if options.get("--language", "en") not in ("en", "zh-TW"):
        raise DeliveryError("invalid confirmation language")
    whole = "--reply-before" in options
    if "--reply-after" in options and not whole:
        raise DeliveryError("reply-after needs reply-before")
    if whole:
        parts = [
            options[key]
            for key in ("--reply-before", "--reply-after")
            if key in options
        ]
        if sum(len(part.encode()) for part in parts) > 16384 or any(
            not part.strip()
            or MARKER in part
            or any((ord(c) < 32 and c not in "\t\n") or ord(c) == 127 for c in part)
            for part in parts
        ):
            raise DeliveryError("invalid complete-response text")
    limit = 32768 + 128 if whole else 16384
    if call.exit_code != 0 or len(call.stdout.encode()) > limit:
        raise DeliveryError("failed or oversized formatter output")
    try:
        with pin.path.open("rb") as stream:
            script = stream.read(65537)
        if len(script) > 65536 or hashlib.sha256(script).hexdigest() != pin.sha256:
            raise DeliveryError("formatter pin changed")
        # Execute exactly the bytes whose digest was checked. The approved
        # script is a dependency-free, pure Python formatter.
        args = (
            argv[4:]
            if "--delivery-marker" in options
            else (*argv[4:], "--delivery-marker")
        )
        expected = _reproduce(script, args)
    except (OSError, UnicodeError, subprocess.SubprocessError) as exc:
        raise DeliveryError("formatter reproduction failed") from exc
    block, separator, marker = expected.rstrip("\n").rpartition("\n\n")
    if (
        not separator
        or marker != f"{MARKER}{digest(block)}]]"
        or expected != call.stdout
    ):
        raise DeliveryError("formatter result does not match its invocation")
    return block, marker


def compose(
    body: str, executions: list[Execution] | tuple[Execution, ...], pin: FormatterPin
) -> str:
    seen_ids: set[str] = set()
    by_marker: dict[str, Execution] = {}
    blocks: dict[str, str] = {}
    for call in executions:
        block, marker = _verified_block(call, pin)
        if not call.call_id or call.call_id in seen_ids:
            raise DeliveryError("duplicate formatter receipt")
        seen_ids.add(call.call_id)
        previous = by_marker.get(marker)
        if previous is not None:
            if replace(previous, call_id=call.call_id) != call:
                raise DeliveryError("different invocations produced the same marker")
            # Preserve every execution in the receipt. A repeated pure result
            # can have only the location already verified for its first call.
            continue
        by_marker[marker] = call
        blocks[marker] = block
    # A complete invocation explicitly submits the entire response, including
    # sibling sections. Only one distinct submission can own the turn.
    if any("--reply-before" in _options(call.argv) for call in by_marker.values()):
        if len(blocks) != 1:
            raise DeliveryError("conflicting complete-response submissions")
        return next(iter(blocks.values()))
    for marker, block in blocks.items():
        matched = list(re.finditer(f"^{re.escape(block)}$", body, flags=re.MULTILINE))
        if len(matched) == 1 and not body.count(marker):
            continue
        if body.count(marker) != 1 or not re.search(
            f"^{re.escape(marker)}$", body, flags=re.MULTILINE
        ):
            raise DeliveryError("reply needs one standalone formatter marker")
        if matched:
            joined = block + "\n\n" + marker
            if len(matched) != 1 or joined not in body:
                raise DeliveryError("ambiguous formatter block")
            body = body.replace(joined, block, 1)
        else:
            body = body.replace(marker, block, 1)
    if MARKER in body:
        raise DeliveryError("reply contains a marker without a verified invocation")
    return body


async def send_verified(
    frontend: Frontend, chat_id: int, response: Response
) -> list[Path] | None:
    delivery = response.verified_reply
    if delivery is not None:
        body = await asyncio.to_thread(
            compose, response.body, delivery.executions, delivery.pin
        )
        if delivery.executions:
            receipt = {
                "status": "verified",
                "raw_sha256": digest(response.body),
                "delivered_sha256": digest(body),
                "formatter_sha256": delivery.pin.sha256,
                "call_ids": [call.call_id for call in delivery.executions],
                "stdout_sha256": [digest(call.stdout) for call in delivery.executions],
            }
            if "--reply-before" in _options(delivery.executions[0].argv):
                receipt["delivery_mode"] = "complete_reply"
            response = replace(response, body=body, delivery_receipt=receipt)
    return await frontend.send(chat_id, response)


def _command_argv(
    code: str, pin: FormatterPin, plugin_root: str | None = None
) -> tuple[str, ...] | None:
    if not (pin.path.name in code or PATH_ENV in code) or "--script" not in code:
        return None
    # Only a single direct call can attest its own returned bytes. JavaScript
    # that rewrites the result or executes additional commands has no receipt.
    match = re.fullmatch(
        r"\s*text\(\s*await\s+tools\.exec_command\((\{.*\})\)\s*\)\s*;?\s*",
        code,
        re.DOTALL,
    )
    if not match:
        raise DeliveryError("unsupported formatter tool expression")
    try:
        # Codex often uses unquoted keys in otherwise JSON-shaped arguments.
        source = re.sub(
            r"([{,])\s*(cmd|login|yield_time_ms|max_output_tokens|workdir)\s*:",
            r'\1"\2":',
            match[1],
        )
        params = json.loads(source)
        if not isinstance(params, dict) or set(params) - {
            "cmd",
            "login",
            "yield_time_ms",
            "max_output_tokens",
            "workdir",
        }:
            raise DeliveryError("unsupported formatter tool parameters")
        command = params["cmd"]
        # Resolve only the process-scoped anchors the trusted launcher bound.
        # Never evaluate the model's command or source its shell environment.
        pinned_word = shlex.quote(str(pin.path))
        for variable in ("$" + PATH_ENV, "${" + PATH_ENV + "}"):
            command = command.replace(
                'uv run --script "' + variable + '" ',
                "uv run --script " + pinned_word + " ",
                1,
            )
        if plugin_root and Path(plugin_root) / "scripts" / pin.path.name == pin.path:
            anchor = '"${CLAUDE_PLUGIN_ROOT}/scripts/' + pin.path.name + '"'
            command = command.replace(
                "uv run --script " + anchor + " ",
                "uv run --script " + pinned_word + " ",
                1,
            )
        if len(command) > 65536 or not _LITERAL_COMMAND.fullmatch(command):
            raise ValueError("nonliteral shell command")
        words = tuple(shlex.split(command))
    except (KeyError, TypeError, ValueError) as error:
        raise DeliveryError("invalid literal formatter command") from error
    if words[:4] != (
        "uv",
        "run",
        "--script",
        str(pin.path),
    ):
        raise DeliveryError(
            "formatter shell command is not a single literal invocation"
        )
    # An unsupported reply language opts out of deterministic delivery before
    # the formatter runs. The skill translates its plain result for the user.
    if len(words) == 7 and words[4] == "--question" and words[6] == "--plain":
        return None
    return words


def _output(record: dict) -> tuple[str, int]:
    try:
        header, body = record["output"]
        if (
            header["type"] != "input_text"
            or not header["text"].startswith("Script completed\n")
            or body["type"] != "input_text"
        ):
            raise ValueError("unsupported tool result envelope")
        output = json.loads(body["text"])
        if (
            not isinstance(output["output"], str)
            or type(output["exit_code"]) is not int
        ):
            raise ValueError("incomplete process result")
        return output["output"], output["exit_code"]
    except (ValueError, KeyError, TypeError) as error:
        raise DeliveryError("invalid native formatter result") from error


def observations(
    records: list[dict], pin: FormatterPin, *, plugin_root: str | None = None
) -> tuple[Execution, ...]:
    """Read only tool records from the new bytes the turn follower observed."""
    turn_id = None
    pending: dict[str, tuple[str, ...]] = {}
    completed: list[Execution] = []
    active_tools: set[str] = set()
    submitted = False
    for record in records:
        item = record.get("payload") or {}
        kind = item.get("type")
        if record.get("type") == "event_msg" and kind == "task_started":
            turn_id = item.get("turn_id")
            pending.clear()
            completed.clear()
            active_tools.clear()
            submitted = False
        if not turn_id or record.get("type") != "response_item":
            continue
        record_turn = (
            item.get("internal_chat_message_metadata_passthrough") or {}
        ).get("turn_id")
        is_tool = isinstance(kind, str) and kind.endswith("_call")
        if record_turn != turn_id:
            if not record_turn and is_tool:
                if submitted:
                    raise DeliveryError("unscoped tool followed complete submission")
                active_tools.add(item.get("call_id") or "")
            elif not record_turn and kind in (
                "function_call_output",
                "custom_tool_call_output",
            ):
                active_tools.discard(item.get("call_id"))
            continue
        if submitted and kind == "message" and item.get("role") == "user":
            raise DeliveryError("user input followed complete response")
        call_id = item.get("call_id")
        argv = None
        if (
            kind == "custom_tool_call"
            and item.get("namespace") == "functions"
            and item.get("name") == "exec"
        ):
            argv = _command_argv(item.get("input", ""), pin, plugin_root)
            if argv is not None:
                if (
                    not isinstance(call_id, str)
                    or not call_id
                    or call_id in pending
                    or any(c.call_id == call_id for c in completed)
                ):
                    raise DeliveryError("ambiguous formatter call identity")
                pending[call_id] = argv
        if is_tool:
            if argv is not None and "--reply-before" in _options(argv):
                if active_tools:
                    raise DeliveryError(
                        "complete response submitted with a tool still active"
                    )
                submitted = True
            elif submitted:
                raise DeliveryError("tool activity followed complete response")
            active_tools.add(call_id or "")
        elif kind in ("function_call_output", "custom_tool_call_output"):
            active_tools.discard(call_id)
        if kind != "custom_tool_call_output":
            continue
        if call_id in pending:
            stdout, status = _output(item)
            completed.append(Execution(call_id, pending.pop(call_id), stdout, status))
        elif re.search(
            r"\[\[cotf:verified-reply:[a-f0-9]{64}\]\]", str(item.get("output", ""))
        ):
            # A real tool returned a delivery marker through an unsupported
            # invocation. Withhold even if the final model message omitted it.
            raise DeliveryError("formatter result has no matching registered call")
    if pending:
        raise DeliveryError("missing formatter process result")
    return tuple(completed)

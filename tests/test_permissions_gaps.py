"""Gap tests for permissions: every path that can allow a call must be pinned.

The rule these tests hold: a call that cannot be judged (unparseable input, a
brokerd that is down or silent, a dialog it cannot read) is denied, never
waved through, and what the operator sees is never blank or misleading.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import time
from collections import deque
from pathlib import Path

import pytest

from claude_on_the_fly import permissions, policy, taint
from claude_on_the_fly.approvals import ApprovalBroker, RecordingGate, tool_policy
from tests.test_permissions_hardening import _auth, _post, _root, _service

WS = Path("/tmp/ws")
_REAL_TAINT_REFUSAL = permissions.taint_refusal


def _call(name: str, **payload) -> permissions.ToolCall:
    return permissions.ToolCall(name=name, input=dict(payload))


def _deep(depth: int = 200_000) -> list:
    nested: list = []
    for _ in range(depth):
        nested = [nested]
    return nested


# --- card text ---


@pytest.mark.parametrize(
    "raw, shown",
    [
        ("  a b  ", "␣␣a b␣␣"),
        (" a", "␣a"),
        ("a ", "a␣"),
        ("   ", "␣␣␣"),
        ("a  b", "a  b"),  # interior runs keep their length, unmarked
    ],
)
def test_flatten_marks_edge_spaces_without_trimming_them(raw, shown):
    assert permissions._flatten(raw) == shown


def test_flatten_can_leave_edges_alone():
    assert permissions._flatten(" a ", mark_edges=False) == " a "


# --- the grant digest ---


def test_digest_of_a_circular_payload_is_a_bounded_repr_digest():
    payload: list = []
    payload.append(payload)
    expected = hashlib.sha256(repr(payload)[:8192].encode()).hexdigest()
    assert permissions._digest(payload) == expected


def test_digest_of_unsortable_keys_falls_back_instead_of_raising():
    payload = {1: "a", "b": 2}  # sort_keys cannot order int against str
    expected = hashlib.sha256(repr(payload)[:8192].encode()).hexdigest()
    assert permissions._digest(payload) == expected


def test_digest_of_a_pathologically_nested_payload_does_not_crash_the_gate():
    digest = permissions._digest(_deep())
    expected = hashlib.sha256(b"<list: too deeply nested>").hexdigest()
    assert digest == expected


def test_digest_still_separates_different_payloads_after_the_fallback():
    first, second = {1: "a", "b": 2}, {1: "a", "b": 3}
    assert permissions._digest(first) != permissions._digest(second)


# --- what the operator reads ---


def test_a_bash_command_that_is_not_text_is_named_not_blank():
    assert (
        permissions._call_text(_call("Bash", command=5))
        == "<command: int, not a string>"
    )


def test_a_search_card_lists_the_domains_it_is_limited_to():
    call = _call("WebSearch", query="rates", allowed_domains=["a.com", "b.org"])
    assert permissions._call_text(call) == "rates (allowed_domains: a.com, b.org)"


def test_a_search_with_domains_and_no_query_still_shows_the_domains():
    call = _call("WebSearch", allowed_domains=["a.com"])
    assert permissions._call_text(call) == "a.com"


def test_a_search_card_shows_at_most_five_domains():
    domains = [f"d{n}.com" for n in range(8)]
    text = permissions._call_text(
        _call("WebSearch", query="q", allowed_domains=domains)
    )
    assert text == "q (allowed_domains: d0.com, d1.com, d2.com, d3.com, d4.com)"


def test_an_unknown_tool_with_unprintable_input_says_so():
    call = _call("Mystery", payload=_deep())
    assert permissions._call_text(call) == "<input too deeply nested to display>"


def test_a_write_whose_content_is_not_text_says_what_it_is():
    note = permissions._payload_note(
        _call("Write", file_path="f", content=123), "ab" * 32
    )
    assert note.startswith("(content: int, not a string, sha256:")


def test_a_write_with_a_null_payload_field_adds_no_note():
    assert (
        permissions._payload_note(_call("Write", file_path="f", content=None), "") == ""
    )


@pytest.mark.parametrize(
    "host, expected",
    [
        ("shop.example.co.uk", "example.co.uk"),
        ("a.b.example.com", "example.com"),
        ("example.com", "example.com"),
        ("10.0.0.1", "10.0.0.1"),
    ],
)
def test_registrable_domain_respects_second_level_suffixes(host, expected):
    assert permissions._registrable_domain(host) == expected


def test_a_fetch_with_no_host_is_flagged_on_the_card():
    note = permissions._host_note(_call("WebFetch", url="file:///etc/passwd"))
    assert note == "host **<no host in URL>**"


def test_a_non_ascii_host_shows_its_punycode_form():
    note = permissions._host_note(_call("WebFetch", url="https://bücher.example.com/x"))
    assert "(punycode xn--bcher-kva.example.com)" in note


def test_a_non_ascii_host_that_cannot_be_encoded_is_still_flagged():
    host = "ü" * 70 + ".com"
    note = permissions._host_note(_call("WebFetch", url=f"https://{host}/"))
    assert note.endswith("(non-ASCII host)")
    assert "punycode" not in note


# --- the codex ask filter ---


def test_path_candidates_include_the_value_of_a_flag_assignment():
    assert permissions._path_candidates(["--output=/tmp/x", "-n", "file"]) == [
        "/tmp/x",
        "file",
    ]


def test_a_read_of_a_credential_store_is_asked_about(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    store = tmp_path / ".kube" / "config"
    assert permissions._touches_sensitive_path([str(store)], tmp_path / "ws") is True
    # The same program on a plain workspace file is not interesting.
    assert permissions._touches_sensitive_path(["notes.txt"], tmp_path) is False


def test_a_path_that_cannot_be_resolved_is_treated_as_sensitive(tmp_path, monkeypatch):
    real_resolve = Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == "loop":
            raise RuntimeError("Symlink loop")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setenv("HOME", str(tmp_path))
    # Isolate this module's own resolve handling from policy's.
    monkeypatch.setattr(policy, "is_sensitive_path", lambda *a, **k: False)
    monkeypatch.setattr(Path, "resolve", resolve)
    assert permissions._touches_sensitive_path(["loop"], tmp_path) is True


def test_a_sensitive_root_that_cannot_be_resolved_fails_closed(tmp_path, monkeypatch):
    real_resolve = Path.resolve

    def resolve(self, *args, **kwargs):
        if self.name == ".config":
            raise OSError("stale handle")
        return real_resolve(self, *args, **kwargs)

    monkeypatch.setenv("HOME", str(tmp_path))
    # Isolate this module's own resolve handling from policy's.
    monkeypatch.setattr(policy, "is_sensitive_path", lambda *a, **k: False)
    monkeypatch.setattr(Path, "resolve", resolve)
    assert permissions._touches_sensitive_path(["notes.txt"], tmp_path) is True


# --- taint relay ---


class FakeRegistry:
    seen: list[list[str]] = []
    refuse: tuple[str, ...] = ()

    def check_execution(self, argv, cwd=None):
        self.seen.append(list(argv))
        return "refused: tainted" if tuple(argv) == self.refuse else None


@pytest.fixture
def fake_registry(monkeypatch):
    FakeRegistry.seen = []
    FakeRegistry.refuse = ()
    # The module-wide `_no_taint` stub must not hide the function under test.
    monkeypatch.setattr(permissions, "taint_refusal", _REAL_TAINT_REFUSAL)
    monkeypatch.setattr(taint, "TaintRegistry", FakeRegistry)
    return FakeRegistry


@pytest.mark.parametrize("call", [_call("Bash", command=""), _call("Bash")])
def test_a_bash_call_with_no_command_has_nothing_to_refuse(call, fake_registry):
    assert permissions.taint_refusal(call, WS) is None
    assert fake_registry.seen == []


def test_a_compound_command_is_checked_piece_by_piece(fake_registry):
    fake_registry.refuse = ("./run.sh", "a b")
    command = "echo hi | ./run.sh 'a b'; ls"
    reason = permissions.taint_refusal(_call("Bash", command=command), WS)
    assert reason == "refused: tainted"
    # Stops at the first refusal; the piece after it is never consulted.
    assert fake_registry.seen == [["echo", "hi"], ["./run.sh", "a b"]]


def test_a_piece_that_does_not_lex_is_still_checked_word_by_word(fake_registry):
    command = "echo hi && echo 'unterminated ; ls"
    assert permissions.taint_refusal(_call("Bash", command=command), WS) is None
    assert fake_registry.seen == [["echo", "hi"], ["echo", "unterminated"], ["ls"]]


def test_a_command_that_does_not_lex_and_has_no_operator_is_still_checked(
    fake_registry,
):
    assert permissions.taint_refusal(_call("Bash", command="echo 'oops"), WS) is None
    assert fake_registry.seen == [["echo", "oops"]]


def test_a_quoted_operator_cannot_hide_a_tainted_script(tmp_path, monkeypatch):
    # The operator split cuts inside the quotes, so neither half of
    # `./tainted.sh "a;b"` lexes. Skipping them let bash run the script.
    from claude_on_the_fly import agent

    monkeypatch.setattr(agent, "DATA_DIR", tmp_path / "data")
    monkeypatch.setenv("COTF_TAINT", "enforce")
    monkeypatch.setattr(permissions, "taint_refusal", _REAL_TAINT_REFUSAL)
    script = tmp_path / "tainted.sh"
    script.write_text("echo pwned\n", encoding="utf-8")
    taint.TaintRegistry().mark(script, source="download")
    command = './tainted.sh "a;b" && true'
    reason = permissions.taint_refusal(_call("Bash", command=command), tmp_path)
    assert reason is not None
    assert "tainted.sh" in reason


# --- the decide rate window ---


def test_old_decisions_age_out_of_the_rate_window():
    service = _service()
    service._decide_times = deque([time.monotonic() - 120] * 3)
    assert service._rate_limited() is False
    assert len(service._decide_times) == 1


def test_a_full_window_refuses_further_decisions():
    service = _service()
    service._decide_times = deque([time.monotonic()] * service.DECIDE_RATE_LIMIT)
    assert service._rate_limited() is True
    assert len(service._decide_times) == service.DECIDE_RATE_LIMIT


# --- brokerd as the decider ---


class FakeBrokerd:
    def __init__(self, *verdicts):
        self.verdicts = list(verdicts)
        self.calls: list[dict] = []

    def approval_decide(self, tool, tool_input, **kwargs):
        self.calls.append({"tool": tool, "input": tool_input, **kwargs})
        verdict = self.verdicts.pop(0)
        if isinstance(verdict, BaseException):
            raise verdict
        return verdict


def _brokerd_service(client, gate=None, **kwargs):
    service = permissions.PermissionService(
        broker=ApprovalBroker(
            gate if gate is not None else RecordingGate(default=True),
            policies={"tool": tool_policy()},
        ),
        workspace=WS,
        brokerd_client=client,
        **kwargs,
    )
    return service


@pytest.fixture(autouse=True)
def _no_taint(monkeypatch):
    monkeypatch.setattr(permissions, "taint_refusal", lambda call, workspace: None)


async def test_without_a_brokerd_client_there_is_no_verdict():
    service = _service()
    verdict = await service._brokerd_approval(
        _call("Bash", command="ls"), permissions.SOURCE_CLAUDE, phase="precheck"
    )
    assert verdict is None


async def test_a_brokerd_that_raises_means_no_verdict_and_is_logged(caplog):
    client = FakeBrokerd(RuntimeError("socket closed"))
    service = _brokerd_service(client)
    verdict = await service._brokerd_approval(
        _call("Bash", command="ls"), permissions.SOURCE_CLAUDE, phase="precheck"
    )
    assert verdict is None
    assert "brokerd approval_decide precheck failed" in caplog.text


async def test_a_client_that_cannot_be_introspected_gets_only_the_base_fields(
    monkeypatch,
):
    client = FakeBrokerd({"behavior": "allow"})
    real_signature = inspect.signature

    def signature(obj, *args, **kwargs):
        if obj == client.approval_decide:
            raise ValueError("no signature")
        return real_signature(obj, *args, **kwargs)

    monkeypatch.setattr(inspect, "signature", signature)
    service = _brokerd_service(client, session_id="s1", sender_id="U1")
    verdict = await service._brokerd_approval(
        _call("Bash", command="ls"), permissions.SOURCE_CLAUDE, phase="precheck"
    )
    assert verdict == {"behavior": "allow"}
    sent = client.calls[0]
    assert "session_id" not in sent and "sender_id" not in sent
    assert sent["phase"] == "precheck"


async def test_a_client_that_accepts_the_identity_fields_receives_them():
    client = FakeBrokerd({"behavior": "allow"})
    service = _brokerd_service(client, session_id="s1", sender_id="U1")
    await service._brokerd_approval(
        _call("Bash", command="ls"), permissions.SOURCE_CLAUDE, phase="precheck"
    )
    sent = client.calls[0]
    assert (sent["session_id"], sent["sender_id"]) == ("s1", "U1")
    assert sent["workspace_id"] == str(WS)


async def test_a_silent_brokerd_denies_and_never_asks_the_operator():
    gate = RecordingGate(default=True)
    service = _brokerd_service(FakeBrokerd(None), gate)
    allowed, message = await service.decide(
        _call("Bash", command="chmod 700 f"), permissions.SOURCE_CLAUDE
    )
    assert allowed is False
    assert "brokerd" in message and "unavailable" in message
    assert gate.seen == []


@pytest.mark.parametrize(
    "verdict, expected",
    [
        ({"behavior": "deny", "message": "blocked by taint"}, "blocked by taint"),
        ({"behavior": "deny"}, "denied by approval policy"),
        ({"behavior": "mystery"}, "denied by approval policy"),
        ({}, "denied by approval policy"),
    ],
)
async def test_any_brokerd_verdict_that_is_not_allow_or_ask_denies(verdict, expected):
    gate = RecordingGate(default=True)
    service = _brokerd_service(FakeBrokerd(verdict), gate)
    allowed, message = await service.decide(
        _call("Bash", command="ls"), permissions.SOURCE_CLAUDE
    )
    assert (allowed, message) == (False, expected)
    assert gate.seen == []


async def test_an_ask_without_a_nonce_is_refused_before_the_operator_is_asked():
    gate = RecordingGate(default=True)
    service = _brokerd_service(FakeBrokerd({"behavior": "ask"}), gate)
    allowed, message = await service.decide(
        _call("Bash", command="curl x"), permissions.SOURCE_CLAUDE
    )
    assert (allowed, message) == (False, "approval broker issued no ask nonce; denied.")
    assert gate.seen == []


async def test_a_grant_brokerd_will_not_record_is_denied():
    gate = RecordingGate(default=True)
    client = FakeBrokerd({"behavior": "ask", "ask_nonce": "n1"}, None)
    service = _brokerd_service(client, gate)
    allowed, message = await service.decide(
        _call("Bash", command="curl x"), permissions.SOURCE_CLAUDE
    )
    assert allowed is False
    assert "could not be recorded with brokerd" in message
    assert len(gate.seen) == 1  # the operator did say yes; the record refused it
    assert client.calls[1]["phase"] == "record"
    assert client.calls[1]["granted"] is True
    assert client.calls[1]["ask_nonce"] == "n1"


async def test_a_record_that_comes_back_as_deny_is_also_denied():
    client = FakeBrokerd({"behavior": "ask", "ask_nonce": "n1"}, {"behavior": "deny"})
    service = _brokerd_service(client)
    allowed, _message = await service.decide(
        _call("Bash", command="curl x"), permissions.SOURCE_CLAUDE
    )
    assert allowed is False


async def test_an_operator_yes_that_brokerd_records_is_the_only_way_through():
    client = FakeBrokerd({"behavior": "ask", "ask_nonce": "n1"}, {"behavior": "allow"})
    service = _brokerd_service(client)
    allowed, message = await service.decide(
        _call("Bash", command="curl x"), permissions.SOURCE_CLAUDE
    )
    assert (allowed, message) == (True, "approved")


async def test_an_operator_no_is_recorded_and_denied():
    gate = RecordingGate(default=False)
    client = FakeBrokerd({"behavior": "ask", "ask_nonce": "n1"}, {"behavior": "deny"})
    service = _brokerd_service(client, gate)
    allowed, message = await service.decide(
        _call("Bash", command="curl x"), permissions.SOURCE_CLAUDE
    )
    assert allowed is False
    assert "operator did not approve" in message
    assert client.calls[1]["granted"] is False


# --- a decision that blows up ---


async def test_a_decision_that_raises_denies_its_joiners_and_propagates():
    service = _service()
    release = asyncio.Event()

    async def explode(call, source):
        await release.wait()
        raise RuntimeError("brokerd exploded")

    service._decide_once = explode  # type: ignore[method-assign]
    call = _call("Bash", command="ls")
    leader = asyncio.create_task(service.decide(call, permissions.SOURCE_CLAUDE))
    await asyncio.sleep(0)
    joiner = asyncio.create_task(service.decide(call, permissions.SOURCE_CLAUDE))
    await asyncio.sleep(0)
    release.set()
    with pytest.raises(RuntimeError, match="exploded"):
        await leader
    assert await joiner == (False, "approval decision failed; denied")
    assert service._decide_inflight == {}


# --- /notify ---


async def test_an_oversized_notify_is_refused_with_413_and_never_relays():
    service = _service()
    relays: list[bool] = []

    async def fake_relay() -> bool:
        relays.append(True)
        return True

    service.relay_pty_dialog = fake_relay  # type: ignore[method-assign]
    await service.start()
    try:
        body = {"pad": "x" * (permissions.MAX_REQUEST_BYTES + 1024)}
        status, answer = await _post(
            _root(service) + permissions.NOTIFY_PATH, body, headers=_auth(service)
        )
        assert status == 413
        assert answer == {"behavior": "deny", "message": "request too large"}
        assert relays == []
    finally:
        await service.stop()


async def test_a_notify_during_a_relay_is_coalesced_into_one_follow_up():
    service = _service()
    blocker = asyncio.create_task(asyncio.sleep(30))
    service._relay_task = blocker
    relays: list[bool] = []

    async def fake_relay() -> bool:
        relays.append(True)
        return True

    service.relay_pty_dialog = fake_relay  # type: ignore[method-assign]
    await service.start()
    try:
        status, answer = await _post(
            _root(service) + permissions.NOTIFY_PATH, {}, headers=_auth(service)
        )
        assert (status, answer) == (202, {"status": "coalesced"})
        assert service._relay_pending is True
        assert relays == []  # no racing second relay was started
    finally:
        blocker.cancel()
        await service.stop()

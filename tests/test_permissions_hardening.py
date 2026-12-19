"""P0 hardening: authenticated decision endpoints, grants bound to the whole call.

Two holes, both about an approval covering more than the operator agreed to:

- `/decide` and `/notify` accepted anyone who could reach the loopback port,
  including a forged `source: claude` that skips cotf's own filter. Now each
  session's service requires its per-session token.
- A grant key summarised the call (write path, fetch host, unknown tool name),
  so within the TTL the agent could change the content, the URL past the host,
  or the arguments and reuse the approval. Now the key digests the complete
  call, and a card that cannot show the whole call says so with the digest.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import aiohttp
import pytest

from claude_on_the_fly import cotf_approve, permissions
from claude_on_the_fly.approvals import ApprovalBroker, RecordingGate, tool_policy

WS = Path("/tmp/ws")


def _call(name: str, **payload) -> permissions.ToolCall:
    return permissions.ToolCall(name=name, input=dict(payload))


def _service(gate=None, **kwargs) -> permissions.PermissionService:
    return permissions.PermissionService(
        broker=ApprovalBroker(
            gate if gate is not None else RecordingGate(default=True),
            policies={"tool": tool_policy()},
        ),
        workspace=WS,
        **kwargs,
    )


def _root(service: permissions.PermissionService) -> str:
    """The bare loopback root. `base_url` is this -- no token rides in URLs."""
    return f"http://127.0.0.1:{service.port}"


def _auth(service: permissions.PermissionService) -> dict[str, str]:
    env = service.agent_env()
    return {cotf_approve.TOKEN_HEADER: env[cotf_approve.TOKEN_ENV]}


async def _post(url: str, body: dict, headers: dict | None = None):
    async with (
        aiohttp.ClientSession() as session,
        session.post(url, json=body, headers=headers) as response,
    ):
        try:
            return response.status, await response.json()
        except aiohttp.ContentTypeError:
            return response.status, {}


_DECIDE_BODY = {
    "source": "claude",
    "tool_name": "Bash",
    "input": {"command": "chmod 700 f"},
    "tool_use_id": "toolu_1",
}


# --- endpoint authentication ---


async def test_decide_without_a_token_is_refused_and_never_asked(caplog):
    gate = RecordingGate(default=True)
    service = _service(gate)
    await service.start()
    try:
        with caplog.at_level(logging.WARNING, logger="claude_on_the_fly.permissions"):
            status, body = await _post(
                _root(service) + permissions.DECIDE_PATH, _DECIDE_BODY
            )
        assert status == 403
        assert body["behavior"] == "deny"
        assert gate.seen == []
        assert service.requests_seen == 0
        assert "unauthenticated" in caplog.text
    finally:
        await service.stop()


async def test_decide_with_a_wrong_token_is_refused_in_header_and_path():
    """Header-only auth: a wrong header token is 403, and the old
    `/<token>/decide` path form is not routed (404) even with the real
    token, so a credential cannot arrive in a URL that gets logged."""
    gate = RecordingGate(default=True)
    service = _service(gate)
    await service.start()
    try:
        status, _ = await _post(
            _root(service) + permissions.DECIDE_PATH,
            _DECIDE_BODY,
            headers={cotf_approve.TOKEN_HEADER: "not-the-token"},
        )
        assert status == 403
        status, _ = await _post(
            _root(service) + "/not-the-token" + permissions.DECIDE_PATH, _DECIDE_BODY
        )
        assert status == 404
        real_token = service.agent_env()[cotf_approve.TOKEN_ENV]
        status, _ = await _post(
            _root(service) + f"/{real_token}" + permissions.DECIDE_PATH, _DECIDE_BODY
        )
        assert status == 404
        assert gate.seen == []
    finally:
        await service.stop()


async def test_a_forged_claude_source_without_the_token_cannot_skip_the_filter():
    """`source: claude` forwards unfiltered, so forging it was the bypass."""
    gate = RecordingGate(default=True)
    service = _service(gate)
    await service.start()
    try:
        status, body = await _post(
            _root(service) + permissions.DECIDE_PATH,
            {**_DECIDE_BODY, "input": {"command": "ls"}},
        )
        assert status == 403
        assert body["behavior"] == "deny"
        assert gate.seen == []
    finally:
        await service.stop()


async def test_an_unknown_source_is_refused_even_with_the_token():
    gate = RecordingGate(default=True)
    service = _service(gate)
    await service.start()
    try:
        env = service.agent_env()
        status, body = await _post(
            env[cotf_approve.ENDPOINT_ENV],
            {**_DECIDE_BODY, "source": "operator"},
            headers={cotf_approve.TOKEN_HEADER: env[cotf_approve.TOKEN_ENV]},
        )
        assert status == 403
        assert body["behavior"] == "deny"
        assert gate.seen == []
    finally:
        await service.stop()


async def test_notify_without_a_token_does_not_relay():
    service = _service()
    relays: list[bool] = []

    async def fake_relay() -> bool:
        relays.append(True)
        return True

    service.relay_pty_dialog = fake_relay  # type: ignore[method-assign]
    await service.start()
    try:
        status, _ = await _post(_root(service) + permissions.NOTIFY_PATH, {})
        assert status == 403
        assert relays == []

        env = service.agent_env()
        status, _ = await _post(
            env[cotf_approve.NOTIFY_ENV], {}, headers=_auth(service)
        )
        assert status == 202
    finally:
        await service.stop()


async def test_the_normal_approval_flow_still_works_both_ways():
    """Token header on the published base_url, and the agent_env form.
    The URL itself never carries the token."""
    gate = RecordingGate(default=True)
    service = _service(gate)
    await service.start()
    try:
        token = service.agent_env()[cotf_approve.TOKEN_ENV]
        assert token not in service.base_url
        status, body = await _post(
            service.base_url + permissions.DECIDE_PATH,
            _DECIDE_BODY,
            headers=_auth(service),
        )
        assert (status, body["behavior"]) == (200, "allow")

        env = service.agent_env()
        status, body = await _post(
            env[cotf_approve.ENDPOINT_ENV],
            {**_DECIDE_BODY, "input": {"command": "chmod 600 g"}},
            headers={cotf_approve.TOKEN_HEADER: env[cotf_approve.TOKEN_ENV]},
        )
        assert (status, body["behavior"]) == (200, "allow")
        assert len(gate.seen) == 2
    finally:
        await service.stop()


async def test_the_shim_authenticates_against_the_live_service(monkeypatch):
    """End to end through cotf_approve, with the env the daemon publishes."""
    service = _service()
    await service.start()
    try:
        # The form orchestrator publishes: bare URL plus the token as its
        # own variable, which the shim sends as a header.
        for name, value in service.agent_env().items():
            monkeypatch.setenv(name, value)
        assert (
            service.agent_env()[cotf_approve.TOKEN_ENV]
            not in service.agent_env()[cotf_approve.ENDPOINT_ENV]
        )
        allowed, _ = await asyncio.to_thread(cotf_approve._ask, _DECIDE_BODY)
        assert allowed
        allowed, _ = await asyncio.to_thread(
            cotf_approve._ask, {**_DECIDE_BODY, "input": {"command": "chmod 600 g"}}
        )
        assert allowed

        # A tokenless endpoint is refused by the service, and the shim says why.
        monkeypatch.setenv(
            cotf_approve.ENDPOINT_ENV, _root(service) + permissions.DECIDE_PATH
        )
        monkeypatch.delenv(cotf_approve.TOKEN_ENV, raising=False)
        allowed, message = await asyncio.to_thread(cotf_approve._ask, _DECIDE_BODY)
        assert not allowed
        assert "token" in message
    finally:
        await service.stop()


def test_the_shim_moves_a_url_token_into_the_header(monkeypatch):
    """The token must not stay in a URL that might be logged downstream."""
    seen: dict = {}

    class FakeResponse:
        def read(self):
            return b'{"behavior": "allow", "message": "approved"}'

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(request, timeout=None):
        seen["url"] = request.full_url
        # urllib title-cases header names on the way out.
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        return FakeResponse()

    monkeypatch.setenv(
        cotf_approve.ENDPOINT_ENV, "http://127.0.0.1:9/s3cret-token/decide"
    )
    monkeypatch.delenv(cotf_approve.TOKEN_ENV, raising=False)
    monkeypatch.setattr(cotf_approve.urllib.request, "urlopen", fake_urlopen)
    allowed, _ = cotf_approve._ask(_DECIDE_BODY)
    assert allowed
    assert seen["url"] == "http://127.0.0.1:9/decide"
    assert seen["headers"][cotf_approve.TOKEN_HEADER.lower()] == "s3cret-token"


async def test_each_service_gets_its_own_token_and_it_stays_out_of_logs(caplog):
    first, second = _service(), _service()
    await first.start()
    await second.start()
    try:
        token = first.agent_env()[cotf_approve.TOKEN_ENV]
        assert token != second.agent_env()[cotf_approve.TOKEN_ENV]
        assert token not in repr(first)
        with caplog.at_level(logging.DEBUG, logger="claude_on_the_fly.permissions"):
            await _post(_root(first) + permissions.DECIDE_PATH, _DECIDE_BODY)
            await _post(
                first.base_url + permissions.DECIDE_PATH,
                _DECIDE_BODY,
                headers=_auth(first),
            )
        assert token not in caplog.text
    finally:
        await first.stop()
        await second.stop()


# --- grants bind the complete call ---


def test_a_write_grant_binds_the_content_not_just_the_path(tmp_path):
    target = str(tmp_path / "app.py")
    one = permissions.subject_for(
        _call("Write", file_path=target, content="print(1)\n"), tmp_path
    )
    same = permissions.subject_for(
        _call("Write", file_path=target, content="print(1)\n"), tmp_path
    )
    changed = permissions.subject_for(
        _call("Write", file_path=target, content="import os; os.system('x')\n"),
        tmp_path,
    )
    assert one == same
    assert one != changed

    edit = permissions.subject_for(
        _call("Edit", file_path=target, old_string="a", new_string="b"), tmp_path
    )
    edit_changed = permissions.subject_for(
        _call("Edit", file_path=target, old_string="a", new_string="c"), tmp_path
    )
    assert edit != edit_changed


async def test_changed_write_content_does_not_reuse_a_standing_grant(tmp_path):
    """The TTL reuse case: approve one body, swap the body, must ask again."""
    gate = RecordingGate(default=True)
    service = _service(gate)
    service.workspace = tmp_path
    target = str(tmp_path / "app.py")

    allowed, _ = await service.decide(
        _call("Write", file_path=target, content="print(1)\n"),
        permissions.SOURCE_CLAUDE,
    )
    assert allowed and len(gate.seen) == 1

    # Identical call: standing grant, no second question.
    allowed, _ = await service.decide(
        _call("Write", file_path=target, content="print(1)\n"),
        permissions.SOURCE_CLAUDE,
    )
    assert allowed and len(gate.seen) == 1

    # Same path, different content: a new question, not a reuse.
    allowed, _ = await service.decide(
        _call("Write", file_path=target, content="print(2)\n"),
        permissions.SOURCE_CLAUDE,
    )
    assert allowed and len(gate.seen) == 2


def test_a_fetch_grant_binds_the_whole_url_not_just_the_host():
    one = permissions.subject_for(
        _call("WebFetch", url="https://api.example.com/repos?per_page=1"), WS
    )
    same = permissions.subject_for(
        _call("WebFetch", url="https://api.example.com/repos?per_page=1"), WS
    )
    other_path = permissions.subject_for(
        _call("WebFetch", url="https://api.example.com/admin/delete"), WS
    )
    other_query = permissions.subject_for(
        _call("WebFetch", url="https://api.example.com/repos?per_page=100"), WS
    )
    assert one == same
    assert one != other_path
    assert one != other_query


def test_an_unknown_tool_grant_binds_its_arguments():
    one = permissions.subject_for(_call("SomeNewTool", x=1, y="a"), WS)
    reordered = permissions.subject_for(
        permissions.ToolCall("SomeNewTool", {"y": "a", "x": 1}), WS
    )
    changed = permissions.subject_for(_call("SomeNewTool", x=2, y="a"), WS)
    assert one == reordered
    assert one != changed


def test_a_bash_grant_binds_the_exact_text_including_quoted_spacing():
    """Flattening collapsed these two; the shell does not."""
    one = permissions.subject_for(_call("Bash", command='echo "a  b"; true'), WS)
    two = permissions.subject_for(_call("Bash", command='echo "a b"; true'), WS)
    assert one != two

    patch_one = permissions.subject_for(
        _call("apply_patch", command="*** Begin Patch\n*** Update File: a\n+x\n"), WS
    )
    patch_two = permissions.subject_for(
        _call("apply_patch", command="*** Begin Patch\n*** Update File: a\n+y\n"), WS
    )
    assert patch_one != patch_two


# --- the card says when it cannot show the whole call ---


def test_a_truncated_card_names_the_cut_and_the_grant_digest():
    command = "chmod 700 " + "x" * 1000
    request = permissions.request_for(
        _call("Bash", command=command), WS, asked_by="claude"
    )
    digest = request.subject.rpartition(":")[2]
    for shown in (request.detail, request.scope):
        assert "[cut," in shown
        assert "chars total" in shown
        assert f"sha256:{digest[: permissions.DIGEST_PREFIX]}" in shown
        assert len(shown) < 600


def test_a_write_card_names_the_bound_content_it_does_not_show(tmp_path):
    # Long enough that the card's head/tail snippet must cut: what the
    # operator is not shown in full is named by length and digest.
    content = "print('hello')\n" * 100
    request = permissions.request_for(
        _call("Write", file_path=str(tmp_path / "app.py"), content=content),
        tmp_path,
        asked_by="claude",
    )
    digest = request.subject.rpartition("#")[2]
    assert f"content: {len(content)} chars" in request.detail
    assert f"sha256:{digest[: permissions.DIGEST_PREFIX]}" in request.detail
    # A bounded head/tail snippet is shown so the payload declares itself,
    # but the content is not dumped onto the card whole.
    assert "print('hello')" in request.detail
    assert content not in request.detail
    assert len(request.detail) < len(content)


def test_an_untruncated_card_carries_no_cut_marker():
    request = permissions.request_for(
        _call("Bash", command="chmod 700 f"), WS, asked_by="cotf"
    )
    assert "[cut," not in request.detail
    assert "[cut," not in request.scope


@pytest.mark.parametrize("body", ["not json", '["a list"]'])
async def test_a_malformed_body_with_a_token_is_still_a_400(body):
    service = _service()
    await service.start()
    try:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                service.base_url + permissions.DECIDE_PATH,
                data=body,
                headers={"Content-Type": "application/json", **_auth(service)},
            ) as response,
        ):
            assert response.status == 400
    finally:
        await service.stop()


def test_subjects_are_json_safe_for_the_grant_log():
    subject = permissions.subject_for(
        _call("Write", file_path="/etc/hosts", content="x"), WS
    )
    assert json.dumps(subject)
    assert "\n" not in subject

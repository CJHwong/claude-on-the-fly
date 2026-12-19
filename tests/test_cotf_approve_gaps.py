"""Gap tests for cotf_approve: HTTP errors other than 403 still deny."""

from __future__ import annotations

import io
import urllib.error

from claude_on_the_fly import cotf_approve


def test_a_non_403_http_error_denies_and_names_the_status(monkeypatch):
    def refuse(_request, timeout):
        raise urllib.error.HTTPError(
            "http://127.0.0.1:9/decide", 500, "boom", {}, io.BytesIO(b"")
        )

    monkeypatch.setenv(cotf_approve.ENDPOINT_ENV, "http://127.0.0.1:9/decide")
    monkeypatch.setattr(cotf_approve.urllib.request, "urlopen", refuse)
    allowed, message = cotf_approve._ask({})
    assert allowed is False
    assert message == "could not reach the operator (HTTP 500)"
    # Distinct from the 403 wiring-break wording.
    assert "token" not in message

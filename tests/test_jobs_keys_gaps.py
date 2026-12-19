"""safe_segment: the degenerate empty-key branch."""

from __future__ import annotations

from claude_on_the_fly.jobs.keys import safe_segment


def test_an_empty_key_stays_empty_even_with_no_length_budget() -> None:
    """With a negative budget the early return does not fire, and the empty key
    must still come back empty rather than as a bare digest."""
    assert safe_segment("", max_len=-1) == ""

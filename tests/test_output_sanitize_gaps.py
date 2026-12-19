"""Log-filter branches the main sanitizer suite does not reach."""

from __future__ import annotations

import logging
from decimal import Decimal

from claude_on_the_fly.output_sanitize import SanitizingLogFilter


def _record(msg, args=None):
    return logging.LogRecord(
        name="test",
        level=logging.WARNING,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=None,
    )


class _ReprRaises:
    def __repr__(self) -> str:
        raise RuntimeError("repr exploded")


class _StrRaises:
    def __str__(self) -> str:
        raise RuntimeError("str exploded")


def test_named_placeholder_after_sensitive_key_masks_that_mapping_entry() -> None:
    record = _record(
        "token=%(value)s other=%(note)s", ({"value": "abc", "note": "ok"},)
    )
    SanitizingLogFilter().filter(record)
    assert record.getMessage() == "token=*** other=ok"


def test_non_text_object_under_numeric_conversion_is_left_alone() -> None:
    # `%d` must keep receiving a number-like object or formatting raises.
    amount = Decimal(7)
    record = _record("count %d", (amount,))
    SanitizingLogFilter().filter(record)
    assert record.args == (amount,)
    assert record.getMessage() == "count 7"


def test_arg_whose_repr_raises_is_replaced_not_propagated() -> None:
    record = _record("value %s", (_ReprRaises(),))
    assert SanitizingLogFilter().filter(record) is True
    assert record.getMessage() == "value <unrepr-able arg masked>"


def test_message_object_whose_str_raises_is_replaced() -> None:
    record = _record(_StrRaises())
    assert SanitizingLogFilter().filter(record) is True
    assert record.msg == "<unprintable log message masked>"

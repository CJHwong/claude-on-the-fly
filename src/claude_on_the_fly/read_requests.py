"""How to tell a read from a write in a `gh api` style argv.

A leaf module: `commands` and `policy` both ask these questions, and `policy`
imports nothing that could import it back.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence

_METHOD_FLAGS = ("-X", "--method")
_PARAMETER_FLAGS = ("-f", "--raw-field", "-F", "--field")
_BODY_FLAG = "--input"

# The short flags that change what is sent: method, raw field, typed field.
_WRITING_LETTERS = frozenset("XfF")
_SHORT_CLUSTER = re.compile(r"-([A-Za-z]+)")

# gh's flags that never take the next token. Any other flag might.
_BOOLEAN_FLAGS = frozenset(
    {"-i", "--include", "--paginate", "--silent", "--slurp", "--verbose"}
)

# GraphQL text in which a keyword means nothing.
_GRAPHQL_IGNORED = re.compile(
    r'"""(?:\\"""|.)*?"""|"(?:\\.|[^"\\\r\n])*"|#[^\r\n]*', re.DOTALL
)


def _names(token: str, flags: Sequence[str]) -> bool:
    """Whether `token` is one of `flags`, bare, with `=value`, or with a glued value."""
    return any(
        token == flag
        or token.startswith(f"{flag}=")
        or (not flag.startswith("--") and token.startswith(flag))
        for flag in flags
    )


def hides_a_write(argv: Sequence[str]) -> bool:
    """Whether a method or parameter flag may not mean what it seems to.

    Both shapes were measured against gh 2.107.0 and a local server:

    - joined short flags: `-iXDELETE` sends DELETE and `-ifa=b` sends POST;
    - a method another flag takes as its value: in `-q -XGET -f a=b` the jq
      filter is `-XGET`, so no method is set and the parameter makes it a POST.

    The answer leans to yes: refusing a read costs a retry.
    """
    has_parameters = any(_names(t, (*_PARAMETER_FLAGS, _BODY_FLAG)) for t in argv)
    for previous, token in zip(("", *argv), argv, strict=False):
        cluster = _SHORT_CLUSTER.match(token)
        letters = cluster[1] if cluster else ""
        if letters[:1] not in _WRITING_LETTERS and _WRITING_LETTERS & set(letters):
            return True
        if has_parameters and _names(token, _METHOD_FLAGS) and _may_take(previous):
            return True
    return False


def _may_take(token: str) -> bool:
    """Whether `token` is a flag that could consume the token after it."""
    return (
        len(token) > 1
        and token.startswith("-")
        and "=" not in token
        and token not in _BOOLEAN_FLAGS
    )


def _values(argv: Sequence[str], flags: Sequence[str]) -> Iterator[str]:
    """Every value given to one of `flags`, in each spelling."""
    for index, token in enumerate(argv):
        if token in flags:
            yield argv[index + 1] if index + 1 < len(argv) else ""
            continue
        for flag in flags:
            if token.startswith(f"{flag}="):
                yield token[len(flag) + 1 :]
            elif not flag.startswith("--") and token.startswith(flag):
                yield token[len(flag) :]


def _document_reads(document: str) -> bool:
    """Whether a GraphQL document holds queries and fragments only."""
    text = _GRAPHQL_IGNORED.sub(" ", document).strip()
    if '"' in text or re.search(r"\b(?:mutation|subscription)\b", text):
        return False
    return re.match(r"\{|(?:query|fragment)\b", text) is not None


def is_graphql_query(argv: Sequence[str]) -> bool:
    """Whether `gh api graphql ...` sends only GraphQL queries.

    GraphQL reads are POSTs, so the HTTP method says nothing. The document has to
    be in the argv: one from a file or stdin cannot be read here.
    """
    if tuple(argv[:2]) != ("api", "graphql") or hides_a_write(argv):
        return False
    if any(_names(token, (_BODY_FLAG,)) for token in argv):
        return False
    if any(value.strip().upper() != "POST" for value in _values(argv, _METHOD_FLAGS)):
        return False
    documents = []
    for parameter in _values(argv, _PARAMETER_FLAGS):
        key, _, value = parameter.partition("=")
        if key.startswith("query["):
            return False
        if key == "query":
            documents.append(value)
    return bool(documents) and all(map(_document_reads, documents))

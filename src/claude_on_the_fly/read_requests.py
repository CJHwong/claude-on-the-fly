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


# Everything `gh api` takes, except `--hostname`. A flag missing here is refused,
# because it could take the endpoint as its value.
_API_VALUE_FLAGS = (
    *_METHOD_FLAGS,
    *_PARAMETER_FLAGS,
    _BODY_FLAG,
    *("-H", "--header", "-q", "--jq", "-t", "--template", "-p", "--preview"),
    "--cache",
)
# A server can honour a header that changes the method, so only these may be set.
_PLAIN_HEADERS = frozenset({"accept", "content-type", "x-github-api-version"})
_SEGMENT = re.compile(r"(?!\.{1,2}$)[A-Za-z0-9._-]+")
_WRITE_RULE = re.compile(r"(?:POST|PUT|PATCH|DELETE) [A-Za-z0-9._*-]+(?:/[\w.*-]+)*")


def write_rule_error(rule: str) -> str | None:
    """Why `rule` is not a "METHOD path" write rule, or None."""
    if _WRITE_RULE.fullmatch(rule):
        return None
    return (
        f"{rule!r} is not 'METHOD path', such as "
        "'POST repos/my-org/*/issues/comments/*/reactions'"
    )


def _split_api_call(
    argv: Sequence[str],
) -> tuple[list[str], list[tuple[str, str]]] | None:
    """(endpoints, flag values) of a `gh api` argv, or None when any token is unclear."""
    words: list[str] = []
    values: list[tuple[str, str]] = []
    tokens = iter(argv)
    for token in tokens:
        if token in _BOOLEAN_FLAGS:
            continue
        if not token.startswith("-"):
            words.append(token)
            continue
        flag = next((f for f in _API_VALUE_FLAGS if _names(token, (f,))), None)
        value = next(_values([token], (flag,)), None) if flag else None
        if token == flag:
            value = next(tokens, None)
        if flag is None or value is None:
            return None
        values.append((flag, value))
    return words, values


def _path_matches(path: str, pattern: str) -> bool:
    """Segment by segment. `*` is one segment, never a slash."""
    segments, wanted = path.removeprefix("/").split("/"), pattern.split("/")
    return len(segments) == len(wanted) and all(
        _SEGMENT.fullmatch(segment) is not None and want in ("*", segment)
        for segment, want in zip(segments, wanted, strict=True)
    )


def is_listed_write(rules: Sequence[str], argv: Sequence[str]) -> bool:
    """Whether `gh api ...` is exactly one of the writes in `rules`."""
    if not rules or tuple(argv[:1]) != ("api",) or hides_a_write(argv):
        return False
    call = _split_api_call(argv[1:])
    if call is None or len(call[0]) != 1:
        return False
    (endpoint,), values = call
    methods = {value.upper() for flag, value in values if flag in _METHOD_FLAGS}
    headers = {
        value.partition(":")[0].strip().lower()
        for flag, value in values
        if flag in ("-H", "--header")
    }
    if len(methods) > 1 or not headers <= _PLAIN_HEADERS:
        return False
    method = methods.pop() if methods else "POST"
    return any(
        rule.split(" ")[0] == method and _path_matches(endpoint, rule.split(" ")[1])
        for rule in rules
    )

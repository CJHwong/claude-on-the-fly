"""One cleaning layer for text that did not come from the operator.

Tool output, fetched pages, file contents, and subprocess chatter all end up
in two places that trust them more than they should: the model's context,
where a forged ``</system>`` or a terminal escape can impersonate structure,
and the log file, where a leaked token sits for the retention window in a
directory shaped for a file syncer (see `logs`). Before this module each
call site improvised -- or, mostly, did nothing -- so the same secret could
be masked on one path and verbatim on the next.

The contract is deliberately narrow:

- `sanitize` is the single entry point: strip ANSI/control characters,
  mask secret-shaped substrings, cap the length. It returns what it did
  (`truncated`, `redactions`) so callers can surface that instead of
  silently presenting edited text as the original.
- `wrap_untrusted` additionally fences the result in a labelled block for
  the model, neutralising boundary markers forged inside the content.
- `SanitizingLogFilter` applies the same masking to log records, so the
  log path and the context path cannot drift apart.

Masking is shape-based and conservative. A pattern only fires on a prefix
or structure that essentially never occurs in prose or code (`sk-` plus
twenty token characters, `AKIA` plus sixteen, a three-segment JWT), because
a sanitizer that eats ordinary output gets bypassed by the next developer
who is tired of it. The price is stated plainly: a bare high-entropy string
with no known prefix is *not* masked. This layer catches the credentials
that leak by accident in command output; it is not a DLP system and does
not pretend to be one.
"""

from __future__ import annotations

import logging
import re
import secrets
import traceback
from dataclasses import dataclass

# Default cap for one piece of foreign text entering the context. Large
# enough for a real command's output, small enough that one runaway tool
# cannot evict the conversation. Callers with a different budget pass
# `max_chars` explicitly rather than truncating again downstream, so the
# truncation marker is written once, here.
DEFAULT_MAX_CHARS = 20_000

# Above this, `sanitize` only scans a head slice (see there). Regexes over
# a few megabytes are fine; over a hundred they are a denial of service
# the tool output gets to choose.
_SCAN_LIMIT = 2_000_000
# Slack past `max_chars` kept while masking, so a secret that starts inside
# the kept region is masked whole instead of leaking its first characters
# up to the cut. Longer than any single-line credential; a PEM block is
# handled by its own pattern, which consumes the body it can see.
_BOUNDARY_SLACK = 8_192

# --- control characters ---------------------------------------------------
#
# ESC sequences first, as units: deleting only the ESC byte would leave
# `[31m` behind as visible garbage, and an OSC hyperlink sequence would
# leave its URL. Then the remaining C0/C1 controls, keeping \n and \t --
# the two that carry layout in tool output. \r is normalised to \n before
# this runs: a carriage return is the classic overwrite trick (`safe\rEVIL`
# renders as one line in a terminal, two facts in a transcript), and
# turning it into a newline keeps both halves visible instead of joining
# them into a word neither half wrote.
_ANSI_RE = re.compile(
    r"\x1b(?:"
    r"\[[0-9;?]*[ -/]*[@-~]"  # CSI: colours, cursor movement
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"  # OSC: hyperlinks, window titles
    r"|[()][0-9A-B]"  # charset selection
    r"|[@-Z\\-_]"  # two-byte escapes
    r")"
)
_CONTROL_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f"
    # Invisible format characters, all of them. Bidi overrides/isolates
    # and the directional marks (Trojan Source) reorder how text renders
    # without changing the bytes a reviewer -- or a model -- reads.
    # Zero-width characters (ZWSP/ZWNJ/ZWJ/word joiner, soft hyphen,
    # BOM, Arabic letter mark, Mongolian vowel separator) and the
    # Unicode tag block (U+E0000-E007F, the "invisible instructions"
    # channel) hide text outright. ZWJ/ZWNJ are load-bearing in emoji
    # and several scripts, so stripping them costs some rendering
    # fidelity -- accepted: this layer cleans foreign text for a model
    # and a log, where an invisible channel is worth more to an
    # injector than a joined emoji is to the reader.
    "\u00ad\u061c\u180e\u200b-\u200f\u202a-\u202e"
    "\u2060-\u2064\u2066-\u206f\ufeff\U000e0000-\U000e007f]"
)


def strip_controls(text: str) -> str:
    """`text` with ANSI escapes and control characters removed.

    Keeps ``\\n`` and ``\\t``; ``\\r\\n`` and lone ``\\r`` become ``\\n``.
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return _CONTROL_RE.sub("", _ANSI_RE.sub("", text))


# One log record, one line, bounded: a foreign string carrying newlines
# forges extra log lines (a fake "approved" entry under the real one), and
# an unbounded one floods the file the operator greps during an incident.
LOG_LINE_MAX_CHARS = 4_000
LOG_EXC_MAX_CHARS = 8_000


def flatten_log_text(text: str, max_chars: int = LOG_LINE_MAX_CHARS) -> str:
    """`text` as a single log line: controls stripped, newlines/tabs made
    visible as escapes rather than line breaks, length capped with a
    marker. Masking is the caller's job (`mask_secrets` / the log filter);
    this is purely the shape a log line may take."""
    flat = strip_controls(text).replace("\n", "\\n").replace("\t", "\\t")
    if len(flat) > max_chars:
        flat = flat[:max_chars] + f"...[truncated {len(flat) - max_chars} chars]"
    return flat


def clean_log_text(text: str, max_chars: int = LOG_LINE_MAX_CHARS) -> str:
    """One log line, cleaned in the only safe order: strip, mask, flatten.

    Stripping first rejoins a token an escape sequence split
    (`sk-\\x1b[0m...`), so the masker sees the credential whole;
    masking before flattening means a multi-line shape (a PEM block)
    still has its newlines when its pattern runs; flattening last
    makes the result one line. Any other order leaks one of those.
    """
    return flatten_log_text(mask_secrets(strip_controls(text))[0], max_chars)


# --- secret shapes --------------------------------------------------------
#
# Each pattern keeps its recognisable prefix in the replacement (`sk-***`):
# an operator reading a log needs to know *which* credential leaked to
# rotate it, and the prefix is the part that is not secret. Minimum lengths
# are set well above the shortest real token of each family and well above
# anything prose produces -- `sk-learn`, `ghp_example`, and the word
# "Bearer" followed by "authentication" must all survive untouched, and the
# corpus tests pin that down.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # PEM private key: header plus its base64 body, END line when present.
    # The body is consumed line-shape by line-shape rather than `.*?END`
    # so a quoted header in documentation does not swallow the page after
    # it, and a block truncated before its END line still loses its body.
    (
        re.compile(
            r"(-----BEGIN (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?|PGP PRIVATE KEY BLOCK)-----)"
            # RFC 1421 header lines (Proc-Type:, DEK-Info:) sit between
            # the BEGIN line and the body of a traditionally encrypted
            # key, separated from the body by a blank line. They must
            # be consumed with the body -- DEK-Info carries the IV --
            # or the header lines break the body match and the base64
            # walks through in the clear.
            r"(?:[ \t]*\n[ \t]*[A-Za-z][A-Za-z0-9-]*:[^\n]*)*"
            r"(?:[ \t]*\n[ \t]*)?"
            r"(?:[ \t]*\n[ \t]*[A-Za-z0-9+/=]{16,})+"
            # A short final base64 line only counts as body when the
            # END line follows it; without that anchor it could be an
            # ordinary word after a truncated block.
            r"(?:"
            r"[ \t]*\n[ \t]*[A-Za-z0-9+/=]{4,15}"
            r"[ \t]*\n[ \t]*-----END (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?|PGP PRIVATE KEY BLOCK)-----"
            r"|[ \t]*\n[ \t]*-----END (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?|PGP PRIVATE KEY BLOCK)-----"
            r")?"
        ),
        r"\1***",
    ),
    # A lone header with no body still announces key material follows in
    # the original; mask it so the shape alone is never the leak. Runs
    # after the block pattern, which leaves `header***` -- the `***`
    # keeps this from matching its own output.
    (
        re.compile(
            r"(-----BEGIN (?:[A-Z ]*PRIVATE KEY(?: BLOCK)?|PGP PRIVATE KEY BLOCK)-----)(?!\*\*\*)"
        ),
        r"\1***",
    ),
    # OpenAI / Anthropic style. The sub-prefix (ant-, proj-, live-, test-)
    # is kept: it says which product's key to rotate.
    (
        re.compile(r"\b(sk-(?:ant-|proj-|live-|test-)?)[A-Za-z0-9_-]{20,}"),
        r"\1***",
    ),
    # Stripe restricted/secret keys use underscores, not dashes.
    (re.compile(r"\b([sr]k_(?:live|test)_)[A-Za-z0-9]{16,}"), r"\1***"),
    # GitHub classic tokens (ghp_/gho_/ghu_/ghs_/ghr_) and fine-grained PATs.
    (re.compile(r"\b(gh[pousr]_)[A-Za-z0-9]{36,}"), r"\1***"),
    (re.compile(r"\b(github_pat_)[A-Za-z0-9_]{22,}"), r"\1***"),
    # Slack tokens; the letter says bot/user/app, which is the useful part.
    (re.compile(r"\b(xox[baprs]-)[A-Za-z0-9-]{10,}"), r"\1***"),
    # AWS access key ids are exactly 20 chars with a fixed prefix.
    (re.compile(r"\b((?:AKIA|ASIA))[0-9A-Z]{16}\b"), r"\1***"),
    # JWTs: three base64url segments, the first always decoding to a JSON
    # header and so always starting `eyJ`. A bare hash or UUID has no dots
    # in the right places and survives.
    (
        re.compile(
            r"\beyJ[A-Za-z0-9_-]{10,}={0,2}\.[A-Za-z0-9_-]{10,}={0,2}\.[A-Za-z0-9_-]{10,}={0,2}"
        ),
        "eyJ***",
    ),
    # Authorization schemes. The value floor keeps "Bearer authentication"
    # and "Basic auth" prose intact.
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{16,}"), r"\1***"),
    (re.compile(r"(?i)\b(Basic\s+)[A-Za-z0-9+/]{12,}={0,2}"), r"\1***"),
    # Credentials embedded in a URL (`git remote -v` is the usual leak).
    # The username stays: it identifies the account, and is rarely secret.
    (re.compile(r"(://[^\s/:@]*:)[^\s/@]{3,}(@)"), r"\1***\2"),
    # Telegram bot tokens: `<bot id>:<35 chars>`. The id stays -- it is
    # public (it is in every t.me link's payload) and says which bot to
    # revoke; the part after the colon is the credential. The length
    # floor keeps `123456:short` timestamps and ratios intact.
    (re.compile(r"\b(\d{6,12}:)[A-Za-z0-9_-]{30,}"), r"\1***"),
    # Google API keys (AIza + 35). The prefix says which console to
    # rotate in; nothing else about the key is safe to keep.
    (re.compile(r"\b(AIza)[A-Za-z0-9_-]{30,}"), r"\1***"),
    # Slack app-level tokens (the xox* family above is bot/user/app OAuth;
    # xapp- is the Socket Mode app token, equally a credential).
    (re.compile(r"\b(xapp-)[A-Za-z0-9-]{10,}"), r"\1***"),
    # Provider tokens with a distinctive prefix and a long body. Each
    # floor sits above anything prose or an identifier produces.
    (re.compile(r"\b(hf_)[A-Za-z0-9]{20,}"), r"\1***"),  # Hugging Face
    (re.compile(r"\b(glpat-)[A-Za-z0-9_-]{15,}"), r"\1***"),  # GitLab PAT
    (re.compile(r"\b(npm_)[A-Za-z0-9]{20,}"), r"\1***"),  # npm
    (re.compile(r"\b(pypi-)[A-Za-z0-9_-]{20,}"), r"\1***"),  # PyPI
    (re.compile(r"\b(gsk_)[A-Za-z0-9]{20,}"), r"\1***"),  # Groq
    (re.compile(r"\b(xai-)[A-Za-z0-9]{20,}"), r"\1***"),  # xAI
    (re.compile(r"\b(dop_v1_)[A-Za-z0-9]{32,}"), r"\1***"),  # DigitalOcean
    (re.compile(r"\b(lin_api_)[A-Za-z0-9]{20,}"), r"\1***"),  # Linear
    (re.compile(r"\b(sbp_)[A-Za-z0-9]{20,}"), r"\1***"),  # Supabase
    # Discord bot tokens: a user-id segment, a timestamp segment, and an
    # HMAC segment; the mfa. form is the older two-factor variant. The
    # segment lengths are the shape -- a dotted version string or a
    # filename does not have them.
    (
        re.compile(
            r"\b(?:[MN][A-Za-z0-9_-]{23,}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}"
            r"|mfa\.[A-Za-z0-9_-]{80,})"
        ),
        "***",
    ),
    # Discord webhook URLs carry the credential in the path.
    (
        re.compile(r"(discord(?:app)?\.com/api/webhooks/\d+/)[A-Za-z0-9_-]{20,}"),
        r"\1***",
    ),
    # Cookie headers: the whole value is session material, whatever the
    # cookie names are. To end of line, attributes included -- a
    # Set-Cookie's Path/Expires are not secret, but separating them
    # from the value is exactly the parsing a leak hides in.
    (re.compile(r"(?i)\b((?:set-)?cookie\s*:\s*)[^\n]+"), r"\1***"),
    # Signed-URL / credential query parameters. The key stays (it says
    # which parameter to rotate); the value goes. Only credential-named
    # parameters, so ?page=2 and ?sort=key survive.
    (
        re.compile(
            r"(?i)([?&#;](?:token|sig|signature|api[_-]?key|access[_-]?token"
            r"|auth[_-]?token|refresh[_-]?token|secret|password|passwd"
            r"|x-amz-signature|x-goog-signature|x-amz-credential"
            r"|awsaccesskeyid|session[_-]?id)=)[^&\s\"\'<>#]{8,}"
        ),
        r"\1***",
    ),
)

# `password=...` and friends need judgement the fixed shapes do not: the
# same syntax is a leaked literal in an env dump and an innocent variable
# reference in source code, and masking the code is how a sanitizer earns
# its bypass. The replacement function below separates the two.
_ASSIGNMENT_RE = re.compile(
    # Not `\b`: `DB_PASSWORD=` and `MY_API_KEY=` are the common env-dump
    # shapes, and the underscore before the key is a word character, so a
    # word boundary would refuse exactly those. A letter or digit before
    # the key (`mypassword=`) still refuses.
    r"(?i)(?<![A-Za-z0-9])(?P<key>password|passwd|pwd|passphrase|api[_-]?key"
    r"|client[_-]?secret|secret[_-]?key|access[_-]?token|auth[_-]?token"
    r"|refresh[_-]?token|private[_-]?key|signing[_-]?key|encryption[_-]?key"
    r"|ssh[_-]?key|session[_-]?(?:id|key|token)|credentials?|authorization"
    r"|cookie|dsn|database[_-]?url|connection[_-]?string|secret|token)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?P<value>\"[^\"\n]{4,}\"|'[^'\n]{4,}'|[^\s,;\]&]{4,})"
)

# Values that announce themselves as not-the-secret. Masking them is
# harmless but noisy, and noise is what teaches operators to ignore the
# `***` that matters.
_PLACEHOLDERS = frozenset(
    {
        "changeme",
        "example",
        "none",
        "null",
        "password",
        "redacted",
        "true",
        "false",
        "your-password",
        "your_password",
        "your-api-key",
        "your_api_key",
    }
)


def _is_placeholder(bare: str) -> bool:
    """Whether a value announces itself as not-the-secret.

    References and templates carry no secret: $VAR, ${VAR}, <fill-in>,
    {{vault}}, %VAR%. An existing `***` means a shape pattern already
    masked this value and kept its prefix (`api_key=sk-***`); masking
    again would throw the prefix -- the rotation hint -- away.
    """
    lowered = bare.lower()
    return (
        "***" in bare
        or (bool(bare) and bare[0] in "<${*%")
        or lowered in _PLACEHOLDERS
        or "example" in lowered
    )


def _mask_assignment(match: re.Match[str]) -> str:
    key, sep, value = match.group("key", "sep", "value")
    bare = value.strip("\"'")
    if _is_placeholder(bare):
        return match.group(0)
    # Bare `token`/`secret` are ordinary words in URLs and prose
    # (`?token=abc123` is a corpus case); only a value long enough to
    # be a credential earns the mask. The specific keys above
    # (password, api_key, ...) keep the lower floor.
    if key.lower() in ("token", "secret") and len(bare) < 8:
        return match.group(0)
    if value[0] not in "\"'":
        # Unquoted. `key=value` with no spaces is env/CLI/query syntax,
        # where the value is a literal. `key = value` spaced is how code
        # and INI files both write it, so only mask when the value cannot
        # be a code reference: an expression (`os.environ[...]`,
        # `vault.get()`) never is a literal, and a plain identifier with
        # no digit is a variable name until proven otherwise. A digit or
        # real length makes it look like a credential someone pasted.
        # The accepted miss is an INI-style `password = correcthorse`;
        # quoted or unspaced, it is caught.
        if any(ch in bare for ch in ".(["):
            return match.group(0)
        # Spaced `=` or `:` is prose/code/INI shape; unspaced is
        # env/query/header shape where the value is a literal.
        spaced = sep not in ("=", ":")
        if spaced and bare.isidentifier() and not any(ch.isdigit() for ch in bare):
            return match.group(0)
    return f"{key}{sep}***"


# The quoted-key shapes `_ASSIGNMENT_RE` cannot see: JSON and dict
# reprs (`{"password": "..."}`, `{'api_key': '...'}`), including the
# escaped-quote form a JSON document takes inside a log line or another
# JSON string (`\"password\": \"...\"`). A quoted key is unambiguous --
# nobody writes `{"password": ...}` about anything but a credential --
# so the key list can include the bare `secret`/`token` that the
# unquoted pattern deliberately leaves alone in prose and query strings.
# The value may be quoted (the usual case, escapes honoured so an
# embedded `\"` does not end it early and leak the tail) or bare
# (`"password": hunter2secret`, malformed JSON that still leaks).
_QUOTED_KEYS = (
    r"password|passwd|pwd|api[_-]?key|client[_-]?secret|secret[_-]?key"
    r"|access[_-]?token|auth[_-]?token|refresh[_-]?token|private[_-]?key"
    r"|session[_-]?(?:id|key|token)|credentials?|authorization|cookie"
    r"|passphrase|dsn|database[_-]?url|connection[_-]?string|secret|token"
)
_QUOTED_ASSIGNMENT_RE = re.compile(
    r"(?i)(?P<kq>\\?[\"'])(?P<key>" + _QUOTED_KEYS + r")(?P=kq)"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?:"
    r"(?P<vq>\\?[\"'])(?P<value>(?:\\.|(?!(?P=vq))[^\\\n])+?)(?P=vq)"
    r"|(?P<bare>[^\s,;\]}&\"']{4,})"
    r")"
)


def _mask_quoted_assignment(match: re.Match[str]) -> str:
    value = match.group("value")
    if value is not None:
        if _is_placeholder(value):
            return match.group(0)
        quote = match.group("vq")
        return (
            f"{match.group('kq')}{match.group('key')}{match.group('kq')}"
            f"{match.group('sep')}{quote}***{quote}"
        )
    bare = match.group("bare")
    # A bare value that is a plain identifier is a variable reference
    # (`{"password": stored_password}` in code), not a literal.
    if _is_placeholder(bare) or (
        bare.isidentifier() and not any(ch.isdigit() for ch in bare)
    ):
        return match.group(0)
    return (
        f"{match.group('kq')}{match.group('key')}{match.group('kq')}"
        f"{match.group('sep')}***"
    )


def mask_secrets(text: str) -> tuple[str, int]:
    """`text` with secret-shaped substrings masked, and how many were.

    The count is for surfacing ("2 redactions"), never for deciding
    whether the text is now safe: shapes not in the list pass through, so
    a zero means "nothing recognised", not "nothing secret".
    """
    redactions = 0
    for pattern, replacement in _SECRET_PATTERNS:
        text, count = pattern.subn(replacement, text)
        redactions += count

    # subn would count every assignment the pattern *saw*, including the
    # code references `_mask_assignment` deliberately leaves alone, so
    # count only the ones it actually changed.
    def counted(match: re.Match[str]) -> str:
        nonlocal redactions
        masked = _mask_assignment(match)
        if masked != match.group(0):
            redactions += 1
        return masked

    text = _ASSIGNMENT_RE.sub(counted, text)

    def counted_quoted(match: re.Match[str]) -> str:
        nonlocal redactions
        masked = _mask_quoted_assignment(match)
        if masked != match.group(0):
            redactions += 1
        return masked

    text = _QUOTED_ASSIGNMENT_RE.sub(counted_quoted, text)
    return text, redactions


# --- the single entry point ------------------------------------------------


@dataclass(frozen=True, slots=True)
class SanitizedText:
    """Cleaned text plus what cleaning did to it.

    `redactions` is a count, not the masked values or their kinds: the
    caller needs "something was removed here" to avoid presenting edited
    text as verbatim, and anything more detailed is a second copy of the
    leak's outline. `source` is the cleaned label, safe to interpolate
    into a fence or a log line.
    """

    text: str
    truncated: bool
    redactions: int
    source: str


def clean_source(source: str) -> str:
    """A source label that cannot break out of the fence it sits in.

    Sources are usually literals in our own code (`tool:bash`), but some
    are derived from the foreign text itself (a filename, a URL host), so
    the label gets the same suspicion as the content: no controls, no
    quotes or angle brackets to close the attribute early, one line, and
    short enough that it stays a label.
    """
    label = strip_controls(source)
    label = re.sub(r'["<>`\s]+', " ", label).strip()
    return label[:64].strip() or "unknown"


def sanitize(
    text: str | bytes,
    source: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> SanitizedText:
    """Clean foreign `text` from `source` for context or display.

    Order matters: controls are stripped before masking so an escape
    sequence cannot split a token into two halves neither of which
    matches (`sk-\\x1b[0m...`), and masking runs before truncation so a
    secret straddling the cut is masked whole rather than leaking its
    first `max_chars` worth. The truncation marker counts against
    `max_chars`: the budget a caller set is the budget they get.

    Bytes are decoded as UTF-8 with replacement, because subprocess
    output arrives as bytes and a decode error at this layer would push
    callers back to improvising.
    """
    if max_chars <= 0:
        raise ValueError(f"max_chars must be positive, got {max_chars}")
    if isinstance(text, bytes):
        text = text.decode("utf-8", errors="replace")

    # Only a head slice is ever returned, so scanning megabytes past the
    # cut buys nothing but latency a hostile output controls. The slack
    # keeps the masking-before-truncation guarantee at the boundary.
    scan = text
    prescanned_cut = False
    if len(text) > max(_SCAN_LIMIT, max_chars + _BOUNDARY_SLACK):
        scan = text[: max_chars + _BOUNDARY_SLACK]
        prescanned_cut = True

    cleaned, redactions = mask_secrets(strip_controls(scan))

    truncated = prescanned_cut or len(cleaned) > max_chars
    if truncated:
        omitted = len(text) - max_chars if prescanned_cut else len(cleaned) - max_chars
        # The marker's own length depends on the omitted count's digits,
        # which depends on how much room the marker takes; two passes
        # converge because the digit count moves by at most one.
        marker = ""
        for _ in range(3):
            keep = max(0, max_chars - len(marker))
            omitted = (len(text) if prescanned_cut else len(cleaned)) - keep
            marker = f"\n[truncated: {omitted} chars omitted]"
        keep = max_chars - len(marker)
        # A budget smaller than the marker itself: honour the budget,
        # the `truncated` flag still tells the caller.
        cleaned = cleaned[:max_chars] if keep < 0 else cleaned[:keep] + marker

    return SanitizedText(
        text=cleaned,
        truncated=truncated,
        redactions=redactions,
        source=clean_source(source),
    )


# --- fencing for the model --------------------------------------------------
#
# Markers that impersonate conversation structure. Inside untrusted
# content they are never legitimate structure -- at best the content is
# *discussing* a system prompt, and `&lt;system&gt;` discusses it just as
# well -- so they are escaped rather than deleted, keeping the attempt
# visible to the model and to anyone reading a transcript.
_FORGED_MARKER_RE = re.compile(
    r"<(/?)(untrusted|system|assistant|user|human|instructions?)\b",
    re.IGNORECASE,
)
_CHATML_RE = re.compile(r"<\|([^|<>]{1,64})\|>")


def _neutralize_forged(text: str) -> str:
    text = _FORGED_MARKER_RE.sub(r"&lt;\1\2", text)
    return _CHATML_RE.sub(r"&lt;|\1|&gt;", text)


def wrap_untrusted(
    text: str | bytes,
    source: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    nonce: str | None = None,
) -> str:
    """`text` fenced as untrusted content from `source`, for the model.

    The fence carries a random nonce the content cannot predict, so a
    pre-crafted `</untrusted>` inside the content cannot close the block
    early and continue as if it were operator text; forged markers are
    additionally escaped, because a model should not have to reason about
    which of two identical-looking boundaries is real. `nonce` is
    injectable for tests that need deterministic output -- production
    callers leave it alone.

    Sanitizing happens inside, not as a step callers must remember: a
    fence around unmasked secrets would be worse than no fence, since it
    looks handled.
    """
    result = sanitize(text, source, max_chars=max_chars)
    token = nonce if nonce is not None else secrets.token_hex(4)
    body = _neutralize_forged(result.text)
    return (
        f'<untrusted source="{result.source}" id="{token}">\n'
        f"{body}\n"
        f'</untrusted id="{token}">'
    )


# --- logging -----------------------------------------------------------------


class SanitizingLogFilter(logging.Filter):
    """Mask secret shapes in every record that passes through.

    Attached to a handler, this is the backstop for the log calls nobody
    audited: `logs.redact` protects the call sites that remembered, this
    protects the ones that formatted a token into a message directly.
    It masks rather than dropping the record -- a log with a hole where
    the interesting line was helps no one debug the leak.

    `msg` and `args` are masked in place. Masking cannot break
    %-formatting: no pattern matches a `%s` placeholder. An arg whose
    placeholder directly follows a sensitive key (`password=%s`) is
    masked whole, because the value alone -- a bare `hunter2secret` --
    has no shape for `mask_secrets` to recognise; the key in the format
    string is the only evidence, so the filter uses it. Non-string args
    are not exempt: a dict, list, or config object logged with `%s`/`%r`
    renders its repr, credentials included, so the repr is masked and
    substituted as a string. Numbers, booleans, and None pass through
    untouched -- they cannot carry a credential and `%d` needs them
    numeric. Exception text is pre-rendered and masked when present,
    because a traceback's final line is where a library helpfully
    echoes the credential it rejected.
    """

    # A sensitive key immediately before a placeholder, and the
    # placeholder grammar itself, for pairing args with their keys.
    _KEY_BEFORE_PLACEHOLDER = re.compile(
        r"(?i)(?:password|passwd|pwd|passphrase|api[_-]?key|client[_-]?secret"
        r"|secret[_-]?key|access[_-]?token|auth[_-]?token|refresh[_-]?token"
        r"|private[_-]?key|session[_-]?(?:id|key|token)|credentials?"
        r"|authorization|cookie|secret|token)"
        r"\s*[:=]\s*$"
    )
    _SENSITIVE_ARG_NAME = re.compile(
        r"(?i)password|passwd|pwd|passphrase|api[_-]?key|secret|token"
        r"|authorization|cookie|credential|private[_-]?key|session"
    )
    _PLACEHOLDER = re.compile(
        r"%(?:\((?P<name>\w+)\))?[#0\- +]*\d*(?:\.\d+)?"
        r"(?P<conversion>[diouxXeEfFgGcrsa%])"
    )
    # Conversions that render an arg as text. For the numeric ones a
    # non-string arg must stay numeric or %-formatting raises, and a
    # number cannot carry a credential shape anyway.
    _TEXT_CONVERSIONS = frozenset("sra")

    def _placeholder_map(
        self, msg: str
    ) -> tuple[set[int], set[str], dict[int, str], dict[str, str], list[int]]:
        """Sensitive arg indexes/names, conversions, and rewrite points.

        A placeholder is sensitive when a secret key directly precedes
        it in the format string (`password=%s`). The conversion map
        lets `filter` tell a `%s` arg (whose repr must be masked) from
        a `%d` arg (which must stay numeric). The rewrite points are
        the offsets of sensitive placeholders' numeric conversion
        characters: their args are replaced with `***`, so the
        conversion must become `s` or %-formatting raises -- and the
        logging module's format-error dump prints the raw args, which
        would leak exactly what the mask removed.
        """
        indexes: set[int] = set()
        names: set[str] = set()
        conversions: dict[int, str] = {}
        named_conversions: dict[str, str] = {}
        rewrites: list[int] = []
        position = 0
        for match in self._PLACEHOLDER.finditer(msg):
            if match.group(0) == "%%":
                continue
            sensitive = bool(self._KEY_BEFORE_PLACEHOLDER.search(msg[: match.start()]))
            if sensitive and match.group("conversion") not in self._TEXT_CONVERSIONS:
                rewrites.append(match.start("conversion"))
            if match.group("name"):
                named_conversions[match.group("name")] = match.group("conversion")
                if sensitive:
                    names.add(match.group("name"))
            else:
                conversions[position] = match.group("conversion")
                if sensitive:
                    indexes.add(position)
                position += 1
        return indexes, names, conversions, named_conversions, rewrites

    @staticmethod
    def _mask_arg(value: object, conversion: str | None) -> object:
        """One log arg, masked without breaking its %-formatting.

        Strings mask directly. Other objects mask through their repr
        when the placeholder renders text (`%s`/`%r`/`%a`, or unknown --
        an arg with no placeholder never renders, but masking its repr
        is harmless); the masked repr replaces the object, so a dict
        like `{"password": "..."}` cannot leak through `str(arg)` at
        format time. Numbers/bools/None and numeric conversions pass
        through: they carry no credential and `%d` requires them.
        A repr that raises is replaced rather than propagated -- the
        filter must never take down the log call it protects.
        """
        if isinstance(value, str):
            return clean_log_text(value)
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if (
            conversion is not None
            and conversion not in SanitizingLogFilter._TEXT_CONVERSIONS
        ):
            return value
        try:
            rendered = repr(value)
        except Exception:
            return "<unrepr-able arg masked>"
        return clean_log_text(rendered)

    def filter(self, record: logging.LogRecord) -> bool:
        indexes: set[int] = set()
        names: set[str] = set()
        conversions: dict[int, str] = {}
        named_conversions: dict[str, str] = {}
        if isinstance(record.msg, str):
            (
                indexes,
                names,
                conversions,
                named_conversions,
                rewrites,
            ) = self._placeholder_map(record.msg)
            msg = record.msg
            for offset in rewrites:
                msg = msg[:offset] + "s" + msg[offset + 1 :]
            record.msg = clean_log_text(msg)
        elif record.msg is not None:
            # `logger.info(obj)` renders str(obj); mask that rendering
            # now, since no later step sees the object again.
            try:
                record.msg = clean_log_text(str(record.msg))
            except Exception:
                record.msg = "<unprintable log message masked>"
        if isinstance(record.args, dict):
            record.args = {
                key: (
                    "***"
                    if key in names or self._SENSITIVE_ARG_NAME.search(key)
                    else self._mask_arg(value, named_conversions.get(key))
                )
                for key, value in record.args.items()
            }
        elif record.args:
            record.args = tuple(
                "***"
                if index in indexes
                else self._mask_arg(arg, conversions.get(index))
                for index, arg in enumerate(record.args)
            )
        if record.exc_info and record.exc_info[0] is not None and not record.exc_text:
            rendered = "".join(traceback.format_exception(*record.exc_info))
            record.exc_text = clean_log_text(rendered.rstrip("\n"), LOG_EXC_MAX_CHARS)
        return True

"""Claim-style memory: one Markdown file per remembered claim.

A claim is a single remembered fact or preference with its provenance: the
verbatim ``quote`` it came from and the ``source_session`` that produced it.
Claims are never edited in place to fix a mistake and never deleted when they
turn out wrong. A correction is a new claim that ``supersedes`` the old one;
the old file stays on disk with status ``superseded`` so the chain from the
current belief back to the original quote remains auditable.

Three statuses, with a gate between the first two:

- ``proposed`` -- suggested (typically by the agent) but not yet approved.
  A proposed claim is inert: it is excluded from :meth:`ClaimStore.list_active`
  and :meth:`ClaimStore.render_index`, and proposing a replacement does not
  supersede the claim it would replace.
- ``active`` -- in force. Only :meth:`ClaimStore.add` (a trusted, direct
  write) and :meth:`ClaimStore.approve` (which requires a non-empty
  ``approver`` identity) can produce an active claim. The caller of
  ``approve`` is responsible for having actually obtained that approver's
  consent; this module enforces that the transition cannot happen without
  naming one, and records ``approver``/``approved_at`` in the claim file
  so the audit chain shows who approved what, when. A proposal never
  carries approval fields: ``propose`` strips them, so a pre-filled
  approver cannot ride along and look like consent.
- ``superseded`` -- replaced by a newer claim, retained for the audit chain.

Reading is on demand, never bulk injection. :meth:`ClaimStore.render_index`
emits only one title line per active claim; a caller that needs the full
text, quote, or provenance of a specific claim fetches it with
:meth:`ClaimStore.get`. Nothing here loads every claim into a prompt.

On disk each claim is ``<root>/<id>.md``: YAML frontmatter carrying the
metadata fields, then the claim ``text`` as the Markdown body. Writes are
atomic (temp file in the same directory, then ``os.replace``) and ``0600``,
because quotes can contain anything the user said. Mutations hold an
inter-process flock over the whole read-modify-write, and approval is
bound to the exact content digest the approver reviewed.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import logging
import os
import re
import sys
import tempfile
import uuid
from collections import Counter
from collections.abc import Generator
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Literal, cast

import yaml

from claude_on_the_fly import settings
from claude_on_the_fly.output_sanitize import mask_secrets, strip_controls

logger = logging.getLogger(__name__)

Status = Literal["active", "superseded", "proposed"]
_STATUSES: frozenset[str] = frozenset({"active", "superseded", "proposed"})

# The id becomes a filename, so its charset is a path-safety boundary, not a
# style choice: no separators, no leading dot, no ".." anywhere.
_ID_SAFE = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]*\Z")
_MAX_ID_LENGTH = 128
_TITLE_LENGTH = 80
# render_index is injected into a prompt, so it is budgeted like one:
# at most this many title lines and this many characters total, however
# many claims the store holds. The omitted count is stated in the index
# itself rather than silently truncating the operator's memory.
_MAX_INDEX_ENTRIES = 50
_MAX_INDEX_CHARS = 4000
# A claim type is a label (`preference`, `fact`), rendered inside
# brackets in the index. Anything outside this charset -- newlines,
# brackets, backticks, controls -- is flattened away at render time so
# a type cannot forge index structure.
_TYPE_SAFE = re.compile(r"[^A-Za-z0-9 _-]+")
_MAX_TYPE_LENGTH = 32
_FRONTMATTER_FIELDS = frozenset(
    {
        "id",
        "type",
        "quote",
        "source_session",
        "created",
        "supersedes",
        "status",
        "approver",
        "approved_at",
        "approved_digest",
    }
)


class ClaimError(ValueError):
    """A claim or store operation is invalid."""


class ClaimNotFound(ClaimError, KeyError):
    """No claim file exists for the requested id."""


@dataclass(frozen=True)
class Claim:
    """One remembered claim and where it came from.

    ``id`` and ``created`` may be left empty when handing a claim to
    :meth:`ClaimStore.add` or :meth:`ClaimStore.propose`; the store fills
    them in and returns the stored claim. ``supersedes`` holds the ids of
    the claims this one replaces (usually zero or one).
    """

    id: str
    type: str
    text: str
    quote: str = ""
    source_session: str = ""
    created: str = ""
    supersedes: tuple[str, ...] = ()
    status: Status = "active"
    # Who approved this claim and when (ISO 8601 UTC), set by
    # ClaimStore.approve and persisted in the frontmatter. Empty for a
    # proposal and for a claim written through the trusted add() path
    # without naming an approver.
    approver: str = ""
    approved_at: str = ""
    # SHA-256 of the proposed claim file the approver reviewed, set
    # by approve() after verifying it still matches. The audit chain
    # therefore names the exact bytes that were let into force, and
    # a file swapped between review and approval is refused.
    approved_digest: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.type, str) or not self.type.strip():
            raise ClaimError("claim type must be a non-empty string")
        if not isinstance(self.text, str) or not self.text.strip():
            raise ClaimError("claim text must be a non-empty string")
        for field in (
            "quote",
            "source_session",
            "created",
            "approver",
            "approved_at",
            "approved_digest",
        ):
            if not isinstance(getattr(self, field), str):
                raise ClaimError(f"claim {field} must be a string")
        if self.status not in _STATUSES:
            raise ClaimError(f"unknown claim status: {self.status!r}")
        if isinstance(self.supersedes, str) or not all(
            isinstance(item, str) for item in self.supersedes
        ):
            raise ClaimError("claim supersedes must be a tuple of claim ids")
        supersedes = tuple(self.supersedes)
        if len(set(supersedes)) != len(supersedes):
            raise ClaimError("claim supersedes contains a duplicate id")
        if self.id and self.id in supersedes:
            raise ClaimError("a claim cannot supersede itself")
        object.__setattr__(self, "supersedes", supersedes)
        if self.id:
            _validate_id(self.id)


def _validate_id(claim_id: str) -> None:
    if (
        not isinstance(claim_id, str)
        or len(claim_id) > _MAX_ID_LENGTH
        or ".." in claim_id
        or not _ID_SAFE.match(claim_id)
    ):
        raise ClaimError(f"invalid claim id: {claim_id!r}")


def _serialize(claim: Claim) -> str:
    meta: dict[str, object] = {
        "id": claim.id,
        "type": claim.type,
        "quote": claim.quote,
        "source_session": claim.source_session,
        "created": claim.created,
        "supersedes": list(claim.supersedes),
        "status": claim.status,
    }
    # Approval provenance only when there is some: a proposal's file
    # must not carry empty approver fields that a reader could mistake
    # for a recorded approval, and pre-approval-era files stay valid.
    if claim.approver:
        meta["approver"] = claim.approver
    if claim.approved_at:
        meta["approved_at"] = claim.approved_at
    if claim.approved_digest:
        meta["approved_digest"] = claim.approved_digest
    frontmatter = yaml.safe_dump(meta, allow_unicode=True, sort_keys=False)
    # The body is the text plus exactly one newline; parsing removes exactly
    # one, so text round-trips byte-for-byte even if it ends with a newline
    # or contains "---" lines of its own.
    return f"---\n{frontmatter}---\n{claim.text}\n"


def _parse(raw: str, origin: str) -> Claim:
    lines = raw.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ClaimError(f"{origin}: missing YAML frontmatter")
    try:
        end = next(i for i in range(1, len(lines)) if lines[i].strip() == "---")
    except StopIteration:
        raise ClaimError(f"{origin}: unterminated YAML frontmatter") from None
    try:
        # Duplicate-key-refusing loader (J13): `status: proposed` near the
        # top and `status: active` below used to load as active, silently
        # -- an approval nobody gave, spelled as a merge accident.
        meta = settings.load_yaml_no_duplicates("\n".join(lines[1:end]))
    except ValueError as exc:
        raise ClaimError(f"{origin}: invalid YAML frontmatter: {exc}") from exc
    if not isinstance(meta, dict):
        raise ClaimError(f"{origin}: frontmatter is not a mapping")
    meta = cast("dict[str, Any]", meta)
    # Field whitelist (J13): an unrecognised key (`approvd_by:`) used to
    # be silently dropped while the claim loaded without the provenance
    # its author believed was recorded.
    unknown_fields = sorted(str(k) for k in meta if k not in _FRONTMATTER_FIELDS)
    if unknown_fields:
        raise ClaimError(
            f"{origin}: frontmatter has unrecognised field(s) "
            f"{unknown_fields}; known fields are {sorted(_FRONTMATTER_FIELDS)}"
        )
    for required in ("id", "type", "status"):
        if required not in meta:
            raise ClaimError(f"{origin}: frontmatter is missing {required!r}")
    body = "\n".join(lines[end + 1 :])
    if body.endswith("\n"):
        body = body[:-1]
    supersedes = meta.get("supersedes") or ()
    if isinstance(supersedes, str) or not isinstance(supersedes, (list, tuple)):
        raise ClaimError(f"{origin}: supersedes must be a list of claim ids")
    created = meta.get("created") or ""
    if isinstance(created, (datetime, date)):
        # Unquoted YAML timestamps load as date/datetime; normalise back to
        # the ISO string the dataclass carries.
        created = created.isoformat()
    approved_at = meta.get("approved_at") or ""
    if isinstance(approved_at, (datetime, date)):
        approved_at = approved_at.isoformat()
    try:
        return Claim(
            id=meta["id"],
            type=meta["type"],
            text=body,
            quote=meta.get("quote") or "",
            source_session=meta.get("source_session") or "",
            created=created,
            supersedes=tuple(supersedes),
            status=cast(Status, meta["status"]),
            approver=meta.get("approver") or "",
            approved_at=approved_at,
            approved_digest=meta.get("approved_digest") or "",
        )
    except ClaimError as exc:
        raise ClaimError(f"{origin}: {exc}") from exc


def _clean_type(raw: str) -> str:
    """A claim type as a single-line whitelist label for the index."""
    cleaned = _TYPE_SAFE.sub(" ", strip_controls(raw))
    cleaned = " ".join(cleaned.split())[:_MAX_TYPE_LENGTH].strip()
    return cleaned or "claim"


def _clean_title(text: str) -> str:
    """The claim's first line, safe to render as one index line.

    Controls and invisibles are stripped, secret shapes masked (a
    claim whose text quotes a credential must not re-leak it into
    every prompt), whitespace collapsed to one line, and the
    Markdown structure characters that could forge a link, code
    span, or heading are removed.
    """
    first = next((line for line in text.splitlines() if line.strip()), "")
    cleaned = mask_secrets(strip_controls(first))[0]
    cleaned = " ".join(cleaned.split())
    cleaned = cleaned.lstrip("#").strip()
    for char in "`[]<>":
        cleaned = cleaned.replace(char, "")
    if len(cleaned) > _TITLE_LENGTH:
        cleaned = cleaned[: _TITLE_LENGTH - 1].rstrip() + "…"
    return cleaned


def _index_line(claim: Claim) -> str:
    return f"- `{claim.id}` [{_clean_type(claim.type)}] {_clean_title(claim.text)}"


def _digest_matches(current: str, supplied: str) -> bool:
    import hmac

    return hmac.compare_digest(current, supplied.lower())


class ClaimStore:
    """A directory of claim files, read on demand and written atomically."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)
        if self._root.is_symlink():
            # A symlinked root redirects every claim read/write to a
            # directory the operator did not name -- the same escape a
            # symlinked claim file would be, one level up. Refuse
            # rather than follow; an operator who wants the store
            # elsewhere can point the root there directly.
            raise ClaimError(f"claim store root is a symlink: {self._root}")
        existed = self._root.exists()
        self._root.mkdir(parents=True, exist_ok=True)
        if self._root.is_symlink() or not self._root.is_dir():
            raise ClaimError(f"claim store root is not a directory: {self._root}")
        # Quotes are user speech; the store directory is private
        # whether we created it or found it loose. Tightening an
        # existing directory is deliberate: group/world access to
        # verbatim quotes is never the safe reading of an old umask.
        try:
            mode = self._root.stat().st_mode & 0o777
            if mode & 0o077:
                logger.warning(
                    "claims: tightening %s permissions from %o to 700",
                    self._root,
                    mode,
                )
                self._root.chmod(0o700)
        except OSError as exc:
            if not existed:
                with suppress(OSError):
                    self._root.chmod(0o700)
            logger.warning(
                "claims: could not check/tighten permissions on %s: %s",
                self._root,
                exc,
            )

    @contextlib.contextmanager
    def _locked(self) -> Generator[None]:
        """Exclusive flock over one store mutation (TOCTOU).

        add/propose/approve/supersede are scan-check-write sequences
        run by the daemon and the operator CLI in different
        processes; unlocked, two writers can both pass the duplicate
        check, and an approve can activate content swapped in after
        its status check. The lock file is opened O_NOFOLLOW inside
        the store root.
        """
        if self._root.is_symlink():
            raise ClaimError(f"claim store root is a symlink: {self._root}")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(self._root / ".lock", flags, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)

    def _read_bytes(self, path: Path) -> bytes:
        """One claim file's bytes, never through a symlink."""
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags)
        try:
            chunks = []
            while chunk := os.read(fd, 1024 * 1024):
                chunks.append(chunk)
            return b"".join(chunks)
        finally:
            os.close(fd)

    def digest(self, claim_id: str) -> str:
        """SHA-256 of the claim file as it stands, for approval binding.

        The approver reviews the claim, takes this digest, and hands
        it to `approve`; if the file changed in between, approval
        refuses instead of activating unreviewed content.
        """
        _validate_id(claim_id)
        path = self._path(claim_id)
        if path.is_symlink():
            raise ClaimError(f"claim file is a symlink: {path.name}")
        try:
            raw = self._read_bytes(path)
        except FileNotFoundError:
            raise ClaimNotFound(f"no such claim: {claim_id!r}") from None
        return hashlib.sha256(raw).hexdigest()

    # -- writing ---------------------------------------------------------

    def add(self, claim: Claim) -> Claim:
        """Store ``claim`` as active immediately (the trusted direct path).

        Any claims it supersedes are marked ``superseded`` and kept. Use
        :meth:`propose` instead when the claim still needs approval.
        """
        if claim.status != "active":
            raise ClaimError(
                f"add() stores active claims; got status {claim.status!r} "
                "(use propose() for unapproved claims)"
            )
        with self._locked():
            return self._activate(self._prepare(claim))

    def propose(self, claim: Claim) -> Claim:
        """Store ``claim`` as proposed: inert until :meth:`approve`.

        Any approver/approved_at the caller pre-filled is stripped: a
        proposal carrying approval fields would look, in the file,
        like consent that was never given.
        """
        if claim.status == "superseded":
            raise ClaimError("a superseded claim cannot be proposed")
        with self._locked():
            stored = replace(
                self._prepare(claim),
                status="proposed",
                approver="",
                approved_at="",
                approved_digest="",
            )
            self._write_new(stored)
            return stored

    def approve(self, claim_id: str, approver: str, digest: str) -> Claim:
        """Activate a proposed claim on `approver`'s authority.

        This is the only transition out of ``proposed``. Approving a claim
        that supersedes others marks those claims ``superseded`` (kept on
        disk) at approval time, not before. The approver and the
        approval time are persisted in the claim file, so the audit
        chain records who let this claim into force.

        `digest` is the SHA-256 (see `digest()`) of the proposed
        file the approver reviewed, and it is required: approval
        binds to exact content, so a claim swapped or edited between
        review and approval -- by the agent that proposed it, above
        all -- is refused under the store lock instead of activated.
        The verified digest is recorded as `approved_digest`.
        """
        if not isinstance(approver, str) or not approver.strip():
            raise ClaimError("approve() requires a non-empty approver")
        if not isinstance(digest, str) or not digest.strip():
            raise ClaimError(
                "approve() requires the digest of the reviewed claim "
                "(see ClaimStore.digest)"
            )
        with self._locked():
            current = self.digest(claim_id)
            if not _digest_matches(current, digest.strip()):
                raise ClaimError(
                    f"claim {claim_id!r} changed since it was reviewed "
                    "(digest mismatch); re-read it and approve the new "
                    "digest only if the new content is what was meant"
                )
            claim = self.get(claim_id)
            if claim.status != "proposed":
                raise ClaimError(
                    f"claim {claim_id!r} is {claim.status}, not proposed; "
                    "only a proposed claim can be approved"
                )
            return self._activate(
                replace(
                    claim,
                    status="active",
                    approver=approver.strip(),
                    approved_at=datetime.now(UTC).isoformat(),
                    approved_digest=current,
                )
            )

    def supersede(self, old_id: str, new: Claim) -> Claim:
        """Replace ``old_id`` with ``new`` without deleting the old claim.

        If ``new`` is proposed, it is stored as a proposal and ``old_id``
        stays active until approval; if ``new`` is active, the old claim is
        marked ``superseded`` immediately.
        """
        with self._locked():
            old = self.get(old_id)
            if old.status != "active":
                raise ClaimError(
                    f"claim {old_id!r} is {old.status}; only an active claim "
                    "can be superseded"
                )
            if new.id == old_id:
                raise ClaimError("a claim cannot supersede itself")
            supersedes = tuple(dict.fromkeys((*new.supersedes, old_id)))
            new = replace(new, supersedes=supersedes)
            if new.status == "proposed":
                stored = replace(
                    self._prepare(new),
                    status="proposed",
                    approver="",
                    approved_at="",
                    approved_digest="",
                )
                self._write_new(stored)
                return stored
            if new.status != "active":
                raise ClaimError(
                    f"add() stores active claims; got status {new.status!r} "
                    "(use propose() for unapproved claims)"
                )
            return self._activate(self._prepare(new))

    def _prepare(self, claim: Claim) -> Claim:
        """Fill in a missing id/created and reject a duplicate id."""
        if not claim.id:
            claim = replace(claim, id=f"claim-{uuid.uuid4().hex[:12]}")
        if not claim.created:
            claim = replace(claim, created=datetime.now(UTC).isoformat())
        existing, _ = self._scan()
        if any(other.id == claim.id for other in existing):
            raise ClaimError(f"claim id already exists: {claim.id!r}")
        return claim

    def _activate(self, claim: Claim) -> Claim:
        """Write ``claim`` as active and retire the claims it supersedes.

        Targets are validated before anything is written, so a bad chain
        leaves the store untouched. The new claim lands first: a crash
        between writes leaves both active, which :meth:`check` reports,
        rather than retiring the old belief with no replacement in force.
        """
        targets = []
        for target_id in claim.supersedes:
            target = self.get(target_id)
            if target.status != "active":
                raise ClaimError(
                    f"claim {claim.id!r} supersedes {target_id!r}, which is "
                    f"{target.status}, not active"
                )
            targets.append(target)
        self._write(claim)
        for target in targets:
            self._write(replace(target, status="superseded"))
        return claim

    def _write_new(self, claim: Claim) -> None:
        if self._path(claim.id).exists():
            raise ClaimError(f"claim id already exists: {claim.id!r}")
        self._write(claim)

    def _write(self, claim: Claim) -> None:
        """Atomically install one claim file at 0600."""
        if self._root.is_symlink():
            raise ClaimError(f"claim store root is a symlink: {self._root}")
        path = self._path(claim.id)
        payload = _serialize(claim).encode("utf-8")
        fd, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=self._root
        )
        temp_path = Path(temp_name)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temp_path, 0o600)
            # os.replace replaces a symlink itself rather than following it,
            # so a planted link cannot redirect the write outside the store.
            os.replace(temp_path, path)
        except BaseException:
            temp_path.unlink(missing_ok=True)
            raise
        with suppress(OSError):
            dir_fd = os.open(self._root, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    # -- reading ---------------------------------------------------------

    def get(self, claim_id: str) -> Claim:
        """Read one claim by id, whatever its status."""
        _validate_id(claim_id)
        path = self._path(claim_id)
        if path.is_symlink():
            raise ClaimError(f"claim file is a symlink: {path.name}")
        try:
            raw = self._read_bytes(path)
        except FileNotFoundError:
            raise ClaimNotFound(f"no such claim: {claim_id!r}") from None
        claim = _parse(raw.decode("utf-8"), path.name)
        if claim.id != claim_id:
            raise ClaimError(
                f"{path.name}: frontmatter id {claim.id!r} does not match "
                f"filename id {claim_id!r}"
            )
        return claim

    def list_active(self) -> list[Claim]:
        """All active claims, read from disk on each call (no cache).

        Proposed and superseded claims are excluded. Prefer
        :meth:`render_index` plus :meth:`get` when only some claims are
        needed; this returns full text and quotes.
        """
        return self._list("active")

    def list_proposed(self) -> list[Claim]:
        """All proposed claims awaiting approval, oldest first."""
        return self._list("proposed")

    def _list(self, status: Status) -> list[Claim]:
        claims, problems = self._scan()
        # One corrupt file must not take the whole store down with it:
        # a hand-edited claim with broken YAML would otherwise make
        # every read -- including the prompt index -- fail until the
        # operator finds it. Skip the bad files, log each, and let
        # check() be the path that reports them as problems.
        for problem in problems:
            logger.warning("claims: skipping unreadable claim file: %s", problem)
        selected = [claim for claim in claims if claim.status == status]
        return sorted(selected, key=lambda claim: (claim.created, claim.id))

    def render_index(self) -> str:
        """A title-only index of active claims, safe to inject as-is.

        One line per claim: id, type, and the first line of its text
        (truncated). Quotes, provenance, and the rest of the text stay on
        disk until fetched with :meth:`get`.

        Every rendered field is sanitized for prompt injection: the
        type is flattened to a single-line whitelist label, the title
        has controls/invisibles stripped and secret shapes masked, and
        neither can break the one-line-per-claim structure or forge a
        heading, fence, or extra index entry. The whole index is
        capped (_MAX_INDEX_ENTRIES / _MAX_INDEX_CHARS) with the
        omitted count stated, so a growing store cannot flood the
        prompt it is injected into.
        """
        lines = ["# Claims", ""]
        active = self.list_active()
        if not active:
            lines.append("(none)")
            return "\n".join(lines) + "\n"
        shown = 0
        for claim in active[:_MAX_INDEX_ENTRIES]:
            line = _index_line(claim)
            # Reserve room for the omission note so the cap is a cap
            # on the whole index, note included.
            reserve = 64
            if sum(len(item) + 1 for item in lines) + len(line) + 1 + reserve > (
                _MAX_INDEX_CHARS
            ):
                break
            lines.append(line)
            shown += 1
        omitted = len(active) - shown
        if omitted:
            lines.append(
                f"- … ({omitted} more active claim(s) omitted from this "
                "index; fetch by id or run `cotf-claims list`)"
            )
        return "\n".join(lines) + "\n"

    # -- integrity -------------------------------------------------------

    def check(self) -> list[str]:
        """Report chain-integrity problems; an empty list means healthy.

        Catches unparseable or symlinked files, filename/id mismatches,
        duplicate ids, supersedes links to missing claims (broken chains),
        supersedes cycles, and status inconsistencies (an active claim
        already replaced by another active claim, or a superseded claim
        with no live successor).
        """
        claims, problems = self._scan()
        by_id: dict[str, Claim] = {}
        for claim in claims:
            by_id.setdefault(claim.id, claim)
        for claim_id, count in sorted(Counter(c.id for c in claims).items()):
            if count > 1:
                problems.append(f"duplicate claim id: {claim_id!r} ({count} files)")

        successors: dict[str, list[Claim]] = {}
        for claim in claims:
            for target_id in claim.supersedes:
                successors.setdefault(target_id, []).append(claim)
                if target_id not in by_id:
                    problems.append(
                        f"broken chain: claim {claim.id!r} supersedes "
                        f"missing claim {target_id!r}"
                    )
        problems.extend(self._find_cycles(by_id))
        for claim in by_id.values():
            live = [s for s in successors.get(claim.id, []) if s.status != "proposed"]
            if claim.status == "active" and any(s.status == "active" for s in live):
                problems.append(
                    f"claim {claim.id!r} is active but already superseded "
                    "by an active claim"
                )
            if claim.status == "superseded" and not live:
                problems.append(
                    f"claim {claim.id!r} is superseded but has no successor"
                )
            if claim.status == "proposed" and (
                claim.approver or claim.approved_at or claim.approved_digest
            ):
                problems.append(
                    f"claim {claim.id!r} is proposed but carries approval "
                    "fields (approver/approved_at/approved_digest) it "
                    "should not have"
                )
        return problems

    @staticmethod
    def _find_cycles(by_id: dict[str, Claim]) -> list[str]:
        problems: list[str] = []
        state: dict[str, str] = {}  # id -> "visiting" | "done"

        def visit(claim_id: str, stack: list[str]) -> None:
            state[claim_id] = "visiting"
            stack.append(claim_id)
            for target_id in by_id[claim_id].supersedes:
                if target_id not in by_id:
                    continue
                if state.get(target_id) == "visiting":
                    cycle = [*stack[stack.index(target_id) :], target_id]
                    problems.append("supersedes cycle: " + " -> ".join(cycle))
                elif target_id not in state:
                    visit(target_id, stack)
            stack.pop()
            state[claim_id] = "done"

        for claim_id in sorted(by_id):
            if claim_id not in state:
                visit(claim_id, [])
        return problems

    def _scan(self) -> tuple[list[Claim], list[str]]:
        """Parse every claim file, collecting problems instead of raising."""
        claims: list[Claim] = []
        problems: list[str] = []
        for path in sorted(self._root.glob("*.md")):
            if path.is_symlink():
                problems.append(f"{path.name}: claim file is a symlink")
                continue
            try:
                claim = _parse(self._read_bytes(path).decode("utf-8"), path.name)
            except (ClaimError, OSError, UnicodeDecodeError) as exc:
                problems.append(str(exc))
                continue
            if claim.id != path.stem:
                problems.append(
                    f"{path.name}: frontmatter id {claim.id!r} does not "
                    f"match filename id {path.stem!r}"
                )
            claims.append(claim)
        return claims, problems

    def _path(self, claim_id: str) -> Path:
        _validate_id(claim_id)
        return self._root / f"{claim_id}.md"


def _default_root() -> Path:
    """Where the CLI looks when --root is not given.

    Mirrors the agent's claims root (`DATA_DIR/state/claims`, with
    DATA_DIR from COTF_DATA_DIR) without importing the agent module --
    claims is imported by the agent, and a CLI that drags the whole
    daemon in to list a directory would be its own bug. COTF_CLAIMS_ROOT
    overrides both, for a store kept elsewhere.
    """
    override = os.environ.get("COTF_CLAIMS_ROOT", "").strip()
    if override:
        return Path(override).expanduser()
    data_dir = os.environ.get("COTF_DATA_DIR", "").strip()
    base = (
        Path(data_dir).expanduser() if data_dir else Path.home() / ".claude-on-the-fly"
    )
    return base / "state" / "claims"


def main(argv: list[str] | None = None) -> int:
    """`cotf-claims`: propose / approve / list / check over a claim store.

    The operator-facing half of the approval gate: the agent proposes,
    a human runs `cotf-claims approve <id> --approver <name>`, and only
    then does the claim enter the index the agent reads. Exit codes:
    0 success (for check: healthy), 1 check found problems, 2 usage or
    store error.
    """
    parser = argparse.ArgumentParser(
        prog="cotf-claims", description="Claim-style memory store"
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="claim store directory (default: $COTF_CLAIMS_ROOT or "
        "$COTF_DATA_DIR/state/claims)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    propose = sub.add_parser("propose", help="store a claim as proposed (inert)")
    propose.add_argument("--type", required=True, help="claim type label")
    propose.add_argument("--text", required=True, help="the claim text")
    propose.add_argument("--quote", default="", help="verbatim source quote")
    propose.add_argument("--source-session", default="", help="originating session")
    propose.add_argument("--id", default="", help="claim id (default: generated)")
    propose.add_argument(
        "--supersedes",
        default="",
        help="comma-separated ids this claim would replace on approval",
    )

    approve = sub.add_parser("approve", help="activate a proposed claim")
    approve.add_argument("claim_id")
    approve.add_argument(
        "--approver", required=True, help="who is approving (recorded in the file)"
    )
    approve.add_argument(
        "--digest",
        required=True,
        help="SHA-256 of the proposed claim file as reviewed "
        "(shown by `cotf-claims list --status proposed`); approval "
        "refuses if the file changed since",
    )

    listing = sub.add_parser("list", help="list claims, one sanitized line each")
    listing.add_argument(
        "--status",
        choices=["active", "proposed", "superseded", "all"],
        default="active",
    )

    sub.add_parser("check", help="report store integrity problems")

    args = parser.parse_args(argv)
    try:
        store = ClaimStore(args.root if args.root is not None else _default_root())
        if args.command == "propose":
            supersedes = tuple(
                item.strip() for item in args.supersedes.split(",") if item.strip()
            )
            stored = store.propose(
                Claim(
                    id=args.id,
                    type=args.type,
                    text=args.text,
                    quote=args.quote,
                    source_session=args.source_session,
                    supersedes=supersedes,
                    status="proposed",
                )
            )
            print(f"proposed {stored.id}")
            return 0
        if args.command == "approve":
            approved = store.approve(
                args.claim_id, approver=args.approver, digest=args.digest
            )
            print(
                f"approved {approved.id} by {approved.approver} "
                f"at {approved.approved_at}"
            )
            return 0
        if args.command == "list":
            if args.status == "all":
                claims = [
                    *store.list_active(),
                    *store.list_proposed(),
                    *store._list("superseded"),
                ]
            else:
                claims = store._list(args.status)
            for claim in claims:
                suffix = ""
                if claim.status == "proposed":
                    with suppress(ClaimError):
                        suffix = f" digest={store.digest(claim.id)}"
                print(f"{_index_line(claim)} ({claim.status}){suffix}")
            if not claims:
                print("(none)")
            return 0
        # check
        problems = store.check()
        for problem in problems:
            print(problem)
        if problems:
            return 1
        print("ok")
        return 0
    except ClaimError as exc:
        print(f"cotf-claims: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

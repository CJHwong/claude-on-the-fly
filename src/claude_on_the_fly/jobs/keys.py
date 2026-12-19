"""Turning a job key into something safe to put in a path.

A job key is whatever a producer chose to identify one unit of work: `jira/ACE-1234`,
`owner/repo#42`, an entry name. Two places then use it as a single filename
component — the workspace directory a keyed job resumes in, and the queue's job
id — so it has to survive both without changing meaning.

The charset deliberately excludes `.`, which the queue's archive naming makes
load-bearing: `done/` distinguishes `<id>.json` from `<id>.result.json` and
`<id>.delivered.json` by suffix, so a key allowed to contain dots could produce
an id whose job file is indistinguishable from another id's result file.

Sanitizing used to be many-to-one (`a/b` and `a?b` both became `a_b`), so two
different keys collided into one segment -- a shared dedup slot, and worse, a
shared session/workspace directory for two different items. A lossy
sanitization now carries a digest of the original (`a_b-<digest>`), so distinct
keys stay distinct while a key that needs no sanitizing (`ACE-1234`) keeps its
readable spelling and its existing filenames.

Runs of unsafe characters collapse to a *single* `_`, which is load-bearing
rather than cosmetic: it means a sanitized segment can never contain `__`, so the
queue can join an entry name and an item key with `__` and split them back apart
unambiguously. Without the collapse, an entry called `jira` could not be told
from one called `jira_extra` when counting what each has outstanding.
"""

from __future__ import annotations

import hashlib
import re

# `_` counts as unsafe so that a run mixing it with other unsafe characters
# (`a/_b`) collapses to one `_` rather than into two adjacent replacements.
_UNSAFE = re.compile(r"[^A-Za-z0-9-]+")

# Room for the `<time_ns>-` prefix (20), a `__` separator, an entry name, and the
# longest archive suffix (`.delivered.json`, 15) inside the 255-byte filename
# limit every filesystem here honors.
MAX_SEGMENT = 96
# Long enough that a truncation collision needs ~4 billion keys sharing a prefix.
_DIGEST_CHARS = 8


# A value that may be joined into a path *verbatim* (a job's `platform`, its
# `id`, a cron entry name read back out of `origin`): one component, no
# separators, no dots, so `..`, `/etc`, and `a/b` are all refused rather than
# sanitized. Sanitizing (`safe_segment`) is for producer-chosen keys, where
# many-to-one is acceptable; these fields name a directory or a file the
# daemon itself chose, so a value outside the whitelist is forged or corrupt
# and the caller should refuse it, not quietly rename it.
_SAFE_PATH_SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")


def is_safe_path_segment(value: object) -> bool:
    """Whether `value` may be used verbatim as one path component."""
    return isinstance(value, str) and _SAFE_PATH_SEGMENT.fullmatch(value) is not None


def safe_segment(value: str, max_len: int = MAX_SEGMENT) -> str:
    """`value` reduced to one path/filename component, injectively.

    A value that is already one safe segment is returned verbatim, so
    ordinary tracker keys keep their filenames. Anything sanitizing had to
    change -- punctuation collapsed to `_`, or truncation -- gains a digest
    of the *original*: `jira/ACE-1`, `jira.ACE-1`, and `jira#ACE-1` are
    three items and must not share a session directory, a dedup slot, or a
    key-state file just because they sanitize alike. Two keys sharing a
    long prefix likewise stay distinct after truncation.
    """
    cleaned = _UNSAFE.sub("_", value)
    if cleaned == value and len(cleaned) <= max_len:
        return cleaned
    if not value:
        return ""
    digest = hashlib.blake2b(
        value.encode("utf-8", "backslashreplace"), digest_size=8
    ).hexdigest()[:_DIGEST_CHARS]
    keep = max(0, max_len - _DIGEST_CHARS - 1)
    return f"{cleaned[:keep]}-{digest}"


def session_segment(session_key: str) -> str:
    """Directory name for a session key: `safe_segment`, digest included.

    Named separately because the session directory is where a sanitizing
    collision does real damage (two items resuming in one workspace), and
    callers should not have to know which helper carries the digest.
    """
    return safe_segment(session_key)


def split_key(key: str) -> tuple[str, str]:
    """A job key as its `(entry, item)` halves.

    Producers name work `<entry>/<item>` — the cron entry that found it, then the
    thing itself. A key with no `/` is all entry and no item, which is what a
    plain scheduled prompt looks like: the entry IS the unit of work.
    """
    entry, _, item = key.partition("/")
    return entry, item


def queue_filename(job_id: str, key: str | None) -> str:
    """The `new/`/`cur/` filename for a job.

    An unkeyed job keeps the bare `<id>.json` every job used before keys existed.
    A keyed one appends its entry and item, so answering "is this item already
    queued?" and "how many of this entry's items are outstanding?" is a glob over
    two directories with no file reads at all — which matters because the producer
    asks both on every fire.

    `__` separates the three parts and cannot occur inside any of them: sanitizing
    collapses unsafe runs to a single `_`, and the id is `<digits>-<hex>`. So
    `split("__")` recovers them exactly, however many `-` or single `_` the entry
    and item contain.
    """
    if key is None:
        return f"{job_id}.json"
    entry, item = split_key(key)
    return f"{job_id}__{safe_segment(entry)}__{safe_segment(item)}.json"


def job_id_from_filename(name: str) -> str:
    """The job id out of a `new/`/`cur/` filename, keyed or not.

    The inverse of `queue_filename`'s first component. Callers that want the id
    must go through this rather than reaching for `Path.stem`, which on a keyed
    file is the id *plus* its entry and item.
    """
    stem = name[: -len(".json")] if name.endswith(".json") else name
    return stem.split("__", 1)[0]


def filename_glob(entry: str, item: str | None = None) -> str:
    """Glob matching one entry's queued files, or one specific item's.

    Used for the two producer-side questions: dedup (`item` given) and the
    `max_concurrent` cap (`item` omitted).
    """
    if item is None:
        return f"*__{safe_segment(entry)}__*.json"
    return f"*__{safe_segment(entry)}__{safe_segment(item)}.json"

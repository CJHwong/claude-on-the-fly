"""Runtime permission grants: ask the operator, then widen policy in place.

A deny-by-default egress policy has one practical problem: the allowlist is
never complete on day one, and every gap surfaces as a failed run. This module
turns a denial into a question. The requester (the broker, the CONNECT proxy)
blocks on `ApprovalGate.request`; the operator answers on whatever frontend is
attached; an approval writes a scoped, expiring grant that the requester
consults from then on.

Nothing here trusts the agent. Requests are built from what the *proxy*
observed (the host it tried to reach, the method it used), never from text the
agent authored, because an agent under injection would otherwise write its own
justification. See docs/agent/broker.md for the threat model.

Three limits keep the ask channel from becoming the weak point:

  never-ask   Some subjects are refused without asking. An operator tapping
              "approve" on a phone is the softest link in the chain, so the
              things an injection payload wants most are not offered at all.
  rate limit  A burst of requests is one signal, not N independent decisions.
              Past the threshold the gate denies without asking.
  expiry      Every grant carries a TTL and dies with the process. Persisting
              one is a separate, deliberate act that this module does not do.

Decisions are logged at INFO through the standard logging path, which is the
grant ledger: logs.py already owns naming, rollover, and retention.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Protocol

logger = logging.getLogger(__name__)

# Default seconds an operator has to answer before the gate gives up and
# denies. Bounded because the caller is holding a live HTTP connection open;
# both the Anthropic SDK and codex impose their own request timeouts, so a
# wait longer than this produces a client-side error rather than a grant.
DEFAULT_TIMEOUT_SECONDS = 90.0

# Default lifetime of an approved grant. Session-scoped by intent: the store
# lives in the daemon process, so a restart clears everything regardless.
DEFAULT_TTL_SECONDS = 3600.0

# Requests allowed inside _RATE_WINDOW_SECONDS before the gate stops asking.
# A hijacked agent probing for an open host generates a burst; a human doing
# real work generates a trickle.
_RATE_LIMIT = 10
_RATE_WINDOW_SECONDS = 600.0

# The same ceiling is wrong for tool permissions. Ten questions per ten minutes
# suits egress, where a burst of distinct hosts is the signal itself. A supervised
# turn legitimately asks far more often than that -- a first pass over an
# unfamiliar repo produced prompts for chmod, find, sudo, curl and git init inside
# one turn -- and hitting the ceiling auto-denies the rest silently, which reads
# to the operator as the agent giving up for no reason. Budgets are per kind so
# neither shape can spend the other's.
TOOL_RATE_LIMIT = 60
TOOL_RATE_WINDOW_SECONDS = 600.0

# How long a denial suppresses the same question. Agents retry hard: a live run
# with codex produced 50 prompts for one denied host, because a "no" was not
# remembered at all and each retry asked again. Short enough that the operator
# can still change their mind later in the run, long enough to absorb a retry
# storm. Distinct from the rate limit, which bounds *distinct* subjects.
_DENY_COOLDOWN_SECONDS = 120.0

# Hard bounds on the in-memory maps. A hijacked agent can mint distinct
# subjects faster than any TTL expires them; without a cap the maps are
# a memory pin, and without a sweep the dead entries never leave.
_MAX_GRANTS = 4096
_MAX_DENIED = 4096
_MAX_PENDING_ASKS = 128


@dataclass(frozen=True)
class ApprovalRequest:
    """One permission question, built from observed facts only.

    :param kind: Requester-defined category, e.g. "host" or "route-scope".
        Used for grant-store keying and for the operator-facing label.
    :param subject: The exact thing being requested, e.g. "api.github.com:443".
        This is the grant key, so it must be the full precise scope.
    :param detail: Mechanical context for the operator: what tried to do what.
        Never agent-authored prose.
    :param ttl_seconds: How long an approval lasts.
    :param origin: Optional cotf-authored headline, e.g. "Bash, asked by claude".
        Set it when the subject is a digest rather than something a human reads --
        a pty grant key is `pty:Bash:f5771755993b`, which as a headline says
        nothing. Frontends lead with this and move the subject to the footer. Left
        empty by requesters whose subject *is* the readable thing (a host, a
        command), so their cards are unchanged.
    :param scope: Optional human-readable statement of what a grant here would
        cover, for the same reason: a digest subject says nothing about scope. Shown
        in full, not truncated -- the operator is deciding on the whole command, and
        a tail cut off the end is exactly where an unexpected path would sit. The
        requester bounds the length before setting it. Display and log text only:
        `key` stays the identity, because the text a pty dialog yields is
        wrap-damaged and cannot be trusted to reproduce a command exactly.
    """

    kind: str
    subject: str
    detail: str
    ttl_seconds: float = DEFAULT_TTL_SECONDS
    origin: str = ""
    scope: str = ""

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.subject}"


def _covers(req: ApprovalRequest) -> str:
    """ " covers <scope>" for a log line, or "" when the key already says it.

    The GRANTED and denied lines used to print the key alone, which for a pty grant
    is `tool:pty:Bash:f5771755993b` -- unmatchable against anything without going
    back to the ask line further up the log. Full text, not `scope_display`: a log
    is read with a pager, not on a phone.

    Last on the line, after the durations, because the scope is free text: with the
    duration behind it a line ended "...This command requires approval for 1800s",
    which reads as the approval lasting 1800s rather than the grant.
    """
    return f", covers {req.scope}" if req.scope else ""


class ApprovalGate(Protocol):
    """Asks a human whether to grant a request. Must fail closed."""

    async def request(self, req: ApprovalRequest) -> bool:
        """Return True to grant. Any error, timeout, or absent operator is False."""
        ...


class DenyAllGate:
    """The safe default: never asks, never grants.

    Used when no frontend is attached or no operator chat is configured, so an
    unconfigured deployment behaves exactly like the pre-approval build.
    """

    async def request(self, req: ApprovalRequest) -> bool:
        logger.info("approval: deny %s (no approval channel configured)", req.key)
        return False


class GrantStore:
    """Live, expiring grants consulted by the broker and the CONNECT proxy.

    Keyed by `ApprovalRequest.key`. Expiry is checked on read rather than swept
    on a timer: reads are frequent and cheap, and a lazily-expired entry can
    never be observed as valid.
    """

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._expiry: dict[str, float] = {}

    def grant(self, key: str, ttl_seconds: float) -> None:
        if len(self._expiry) >= _MAX_GRANTS:
            self.sweep()
        self._expiry[key] = self._clock() + ttl_seconds

    def allows(self, key: str) -> bool:
        return self.remaining(key) is not None

    def remaining(self, key: str) -> float | None:
        """Seconds left on `key`'s grant, or None when there is no live grant.

        Callers that open something under a grant (an egress tunnel) cap
        that thing's lifetime at this, so it cannot outlive the decision
        that authorised it merely because it started near the end.
        """
        expires_at = self._expiry.get(key)
        if expires_at is None:
            return None
        left = expires_at - self._clock()
        if left <= 0:
            del self._expiry[key]
            return None
        return left

    def revoke(self, key: str) -> None:
        """Remove one live grant immediately, if it exists."""
        self._expiry.pop(key, None)

    def sweep(self) -> int:
        """Drop every expired grant now; return how many were dropped.

        Expiry is otherwise lazy (checked on read), so a store nobody
        reads again keeps dead entries forever. Sweeping is what bounds
        the map in a long-lived daemon; `grant` sweeps opportunistically
        once the map is large, and callers may sweep on a timer.
        """
        now = self._clock()
        dead = [key for key, exp in self._expiry.items() if exp <= now]
        for key in dead:
            del self._expiry[key]
        return len(dead)

    def active(self) -> list[str]:
        """Unexpired grant keys, for the startup summary and heartbeat."""
        return [key for key in list(self._expiry) if self.allows(key)]


@dataclass
class ApprovalPolicy:
    """What the gate refuses to even ask about, and how often it will ask.

    :param never_ask: Subjects that are denied without reaching the operator.
        Matched by exact subject or, when an entry ends in "*", by prefix.
    :param rate_limit: Requests permitted per window before auto-deny.
    :param window_seconds: The rate-limit window.
    """

    never_ask: frozenset[str] = frozenset()
    rate_limit: int = _RATE_LIMIT
    window_seconds: float = _RATE_WINDOW_SECONDS
    deny_cooldown_seconds: float = _DENY_COOLDOWN_SECONDS

    def refuses(self, subject: str) -> bool:
        for entry in self.never_ask:
            if entry.endswith("*") and subject.startswith(entry[:-1]):
                return True
            if entry == subject:
                return True
        return False


def tool_policy() -> ApprovalPolicy:
    """The policy for `kind="tool"` requests: the same shape, a looser ceiling.

    Nothing is never-asked here. The egress never-ask tier exists because a
    metadata endpoint is a subject no legitimate task needs and an operator could
    be talked into approving; a tool call has no equivalent set, and inventing one
    would be a denylist pretending to be a boundary.
    """
    return ApprovalPolicy(
        rate_limit=TOOL_RATE_LIMIT,
        window_seconds=TOOL_RATE_WINDOW_SECONDS,
    )


class GlobalApprovalBudget:
    """One ask budget shared across every ApprovalBroker (all sessions/kinds).

    Per-kind, per-session rate limits bound one conversation; they do
    not bound the operator. N sessions each asking at their own limit
    is N times the prompts, and prompt fatigue is the failure the rate
    limit exists to prevent. The frontend wiring constructs ONE of
    these and passes it as ``ApprovalBroker(global_budget=...)`` to
    every broker it creates; brokers without one behave as before.
    Thread-safe: brokers live on several event loops/threads.
    """

    def __init__(
        self,
        limit: int = 120,
        window_seconds: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit <= 0 or window_seconds <= 0:
            raise ValueError("global approval budget needs a positive limit/window")
        self._limit = limit
        self._window = window_seconds
        self._clock = clock
        self._recent: deque[float] = deque()
        self._lock = threading.Lock()

    def try_acquire(self) -> bool:
        """Charge one operator question; False when the window is full."""
        now = self._clock()
        with self._lock:
            cutoff = now - self._window
            while self._recent and self._recent[0] < cutoff:
                self._recent.popleft()
            if len(self._recent) >= self._limit:
                return False
            self._recent.append(now)
            return True

    def remaining(self) -> int:
        now = self._clock()
        with self._lock:
            cutoff = now - self._window
            while self._recent and self._recent[0] < cutoff:
                self._recent.popleft()
            return max(0, self._limit - len(self._recent))


class _QuotaLike(Protocol):
    """policy.Quota's shape, without importing policy (it imports us)."""

    @property
    def limit(self) -> int: ...

    @property
    def window_seconds(self) -> float | None: ...


class QuotaTracker:
    """Counts calls against a policy quota (policy.Quota) at the caller.

    The policy engine reports the tightest quota on a decision and
    deliberately does not count: only the caller knows what one call
    is. This is that counter, shared by the egress proxy (one tunnel),
    the credential broker (one request) and the command broker (one
    execution). `window_seconds=None` counts for the tracker's whole
    lifetime (a session proxy, a broker process); a window makes it a
    rolling limit. Keys are bounded and swept so distinct subjects
    cannot pin memory. Thread-safe.
    """

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 4096,
    ) -> None:
        self._clock = clock
        self._max_keys = max_keys
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def charge(self, key: str, quota: _QuotaLike | None) -> bool:
        """Record one call against `quota`; False when it would exceed it.

        `quota` is a policy.Quota (duck-typed: .limit, .window_seconds)
        or None, which always allows and records nothing.
        """
        if quota is None:
            return True
        limit = int(quota.limit)
        window = quota.window_seconds
        now = self._clock()
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= self._max_keys:
                    self._sweep_locked(now)
                if len(self._hits) >= self._max_keys:
                    # Cannot track a new key without unbounded growth;
                    # fail closed rather than wave the call through.
                    return False
                hits = self._hits[key] = deque()
            if window is not None:
                cutoff = now - float(window)
                while hits and hits[0] < cutoff:
                    hits.popleft()
            if len(hits) >= limit:
                return False
            hits.append(now)
            return True

    def _sweep_locked(self, now: float) -> None:
        # Lifetime quotas (no window) never expire by time; only keys
        # whose hits are all older than a day are dropped, which can
        # only matter for windowed quotas shorter than that.
        stale = [
            key
            for key, hits in self._hits.items()
            if not hits or hits[-1] < now - 86400.0
        ]
        for key in stale:
            del self._hits[key]

    def sweep(self) -> None:
        with self._lock:
            self._sweep_locked(self._clock())


class ApprovalBroker:
    """Wraps a gate with the grant store, the never-ask tier, and rate limiting.

    This is what requesters depend on. `check` is the whole contract: it returns
    True if the subject is already granted or the operator grants it now, and
    False for everything else including every failure path.

    Concurrent requests for the same subject collapse onto one question: the
    first caller asks, the rest await the same answer. Without this, an agent
    retrying a blocked host three times would spam the operator with three
    identical prompts.
    """

    def __init__(
        self,
        gate: ApprovalGate,
        *,
        policy: ApprovalPolicy | None = None,
        policies: dict[str, ApprovalPolicy] | None = None,
        store: GrantStore | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        clock: Callable[[], float] = time.monotonic,
        label: str = "",
        global_budget: GlobalApprovalBudget | None = None,
        max_pending: int = _MAX_PENDING_ASKS,
    ) -> None:
        self._gate = gate
        # `policy` stays the default for every kind, so the egress caller that
        # predates this is unchanged. `policies` overrides it per kind, which is
        # what keeps a turn's worth of tool prompts from spending the budget that
        # exists to blunt host probing.
        self._policy = policy or ApprovalPolicy()
        self._policies = dict(policies or {})
        self._store = store or GrantStore(clock=clock)
        self._timeout = timeout_seconds
        self._clock = clock
        # Brokers are per-session, so a grant in one chat is invisible to
        # another. Without this the log cannot show which session's store a
        # decision landed in, and the confinement is unverifiable.
        self._label = label
        # kind -> when each recent question was asked. Separate deques rather than
        # one shared, for the same reason the policies are separate.
        self._recent: dict[str, deque[float]] = {}
        self._in_flight: dict[str, asyncio.Future[bool]] = {}
        # key -> when the operator's "no" stops suppressing the question.
        self._denied_until: dict[str, float] = {}
        self._global_budget = global_budget
        self._max_pending = max_pending

    @property
    def store(self) -> GrantStore:
        return self._store

    @property
    def timeout_seconds(self) -> float:
        return self._timeout

    @property
    def _tag(self) -> str:
        """Log prefix identifying which session's grant store this is."""
        return f"approval[{self._label}]" if self._label else "approval"

    def allows(self, key: str) -> bool:
        """True if `key` is already granted. No question is asked."""
        return self._store.allows(key)

    def remaining(self, key: str) -> float | None:
        """Seconds left on `key`'s standing grant, or None. See GrantStore."""
        return self._store.remaining(key)

    def update_timeout(self, timeout_seconds: float) -> None:
        """Apply a reloaded answer window to subsequent approval requests."""
        self._timeout = timeout_seconds

    async def check(self, req: ApprovalRequest) -> bool:
        """Grant `req` from the store, or ask the operator once and cache."""
        policy = self.policy_for(req.kind)
        # Never-ask outranks a standing grant. The tier exists for subjects
        # no operator tap may authorise; checking the store first meant a
        # grant minted before the subject entered the tier (or by a broker
        # wired without it) kept authorising it until expiry, which is the
        # one outcome the tier is defined to prevent. Revoke as well as
        # refuse, so the dead grant cannot revive if the tier is edited.
        if policy.refuses(req.subject):
            self._store.revoke(req.key)
            logger.warning(
                "%s: refuse %s without asking (never-ask policy)", self._tag, req.key
            )
            return False
        if self._store.allows(req.key):
            # Reusing a grant used to be silent, which left the busiest outcome
            # in a long run with no record at all: after the first approval every
            # later request produced nothing here.
            logger.debug("%s: %s allowed by standing grant", self._tag, req.key)
            return True
        if self._in_deny_cooldown(req.key):
            return False
        if (
            len(self._denied_until) > _MAX_DENIED
            or len(self._store._expiry) > _MAX_GRANTS
        ):
            self.sweep()
        if req.key not in self._in_flight and len(self._in_flight) >= self._max_pending:
            logger.warning(
                "%s: deny %s (%d approval questions already pending)",
                self._tag,
                req.key,
                len(self._in_flight),
            )
            return False
        if self._rate_limited(req.kind):
            logger.warning(
                "%s: deny %s (rate limit: >%d %s requests in %.0fs, active grants %s)",
                self._tag,
                req.key,
                policy.rate_limit,
                req.kind,
                policy.window_seconds,
                self._store.active(),
            )
            return False
        if (
            self._global_budget is not None
            and req.key not in self._in_flight
            and not self._global_budget.try_acquire()
        ):
            logger.warning(
                "%s: deny %s (global approval budget exhausted across sessions)",
                self._tag,
                req.key,
            )
            return False
        return await self._ask_once(req)

    def sweep(self) -> None:
        """Drop expired grants, deny-cooldowns and stale rate windows."""
        self._store.sweep()
        now = self._clock()
        for key in [k for k, until in self._denied_until.items() if until <= now]:
            del self._denied_until[key]
        for kind, recent in list(self._recent.items()):
            cutoff = now - self.policy_for(kind).window_seconds
            while recent and recent[0] < cutoff:
                recent.popleft()
            if not recent:
                del self._recent[kind]

    def policy_for(self, kind: str) -> ApprovalPolicy:
        """The policy governing `kind`, falling back to the shared default."""
        return self._policies.get(kind, self._policy)

    async def _ask_once(self, req: ApprovalRequest) -> bool:
        """Ask, collapsing concurrent duplicates onto a single question."""
        existing = self._in_flight.get(req.key)
        if existing is not None:
            logger.info(
                "%s: %s already pending, joining that request", self._tag, req.key
            )
            return await asyncio.shield(existing)

        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._in_flight[req.key] = future
        granted = False
        try:
            granted = await self._invoke_gate(req)
        finally:
            self._in_flight.pop(req.key, None)
            # Resolved in the finally, not after the await, so the joiners always
            # get an answer. When the first asker's turn is aborted mid-question
            # this raises CancelledError, and settling the future only on the
            # success path left every joined caller awaiting it forever — holding
            # a live CONNECT open, since `check` has no timeout of its own.
            if not future.done():
                future.set_result(granted)
        return granted

    async def _invoke_gate(self, req: ApprovalRequest) -> bool:
        """Run the gate under a timeout. Every failure mode denies."""
        self._recent.setdefault(req.kind, deque()).append(self._clock())
        logger.info(
            "%s: asking operator about %s via %s (%s)",
            self._tag,
            req.key,
            type(self._gate).__name__,
            req.detail,
        )
        try:
            granted = await asyncio.wait_for(
                self._gate.request(req), timeout=self._timeout
            )
        except TimeoutError:
            logger.warning(
                "%s: deny %s (no answer in %.0fs)", self._tag, req.key, self._timeout
            )
            return False
        except Exception:
            # A frontend failure must not become an accidental grant.
            logger.exception("%s: deny %s (gate raised)", self._tag, req.key)
            return False
        if not granted:
            if len(self._denied_until) >= _MAX_DENIED:
                self.sweep()
            self._denied_until[req.key] = (
                self._clock() + self._policy.deny_cooldown_seconds
            )
            logger.info(
                "%s: operator denied %s (not asking again for %.0fs)%s",
                self._tag,
                req.key,
                self._policy.deny_cooldown_seconds,
                _covers(req),
            )
            return False
        self._store.grant(req.key, req.ttl_seconds)
        logger.warning(
            "%s: operator GRANTED %s for %.0fs%s",
            self._tag,
            req.key,
            req.ttl_seconds,
            _covers(req),
        )
        return True

    def _in_deny_cooldown(self, key: str) -> bool:
        """True if the operator recently said no to this exact subject.

        Suppresses the retry storm an agent generates after a denial without
        making the "no" permanent: once the window passes the question can be
        asked again, so the operator is free to change their mind mid-run.
        """
        until = self._denied_until.get(key)
        if until is None:
            return False
        if self._clock() >= until:
            del self._denied_until[key]
            return False
        logger.info(
            "%s: deny %s (operator already declined, %.0fs of cooldown left)",
            self._tag,
            key,
            until - self._clock(),
        )
        return True

    def _rate_limited(self, kind: str) -> bool:
        policy = self.policy_for(kind)
        recent = self._recent.setdefault(kind, deque())
        cutoff = self._clock() - policy.window_seconds
        while recent and recent[0] < cutoff:
            recent.popleft()
        return len(recent) >= policy.rate_limit


@dataclass
class RecordingGate:
    """Test double: answers from a fixed script and records what it was asked."""

    answers: dict[str, bool] = field(default_factory=dict)
    default: bool = False
    seen: list[ApprovalRequest] = field(default_factory=list)

    async def request(self, req: ApprovalRequest) -> bool:
        self.seen.append(req)
        return self.answers.get(req.subject, self.default)


def gate_from_frontend(frontend: object, chat_id: int | None = None) -> ApprovalGate:
    """Adapt a frontend's `ask_approval` into an ApprovalGate.

    `chat_id` binds this gate to one session so the prompt lands in the
    conversation that caused it. Pass None for work with no conversation behind
    it (cron, the job queue); the frontend then falls back to its configured
    operator destination.

    Note the split this preserves: *where* the prompt appears is a routing
    question, but *who may answer* stays an authorization question the frontend
    enforces separately. Posting into a shared channel is therefore safe; every
    frontend re-checks the clicker against its allowed senders.
    """
    asker = getattr(frontend, "ask_approval", None)
    if asker is None:
        logger.warning(
            "frontend %s has no ask_approval; approvals disabled",
            type(frontend).__name__,
        )
        return DenyAllGate()
    return _FrontendGate(asker, chat_id)


@dataclass
class _FrontendGate:
    """Adapts `Frontend.ask_approval` to the ApprovalGate protocol."""

    asker: Callable[..., Awaitable[bool]]
    chat_id: int | None = None

    async def request(self, req: ApprovalRequest) -> bool:
        return await self.asker(req, self.chat_id)

"""Operator-only Slack recovery. Only the live daemon can dispatch an archived turn."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from .agent import DATA_DIR
from .protocol import nudge_notice
from .turns import DISPATCHED, MAX_REPLAYS, TurnJournal

if TYPE_CHECKING:
    from .slack import SlackFrontend


# Bounds the one Slack read. The dispatch after the journal write is never
# under a timeout: cutting it off would leave a recorded turn nothing runs.
FETCH_TIMEOUT_S = 20.0


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def claim_path(root: Path, channel: str, ts: str) -> Path:
    """One reservation per source message, never recycled."""
    return root / ("claim-" + digest([channel, ts]))


async def evaluate(
    front: SlackFrontend, root: Path, turn_id: str, confirmation: str
) -> str:
    from .orchestrator import _session_tag
    from .slack import _bot_policy_decision, _session_key

    owner = front._orchestrator
    if owner is None:
        return "offline"
    journal = owner._journal
    matches = [e for e in journal.parked() if e.turn_id == turn_id]
    if len(matches) != 1:
        return "unknown or ambiguous turn"
    entry = matches[0]
    src = entry.source_event
    route = entry.route
    if (
        not src
        or src.platform != "slack"
        or not src.channel_id
        or not src.thread_ts
        or not src.ts
        or src.is_forwarded
        or src.is_replayed
        or entry.compact
        or (src.channel_id, src.thread_ts, src.ts)
        != (route.get("channel"), route.get("thread_ts"), route.get("message_ts"))
        or _session_key(src.channel_id, src.thread_ts) != entry.chat_id
    ):
        return "manual review"
    claim = claim_path(root, src.channel_id, src.ts)
    if claim.exists():
        return "claimed"
    try:
        result = await asyncio.wait_for(
            front._app.client.conversations_replies(
                channel=src.channel_id, ts=src.thread_ts, limit=100
            ),
            FETCH_TIMEOUT_S,
        )
    except TimeoutError:
        return "source unavailable: retry"
    if result.get("has_more") or (result.get("response_metadata") or {}).get(
        "next_cursor"
    ):
        return "incomplete thread"
    messages = result["messages"]
    originals = [m for m in messages if m.get("ts") == src.ts]
    if len(originals) != 1 or not any(m.get("ts") == src.thread_ts for m in messages):
        return "missing source"
    m = originals[0]
    if (
        m.get("edited")
        or m.get("files")
        or m.get("attachments")
        or not src.text
        or any(
            m.get(field, "") != getattr(src, field)
            for field in ("text", "user", "bot_id", "app_id", "subtype")
        )
    ):
        return "changed or unsupported source"
    # Check both at preview and at dispatch. An older journal may predate
    # the persisted suppression flag, or the live policy may have changed.
    if route.get("suppress_reply") or {src.user, src.bot_id} & front._silent_sender_ids:
        return "silent sender: manual review"
    if src.bot_id:
        if (
            src.bot_id not in front._allowed_bot_ids
            or src.bot_id in front._blocked_senders
        ):
            return "sender denied"
        policy = front._bot_policy(src.bot_id)
        if (
            policy
            and not _bot_policy_decision(policy, text=src.text, user_id=front._user_id)[
                0
            ]
        ):
            return "bot policy denied"
    elif not src.user or not front._is_allowed(src.user):
        return "sender denied"
    notice = nudge_notice(entry.text)
    # A generic notice alone cannot identify this particular request.
    # Accept the old exact notice or the new one with a source-bound link.
    # Slack returns `&` inside a link as `&amp;`. An Enterprise Grid permalink
    # sits on `<org>.enterprise.slack.com`.
    link = (
        r"<https://[a-z0-9-]+(?:\.enterprise)?\.slack\.com/archives/"
        rf"{re.escape(src.channel_id)}/p{re.escape(src.ts.replace('.', ''))}"
        rf"(?:\?thread_ts={re.escape(src.thread_ts)}&(?:amp;)?cid="
        rf"{re.escape(src.channel_id)})?"
        r"\|Original request>"
    )
    for msg in messages:
        text = msg.get("text") or ""
        if float(msg["ts"]) > float(src.ts) and not (
            msg.get("user") == front._user_id
            and not msg.get("edited")
            and not msg.get("files")
            and not msg.get("attachments")
            and (
                (text == notice and notice != nudge_notice(""))
                or re.fullmatch(re.escape(notice) + " " + link, text)
            )
        ):
            return "later activity: review manually"
    chat = entry.chat_id
    if (
        owner.is_busy(chat)
        or owner.queue_size(chat)
        or any(t.chat_id == chat for t in journal.pending())
        or (
            chat in owner._session_counters
            and _session_tag(owner._session_counters[chat]) != entry.session
        )
    ):
        return "busy or changed session"
    stamp = digest([entry.to_dict(), messages])
    if not confirmation:
        return "ready " + stamp
    if confirmation != stamp:
        return "preview changed"
    # One durable reservation per source. Never recycle an uncertain claim.
    claim.touch(mode=0o600, exist_ok=False)
    resumed = replace(
        entry, phase=DISPATCHED, recorded_at=time.time(), replays=MAX_REPLAYS
    )
    journal.record(resumed)
    if resumed not in journal.pending():
        return "journal failed: reconcile claim"
    await owner._replay_chat(chat, [resumed])
    return "queued"


async def serve(front: SlackFrontend, root: Path) -> None:
    """Requests contain only ids and fingerprints. Reject stale requests on restart."""
    start = time.time()
    while True:
        await asyncio.sleep(1)
        for path in root.glob("*.request"):
            if not re.fullmatch(r"[0-9a-f]{32}", path.stem):
                continue
            try:
                turn, stamp, created = json.loads(path.read_text())
                if not start <= created <= time.time() <= created + 30:
                    reply = "expired"
                else:
                    reply = await evaluate(front, root, turn, stamp)
            except Exception:
                reply = "unverified: check source and claims"
            try:
                path.unlink()
                tmp = path.with_suffix(".tmp")
                with tmp.open("x") as stream:
                    stream.write(reply)
                tmp.replace(path.with_suffix(".result"))
            except OSError:
                continue


def main() -> None:
    parser = argparse.ArgumentParser(prog="cotf")
    sub = parser.add_subparsers(required=True).add_parser("recover")
    actions = sub.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("preview").add_argument("id")
    run = actions.add_parser("run")
    run.add_argument("id")
    run.add_argument("--confirm", required=True)
    args = parser.parse_args()
    state = DATA_DIR / "state"
    root = state / "slack-recovery"
    if args.action == "list":
        for item in TurnJournal(state / "slack.turns.json").parked():
            print(
                json.dumps(
                    {
                        "id": item.turn_id,
                        "channel": item.route.get("channel"),
                        "thread": item.route.get("thread_ts"),
                        "phase": item.phase,
                        "time": item.recorded_at,
                        "claimed": bool(
                            item.source_event
                            and claim_path(
                                root, item.source_event.channel_id, item.source_event.ts
                            ).exists()
                        ),
                    }
                )
            )
        return
    root.mkdir(mode=0o700, exist_ok=True)
    path = root / (uuid4().hex + ".request")
    tmp = path.with_suffix(".tmp")
    with tmp.open("x") as stream:
        stream.write(json.dumps([args.id, getattr(args, "confirm", ""), time.time()]))
    tmp.replace(path)
    result = path.with_suffix(".result")
    for _ in range(160):
        if result.exists():
            reply = result.read_text()
            result.unlink()
            print(reply)
            if not reply.startswith(("ready ", "queued")):
                raise SystemExit(1)
            return
        time.sleep(0.25)
    path.unlink(missing_ok=True)
    raise SystemExit("No receipt. Check the daemon and claims before retrying.")

"""One-use approval receipts for Slack. Only digests and state are persisted."""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
import sqlite3
import sys
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from claude_on_the_fly import button_presses as bridge

LOG = logging.getLogger(__name__)
DB = "slack.decisions.sqlite3"


def digest(*values):
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).digest()


def scope(user, channel, thread, menu, action, target, details):
    return digest(user, channel, thread, menu, action, target, details)


def register(state, bot, channel, thread, menu, blocks, prompt):
    """Record the actual options, including ordinary follow-ups. No grant yet."""
    actions = [b for b in blocks if b.get("type") == "actions"]
    if len(actions) != 1 or not prompt.strip():
        return False
    block = actions[0]
    options = [(e["action_id"], e["text"]["text"]) for e in block["elements"]]
    if not options or len({label for _, label in options}) != len(options):
        return False
    menu_key = digest(channel, thread or menu, menu)
    # Honor explicit pre-bound proposals when present, without requiring
    # special formatting for ordinary natural-language prompts.
    bound = None
    if prompt.lstrip().startswith("Approval:"):
        lines = prompt.strip().splitlines()
        user = re.fullmatch(r"Approval: <@([UW][A-Z0-9]+)>", lines[0])
        if (
            not user
            or len(lines) != 4
            or len(options) != 1
            or lines[1] != options[0][1]
        ):
            return False
        bound = scope(user[1], channel, thread or menu, menu, *lines[1:])
    try:
        with closing(sqlite3.connect(state / DB)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS menus (
                menu BLOB PRIMARY KEY, proposed BLOB, prompt BLOB NOT NULL, bot BLOB NOT NULL,
                block BLOB NOT NULL, status TEXT NOT NULL, scope BLOB,
                press BLOB UNIQUE, turn BLOB UNIQUE, started REAL, finished REAL, evidence BLOB)""")
            db.execute("""CREATE TABLE IF NOT EXISTS options (
                menu BLOB, label BLOB, action_id TEXT, PRIMARY KEY(menu,label))""")
            db.execute("""CREATE TABLE IF NOT EXISTS outcomes (
                menu BLOB, status TEXT, recorded REAL, evidence BLOB, UNIQUE(menu,status,evidence))""")
            db.execute(
                "INSERT INTO menus(menu,proposed,prompt,bot,block,status) VALUES (?,?,?,?,?,'pending')",
                (
                    menu_key,
                    bound,
                    digest(prompt),
                    digest(bot),
                    digest(block["block_id"]),
                ),
            )
            db.executemany(
                "INSERT INTO options VALUES (?,?,?)",
                [(menu_key, digest(label), action) for action, label in options],
            )
    except sqlite3.Error:
        LOG.error("Slack menu registration failed. No new grant issued.")
        return False
    return True


def matches(
    rows, user, channel, thread, menu, label, started, now, bot, block, action_id
):
    hits = [
        r for r in rows if r.get("channel") == channel and r.get("message_ts") == menu
    ]
    if len(hits) != 1:
        return False
    r = hits[0]
    return bool(
        r["v"] == 1
        and r["user_id"] == user
        and r["thread_ts"] == thread
        and digest(r["message_user"]) == bot
        and r["message_bot_id"]
        and r["label"] == label
        and label
        and digest(r["block_id"]) == block
        and r["press_id"]
        and r["action_id"] == action_id
        and float(thread) <= float(menu) < float(r["action_ts"]) <= now.timestamp()
        and started.timestamp() <= float(r["action_ts"])
        and started <= datetime.fromisoformat(r["recorded_at"]) <= now
    )


def active_turn(turns, press, workspace, now):
    # Slack journals the menu as the requesting message only for a tap.
    candidates = [
        t
        for t in turns
        if t["phase"] == "dispatched"
        and t["route"].get("channel") == press["channel"]
        and (t["route"].get("thread_ts") or t["route"].get("message_ts"))
        == press["thread_ts"]
    ]
    if len(candidates) != 1:
        return None
    t = candidates[0]
    route = t["route"]
    expected = (
        f"[from-id: {press['user_id']}] [display: {json.dumps(press['display'])}] "
        + press["label"]
    )
    if (
        route.get("message_ts") != press["message_ts"]
        or route["workspace"]["name"] != workspace
        or t["text"] != expected
        or t["source_event"] is not None
        or type(t["replays"]) is not int
        or t["replays"] != 0
        or t["compact"] is not False
        or not re.fullmatch(r"[0-9]{19}-[0-9a-f]{8}", t["turn_id"])
    ):
        return None
    # The bridge allocates the ID at enqueue. Dispatch may be delayed in a queue.
    accepted = int(t["turn_id"].split("-")[0]) / 1e9
    recorded = datetime.fromisoformat(press["recorded_at"]).timestamp()
    if (
        0 <= recorded - float(press["action_ts"]) <= 60
        and 0 <= accepted - recorded <= 5
        and accepted <= t["recorded_at"] <= now.timestamp()
    ):
        return t["turn_id"]
    return None


def start(db, state, workspace, args, menu, key, bot, block, action_id):
    marker = state / bridge.MARKER_NAME
    stamp = marker.read_bytes()
    m = json.loads(stamp)
    if not (
        m["v"] == 1
        and m["ledger"] == bridge.LEDGER_NAME
        and type(m["pid"]) is int
        and m["pid"] > 0
        and bridge.process_started_at(m["pid"]) == m["process_started_at"]
    ):
        return False
    with (state / bridge.LEDGER_NAME).open() as ledger:
        rows = [
            r
            for r in map(json.loads, ledger)
            if r.get("channel") == args.channel and r.get("message_ts") == args.menu
        ]
    if not matches(
        rows,
        args.user,
        args.channel,
        args.thread,
        args.menu,
        args.label,
        datetime.fromisoformat(m["written_at"]),
        datetime.now(UTC),
        bot,
        block,
        action_id,
    ):
        return False
    press = rows[0]

    def current():
        turns = json.loads((state / "slack.turns.json").read_bytes())
        return active_turn(turns, press, workspace, datetime.now(UTC))

    turn = current()
    if not turn or marker.read_bytes() != stamp or current() != turn:
        return False
    now = time.time()
    if not 0 <= now - float(press["action_ts"]) < 1800:
        return False
    return (
        db.execute(
            """UPDATE menus SET status='executing', scope=?, press=?, turn=?, started=?
        WHERE menu=? AND status='pending'""",
            (key, digest(press["press_id"]), digest(turn), now, menu),
        ).rowcount
        == 1
    )


def decide(state, workspace, args, spec):
    if not isinstance(spec, dict) or set(spec) != {"action", "target", "details"}:
        return None
    if spec["action"] != args.label or not all(
        isinstance(x, str) and x for x in spec.values()
    ):
        return None
    menu = digest(args.channel, args.thread, args.menu)
    with (
        closing(sqlite3.connect((state / DB).as_uri() + "?mode=rw", uri=True)) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE")
        row = db.execute(
            """SELECT status, bot, block, action_id, prompt, scope, proposed
            FROM menus JOIN options USING(menu) WHERE menu=? AND label=?""",
            (menu, digest(args.label)),
        ).fetchone()
        if not row:
            return None
        status, bot, block, action_id, prompt, bound, proposed = row
        if proposed is not None and proposed != scope(
            args.user, args.channel, args.thread, args.menu, **spec
        ):
            return None
        # Selection is immutable. Avery checks the proposal and actor's authority
        # before claiming it. Pin that outcome for all subsequent reconciliation.
        key = digest(
            workspace,
            prompt.hex(),
            scope(args.user, args.channel, args.thread, args.menu, **spec).hex(),
        )
        if bound is not None and bound != key:
            return None
        if args.mode == "status":
            return status
        if args.mode == "start":
            if status == "pending" and start(
                db, state, workspace, args, menu, key, bot, block, action_id
            ):
                return "execution started"
            return None
        # Reporting a correction never issues another execution grant.
        allowed = {
            "withdrawn": ("pending", "executing", "interrupted", "completed"),
            "interrupted": ("executing",),
            "completed": ("executing", "interrupted"),
            "corrected": ("completed",),
        }
        if status not in allowed[args.mode] or not (args.evidence or "").strip():
            return None
        now = time.time()
        evidence = digest(args.evidence)
        if (
            db.execute(
                "INSERT OR IGNORE INTO outcomes VALUES (?,?,?,?)",
                (menu, args.mode, now, evidence),
            ).rowcount
            != 1
        ):
            return None
        db.execute(
            "UPDATE menus SET scope=?,status=?,finished=?,evidence=? WHERE menu=?",
            (
                key,
                "completed" if args.mode == "corrected" else args.mode,
                now,
                evidence,
                menu,
            ),
        )
        return args.mode


def main():
    from claude_on_the_fly.agent import DATA_DIR

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "mode",
        choices=[
            "start",
            "status",
            "withdrawn",
            "interrupted",
            "completed",
            "corrected",
        ],
    )
    for name in ("user", "channel", "thread", "menu", "label"):
        parser.add_argument(name)
    parser.add_argument("--evidence")
    try:
        workspace = str(Path.cwd().relative_to(DATA_DIR / "workspaces" / "slack"))
        result = decide(
            DATA_DIR / "state", workspace, parser.parse_args(), json.load(sys.stdin)
        )
    except (
        sqlite3.Error,
        OSError,
        KeyError,
        TypeError,
        ValueError,
        AttributeError,
        OverflowError,
    ):
        result = None
    print(result or "unverified")
    return 0 if result else 1


if __name__ == "__main__":
    raise SystemExit(main())

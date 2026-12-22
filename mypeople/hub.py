"""Private two-party message relay. No session store or agent access."""

import argparse
import asyncio
import base64
import hashlib
import json
import logging
import os
import random
import re
import secrets
import sqlite3
import time
from contextlib import asynccontextmanager, closing
from pathlib import Path
from uuid import uuid4

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

# The Hub is also deployed as one standalone Python file.
KEEP_SECONDS = 7 * 86400
MAX_ROUNDS = 3
WINDOW = 15 * 60
MESSAGE_BYTES = 64 * 1024
# JSON escaping can take six bytes per input byte.
SEND_FRAME = 6 * MESSAGE_BYTES + 16384
IMAGE_BYTES = 2 * 1024 * 1024
IMAGE_FRAME = 4 * ((IMAGE_BYTES + 2) // 3) + SEND_FRAME


def advance(last, prior, recipient, kind, age, owner_initiated=False):
    if last["id"] != prior or last["recipient"] != recipient:
        return None
    turn = last["round_no"]
    if kind == "followup":
        if last["kind"] not in ("clarify", "answer") or (
            not owner_initiated and (turn >= MAX_ROUNDS or age >= WINDOW)
        ):
            return None
        return turn + 1
    if last["kind"] not in ("ask", "followup") or (
        kind == "clarify" and turn >= MAX_ROUNDS
    ):
        return None
    return turn


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(handle TEXT PRIMARY KEY,name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS revoked(digest TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS invitations(
 handle TEXT PRIMARY KEY,name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS invitation_owners(
 handle TEXT PRIMARY KEY REFERENCES invitations(handle) ON DELETE CASCADE,
 owner TEXT NOT NULL REFERENCES users(handle));
CREATE TABLE IF NOT EXISTS devices(
 handle TEXT REFERENCES users(handle), device_id TEXT, skill_revision TEXT NOT NULL,
 registered_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, skill_version TEXT, PRIMARY KEY(handle,device_id));
CREATE TABLE IF NOT EXISTS channels(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS members(
 channel TEXT REFERENCES channels(name),handle TEXT REFERENCES users(handle),PRIMARY KEY(channel,handle));
CREATE INDEX IF NOT EXISTS by_user ON members(handle,channel);
CREATE TABLE IF NOT EXISTS admins(handle TEXT PRIMARY KEY REFERENCES users(handle));
CREATE TABLE IF NOT EXISTS update_policy(
 id INTEGER PRIMARY KEY CHECK(id=1), mode TEXT NOT NULL,seq INTEGER NOT NULL,changed INTEGER NOT NULL);
INSERT OR IGNORE INTO update_policy VALUES(1,'auto',0,0);
CREATE TABLE IF NOT EXISTS update_targets(
 handle TEXT PRIMARY KEY REFERENCES users(handle),seq INTEGER NOT NULL, version TEXT NOT NULL,
 channel TEXT NOT NULL, actor TEXT NOT NULL,created INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channel_owners(
 channel TEXT PRIMARY KEY,owner TEXT NOT NULL,FOREIGN KEY(channel,owner) REFERENCES members(channel,handle));
CREATE TABLE IF NOT EXISTS shared_codes(
 channel TEXT PRIMARY KEY REFERENCES channel_owners(channel),digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channel_invites(
 handle TEXT NOT NULL, channel TEXT REFERENCES channels(name), owner TEXT NOT NULL REFERENCES users(handle),
 name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL,PRIMARY KEY(channel,handle));
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT NOT NULL,
 sender TEXT NOT NULL REFERENCES users(handle),recipient TEXT NOT NULL REFERENCES users(handle),
 body TEXT NOT NULL,created INTEGER NOT NULL, request_id TEXT NOT NULL, parent TEXT,
 UNIQUE(sender,request_id));
CREATE TABLE IF NOT EXISTS retired_requests(digest BLOB PRIMARY KEY) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS images(
 mid INTEGER PRIMARY KEY REFERENCES messages(id) ON DELETE CASCADE,
 digest TEXT NOT NULL, data BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS dialogue(
 mid INTEGER PRIMARY KEY REFERENCES messages(id),
 kind TEXT NOT NULL,round_no INTEGER NOT NULL,prior INTEGER UNIQUE REFERENCES messages(id));
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY,mid INTEGER NOT NULL REFERENCES messages(id),
 state TEXT NOT NULL,detail TEXT NOT NULL,created INTEGER NOT NULL, UNIQUE(mid,state,detail));
CREATE INDEX IF NOT EXISTS inbox ON messages(recipient,id);
CREATE INDEX IF NOT EXISTS conversation ON messages(thread,id);
"""


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("pragma foreign_keys=on")
    return db


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(connect(path)) as db:
        db.execute("pragma journal_mode=WAL")
        db.executescript(SCHEMA)
        if "skill_version" not in {
            r[1] for r in db.execute("pragma table_info(devices)")
        }:
            db.execute("alter table devices add column skill_version text")
        if "channel" not in {r[1] for r in db.execute("pragma table_info(messages)")}:
            db.execute(
                "alter table messages add column channel text references channels(name)"
            )

        with db:
            db.execute("begin immediate")
            if db.execute(
                "select 1 from sqlite_master where type='table' and name='contacts'"
            ).fetchone():
                for left, right in db.execute("select a,b from contacts"):
                    channel = add_pair(db, left, right)
                    db.execute(
                        """update messages set channel=? where channel is null and
                      ((sender=? and recipient=?) or (sender=? and recipient=?))""",
                        (channel, left, right, right, left),
                    )
                # An older Hub recreates contacts on rollback. Preserve its new pairs too.
                if db.execute(
                    "select 1 from sqlite_master where type='table' and name='legacy_contacts'"
                ).fetchone():
                    db.execute(
                        "insert or ignore into legacy_contacts(a,b) select a,b from contacts"
                    )
                    db.execute("drop table contacts")
                else:
                    db.execute("alter table contacts rename to legacy_contacts")


def request_digest(sender, key):
    return hashlib.sha256(f"{sender}\0{key}".encode()).digest()


def prune(path):
    """Drop whole threads and return the earliest possible next expiry."""
    now = int(time.time())
    cutoff = now - KEEP_SECONDS
    with closing(connect(path)) as db:
        check = db.execute(
            """
            with activity as (
                select m.thread, max(max(m.created,coalesce(e.created,0))) as latest
                from messages m left join events e on e.mid=m.id group by m.thread
            )
            select
                exists(select 1 from activity where latest<=?) as has_expired,
                (select min(latest) from activity where latest>?) as oldest
            """,
            (cutoff, cutoff),
        ).fetchone()
        if not check["has_expired"]:
            return (
                check["oldest"] if check["oldest"] is not None else now
            ) + KEEP_SECONDS
        with db:
            db.execute("begin immediate")
            # The last progress report keeps ongoing work alive. An abandoned
            # investigation cannot still be running after seven silent days.
            db.execute("""
                create temp table activity as
                select m.thread, max(max(m.created,coalesce(e.created,0))) as latest
                from messages m left join events e on e.mid=m.id group by m.thread
            """)
            db.execute("create temp table expired(mid integer primary key)")
            db.execute(
                """
                insert into expired select id from messages
                where thread in (select thread from activity where latest<=?)
            """,
                (cutoff,),
            )
            if db.execute("select 1 from expired limit 1").fetchone():
                db.create_function("request_digest", 2, request_digest)
                db.execute("""
                    insert or ignore into retired_requests
                    select request_digest(sender,request_id) from messages where id in expired
                """)
                db.execute("delete from events where mid in expired")
                db.execute("delete from dialogue where mid in expired")
                # images.mid cascades with the parent message.
                db.execute("delete from messages where id in expired")
            oldest = db.execute(
                "select min(latest) from activity where latest>?", (cutoff,)
            ).fetchone()[0]
            return (oldest if oldest is not None else now) + KEEP_SECONDS


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue(path, handle, name, *, invite=False):
    if (
        not re.fullmatch("[a-z][a-z0-9_-]{0,39}", handle)
        or not 1 <= len(name.strip()) <= 60
    ):
        raise ValueError("Invalid handle or name")
    token = secrets.token_urlsafe(32)
    with closing(connect(path)) as db, db:
        db.execute("begin immediate")
        if db.execute("select 1 from users where handle=?", (handle,)).fetchone():
            raise ValueError("Handle already exists")
        if invite:
            db.execute("delete from invitation_owners where handle=?", (handle,))
            db.execute(
                "insert into invitations values(?,?,?,?) on conflict(handle) do update set name=excluded.name, digest=excluded.digest,expires=excluded.expires",
                (handle, name.strip(), digest(token), int(time.time()) + 86400),
            )
        else:
            db.execute(
                "insert into users values(?,?,?)", (handle, name.strip(), digest(token))
            )
            db.execute("delete from invitations where handle=?", (handle,))
    return token


def change_token(path, handle, profile=None):
    with closing(connect(path)) as db, db:
        db.execute("begin immediate")
        account = db.execute(
            "select digest from users where handle=?", (handle,)
        ).fetchone()
        if not account:
            raise ValueError("Unknown account")
        db.execute("insert or ignore into revoked values(?)", account)
        replacement = "disabled-" + uuid4().hex
        if profile is not None:
            token = secrets.token_urlsafe(32)
            with os.fdopen(
                os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
            ) as f:
                json.dump({"handle": handle, "token": token}, f)
                f.flush()
                os.fsync(f.fileno())
            replacement = digest(token)
        db.execute("update users set digest=? where handle=?", (replacement, handle))
        db.execute("delete from devices where handle=?", (handle,))


def direct_channel(left, right):
    # Ordinary names are at most 48 characters, so the namespace cannot collide.
    return "dm:" + digest("\0".join(sorted((left, right))))


def is_direct(channel):
    return bool(channel and channel.startswith("dm:") and len(channel) == 67)


def add_pair(db, left, right):
    if left == right:
        raise ValueError("Choose two distinct users")
    channel = direct_channel(left, right)
    db.execute("insert or ignore into channels values(?)", (channel,))
    db.executemany(
        "insert or ignore into members values(?,?)", [(channel, left), (channel, right)]
    )
    db.execute("delete from shared_codes where channel=?", (channel,))
    return channel


def pair(path, left, right):
    with closing(connect(path)) as db, db:
        return add_pair(db, left, right)


def valid_channel(name):
    return 1 <= len(name) <= 48 and name.isprintable() and name == name.strip()


def create_channel(path, name, handles):
    if not valid_channel(name) or not handles:
        raise ValueError("Invalid channel")
    with closing(connect(path)) as db, db:
        db.execute("insert into channels values(?)", (name,))
        db.executemany("insert into members values(?,?)", [(name, h) for h in handles])
        db.execute("insert into channel_owners values(?,?)", (name, handles[0]))


def channels(db, me):
    return [
        r[0]
        for r in db.execute(
            "select channel from members where handle=? order by channel", (me,)
        )
    ]


def update_plan(db, me):
    row = db.execute(
        """select p.mode,coalesce(t.seq,p.changed) seq,t.version
        from update_policy p left join update_targets t on t.handle=?
        where p.id=1""",
        (me,),
    ).fetchone()
    return dict(row)


def manage_updates(db, me, data):
    op = data["action"]
    db.execute("begin immediate")
    if not db.execute("select 1 from admins where handle=?", (me,)).fetchone():
        return error(403)
    if op == "set_update_policy":
        mode = data.get("mode")
        if set(data) != {"action", "mode"} or mode not in ("auto", "managed"):
            return error(400)
        changed = db.execute(
            "update update_policy set mode=?,seq=seq+1,changed=seq+1 where mode<>?",
            (mode, mode),
        ).rowcount
        if changed:
            db.execute("delete from update_targets")
        return JSONResponse({"mode": mode, "changed": bool(changed)})
    fields = {"action", "channel", "all_members"}
    if op == "notify_update":
        fields.add("version")
    channel = data.get("channel")
    everyone = data.get("all_members")
    if (
        set(data) != fields
        or not isinstance(channel, str)
        or type(everyone) is not bool
        or bool(channel) == everyone
    ):
        return error(400)
    if (
        channel
        and not db.execute("select 1 from channels where name=?", (channel,)).fetchone()
    ):
        return error(404)
    if is_direct(channel) and channel not in channels(db, me):
        return error(404)
    if op == "update_status":
        members = {}
        for row in db.execute(
            """select u.handle,d.skill_version,t.version from users u
            left join devices d using(handle) left join update_targets t using(handle)
            where ?='' or u.handle in (select handle from members where channel=?)
            order by u.handle,d.skill_version""",
            (channel, channel),
        ):
            member = members.setdefault(
                row[0], {"handle": row[0], "target": row[2], "versions": []}
            )
            member["versions"].append(row[1])
        return JSONResponse(
            {"mode": update_plan(db, me)["mode"], "members": list(members.values())}
        )
    version = data["version"]
    if not isinstance(version, str) or not re.fullmatch(
        r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", version
    ):
        return error(400)
    seq = db.execute("update update_policy set seq=seq+1 returning seq").fetchone()[0]
    count = db.execute(
        """insert or replace into update_targets(handle,seq,version,channel,actor,created)
        select handle,?,?,?,?,? from users where ?='' or handle in
        (select handle from members where channel=?)""",
        (seq, version, channel, me, int(time.time()), channel, channel),
    ).rowcount
    return JSONResponse(
        {"seq": seq, "version": version, "recipients": count, "channel": channel}
    )


def directory(db, me, scope, modern=False, direct=False):
    mine = channels(db, me)
    if scope and scope not in mine:
        return error(404)
    people = {}
    for row in db.execute(
        """select u.handle,u.name,m.channel from members m
        join members mine using(channel) join users u on u.handle=m.handle
        where mine.handle=? and m.handle<>? and (?='' or m.channel=?)
        order by m.channel""",
        (me, me, scope, scope),
    ):
        person = people.setdefault(
            row[0], {"handle": row[0], "name": row[1], "channels": []}
        )
        if direct or not is_direct(row[2]):
            person["channels"].append(row[2])
    if not direct:
        mine = [c for c in mine if not is_direct(c)]
    # Read from devices so an update is visible in every shared channel immediately.
    visible = [me, *(h for h, person in people.items() if person["channels"])]
    versions = {h: [] for h in visible}
    for handle, version in db.execute(
        """select distinct handle, skill_version from devices
        where handle in (select value from json_each(?)) order by handle, skill_version""",
        (json.dumps(visible),),
    ):
        versions[handle].append(version)
    plan = update_plan(db, me)
    if not modern and plan["mode"] == "auto":
        # Pre-migration launchers only understand their own signed manifest format.
        if "0.3.2" in versions[me]:
            plan["version"] = "0.3.6"
        elif {"0.3.3", "0.3.4", "0.3.5"}.intersection(versions[me]):
            plan["version"] = "0.3.7"
        elif any(
            v and tuple(map(int, v.split("."))) >= (0, 3, 6) for v in versions[me]
        ):
            # The new supervisor owns updates. Park only the frozen parent.
            plan.update(mode="managed", version=None)
    for h in visible[1:]:
        people[h]["skill_versions"] = versions[h]
    return JSONResponse(
        {
            "me": me,
            "skill_versions": versions[me],
            "update": plan,
            "channels": mine,
            "contacts": [people[k] for k in sorted(people)],
        }
    )


def shared_channel(db, code):
    return db.execute(
        "select channel from shared_codes where digest=? and expires>?",
        (digest(code.upper()), int(time.time())),
    ).fetchone()


def accept(db, me, data):
    code = data["code"]
    db.execute("begin immediate")
    if "device_id" in data or "skill_version" in data:
        if not valid_version(data):
            return error(400)
        # A stale host must not replace a newer device registration.
        if not db.execute(
            "select 1 from devices where handle=? and device_id=? and skill_version=?",
            (me, data["device_id"], data["skill_version"]),
        ).fetchone():
            return error(409)
    shared = shared_channel(db, code)
    if shared:
        if is_direct(shared[0]):
            owner = db.execute(
                "select owner from channel_owners where channel=?", (shared[0],)
            ).fetchone()[0]
            if me == owner or direct_channel(owner, me) != shared[0]:
                return error(404)
            db.execute("delete from shared_codes where channel=?", (shared[0],))
        db.execute("insert or ignore into members values(?,?)", (shared[0], me))
        return JSONResponse({"channel": shared[0]})
    row = db.execute(
        """select channel from channel_invites
        where handle=? and digest=? and expires>?""",
        (me, digest(code), int(time.time())),
    ).fetchone()
    if not row:
        return error(404)
    db.execute("insert or ignore into members values(?,?)", (row[0], me))
    db.execute("delete from channel_invites where digest=?", (digest(code),))
    return JSONResponse({"channel": row[0]})


def error(status):
    return JSONResponse(
        {
            "error": {
                400: "invalid request",
                401: "unauthorized",
                403: "administrator required",
                404: "unavailable",
                409: "conflict",
                412: "recipient image protocol unavailable",
                413: "too large",
                415: "recipient vision unavailable",
            }[status]
        },
        status_code=status,
    )


def manage(db, me, data):
    channel = data.get("channel")
    op = data["action"]
    if op == "create_direct":
        peer = data.get("private_with")
        if (
            set(data) != {"action", "private_with"}
            or not isinstance(peer, str)
            or peer == me
        ):
            return error(400)
        if not db.execute("select 1 from users where handle=?", (peer,)).fetchone():
            return error(404)
        channel = direct_channel(me, peer)
    elif (
        not isinstance(channel, str)
        or not (
            valid_channel(channel) or (op != "create_channel" and is_direct(channel))
        )
        or set(data) != {"action", "channel"}
    ):
        return error(400)
    db.execute("begin immediate")
    if op in ("create_channel", "create_direct"):
        if not db.execute("select 1 from admins where handle=?", (me,)).fetchone():
            return error(404)
        if not db.execute(
            "insert or ignore into channels values(?)", (channel,)
        ).rowcount:
            return error(409)
        db.execute("insert into members values(?,?)", (channel, me))
        db.execute("insert into channel_owners values(?,?)", (channel, me))
    elif not db.execute(
        "select 1 from channel_owners where channel=? and owner=?", (channel, me)
    ).fetchone():
        return error(404)
    if op == "revoke_code":
        db.execute("delete from shared_codes where channel=?", (channel,))
        return JSONResponse({"channel": channel, "active": False})
    if (
        is_direct(channel)
        and db.execute(
            "select count(*) from members where channel=?", (channel,)
        ).fetchone()[0]
        >= 2
    ):
        return error(409)
    now = int(time.time())
    if op == "issue_code":
        current = db.execute(
            "select digest,expires from shared_codes where channel=? and expires>?",
            (channel, now),
        ).fetchone()
        if current:
            return JSONResponse(
                {
                    "channel": channel,
                    "digest": current["digest"],
                    "expires": current["expires"],
                },
                headers={"Cache-Control": "no-store"},
            )
    code = "MPC-" + "-".join(secrets.token_hex(2).upper() for _ in range(6))
    expires = now + 7 * 86400
    db.execute(
        "insert or replace into shared_codes values(?,?,?)",
        (channel, digest(code), expires),
    )
    return JSONResponse(
        {"channel": channel, "code": code, "expires": expires},
        headers={"Cache-Control": "no-store"},
    )


def enroll(db, user, token, data, now):
    invite = data.get("invite", "")
    if not invite or not re.fullmatch("[A-Za-z0-9_-]{43}", token) or token == invite:
        return error(401)
    shared = shared_channel(db, invite)
    if shared:
        if is_direct(shared[0]):
            return error(401)
        name = data.get("name", "").strip()
        if (
            not re.fullmatch("[a-z][a-z0-9_-]{0,39}", user)
            or not 1 <= len(name) <= 60
            or not name.isprintable()
        ):
            return error(400)
        reserved = db.execute(
            """select 1 from users where handle=?1 union all
            select 1 from invitations where handle=?1 and expires>?2 union all
            select 1 from channel_invites where handle=?1 and expires>?2""",
            (user, now),
        ).fetchone()
        if reserved:
            return error(409)
        db.execute("insert into users values(?,?,?)", (user, name, digest(token)))
        db.execute("insert into members values(?,?)", (shared[0], user))
        return None
    # Previously issued personal codes can still be redeemed until they expire.
    pending = db.execute(
        """select name,owner,null as channel from invitations left join invitation_owners using(handle)
        where handle=?1 and digest=?2 and expires>?3 union all
        select name,owner,channel from channel_invites where handle=?1 and digest=?2 and expires>?3""",
        (user, digest(invite), now),
    ).fetchone()
    if (
        not pending
        or db.execute("select 1 from users where handle=?", (user,)).fetchone()
    ):
        return error(401)
    db.execute("insert into users values(?,?,?)", (user, pending[0], digest(token)))
    if pending["channel"]:
        db.execute("delete from channel_invites where digest=?", (digest(invite),))
        db.execute("insert into members values(?,?)", (pending["channel"], user))
    elif pending["owner"]:
        add_pair(db, user, pending["owner"])
    db.execute("delete from invitations where handle=?", (user,))
    return None


def valid_version(data):
    return (
        isinstance(data.get("device_id"), str)
        and re.fullmatch("[0-9a-f]{32}", data["device_id"])
        and isinstance(data.get("skill_version"), str)
        and re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,6}){2}", data["skill_version"])
    )


def register(db, token, data):
    fields = {"action", "handle", "device_id", "skill_revision"}
    if (
        not fields <= data.keys()
        or data.keys() - fields - {"invite", "name", "skill_version", "update_seq"}
        or ("skill_version" in data and not valid_version(data))
        or not all(isinstance(v, str) for v in data.values())
    ):
        return error(400)
    user, device, revision = data["handle"], data["device_id"], data["skill_revision"]
    if not re.fullmatch("[0-9a-f]{32}", device) or not re.fullmatch(
        "[0-9a-f]{64}", revision
    ):
        return error(400)
    now = int(time.time())
    db.execute("begin immediate")
    if db.execute("select 1 from revoked where digest=?", (digest(token),)).fetchone():
        return error(401)
    account = db.execute(
        "select handle from users where digest=?", (digest(token),)
    ).fetchone()
    if "update_seq" in data:
        if not account or account[0] != user:
            return error(401)
        plan = update_plan(db, user)
        if data["update_seq"] != str(plan["seq"]) or (
            plan["mode"] == "managed" and plan["version"] != data.get("skill_version")
        ):
            return error(409)
    if account:
        if account[0] != user:
            return error(401)
    else:
        failure = enroll(db, user, token, data, now)
        if failure:
            return failure
    db.execute(
        """insert into devices(handle,device_id,skill_revision,registered_at,updated_at,skill_version)
        values(?,?,?,?,?,?) on conflict(handle,device_id) do update set
        skill_revision=excluded.skill_revision,updated_at=excluded.updated_at,
        skill_version=excluded.skill_version""",
        (user, device, revision, now, now, data.get("skill_version")),
    )
    return JSONResponse(
        {
            k: data[k]
            for k in (
                "handle",
                "device_id",
                "skill_revision",
                "skill_version",
                "update_seq",
            )
            if k in data
        }
    )


STAGES = {
    "sent": ("",),
    "delivered": ("",),
    "accepted": ("",),
    "processing": ("image", "search", "read", "verify", "review", "generate"),
    "declined": ("disabled", "not_allowed", "scope", "policy_changed"),
    "failed": (
        "image_download",
        "invalid_image",
        "timeout",
        "queue_timeout",
        "model_timeout",
        "cli_exit",
        "cli_empty",
        "investigation",
        "configuration",
        "authentication",
        "desktop_unavailable",
        "rate_limit",
        "isolation",
        "cli_failed",
        "no_search",
        "invalid_output",
        "history_tool",
        "database",
        "permission",
    ),
    "clarified": ("",),
    "answered": ("",),
}


def record(db, mid, state, detail=""):
    last = db.execute(
        "select state,detail from events where mid=? order by seq desc limit 1", (mid,)
    ).fetchone()
    if last:
        if (
            last[0] in ("declined", "failed", "clarified", "answered")
            and state != "answered"
        ):
            return
        if list(STAGES).index(state) < list(STAGES).index(last[0]):
            return
        if last[0] == state == "processing":
            if last[1] in ("generate", detail):
                return
            # A second lookup after reviewing a result must become the latest phase.
            db.execute(
                "delete from events where mid=? and state='processing' and detail=?",
                (mid, detail),
            )
    db.execute(
        "insert or ignore into events(mid,state,detail,created) values(?,?,?,?)",
        (mid, state, detail, int(time.time())),
    )


def report(path, me, mid, state, detail, token):
    if (
        type(mid) is not int
        or not 0 < mid < 2**63
        or state not in ("delivered", "accepted", "processing", "declined", "failed")
        or detail not in STAGES[state]
    ):
        return error(400)
    with closing(connect(path)) as db, db:
        db.execute("begin immediate")
        if not db.execute(
            "select 1 from users where handle=? and digest=?", (me, digest(token))
        ).fetchone():
            return error(401)
        row = db.execute(
            "select thread from messages where id=? and recipient=? and exists(select 1 from events where mid=messages.id and state='sent')",
            (mid, me),
        ).fetchone()
        if not row:
            return error(404)
        record(db, mid, "delivered")
        record(db, mid, state, detail)
        return JSONResponse({"thread": row[0]})


def snapshot(path, me, thread, mid):
    with closing(connect(path)) as db, db:
        db.execute("begin")
        if not db.execute(
            "select 1 from messages where id=? and thread=? and sender=? and exists(select 1 from events where mid=messages.id and state='sent')",
            (mid, thread, me),
        ).fetchone():
            return error(404)
        events = [
            dict(r)
            for r in db.execute(
                "select seq,state,detail,created from events where mid=? order by seq",
                (mid,),
            )
        ]
        message = db.execute(
            "select id,thread,sender,recipient,body,created,channel,(select digest from images where mid=messages.id) as image,kind,round_no from messages left join dialogue on mid=id where thread=? and recipient=? and id>? order by id limit 1",
            (thread, me, mid),
        ).fetchone()
        return JSONResponse(
            {
                "thread": thread,
                "after": mid,
                "events": events,
                "server_time": int(time.time()),
                "message": dict(message) if message else None,
            }
        )


def authenticate(path, token):
    with closing(connect(path)) as db:
        row = db.execute(
            "select handle from users where digest=?", (digest(token),)
        ).fetchone()
        return row[0] if row else None


def channel_members(path, channel):
    with closing(connect(path)) as db:
        return {
            r[0]
            for r in db.execute(
                "select handle from members where channel=?", (channel,)
            )
        }


def dispatch(path, token, data, image_peers=None):
    with closing(connect(path)) as db, db:
        if data.get("action") == "register":
            return register(db, token, data)
        me = db.execute(
            "select handle from users where digest=?", (digest(token),)
        ).fetchone()
        if not me:
            return error(401)
        me = me[0]
        op = data.get("action")
        if op in ("notify_update", "set_update_policy", "update_status"):
            return manage_updates(db, me, data)
        if op in (
            "create_channel",
            "create_direct",
            "issue_code",
            "rotate_code",
            "revoke_code",
        ):
            return manage(db, me, data)
        scope = data.get("channel", "")
        if not isinstance(scope, str):
            return error(400)
        if op == "join" and isinstance(data.get("code"), str):
            return accept(db, me, data)
        if op == "contacts":
            return directory(
                db,
                me,
                scope,
                data.get("updater") == 2,
                data.get("direct_channels") is True,
            )
        thread = data.get("thread", "")
        if not isinstance(thread, str) or len(thread) > 64:
            return error(400)
        if op == "image":
            mid = data.get("mid")
            if type(mid) is not int or not 0 < mid < 2**63:
                return error(400)
            row = db.execute(
                """select data from images join messages on messages.id=images.mid
                where mid=? and (sender=? or recipient=?)""",
                (mid, me, me),
            ).fetchone()
            if not row:
                return error(404)
            return JSONResponse({"data": base64.b64encode(row[0]).decode()})
        if op == "status":
            mid = data.get("after")
            if type(mid) is not int or not 0 < mid < 2**63:
                return error(400)
            return snapshot(path, me, thread, mid)
        if op in ("inbox", "conversation"):
            after = data.get("after", 0)
            if type(after) is not int or not 0 <= after < 2**63:
                return error(400)
            clause = "recipient=?"
            args = (me,)
            if op == "conversation":
                clause = "thread=? and (sender=? or recipient=?)"
                args = (thread, me, me)
                if not db.execute(
                    "select 1 from messages where " + clause + " limit 1", args
                ).fetchone():
                    return error(404)
            if op == "inbox" and data.get("channels") is not True:
                clause += " and (channel is null or (length(channel)=67 and channel glob 'dm:*'))"
            rows = db.execute(
                "select id,thread,sender,recipient,body,created,channel,(select digest from images where mid=messages.id) as image,kind,round_no,exists(select 1 from events where mid=messages.id and state='sent') and coalesce(kind,'')!='inform' as tracked from messages left join dialogue on mid=id where "
                + clause
                + " and id>? order by id limit 51",
                (*args, after),
            )
            items = []
            page_bytes = 0
            for row in rows:
                item = dict(row)
                if data.get("direct_channels") is not True and is_direct(
                    item["channel"]
                ):
                    item["channel"] = None
                page_bytes += len(json.dumps(item, ensure_ascii=False).encode())
                if len(items) == 50 or page_bytes > 900 * 1024:
                    more = True
                    break
                items.append(item)
            else:
                more = False
            return JSONResponse(
                {
                    **(
                        {"update_seq": update_plan(db, me)["seq"]}
                        if data.get("updates") is True and op == "inbox"
                        else {}
                    ),
                    "messages": items,
                    "server_time": int(time.time()),
                    "more": more,
                    "after": items[-1]["id"] if items else after,
                }
            )
        if op != "send":
            return error(400)
        return send_message(db, me, data, thread, scope, image_peers)


def send_message(db, me, data, thread, scope, image_peers):
    if set(data) - {
        "action",
        "recipient",
        "thread",
        "body",
        "request_id",
        "channel",
        "kind",
        "prior",
        "owner_initiated",
        "image",
    }:
        return error(400)
    picture = None
    image_hash = None
    if "image" in data:
        encoded = data["image"]
        if not isinstance(encoded, str) or len(encoded) > IMAGE_FRAME:
            return error(400)
        try:
            picture = base64.b64decode(encoded, validate=True)
        except ValueError:
            return error(400)
        if len(picture) > IMAGE_BYTES or not picture.startswith(
            (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff")
        ):
            return error(400)
        image_hash = hashlib.sha256(picture).hexdigest()
    kind = data.get("kind")
    prior = data.get("prior")
    owner_initiated = data.get("owner_initiated", False)
    if type(owner_initiated) is not bool or (owner_initiated and kind != "followup"):
        return error(400)
    if kind not in (None, "ask", "inform", "clarify", "answer", "followup"):
        return error(400)
    if kind in (None, "ask", "inform"):
        if prior is not None or (kind in ("ask", "inform") and thread):
            return error(400)
    elif not thread or type(prior) is not int or not 0 < prior < 2**63:
        return error(400)
    body, key, to = (
        data.get("body"),
        data.get("request_id"),
        data.get("recipient", ""),
    )
    if (
        not isinstance(body, str)
        or not body.strip()
        or len(body.encode()) > MESSAGE_BYTES
        or not isinstance(key, str)
        or not re.fullmatch("[a-zA-Z0-9_-]{8,80}", key)
        or not isinstance(to, str)
        or bool(thread) == bool(to)
    ):
        return error(400)
    db.execute("begin immediate")
    if thread:
        row = db.execute(
            "select sender,recipient,channel from messages where thread=? limit 1",
            (thread,),
        ).fetchone()
        if not row or me not in tuple(row)[:2] or (scope and scope != row[2]):
            return error(404)
        to = row[1] if row[0] == me else row[0]
        scope = row[2]
    if to == me:
        return error(404)
    if not scope:
        scope = direct_channel(me, to)
    if scope not in channels(db, me) or scope not in channels(db, to):
        return error(404)
    prev = db.execute(
        "select * from messages where sender=? and request_id=?", (me, key)
    ).fetchone()
    if prev:
        saved = db.execute(
            "select digest from images where mid=?", (prev["id"],)
        ).fetchone()
        if (saved[0] if saved else None) != image_hash:
            return error(409)
        turn = db.execute(
            "select kind,prior from dialogue where mid=?", (prev["id"],)
        ).fetchone()
        if (tuple(turn) if turn else (None, None)) != (kind, prior):
            return error(409)
        if prev["channel"] != scope or (
            prev["recipient"],
            prev["body"],
            prev["parent"],
        ) != (to, body, thread):
            return error(409)
        return JSONResponse(
            {"id": prev["id"], "thread": prev["thread"], "recipient": to}
        )
    if db.execute(
        "select 1 from retired_requests where digest=?", (request_digest(me, key),)
    ).fetchone():
        return error(409)
    # Check after replay so a lost ACK remains recoverable after disconnect.
    if picture:
        level = (image_peers or {}).get(to, 0)
        if not level:
            return error(412)
        if kind in ("ask", "followup") and level < 2:
            return error(415)
    turn_no = 1
    if thread:
        last = db.execute(
            """select id,recipient,kind,round_no,created from messages left join dialogue on mid=id
            where thread=? order by id desc limit 1""",
            (thread,),
        ).fetchone()
        # Legacy responders may answer an open question, but notes cannot interrupt it.
        if (
            kind is None
            and last["kind"] is not None
            and (last["recipient"] != me or last["kind"] not in ("ask", "followup"))
        ):
            return error(409)
    if prior is not None:
        age = int(time.time()) - last["created"]
        turn_no = advance(last, prior, me, kind, age, owner_initiated)
        if turn_no is None:
            return error(409)
        if (
            kind == "followup"
            and not owner_initiated
            and db.execute(
                """select 1 from messages left join images on images.mid=messages.id
                where thread=? and sender=? and trim(body)=trim(?) and images.digest is ?""",
                (thread, me, body, image_hash),
            ).fetchone()
        ):
            return error(409)
    target = thread or uuid4().hex
    mid = db.execute(
        "insert into messages(thread,sender,recipient,body,created,request_id,parent,channel) values(?,?,?,?,?,?,?,?)",
        (target, me, to, body, int(time.time()), key, thread, scope),
    ).lastrowid
    if picture:
        db.execute("insert into images values(?,?,?)", (mid, image_hash, picture))
    if kind:
        db.execute("insert into dialogue values(?,?,?,?)", (mid, kind, turn_no, prior))
    if not thread or kind == "followup":
        record(db, mid, "sent")
    else:
        question = db.execute(
            """select id,sender from messages where thread=? and exists(
            select 1 from events where mid=messages.id and state='sent') order by id desc limit 1""",
            (thread,),
        ).fetchone()
        if question and question["sender"] != me:
            record(db, question["id"], "clarified" if kind == "clarify" else "answered")
    return JSONResponse({"id": mid, "thread": target, "recipient": to}, 201)


def app(path):
    initialize(path)

    @asynccontextmanager
    async def lifespan(_app):
        # A separate SQLite file provides a cross-platform, process-lifetime lock.
        guard = path.resolve().with_name(path.resolve().name + ".lock")
        with closing(sqlite3.connect(guard, timeout=0)) as lock:
            try:
                lock.execute("begin exclusive")
            except sqlite3.OperationalError as exc:
                raise RuntimeError(
                    "MyPeople Hub requires one process per database"
                ) from exc
            # Recheck on the earliest expiry, or daily for a quiet Hub.
            due = await run_in_threadpool(prune, path)
            stop = asyncio.Event()

            async def cleanup():
                nonlocal due
                while not stop.is_set():
                    try:
                        await asyncio.wait_for(
                            stop.wait(), max(1, min(86400, due - time.time()))
                        )
                    except TimeoutError:
                        try:
                            due = await run_in_threadpool(prune, path)
                        except sqlite3.Error:
                            logging.getLogger(__name__).exception(
                                "MyPeople Hub retention failed"
                            )
                            due = time.time() + 60

            async with asyncio.TaskGroup() as group:
                group.create_task(cleanup())
                try:
                    yield
                finally:
                    stop.set()

    listeners = {}
    watchers = {}

    def notify(thread):
        for event in watchers.get(thread, ()):
            event.set()

    async def watch(ws, token, data):
        thread = data.get("thread")
        if not isinstance(thread, str) or len(thread) > 64:
            raise ValueError
        event = asyncio.Event()
        watchers.setdefault(thread, set()).add(event)
        try:
            while True:
                event.clear()
                result = await run_in_threadpool(
                    dispatch,
                    path,
                    token,
                    {"action": "status", "thread": thread, "after": data.get("after")},
                )
                if result.status_code != 200:
                    return await ws.close(code=1008)
                payload = json.loads(result.body)
                if not data.get("phases"):
                    for item in payload["events"]:
                        if (
                            item["state"] == "processing"
                            and item["detail"] != "generate"
                        ):
                            item["detail"] = "search"
                await ws.send_json(payload)
                if payload["message"] or (
                    payload["events"]
                    and payload["events"][-1]["state"]
                    in ("failed", "declined", "answered")
                ):
                    return await ws.close()
                async with asyncio.TaskGroup() as group:
                    incoming = group.create_task(ws.receive())
                    changed = group.create_task(event.wait())
                    done, pending = await asyncio.wait(
                        (incoming, changed), return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in pending:
                        task.cancel()
                if incoming in done:
                    return
        finally:
            watchers[thread].discard(event)
            if not watchers[thread]:
                del watchers[thread]

    async def stream(ws):
        auth = ws.headers.get("authorization", "")
        if ws.headers.get("origin") or not auth.startswith("Bearer "):
            return await ws.close(code=1008)
        token = auth[7:]
        me = await run_in_threadpool(authenticate, path, token)
        if not me:
            return await ws.close(code=1008)
        await ws.accept()

        async def receive():
            raw = await asyncio.wait_for(ws.receive_text(), timeout=45)
            size = len(raw.encode())
            if size > IMAGE_FRAME:
                raise ValueError
            data = json.loads(raw)
            if size > 16384 and not (
                isinstance(data, dict)
                and data.get("action") == "send"
                and isinstance(data.get("image", ""), str)
                and size - len(data.get("image", "")) <= SEND_FRAME
            ):
                raise ValueError
            if not isinstance(data, dict):
                raise TypeError
            json.dumps(data, ensure_ascii=False).encode()
            return data

        try:
            data = await receive()
            if data == {"action": "probe"}:
                await ws.send_json({"type": "ready", "me": me})
                return await ws.close()
            if data.get("action") == "watch":
                return await watch(ws, token, data)
            if data.get("action") == "report":
                response = await run_in_threadpool(
                    report,
                    path,
                    me,
                    data.get("mid"),
                    data.get("state"),
                    data.get("detail", ""),
                    token,
                )
                if response.status_code == 200:
                    notify(json.loads(response.body)["thread"])
                await ws.send_json(
                    {"type": "receipt", "status": response.status_code, "result": {}}
                )
                return await ws.close()
            if data.get("action") == "send":
                peers = None
                if "image" in data:
                    peers = {
                        user: min(active.values()) for user, active in listeners.items()
                    }
                response = await run_in_threadpool(dispatch, path, token, data, peers)
                payload = json.loads(response.body)
                if response.status_code == 201:
                    notify(payload["thread"])
                    for event in listeners.get(payload["recipient"], ()):
                        event.set()
                await ws.send_json(
                    {
                        "type": "receipt",
                        "status": response.status_code,
                        "result": payload,
                    }
                )
                return await ws.close()
            after = data.get("after", 0)
            if (
                data.get("action") != "listen"
                or type(after) is not int
                or not 0 <= after < 2**63
            ):
                raise ValueError
            event = asyncio.Event()
            level = 0
            if data.get("images") is True:
                level = 2 if data.get("vision") is True else 1
            listeners.setdefault(me, {})[event] = level
            last_update = 0
            try:
                await ws.send_json({"type": "ready", "me": me})
                while True:
                    # Subscribe before looking up the gap. A commit during lookup sets the event.
                    event.clear()
                    result = await run_in_threadpool(
                        dispatch,
                        path,
                        token,
                        {
                            "action": "inbox",
                            "after": after,
                            "channels": data.get("channels") is True,
                            "direct_channels": data.get("direct_channels") is True,
                            "updates": data.get("updates") is True,
                        },
                    )
                    if result.status_code != 200:
                        return await ws.close(code=1008)
                    page = json.loads(result.body)
                    if page.get("update_seq", 0) > last_update:
                        last_update = page["update_seq"]
                        await ws.send_json({"type": "update", "seq": last_update})
                    for msg in page["messages"]:
                        await ws.send_json({"type": "message", "message": msg})
                        if await receive() != {"ack": msg["id"]}:
                            raise ValueError
                        if msg["tracked"] or msg.get("kind") == "inform":
                            await run_in_threadpool(
                                report, path, me, msg["id"], "delivered", "", token
                            )
                            notify(msg["thread"])
                        after = msg["id"]
                    if not page["more"]:
                        while True:
                            async with asyncio.TaskGroup() as group:
                                incoming = group.create_task(ws.receive())
                                notified = group.create_task(event.wait())
                                done, pending = await asyncio.wait(
                                    (incoming, notified),
                                    timeout=20,
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                for task in pending:
                                    task.cancel()
                            if incoming in done:
                                if incoming.result()["type"] == "websocket.disconnect":
                                    return
                                raise ValueError
                            if notified in done:
                                break
                            await ws.send_json({"type": "ping"})
                            if await receive() != {"type": "pong"}:
                                raise ValueError
                            if await run_in_threadpool(authenticate, path, token) != me:
                                return await ws.close(code=1008)
            finally:
                del listeners[me][event]
                if not listeners[me]:
                    del listeners[me]
        except WebSocketDisconnect:
            return
        except TimeoutError, TypeError, ValueError, KeyError, RecursionError:
            await ws.close(code=1008)

    async def rpc(request):
        auth = request.headers.get("authorization", "")
        if not auth.startswith("Bearer ") or not auth[7:]:
            return error(401)
        raw = bytearray()
        async for part in request.stream():
            if len(raw) + len(part) > 16384:
                return error(413)
            raw.extend(part)
        try:
            data = json.loads(raw)
            if not isinstance(data, dict):
                return error(400)
            json.dumps(data, ensure_ascii=False).encode()
        except ValueError, RecursionError:
            return error(400)
        if data.get("action") == "send":
            return error(400)
        result = await run_in_threadpool(dispatch, path, auth[7:], data)
        if (
            data.get("action") in ("notify_update", "set_update_policy")
            and result.status_code == 200
        ):
            if data.get("action") == "notify_update" and data.get("channel"):
                scoped = await run_in_threadpool(
                    channel_members, path, data["channel"]
                )
                targets = [
                    event for h in scoped for event in listeners.get(h, ())
                ]
            else:
                targets = [
                    event for events in listeners.values() for event in events
                ]
            if len(targets) <= 10:
                for event in targets:
                    event.set()
            else:
                loop = asyncio.get_running_loop()
                spread = min(5.0, len(targets) * 0.05)
                for event in targets:
                    loop.call_later(random.uniform(0, spread), event.set)
        if data.get("action") == "contacts" and result.status_code == 200:
            account = json.loads(result.body)
            account["dialogue"] = 1
            account["images"] = 1
            account["inform"] = 1
            for contact in account["contacts"]:
                active = listeners.get(contact["handle"], {})
                contact["online"] = bool(active)
                level = min(active.values(), default=0)
                contact["images"] = level >= 1
                contact["vision"] = level >= 2
            return JSONResponse(account)
        return result

    async def health(request):
        return JSONResponse({"service": "MyPeople", "ok": True})

    return Starlette(
        lifespan=lifespan,
        routes=[
            WebSocketRoute("/ws", stream),
            Route("/health", health),
            Route("/v1", rpc, methods=["POST"]),
        ],
    )


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--db", type=Path, default=Path.home() / ".mypeople/hub/messages.sqlite"
    )
    commands = parser.add_subparsers(dest="cmd", required=True)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--cert")
    serve.add_argument("--key")
    for action in ("add", "invite"):
        add = commands.add_parser(action)
        add.add_argument("handle")
        add.add_argument("name")
        add.add_argument("profile", type=Path)
    rotate = commands.add_parser("rotate")
    rotate.add_argument("handle")
    rotate.add_argument("profile", type=Path)
    commands.add_parser("revoke").add_argument("handle")
    admin = commands.add_parser("admin")
    admin.add_argument("handle")
    admin.add_argument(
        "--claim", help="Set this member as owner of an unowned legacy channel"
    )
    channel = commands.add_parser("channel")
    channel.add_argument("name")
    channel.add_argument("members", nargs="+")
    c = commands.add_parser("pair")
    c.add_argument("left")
    c.add_argument("right")
    a = parser.parse_args()
    if a.cmd == "serve":
        import uvicorn

        if int(os.environ.get("WEB_CONCURRENCY", "1")) > 1:
            parser.error("Only one Hub worker is supported")
        if bool(a.cert) != bool(a.key):
            parser.error("TLS requires --cert and --key together")
        uvicorn.run(
            app(a.db),
            host="0.0.0.0" if a.cert else "127.0.0.1",
            ssl_certfile=a.cert,
            ssl_keyfile=a.key,
            ws="websockets-sansio",
            ws_max_size=IMAGE_FRAME,
            ws_max_queue=2,
            timeout_graceful_shutdown=4,
            ws_per_message_deflate=False,
            port=a.port,
            access_log=False,
            log_config=None,
            proxy_headers=False,
        )
        return
    initialize(a.db)
    if a.cmd in ("rotate", "revoke"):
        if a.cmd == "rotate" and not a.profile.name.endswith(".mypeople.json"):
            parser.error("Use a new private <handle>.mypeople.json path")
        change_token(a.db, a.handle, getattr(a, "profile", None))
    elif a.cmd == "admin":
        with closing(connect(a.db)) as db, db:
            db.execute("insert or ignore into admins values(?)", (a.handle,))
            if a.claim:
                db.execute(
                    "insert into channel_owners values(?,?)", (a.claim, a.handle)
                )
    elif a.cmd == "channel":
        create_channel(a.db, a.name, a.members)
    elif a.cmd == "pair":
        if a.left == a.right:
            parser.error("Choose two distinct users")
        pair(a.db, a.left, a.right)
    else:
        if not a.profile.name.endswith(".mypeople.json"):
            parser.error("Use a private <handle>.mypeople.json path")
        with a.profile.open("x") as f:
            token = issue(a.db, a.handle, a.name, invite=a.cmd == "invite")
            field = "invite" if a.cmd == "invite" else "token"
            json.dump({"handle": a.handle, field: token}, f)


if __name__ == "__main__":
    main()

"""Private two-party message relay. No session store or agent access."""

import argparse
import asyncio
import hashlib
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocketDisconnect

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(handle TEXT PRIMARY KEY,name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL);
CREATE TABLE IF NOT EXISTS invitations(
 handle TEXT PRIMARY KEY,name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS invitation_owners(
 handle TEXT PRIMARY KEY REFERENCES invitations(handle) ON DELETE CASCADE,
 owner TEXT NOT NULL REFERENCES users(handle));
CREATE TABLE IF NOT EXISTS devices(
 handle TEXT REFERENCES users(handle), device_id TEXT, skill_revision TEXT NOT NULL,
 registered_at INTEGER NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(handle,device_id));
CREATE TABLE IF NOT EXISTS channels(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS members(
 channel TEXT REFERENCES channels(name),handle TEXT REFERENCES users(handle),PRIMARY KEY(channel,handle));
CREATE INDEX IF NOT EXISTS by_user ON members(handle,channel);
CREATE TABLE IF NOT EXISTS admins(handle TEXT PRIMARY KEY REFERENCES users(handle));
CREATE TABLE IF NOT EXISTS channel_owners(
 channel TEXT PRIMARY KEY,owner TEXT NOT NULL,FOREIGN KEY(channel,owner) REFERENCES members(channel,handle));
CREATE TABLE IF NOT EXISTS shared_codes(
 channel TEXT PRIMARY KEY REFERENCES channel_owners(channel),digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS channel_invites(
 handle TEXT NOT NULL, channel TEXT REFERENCES channels(name), owner TEXT NOT NULL REFERENCES users(handle),
 name TEXT NOT NULL,digest TEXT UNIQUE NOT NULL,expires INTEGER NOT NULL,PRIMARY KEY(channel,handle));
CREATE TABLE IF NOT EXISTS contacts(a TEXT REFERENCES users(handle), b TEXT REFERENCES users(handle),
 PRIMARY KEY(a,b),CHECK(a<b));
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY AUTOINCREMENT, thread TEXT NOT NULL,
 sender TEXT NOT NULL REFERENCES users(handle),recipient TEXT NOT NULL REFERENCES users(handle),
 body TEXT NOT NULL,created INTEGER NOT NULL, request_id TEXT NOT NULL, parent TEXT,
 UNIQUE(sender,request_id));
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY,mid INTEGER NOT NULL REFERENCES messages(id),
 state TEXT NOT NULL,detail TEXT NOT NULL,created INTEGER NOT NULL, UNIQUE(mid,state,detail));
CREATE INDEX IF NOT EXISTS inbox ON messages(recipient,id);
CREATE INDEX IF NOT EXISTS conversation ON messages(thread,id);
"""


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("pragma foreign_keys=on")
    return db


def initialize(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(connect(path)) as db:
        db.executescript(SCHEMA)
        if "channel" not in {r[1] for r in db.execute("pragma table_info(messages)")}:
            db.execute(
                "alter table messages add column channel text references channels(name)"
            )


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


def pair(path, left, right):
    with closing(connect(path)) as db, db:
        db.execute("insert or ignore into contacts values(?,?)", sorted((left, right)))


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


def directory(db, me, scope):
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
        people.setdefault(row[0], {"handle": row[0], "name": row[1], "channels": []})[
            "channels"
        ].append(row[2])
    if not scope:
        for h, name in db.execute(
            """select handle,name from users join contacts
            on (a=? and b=handle) or (b=? and a=handle)""",
            (me, me),
        ):
            people.setdefault(h, {"handle": h, "name": name, "channels": []})
    return JSONResponse(
        {"me": me, "channels": mine, "contacts": [people[k] for k in sorted(people)]}
    )


def shared_channel(db, code):
    return db.execute(
        "select channel from shared_codes where digest=? and expires>?",
        (digest(code.upper()), int(time.time())),
    ).fetchone()


def accept(db, me, code):
    db.execute("begin immediate")
    shared = shared_channel(db, code)
    if shared:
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
                404: "unavailable",
                409: "conflict",
                413: "too large",
            }[status]
        },
        status_code=status,
    )


def manage(db, me, data):
    channel = data.get("channel")
    op = data["action"]
    if (
        not isinstance(channel, str)
        or not valid_channel(channel)
        or set(data) != {"action", "channel"}
    ):
        return error(400)
    db.execute("begin immediate")
    if op == "create_channel":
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
        db.execute("insert into contacts values(?,?)", sorted((user, pending["owner"])))
    db.execute("delete from invitations where handle=?", (user,))
    return None


def register(db, token, data):
    fields = {"action", "handle", "device_id", "skill_revision"}
    if (
        not fields <= data.keys()
        or data.keys() - fields - {"invite", "name"}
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
    account = db.execute(
        "select handle from users where digest=?", (digest(token),)
    ).fetchone()
    if account:
        if account[0] != user:
            return error(401)
    else:
        failure = enroll(db, user, token, data, now)
        if failure:
            return failure
    db.execute(
        """insert into devices values(?,?,?,?,?) on conflict(handle,device_id) do update set
      skill_revision=excluded.skill_revision,updated_at=excluded.updated_at""",
        (user, device, revision, now, now),
    )
    return JSONResponse(
        {"handle": user, "device_id": device, "skill_revision": revision}
    )


STAGES = {
    "sent": ("",),
    "delivered": ("",),
    "accepted": ("",),
    "processing": ("search", "generate"),
    "declined": ("disabled", "not_allowed", "scope", "policy_changed"),
    "failed": ("timeout", "investigation", "configuration"),
    "answered": ("",),
}


def record(db, mid, state, detail=""):
    last = db.execute(
        "select state,detail from events where mid=? order by seq desc limit 1", (mid,)
    ).fetchone()
    if last:
        if last[0] in ("declined", "failed", "answered") and state != "answered":
            return
        if list(STAGES).index(state) < list(STAGES).index(last[0]):
            return
        if last[0] == state == "processing" and last[1] == "generate":
            return
    db.execute(
        "insert or ignore into events(mid,state,detail,created) values(?,?,?,?)",
        (mid, state, detail, int(time.time())),
    )


def report(path, me, mid, state, detail):
    if (
        type(mid) is not int
        or not 0 < mid < 2**63
        or state not in ("delivered", "accepted", "processing", "declined", "failed")
        or detail not in STAGES[state]
    ):
        return error(400)
    with closing(connect(path)) as db, db:
        db.execute("begin immediate")
        row = db.execute(
            "select thread from messages where id=? and recipient=? and parent=''",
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
            "select 1 from messages where id=? and thread=? and sender=? and parent=''",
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
            "select id,thread,sender,recipient,body,created,channel from messages where thread=? and recipient=? and id>? order by id limit 1",
            (thread, me, mid),
        ).fetchone()
        return JSONResponse(
            {
                "thread": thread,
                "after": mid,
                "events": events,
                "message": dict(message) if message else None,
            }
        )


def dispatch(path, token, data):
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
        if op in ("create_channel", "issue_code", "rotate_code", "revoke_code"):
            return manage(db, me, data)
        scope = data.get("channel", "")
        if not isinstance(scope, str):
            return error(400)
        if op == "join" and isinstance(data.get("code"), str):
            return accept(db, me, data["code"])
        if op == "contacts":
            return directory(db, me, scope)
        thread = data.get("thread", "")
        if not isinstance(thread, str) or len(thread) > 64:
            return error(400)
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
                clause += " and channel is null"
            rows = db.execute(
                "select id,thread,sender,recipient,body,created,channel,exists(select 1 from events where mid=messages.id and state='sent') as tracked from messages where "
                + clause
                + " and id>? order by id limit 51",
                (*args, after),
            )
            items = [dict(r) for r in rows]
            return JSONResponse(
                {
                    "messages": items[:50],
                    "more": len(items) > 50,
                    "after": items[min(49, len(items) - 1)]["id"] if items else after,
                }
            )
        if op != "send" or set(data) - {
            "action",
            "recipient",
            "thread",
            "body",
            "request_id",
            "channel",
        }:
            return error(400)
        body, key, to = (
            data.get("body"),
            data.get("request_id"),
            data.get("recipient", ""),
        )
        if (
            not isinstance(body, str)
            or not 1 <= len(body.strip()) <= 1500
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
        if scope:
            if scope not in channels(db, me) or scope not in channels(db, to):
                return error(404)
        elif not db.execute(
            "select 1 from contacts where a=? and b=?", sorted((me, to))
        ).fetchone():
            return error(404)
        prev = db.execute(
            "select * from messages where sender=? and request_id=?", (me, key)
        ).fetchone()
        if prev:
            if prev["channel"] != (scope or None) or (
                prev["recipient"],
                prev["body"],
                prev["parent"],
            ) != (to, body, thread):
                return error(409)
            return JSONResponse(
                {"id": prev["id"], "thread": prev["thread"], "recipient": to}
            )
        target = thread or uuid4().hex
        mid = db.execute(
            "insert into messages(thread,sender,recipient,body,created,request_id,parent,channel) values(?,?,?,?,?,?,?,?)",
            (target, me, to, body, int(time.time()), key, thread, scope or None),
        ).lastrowid
        if not thread:
            record(db, mid, "sent")
        else:
            root = db.execute(
                "select id,sender from messages where thread=? order by id limit 1",
                (thread,),
            ).fetchone()
            if root["sender"] != me:
                record(db, root["id"], "answered")
        return JSONResponse({"id": mid, "thread": target, "recipient": to}, 201)


def app(path):
    initialize(path)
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
        account = await run_in_threadpool(dispatch, path, token, {"action": "contacts"})
        if account.status_code != 200:
            return await ws.close(code=1008)
        me = json.loads(account.body)["me"]
        await ws.accept()

        async def receive():
            raw = await asyncio.wait_for(ws.receive_text(), timeout=45)
            if len(raw.encode()) > 16384:
                raise ValueError
            data = json.loads(raw)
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
                )
                if response.status_code == 200:
                    notify(json.loads(response.body)["thread"])
                await ws.send_json(
                    {"type": "receipt", "status": response.status_code, "result": {}}
                )
                return await ws.close()
            if data.get("action") == "send":
                response = await run_in_threadpool(dispatch, path, token, data)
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
            listeners.setdefault(me, set()).add(event)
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
                        },
                    )
                    if result.status_code != 200:
                        return await ws.close(code=1008)
                    page = json.loads(result.body)
                    for msg in page["messages"]:
                        await ws.send_json({"type": "message", "message": msg})
                        if await receive() != {"ack": msg["id"]}:
                            raise ValueError
                        if msg["tracked"]:
                            await run_in_threadpool(
                                report, path, me, msg["id"], "delivered", ""
                            )
                            notify(msg["thread"])
                        after = msg["id"]
                    if not page["more"]:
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
                        if not done:
                            await ws.send_json({"type": "ping"})
                            if await receive() != {"type": "pong"}:
                                raise ValueError
            finally:
                listeners[me].discard(event)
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
        if data.get("action") == "contacts" and result.status_code == 200:
            account = json.loads(result.body)
            for contact in account["contacts"]:
                contact["online"] = contact["handle"] in listeners
            return JSONResponse(account)
        return result

    async def health(request):
        return JSONResponse({"service": "MyPeople", "ok": True})

    return Starlette(
        routes=[
            WebSocketRoute("/ws", stream),
            Route("/health", health),
            Route("/v1", rpc, methods=["POST"]),
        ]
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

        if bool(a.cert) != bool(a.key):
            parser.error("TLS requires --cert and --key together")
        uvicorn.run(
            app(a.db),
            host="0.0.0.0" if a.cert else "127.0.0.1",
            ssl_certfile=a.cert,
            ssl_keyfile=a.key,
            ws="websockets-sansio",
            ws_max_size=16384,
            timeout_graceful_shutdown=4,
            ws_per_message_deflate=False,
            port=a.port,
            access_log=False,
            log_config=None,
            proxy_headers=False,
        )
        return
    initialize(a.db)
    if a.cmd == "admin":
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

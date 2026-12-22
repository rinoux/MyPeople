"""Local duty ledger. The desktop process never receives Hub credentials."""

import json
import queue
import subprocess
import sys
import threading
import time
from contextlib import closing

from . import NO_WINDOW
from .dialogue import FAILURES, LOCAL_PHASES, PHASES, is_direct
from .onboard import write
from .retention import prune

MODES = ("全部通知", "仅异常", "静默")
LABELS = {
    "received": "等待接单",
    "accepted": "已接单",
    "informed": "收到告知",
    "sent": "已发送",
    "delivered": "对方已收到",
    "offline": "对方离线，上线后送达",
    "expired": "已过期",
    "clarified": "对方请求补充",
    **LOCAL_PHASES,
    "retry": "连接中断，等待重试",
    "answered": "已答复",
    "clarify": "已请求补充",
    "skipped": "已结束",
    "disabled": "自动答复未开启",
    "scope": "超出授权范围",
    "not_allowed": "未授权",
    "policy_changed": "授权已变更",
    **PHASES,
    **FAILURES,
}
FINISHED = {"answered", "clarify", "skipped", "failed", "declined", "informed"}
SENT_TERMINAL = frozenset({"answered", "clarified", "failed", "declined", "skipped"})


def ensure_tables(db):
    existing = {
        r[0]
        for r in db.execute(
            "select name from sqlite_master where type='table' and name in ('sent','inform_ack')"
        )
    }
    if len(existing) < 2:
        initialize(db)


def emit(client, *event):
    if isinstance(tray := getattr(client, "tray", None), queue.SimpleQueue):
        tray.put(event)


def record(db, msg, state, detail="", reply="", count=0):
    mid = msg["id"]
    last = db.execute(
        "select state,label from duty where mid=? order by seq desc limit 1", (mid,)
    ).fetchone()
    label = LABELS.get(detail or state, detail or state)
    if detail == "verify" and count:
        label = f"正在核对 · {count} 个候选会话"
    if last and (last[0] in FINISHED or last == (state, label) or state == "received"):
        return False
    with db:
        inserted = db.execute(
            "insert into duty(mid,thread,at,state,label,reply) select id,?,?,?,?,? from inbox where id=?",
            (msg["thread"], int(time.time()), state, label, reply, mid),
        )
    return bool(inserted.rowcount)


def retry_failed(db, mid, seq):
    with db:
        row = db.execute(
            """update jobs set done=0,retry=0,answer=null
            where id=? and done=1 and exists (
              select 1 from duty d where d.mid=jobs.id and d.state='failed'
              and d.seq=? and d.seq=(select max(seq) from duty where mid=d.mid)
              and not exists(select 1 from duty where thread=d.thread and mid>d.mid))
            returning id""",
            (mid, seq),
        ).fetchone()
        if not row:
            return False
        db.execute(
            """insert into duty(mid,thread,at,state,label,reply)
            select mid,thread,?,'manual_retry','手动重试，等待接单','' from duty where seq=?""",
            (int(time.time()), seq),
        )
    return True


def history(db):
    started = not db.in_transaction
    if started:
        db.execute("begin")
    try:
        msgs = {
            mid: json.loads(payload)
            for mid, payload in db.execute(
                "select i.id,i.payload from inbox i where exists(select 1 from duty d where d.mid=i.id)"
            )
        }
        duty_rows = db.execute(
            "select mid,at,state,label,reply,seq from duty order by seq"
        ).fetchall()
        acked = {r[0] for r in db.execute("select mid from inform_ack")}
    finally:
        if started and db.in_transaction:
            db.commit()
    threads = {}
    for mid, at, state, label, reply, seq in duty_rows:
        msg = msgs.get(mid)
        if msg is None:
            continue
        turns = threads.setdefault(msg["thread"], {})
        turn = turns.setdefault(
            mid,
            {
                "id": mid,
                "sender": msg["sender"],
                "channel": "私聊"
                if is_direct(msg.get("channel"))
                else msg.get("channel") or "私聊",
                "kind": "inform" if msg.get("kind") == "inform" else "ask",
                "question": msg["body"],
                "image": bool(msg.get("image")),
                "number": msg.get("round_no") or 1,
                "events": [],
            },
        )
        turn["events"].append([at, label])
        if state == "manual_retry":
            turn["started"] = at
        turn["failure_seq"] = seq if state == "failed" else None
        turn.update(
            state=state,
            reply=reply,
            done=state in FINISHED,
            unread=state == "informed" and mid not in acked,
        )
    return [[turns[mid] for mid in sorted(turns)] for turns in threads.values()]


def mark_read(db, mid):
    with db:
        cur = db.execute(
            "insert or ignore into inform_ack(mid, read_at) select id, ? from inbox where id=?",
            (int(time.time()), mid),
        )
    return bool(cur.rowcount)


def format_sent_events(events, offline=False):
    rows = []
    for e in events or ():
        state = e.get("state", "")
        detail = e.get("detail", "")
        label = LABELS.get(detail or state) or LABELS.get(state, detail or state)
        rows.append([int(e.get("created") or time.time()), label])
    if offline and (not rows or rows[-1][1] != LABELS["offline"]):
        at = rows[-1][0] if rows else int(time.time())
        rows.append([at, LABELS["offline"]])
    return rows


def record_sent(
    path,
    *,
    mid,
    thread,
    recipient,
    channel,
    kind,
    round_no,
    body,
    image=False,
    state="sent",
    detail="",
    done=False,
):
    from .inbox import connect as connect_inbox

    now = int(time.time())
    events = format_sent_events(
        [{"state": state, "detail": "" if detail == "offline" else detail, "created": now}],
        offline=detail == "offline",
    )
    notified = 1 if kind == "inform" else 0
    with closing(connect_inbox(path)) as db:
        ensure_tables(db)
        with db:
            db.execute(
                """insert or ignore into sent(
                    mid, thread, recipient, channel, kind, round_no, body, image,
                    created, updated, state, detail, reply, events, done, notified
                ) values(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    mid,
                    thread,
                    recipient,
                    channel or "",
                    kind,
                    round_no,
                    body,
                    int(bool(image)),
                    now,
                    now,
                    state,
                    detail or "",
                    "",
                    json.dumps(events, ensure_ascii=False),
                    int(bool(done)),
                    notified,
                ),
            )


def update_sent(path, mid, result, *, kind=None):
    from .inbox import connect as connect_inbox

    now = int(time.time())
    with closing(connect_inbox(path)) as db:
        ensure_tables(db)
        db.execute("begin immediate")
        row = db.execute(
            "select kind, state, detail, reply, events, done, notified from sent where mid=?",
            (mid,),
        ).fetchone()
        if not row:
            db.commit()
            return False
        row_kind, old_state, old_detail, old_reply, old_events, old_done, old_notified = row
        if old_done:
            db.commit()
            return False
        effective_kind = kind or row_kind
        raw_events = result.get("events") or []
        message = result.get("message")
        reason = result.get("reason") or ""
        new_notified = old_notified
        if result.get("status") == "skipped" and reason == "expired":
            state, detail, reply, done = "skipped", "expired", old_reply, True
            new_notified = 1
            prev_events = json.loads(old_events or "[]")
            formatted = [*prev_events, [now, LABELS["expired"]]]
        elif effective_kind == "inform":
            detail = reason
            state = old_state
            done = False
            if any(e.get("state") == "delivered" for e in raw_events) or (
                result.get("status") == "delivered"
            ):
                state, detail, done = "delivered", "", True
            elif old_detail == "offline" and state == "sent":
                detail = "offline"
            formatted = (
                format_sent_events(raw_events, offline=detail == "offline")
                if raw_events
                else json.loads(old_events or "[]")
            )
            if done and (not formatted or formatted[-1][1] != LABELS["delivered"]):
                formatted.append([now, LABELS["delivered"]])
            reply = ""
        else:
            reply = message.get("body", "") if isinstance(message, dict) else old_reply
            if isinstance(message, dict):
                state = "clarified" if message.get("kind") == "clarify" else "answered"
                detail = ""
                done = True
            elif raw_events:
                last = raw_events[-1]
                state = last.get("state") or old_state
                detail = last.get("detail") or ""
                if state == "sent" and (old_detail == "offline" or reason == "offline"):
                    detail = "offline"
                done = state in SENT_TERMINAL
            else:
                state = result.get("stage") or result.get("status") or old_state
                if state == "pending":
                    state = old_state
                detail = (
                    "offline"
                    if state == "sent" and (old_detail == "offline" or reason == "offline")
                    else reason
                )
                done = state in SENT_TERMINAL
            prev_events = json.loads(old_events or "[]")
            candidate = (
                format_sent_events(raw_events, offline=detail == "offline")
                if raw_events
                else prev_events
            )
            if not done and len(candidate) < len(prev_events):
                db.commit()
                return False
            formatted = candidate or [[now, LABELS.get(detail or state, detail or state)]]
        encoded_events = json.dumps(formatted, ensure_ascii=False)
        if (
            state == old_state
            and detail == old_detail
            and reply == old_reply
            and int(done) == old_done
            and new_notified == old_notified
            and encoded_events == old_events
        ):
            db.commit()
            return False
        db.execute(
            "update sent set updated=?, state=?, detail=?, reply=?, events=?, done=?, notified=? where mid=?",
            (
                now,
                state,
                detail,
                reply,
                encoded_events,
                int(done),
                new_notified,
                mid,
            ),
        )
        db.commit()
        return True


def sent_history(db):
    rows = db.execute(
        """select mid, thread, recipient, channel, kind, round_no, body, image,
                  created, updated, state, detail, reply, events, done
           from sent order by mid"""
    ).fetchall()
    threads = {}
    for (
        mid,
        thread,
        recipient,
        channel,
        kind,
        round_no,
        body,
        image,
        created,
        _updated,
        state,
        detail,
        reply,
        events_json,
        done,
    ) in rows:
        try:
            events = json.loads(events_json or "[]")
        except ValueError:
            events = []
        if not events:
            events = [[created, LABELS.get(detail or state, detail or state)]]
        turns = threads.setdefault(thread, [])
        turns.append(
            {
                "id": mid,
                "recipient": recipient,
                "channel": "私聊" if is_direct(channel) else channel or "私聊",
                "kind": kind,
                "question": body,
                "image": bool(image),
                "number": round_no,
                "events": events,
                "state": state,
                "detail": detail,
                "reply": reply,
                "done": bool(done),
                "started": events[0][0] if events else created,
            }
        )
    return list(threads.values())


def sent_signature(db):
    row = db.execute(
        "select count(*), coalesce(max(updated), 0), coalesce(sum(done), 0) from sent"
    ).fetchone()
    return tuple(row) if row else (0, 0, 0)


def consume_sent_notices(db, mode):
    with db:
        rows = db.execute(
            """select mid, state from sent
               where kind in ('ask', 'followup') and done=1 and notified=0
               order by mid"""
        ).fetchall()
        if not rows:
            return None
        db.execute(
            "update sent set notified=1 where mid in ("
            + ",".join("?" for _ in rows)
            + ")",
            [r[0] for r in rows],
        )
    if mode == "静默":
        return None
    if any(state in ("failed", "declined") for _mid, state in rows):
        return "你发出的提问未能获得答复"
    if mode == "全部通知":
        for _mid, state in reversed(rows):
            if state == "clarified":
                return "对方请求补充提问信息"
            if state == "answered":
                return "你发出的提问已收到答复"
    return None


def notification(mode, msg, state):
    if mode == "静默":
        return
    if state in ("failed", "declined"):
        return "有一条提问未能答复，请查看值守记录"
    if mode == "全部通知":
        if state == "informed":
            return "收到一条新告知"
        if state == "received" and msg.get("kind") != "followup":
            return "收到一条新提问"
        if state == "answered":
            return "已自动答复一条提问"


def initialize(db):
    db.executescript("""
        create table if not exists duty(seq integer primary key, mid integer,
          thread text, at integer, state text, label text, reply text);
        create index if not exists duty_mid on duty(mid,seq);
        create index if not exists duty_thread on duty(thread,seq);
        create table if not exists inform_ack(mid integer primary key, read_at integer not null);
        create table if not exists sent(
          mid integer primary key, thread text not null, recipient text not null,
          channel text not null, kind text not null, round_no integer not null,
          body text not null, image integer not null default 0,
          created integer not null, updated integer not null,
          state text not null, detail text not null default '',
          reply text not null default '', events text not null default '[]',
          done integer not null default 0, notified integer not null default 0);
        create index if not exists sent_thread on sent(thread, mid);
    """)


def serve(client, stop, wake=None):
    from .inbox import connect as connect_inbox

    path = client.inbox_path
    with closing(connect_inbox(path)) as db:
        initialize(db)
        pref = path.with_suffix(".notifications")
        mode = pref.read_text(encoding="utf8") if pref.exists() else MODES[0]
        try:
            engine = json.loads(path.with_suffix(".engine.json").read_bytes())["kind"]
        except OSError, KeyError, ValueError, TypeError:
            engine = ""
        status = {
            "me": client.handle,
            "engine": engine,
            "mode": mode,
            "online": False,
            "openCount": 0,
        }
        events = client.tray

        def directory():
            try:
                data = client.contacts()
                # The private filter is per viewer. Never expose a shared roster of unrelated pairs.
                data["channels"] = [c for c in data["channels"] if not is_direct(c)]
                for person in data["contacts"]:
                    person.pop("skill_versions", None)
                    person["direct"] = not person["channels"] or any(
                        is_direct(c) for c in person["channels"]
                    )
                events.put(
                    (
                        "members",
                        {k: data[k] for k in ("channels", "contacts")},
                    )
                )
            except OSError, ValueError, KeyError:
                events.put(("members", None))

        def commands(proc):
            with proc.stdout:
                for line in proc.stdout:
                    events.put(("ui", line.strip()))

        proc = None
        visible = fetching = polling_sent = False
        refresh = restart = sent_check = sent_poll = 0
        last_sent_sig = sent_signature(db)
        sent_polled = {}
        disconnected = time.monotonic()
        dirty = True

        def poll_sent(rows):
            from .retention import ThreadGone

            nonlocal polling_sent
            try:
                for mid, thread, kind in rows:
                    try:
                        client.request_status(thread, mid)
                    except ThreadGone:
                        update_sent(
                            path,
                            mid,
                            {"status": "skipped", "reason": "expired"},
                            kind=kind,
                        )
                    except OSError, ValueError, KeyError, TypeError:
                        continue
            finally:
                polling_sent = False

        try:
            while not stop.is_set() or not events.empty():
                now = time.monotonic()
                if (proc is None or proc.poll() is not None) and now >= restart:
                    if proc:
                        proc.stdin.close()
                    proc = subprocess.Popen(
                        [sys.executable, "-I", "-B", "-m", "mypeople.desktop"],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        text=True,
                        encoding="utf8",
                        creationflags=NO_WINDOW,
                    )
                    threading.Thread(target=commands, args=(proc,), daemon=True).start()
                    visible = False
                    restart = now + 30
                    dirty = True
                update = {}
                try:
                    event, *args = events.get(timeout=0.5)
                except queue.Empty:
                    event = None
                if event == "ui":
                    command = args[0]
                    if command == "ready":
                        dirty = True
                        refresh = 0
                    elif command in ("show", "hide"):
                        if command == "show" and not visible:
                            status["openCount"] += 1
                            update["openCount"] = status["openCount"]
                        visible = command == "show"
                        refresh = 0
                    elif command.startswith("read:"):
                        _, mid = command.split(":", 1)
                        if mid.isdigit() and mark_read(db, int(mid)):
                            dirty = True
                    elif command.startswith("retry:"):
                        _, mid, seq = command.split(":")
                        if retry_failed(db, mid, seq) and wake:
                            wake.set()
                        dirty = True
                    elif command in MODES:
                        write(pref, command.encode())
                        status["mode"] = command
                        update["mode"] = command
                elif event == "members":
                    fetching = False
                    update["directory"] = args[0]
                elif event == "online":
                    if status["online"] != args[0]:
                        disconnected = None if args[0] else now
                    status["online"] = args[0]
                    update["online"] = args[0]
                elif event == "cleanup":
                    if prune(db):
                        dirty = True
                elif event == "activity" and record(db, *args):
                    dirty = True
                    if note := notification(status["mode"], *args[:2]):
                        update["notice"] = note
                        update["noticeTab"] = "duty"
                if disconnected is not None and now - disconnected >= 60:
                    disconnected = None
                    if status["mode"] != "静默":
                        update["notice"] = "收信服务已断开，正在重连"
                        update["noticeTab"] = "duty"
                if now >= sent_check:
                    sent_check = now + 1.0
                    sig = sent_signature(db)
                    if sig != last_sent_sig:
                        last_sent_sig = sig
                        dirty = True
                    if (
                        "notice" not in update
                        and (notice := consume_sent_notices(db, status["mode"]))
                    ):
                        update["notice"] = notice
                        update["noticeTab"] = "sent"
                if status["online"] and not polling_sent and now >= sent_poll:
                    sent_poll = now + 5.0
                    active_sent = db.execute(
                        "select mid, thread, kind from sent where done=0 order by mid"
                    ).fetchall()
                    active_ids = {r[0] for r in active_sent}
                    sent_polled = {
                        mid: ts for mid, ts in sent_polled.items() if mid in active_ids
                    }
                    stale = sorted(
                        (r for r in active_sent if now - sent_polled.get(r[0], 0) >= 5.0),
                        key=lambda r: sent_polled.get(r[0], 0),
                    )[:10]
                    if stale:
                        for mid, _thread, _kind in stale:
                            sent_polled[mid] = now
                        polling_sent = True
                        threading.Thread(
                            target=poll_sent, args=(stale,), daemon=True
                        ).start()
                if visible and not fetching and now >= refresh:
                    fetching = True
                    refresh = now + 30
                    threading.Thread(target=directory, daemon=True).start()
                if dirty:
                    update.update(
                        status, threads=history(db), sent=sent_history(db)
                    )
                    last_sent_sig = sent_signature(db)
                    dirty = False
                if update and proc.poll() is None:
                    try:
                        proc.stdin.write(json.dumps(update) + "\n")
                        proc.stdin.flush()
                    except OSError:
                        pass
        finally:
            if proc:
                proc.stdin.close()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.terminate()

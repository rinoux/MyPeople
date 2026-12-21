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
FINISHED = {"answered", "clarify", "skipped", "failed", "declined"}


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
        turn.update(state=state, reply=reply, done=state in FINISHED)
    return [[turns[mid] for mid in sorted(turns)] for turns in threads.values()]


def notification(mode, msg, state):
    if mode == "静默":
        return
    if state in ("failed", "declined"):
        return "有一条提问未能答复，请查看值守记录"
    if mode == "全部通知":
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
        visible = fetching = False
        refresh = restart = 0
        disconnected = time.monotonic()
        dirty = True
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
                if disconnected is not None and now - disconnected >= 60:
                    disconnected = None
                    if status["mode"] != "静默":
                        update["notice"] = "收信服务已断开，正在重连"
                if visible and not fetching and now >= refresh:
                    fetching = True
                    refresh = now + 30
                    threading.Thread(target=directory, daemon=True).start()
                if dirty:
                    update.update(status, threads=history(db))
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

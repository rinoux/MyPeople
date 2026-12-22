"""Durable inbox, delivery acknowledgements and reconnect loop."""

import json
import os
import queue
import sqlite3
import sys
import threading
import time
from contextlib import closing

from websockets.exceptions import WebSocketException

from .retention import prune
from .tray import emit, initialize, serve


def connect(path, timeout=20):
    db = sqlite3.connect(path, timeout=timeout)
    if str(path) != ":memory:":
        db.execute("pragma journal_mode=WAL")
        db.execute("pragma synchronous=NORMAL")
    db.execute(f"pragma busy_timeout={int(timeout * 1000)}")
    return db


def prepare(db):
    if db.execute("pragma database_list").fetchone()[2]:
        db.execute("pragma journal_mode=WAL")
        db.execute("pragma synchronous=NORMAL")
    db.executescript("""
        create table if not exists inbox(id integer primary key, payload text);
        create table if not exists jobs(id integer primary key,answer text,done integer,attempts integer,retry integer);
        create table if not exists delivery_cursor(singleton integer primary key check(singleton=1), last_id integer not null);
        insert into delivery_cursor values(1,(select coalesce(max(id),0) from inbox))
        on conflict(singleton) do update set last_id=max(last_id,excluded.last_id);
    """)
    initialize(db)


def save(db, msg):
    with db:
        advanced = db.execute(
            "update delivery_cursor set last_id=? where last_id<?",
            (msg["id"], msg["id"]),
        )
        if not advanced.rowcount:
            return False
        db.execute(
            "insert into inbox values(?,?)",
            (msg["id"], json.dumps(msg, ensure_ascii=False)),
        )
        if msg.get("kind") == "inform":
            db.execute(
                "insert or ignore into jobs values(?,?,1,0,0)",
                (msg["id"], ""),
            )
        return True


def receive(client, db, wake=None, ready=None, stop=None, update=None):
    # Request the last frame again to repair lost ACKs, even after local pruning.
    after = max(0, db.execute("select last_id from delivery_cursor").fetchone()[0] - 1)

    from .pictures import supports_vision
    from .updates import images_enabled

    images = images_enabled()

    try:
        engine = json.loads(client.inbox_path.with_suffix(".engine.json").read_text())
        vision = supports_vision(engine)
    except OSError, ValueError, TypeError, AttributeError, KeyError:
        vision = False
    with client.socket() as socket:
        socket.send(
            json.dumps(
                {
                    "action": "listen",
                    "after": after,
                    "channels": True,
                    "direct_channels": True,
                    "images": images,
                    "vision": images and vision,
                    "updates": update is not None,
                }
            )
        )
        if json.loads(socket.recv(timeout=10))["type"] != "ready":
            raise ValueError("Subscription rejected")
        emit(client, "online", True)
        if ready:
            ready()
        print("MyPeople connected", file=sys.stderr, flush=True)
        while not stop or not stop.is_set():
            frame = json.loads(socket.recv(timeout=65))
            if frame["type"] == "ping":
                socket.send('{"type":"pong"}')
            elif frame["type"] == "update" and update:
                update()
            elif frame["type"] == "message":
                msg = frame["message"]
                saved = save(db, msg)
                if msg.get("kind") == "inform":
                    emit(client, "activity", msg, "informed")
                elif saved:
                    if msg.get("tracked"):
                        emit(client, "activity", msg, "received")
                    if wake:
                        wake.set()
                socket.send(json.dumps({"ack": msg["id"]}))


def daemon(client, path, marker=None):
    os.umask(0o077)
    from .responder import run

    with closing(connect(path)) as db:
        prepare(db)
    wake = threading.Event()
    stop = threading.Event()
    if sys.platform in ("darwin", "win32"):
        client.tray = queue.SimpleQueue()
    receiver = threading.Thread(
        target=listen, args=(client, path, wake, stop, marker), daemon=True
    )
    receiver.start()
    if marker:
        if sys.stdin.readline() != "start\n":
            return

        def drain():
            sys.stdin.read()
            stop.set()
            wake.set()

        threading.Thread(target=drain, daemon=True).start()
    with closing(connect(path)) as db:
        prune(db)
    if not getattr(client, "tray", None):
        return run(client, path, wake, stop)
    tray_stop = threading.Event()
    tray = threading.Thread(target=serve, args=(client, tray_stop, wake), daemon=True)
    tray.start()
    try:
        run(client, path, wake, stop)
    finally:
        tray_stop.set()
        tray.join(timeout=4)


def listen(client, path, wake, stop, marker):
    with closing(connect(path)) as db:
        delay = 1
        while not stop.is_set():
            started = time.monotonic()
            try:
                receive(
                    client,
                    db,
                    wake,
                    marker.touch if marker else None,
                    stop,
                    marker.with_suffix(".update").touch if marker else None,
                )
            except OSError, WebSocketException, ValueError:
                emit(client, "online", False)
                if time.monotonic() - started > 60:
                    delay = 1
                print(
                    f"MyPeople disconnected. Retrying in {delay}s",
                    file=sys.stderr,
                    flush=True,
                )
                stop.wait(delay)
                delay = min(60, delay * 2)

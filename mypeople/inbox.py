"""Durable inbox, delivery acknowledgements and reconnect loop."""

import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing

from websockets.exceptions import WebSocketException


def receive(client, db, wake=None, ready=None, stop=None, update=None):
    # Replay the last local commit in case the previous ACK was lost.
    after = max(
        0, db.execute("select coalesce(max(id),0) from inbox").fetchone()[0] - 1
    )

    def save(msg):
        with db:
            db.execute(
                "insert or ignore into inbox values(?,?)",
                (msg["id"], json.dumps(msg, ensure_ascii=False)),
            )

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
                    "images": images,
                    "vision": images and vision,
                    "updates": update is not None,
                }
            )
        )
        if json.loads(socket.recv(timeout=10))["type"] != "ready":
            raise ValueError("Subscription rejected")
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
                save(msg)
                if wake:
                    wake.set()
                socket.send(json.dumps({"ack": msg["id"]}))


def daemon(client, path, marker=None):
    os.umask(0o077)
    from .responder import run

    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "create table if not exists inbox(id integer primary key, payload text)"
        )
    wake = threading.Event()
    stop = threading.Event()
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
    run(client, path, wake, stop)


def listen(client, path, wake, stop, marker):
    with closing(sqlite3.connect(path)) as db:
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
                if time.monotonic() - started > 60:
                    delay = 1
                print(
                    f"MyPeople disconnected. Retrying in {delay}s",
                    file=sys.stderr,
                    flush=True,
                )
                stop.wait(delay)
                delay = min(60, delay * 2)

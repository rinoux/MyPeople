"""Durable inbox, delivery acknowledgements and reconnect loop."""

import json
import os
import sqlite3
import sys
import threading
import time
from contextlib import closing

from websockets.exceptions import WebSocketException


def receive(client, db, wake=None):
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

    with client.socket() as socket:
        socket.send(json.dumps({"action": "listen", "after": after, "channels": True}))
        if json.loads(socket.recv(timeout=10))["type"] != "ready":
            raise ValueError("Subscription rejected")
        print("MyPeople connected", file=sys.stderr, flush=True)
        while True:
            frame = json.loads(socket.recv(timeout=65))
            if frame["type"] == "ping":
                socket.send('{"type":"pong"}')
            elif frame["type"] == "message":
                msg = frame["message"]
                save(msg)
                if wake:
                    wake.set()
                socket.send(json.dumps({"ack": msg["id"]}))


def daemon(client, path):
    os.umask(0o077)
    with closing(sqlite3.connect(path)) as db:
        db.execute(
            "create table if not exists inbox(id integer primary key, payload text)"
        )
        from .responder import run

        wake = threading.Event()
        threading.Thread(target=run, args=(client, path, wake), daemon=True).start()
        delay = 1
        while True:
            started = time.monotonic()
            try:
                receive(client, db, wake)
            except OSError, WebSocketException, ValueError:
                if time.monotonic() - started > 60:
                    delay = 1
                print(
                    f"MyPeople disconnected. Retrying in {delay}s",
                    file=sys.stderr,
                    flush=True,
                )
                time.sleep(delay)
                delay = min(60, delay * 2)

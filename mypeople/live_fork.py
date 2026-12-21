"""The responder owns the ephemeral child across short-lived history MCP calls."""

import json
import queue
import secrets
import select
import socket
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from contextvars import copy_context
from pathlib import Path

from .codex_fork import Codex
from .dialogue import remaining
from .proxy import proxy_env
from .query import Library

ERRORS = (OSError, EOFError, ValueError, KeyError, TypeError, queue.Empty)


class LiveFork:
    def __init__(self, engine):
        self.engine = engine
        self.owner = None
        self.child = None
        self.parent = None
        self.tmp = None

    def close(self):
        if self.owner:
            try:
                if self.child:
                    self.owner.deadline = time.monotonic() + 2
                    self.owner.release(self.child)
            except ERRORS:
                print(
                    "MyPeople fork: closing owner after unsubscribe failure",
                    file=sys.stderr,
                )
            finally:
                self.owner.close()
                self.owner = self.child = self.parent = None
        if self.tmp:
            self.tmp.cleanup()
            self.tmp = None

    def follow(self, parent, question, allows, *, direct=False):
        if self.owner and (
            self.parent != parent
            or self.owner.proc.poll() is not None
            or self.owner.proxies != proxy_env()
        ):
            self.close()
        end = time.monotonic() + remaining()
        if not self.owner:
            self.tmp = tempfile.TemporaryDirectory(prefix="mypeople-fork-")
            self.owner = Codex(self.engine, self.tmp.name)
        self.owner.deadline = end
        self.owner.check(parent, allows)
        continued = bool(self.child)
        if not continued:
            self.child = self.owner.fork(parent)
            self.parent = parent
        return self.owner.turn(self.child, question, direct=direct), continued

    @contextmanager
    def serve(self, scope, question):
        """One bounded JSON request from this task's MCP, cancelled on investigator exit."""
        nonce = secrets.token_hex(32)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            stop, wake = socket.socketpair()

            def worker():
                while True:
                    ready, _, _ = select.select([listener, stop], [], [])
                    if stop in ready:
                        return
                    conn, _ = listener.accept()
                    with conn:
                        conn.settimeout(2)
                        try:
                            with conn.makefile("rb") as f:
                                token, parent = json.loads(f.readline(1024))
                            if not secrets.compare_digest(
                                token, nonce
                            ) or not isinstance(parent, str):
                                continue
                        except ERRORS:
                            continue
                        try:
                            answer, continued = self.follow(
                                parent, question, workspace_check(scope)
                            )
                            result = {"answer": answer, "continued": continued}
                        except ERRORS as exc:
                            self.close()
                            if (
                                isinstance(exc, ValueError)
                                and str(exc)
                                in {"authentication", "configuration", "rate_limit"}
                            ):
                                result = {"failure": str(exc)}
                            else:
                                result = {"failure": type(exc).__name__}
                        try:
                            conn.sendall(json.dumps(result).encode())
                        except OSError:
                            pass
                        return

            with stop, wake:
                thread = threading.Thread(
                    target=worker, daemon=True, context=copy_context()
                )
                thread.start()
                try:
                    yield (listener.getsockname()[1], nonce)
                finally:
                    wake.sendall(b"!")
                    thread.join()


def workspace_check(scope):
    home = Path.home()
    return Library(
        home,
        home / ".mypeople/index.sqlite",
        ["codex"],
        projects=scope.get("projects", []),
    ).allows_workspace


def ask_owner(endpoint, parent):
    port, nonce = endpoint
    with socket.create_connection(("127.0.0.1", port), timeout=remaining()) as conn:
        conn.sendall(json.dumps([nonce, parent]).encode() + b"\n")
        with conn.makefile("rb") as f:
            result = json.load(f)
        if "failure" in result:
            raise ValueError(result["failure"])
        return result["answer"], result["continued"]

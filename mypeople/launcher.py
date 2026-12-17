"""Stable MCP endpoint and login process for signed installs."""

import contextlib
import random
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server.fastmcp import FastMCP

from . import NO_WINDOW, updates


def target():
    if not updates.PUBLIC_KEY:
        return updates.HERE
    current = updates.state()
    if current.get("key") != updates.PUBLIC_KEY:
        return updates.HERE
    return updates.release(current["release"])


class Router(FastMCP):
    # A long-lived host keeps its initial MCP session. Pin each call until completion.
    async def list_tools(self):
        root = target()
        if root == updates.HERE:
            return await super().list_tools()
        async with self.session(root) as client:
            return (await client.list_tools()).tools

    async def call_tool(self, name, arguments):
        root = target()
        if root == updates.HERE:
            return await super().call_tool(name, arguments)
        async with self.session(root) as client:
            return await client.call_tool(
                name, arguments, progress_callback=self.get_context().report_progress
            )

    @asynccontextmanager
    async def session(self, root):
        params = StdioServerParameters(
            command=str(updates.python(root)),
            args=["-I", "-B", "-m", "mypeople.link", "--pinned", *sys.argv[1:]],
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            await client.initialize()
            yield client


class Service:
    def __init__(self, root, args):
        self.tmp = tempfile.TemporaryDirectory(dir=updates.home())
        self.marker = Path(self.tmp.name) / "ready"
        # pythonw gives console children an invalid inherited stderr handle.
        log = (
            (updates.home() / "inbox.log").open("ab")
            if sys.platform == "win32"
            else contextlib.nullcontext()
        )
        with log as stderr:
            self.proc = subprocess.Popen(
                [
                    str(updates.python(root)),
                    "-I",
                    "-B",
                    "-m",
                    "mypeople.link",
                    *args,
                    "--worker",
                    str(self.marker),
                ],
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=stderr,
                creationflags=NO_WINDOW,
            )

    def ready(self):
        return self.proc.poll() is None and self.marker.exists()

    def start(self):
        self.proc.stdin.write(b"start\n")
        self.proc.stdin.flush()

    def drain(self):
        with contextlib.suppress(BrokenPipeError):
            self.proc.stdin.close()
        self.tmp.cleanup()


def upgrade(client, args, old):
    current = updates.state()
    plan = client.contacts().get("update")
    info = updates.latest(current, plan)
    if not info:
        return old
    if plan is not None:
        info["update_seq"] = plan["seq"]
    candidate = updates.stage(info, current)
    updates.validate(candidate, current, info, client)
    new = Service(candidate, args)
    try:
        deadline = time.monotonic() + 35
        while not new.ready():
            if new.proc.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("New listener not ready")
            time.sleep(0.2)
        updates.activate(candidate, current, info, client, new.ready, new.start)
    except BaseException:
        new.drain()
        if new.proc.poll() is None:
            new.proc.terminate()
        new.proc.wait(timeout=10)
        raise
    old.drain()
    print("MyPeople updated", info["version"], file=sys.stderr, flush=True)
    return new


def supervise(client, args, parent=None):
    if sys.platform == "win32" and sys.stderr is None:
        sys.stderr = (updates.home() / "inbox.log").open("a", encoding="utf-8")
    # Frozen login launchers still spawn --child. Relay their activation handshake
    # once, then supervise --worker locally so later updates use the new verifier.
    service = Service(updates.HERE if parent else target(), args)
    stop = threading.Event()
    trigger = updates.home() / "check-update-v2"
    check = 0
    last_check = 0
    connected = 0
    failures = 0
    retired = []
    try:
        if parent:
            start = threading.Event()

            def control():
                if sys.stdin.readline() == "start\n":
                    start.set()
                    sys.stdin.read()
                stop.set()

            threading.Thread(target=control, daemon=True).start()
            while not stop.is_set():
                if service.proc.poll() is not None:
                    return
                if service.ready() and not parent.exists():
                    parent.touch()
                if start.is_set() and target() == updates.HERE:
                    break
                stop.wait(0.1)
            if stop.is_set():
                return
        service.start()
        while not stop.is_set():
            retired = [p for p in retired if p.poll() is None]
            if service.proc.poll() is not None:
                service.drain()
                time.sleep(5)
                service = Service(target(), args)
                service.start()
            if service.marker.exists():
                seen = service.marker.stat().st_mtime_ns
                if (
                    connected
                    and connected != seen
                    and time.monotonic() - last_check >= 300
                ):
                    check = 0
                connected = seen
            notice = service.marker.with_suffix(".update")
            if time.monotonic() >= check or trigger.exists() or notice.exists():
                last_check = time.monotonic()
                try:
                    trigger.unlink(missing_ok=True)
                    notice.unlink(missing_ok=True)
                    active = upgrade(client, args, service)
                    if active != service:
                        retired.append(service.proc)
                        service = active
                    failures = 0
                except Exception as e:  # noqa: BLE001 - a broken update must not stop the inbox
                    failures = min(7, failures + 1)
                    print(
                        "MyPeople update deferred:",
                        type(e).__name__,
                        file=sys.stderr,
                        flush=True,
                    )
                interval = min(3600, 30 * 2**failures) if failures else 3600
                check = time.monotonic() + interval + random.uniform(0, interval * 0.1)
            stop.wait(2)
    finally:
        service.drain()

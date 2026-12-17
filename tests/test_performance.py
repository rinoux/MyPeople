import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from mypeople import hub
from mypeople.dialogue import Result
from mypeople.index import connect, sync
from mypeople.responder import process


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "test.sqlite"

    def test_single_instance(self):
        with TestClient(hub.app(self.path)) as client:
            self.assertTrue(client.get("/health").json()["ok"])
            with (
                self.assertRaisesRegex(RuntimeError, "one process"),
                TestClient(hub.app(self.path)),
            ):
                pass
        with TestClient(hub.app(self.path)), closing(hub.connect(self.path)) as db:
            self.assertEqual(db.execute("pragma journal_mode").fetchone()[0], "wal")
            self.assertGreaterEqual(
                db.execute("pragma busy_timeout").fetchone()[0], 10000
            )

    def test_rotation_revoke(self):
        hub.initialize(self.path)
        token = hub.issue(self.path, "alice", "Alice")
        profile = self.root / "new.mypeople.json"

        def contacts(t):
            return hub.dispatch(self.path, t, {"action": "contacts"}).status_code

        hub.change_token(self.path, "alice", profile)
        new = json.loads(profile.read_text())["token"]
        self.assertEqual(contacts(token), 401)
        self.assertEqual(contacts(new), 200)
        with self.assertRaises(FileExistsError):
            hub.change_token(self.path, "alice", profile)
        self.assertEqual(contacts(new), 200)
        hub.change_token(self.path, "alice")
        self.assertEqual(contacts(new), 401)
        self.assertEqual(
            hub.report(self.path, "alice", 1, "accepted", "", new).status_code, 401
        )

    def test_append_edit_and_truncation(self):
        path = self.root / ".gemini/antigravity/brain/demo/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)

        def line(body):
            return json.dumps({"type": "USER_INPUT", "content": body}) + "\n"

        with closing(connect(self.path)) as db:

            def update():
                return sync(db, self.root, ["agy"])["agy"]["messages_written"]

            path.write_text(line("first") + line("second"))
            self.assertEqual(update(), 2)
            path.write_text(path.read_text() + line("third"))
            self.assertEqual(update(), 1)
            path.write_text(
                line("edited") + line("second") + line("third") + line("fourth")
            )
            self.assertEqual(update(), 4)
            self.assertEqual(
                db.execute(
                    "select count(*) from idx where idx match 'first'"
                ).fetchone()[0],
                0,
            )
            path.write_text(line("short"))
            self.assertEqual(update(), 1)
            self.assertEqual(
                db.execute("select count(*) from messages").fetchone()[0], 1
            )

    def test_concurrent_claims(self):
        config = self.root / "test.auto.json"
        config.write_text(json.dumps({"from": ["*"], "after": 0, "sources": ["all"]}))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(
                "create table inbox(id integer primary key,payload text);create table jobs(id integer primary key,answer text,done integer,attempts integer,retry integer)"
            )
            for mid in (1, 2):
                db.execute(
                    "insert into inbox values(?,?)",
                    (
                        mid,
                        json.dumps(
                            {
                                "id": mid,
                                "sender": "alice",
                                "body": "case",
                                "thread": str(mid),
                            }
                        ),
                    ),
                )
        client = Mock(handle="bob")
        client.conversation.side_effect = lambda t: {"messages": [{"id": int(t)}]}
        barrier = threading.Barrier(2, timeout=4)

        def investigate(*args, **kwargs):
            barrier.wait()
            return Result("answer", "ok")

        def run(_):
            with closing(sqlite3.connect(self.path)) as db:
                return process(client, db, config)

        with (
            patch("mypeople.responder.investigate", side_effect=investigate),
            ThreadPoolExecutor(3) as pool,
        ):
            self.assertEqual(sum(pool.map(run, range(3))), 2)
        self.assertEqual(
            sorted(c.args[0] for c in client.reply.call_args_list), ["1", "2"]
        )

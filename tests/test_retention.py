import base64
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from starlette.testclient import TestClient

from mypeople import hub, inbox, retention, tray
from mypeople.responder import process

NOW = 1800000000
CUTOFF = NOW - 7 * 86400


class LocalRetention(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("time.time", return_value=NOW))
        self.db = self.enterContext(closing(sqlite3.connect(":memory:")))
        inbox.prepare(self.db)

    def add(self, mid, thread, at, done=1):
        msg = {
            "id": mid,
            "thread": thread,
            "created": at,
            "body": "问题",
            "sender": "a",
            "tracked": True,
        }
        self.assertTrue(inbox.save(self.db, msg))
        if done is not None:
            with self.db:
                self.db.execute(
                    "insert into jobs values(?,?,?,?,?)", (mid, "reply", done, 1, NOW)
                )
        return msg

    def ids(self):
        return [r[0] for r in self.db.execute("select id from inbox order by id")]

    def test_grouped_expiry_and_progress(self):
        first = self.add(1, "a", CUTOFF - 100)
        self.add(2, "a", CUTOFF + 1)
        self.add(3, "b", CUTOFF)
        active = self.add(4, "c", CUTOFF - 1)
        tray.record(self.db, active, "answered", reply="答复")
        self.assertTrue(retention.prune(self.db))
        self.assertEqual(self.ids(), [1, 2, 4])
        self.assertFalse(inbox.save(self.db, first))
        with patch("time.time", return_value=NOW + 1):
            retention.prune(self.db)
            self.assertEqual(self.ids(), [4])
        with patch("time.time", return_value=NOW + 7 * 86400):
            retention.prune(self.db)
        for table in ("inbox", "duty", "jobs"):
            self.assertEqual(
                self.db.execute(f"select count(*) from {table}").fetchone()[0], 0
            )
        self.assertFalse(tray.record(self.db, active, "processing", "search"))

    def test_100_finished_plus_active_retries_and_queue(self):
        self.add(1, "live", CUTOFF - 2)
        self.add(2, "live", CUTOFF - 1, 0)
        self.add(3, "queued", CUTOFF - 1, None)
        self.add(4, "protected", CUTOFF - 1)
        for i in range(5, 106):
            self.add(i, str(i), NOW - 1)
        self.add(106, "protected", NOW)
        retention.prune(self.db)
        self.assertEqual(self.ids(), [1, 2, 3, 4, *range(7, 107)])
        self.assertFalse(retention.prune(self.db))

    def test_migration_lost_ack_and_new_message(self):
        old = self.add(40, "old", CUTOFF)
        self.db.execute("drop table delivery_cursor")
        inbox.prepare(self.db)
        retention.prune(self.db)
        inbox.prepare(self.db)
        self.assertFalse(inbox.save(self.db, old))
        self.assertEqual(self.ids(), [])
        self.assertEqual(
            self.db.execute("select last_id from delivery_cursor").fetchone()[0], 40
        )
        self.add(47, "new", NOW)
        self.assertEqual(self.ids(), [47])

    def test_ack_replayed_frame_without_waking_worker(self):
        old = self.add(8, "old", CUTOFF)
        retention.prune(self.db)
        new = old | {"id": 9, "thread": "new", "created": NOW}
        socket = MagicMock()
        socket.recv.side_effect = [
            json.dumps({"type": "ready"}),
            *(json.dumps({"type": "message", "message": m}) for m in (old, new)),
        ]
        client = MagicMock()
        client.socket.return_value.__enter__.return_value = socket
        stop = threading.Event()
        with tempfile.TemporaryDirectory() as tmp:
            client.inbox_path = Path(tmp) / "test.sqlite"
            inbox.receive(client, self.db, wake=stop, stop=stop)
        start, ack1, ack2 = [json.loads(c.args[0]) for c in socket.send.call_args_list]
        self.assertEqual(start["after"], 7)
        self.assertEqual([ack1, ack2], [{"ack": 8}, {"ack": 9}])
        self.assertEqual(self.ids(), [9])

    def test_missing_hub_thread_ends_pending_retry(self):
        self.add(1, "old", CUTOFF, None)
        client = Mock(handle="bob")
        client.conversation.side_effect = retention.ThreadGone()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "auto.json"
            path.write_text(json.dumps({"after": 0, "from": ["*"], "sources": ["all"]}))
            self.assertTrue(process(client, self.db, path))
        retention.prune(self.db)
        self.assertFalse(self.ids())
        client.reply.assert_not_called()


class HubRetention(unittest.TestCase):
    def setUp(self):
        self.path = (
            Path(self.enterContext(tempfile.TemporaryDirectory())) / "hub.sqlite"
        )
        hub.initialize(self.path)
        self.a = hub.issue(self.path, "a", "A")
        self.b = hub.issue(self.path, "b", "B")
        hub.pair(self.path, "a", "b")
        self.db = self.enterContext(closing(hub.connect(self.path)))
        self.question = {
            "action": "send",
            "body": "hello",
            "kind": "ask",
            "recipient": "b",
            "request_id": "question-1",
        }

    def send(self, at, token, data):
        with patch("time.time", return_value=at):
            res = hub.dispatch(self.path, token, data, {"b": 2})
        self.assertEqual(res.status_code, 201)
        return json.loads(res.body)

    def test_delete_whole_dialogue_and_image_reject_duplicate(self):
        question = self.question | {
            "image": base64.b64encode(b"\x89PNG\r\n\x1a\n123").decode()
        }
        msg = self.send(CUTOFF - 70, self.a, question)
        self.send(
            CUTOFF + 1,
            self.b,
            {
                "action": "send",
                "thread": msg["thread"],
                "kind": "answer",
                "body": "reply",
                "request_id": "response-1",
                "prior": msg["id"],
            },
        )
        with patch("time.time", return_value=NOW):
            self.assertEqual(hub.prune(self.path), NOW + 1)
        self.assertEqual(
            self.db.execute("select count(*) from messages").fetchone()[0], 2
        )
        with patch("time.time", return_value=NOW + 1):
            hub.prune(self.path)
        for table in ("dialogue", "messages", "images", "events"):
            self.assertEqual(
                self.db.execute(f"select count(*) from {table}").fetchone()[0], 0
            )
        self.assertFalse(self.db.execute("pragma foreign_key_check").fetchall())
        self.assertEqual(
            hub.dispatch(self.path, self.a, question, {"b": 2}).status_code, 409
        )
        fresh = self.send(NOW + 2, self.a, self.question | {"request_id": "question-2"})
        self.assertGreater(fresh["id"], msg["id"] + 1)

    def test_startup_recent_activity_and_no_shared_cap(self):
        now = int(time.time())
        old = now - 8 * 86400
        self.send(old, self.a, self.question)
        current = self.send(old, self.a, self.question | {"request_id": "question-2"})
        hub.report(self.path, "b", current["id"], "processing", "verify", self.b)
        for i in range(101):
            self.send(now, self.a, self.question | {"request_id": f"fresh-key-{i}"})
        with TestClient(hub.app(self.path)) as client:
            self.assertTrue(client.get("/health").json()["ok"])
            self.assertEqual(
                self.db.execute("select count(*) from messages").fetchone()[0], 102
            )
            self.assertEqual(
                self.db.execute("select min(id) from messages").fetchone()[0],
                current["id"],
            )

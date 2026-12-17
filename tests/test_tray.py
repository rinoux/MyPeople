import io
import json
import queue
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mypeople.desktop import document
from mypeople.dialogue import Result
from mypeople.responder import process
from mypeople.tray import history, initialize, notification, record, serve


class Tray(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            create table inbox(id integer primary key,payload text);
            create table jobs(id integer primary key,answer text,done integer,attempts integer,retry integer);
        """)
        initialize(self.db)
        self.msg = self.add(1)

    def add(self, mid, thread="thread", turn=1):
        msg = {
            "id": mid,
            "thread": thread,
            "sender": "alice",
            "recipient": "me",
            "tracked": True,
            "body": "测试建议",
            "kind": "ask" if turn == 1 else "followup",
            "round_no": turn,
        }
        self.db.execute("insert into inbox values(?,?)", (mid, json.dumps(msg)))
        return msg

    def test_rounds_replay_and_terminal(self):
        self.assertTrue(record(self.db, self.msg, "received"))
        self.assertFalse(record(self.db, self.msg, "received"))
        record(self.db, self.msg, "clarify", reply="哪个项目？")
        self.assertFalse(record(self.db, self.msg, "processing", "verify"))
        another = self.add(3, turn=2)
        record(self.db, another, "processing", "verify", count=3)
        record(self.db, another, "answered", reply="先测新安装。")
        (turns,) = history(self.db)
        self.assertEqual([t["reply"] for t in turns], ["哪个项目？", "先测新安装。"])
        self.assertEqual(turns[-1]["events"][0][1], "正在核对 · 3 个候选会话")
        self.assertTrue(turns[-1]["done"])

    def test_live_request_survives_busy_feed(self):
        record(self.db, self.msg, "accepted")
        for n in range(2, 110):
            record(self.db, self.add(n, str(n)), "failed", "authentication")
        active = [t for (t,) in history(self.db) if not t["done"]]
        self.assertEqual([t["id"] for t in active], [1])

    def test_notification_privacy(self):
        for state in ("received", "answered", "failed", "declined"):
            self.assertIsNone(notification("静默", self.msg, state))
            self.assertNotIn(
                self.msg["body"], notification("全部通知", self.msg, state)
            )
        self.assertIsNone(notification("仅异常", self.msg, "answered"))
        self.assertTrue(notification("仅异常", self.msg, "failed"))
        self.assertIsNone(notification("全部通知", {"kind": "followup"}, "received"))
        self.assertIsNone(notification("全部通知", self.msg, "processing"))

    def test_sent_reply_and_local_count(self):
        client = Mock()
        client.tray = queue.SimpleQueue()
        client.conversation.return_value = {"messages": [self.msg]}

        def run(*args, **kwargs):
            args[-1]("verify:3")
            return Result("answer", "核对完成")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("mypeople.responder.manager.run", side_effect=run),
        ):
            config = Path(tmp) / "test.auto.json"
            config.write_text(
                json.dumps({"from": ["*"], "after": 0, "sources": ["all"]})
            )
            self.assertTrue(process(client, self.db, config))
        while not client.tray.empty():
            _, *args = client.tray.get()
            record(self.db, *args)
        turn = history(self.db)[0][0]
        self.assertEqual(turn["reply"], "【自动答复】核对完成")
        self.assertIn("正在核对 · 3 个候选会话", [e[1] for e in turn["events"]])
        self.assertTrue(
            any(
                c.args == ("send",) and c.kwargs["body"] == turn["reply"]
                for c in client.call.call_args_list
            )
        )
        self.assertNotIn("verify:3", str(client.call.call_args_list))

    def test_ui_bundled(self):
        html = document()
        self.assertIn("window.receive", html)
        self.assertIn("default-src 'none'", html)
        self.assertNotIn("/*STYLE*/", html)
        self.assertNotIn("innerHTML", html)

    def test_pipe_preferences_and_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            client = Mock(handle="me", inbox_path=Path(tmp) / "inbox.sqlite")
            client.tray = queue.SimpleQueue()
            db = sqlite3.connect(client.inbox_path)
            self.db.commit()
            self.db.backup(db)
            db.close()
            stop = threading.Event()
            stop.set()

            def run():
                proc = Mock(stdout=io.StringIO())
                proc.poll.return_value = None
                with patch("mypeople.tray.subprocess.Popen", return_value=proc):
                    serve(client, stop)
                return [
                    json.loads(call.args[0]) for call in proc.stdin.write.call_args_list
                ]

            client.tray.put(("ui", "仅异常"))
            client.tray.put(("activity", self.msg, "received"))
            client.tray.put(("activity", self.msg, "failed", "cli_exit"))
            packets = run()
            self.assertEqual(sum("notice" in item for item in packets), 1)
            client.tray.put(("online", True))
            (restored,) = run()
            self.assertTrue(restored["online"])
            self.assertEqual(restored["mode"], "仅异常")
            self.assertEqual(restored["threads"][0][0]["state"], "failed")
            self.assertNotIn("notice", restored)
            client.contacts.assert_not_called()

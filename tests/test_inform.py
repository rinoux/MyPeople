import io
import json
import queue
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mypeople import hub
from mypeople.desktop import command
from mypeople.inbox import prepare, receive, save
from mypeople.investigation import has_sensitive, outside_scope
from mypeople.link import Link
from mypeople.retention import KEEP_SECONDS, KEEP_THREADS, ThreadGone, prune
from mypeople.tray import (
    consume_sent_notices,
    format_sent_events,
    history,
    initialize,
    mark_read,
    notification,
    record,
    record_sent,
    sent_history,
    serve,
    update_sent,
)


class InformTests(unittest.TestCase):
    def test_has_sensitive_vs_outside_scope(self):
        tech = "帮我删掉 agents_hitl_execution_claim 表，然后改代码跑测试。"
        self.assertFalse(has_sensitive(tech))
        self.assertTrue(outside_scope(tech))
        self.assertTrue(has_sensitive("https://user:pass@example.com/a"))
        self.assertTrue(has_sensitive("token=sk-1234567890abcdefghijklmnop"))

    def test_hub_inform_tracked_zero_and_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "hub.sqlite"
            hub.initialize(db_path)
            t_alice = hub.issue(db_path, "alice", "Alice")
            t_bob = hub.issue(db_path, "bob", "Bob")
            hub.pair(db_path, "alice", "bob")

            # Thread or prior rejected for kind=inform
            bad = hub.dispatch(
                db_path,
                t_alice,
                {
                    "action": "send",
                    "thread": "abc",
                    "body": "hi",
                    "request_id": "req-bad-inform-1",
                    "kind": "inform",
                },
            )
            self.assertEqual(bad.status_code, 400)

            res = hub.dispatch(
                db_path,
                t_alice,
                {
                    "action": "send",
                    "recipient": "bob",
                    "body": "同步一下测试方案，删表改为统一走 409。",
                    "request_id": "req-inform-0001",
                    "kind": "inform",
                },
            )
            self.assertEqual(res.status_code, 201)
            payload = json.loads(res.body)

            # Inbox exposes kind='inform' and tracked=0 for older receivers
            inbox_res = hub.dispatch(
                db_path,
                t_bob,
                {"action": "inbox", "after": 0, "channels": True, "direct_channels": True},
            )
            msgs = json.loads(inbox_res.body)["messages"]
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["kind"], "inform")
            self.assertEqual(msgs[0]["tracked"], 0)

            # Receiver can report delivered for inform even though tracked=0
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    "select 1 from events where mid=? and state='sent'",
                    (payload["id"],),
                )
            rep = hub.report(db_path, "bob", payload["id"], "delivered", "", t_bob)
            self.assertEqual(rep.status_code, 200)

    def test_inbox_receive_inform_does_not_wake_worker(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        prepare(db)
        msg = {
            "id": 10,
            "thread": "t-inf",
            "sender": "alice",
            "recipient": "bob",
            "body": "已开始改代码",
            "kind": "inform",
            "round_no": 1,
            "tracked": 0,
            "channel": "工作",
        }
        frames = [
            json.dumps({"type": "ready", "me": "bob"}),
            json.dumps({"type": "message", "message": msg}),
        ]
        sent_frames = []

        class FakeWS:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                pass

            def send(self, raw):
                sent_frames.append(json.loads(raw))

            def recv(self, timeout=None):
                if frames:
                    return frames.pop(0)
                stop.set()
                raise TimeoutError

        stop = threading.Event()
        wake = threading.Event()
        client = Mock(inbox_path=Path("/nonexistent/inbox.sqlite"))
        client.tray = queue.SimpleQueue()
        client.socket.return_value = FakeWS()

        with self.assertRaises(TimeoutError):
            receive(client, db, wake=wake, stop=stop)
        self.assertFalse(wake.is_set())
        job = db.execute("select done from jobs where id=10").fetchone()
        self.assertEqual(job, (1,))
        events = []
        while not client.tray.empty():
            events.append(client.tray.get())
        self.assertIn(("activity", msg, "informed"), events)
        self.assertEqual(sent_frames[-1], {"ack": 10})

    def test_tray_inform_unread_mark_read_and_notifications(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript("""
            create table inbox(id integer primary key, payload text);
            create table jobs(id integer primary key, answer text, done integer, attempts integer, retry integer);
        """)
        initialize(db)
        msg = {
            "id": 7,
            "thread": "t-7",
            "sender": "pearlni",
            "recipient": "me",
            "body": "同步一下测试方案",
            "kind": "inform",
            "round_no": 1,
            "channel": "工作",
            "created": int(time.time()),
        }
        db.execute("insert into inbox values(?,?)", (7, json.dumps(msg)))
        self.assertTrue(record(db, msg, "informed"))
        self.assertEqual(notification("静默", msg, "informed"), None)
        self.assertEqual(notification("仅异常", msg, "informed"), None)
        self.assertEqual(notification("全部通知", msg, "informed"), "收到一条新告知")

        turn = history(db)[0][0]
        self.assertEqual(turn["kind"], "inform")
        self.assertTrue(turn["unread"])
        self.assertTrue(turn["done"])
        self.assertTrue(mark_read(db, 7))
        self.assertFalse(mark_read(db, 7))
        self.assertFalse(history(db)[0][0]["unread"])

    def test_sent_ledger_notices_and_serve_read_command(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.sqlite"
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            prepare(db)
            now = int(time.time())
            record_sent(
                path,
                mid=101,
                thread="th-1",
                recipient="pearlni",
                channel="工作",
                kind="ask",
                round_no=1,
                body="导出超时复测了吗？",
            )
            update_sent(
                path,
                101,
                {
                    "status": "answered",
                    "events": [
                        {"state": "sent", "detail": "", "created": now - 5},
                        {"state": "answered", "detail": "", "created": now},
                    ],
                    "message": {"kind": "answer", "body": "已复测通过。"},
                },
            )
            record_sent(
                path,
                mid=102,
                thread="th-2",
                recipient="pearlni",
                channel="工作",
                kind="inform",
                round_no=1,
                body="开始重构了",
                state="delivered",
                done=True,
            )
            threads = sent_history(db)
            self.assertEqual(len(threads), 2)
            self.assertEqual(threads[0][0]["reply"], "已复测通过。")
            self.assertEqual(consume_sent_notices(db, "全部通知"), "你发出的提问已收到答复")
            self.assertIsNone(consume_sent_notices(db, "全部通知"))

            # serve() handles read:<mid> and emits noticeTab='sent'
            record_sent(
                path,
                mid=103,
                thread="th-3",
                recipient="pearlni",
                channel="工作",
                kind="ask",
                round_no=1,
                body="再问个问题",
            )
            update_sent(
                path,
                103,
                {
                    "status": "failed",
                    "reason": "timeout",
                    "events": [{"state": "failed", "detail": "timeout", "created": now}],
                },
            )
            inf = {
                "id": 200,
                "thread": "t-inf-200",
                "sender": "pearlni",
                "recipient": "me",
                "body": "收到方案了",
                "kind": "inform",
                "round_no": 1,
                "channel": "工作",
                "created": now,
            }
            db.execute("insert into inbox values(?,?)", (200, json.dumps(inf)))
            db.execute("insert into jobs values(200,'',1,0,0)")
            record(db, inf, "informed")
            db.commit()

            client = Mock(handle="me", inbox_path=path)
            client.tray = queue.SimpleQueue()
            client.tray.put(("ui", "read:200"))
            stop = threading.Event()
            stop.set()
            proc = Mock(stdout=io.StringIO())
            proc.poll.return_value = None
            with patch("mypeople.tray.subprocess.Popen", return_value=proc):
                serve(client, stop)
            packets = [json.loads(c.args[0]) for c in proc.stdin.write.call_args_list]
            self.assertEqual(packets[-1]["noticeTab"], "sent")
            self.assertEqual(packets[-1]["notice"], "你发出的提问未能获得答复")
            self.assertFalse(packets[-1]["threads"][0][0]["unread"])

    def test_link_inform_contact_offline_and_sensitive(self):
        with tempfile.TemporaryDirectory() as tmp:
            profile = Path(tmp) / "alice.mypeople.json"
            profile.write_text(json.dumps({"handle": "alice", "token": "t" * 43}))
            profile.chmod(0o600)
            client = Link("http://127.0.0.1:8765", profile)
            self.addCleanup(client.close)

            # Sensitive text blocked locally without hitting network
            with patch.object(client, "contacts") as mock_contacts:
                out = client.inform_contact(
                    "pearlni", "token=sk-1234567890abcdefghijklmnop", "req-sec-001"
                )
            self.assertEqual(out["status"], "declined")
            self.assertFalse(out["sent"])
            mock_contacts.assert_not_called()

            # Offline inform succeeds immediately and records in local sent table
            with (
                patch.object(
                    client,
                    "contacts",
                    return_value={
                        "inform": 1,
                        "contacts": [
                            {
                                "handle": "pearlni",
                                "name": "倪萍",
                                "channels": ["工作"],
                                "online": False,
                            }
                        ],
                    },
                ),
                patch.object(
                    client,
                    "send",
                    return_value={"id": 55, "thread": "th-55", "recipient": "pearlni"},
                ) as mock_send,
            ):
                out = client.inform_contact(
                    "倪萍", "删表并改用 409 兜底。", "req-inf-0001"
                )
            self.assertEqual(out["status"], "sent")
            self.assertEqual(out["reason"], "offline")
            mock_send.assert_called_once()
            self.assertEqual(mock_send.call_args.kwargs["kind"], "inform")
            with sqlite3.connect(client.inbox_path) as db:
                rows = sent_history(db)
            db.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0]["kind"], "inform")
            self.assertEqual(rows[0][0]["detail"], "offline")

    def test_retention_prunes_inform_ack_and_sent(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        prepare(db)
        old = int(time.time()) - KEEP_SECONDS - 10
        now = int(time.time())
        db.execute(
            "insert into inbox values(1,?)",
            (json.dumps({"id": 1, "thread": "t1", "created": old}),),
        )
        db.execute("insert into jobs values(1,'',1,0,0)")
        db.execute("insert into inform_ack values(1,?)", (old,))
        # One expired finished sent thread, one active sent thread, and KEEP_THREADS recent
        db.execute(
            "insert into sent values(1,'s-old','bob','工作','inform',1,'old',0,?,?, 'delivered','','','[]',1,1)",
            (old, old),
        )
        db.execute(
            "insert into sent values(2,'s-live','bob','工作','ask',1,'live',0,?,?, 'sent','','','[]',0,0)",
            (old, old),
        )
        for i in range(KEEP_THREADS + 2):
            db.execute(
                "insert into sent values(?,?,'bob','工作','inform',1,'ok',0,?,?, 'delivered','','','[]',1,1)",
                (100 + i, f"s-{i}", now - i, now - i),
            )
        db.commit()
        self.assertTrue(prune(db))
        self.assertEqual(db.execute("select count(*) from inform_ack").fetchone()[0], 0)
        remaining = {r[0] for r in db.execute("select thread from sent")}
        self.assertIn("s-live", remaining)
        self.assertNotIn("s-old", remaining)
        self.assertEqual(len(remaining) - 1, KEEP_THREADS)

    def test_desktop_command_read_allowlist(self):
        with patch("builtins.print") as mock_print:
            command("read:123")
            mock_print.assert_called_once_with("read:123", flush=True)
        with patch("builtins.print") as mock_print:
            command("read:abc")
            command("read:")
            mock_print.assert_not_called()

    def test_format_sent_events_chinese_labels(self):
        now = int(time.time())
        rows = format_sent_events(
            [
                {"state": "failed", "detail": "timeout", "created": now},
                {"state": "declined", "detail": "disabled", "created": now},
                {"state": "declined", "detail": "not_allowed", "created": now},
            ]
        )
        self.assertEqual(
            [r[1] for r in rows],
            ["本轮调查时间已用完", "自动答复未开启", "未授权"],
        )

    def test_update_sent_offline_no_revert_and_noop(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.sqlite"
            now = int(time.time())
            record_sent(
                path,
                mid=301,
                thread="t-301",
                recipient="bob",
                channel="工作",
                kind="inform",
                round_no=1,
                body="离线告知",
                state="sent",
                detail="offline",
            )
            # Polling while still only 'sent' preserves offline detail
            changed = update_sent(
                path,
                301,
                {
                    "status": "pending",
                    "events": [{"state": "sent", "detail": "", "created": now}],
                },
                kind="inform",
            )
            with sqlite3.connect(path) as db:
                detail, updated_before = db.execute(
                    "select detail, updated from sent where mid=301"
                ).fetchone()
            db.close()
            self.assertEqual(detail, "offline")
            # Subsequent identical poll is a zero-write no-op
            if changed:
                with sqlite3.connect(path) as db:
                    updated_before = db.execute(
                        "select updated from sent where mid=301"
                    ).fetchone()[0]
                db.close()
            time.sleep(1.05)
            self.assertFalse(
                update_sent(
                    path,
                    301,
                    {
                        "status": "pending",
                        "events": [{"state": "sent", "detail": "", "created": now}],
                    },
                    kind="inform",
                )
            )
            with sqlite3.connect(path) as db:
                updated_after = db.execute(
                    "select updated from sent where mid=301"
                ).fetchone()[0]
            db.close()
            self.assertEqual(updated_after, updated_before)
            # Mark delivered, then verify slow poll and record_sent replay never revert
            self.assertTrue(
                update_sent(
                    path,
                    301,
                    {
                        "status": "delivered",
                        "events": [
                            {"state": "sent", "detail": "", "created": now},
                            {"state": "delivered", "detail": "", "created": now + 1},
                        ],
                    },
                    kind="inform",
                )
            )
            self.assertFalse(
                update_sent(
                    path,
                    301,
                    {"status": "pending", "events": [{"state": "sent", "detail": "", "created": now}]},
                    kind="inform",
                )
            )
            record_sent(
                path,
                mid=301,
                thread="t-301",
                recipient="bob",
                channel="工作",
                kind="inform",
                round_no=1,
                body="离线告知",
                state="sent",
            )
            with sqlite3.connect(path) as db:
                state, done = db.execute(
                    "select state, done from sent where mid=301"
                ).fetchone()
            db.close()
            self.assertEqual((state, done), ("delivered", 1))

    def test_save_inform_atomic_and_mark_read_no_orphan(self):
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        prepare(db)
        msg = {
            "id": 88,
            "thread": "t-88",
            "sender": "alice",
            "recipient": "bob",
            "body": "atomic",
            "kind": "inform",
            "round_no": 1,
        }
        self.assertTrue(save(db, msg))
        self.assertEqual(db.execute("select done from jobs where id=88").fetchone(), (1,))
        self.assertFalse(save(db, msg))
        self.assertFalse(mark_read(db, 999))
        self.assertEqual(db.execute("select count(*) from inform_ack").fetchone()[0], 0)

    def test_consume_sent_notices_prioritizes_failure_and_thread_gone(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "inbox.sqlite"
            db = sqlite3.connect(path)
            self.addCleanup(db.close)
            prepare(db)
            now = int(time.time())
            record_sent(
                path, mid=1, thread="a", recipient="bob", channel="工作",
                kind="ask", round_no=1, body="q1",
            )
            update_sent(path, 1, {"status": "failed", "reason": "timeout", "events": [{"state": "failed", "detail": "timeout", "created": now}]})
            record_sent(
                path, mid=2, thread="b", recipient="bob", channel="工作",
                kind="ask", round_no=1, body="q2",
            )
            update_sent(path, 2, {"status": "answered", "events": [{"state": "answered", "detail": "", "created": now}], "message": {"kind": "answer", "body": "ok"}})
            self.assertEqual(consume_sent_notices(db, "全部通知"), "你发出的提问未能获得答复")

            # ThreadGone marks active row skipped/expired so it stops polling and can prune
            record_sent(
                path, mid=3, thread="c", recipient="bob", channel="工作",
                kind="ask", round_no=1, body="q3",
            )
            client = Mock(handle="me", inbox_path=path)
            client.request_status.side_effect = ThreadGone("gone")
            client.tray = queue.SimpleQueue()
            client.tray.put(("online", True))
            stop = threading.Event()
            stop.set()
            proc = Mock(stdout=io.StringIO())
            proc.poll.return_value = None
            with patch("mypeople.tray.subprocess.Popen", return_value=proc):
                serve(client, stop)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                state, detail, done = db.execute(
                    "select state, detail, done from sent where mid=3"
                ).fetchone()
                if done:
                    break
                time.sleep(0.05)
            self.assertEqual((state, detail, done), ("skipped", "expired", 1))

    def test_panel_js_no_nested_action_buttons(self):
        js = Path("mypeople/tray_ui/panel.js").read_text("utf8")
        self.assertNotIn("innerHTML", js)
        self.assertIn("buildActions(turns, false)", js)
        self.assertIn("buildActions(turns, true)", js)
        detail_fn = js.split("function detail(", 1)[1].split("function formatClock(", 1)[0]
        self.assertNotIn("buildActions", detail_fn)
        self.assertNotIn("makeAction", detail_fn)

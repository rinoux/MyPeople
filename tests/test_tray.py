import io
import json
import queue
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from mypeople import hub
from mypeople.desktop import document
from mypeople.dialogue import Result
from mypeople.responder import process
from mypeople.tray import history, initialize, notification, record, retry_failed, serve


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
            from mypeople.runtime import RETRY_STATS

            args[-1]("verify:3")

            RETRY_STATS.get()(
                {"network": True, "failed_ms": 500, "wait_ms": 2000, "call_ms": 700}
            )
            args[-1]("network_retry")
            args[-1]("network_resumed")
            args[-1]("tool_error")
            args[-1]("no_matches")
            return Result("answer", "核对完成")

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("mypeople.responder.manager.run", side_effect=run),
        ):
            config = Path(tmp) / "test.auto.json"
            config.write_text(
                json.dumps({"from": ["*"], "after": 0, "sources": ["all"]})
            )
            with patch("sys.stderr") as err:
                self.assertTrue(process(client, self.db, config))
            final = next(
                json.loads(c.args[0])
                for c in err.write.call_args_list
                if '"state": "answered"' in c.args[0]
            )
            self.assertEqual((final["retry_count"], final["retry_ms"]), (1, 2700))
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
        self.assertIn("网络连接异常，正在重试", [e[1] for e in turn["events"]])
        self.assertNotIn("network_retry", str(client.call.call_args_list))
        self.assertNotIn("retry_steps", str(client.call.call_args_list))
        for detail in ("tool_error", "no_matches"):
            self.assertNotIn(detail, str(client.call.call_args_list))
        self.assertIn("本次查询失败", [e[1] for e in turn["events"]])
        self.assertIn("本次查询未找到匹配记录", [e[1] for e in turn["events"]])
        self.assertNotIn("verify:3", str(client.call.call_args_list))

    def test_manual_retry_old_failure_once(self):
        self.msg["created"] = 1
        self.db.execute("update inbox set payload=?", (json.dumps(self.msg),))
        self.db.execute("insert into jobs values(1,null,1,1,0)")
        record(self.db, self.msg, "failed", "authentication")
        seq = history(self.db)[0][0]["failure_seq"]
        self.assertTrue(retry_failed(self.db, "1", str(seq)))
        self.assertFalse(retry_failed(self.db, 1, seq))
        self.assertFalse(history(self.db)[0][0]["done"])
        client = Mock(tray=queue.SimpleQueue())
        client.conversation.return_value = {"messages": [self.msg]}
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "mypeople.responder.manager.run",
                return_value=Result("answer", "核对完成"),
            ),
        ):
            config = Path(tmp) / "test.auto.json"
            config.write_text(
                json.dumps({"from": ["alice"], "after": 0, "sources": ["all"]})
            )
            self.assertTrue(process(client, self.db, config))
            self.assertFalse(process(client, self.db, config))
        while not client.tray.empty():
            _, *args = client.tray.get()
            record(self.db, *args)
        sends = [c.kwargs for c in client.call.call_args_list if c.args == ("send",)]
        self.assertEqual(len(sends), 1)
        self.assertEqual(
            (sends[0]["prior"], sends[0]["thread"], sends[0]["request_id"]),
            (1, "thread", "mypeople-auto-1"),
        )
        self.assertEqual(history(self.db)[0][0]["state"], "answered")
        self.assertFalse(retry_failed(self.db, 1, seq))

    def test_manual_retry_rechecks_policy_and_stale_click(self):
        self.db.execute("insert into jobs values(1,null,1,1,0)")
        record(self.db, self.msg, "failed", "cli_exit")
        seq = history(self.db)[0][0]["failure_seq"]
        self.assertTrue(retry_failed(self.db, 1, seq))
        self.db.execute("update jobs set done=1")
        record(self.db, self.msg, "failed", "authentication")
        self.assertFalse(retry_failed(self.db, 1, seq))
        self.assertTrue(retry_failed(self.db, 1, history(self.db)[0][0]["failure_seq"]))
        client = Mock(tray=queue.SimpleQueue())
        with tempfile.TemporaryDirectory() as tmp:
            self.assertTrue(process(client, self.db, Path(tmp) / "off.json"))
        client.conversation.assert_not_called()
        client.call.assert_called_once_with(
            "report", mid=1, state="declined", detail="disabled"
        )

    def test_old_private_retry_respects_current_direct_policy(self):
        self.db.execute("insert into jobs values(1,null,1,1,0)")
        record(self.db, self.msg, "failed", "cli_exit")
        self.assertTrue(retry_failed(self.db, 1, history(self.db)[0][0]["failure_seq"]))
        channel = hub.direct_channel("me", "alice")
        client = Mock(tray=queue.SimpleQueue())
        client.conversation.return_value = {
            "messages": [self.msg | {"channel": channel}]
        }
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "mypeople.responder.manager.run",
                return_value=Result("answer", "不应发送"),
            ) as run,
        ):
            config = Path(tmp) / "test.auto.json"
            config.write_text(
                json.dumps(
                    {
                        "default": {"from": ["*"], "after": 0, "sources": ["all"]},
                        "channels": {channel: {"disabled": True}},
                    }
                )
            )
            self.assertTrue(process(client, self.db, config))
            run.assert_not_called()
        client.call.assert_called_once_with(
            "report", mid=1, state="declined", detail="disabled"
        )

    def test_private_scope_change_before_sending(self):
        channel = hub.direct_channel("me", "alice")
        client = Mock(tray=queue.SimpleQueue(), handle="me")
        client.conversation.return_value = {
            "messages": [self.msg | {"channel": channel}]
        }
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "test.auto.json"
            settings = {"default": {"from": ["*"], "after": 0, "sources": ["all"]}}
            config.write_text(json.dumps(settings))

            def disable(key, *args, **kwargs):
                self.assertEqual(key[2], channel)
                settings["channels"] = {channel: {"disabled": True}}
                config.write_text(json.dumps(settings))
                return Result("answer", "不应发送")

            with patch("mypeople.responder.manager.run", side_effect=disable):
                self.assertTrue(process(client, self.db, config))
        self.assertFalse(any(c.args == ("send",) for c in client.call.call_args_list))
        client.call.assert_called_with(
            "report", mid=1, state="declined", detail="policy_changed"
        )

    def test_ui_bundled(self):
        from importlib.metadata import version

        html = document()
        self.assertIn("window.receive", html)
        self.assertIn("default-src 'none'", html)
        self.assertNotIn("/*STYLE*/", html)
        self.assertNotIn("/*VERSION*/", html)
        self.assertIn(f"v{version('mypeople')}", html)
        self.assertNotIn("innerHTML", html)

    def test_tray_icons_and_brand_mark(self):
        import sys

        from PIL import Image

        from mypeople.desktop import icon_path

        html = document()
        self.assertIn("mp-amber", html)
        self.assertIn("mp-berry", html)
        self.assertNotIn("innerHTML", html)

        expected_pngs = {
            "tray-mac-online.png": (36, 36),
            "tray-mac-busy.png": (36, 36),
            "tray-mac-offline.png": (36, 36),
            "app-icon.png": (128, 128),
        }
        for name, size in expected_pngs.items():
            path = icon_path(name)
            self.assertTrue(path.exists(), name)
            with Image.open(path) as im:
                self.assertEqual(im.mode, "RGBA")
                self.assertEqual(im.size, size)
                w, h = im.size
                for pt in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
                    self.assertEqual(im.getpixel(pt)[3], 0, f"{name} corner {pt}")
            if sys.platform == "darwin":
                import AppKit

                ns_img = AppKit.NSImage.alloc().initWithContentsOfFile_(str(path))
                self.assertIsNotNone(ns_img, name)

        expected_sizes = {(16, 16), (24, 24), (32, 32), (48, 48)}
        for name in (
            "tray-win-online.ico",
            "tray-win-busy.ico",
            "tray-win-offline.ico",
        ):
            path = icon_path(name)
            self.assertTrue(path.exists(), name)
            with Image.open(path) as ico:
                self.assertTrue(expected_sizes.issubset(set(ico.info.get("sizes", ()))))

    def test_pack_and_join_prepare_includes_icons(self):
        import runpy
        import subprocess
        import sys
        import zipfile

        repo_root = Path(__file__).resolve().parents[1]
        expected_icons = (
            "app-icon.png",
            "tray-mac-online.png",
            "tray-mac-busy.png",
            "tray-mac-offline.png",
            "tray-win-online.ico",
            "tray-win-busy.ico",
            "tray-win-offline.ico",
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            subprocess.run(
                [sys.executable, str(repo_root / "tools/pack.py"), str(tmp_path)],
                check=True,
                stdout=subprocess.DEVNULL,
            )
            archive = tmp_path / "MyPeople-Skill.zip"
            self.assertTrue(archive.exists())
            extracted = tmp_path / "unpacked"
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(extracted)
            prepare = runpy.run_path(str(extracted / "mypeople/scripts/join.py"))[
                "prepare"
            ]
            with (
                patch("pathlib.Path.home", return_value=tmp_path / "home"),
                patch("subprocess.run", return_value=Mock()),
            ):
                tool = prepare(
                    extracted / "mypeople",
                    extracted / "mypeople/scripts/client",
                    "uv",
                )
            release = tool.parents[2]
            self.assertTrue((release / "mypeople/tray_ui/index.html").exists())
            for name in expected_icons:
                source_bytes = (repo_root / "mypeople/tray_ui/icons" / name).read_bytes()
                for target in (
                    release / "mypeople/tray_ui/icons" / name,
                    release
                    / ".agents/skills/mypeople/scripts/client/mypeople/tray_ui/icons"
                    / name,
                ):
                    self.assertTrue(target.exists(), str(target))
                    self.assertEqual(target.read_bytes(), source_bytes, str(target))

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
            client.tray.put(("ui", "ready"))
            first, restored = run()
            self.assertEqual(first, restored)
            self.assertTrue(restored["online"])
            self.assertEqual(restored["mode"], "仅异常")
            self.assertEqual(restored["threads"][0][0]["state"], "failed")
            self.assertNotIn("notice", restored)
            client.contacts.assert_not_called()
            for event in ("show", "ready", "hide", "show"):
                client.tray.put(("ui", event))
            with patch("mypeople.tray.threading.Thread"):
                self.assertEqual([p["openCount"] for p in run()], [1, 1, 2])

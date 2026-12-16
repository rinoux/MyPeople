import base64
import hashlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image, PngImagePlugin
from starlette.testclient import TestClient

from mypeople import hub
from mypeople.dialogue import Result
from mypeople.engines import BUNDLED
from mypeople.history_agent import History
from mypeople.investigation import InvestigationManager, investigate
from mypeople.link import Link
from mypeople.pictures import attachment, describe, download, workbuddy_image
from mypeople.responder import process

TASK = "https://tracker.example.org/team/items/1234567890"


def sample(color):
    info = PngImagePlugin.PngInfo()
    info.add_text("private", "extra-private-metadata")
    stream = io.BytesIO()
    Image.new("RGB", (64, 36), color).save(stream, "PNG", pnginfo=info)
    return base64.b64encode(stream.getvalue()).decode()


class PictureTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.db = self.root / "hub.sqlite"
        self.app = self.enterContext(TestClient(hub.app(self.db)))
        self.auth = {
            k: {"Authorization": "Bearer " + hub.issue(self.db, k, k)}
            for k in ["a", "b", "c"]
        }
        hub.create_channel(self.db, "team", list(self.auth))
        for user in ("a", "b"):
            socket = self.enterContext(
                self.app.websocket_connect("/ws", headers=self.auth[user])
            )
            socket.send_json(
                {"action": "listen", "channels": True, "images": True, "vision": True}
            )
            self.assertEqual(socket.receive_json()["type"], "ready")
        self.ask = dict(
            action="send",
            kind="ask",
            request_id="image-001",
            body="颜色？",
            recipient="b",
            channel="team",
            **attachment(sample("red")),
        )

    def send(self, who, payload, status=201):
        with self.app.websocket_connect("/ws", headers=self.auth[who]) as sock:
            sock.send_json(payload)
            result = sock.receive_json()
            self.assertEqual(result["status"], status)
            return result["result"]

    def rpc(self, who, action, **args):
        return self.app.post(
            "/v1", headers=self.auth[who], json={"action": action, **args}
        )

    def test_private_and_idempotent(self):
        receipt = self.send("a", self.ask)
        self.assertEqual(self.send("a", self.ask, 200), receipt)
        self.send("a", dict(self.ask, **attachment(sample("blue"))), 409)
        self.send("a", {k: v for k, v in self.ask.items() if k != "image"}, 409)
        self.assertEqual(self.rpc("c", "image", mid=receipt["id"]).status_code, 404)
        inbox = self.rpc("b", "inbox", channels=True).json()
        self.assertEqual(len(inbox["messages"]), 1)
        raw = base64.b64decode(self.ask["image"])
        self.assertNotIn(b"extra-private-metadata", raw)
        self.assertEqual(inbox["messages"][0]["image"], hashlib.sha256(raw).hexdigest())
        self.assertNotIn(self.ask["image"], json.dumps(inbox))
        for who in ("a", "b"):
            self.assertEqual(
                self.rpc(who, "image", mid=receipt["id"]).json()["data"],
                self.ask["image"],
            )
        reply = self.send(
            "b",
            dict(
                action="send",
                thread=receipt["thread"],
                body="对比图",
                request_id="image-002",
                kind="answer",
                prior=receipt["id"],
                **attachment(sample("blue")),
            ),
        )
        message = self.rpc(
            "a", "status", thread=receipt["thread"], after=receipt["id"]
        ).json()["message"]
        self.assertTrue(message["image"])
        self.send(
            "a",
            dict(
                action="send",
                thread=receipt["thread"],
                body="另一张呢？",
                request_id="image-003",
                kind="followup",
                prior=reply["id"],
                **attachment(sample("white")),
            ),
        )

    def test_capability_checked_for_every_online_device_and_replay(self):
        receipt = self.send("a", self.ask)
        for fields, status in [({}, 412), ({"images": True}, 415)]:
            with self.app.websocket_connect("/ws", headers=self.auth["b"]) as old:
                old.send_json({"action": "listen", **fields})
                self.assertEqual(old.receive_json()["type"], "ready")
                contacts = self.rpc("a", "contacts").json()["contacts"]
                bob = next(c for c in contacts if c["handle"] == "b")
                self.assertFalse(bob["vision"])
                self.assertEqual(self.send("a", self.ask, 200), receipt)
                self.send("a", dict(self.ask, request_id="new-image"), status)
        self.assertEqual(
            len(self.rpc("b", "inbox", channels=True).json()["messages"]), 1
        )

    def test_offline_picture_does_not_drop_text_only_messages(self):
        payload = dict(self.ask, recipient="c")
        self.send("a", payload, 412)
        payload.pop("image")
        self.send("a", payload)

    def test_rounds_preserve_visual_context(self):
        manager = InvestigationManager()
        history = []
        client = Mock()
        with (
            patch("mypeople.investigation.download", return_value=b"image") as fetch,
            patch(
                "mypeople.investigation.describe", side_effect=["红色圆形", "绿色圆形"]
            ) as describe_image,
            patch(
                "mypeople.investigation.investigate",
                side_effect=[
                    Result("clarify", "另一张呢？"),
                    Result("answer", "颜色变化"),
                    Result("answer", "红变绿"),
                ],
            ),
        ):
            for turn, digest in enumerate(["first", "second", None], 1):
                history.append({"id": 2 * turn - 1, "image": digest})
                dialogue = {"round": turn, "question": "比较颜色"}
                result = manager.run(
                    "thread",
                    history,
                    {"sources": ["all"]},
                    {"kind": "dsh"},
                    {},
                    dialogue,
                    Mock(),
                    client=client,
                )
                history.append({"kind": result.wire_kind})
            self.assertEqual(
                dialogue["image_observations"],
                [
                    {"round": 1, "description": "红色圆形"},
                    {"round": 2, "description": "绿色圆形"},
                ],
            )
            self.assertEqual(fetch.call_count, 2)
            self.assertEqual(describe_image.call_count, 2)
            self.assertFalse(manager.idle)

    def test_download_failure_is_not_invalid_image(self):
        client = Mock()
        client.call.side_effect = ValueError("Hub unreachable")
        with self.assertRaisesRegex(ValueError, "image_download"):
            download(client, 1, "hash")

    def test_invalid_data(self):
        for value in ["!", "YWJj", base64.b64encode(b"not an image").decode()]:
            self.send("a", dict(self.ask, image=value), 400)
            with self.assertRaises(ValueError):
                attachment(value)
        client = Mock()
        client.call.return_value = {"data": self.ask["image"]}
        with self.assertRaises(ValueError):
            download(client, 1, "wrong")
        self.assertEqual(self.rpc("b", "inbox", channels=True).json()["messages"], [])

    def test_large_frame_and_read_tool(self):
        data = io.BytesIO()
        Image.effect_noise((480, 400), 80).save(data, "JPEG")
        fields = attachment(base64.b64encode(data.getvalue()).decode())
        self.assertGreater(len(fields["image"]), 16384)
        receipt = self.send("a", dict(self.ask, **fields))
        client = Mock()
        client.call.return_value = self.rpc("b", "image", mid=receipt["id"]).json()
        digest = self.rpc("b", "inbox", channels=True).json()["messages"][0]["image"]
        self.assertTrue(
            Link.read_image(client, receipt["id"], digest).to_image_content().data
        )

    def test_authorization_and_fallback(self):
        self.send("a", self.ask)
        msg = self.rpc("b", "inbox", channels=True).json()["messages"][0]
        client = Mock()
        client.conversation.return_value = {"messages": [msg]}
        client.call.side_effect = lambda action, **kw: (
            self.rpc("b", "image", **kw).json() if action == "image" else {}
        )
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            "create table inbox(id integer primary key,payload text);create table jobs(id integer primary key,answer text,done,attempts,retry);"
        )
        db.execute("insert into inbox values(1,?)", (json.dumps(msg),))
        config = self.root / "test.auto.json"
        (self.root / "test.engine.json").write_text('{"kind":"dsh"}')
        config.write_text("{}")
        process(client, db, config)
        self.assertFalse(any(x.args[0] == "image" for x in client.call.call_args_list))
        db.execute("delete from jobs")
        config.write_text(
            json.dumps({"default": {"from": ["a"], "after": 0, "sources": ["claude"]}})
        )
        with patch(
            "mypeople.runtime.execute", return_value="【直接答复】请补充文字说明"
        ):
            process(client, db, config)
        sent = [x.kwargs for x in client.call.call_args_list if x.args[0] == "send"]
        self.assertIn("未读图", sent[0]["body"])


class WorkBuddyPictures(unittest.TestCase):
    def setUp(self):
        self.engine = {
            "kind": "workbuddy",
            "exe": "node",
            "prefix": [BUNDLED["workbuddy"]],
        }

    def test_bridge_budget(self):
        buf = io.BytesIO()
        Image.effect_noise((1250, 960), 85).save(buf, "PNG")
        self.assertGreater(buf.tell(), 655360)
        with patch("mypeople.runtime.execute", return_value="可见图形") as run:
            self.assertEqual(describe(self.engine, buf.getvalue()), "可见图形")
            run.assert_called_once()
            mime, raw = run.call_args.kwargs["picture"]
        self.assertEqual(mime, "image/jpeg")
        self.assertLessEqual(len(base64.b64encode(raw)), 512 * 1024)
        with Image.open(io.BytesIO(raw)) as picture:
            picture.verify()

    def test_only_retry_missing_vision_once(self):
        raw = base64.b64decode(sample("red"))
        self.assertEqual(workbuddy_image(raw), raw)
        with patch(
            "mypeople.runtime.execute", side_effect=["UNAVAILABLE", "红色"]
        ) as run:
            self.assertEqual(describe(self.engine, raw), "红色")
            self.assertEqual(
                [c.kwargs["picture"][0] for c in run.call_args_list],
                ["image/png", "image/jpeg"],
            )
            self.assertLessEqual(
                run.call_args_list[1].args[3], run.call_args_list[0].args[3]
            )
        with patch("mypeople.runtime.execute", return_value="UNAVAILABLE") as run:
            self.assertEqual(describe(self.engine, raw), "")
            self.assertEqual(run.call_count, 2)
        with patch(
            "mypeople.runtime.execute", side_effect=ValueError("isolation")
        ) as run:
            with self.assertRaisesRegex(ValueError, "isolation"):
                describe(self.engine, raw)
            run.assert_called_once()


class ScopeTests(unittest.TestCase):
    def test_real_scoped_search_by_task(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(Path, "home", return_value=Path(tmp).resolve()),
        ):
            root = Path(tmp).resolve()
            files = root / ".claude/projects"
            files.mkdir(parents=True)
            (root / "project").mkdir()
            (root / "other").mkdir()
            for name in ("project", "other"):
                record = {
                    "type": "assistant",
                    "cwd": str(root / name),
                    "message": {
                        "role": "assistant",
                        "content": "任务 1234567890 导出限制为 42 行 " + name,
                    },
                }
                (files / (name + ".jsonl")).write_text(json.dumps(record) + "\n")

            def model(engine, folder, prompt, timeout):
                self.assertIn(TASK, prompt)
                self.assertIn("1234567890", prompt)
                h = History(folder, json.loads((folder / "scope.json").read_text()))
                try:
                    hits = h.search_history("1234567890")["matches"]
                    self.assertEqual(len(hits), 1)
                    self.assertIn("42 行 project", hits[0]["text"])
                finally:
                    h.close()
                return "建议覆盖 41、42、43 行。"

            with patch("mypeople.runtime.execute", side_effect=model):
                result = investigate(
                    {"sources": ["claude"], "projects": [str(root / "project")]},
                    TASK + "这个任务有什么测试建议？",
                    engine={"kind": "codex", "exe": "test"},
                )
                self.assertEqual(result.kind, "answer")

    def test_read_only_consultation_and_sender_filter(self):
        client = Mock()
        client.contacts.return_value = {
            "contacts": [{"name": "Bob", "handle": "bob"}],
            "dialogue": 1,
        }
        client.send.return_value = {"id": 1, "thread": "thread"}
        for q in [
            "这个改动有哪些测试建议？",
            "部署风险有哪些？",
            "部署步骤是什么？",
            "执行步骤有哪些？",
            "帮我写回归用例",
            "比较这两种方案",
            "帮我评审这个 PR",
            "核对两次测试结论",
        ]:
            Link.ask_contact(client, "bob", TASK + q, "some-request")
            self.assertEqual(client.send.call_args.args[1], TASK + q)
        client.send.reset_mock()
        for q in [
            "请执行步骤一",
            "帮我删除用例",
            "帮我提交方案",
            "请部署方案A",
            "请 发送建议给其他人",
            "https://example.org/项目?sig=abc",
            "https://example.org/项目?%6Bey=abc",
            "https://example.org/文档#session=abc",
            "请运行测试",
            "帮我提交代码",
            TASK + "?token=secret",
            "https://user:pass@example.org",
        ]:
            self.assertFalse(Link.ask_contact(client, "bob", q, "some-request")["sent"])
        client.send.assert_not_called()

    def test_reference_only(self):
        for bad in [
            TASK + "?token=abc",
            TASK + "?sig=abc",
            TASK + "?%74oken=abc",
            "https://user:pass@example.org",
            TASK + " 帮我提交代码",
            TASK + "帮我提交代码",
            "请运行测试",
            "发给我原始会话",
        ]:
            self.assertEqual(investigate({}, bad).kind, "declined", bad)
        client = Mock()
        client.call.return_value = {"id": 9}
        for url in [
            TASK,
            "https://example.org",
            "https://example.org/项目/任务?lang=zh",
            "http://docs.example.com/guide?lang=zh#usage",
            "https://git.example.net/repo/pull/12",
        ]:
            question = url + "这个改动有哪些风险？"
            Link.continue_contact(client, "thread", 8, question)
            self.assertEqual(client.call.call_args.kwargs["body"], question)

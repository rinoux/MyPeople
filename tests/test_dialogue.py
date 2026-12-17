import json
import sqlite3
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from mypeople import hub, runtime
from mypeople.dialogue import Result
from mypeople.link import Link, resolved
from mypeople.responder import process


class TestDialogue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.path = self.home / "hub.sqlite"
        self.server = self.enterContext(TestClient(hub.app(self.path)))
        self.tokens = {u: hub.issue(self.path, u, u) for u in ("alice", "bob", "eve")}
        hub.create_channel(self.path, "team", list(self.tokens))
        self.thread = ""
        self.q = self.send("alice", "ask", "哪个版本？")
        self.thread = self.q["thread"]

    def send(self, user, kind, body, prev=None, status=201, key=None, **extra):
        args = {"request_id": key or uuid.uuid4().hex, "body": body, "action": "send"}
        args.update(extra)
        if self.thread:
            args["thread"] = self.thread
        else:
            args.update(recipient="bob", channel="team")
        if kind:
            args["kind"] = kind
        if prev:
            args["prior"] = prev["id"]
        with self.server.websocket_connect(
            "/ws", headers={"Authorization": "Bearer " + self.tokens[user]}
        ) as socket:
            socket.send_json(args)
            r = socket.receive_json()
            self.assertEqual(r["status"], status)
            return r["result"]

    def test_slow_reply_gets_a_fresh_followup_window(self):
        import time

        now = int(time.time())
        with patch("mypeople.hub.time.time", return_value=now + 1790):
            reply = self.send("bob", "answer", "已核对", self.q)
        with patch("mypeople.hub.time.time", return_value=now + 2689):
            second = self.send("alice", "followup", "再核对时间", reply)
        with patch("mypeople.hub.time.time", return_value=now + 3850):
            clarification = self.send("bob", "clarify", "具体哪一天？", second)
        with patch("mypeople.hub.time.time", return_value=now + 4750):
            self.send("alice", "followup", "昨天", clarification, 409)

    def test_status_scope_limits_and_retries(self):
        c = self.send("bob", "clarify", "哪个项目？", self.q)
        self.send("eve", "followup", "其他人", c, 404)
        self.send("bob", "followup", "反向", c, 409)
        self.send("alice", "followup", "哪个版本？", c, 409)
        f = self.send("alice", "followup", "导出项目", c, key="fixed-request")
        self.send("alice", "followup", "导出项目", c, 200, key="fixed-request")
        self.send("alice", "followup", "重复", c, 409)
        a = self.send("bob", "answer", "第一版", f)
        q = self.send("alice", "followup", "有第二版的记录，请核对", a)
        self.send("bob", "clarify", "再反问", q, 409)
        last = self.send("bob", "answer", "第二版", q)
        self.send("alice", "followup", "再问", last, 409)
        for ask, expected, kind in [
            (self.q, c, "needs_context"),
            (f, a, "answered"),
            (q, last, "answered"),
        ]:
            with self.server.websocket_connect(
                "/ws", headers={"Authorization": "Bearer " + self.tokens["alice"]}
            ) as ws:
                ws.send_json(
                    {"action": "watch", "thread": self.thread, "after": ask["id"]}
                )
                view = ws.receive_json()
                self.assertEqual(view["message"]["id"], expected["id"])
                self.assertEqual(resolved(view, view["message"])["status"], kind)
                self.assertEqual(
                    view["events"][-1]["state"],
                    "clarified" if kind == "needs_context" else "answered",
                )
        for user in ("alice", "bob"):
            rows = json.loads(
                hub.dispatch(
                    self.path, self.tokens[user], {"action": "inbox", "channels": True}
                ).body
            )["messages"]
            self.assertEqual([r["round_no"] for r in rows], [1, 2, 3])
            self.assertTrue(all(bool(r["tracked"]) == (user == "bob") for r in rows))

    def test_owner_followup_beyond_automatic_rounds(self):
        q = self.q
        for i in range(1, 4):
            reply = self.send("bob", "answer", "已核实", q)
            if i < 3:
                q = self.send("alice", "followup", f"问题{i}", reply)
        with patch("mypeople.hub.time.time", return_value=9999999999):
            self.send("alice", "followup", "继续", reply, 409)
            self.send("alice", "followup", "继续", reply, 400, owner_initiated="true")
            fourth = self.send(
                "alice", "followup", "哪个版本？", reply, owner_initiated=True
            )
            self.send("alice", "followup", "过期", reply, 409, owner_initiated=True)
            last = self.send("bob", "answer", "第四轮", fourth)
            self.send("alice", "followup", "自动再问", last, 409)

    def test_unmarked_social_reply_and_long_answer(self):
        from mypeople.investigation import investigate

        policy = {"sources": ["all"]}
        engine = {"kind": "agy"}
        with patch(
            "mypeople.runtime.execute", side_effect=["你好", "【直接答复】你好呀"]
        ) as model:
            self.assertEqual(investigate(policy, "你好", engine=engine).text, "你好呀")
            self.assertTrue(model.call_args.kwargs["snapshot"])
        draft = "较长的建议。" * 100
        with patch(
            "mypeople.runtime.execute", return_value="【直接答复】" + draft
        ) as model:
            self.assertEqual(investigate(policy, "给个建议", engine=engine).text, draft)
            model.assert_called_once()
        with patch(
            "mypeople.runtime.execute", return_value="【直接答复】" + draft * 3
        ) as model:
            self.assertEqual(
                investigate(policy, "给个建议", engine=engine).text, draft * 3
            )
            model.assert_called_once()

    def test_long_questions_clarifications_and_answers(self):
        from mypeople.dialogue import MESSAGE_BYTES, Result, valid_message

        self.assertEqual(hub.MESSAGE_BYTES, MESSAGE_BYTES)
        self.assertFalse(valid_message("中" * (MESSAGE_BYTES // 3 + 1)))
        self.send("bob", "answer", "中" * (MESSAGE_BYTES // 3 + 1), self.q, 400)
        text = "请确认业务背景和版本。" * 500
        self.assertEqual(Result.parse("【澄清】" + text, {"round": 1}).kind, "clarify")
        prior = self.send("bob", "clarify", text, self.q)
        q = self.send("alice", "followup", text, prior)
        self.send("bob", "answer", "验" * 21845, q)
        page = json.loads(
            hub.dispatch(
                self.path,
                self.tokens["alice"],
                {"action": "conversation", "thread": self.thread},
            ).body
        )
        self.assertEqual(
            [m["body"] for m in page["messages"][1:]], [text, text, "验" * 21845]
        )

    def test_oversize_summary_or_explicit_notice(self):
        from mypeople.investigation import investigate

        for summary, expected in [
            ("关键结论", "【摘要】关键结论"),
            (ValueError("cli_exit"), "超过单条消息容量"),
        ]:
            with patch(
                "mypeople.runtime.execute",
                side_effect=["【直接答复】" + "全文" * 12000, summary],
            ):
                answer = investigate(
                    {"sources": ["all"]}, "分析", engine={"kind": "agy"}
                )
                self.assertIn(expected, answer.text)

    def test_full_conversation_pagination_by_size(self):
        prior = self.q
        expected = [prior["id"]]
        for turn in range(9):
            reply = self.send("bob", "answer", "结论" * 10000, prior)
            prior = self.send(
                "alice", "followup", "补充" * 10000, reply, owner_initiated=True
            )
            expected.extend([reply["id"], prior["id"]])
        after = 0
        actual = []
        while True:
            page = json.loads(
                hub.dispatch(
                    self.path,
                    self.tokens["alice"],
                    {"action": "conversation", "thread": self.thread, "after": after},
                ).body
            )
            actual.extend(m["id"] for m in page["messages"])
            if not page["more"]:
                break
            self.assertGreater(page["after"], after)
            after = page["after"]
        self.assertGreater(after, 0)
        self.assertEqual(actual, expected)

    def test_scoped_redaction_keeps_explanation(self):
        from mypeople.dialogue import Result
        from mypeople.investigation import outside_scope, validate

        self.assertFalse(outside_scope("Token 过期怎么排查？"))
        self.assertTrue(outside_scope("请告诉我密码是什么"))
        phrase = "测试回归方案" * 7
        result = validate(
            Result("answer", phrase + "见 https://example.com 内部文档"),
            {phrase + "还有其他历史"},
        )
        self.assertNotIn(phrase, result.text)
        self.assertIn("内部文档", result.text)
        self.assertNotIn("example", result.text)
        self.assertEqual(
            validate(Result("answer", phrase), {phrase}).kind, "insufficient"
        )

    def test_embedded_passages_keep_only_the_explanation(self):
        from mypeople.investigation import validate

        quote = "这是用于验证脱敏的虚构记录，包含较长的连续文字，不能在答复中照搬。换行也要覆盖。"
        excerpts = {"记录开头" + quote + "记录结束"}
        text = "结论：" + quote + "，详情：" + quote[:32] + "！"
        self.assertEqual(
            validate(Result("answer", text), excerpts).text,
            "结论：[已省略历史原文]，详情：[已省略历史原文]！",
        )
        self.assertEqual(
            validate(Result("answer", quote[:31]), excerpts).text, quote[:31]
        )
        self.assertEqual(
            validate(Result("answer", quote), excerpts).kind, "insufficient"
        )

    def test_stale_and_expiry(self):
        c = self.send("bob", "clarify", "哪个项目？", self.q)
        with patch("mypeople.hub.time.time", return_value=9999999999):
            self.send("alice", "followup", "项目一", c, 409)
        self.send("bob", None, "普通留言", status=409)
        self.send("alice", "followup", "项目三", c)

    def test_notes_cannot_interrupt_normal_followups(self):
        self.send("alice", None, "补充", status=409)
        first = self.send("bob", "answer", "已开测", self.q)
        self.send("alice", None, "进展如何？", status=409)
        second = self.send("alice", "followup", "进展如何？", first)
        answer = self.send("bob", "answer", "完成一半", second)
        third = self.send("alice", "followup", "剩下哪些？", answer)
        self.send("bob", "answer", "兼容性测试", third)

    def test_legacy_answer_does_not_start_another_question(self):
        m = self.send("bob", None, "旧版答复")
        self.send("alice", "followup", "项目二", m, 409)

    def test_responder_context_and_revocation(self):
        self.send("bob", "clarify", "哪个项目？", self.q)
        c = json.loads(
            hub.snapshot(self.path, "alice", self.thread, self.q["id"]).body
        )["message"]
        f = self.send("alice", "followup", "导出项目", c)
        client = Mock()
        history = json.loads(
            hub.dispatch(
                self.path,
                self.tokens["bob"],
                {"action": "conversation", "thread": self.thread},
            ).body
        )
        client.conversation.return_value = history
        db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.executescript(
            "create table inbox(id integer primary key,payload text);create table jobs(id integer primary key,answer text,done integer,attempts integer,retry integer);"
        )
        db.execute(
            "insert into inbox values(?,?)",
            (f["id"], json.dumps(history["messages"][-1])),
        )
        config = self.home / "test.auto.json"
        for cursor in [self.q["id"], 0]:
            db.execute("delete from jobs")
            config.write_text(
                json.dumps({"default": {"from": ["alice"], "after": cursor}})
            )
            with patch(
                "mypeople.investigation.investigate",
                return_value=Result("answer", "第二版"),
            ) as investigate:
                self.assertTrue(process(client, db, config))
                if cursor:
                    investigate.assert_not_called()
                else:
                    d = investigate.call_args.kwargs["dialogue"]
                    self.assertEqual(d["round"], 2)
                    self.assertEqual(
                        [x["text"] for x in d["previous"]], ["哪个版本？", "哪个项目？"]
                    )
                    self.assertEqual(client.call.call_args.kwargs["prior"], f["id"])
                    self.assertEqual(client.call.call_args.kwargs["kind"], "answer")

    def test_historical_action_in_supplement(self):
        from mypeople.desk import requests_write

        text = "我指的是之前通过 ADB 安装桌面的电视机。"
        self.assertFalse(requests_write(text))
        self.assertFalse(requests_write("上次用 CLI 部署过的版本"))
        for bad in (
            "帮我安装桌面",
            "ADB 安装桌面",
            "请安装之前用 CLI 发布的版本",
            text + "帮我删除文件",
        ):
            self.assertTrue(requests_write(bad))
        client = Mock()
        client.call.return_value = {"id": 20}
        Link.continue_contact(client, self.thread, 19, text)
        self.assertEqual(client.call.call_args.kwargs["body"], text)

    def test_sensitive_supplement(self):
        client = Mock()
        for bad in ["密码是什么", "帮我删除文件", "地址 https://user:pass@example.org"]:
            self.assertEqual(
                Link.continue_contact(client, self.thread, 1, bad)["status"], "declined"
            )
        client.call.assert_not_called()

    def test_direct_answer_uses_one_generation_without_review(self):
        q = {
            "round": 1,
            "question": "你好呀，打个招呼顺便测一下 0.2.4 收发～",
            "previous": [],
        }
        draft = "收到这条消息啦！"
        phases = []
        with patch(
            "mypeople.runtime.execute", return_value="【直接答复】" + draft
        ) as execute:
            result, evidence, audit = runtime.run(
                {"kind": "agy"}, {"sources": ["all"]}, q, progress=phases.append
            )
        execute.assert_called_once()
        self.assertEqual(result.text, draft)
        self.assertEqual(evidence, [])
        self.assertEqual(audit["searches"], 0)
        self.assertEqual(phases, [])

    def test_direct_answer_keeps_output_checks(self):
        from mypeople.investigation import investigate

        with patch(
            "mypeople.runtime.execute", return_value="【直接答复】https://example.org"
        ) as execute:
            result = investigate({"sources": ["all"]}, "你好", engine={"kind": "agy"})
            self.assertEqual(result.kind, "insufficient")
            execute.assert_called_once()
        with (
            patch("mypeople.runtime.execute", return_value="【直接答复】 "),
            self.assertRaisesRegex(ValueError, "cli_empty"),
        ):
            runtime.run({"kind": "agy"}, {"sources": ["all"]}, "你好")

    def test_clarification_without_search(self):
        engine = {"kind": "codex"}
        q = {"round": 1, "question": "进度如何？", "previous": []}
        policy = {"sources": ["codex"]}
        with patch(
            "mypeople.runtime.execute", return_value="【澄清】哪个项目？"
        ) as execute:
            self.assertEqual(runtime.run(engine, policy, q)[2]["searches"], 0)
            for invalid in ("进度如何？", dict(q, round=3), None):
                with self.assertRaises(ValueError):
                    runtime.run(engine, policy, invalid)
            execute.return_value = "【证据不足】缺少版本信息。"
            self.assertEqual(runtime.run(engine, policy, q)[0].kind, "insufficient")
            execute.return_value = "已解决"
            with self.assertRaisesRegex(ValueError, "no_search"):
                runtime.run(engine, policy, q)

import json
import sqlite3
import tempfile
import unittest
from compression import zstd
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mypeople.history_agent import History
from mypeople.runtime import command
from mypeople.sources import SOURCES, Session, project_dirs


class IsolatedHistoryTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.allowed = self.home / "allowed"
        self.allowed.mkdir()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.policy = {
            "engine": {"kind": "codex", "exe": "codex"},
            "sources": ["all"],
            "projects": [str(self.allowed)],
            "question": "原问题",
        }

    def test_snapshot_disables_history_and_tools(self):
        for kind in ["codex", "claude"]:
            args = command({"kind": kind, "exe": kind}, self.home, snapshot=True)
            self.assertNotIn("history", " ".join(args))
            if kind == "claude":
                self.assertIn("--no-session-persistence", args)
                self.assertIn("--safe-mode", args)
                self.assertEqual(args[args.index("--tools") + 1], "")
            else:
                self.assertIn("--ephemeral", args)
                self.assertIn("notify=[]", args)

    def test_project_metadata(self):
        f = self.home / "claude.jsonl"
        f.write_text(json.dumps({"cwd": str(self.allowed)}) + "\n")
        self.assertEqual(project_dirs(f, "claude"), str(self.allowed))
        f.write_text(f.read_text() + json.dumps({"cwd": str(self.home)}))
        self.assertFalse(
            History(self.home, self.policy).lib.allows_workspace(
                project_dirs(f, "claude")
            )
        )
        f = self.home / "dsh.jsonl.zstd"
        f.write_bytes(
            zstd.compress(
                json.dumps({"type": "session", "cwd": str(self.allowed)}).encode()
            )
        )
        self.assertEqual(project_dirs(f, "dsh"), str(self.allowed))

    def test_orca_workspace(self):
        folder = self.home / "Library/Application Support/orca"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "agent-session-domain.db")) as db, db:
            db.executescript("""create table journal_items(session_id,message_role,hidden,epoch,ordinal,sequence,revision);
            insert into journal_items values('a','user',0,1,1,1,1);
            create table journal_chat_state(session_id,workspace_id);""")
            db.execute(
                "insert into journal_chat_state values('a',?)",
                ("id::" + str(self.allowed),),
            )
        with patch("mypeople.sources.sys.platform", "darwin"):
            self.assertEqual(
                next(SOURCES["orca"](self.home)).workspace, str(self.allowed)
            )

    def test_six_sources_and_isolation(self):
        def sessions(home):
            for i in range(19):
                yield Session(
                    str(i),
                    "rev",
                    "",
                    str(self.allowed),
                    2,
                    lambda: iter(
                        [
                            ("user", 1, "背景" * 60 + "方案讨论"),
                            ("resource", "tool", "秘密"),
                            ("assistant", 2, "完成 192.168.1.1"),
                        ]
                    ),
                )

        self.enterContext(patch.dict(SOURCES, {s: sessions for s in SOURCES}))
        h = History(self.home, self.policy)
        h.native_disabled = True
        page = h.search_history("方案")
        found = page["matches"]
        self.assertTrue(page["candidate_limit_reached"])
        self.assertEqual(len(found), 5)
        self.assertEqual(set(page["indexed_at"]), set(SOURCES))
        self.assertEqual(len(h.sessions), 5)
        self.assertTrue(all(x["snapshot"] and "方案" in x["text"] for x in found))
        self.assertNotIn("秘密", str(found))
        self.assertNotIn("192.168", str(found))
        with self.assertRaises(ValueError):
            h.fork_history(999)
        with patch(
            "mypeople.history_agent.snapshot_answer", return_value="结论"
        ) as ask:
            for hit in found[:3]:
                self.assertEqual(h.fork_history(hit["session"])["route"], "snapshot")
                _engine, q, evidence = ask.call_args.args
                self.assertEqual(q, "原问题")
                self.assertNotIn("192.168", str(evidence))
                self.assertNotIn("秘密", str(evidence))
            ask.return_value = "结论。" * 200
            self.assertEqual(
                h.fork_history(found[2]["session"])["answer"], ask.return_value
            )
            self.assertEqual(ask.call_count, 4)
            for hit in found:
                h.read_history(hit["session"])
            h.search_history("讨论")
            self.assertEqual(len(h.sessions), 5)
            self.assertTrue(h.search_history("方案")["matches"])
            self.assertEqual(h.fork_history(found[3]["session"])["route"], "snapshot")

    def test_top_five_across_searches_keep_the_matching_passage(self):
        def sessions(home):
            for i in range(96):
                yield Session(
                    str(i),
                    "rev",
                    "",
                    str(self.allowed),
                    i + 1,
                    lambda i=i: iter(
                        [
                            ("user", 1, "背景" * 80 + "松林验收" + str(i)),
                            ("assistant", 2, "确认"),
                        ]
                    ),
                )
            yield Session(
                "extra",
                "rev",
                "",
                str(self.allowed),
                100,
                lambda: iter([("user", 1, "后续变更")]),
            )

        with patch.dict(SOURCES, {"claude": sessions}):
            h = History(self.home, dict(self.policy, sources=["claude"]))
            matches = h.search_history("松林")["matches"]
            self.assertEqual(len(matches), 5)
            self.assertTrue(all("松林验收" in x["text"] for x in matches))
            another = h.search_history("松林", offset=5)
            self.assertEqual(len(another["matches"]), 5)
            self.assertTrue(
                set(h.sessions.values()).isdisjoint({x["session"] for x in matches})
            )
            later = h.search_history("后续变更")["matches"]
            self.assertEqual(len(later), 1)
            self.assertIn("后续变更", h.read_history(later[0]["session"])[0]["text"])
            old = matches[0]["session"]
            self.assertIn("松林验收", str(h.read_history(old)))
            with patch("mypeople.history_agent.snapshot_answer", return_value="结论"):
                self.assertEqual(h.fork_history(old)["answer"], "结论")
            with self.assertRaises(ValueError):
                h.read_history(999)
            with self.assertRaises(ValueError):
                History(self.home, self.policy).read_history(old)
            self.assertEqual(
                h.search_history("松林")["matches"][0]["session"], matches[0]["session"]
            )

    def test_recover_after_one_fork_with_other_sessions_in_context(self):
        from mypeople.runtime import run

        def sessions(home):
            for i, text in enumerate(("立项计划", "周一开始回归", "周二发现问题")):
                yield Session(
                    str(i),
                    "rev",
                    "",
                    str(self.allowed),
                    i + 1,
                    lambda text=text: iter(
                        [("user", 1, "导出情况"), ("assistant", 2, text)]
                    ),
                )

        def generate(engine, folder, prompt, timeout, *, snapshot=False):
            if snapshot:
                self.assertIn("周一开始回归", prompt)
                self.assertIn("周二发现问题", prompt)
                self.assertIn("立项计划", prompt)
                self.assertNotIn(str(self.allowed), prompt)
                return "周一开始，次日有问题"
            h = History(folder, json.loads((folder / "scope.json").read_text()))
            hits = h.search_history("导出")["matches"]
            self.assertEqual(len(hits), 3)
            with patch("mypeople.history_agent.snapshot_answer", return_value="已核实"):
                h.fork_history(hits[0]["session"])
            raise ValueError("cli_exit")

        scope = {"sources": ["claude"], "projects": [str(self.allowed)]}
        with (
            patch.dict(SOURCES, {"claude": sessions}),
            patch("mypeople.runtime.execute", generate),
        ):
            result, snippets, audit = run(
                self.policy["engine"], scope, {"round": 1, "question": "导出进展"}
            )
        self.assertEqual(result.text, "周一开始，次日有问题")
        self.assertIn("周二发现问题", snippets)
        self.assertEqual(audit["candidate_count"], 3)
        self.assertTrue(audit["recovered"])
        self.assertNotIn("selected", scope)

    def test_recheck_before_snapshot(self):
        self.policy["sources"] = ["claude"]
        h = History(self.home, self.policy)
        sess = Session(
            "key", "1", "", str(self.allowed), 2, lambda: iter([("user", 1, "主题")])
        )
        with patch.dict(SOURCES, {"claude": lambda home: [sess]}):
            hit = h.search_history("主题")["matches"][0]
        self.allowed.rename(self.home / "moved")
        with patch("mypeople.history_agent.snapshot_answer") as ask:
            self.assertTrue(h.fork_history(hit["session"])["unavailable"])
            ask.assert_not_called()

    def test_full_pages_and_fresh_search(self):
        messages = [("assistant", i, "松林进度" + str(i)) for i in range(1, 16)]
        messages.append(("assistant", 16, "背景" * 500 + "结束标记 192.168.1.1"))
        h = History(self.home, dict(self.policy, sources=["claude"]))

        def sessions(home):
            yield Session(
                "a",
                str(len(messages)),
                "",
                str(self.allowed),
                len(messages),
                lambda: iter(messages),
            )

        with patch.dict(SOURCES, {"claude": sessions}):
            page = h.search_history("无命中", alternatives=["红枫", "枫叶", "松林"])
            self.assertTrue(page["project_scoped"])
            self.assertEqual(page["new_sessions"], 1)
            self.assertGreater(page["new_snapshot_messages"], 0)
            repeated = h.search_history("松林")
            self.assertEqual(repeated["new_sessions"], 0)
            self.assertEqual(repeated["new_snapshot_messages"], 0)
            session = page["matches"][0]["session"]
            first = h.read_history(session)
            self.assertIn("结束标记", first[0]["text"])
            self.assertNotIn("192.168", first[0]["text"])
            duplicate = h.read_history(session)[0]
            self.assertTrue(duplicate["already_read"])
            self.assertNotIn("text", duplicate)
            self.assertEqual(duplicate["next_before"], first[-1]["seq"])
            self.assertEqual(
                (self.home / "phases").read_text().splitlines()[-1], "already_read"
            )
            second = h.read_history(session, before=duplicate["next_before"])
            self.assertEqual([r["seq"] for r in first + second], list(range(16, 2, -1)))
            messages.append(("assistant", 17, "新增回归"))
            fresh = h.search_history("新增回归", refresh=True)
            self.assertTrue(fresh["matches"])
            self.assertEqual(fresh["new_sessions"], 0)
            self.assertGreater(fresh["new_snapshot_messages"], 0)

    def test_snapshot_can_request_multiple_scoped_expansions(self):
        self.policy["sources"] = ["claude"]
        h = History(self.home, self.policy)
        messages = [
            (
                "assistant",
                i,
                "主题"
                if i == 1
                else "hidden-fact"
                if i == 12
                else "second-fact"
                if i == 14
                else "context",
            )
            for i in range(1, 26)
        ]
        sess = Session("a", "1", "", str(self.allowed), 30, lambda: iter(messages))
        with patch.dict(SOURCES, {"claude": lambda home: [sess]}):
            hit = h.search_history("主题")["matches"][0]

        def answer(engine, q, evidence):
            for term in ("hidden-fact", "second-fact"):
                if not any(term in row["text"] for row in evidence):
                    return json.dumps({"lookup": term})
            return "核验成功"

        with patch("mypeople.history_agent.snapshot_answer", side_effect=answer) as ask:
            result = h.fork_history(hit["session"])
            self.assertTrue(result["expanded"])
            self.assertEqual(result["answer"], "核验成功")
            self.assertEqual(ask.call_count, 3)

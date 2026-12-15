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
                self.assertIn("--bare", args)
                self.assertEqual(args[args.index("--tools") + 1], "")
            else:
                self.assertIn("--ephemeral", args)
                self.assertIn("--ignore-user-config", args)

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
            for i in range(9):
                yield Session(
                    str(i),
                    "rev",
                    "",
                    str(self.allowed),
                    2,
                    lambda: iter(
                        [
                            ("user", 1, "方案讨论"),
                            ("resource", "tool", "秘密"),
                            ("assistant", 2, "完成 192.168.1.1"),
                        ]
                    ),
                )

        self.enterContext(patch.dict(SOURCES, {s: sessions for s in SOURCES}))
        h = History(self.home, self.policy)
        h.native_disabled = True
        found = h.search_history("方案")["matches"]
        self.assertEqual({x["source"] for x in found}, set(SOURCES))
        self.assertLessEqual(len(found), 7)
        with self.assertRaises(ValueError):
            h.fork_history(99)
        with patch(
            "mypeople.history_agent.snapshot_answer", return_value="结论"
        ) as ask:
            for hit in found[:2]:
                self.assertEqual(h.fork_history(hit["session"])["route"], "snapshot")
                _engine, q, evidence = ask.call_args.args
                self.assertEqual(q, "原问题")
                self.assertNotIn("192.168", str(evidence))
                self.assertNotIn("秘密", str(evidence))
            with self.assertRaises(ValueError):
                h.fork_history(found[2]["session"])
            self.assertEqual(ask.call_count, 2)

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

    def test_snapshot_can_request_one_scoped_expansion(self):
        self.policy["sources"] = ["claude"]
        h = History(self.home, self.policy)
        messages = [
            (
                "assistant",
                i,
                "主题" if i == 1 else "hidden-fact" if i == 12 else "context",
            )
            for i in range(1, 26)
        ]
        sess = Session("a", "1", "", str(self.allowed), 30, lambda: iter(messages))
        with patch.dict(SOURCES, {"claude": lambda home: [sess]}):
            hit = h.search_history("主题")["matches"][0]

        def answer(engine, q, evidence):
            return (
                "核验成功"
                if any("hidden-fact" in row["text"] for row in evidence)
                else '{"lookup":"hidden-fact"}'
            )

        with patch("mypeople.history_agent.snapshot_answer", side_effect=answer) as ask:
            result = h.fork_history(hit["session"])
            self.assertTrue(result["expanded"])
            self.assertEqual(result["answer"], "核验成功")
            self.assertEqual(ask.call_count, 2)

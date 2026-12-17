import json
import os
import sqlite3
import tempfile
import unittest
from compression import zstd
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from mypeople.history_agent import History
from mypeople.native import binding, matches
from mypeople.native_fork import agy_answer


class NativeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.enterContext(patch.object(Path, "home", return_value=self.home))
        self.allowed = self.home / "project"
        self.allowed.mkdir()
        self.key = str(uuid4())

    def history(self, source, engine=None):
        return History(
            self.home,
            {
                "sources": [source],
                "engine": {"kind": engine or source, "exe": "test"},
                "question": "试验",
                "projects": [str(self.allowed)],
            },
        )

    def test_claude_index_then_native_fallback(self):
        f = self.home / ".claude/projects/demo" / (self.key + ".jsonl")
        f.parent.mkdir(parents=True)
        f.write_text(
            json.dumps(
                {
                    "type": "user",
                    "cwd": str(self.allowed),
                    "message": {"role": "user", "content": "青竹测试"},
                }
            )
            + "\n"
        )
        for fails in (True, False):
            h = self.history("claude")
            row = h.search_history("青竹")["matches"][0]
            self.assertEqual(row["search"], "index")
            with (
                patch(
                    "mypeople.history_agent.follow",
                    side_effect=OSError() if fails else None,
                    return_value="ok",
                ) as call,
                patch(
                    "mypeople.history_agent.snapshot_answer", return_value="safe"
                ) as snap,
            ):
                result = h.fork_history(row["session"])
                self.assertEqual(result["route"], "snapshot" if fails else "native")
                self.assertEqual(call.call_args.args[1], (self.key, self.allowed))
                self.assertEqual(snap.called, fails)

    def test_workbuddy_title_and_scope_recheck(self):
        f = self.home / ".workbuddy/projects/demo" / (self.key + ".jsonl")
        f.parent.mkdir(parents=True)
        f.write_text(
            json.dumps(
                {
                    "type": "message",
                    "sessionId": self.key,
                    "role": "user",
                    "content": "样例内容",
                }
            )
            + "\n"
        )
        db = sqlite3.connect(self.home / ".workbuddy/workbuddy.db")
        db.execute("create table sessions(id,title,custom_title,cwd,deleted_at)")
        db.execute(
            "insert into sessions values(?,?,null,?,null)",
            (self.key, "测试标题", str(self.allowed)),
        )
        db.commit()
        h = self.history("workbuddy")
        with patch.object(h.lib, "context_search", side_effect=AssertionError):
            hit = h.search_history("标题")["matches"][0]
        self.assertEqual(hit["search"], "titles")
        db.execute("update sessions set cwd=?", (str(self.home),))
        db.commit()
        db.close()
        with patch("mypeople.history_agent.follow") as fork:
            self.assertEqual(h.fork_history(hit["session"])["route"], "unavailable")
            fork.assert_not_called()

    def test_dsh_fts_and_seed(self):
        root = self.home / ".dsh"
        f = root / "sessions" / "session-fixture" / "session.v4.jsonl.zstd"
        f.parent.mkdir(parents=True)
        f.write_bytes(
            zstd.compress(
                (
                    "\n".join(
                        map(
                            json.dumps,
                            [
                                {"type": "session", "cwd": str(self.allowed)},
                                {"type": "user/message", "data": {"content": "bamboo"}},
                            ],
                        )
                    )
                    + "\n"
                ).encode()
            )
        )
        db = sqlite3.connect(root / "session-query.sqlite")
        db.execute("pragma application_id=0x44534851")
        db.execute(
            "create virtual table persisted_docs using fts5(text,session_id unindexed,type unindexed)"
        )
        db.execute(
            "insert into persisted_docs values('bamboo','session-fixture','user/message')"
        )
        db.commit()
        db.close()
        h = self.history("dsh")
        with patch.dict(
            os.environ, {"MYPEOPLE_DSH_INDEX": str(root / "session-query.sqlite")}
        ):
            hit = h.search_history("bamboo")["matches"][0]
        self.assertEqual(hit["search"], "fts")
        if os.name == "posix":
            with patch("mypeople.history_agent.seeded_answer", return_value="yes"):
                self.assertEqual(h.fork_history(hit["session"])["route"], "seed")

    def test_agy_fts(self):
        root = self.home / ".gemini/antigravity-cli"
        f = root / "brain" / self.key / "transcript.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps({"type": "USER_INPUT", "content": "bamboo"}) + "\n")
        db = sqlite3.connect(root / "conversation_summaries.db")
        db.execute(
            "create table conversation_summaries(conversation_id,title,workspace_uris)"
        )
        db.execute(
            "insert into conversation_summaries values(?,?,?)",
            (self.key, "topic", str(self.allowed)),
        )
        db.execute(
            "create virtual table conversations_fts using fts5(conversation_id unindexed, archived unindexed, user_body)"
        )
        db.execute('insert into conversations_fts values(?,0,"bamboo")', (self.key,))
        db.commit()
        db.close()
        self.assertEqual(
            self.history("agy").search_history("bamboo")["matches"][0]["search"], "fts"
        )

    def test_unsafe_child_never_prompted_or_cleaned(self):
        with (
            patch("mypeople.native_fork.agy_sessions", return_value={self.key}),
            patch("mypeople.native_fork.agy_branch", return_value=self.key),
            patch("subprocess.run") as run,
        ):
            with self.assertRaises(ValueError):
                agy_answer(["agy"], self.home, self.key, "hello")
            run.assert_not_called()

    def test_orca_cursor_finds_authorized_hit_on_second_page(self):
        from mypeople.native import orca_matches

        path = self.home / "orca.db"
        with sqlite3.connect(path) as db:
            db.execute("create table agent_session_records(session_id,record_json)")
        db.close()
        lib = self.history("orca", "codex").lib
        pages = [
            {"hits": [], "nextCursor": "page-two"},
            {
                "hits": [
                    {"agent": "orca", "sessionId": "match", "cwd": str(self.allowed)}
                ]
            },
        ]
        with (
            patch("mypeople.native.orca_db", return_value=path),
            patch("mypeople.native.launcher", return_value=["orca"]),
            patch(
                "subprocess.check_output",
                side_effect=[json.dumps({"result": x}) for x in pages],
            ) as search,
        ):
            self.assertEqual(orca_matches(lib, "主题"), {"orca": {"match"}})
            self.assertEqual(search.call_args.args[0][-2:], ["--cursor", "page-two"])

    def test_orca_binding_and_hidden_source(self):
        record = {
            "provider": "codex",
            "providerHandleChain": [{"handle": {"threadId": self.key}}],
        }
        self.assertEqual(binding(json.dumps(record)), ("codex", self.key))
        h = self.history("orca", "codex")
        with patch("mypeople.native.orca_matches") as search:
            with self.assertRaises(ValueError):
                h.search_history("test", source="codex")
            search.assert_not_called()
        self.assertEqual(matches(h.lib, "codex", "test", {"codex": {self.key}}), [])

    def test_separate_codex_search_and_answer(self):
        h = self.history("codex", "workbuddy")
        with (
            patch.object(
                h,
                "native_hits",
                return_value=[{"thread": {"id": self.key}, "snippet": "test"}],
            ),
            patch.object(h.lib, "context_search") as index,
        ):
            hit = h.search_history("term")["matches"][0]
            self.assertEqual(hit["route"], "snapshot")
            self.assertEqual(hit["search"], "thread/search")
            index.assert_not_called()

    def test_native_codex_hit_keeps_the_anchor_for_snapshot(self):
        from mypeople.sources import SOURCES, Session

        h = self.history("codex", "workbuddy")
        rows = [("user", 1, "bamboo" if n == 21 else "other") for n in range(46)]
        origin = Session(
            self.key, "1", "topic", str(self.allowed), 1, lambda: iter(rows)
        )
        with (
            patch.object(
                h,
                "native_hits",
                return_value=[{"thread": {"id": self.key}, "snippet": "bamboo"}],
            ),
            patch.dict(SOURCES, {"codex": lambda home: [origin]}),
            patch("mypeople.history_agent.snapshot_answer", return_value="yes") as ask,
        ):
            hit = h.search_history("bamboo")["matches"][0]
            result = h.fork_history(hit["session"])
            self.assertEqual(result["route"], "snapshot")
            self.assertTrue(
                any(row["text"] == "bamboo" for row in ask.call_args.args[2])
            )

    def test_orca_delegate_must_pass_both_workspace_checks(self):
        from mypeople.index import identity
        from mypeople.native import orca_db, parent
        from mypeople.sources import SOURCES, Session

        h = self.history("orca", "codex")
        h.lib.sources = ("codex", "orca")
        path = orca_db(self.home)
        path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(path)
        db.execute("create table agent_session_records(session_id, record_json)")
        record = {
            "provider": "codex",
            "providerHandleChain": [{"handle": {"threadId": self.key}}],
        }
        db.execute(
            "insert into agent_session_records values(?,?)",
            ("chat", json.dumps(record)),
        )
        db.commit()
        db.close()
        chat = Session("chat", "1", "", str(self.allowed), 1, lambda: iter(()))
        origin = Session(self.key, "1", "", str(self.home), 1, lambda: iter(()))
        with patch.dict(
            SOURCES, {"codex": lambda home: [origin], "orca": lambda home: [chat]}
        ):
            sid = identity("orca", "chat")
            self.assertIsNone(parent(h.lib, sid, h.engine))
            origin.workspace = str(self.allowed)
            self.assertEqual(parent(h.lib, sid, h.engine), (self.key, None))
            chat.workspace = str(self.home)
            self.assertIsNone(parent(h.lib, sid, h.engine))

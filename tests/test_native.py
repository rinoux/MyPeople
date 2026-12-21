import json
import os
import sqlite3
import subprocess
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

    def test_refresh_reuses_unchanged_workspace_and_rechecks_modified_file(self):
        f = self.home / ".claude/projects/demo" / (self.key + ".jsonl")
        f.parent.mkdir(parents=True)
        item = {
            "type": "user",
            "cwd": str(self.allowed),
            "message": {"role": "user", "content": "bamboo"},
        }
        f.write_text(json.dumps(item) + "\n")
        h = self.history("claude")
        self.assertTrue(h.search_history("bamboo")["matches"])
        with patch("mypeople.sources.cached_project_dirs", side_effect=AssertionError):
            self.assertTrue(h.search_history("bamboo", refresh=True)["matches"])
        f.write_text(json.dumps({**item, "cwd": str(self.home)}) + "\n")
        self.assertFalse(h.search_history("bamboo", refresh=True)["matches"])

    def test_orca_native_snapshot_opens_only_selected_session(self):
        from mypeople.native import orca_db

        path = orca_db(self.home)
        if not path.is_relative_to(self.home):
            self.skipTest("external app data")
        path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(path) as db:
            db.executescript("""create table journal_items(session_id,sequence,revision,hidden,message_role,epoch,ordinal,payload_json);
                create table journal_chat_state(session_id,workspace_id);""")
            for key in ("target", "other"):
                db.execute(
                    "insert into journal_chat_state values(?,?)",
                    (key, "project::" + str(self.allowed)),
                )
                db.execute(
                    "insert into journal_items values(?,1,1,0,'user',0,1,?)",
                    (
                        key,
                        json.dumps(
                            {"body": {"blocks": [{"type": "text", "text": "bamboo"}]}}
                        ),
                    ),
                )
        db.close()
        h = self.history("orca", "codex")
        with patch("mypeople.native.orca_matches", return_value={"orca": {"target"}}):
            result = h.search_history("bamboo", alternatives=["boo"])
        self.assertFalse(result["incomplete"])
        self.assertTrue(result["matches"][0]["snapshot"])
        self.assertEqual(h.lib.context_sources()[0]["sessions"], 1)
        self.assertIsNone(h.lib.context_sources()[0]["synced_at"])

    def test_orca_runtime_failure_skips_other_terms_until_refresh(self):
        from mypeople.native import orca_matches

        path = self.home / "orca.db"
        path.touch()
        h = self.history("orca", "codex")
        failure = subprocess.CalledProcessError(
            1, ["orca"], stderr=b'{"error":{"code":"runtime_unavailable"}}'
        )
        with (
            patch("mypeople.native.orca_db", return_value=path),
            patch("mypeople.native.launcher", side_effect=lambda kind: ["orca"]),
            patch(
                "subprocess.check_output",
                side_effect=[failure, b'{"result":{"hits":[]}}'],
            ) as run,
        ):
            self.assertEqual(orca_matches(h.lib, "one"), {})
            self.assertEqual(orca_matches(h.lib, "two"), {})
            self.assertEqual(run.call_count, 1)
            h.search_history("three", refresh=True)
            self.assertEqual(run.call_count, 2)
            self.assertFalse(h.lib.orca_unavailable)

    def workbuddy_fixture(self):
        folder = self.home / ".workbuddy/projects/demo"
        folder.mkdir(parents=True)
        db = sqlite3.connect(self.home / ".workbuddy/workbuddy.db")
        self.addCleanup(db.close)
        db.execute("create table sessions(id,title,custom_title,cwd,deleted_at)")
        for key in ("bad", "good"):
            db.execute(
                "insert into sessions values(?,?,null,?,null)",
                (key, key, str(self.allowed)),
            )
            (folder / (key + ".jsonl")).write_text(
                json.dumps(
                    {
                        "type": "message",
                        "sessionId": key,
                        "role": "user",
                        "content": key,
                    }
                )
                + "\n"
            )
        db.commit()
        return self.history("workbuddy"), folder, db

    def test_candidate_revalidated_before_snapshot(self):
        h, folder, db = self.workbuddy_fixture()
        original = h.sync_candidate

        def changed(*args):
            db.execute("update sessions set cwd=?", (str(self.home),))
            db.commit()
            f = folder / "good.jsonl"
            f.write_text(
                f.read_text().replace('"content": "good"', '"content": "outside"')
            )
            return original(*args)

        with patch.object(h, "sync_candidate", side_effect=changed):
            result = h.search_history("good")
        self.assertEqual(result["matches"], [])
        self.assertEqual(result["incomplete"], ["workbuddy"])
        self.assertFalse(h.handles)
        self.assertEqual(h.lib.context_sources()[0]["sessions"], 0)

    def test_change_during_ingest_rolls_back(self):
        from mypeople.index import ingest

        h, _, db = self.workbuddy_fixture()

        def changed(*args):
            result = ingest(*args)
            db.execute("update sessions set cwd=?", (str(self.home),))
            db.commit()
            return result

        with patch("mypeople.history_agent.ingest", side_effect=changed):
            result = h.search_history("good")
        self.assertFalse(result["matches"])
        self.assertEqual(h.lib.context_sources()[0]["sessions"], 0)

    def test_corrupt_session_does_not_discard_other_term(self):
        h, folder, _db = self.workbuddy_fixture()
        f = folder / "bad.jsonl"
        for data in ("{", f.read_text() + "{"):
            f.write_text(data)
            result = h.search_history("good", alternatives=["bad"])
            self.assertEqual([x["search"] for x in result["matches"]], ["titles"])
            self.assertEqual(result["incomplete"], ["workbuddy"])
            self.assertEqual(
                len(h.lib.context_search("good", freshness="latest")["matches"]), 1
            )

    def test_partial_codex_page_merges_index_and_warns(self):
        h = self.history("codex")
        row = {
            "thread": {"id": "abc", "ephemeral": False, "cwd": str(self.allowed)},
            "snippet": "alpha",
        }
        extra = {
            "id": "codex-extra",
            "title": "alpha",
            "source": "codex",
            "seq": 1,
            "at": 1,
            "role": "user",
            "excerpt": "alpha",
        }
        with (
            patch("mypeople.history_agent.Codex") as cli,
            patch.object(h, "snapshot", return_value=[]),
            patch.object(
                h.lib,
                "context_search",
                return_value={"matches": [extra], "incomplete_sources": []},
            ) as fallback,
        ):
            cli.return_value.search_many.return_value = ({"alpha": [row]}, set())
            result = h.search_history("alpha")
            fallback.assert_called_once()
            self.assertEqual(result["incomplete"], ["codex"])
            self.assertCountEqual(
                [x["search"] for x in result["matches"]], ["thread/search", "index"]
            )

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
        from mypeople import sources

        with (
            patch.object(h.lib, "context_search", side_effect=AssertionError),
            patch("mypeople.sources.records", wraps=sources.records) as records,
            patch("mypeople.sources.os.walk", wraps=os.walk) as walk,
        ):
            result = h.search_history("标题", alternatives=["测试"])
            json.dumps(result)
            hit = result["matches"][0]
            self.assertTrue(hit["snapshot"])
            self.assertEqual(records.call_count, 1)
            self.assertEqual(h.lib.context_sources()[0]["synced_at"], None)
            h.search_history("测试")
            self.assertEqual(walk.call_count, 1)
        self.assertEqual(hit["search"], "titles")
        db.execute("update sessions set cwd=?", (str(self.home),))
        db.commit()
        db.close()
        self.assertEqual(matches(h.lib, "workbuddy", "测试"), [])
        with self.assertRaises(ValueError):
            h.read_history(hit["session"])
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

    def test_native_cache_is_scoped_to_round_and_refresh_bypasses_it(self):
        from mypeople.runtime import timings

        h = self.history("codex")
        with patch("mypeople.history_agent.Codex") as cli:
            search = cli.return_value.search_many
            search.return_value = ({"private-term": []}, {"private-term"})
            h.search_history("private-term")
            h.search_history("private-term", offset=5)
            search.assert_called_once()
            h.search_history("private-term", refresh=True)
            self.history("codex").search_history("private-term")
            self.assertEqual(search.call_count, 3)
        stats = timings(self.home, 0, 1)["search_calls"]
        self.assertTrue(stats[1][0]["cached"])
        self.assertNotIn("cached", stats[2][0])
        self.assertNotIn("private-term", json.dumps(stats))

    def test_partial_native_result_is_not_cached(self):
        h = self.history("codex")
        with patch("mypeople.history_agent.Codex") as cli:
            search = cli.return_value.search_many
            search.return_value = ({"alpha": [], "beta": []}, {"alpha"})
            h.search_history("alpha", alternatives=["beta"])
            search.return_value = ({"beta": []}, {"beta"})
            h.search_history("alpha", alternatives=["beta"])
            self.assertEqual(search.call_args.args[0], ["beta"])

    def test_native_worker_overlaps_other_sources_with_round_deadline(self):
        from threading import Event

        from mypeople.dialogue import DEADLINE

        h = self.history("codex")
        h.lib.sources = ("codex", "agy")
        ready = Event()
        other = Event()

        def native(terms, stats):
            ready.set()
            self.assertTrue(other.wait(3))
            self.assertEqual(DEADLINE.get(), 123)
            return {}

        def provider(lib, kind, term, orca):
            if kind == "agy":
                self.assertTrue(ready.wait(3))
                other.set()
            return [
                {
                    "id": kind,
                    "title": kind,
                    "seq": 1,
                    "role": "user",
                    "at": 1,
                    "source": kind,
                    "excerpt": term,
                }
            ]

        with (
            DEADLINE.set(123),
            patch.object(h, "native_hits", side_effect=native),
            patch("mypeople.native.matches", side_effect=provider),
            patch.object(h, "snapshot", return_value=[]),
        ):
            hits = h.search_history("term")["matches"]
        self.assertEqual([hit["source"] for hit in hits], ["codex", "agy"])

    def test_separate_codex_search_and_answer(self):
        h = self.history("codex", "workbuddy")
        with (
            patch.object(
                h,
                "native_hits",
                return_value={
                    "term": [{"thread": {"id": self.key}, "snippet": "test"}]
                },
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
                return_value={
                    "bamboo": [{"thread": {"id": self.key}, "snippet": "bamboo"}]
                },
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

    def test_orca_max_pages_and_skips_record_scan_without_external_hits(self):
        from mypeople.native import ORCA_MAX_PAGES, orca_matches

        path = self.home / "orca.db"
        path.touch()
        lib = self.history("orca", "codex").lib
        pages = [
            {
                "hits": [
                    {
                        "agent": "orca",
                        "sessionId": f"s{i}",
                        "cwd": str(self.allowed),
                    }
                ],
                "nextCursor": f"c{i}",
            }
            for i in range(ORCA_MAX_PAGES + 2)
        ]
        with (
            patch("mypeople.native.orca_db", return_value=path),
            patch("mypeople.native.launcher", return_value=["orca"]),
            patch(
                "subprocess.check_output",
                side_effect=[json.dumps({"result": x}) for x in pages],
            ) as search,
            patch(
                "mypeople.native.readonly", side_effect=AssertionError("scanned db")
            ),
        ):
            result = orca_matches(lib, "主题")
        self.assertEqual(search.call_count, ORCA_MAX_PAGES)
        self.assertIn("orca", lib.native_incomplete)
        self.assertEqual(len(result["orca"]), ORCA_MAX_PAGES)

    def test_resolve_uses_exact_key_without_full_walk(self):
        from contextlib import closing

        from mypeople.index import connect, identity, sync
        from mypeople.native import resolve

        t = self.home / ".gemini/antigravity-cli/brain" / self.key / "transcript.jsonl"
        t.parent.mkdir(parents=True)
        t.write_text(json.dumps({"type": "USER_INPUT", "content": "hello"}) + "\n")
        meta = self.home / ".gemini/antigravity-cli/conversation_summaries.db"
        with closing(sqlite3.connect(meta)) as db:
            db.execute(
                "create table conversation_summaries(conversation_id,title,workspace_uris)"
            )
            db.execute(
                "insert into conversation_summaries values(?,?,?)",
                (self.key, "topic", str(self.allowed)),
            )
            db.commit()
        h = self.history("agy")
        with closing(connect(h.lib.path)) as db:
            sync(db, self.home, ["agy"], h.lib.allows_workspace)
        sid = identity("agy", t.relative_to(self.home).as_posix())
        with patch("mypeople.sources.os.walk", side_effect=AssertionError("walked")):
            session = resolve(h.lib, sid, h.engine)
        self.assertIsNotNone(session)
        self.assertEqual(session.key, t.relative_to(self.home).as_posix())

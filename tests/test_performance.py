import asyncio
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from starlette.testclient import TestClient

from mypeople import hub, inbox, sources
from mypeople.dialogue import Result
from mypeople.index import connect, sync
from mypeople.query import Library
from mypeople.responder import process


class PerformanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / "test.sqlite"

    def test_single_instance(self):
        with TestClient(hub.app(self.path)) as client:
            self.assertTrue(client.get("/health").json()["ok"])
            with (
                self.assertRaisesRegex(RuntimeError, "one process"),
                TestClient(hub.app(self.path)),
            ):
                pass
        with TestClient(hub.app(self.path)), closing(hub.connect(self.path)) as db:
            self.assertEqual(db.execute("pragma journal_mode").fetchone()[0], "wal")
            self.assertGreaterEqual(
                db.execute("pragma busy_timeout").fetchone()[0], 10000
            )

    def test_rotation_revoke(self):
        hub.initialize(self.path)
        token = hub.issue(self.path, "alice", "Alice")
        profile = self.root / "new.mypeople.json"

        def contacts(t):
            return hub.dispatch(self.path, t, {"action": "contacts"}).status_code

        hub.change_token(self.path, "alice", profile)
        new = json.loads(profile.read_text())["token"]
        self.assertEqual(contacts(token), 401)
        self.assertEqual(contacts(new), 200)
        with self.assertRaises(FileExistsError):
            hub.change_token(self.path, "alice", profile)
        self.assertEqual(contacts(new), 200)
        hub.change_token(self.path, "alice")
        self.assertEqual(contacts(new), 401)
        self.assertEqual(
            hub.report(self.path, "alice", 1, "accepted", "", new).status_code, 401
        )

    def test_append_edit_and_truncation(self):
        path = self.root / ".gemini/antigravity/brain/demo/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)

        def line(body):
            return json.dumps({"type": "USER_INPUT", "content": body}) + "\n"

        with closing(connect(self.path)) as db:

            def update():
                return sync(db, self.root, ["agy"])["agy"]["messages_written"]

            path.write_text(line("first") + line("second"))
            self.assertEqual(update(), 2)
            path.write_text(path.read_text() + line("third"))
            self.assertEqual(update(), 1)
            path.write_text(
                line("edited") + line("second") + line("third") + line("fourth")
            )
            self.assertEqual(update(), 4)
            self.assertEqual(
                db.execute(
                    "select count(*) from idx where idx match 'first'"
                ).fetchone()[0],
                0,
            )
            path.write_text(line("short"))
            self.assertEqual(update(), 1)
            self.assertEqual(
                db.execute("select count(*) from messages").fetchone()[0], 1
            )

    def test_concurrent_claims(self):
        config = self.root / "test.auto.json"
        config.write_text(json.dumps({"from": ["*"], "after": 0, "sources": ["all"]}))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(
                "create table inbox(id integer primary key,payload text);create table jobs(id integer primary key,answer text,done integer,attempts integer,retry integer)"
            )
            for mid in (1, 2):
                db.execute(
                    "insert into inbox values(?,?)",
                    (
                        mid,
                        json.dumps(
                            {
                                "id": mid,
                                "sender": "alice",
                                "body": "case",
                                "thread": str(mid),
                            }
                        ),
                    ),
                )
        client = Mock(handle="bob")
        client.conversation.side_effect = lambda t: {"messages": [{"id": int(t)}]}
        barrier = threading.Barrier(2, timeout=4)

        def investigate(*args, **kwargs):
            barrier.wait()
            return Result("answer", "ok")

        def run(_):
            with closing(sqlite3.connect(self.path)) as db:
                return process(client, db, config)

        with (
            patch("mypeople.responder.investigate", side_effect=investigate),
            ThreadPoolExecutor(3) as pool,
        ):
            self.assertEqual(sum(pool.map(run, range(3))), 2)
        self.assertEqual(
            sorted(c.args[0] for c in client.reply.call_args_list), ["1", "2"]
        )

    def test_hub_ws_auth_skips_directory(self):
        with TestClient(hub.app(self.path)) as client:
            alice = hub.issue(self.path, "alice", "Alice")
            bob = hub.issue(self.path, "bob", "Bob")
            hub.pair(self.path, "alice", "bob")
            with patch("mypeople.hub.directory", side_effect=AssertionError("called")):
                with client.websocket_connect(
                    "/ws", headers={"Authorization": "Bearer " + alice}
                ) as ws:
                    ws.send_json(
                        {
                            "action": "send",
                            "recipient": "bob",
                            "request_id": "req-auth-1",
                            "body": "hello",
                        }
                    )
                    receipt = ws.receive_json()
                    self.assertEqual(receipt["status"], 201)
                with client.websocket_connect(
                    "/ws", headers={"Authorization": "Bearer " + bob}
                ) as ws:
                    ws.send_json({"action": "listen"})
                    self.assertEqual(ws.receive_json()["type"], "ready")
                    msg = ws.receive_json()["message"]
                    ws.send_json({"ack": msg["id"]})

    def test_hub_ws_idle_ping_skips_inbox_and_revokes(self):
        from starlette.websockets import WebSocketDisconnect

        real_wait = asyncio.wait
        real_dispatch = hub.dispatch
        inbox_calls = 0

        def counting_dispatch(*args, **kwargs):
            nonlocal inbox_calls
            if len(args) >= 3 and args[2].get("action") == "inbox":
                inbox_calls += 1
            return real_dispatch(*args, **kwargs)

        wait_calls = 0

        async def fast_timeout(fs, *args, **kwargs):
            nonlocal wait_calls
            wait_calls += 1
            if wait_calls == 1:
                for task in fs:
                    task.cancel()
                await asyncio.gather(*fs, return_exceptions=True)
                return set(), set()
            return await real_wait(fs, *args, **kwargs)

        with (
            TestClient(hub.app(self.path)) as client,
            patch("mypeople.hub.dispatch", side_effect=counting_dispatch),
            patch("mypeople.hub.asyncio.wait", side_effect=fast_timeout),
        ):
            alice = hub.issue(self.path, "alice", "Alice")
            with client.websocket_connect(
                "/ws", headers={"Authorization": "Bearer " + alice}
            ) as ws:
                ws.send_json({"action": "listen"})
                self.assertEqual(ws.receive_json()["type"], "ready")
                self.assertEqual(ws.receive_json()["type"], "ping")
                ws.send_json({"type": "pong"})
                self.assertEqual(inbox_calls, 1)

        wait_calls = 0
        with (
            TestClient(hub.app(self.path)) as client,
            patch("mypeople.hub.asyncio.wait", side_effect=fast_timeout),
        ):
            bob = hub.issue(self.path, "bob", "Bob")
            with client.websocket_connect(
                "/ws", headers={"Authorization": "Bearer " + bob}
            ) as ws:
                ws.send_json({"action": "listen"})
                self.assertEqual(ws.receive_json()["type"], "ready")
                self.assertEqual(ws.receive_json()["type"], "ping")
                hub.change_token(self.path, "bob")
                ws.send_json({"type": "pong"})
                with self.assertRaises(WebSocketDisconnect):
                    ws.receive_json()

    def test_inbox_wal_and_busy_timeout(self):
        with closing(inbox.connect(self.path)) as db:
            inbox.prepare(db)
            self.assertEqual(db.execute("pragma journal_mode").fetchone()[0], "wal")
            self.assertGreaterEqual(
                db.execute("pragma busy_timeout").fetchone()[0], 10000
            )
            self.assertEqual(db.execute("pragma synchronous").fetchone()[0], 1)

    def test_workbuddy_unchanged_reuses_previous_and_tracks_changes(self):
        folder = self.root / ".workbuddy/projects/demo"
        folder.mkdir(parents=True)
        allowed = self.root / "proj"
        allowed.mkdir()
        key = "wb-session-1"
        transcript = folder / f"{key}.jsonl"
        transcript.write_text(
            json.dumps(
                {
                    "type": "message",
                    "sessionId": key,
                    "role": "user",
                    "content": "hello",
                }
            )
            + "\n"
        )
        wb_db = sqlite3.connect(self.root / ".workbuddy/workbuddy.db")
        self.addCleanup(wb_db.close)
        wb_db.execute("create table sessions(id,title,custom_title,cwd,deleted_at)")
        wb_db.execute(
            "insert into sessions values(?,?,null,?,null)",
            (key, "title", str(allowed)),
        )
        wb_db.commit()
        with closing(connect(self.path)) as db:
            first = sync(db, self.root, ["workbuddy"])["workbuddy"]
            self.assertEqual(first["changed"], 1)
            with patch(
                "mypeople.sources.cached_workbuddy_session",
                side_effect=AssertionError("reopened"),
            ):
                second = sync(db, self.root, ["workbuddy"])["workbuddy"]
            self.assertEqual(second["changed"], 0)
            wb_db.execute("update sessions set cwd=?", (str(self.root),))
            wb_db.commit()
            third = sync(db, self.root, ["workbuddy"])["workbuddy"]
            self.assertEqual(third["changed"], 1)
            transcript.write_text("{")
            fourth = sync(db, self.root, ["workbuddy"])["workbuddy"]
            self.assertTrue(fourth["errors"])

    def test_claude_project_dirs_skips_non_cwd_and_detects_multi_cwd(self):
        p = self.root / "s.jsonl"
        a = self.root / "a"
        b = self.root / "b"
        lines = [
            json.dumps({"type": "user", "message": {"role": "user", "content": "x"}})
            for _ in range(5)
        ]
        lines.append(json.dumps({"type": "user", "cwd": str(a)}))
        lines.append('{"type":"user","\\u0063wd":"' + str(b) + '"}')
        p.write_text("\n".join(lines) + "\n")
        real_loads = json.loads
        with patch("mypeople.sources.json.loads", wraps=real_loads) as spy:
            result = sources.project_dirs(p, "claude")
        self.assertEqual(json.loads(result), sorted([str(a), str(b)]))
        self.assertEqual(spy.call_count, 2)

    def test_index_source_key_and_migration(self):
        with closing(sqlite3.connect(self.path)) as raw:
            raw.execute(
                "create table sessions(id text primary key,source text,revision text,title text,workspace text,updated integer)"
            )
            raw.commit()
        path = self.root / ".gemini/antigravity/brain/demo/logs/transcript.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "USER_INPUT", "content": "hello"}) + "\n")
        with closing(connect(self.path)) as db:
            cols = {r[1] for r in db.execute("pragma table_info(sessions)")}
            self.assertIn("source_key", cols)
            sync(db, self.root, ["agy"])
            row = db.execute("select source_key from sessions").fetchone()
            self.assertEqual(
                row[0], ".gemini/antigravity/brain/demo/logs/transcript.jsonl"
            )

    def test_workspace_cache_and_targeted_open(self):
        proj = (self.root / "proj").resolve()
        proj.mkdir()
        lib = Library(self.root, self.path, ["agy"], allow_resources=True, projects=[proj])
        real_resolve = Path.resolve
        with (
            patch.object(Path, "resolve", autospec=True, side_effect=real_resolve) as spy,
            lib.workspace_cache(),
        ):
            self.assertTrue(lib.allows_workspace(str(proj)))
            self.assertTrue(lib.allows_workspace(str(proj)))
            self.assertTrue(lib.allows_workspace(str(proj)))
            self.assertEqual(spy.call_count, 2)
        with patch.object(
            Path, "resolve", autospec=True, side_effect=real_resolve
        ) as spy:
            self.assertTrue(lib.allows_workspace(str(proj)))
            self.assertEqual(spy.call_count, 2)

        t = self.root / ".gemini/antigravity/brain/demo/logs/transcript.jsonl"
        t.parent.mkdir(parents=True)
        t.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "content": "hello",
                    "tool_calls": [{"name": "check", "args": "out"}],
                }
            )
            + "\n"
        )
        wb_meta = (
            self.root / ".gemini/antigravity/conversation_summaries.db"
        )
        with closing(sqlite3.connect(wb_meta)) as meta:
            meta.execute(
                "create table conversation_summaries(conversation_id,title,workspace_uris)"
            )
            meta.execute(
                "insert into conversation_summaries values('demo','title',?)",
                (str(proj),),
            )
            meta.commit()
        with closing(connect(lib.path)) as db:
            sync(db, self.root, ["agy"], lib.allows_workspace)
        sid = lib.context_search("hello", freshness="cached")["matches"][0]["id"]
        with patch("mypeople.sources.os.walk", side_effect=AssertionError("walked")):
            self.assertEqual(lib.context_open(sid, 1)["text"], "out")

    def test_broker_stops_at_max_steps(self):
        from unittest.mock import AsyncMock

        from mypeople import broker

        session = AsyncMock()
        session.initialize.return_value = None
        session.list_tools.return_value = Mock(
            tools=[Mock(name="search_history", inputSchema={}, description="s")]
        )
        session.list_tools.return_value.tools[0].name = "search_history"
        call_result = Mock(
            isError=False,
            structuredContent=None,
            content=[Mock(text="ok")],
        )
        session.call_tool.return_value = call_result
        step_idx = 0

        def fake_execute(*args, **kwargs):
            nonlocal step_idx
            step_idx += 1
            return json.dumps({"tool": "search_history", "args": {"query": f"q{step_idx}"}})

        ctx_stdio = AsyncMock()
        ctx_stdio.__aenter__.return_value = (Mock(), Mock())
        ctx_stdio.__aexit__.return_value = False
        ctx_session = AsyncMock()
        ctx_session.__aenter__.return_value = session
        ctx_session.__aexit__.return_value = False
        with (
            patch("mcp.client.stdio.stdio_client", return_value=ctx_stdio),
            patch("mcp.ClientSession", return_value=ctx_session),
            patch("mypeople.runtime.execute", side_effect=fake_execute) as exec_mock,
            self.assertRaisesRegex(ValueError, "history_tool"),
        ):
            asyncio.run(
                broker.investigate(
                    {"kind": "claude", "exe": "claude"},
                    self.root,
                    "q",
                    10,
                    Path("python"),
                    ["-m", "x"],
                )
            )
        self.assertEqual(exec_mock.call_count, broker.MAX_BROKER_STEPS)

    def test_snapshot_lookup_stops_at_max_lookups(self):
        from mypeople.history_agent import MAX_SNAPSHOT_LOOKUPS, History

        h = History(
            self.root,
            {
                "sources": ["agy"],
                "engine": {"kind": "claude", "exe": "claude"},
                "question": "test",
            },
        )
        h.handles["agy-1"] = h.sessions["agy-1"] = 1
        counter = 0

        def fake_snapshot(engine, q, evidence):
            nonlocal counter
            counter += 1
            return json.dumps({"lookup": f"term{counter}"})

        def fake_read_page(session, term, seq, before):
            return ([{"text": f"new-{term}", "seq": 1}], False)

        with (
            patch.object(
                h, "snapshot", return_value=[{"text": "initial", "seq": 0}]
            ),
            patch.object(h, "read_page", side_effect=fake_read_page),
            patch(
                "mypeople.history_agent.snapshot_answer", side_effect=fake_snapshot
            ) as ask,
        ):
            result = h.fork_history(1)
        self.assertTrue(result["insufficient"])
        self.assertEqual(ask.call_count, MAX_SNAPSHOT_LOOKUPS + 1)

    def test_tray_history_parses_each_payload_once(self):
        from mypeople import tray

        with closing(sqlite3.connect(":memory:")) as db:
            inbox.prepare(db)
            msg = {
                "id": 1,
                "thread": "t1",
                "sender": "alice",
                "body": "hello",
                "tracked": True,
                "round_no": 1,
            }
            db.execute("insert into inbox values(?,?)", (1, json.dumps(msg)))
            for detail in ("search", "read", "verify", "review"):
                tray.record(db, msg, "processing", detail)
            real_loads = json.loads
            with patch("mypeople.tray.json.loads", wraps=real_loads) as spy:
                threads = tray.history(db)
            self.assertEqual(spy.call_count, 1)
            self.assertEqual(len(threads[0][0]["events"]), 4)

    def test_hub_prune_skips_write_lock_when_no_expiry(self):
        import time

        hub.initialize(self.path)
        a = hub.issue(self.path, "alice", "Alice")
        hub.issue(self.path, "bob", "Bob")
        hub.pair(self.path, "alice", "bob")
        now = int(time.time())
        with patch("time.time", return_value=now):
            hub.dispatch(
                self.path,
                a,
                {
                    "action": "send",
                    "recipient": "bob",
                    "request_id": "req-prune-1",
                    "body": "fresh",
                },
            )
        sql_seen = []
        real_connect = hub.connect

        def tracing_connect(p):
            conn = real_connect(p)
            conn.set_trace_callback(sql_seen.append)
            return conn

        with patch("mypeople.hub.connect", side_effect=tracing_connect):
            hub.prune(self.path)
        self.assertFalse(any("begin immediate" in s.lower() for s in sql_seen))

        sql_seen.clear()
        with (
            patch("mypeople.hub.connect", side_effect=tracing_connect),
            patch("time.time", return_value=now + hub.KEEP_SECONDS + 10),
        ):
            hub.prune(self.path)
        self.assertTrue(any("begin immediate" in s.lower() for s in sql_seen))
        with closing(hub.connect(self.path)) as db:
            self.assertEqual(db.execute("select count(*) from messages").fetchone()[0], 0)

    def test_investigation_sweep_caches_unchanged_config(self):
        from mypeople.investigation import Investigation, InvestigationManager

        config = self.root / "auto.json"
        config.write_text(json.dumps({"after": 0, "sources": ["codex"]}))
        mgr = InvestigationManager()
        key = (config, "alice", None, "t1")
        real_loads = json.loads
        with patch("mypeople.investigation.json.loads", wraps=real_loads) as spy:
            for _ in range(2):
                mgr.idle[key] = Investigation(
                    {"after": 0, "sources": ["codex"]},
                    10**12,
                    1,
                    [],
                    Mock(),
                )
                mgr.sweep(config)
            self.assertEqual(spy.call_count, 1)
            config.write_text(json.dumps({"after": 2, "sources": ["codex"]}))
            live = Mock()
            mgr.idle[key] = Investigation(
                {"after": 0, "sources": ["codex"]},
                10**12,
                1,
                [],
                live,
            )
            mgr.sweep(config)
            self.assertEqual(spy.call_count, 2)
            live.close.assert_called_once()

    def test_run_agy_detects_oauth_incrementally(self):
        import sys

        from mypeople.runtime import run_agy

        script = (
            "import sys, time\n"
            "p = sys.argv[sys.argv.index('--log-file') + 1]\n"
            "with open(p, 'ab', buffering=0) as f:\n"
            "    f.write(b'starting... triggering inter')\n"
            "time.sleep(1.3)\n"
            "with open(p, 'ab', buffering=0) as f:\n"
            "    f.write(b'active OAuth flow\\n')\n"
            "time.sleep(5)\n"
        )
        result = run_agy(
            [sys.executable, "-c", script],
            cwd=self.root,
            input=b"",
            env=dict(os.environ),
            timeout=5,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"triggering interactive OAuth", result.stderr)

    def test_link_reuses_httpx_client_and_honors_patch(self):
        import httpx

        from mypeople.link import Link

        profile = self.root / "me.mypeople.json"
        profile.write_text(json.dumps({"handle": "alice", "token": "tok"}))
        profile.chmod(0o600)
        link = Link("http://127.0.0.1:8765", profile)
        self.addCleanup(link.close)
        resp = httpx.Response(200, json={"ok": True})
        fake_client = Mock()
        fake_client.post.return_value = resp
        with patch("mypeople.link.httpx.Client", return_value=fake_client) as factory:
            self.assertEqual(link.call("inbox"), {"ok": True})
            self.assertEqual(link.call("inbox"), {"ok": True})
            self.assertEqual(factory.call_count, 1)
            self.assertEqual(fake_client.post.call_count, 2)
        with patch("mypeople.link.httpx.post", return_value=resp) as post_mock:
            self.assertEqual(link.call("inbox"), {"ok": True})
            post_mock.assert_called_once()

    def test_codex_hard_errors_fail_fast_without_retry(self):
        import subprocess
        import time

        from mypeople.dialogue import DEADLINE
        from mypeople.runtime import execute

        cases = [
            (
                "The 'gpt-6.2-sol' model is not supported when using Codex with a ChatGPT account.",
                "authentication",
                1,
            ),
            (
                "model_not_found: The model does not exist",
                "configuration",
                1,
            ),
            (
                "rate limit exceeded, please retry later",
                "rate_limit",
                2,
            ),
        ]
        for message, expected, expected_calls in cases:
            stdout = (
                json.dumps({"type": "turn.failed", "error": {"message": message}})
                + "\n"
            ).encode()
            proc_res = subprocess.CompletedProcess([], 1, stdout, b"")
            with (
                DEADLINE.set(time.monotonic() + 30),
                patch("mypeople.runtime.subprocess.run", return_value=proc_res) as run,
                patch("mypeople.runtime.time.sleep"),
                self.assertRaisesRegex(ValueError, f"^{expected}$"),
            ):
                execute(
                    {"kind": "codex", "exe": "codex"},
                    self.root,
                    "hello",
                    30,
                    snapshot=True,
                )
            self.assertEqual(run.call_count, expected_calls)

    def test_codex_item_warning_does_not_false_positive(self):
        from mypeople.runtime import codex_failure

        stdout = (
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "error",
                        "message": "Model metadata for `gpt-6.2-sol` not found; authentication warning",
                    },
                }
            )
            + "\n"
        ).encode()
        self.assertEqual(codex_failure(stdout, b""), "cli_exit")

    def test_fork_history_skips_snapshot_on_hard_engine_error(self):
        from mypeople.history_agent import History

        h = History(
            self.root,
            {
                "sources": ["codex"],
                "engine": {"kind": "codex", "exe": "codex"},
                "question": "test",
            },
        )
        h.handles["codex-1"] = h.sessions["codex-1"] = 1
        h.parents[1] = "parent-1"
        h.native = Mock()

        h.native.follow.side_effect = ValueError("authentication")
        with patch("mypeople.history_agent.snapshot_answer") as snap:
            res = h.fork_history(1)
        self.assertEqual(res["route"], "unavailable")
        self.assertTrue(res["unavailable"])
        self.assertEqual(res["fallback"], "authentication")
        snap.assert_not_called()

        h.native = Mock()
        h.native.follow.side_effect = ValueError("fork turn")
        with (
            patch.object(h, "snapshot", return_value=[{"text": "ctx", "seq": 1}]),
            patch(
                "mypeople.history_agent.snapshot_answer", return_value="recovered"
            ) as snap,
        ):
            res = h.fork_history(1)
        self.assertEqual(res["route"], "snapshot")
        self.assertEqual(res["answer"], "recovered")
        snap.assert_called_once()

    def test_workspace_cache_thread_isolation(self):
        proj = (self.root / "proj").resolve()
        proj.mkdir()
        lib = Library(self.root, self.path, ["agy"], projects=[proj])
        entered = threading.Event()
        release = threading.Event()

        def worker():
            with lib.workspace_cache():
                entered.set()
                self.assertTrue(release.wait(3))
                self.assertTrue(lib.allows_workspace(str(proj)))
                self.assertIsNotNone(lib._local.ws_cache)

        t = threading.Thread(target=worker)
        t.start()
        self.assertTrue(entered.wait(3))
        # Exiting cache on main thread must not clear worker thread's cache.
        with lib.workspace_cache():
            self.assertTrue(lib.allows_workspace(str(proj)))
        self.assertIsNone(lib._local.ws_cache)
        release.set()
        t.join(timeout=3)
        self.assertTrue(lib.allows_workspace(str(proj)))

    def test_classify_codex_error_ignores_bare_digits_and_generic_missing(self):
        from mypeople.engines import classify_codex_error

        for benign in (
            "2026-12-21T02:00:00.402Z error connecting",
            "2026-12-21T02:00:00.429Z timeout",
            "request id 98402123 failed",
            "file /tmp/foo.txt does not exist",
        ):
            self.assertIsNone(classify_codex_error(benign), benign)
        self.assertEqual(
            classify_codex_error("HTTP 402 Payment Required"), "authentication"
        )
        self.assertEqual(
            classify_codex_error("Your subscription has expired"), "authentication"
        )
        self.assertEqual(
            classify_codex_error("HTTP 429 Too Many Requests"), "rate_limit"
        )
        self.assertEqual(
            classify_codex_error("The model gpt-x does not exist"), "configuration"
        )

    def test_claude_project_dirs_fails_closed_on_truncated_line(self):
        p = self.root / "bad.jsonl"
        p.write_text(
            json.dumps({"type": "user", "cwd": str(self.root)})
            + '\n{"type":"user","cw\n'
        )
        self.assertEqual(sources.project_dirs(p, "claude"), "")

    def test_hub_notify_update_scoped_to_channel(self):
        with TestClient(hub.app(self.path)) as client:
            alice = hub.issue(self.path, "alice", "Alice")
            bob = hub.issue(self.path, "bob", "Bob")
            eve = hub.issue(self.path, "eve", "Eve")
            hub.create_channel(self.path, "team", ["alice", "bob"])
            with closing(hub.connect(self.path)) as db, db:
                db.execute("insert into admins values('alice')")
            with (
                client.websocket_connect(
                    "/ws", headers={"Authorization": "Bearer " + bob}
                ) as ws_bob,
                client.websocket_connect(
                    "/ws", headers={"Authorization": "Bearer " + eve}
                ) as ws_eve,
            ):
                ws_bob.send_json({"action": "listen", "updates": True})
                ws_eve.send_json({"action": "listen", "updates": True})
                self.assertEqual(ws_bob.receive_json()["type"], "ready")
                self.assertEqual(ws_eve.receive_json()["type"], "ready")
                resp = client.post(
                    "/v1",
                    headers={"Authorization": "Bearer " + alice},
                    json={
                        "action": "notify_update",
                        "channel": "team",
                        "version": "0.3.15",
                        "all_members": False,
                    },
                )
                self.assertEqual(resp.status_code, 200)
                self.assertEqual(ws_bob.receive_json()["type"], "update")
                self.assertEqual(
                    client.post(
                        "/v1",
                        headers={"Authorization": "Bearer " + eve},
                        json={"action": "contacts"},
                    ).json()["update"]["version"],
                    None,
                )

    def test_context_search_empty_query_filters_and_deduplicates(self):
        a = self.root / ".gemini/antigravity/brain/a/logs/transcript.jsonl"
        b = self.root / ".gemini/antigravity/brain/b/logs/transcript.jsonl"
        a.parent.mkdir(parents=True)
        b.parent.mkdir(parents=True)
        a.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": 1000,
                    "content": "same reply",
                }
            )
            + "\n"
        )
        b.write_text(
            json.dumps(
                {
                    "type": "PLANNER_RESPONSE",
                    "created_at": 2000,
                    "content": "same reply",
                }
            )
            + "\n"
        )
        lib = Library(self.root, self.path, ["agy"])
        with closing(connect(lib.path)) as db:
            sync(db, self.root, ["agy"])
        res = lib.context_search("", since=1, freshness="cached")
        self.assertEqual(res["mode"], "recent")
        self.assertEqual(len(res["matches"]), 1)
        self.assertEqual(res["matches"][0]["at"], 2000)

    def test_codex_turn_propagates_classified_error(self):
        from mypeople.codex_fork import Codex

        c = Codex.__new__(Codex)
        c.ask = Mock(return_value={})
        c.get = Mock(
            return_value={
                "method": "turn/completed",
                "params": {
                    "threadId": "child",
                    "turn": {
                        "status": "failed",
                        "error": {
                            "message": "The 'gpt-6.2-sol' model is not supported when using Codex with a ChatGPT account."
                        },
                    },
                },
            }
        )
        with self.assertRaisesRegex(ValueError, "^authentication$"):
            c.turn("child", "q")

    def test_desktop_clickable_notifications(self):
        from mypeople.desktop import document

        html = document()
        self.assertIn('tab === "duty"', html)
        src = Path("mypeople/desktop.py").read_text(encoding="utf8")
        self.assertNotIn("osascript", src)
        self.assertIn("BalloonTipClicked", src)

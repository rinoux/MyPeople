import json
import sqlite3
import sys
import tempfile
import unittest
from compression import zstd
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mypeople.index import connect, sync
from mypeople.query import Library
from mypeople.sources import SOURCES


class Local(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.db = self.root / "index.sqlite"
        self.lib = Library(self.root, self.db, SOURCES)
        self.agy = self.write(
            ".gemini/antigravity/brain/a/logs/transcript.jsonl",
            {
                "type": "PLANNER_RESPONSE",
                "content": "验收项目 1234567890 password=hidden123",
                "thinking": "privateThought",
                "tool_calls": [{"name": "check", "args": "privateOutput"}],
            },
        )
        self.write(
            ".codex/sessions/a.jsonl",
            {
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": "项目记录 1234567890",
                },
            },
        )

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        value = (json.dumps(data) + "\n").encode()
        path.write_bytes(zstd.compress(value) if name.endswith(".zstd") else value)
        return path

    def refresh(self):
        with closing(connect(self.db)) as db, patch("sys.platform", "darwin"):
            return sync(db, self.root, SOURCES)

    def test_six_sources(self):
        self.write(
            ".dsh/sessions/a.jsonl.zstd",
            {"type": "user/message", "data": {"content": "项目dsh"}},
        )
        self.write(
            ".claude/projects/a.jsonl",
            {"type": "user", "message": {"role": "user", "content": "项目claude"}},
        )
        self.write(
            ".workbuddy/projects/a.jsonl",
            {
                "sessionId": "a",
                "type": "message",
                "role": "assistant",
                "content": "项目wb",
            },
        )
        with closing(sqlite3.connect(self.root / ".workbuddy/workbuddy.db")) as db:
            db.executescript(
                "create table sessions(id,custom_title,title,cwd,deleted_at);insert into sessions values('a',null,'title','workspace',null);"
            )
        folder = self.root / "Library/Application Support/orca"
        folder.mkdir(parents=True)
        with closing(sqlite3.connect(folder / "agent-session-domain.db")) as db:
            db.executescript("""create table journal_items(session_id,message_role,payload_json,hidden,epoch,ordinal,sequence,revision);
            insert into journal_items values('a','user','{"body":{"blocks":[{"type":"text","text":"项目orca"}]}}',0,1,1,1,1);""")
        self.refresh()
        self.assertEqual(
            {h["source"] for h in self.lib.context_search("项目")["matches"]},
            set(SOURCES),
        )
        self.assertEqual(sum(s["changed"] for s in self.refresh().values()), 0)
        self.assertEqual(
            len(self.lib.context_search("项目", workspace="workspace")["matches"]), 1
        )

    def test_scopes(self):
        self.refresh()
        hit = self.lib.context_search("验收")["matches"][0]
        sid = hit["id"]
        self.assertNotIn("hidden123", hit["excerpt"])
        self.assertEqual(self.lib.context_related(sid)[0]["source"], "codex")
        for term in ("privateThought", "privateOutput", "hidden123"):
            self.assertEqual(self.lib.context_search(term)["matches"], [])
        with self.assertRaises(ValueError):
            Library(self.root, self.db, ["codex"]).context_read(sid)
        with self.assertRaises(ValueError):
            self.lib.context_open(sid, 1)
        opt = Library(self.root, self.db, ["agy"], True)
        self.assertEqual(opt.context_open(sid, 1)["text"], "privateOutput")
        self.agy.write_text("{")
        with self.assertRaises(ValueError):
            opt.context_open(sid, 1)
        self.assertIn(sid, self.refresh()["agy"]["errors"])
        self.assertTrue(self.lib.context_read(sid))
        self.agy.write_text(json.dumps({"type": "USER_INPUT", "content": "已更新"}))
        self.assertTrue(
            self.lib.context_search("已更新", freshness="latest", source="agy")[
                "matches"
            ]
        )
        self.assertFalse(self.lib.context_search("验收")["matches"])
        self.agy.unlink()
        self.assertEqual(self.refresh()["agy"]["removed"], 1)

    async def test_stdio(self):
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "mypeople", "--sources", "agy,codex", "serve"],
            env={"HOME": str(self.root)},
        )
        async with stdio_client(params) as streams, ClientSession(*streams) as client:
            self.assertEqual((await client.initialize()).serverInfo.name, "MyPeople")
            self.assertEqual(len((await client.list_tools()).tools), 6)
            result = await client.call_tool("context_search", {"query": "验收"})
            sid = result.structuredContent["matches"][0]["id"]
            for name in ("read", "related", "resources", "sources"):
                r = await client.call_tool(
                    "context_" + name, {} if name == "sources" else {"session_id": sid}
                )
                self.assertFalse(r.isError)
                self.assertTrue(r.content)
            self.assertTrue(
                (
                    await client.call_tool(
                        "context_open", {"session_id": sid, "idx": 1}
                    )
                ).isError
            )

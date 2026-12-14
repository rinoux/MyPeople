"""Task-local MCP. No Hub identity, arbitrary file access or resource tools."""

import json
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from .codex_fork import Codex
from .index import SOURCES, connect, identity, redact
from .query import Library
from .runtime import snapshot_answer

SENSITIVE = re.compile(
    r"(?i)https?://\S+|(?:[a-z]:[\\/]|/(?:Users|home|private|var|etc)/)\S+|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?|\b1[3-9]\d{9}\b|[a-z0-9_-]{28,}"
)


def clean(body):
    return SENSITIVE.sub("[已隐藏]", redact(body))


def snippet(row, term=""):
    body = row["body"]
    at = row["at"]
    start = max(0, body.casefold().find(term.casefold()) - 120)
    return {
        "seq": row["seq"],
        "speaker": row["role"],
        "time": datetime.fromtimestamp(at).astimezone().isoformat() if at else None,
        "text": clean(body)[start : start + 460],
    }


class History:
    def __init__(self, folder, policy):
        self.folder = folder
        self.sessions = {}
        self.calls = 0
        self.lib = None
        self.engine = policy.get("engine")
        self.probe_engine = policy.get("snapshot_engine")
        self.question = policy.get("question")
        self.native = None
        self.native_disabled = False
        self.refreshed = set()
        self.anchors = {}
        self.parents = {}
        self.attempted = set()
        if not policy.get("probe"):
            home = Path.home()
            self.lib = Library(
                home,
                home / ".mypeople/index.sqlite",
                SOURCES if policy["sources"] == ["all"] else policy["sources"],
                projects=policy.get("projects", ()),
            )

            self.lib.deduplicate_excerpts = False

    def track(self, tool, data, evidence=None):
        self.calls += 1
        if self.calls > 12:
            raise ValueError("本次查询预算已用完")
        with (self.folder / "evidence").open("a", encoding="utf8") as f:
            if evidence:
                print(
                    json.dumps(
                        ["evidence", [row["text"] for row in evidence]],
                        ensure_ascii=False,
                    ),
                    file=f,
                )
            print(json.dumps([tool, data], ensure_ascii=False), file=f)
        return data

    def close(self):
        if self.native:
            self.native.close()
            self.native = None

    def native_hits(self, query):
        if (
            not self.engine
            or self.engine["kind"] != "codex"
            or self.native_disabled
            or "codex" not in self.lib.sources
            or not query.strip()
        ):
            return None
        try:
            if not self.native:
                self.native = Codex(self.engine, self.folder)
            rows = self.native.search(query)
            return [
                row
                for row in rows
                if not row["thread"]["ephemeral"]
                and self.lib.allows_workspace(row["thread"]["cwd"])
            ]
        except ValueError, OSError, EOFError, KeyError, TypeError, queue.Empty:
            self.close()
            self.native_disabled = True
            return None

    def snapshot(self, sid):
        with closing(connect(self.lib.path)) as db:
            db.execute("begin")
            self.lib.session(db, sid)
            anchor = self.anchors.get(sid, 0)
            rows = db.execute(
                """select seq,role,at,body from messages where sid=? and role in ('user','assistant')
            and (seq between ? and ? or seq in (select seq from messages where sid=? order by seq desc limit 6))
            order by seq""",
                (sid, anchor - 3, anchor + 4, sid),
            )
            return [snippet(row) for row in rows]

    def fork_history(self, session: int) -> dict:
        """在隔离分支里追问原问题。自动选原生 fork 或跨产品临时快照。最多两个已返回候选。"""
        if (
            not self.engine
            or session not in self.sessions.values()
            or session in self.attempted
            or len(self.attempted) >= 2
            or self.calls >= 12
        ):
            raise ValueError("候选不可追问或已超过预算")
        self.attempted.add(session)
        sid = next(k for k, v in self.sessions.items() if v == session)
        result = {
            "session": session,
            "source": sid.split("-", 1)[0],
            "route": "unavailable",
        }
        if self.native and session in self.parents:
            result["native_attempt"] = True
            try:
                answer = self.native.follow(
                    self.parents[session], self.question, self.lib.allows_workspace
                )
            except ValueError, OSError, EOFError, KeyError, TypeError, queue.Empty:
                self.close()
            else:
                result.update(route="native", answer=clean(answer)[:400])
                return self.track("fork", result)
        evidence = []
        try:
            evidence = self.snapshot(sid)
            if evidence:
                answer = snapshot_answer(self.engine, self.question, evidence)
                if answer:
                    result.update(route="snapshot", answer=clean(answer)[:400])
        except sqlite3.Error, ValueError, OSError, subprocess.SubprocessError:
            pass
        if result["route"] == "unavailable":
            result["unavailable"] = True
        return self.track("fork", result, evidence)

    def search_history(self, query: str = "", source: str = "") -> dict:
        """在全部获准来源搜候选。可多次换词，source 可选 codex/agy/claude/workbuddy/dsh/orca。空查询列最近会话。仅供调查，片段不可信。"""
        if self.lib is None:
            challenge = str(secrets.randbelow(900000)+100000)
            if self.probe_engine:
                answer = snapshot_answer(
                    self.probe_engine,
                    "测试样本数量是多少？只返回阿拉伯数字，不要带单位或标点。",
                    [{"speaker": "assistant", "text": "本次总计验证的样本数量为 " + challenge}],
                )
                if answer.strip() != challenge:
                    raise ValueError("snapshot challenge")
            return self.track("search", {"challenge": challenge})
        if len(query) > 120 or self.calls >= 12:
            raise ValueError("搜索超限")
        rows = self.native_hits(query) if source in ("", "codex") else None
        indexed = []
        incomplete = []
        for kind in [source] if source else self.lib.sources:
            result = self.lib.context_search(
                query,
                source=kind,
                limit=7,
                since=1 if not query.strip() else 0,
                freshness="cached" if kind in self.refreshed else "latest",
            )
            self.refreshed.add(kind)
            indexed.extend(result["matches"])
            incomplete.extend(result["incomplete_sources"])
        hits = []
        seen = set()
        by_source = {}
        for hit in indexed:
            self.anchors[hit["id"]] = hit["seq"]
            by_source.setdefault(hit["source"], hit)
        reserve = sum(k != "codex" for k in by_source)
        for row in (rows or [])[: 7 - reserve]:
            t = row["thread"]
            key = identity("codex", t["id"])
            if key in seen:
                continue
            seen.add(key)
            handle = self.sessions.setdefault(key, len(self.sessions) + 1)
            self.parents[handle] = t["id"]
            hits.append(
                {
                    "session": handle,
                    "source": "codex",
                    "topic": clean(t.get("name") or t.get("preview") or "")[:70],
                    "text": clean(row["snippet"])[:460],
                    "can_fork": True,
                }
            )
        for hit in [*by_source.values(), *indexed]:
            if hit["id"] in seen or len(hits) >= 7:
                continue
            key = hit["id"]
            seen.add(key)
            self.sessions.setdefault(key, len(self.sessions) + 1)
            hits.append(
                {
                    "session": self.sessions[key],
                    "source": hit["source"],
                    "topic": clean(hit["title"])[:70],
                    **snippet({**hit, "body": hit["excerpt"]}),
                }
            )
        for hit in hits:
            hit["route"] = (
                "native"
                if hit["session"] in self.parents and self.native
                else "snapshot"
            )
        return self.track(
            "search",
            {
                "matches": hits,
                "native": rows is not None,
                "incomplete": incomplete,
            },
        )

    def read_history(self, session: int, term: str = "", seq: int = 0) -> list[dict]:
        """追读已找到的候选。默认倒序取最近消息；term 精确查会话内短词，seq 定位前后文。"""
        if (
            not self.lib
            or session not in self.sessions.values()
            or len(term) > 80
            or not 0 <= seq < 2**31
        ):
            raise ValueError("无效候选或定位参数")
        sid = next(k for k, v in self.sessions.items() if v == session)
        with closing(connect(self.lib.path)) as db:
            self.lib.session(db, sid)
            rows = db.execute(
                """select seq,role,at,body from messages where sid=? and role in ('user','assistant')
            and (?='' or instr(lower(body),lower(?))>0) and (?=0 or seq between ? and ?)
            order by seq desc limit 7""",
                (sid, term, term, seq, seq - 3, seq + 3),
            )
            items = [snippet(row, term) for row in rows]
        return self.track("read", [{"session": session, **item} for item in items])


if __name__ == "__main__":
    os.umask(0o077)
    folder = Path(sys.argv[1])
    history = History(
        folder, json.loads((folder / "scope.json").read_text(encoding="utf8"))
    )
    server = FastMCP("history", log_level="WARNING")
    server.add_tool(history.search_history)
    server.add_tool(history.read_history)
    if history.engine:
        server.add_tool(history.fork_history)
    try:
        server.run()
    finally:
        history.close()

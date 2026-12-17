"""Task-local MCP. No Hub identity, arbitrary file access or resource tools."""

import json
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from datetime import datetime
from functools import wraps
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from . import native as providers
from .codex_fork import Codex
from .dialogue import DEADLINE, MAX_CANDIDATES
from .index import SOURCES, connect, identity, redact, sync
from .live_fork import ask_owner
from .native_fork import follow, seeded_answer
from .query import Library
from .reply_policy import codex_path
from .runtime import AgentRuntime, snapshot_answer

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


def measured(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        phase = {
            "search_history": "search",
            "fork_history": "verify",
            "read_history": "read",
        }.get(method.__name__)
        if phase and self.lib is not None:
            with (self.folder / "phases").open("a") as stream:
                count = len(getattr(self, "sessions", ())) if phase == "verify" else 0
                print(f"verify:{count}" if count else phase, file=stream)
        start = time.perf_counter()
        try:
            return method(self, *args, **kwargs)
        finally:
            end = time.perf_counter()
            if phase and self.lib is not None:
                with (self.folder / "phases").open("a") as stream:
                    print("review", file=stream)
            with (self.folder / "timings").open("a", encoding="utf8") as f:
                print(json.dumps([method.__name__, start, end]), file=f)

    return call


class History:
    def __init__(self, folder, policy):
        self.folder = folder
        self.sessions = {}
        self.lib = None
        self.engine = policy.get("engine")
        self.adapter = AgentRuntime.select(self.engine) if self.engine else None
        self.probe_engine = policy.get("snapshot_engine")
        self.question = policy.get("question")
        self.live = policy.get("live", False)
        self.native = None
        self.native_disabled = False
        self.refreshed = set()
        self.anchors = {}
        self.terms = {}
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
            candidate = policy.get("candidate")
            if candidate:
                sid, parent, anchor = candidate
                if sid.split("-", 1)[0] in self.lib.sources:
                    self.sessions[sid] = 1
                    self.anchors[sid] = anchor
                    if (
                        parent
                        and self.adapter.native_source == "codex"
                        and sid == identity("codex", parent)
                    ):
                        self.parents[1] = parent

    def track(self, tool, data, evidence=None):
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

    @measured
    def native_hits(self, query):
        if (
            not self.engine
            or self.native_disabled
            or "codex" not in self.lib.sources
            or not query.strip()
        ):
            return None
        try:
            if not self.native:
                engine = self.engine
                if engine["kind"] != "codex":
                    exe = codex_path()
                    if not exe or not (self.lib.home / ".codex").is_dir():
                        return None
                    engine = {"exe": str(exe)}
                self.native = Codex(engine, self.folder)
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

    def remember(self, sid, parent):
        with (self.folder / "selected").open("a", encoding="utf8") as f:
            print(json.dumps([sid, parent, self.anchors.get(sid, 0)]), file=f)

    def ensure_local(self, sid):
        kind = sid.split("-", 1)[0]
        if kind not in self.lib.sources:
            raise ValueError("scope")
        if kind not in self.refreshed:
            with closing(connect(self.lib.path)) as db:
                sync(db, self.lib.home, [kind], self.lib.allows_workspace)
            self.refreshed.add(kind)

    def snapshot(self, sid):
        self.ensure_local(sid)
        with closing(connect(self.lib.path)) as db:
            db.execute("begin")
            self.lib.session(db, sid)
            anchor = self.anchors.get(sid, 0)
            if not anchor and sid in self.terms:
                match = db.execute(
                    "select seq from messages where sid=? and instr(lower(body),lower(?))>0 order by seq desc limit 1",
                    (sid, self.terms[sid]),
                ).fetchone()
                if match:
                    anchor = self.anchors[sid] = match["seq"]
            rows = db.execute(
                """select seq,role,at,body from messages where sid=? and role in ('user','assistant')
            and (seq between ? and ? or seq in (select seq from messages where sid=? order by seq desc limit 6))
            order by seq""",
                (sid, anchor - 3, anchor + 4, sid),
            )
            return [snippet(row) for row in rows]

    @measured
    def fork_history(self, session: int) -> dict:
        """在隔离分支里追问原问题。自动选原生 fork 或跨产品临时快照。每个候选只需核验一次。"""
        if (
            not self.engine
            or session not in self.sessions.values()
            or session in self.attempted
        ):
            raise ValueError("候选不可追问或已核验")
        self.attempted.add(session)
        sid = next(k for k, v in self.sessions.items() if v == session)
        result = {
            "session": session,
            "source": sid.split("-", 1)[0],
            "route": "unavailable",
        }
        if session not in self.parents and self.engine["kind"] in (
            "codex",
            "workbuddy",
            "agy",
            "claude",
        ):
            try:
                target = providers.parent(self.lib, sid, self.engine)
                if target and self.engine["kind"] == "codex":
                    self.parents[session] = target[0]
                elif target:
                    result["native_attempt"] = True
                    answer = follow(self.engine, target, self.question)
                    result.update(route="native", answer=clean(answer)[:400])
                    self.remember(sid, None)
                    return self.track("fork", result)
            except providers.ERRORS as exc:
                result["fallback"] = type(exc).__name__
        if session in self.parents:
            result["native_attempt"] = True
            try:
                if self.live and len(self.attempted) == 1:
                    answer, result["continued"] = ask_owner(
                        self.live, self.parents[session]
                    )
                else:
                    if not self.native:
                        self.native = Codex(self.engine, self.folder)
                    answer = self.native.follow(
                        self.parents[session], self.question, self.lib.allows_workspace
                    )
            except (
                ValueError,
                OSError,
                EOFError,
                KeyError,
                TypeError,
                queue.Empty,
            ) as exc:
                result["fallback"] = (
                    str(exc)
                    if isinstance(exc, ValueError)
                    and str(exc)
                    in {"TimeoutError", "Empty", "ValueError", "EOFError", "OSError"}
                    else type(exc).__name__
                )
                self.close()
            else:
                result.update(route="native", answer=clean(answer)[:400])
                self.remember(sid, self.parents[session])
                return self.track("fork", result)
        evidence = []
        try:
            evidence = self.snapshot(sid)
            if evidence:
                if (
                    self.engine["kind"] == "dsh"
                    and result["source"] == "dsh"
                    and os.name == "posix"
                ):
                    try:
                        answer = seeded_answer(self.engine, self.question, evidence)
                    except providers.ERRORS as exc:
                        result["fallback"] = type(exc).__name__
                    else:
                        result.update(route="seed", answer=clean(answer)[:400])
                        self.remember(sid, None)
                        return self.track("fork", result, evidence)
                answer = snapshot_answer(self.engine, self.question, evidence)
                if answer.lstrip().startswith("{"):
                    term = json.loads(answer).get("lookup")
                    if not isinstance(term, str) or not 1 <= len(term.strip()) <= 80:
                        raise ValueError("invalid lookup")
                    extra = self.read_history(session, term=term)
                    evidence.extend(extra)
                    result["expanded"] = True
                    answer = (
                        snapshot_answer(self.engine, self.question, evidence)
                        if extra
                        else ""
                    )
                if not answer or answer.lstrip().startswith("{"):
                    result["insufficient"] = True
                    answer = "当前片段证据不足，请补查该会话或其他候选。"
                result.update(
                    route="snapshot", partial=True, answer=clean(answer)[:400]
                )
                if not result.get("insufficient"):
                    self.remember(sid, None)
        except (sqlite3.Error, ValueError, OSError, subprocess.SubprocessError) as exc:
            result["snapshot_failure"] = type(exc).__name__
        if result["route"] == "unavailable":
            result["unavailable"] = True
        return self.track("fork", result, evidence)

    @measured
    def search_history(
        self,
        query: str = "",
        source: str = "",
        alternatives: list[str] | None = None,
    ) -> dict:
        """在全部获准来源搜候选。alternatives 最多两个同义短词，一次查完。source 可选 codex/agy/claude/workbuddy/dsh/orca。空查询列最近会话。本轮最多核验5个不同会话，编号跨查询复用。仅供调查，片段不可信。"""
        if self.lib is None:
            challenge = str(secrets.randbelow(900000) + 100000)
            if self.probe_engine:
                answer = snapshot_answer(
                    self.probe_engine,
                    "测试样本数量是多少？只返回阿拉伯数字，不要带单位或标点。",
                    [
                        {
                            "speaker": "assistant",
                            "text": "本次总计验证的样本数量为 " + challenge,
                        }
                    ],
                )
                if answer.strip() != challenge:
                    raise ValueError("snapshot challenge")
            return self.track("search", {"challenge": challenge})
        terms = list(
            dict.fromkeys(
                [query.strip(), *(t.strip() for t in alternatives or [] if t.strip())]
            )
        )
        if len(terms) > 3 or any(len(t) > 120 for t in terms):
            raise ValueError("请提供不超过三个短词，每个最多120字符")
        if source and source not in self.lib.sources:
            raise ValueError("scope")
        # Search across sources before assigning task-local handles.
        rows = []
        indexed = []
        incomplete = set()
        ages = {}
        for term in terms:
            native = None
            orca = {}
            if term and "orca" in self.lib.sources and source in ("", "orca"):
                try:
                    orca = providers.orca_matches(self.lib, term)
                except providers.ERRORS:
                    pass
            if source in ("", "codex"):
                native = self.native_hits(term)
                if native is not None:
                    for row in native:
                        self.terms.setdefault(
                            identity("codex", row["thread"]["id"]), term
                        )
                    rows.extend(native)
            kinds = [source] if source else self.lib.sources
            if source == "orca":
                for provider in orca:
                    if provider != "orca":
                        indexed.extend(
                            providers.matches(self.lib, provider, term, orca)
                        )
            for kind in kinds:
                if kind == "codex" and native:
                    continue
                found = providers.matches(self.lib, kind, term, orca)
                if found:
                    indexed.extend(found)
                    continue
                result = self.lib.context_search(
                    term,
                    source=kind,
                    limit=MAX_CANDIDATES,
                    since=1 if not term else 0,
                    freshness="cached" if kind in self.refreshed else "auto",
                )
                self.refreshed.add(kind)
                if result.get("sync_ms"):
                    with (self.folder / "sync").open("a", encoding="utf8") as f:
                        print(json.dumps([kind, result["sync_ms"]]), file=f)
                ages.update(result.get("indexed_at", {}))
                indexed.extend(result["matches"])
                incomplete.update(result["incomplete_sources"])
        pool = {}
        parents = {}
        for row in rows:
            t = row["thread"]
            key = identity("codex", t["id"])
            if self.adapter.native_source == "codex":
                parents[key] = t["id"]
            pool.setdefault(
                key,
                (
                    t.get("updatedAt") or 0,
                    {
                        "source": "codex",
                        "topic": clean(t.get("name") or t.get("preview") or "")[:70],
                        "text": clean(row["snippet"])[:460],
                        "can_fork": key in parents,
                        "search": "thread/search",
                    },
                ),
            )
        for hit in indexed:
            key = hit["id"]
            if key in pool:
                continue
            self.anchors.setdefault(key, hit["seq"])
            pool[key] = (
                hit.get("updated") or hit.get("at") or 0,
                {
                    "source": hit["source"],
                    "topic": clean(hit["title"])[:70],
                    "search": hit.get("provider", "index"),
                    **snippet({**hit, "body": hit["excerpt"]}),
                },
            )

        def rank(key):
            updated, hit = pool[key]
            text = (hit["topic"] + " " + hit["text"]).casefold()
            return (sum(term.casefold() in text for term in terms), updated)

        hits = []
        for sid in sorted(pool, key=rank, reverse=True):
            if sid not in self.sessions and len(self.sessions) >= MAX_CANDIDATES:
                continue
            handle = self.sessions.setdefault(sid, len(self.sessions) + 1)
            if sid in parents:
                self.parents[handle] = parents[sid]
            hit = pool[sid][1]
            hit["session"] = handle
            hits.append(hit)
            try:
                rows = self.snapshot(sid)
                anchor = self.anchors.get(sid, 0)
                nearby = [r for r in rows if r["seq"] in (anchor - 1, anchor + 1)]
                hit["snapshot"] = list(
                    {r["seq"]: r for r in nearby + rows[-2:]}.values()
                )
            except ValueError, OSError, sqlite3.Error, TypeError:
                hit["snapshot"] = []
                incomplete.add(hit["source"])
            hit["route"] = "snapshot"
            if (
                self.engine
                and self.engine["kind"] == hit["source"] == "dsh"
                and os.name == "posix"
            ):
                hit["route"] = "seed/snapshot"
            elif hit["session"] in self.parents and self.native:
                hit["route"] = "native"
            elif (
                self.engine
                and hit["source"] in (self.engine["kind"], "orca")
                and self.engine["kind"] in ("claude", "agy", "codex", "workbuddy")
            ):
                hit["route"] = "native/snapshot"
        return self.track(
            "search",
            {
                "matches": hits,
                "candidate_limit_reached": len(self.sessions) >= MAX_CANDIDATES,
                "native": any(h["search"] != "index" for h in hits),
                "incomplete": sorted(incomplete),
                "indexed_at": ages,
            },
        )

    @measured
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
        self.ensure_local(sid)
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
    policy = json.loads((folder / "scope.json").read_text(encoding="utf8"))
    DEADLINE.set(policy.get("deadline"))
    history = History(folder, policy)
    server = FastMCP("history", log_level="WARNING")
    server.add_tool(history.search_history)
    server.add_tool(history.read_history)
    if history.engine:
        server.add_tool(history.fork_history)
    try:
        server.run()
    finally:
        history.close()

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
from .runtime import NETWORK_PROGRESS, AgentRuntime, snapshot_answer

SENSITIVE = re.compile(
    r"(?i)https?://\S+|(?:[a-z]:[\\/]|/(?:Users|home|private|var|etc)/)\S+|[\w.+-]+@[\w.-]+\.\w+|(?<!\d)(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?|\b1[3-9]\d{9}\b|[a-z0-9_-]{28,}"
)


def clean(body):
    return SENSITIVE.sub("[已隐藏]", redact(body))


def snippet(row, *, full=False):
    body = clean(row["body"])
    at = row["at"]
    return {
        "seq": row["seq"],
        "speaker": row["role"],
        "time": datetime.fromtimestamp(at).astimezone().isoformat() if at else None,
        "text": body if full else body[:460],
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
        result = None
        try:
            result = method(self, *args, **kwargs)
            return result
        finally:
            end = time.perf_counter()
            if phase and self.lib is not None:
                if result is None or (phase == "verify" and result.get("unavailable")):
                    outcome = "tool_error"
                elif phase == "read" and result and result[0].get("already_read"):
                    outcome = "already_read"
                elif not result or (phase == "search" and not result.get("matches")):
                    outcome = "no_matches"
                else:
                    outcome = "review"
                with (self.folder / "phases").open("a") as stream:
                    print(outcome, file=stream)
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
        self.handles = {}
        self.read_rows = {}
        self.pages = {}
        self.live_used = False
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
                    self.handles[sid] = self.sessions[sid] = 1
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

    def resolve_session(self, session):
        # Paging changes the visible candidates, not the handles issued in this task.
        for sid, handle in self.handles.items():
            if handle == session:
                return sid
        raise ValueError(
            "编号未在本轮返回，请核对搜索结果中的 session，不要重复无效调用"
        )

    @measured
    def fork_history(self, session: int) -> dict:
        """在隔离分支里核验本轮任一已返回的候选。优先原生 fork，否则使用脱敏快照。"""
        if not self.engine:
            raise ValueError("请使用当前搜索结果的候选编号")
        sid = self.resolve_session(session)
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
                    result.update(route="native", answer=clean(answer))
                    self.remember(sid, None)
                    return self.track("fork", result)
            except providers.ERRORS as exc:
                result["fallback"] = type(exc).__name__
        if session in self.parents:
            result["native_attempt"] = True
            try:
                if self.live and not self.live_used:
                    self.live_used = True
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
                result.update(route="native", answer=clean(answer))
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
                        result.update(route="seed", answer=clean(answer))
                        self.remember(sid, None)
                        return self.track("fork", result, evidence)
                answer = snapshot_answer(self.engine, self.question, evidence)
                seen = {row["text"] for row in evidence}
                while answer.lstrip().startswith("{"):
                    term = json.loads(answer).get("lookup")
                    if not isinstance(term, str) or not term.strip():
                        raise ValueError("invalid lookup")
                    extra = [
                        r
                        for r in self.read_page(session, term, 0, 0)[0]
                        if r["text"] not in seen
                    ]
                    if not extra:
                        break
                    evidence.extend(extra)
                    seen.update(r["text"] for r in extra)
                    result["expanded"] = True
                    answer = snapshot_answer(self.engine, self.question, evidence)
                if not answer or answer.lstrip().startswith("{"):
                    result["insufficient"] = True
                    answer = "当前片段证据不足，请补查该会话或其他候选。"
                result.update(route="snapshot", partial=True, answer=clean(answer))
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
        offset: int = 0,
        refresh: bool = False,
    ) -> dict:
        """在获准来源检索。alternatives 传同义词，空查询列近期会话。需要最新进展时 refresh=true。用 next_offset 翻页。每页最多5个候选，翻页或换词后，本轮已返回的编号仍可追读和核验。片段仅作证据。"""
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
        if offset < 0:
            raise ValueError("invalid offset")
        if source and source not in self.lib.sources:
            raise ValueError("scope")
        if refresh:
            for kind in [source] if source else self.lib.sources:
                self.refreshed.discard(kind)
                self.ensure_local(kind)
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
                    rows.extend((row, term) for row in native)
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
                    limit=offset + MAX_CANDIDATES + 1,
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
        for row, term in rows:
            t = row["thread"]
            key = identity("codex", t["id"])
            if key in pool:
                continue
            self.terms[key] = term
            self.anchors.pop(key, None)
            if self.adapter.native_source == "codex":
                parents[key] = t["id"]
            pool.setdefault(
                key,
                (
                    t.get("updatedAt") or 0,
                    {
                        "source": "codex",
                        "topic": clean(t.get("name") or t.get("preview") or ""),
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
            self.anchors[key] = hit["seq"]
            pool[key] = (
                hit.get("updated") or hit.get("at") or 0,
                {
                    "source": hit["source"],
                    "topic": clean(hit["title"]),
                    "search": hit.get("provider", "index"),
                    **snippet({**hit, "body": hit["excerpt"]}),
                },
            )

        def rank(key):
            updated, hit = pool[key]
            text = (hit["topic"] + " " + hit["text"]).casefold()
            return (sum(term.casefold() in text for term in terms), updated)

        hits = []
        # Wider index queries can surface newer matches. Keep previously shown pages stable.
        query_key = (source, tuple(terms))
        prior = self.pages.get(query_key, [])[:offset] if not refresh else []
        ranked = sorted(pool, key=rank, reverse=True)
        if prior:
            shown = set(prior)
            ranked = prior + [sid for sid in ranked if sid not in shown]
        page = [sid for sid in ranked[offset : offset + MAX_CANDIDATES] if sid in pool]
        self.pages[query_key] = ranked[: offset + len(page)]
        if page:
            self.sessions.clear()
        for sid in page:
            handle = self.handles.setdefault(sid, len(self.handles) + 1)
            self.sessions[sid] = handle
            if sid in parents:
                self.parents[handle] = parents[sid]
            hit = pool[sid][1]
            hit["session"] = handle
            hits.append(hit)
            try:
                rows = self.snapshot(sid)
                hit["snapshot"] = rows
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
                "candidate_limit_reached": len(pool) > MAX_CANDIDATES,
                "next_offset": offset + len(page)
                if page and offset + len(page) < len(ranked)
                else None,
                "project_scoped": bool(self.lib.projects),
                "native": any(h["search"] != "index" for h in hits),
                "incomplete": sorted(incomplete),
                "indexed_at": ages,
            },
        )

    @measured
    def read_history(
        self, session: int, term: str = "", seq: int = 0, before: int = 0
    ) -> list[dict]:
        """追读已找到的候选。每页倒序最多7条完整脱敏消息；before 传上页最小 seq 继续向前读，term 精确查词，seq 定位前后文。already_read 表示本页已读，确需更早记录时把 next_before 传给 before。"""
        page, more = self.read_page(session, term, seq, before)
        if page and all(
            self.read_rows.get((session, row["seq"])) == row for row in page
        ):
            hint = {
                "session": session,
                "already_read": True,
                "seen_seq": [row["seq"] for row in page],
                "hint": "本页全部已读。请用已有证据回答，仍缺少事实时明确说明，勿重复查询。",
            }
            if more:
                hint["next_before"] = page[-1]["seq"]
            return [hint]
        for row in page:
            self.read_rows[session, row["seq"]] = row
        return self.track("read", page)

    def read_page(self, session, term, seq, before):
        if not self.lib or not 0 <= before < 2**63 or not 0 <= seq < 2**31:
            raise ValueError("无效候选或定位参数")
        sid = self.resolve_session(session)
        self.ensure_local(sid)
        with closing(connect(self.lib.path)) as db:
            self.lib.session(db, sid)
            rows = db.execute(
                """select seq,role,at,body from messages where sid=? and role in ('user','assistant')
            and (?='' or instr(lower(body),lower(?))>0) and (?=0 or seq between ? and ?)
            and (?=0 or seq<?) order by seq desc limit 8""",
                (sid, term, term, seq, seq - 3, seq + 3, before, before),
            )
            items = rows.fetchall()
        return [
            {"session": session, **snippet(row, full=True)} for row in items[:7]
        ], len(items) > 7


if __name__ == "__main__":
    os.umask(0o077)
    folder = Path(sys.argv[1])
    policy = json.loads((folder / "scope.json").read_text(encoding="utf8"))
    DEADLINE.set(policy.get("deadline"))

    def network_progress(phase):
        with (folder / "phases").open("a") as stream:
            print(phase, file=stream)

    NETWORK_PROGRESS.set(network_progress)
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

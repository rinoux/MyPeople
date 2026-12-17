"""Source-side discovery. Resolve native identifiers only against permitted sessions."""

import json
import os
import sqlite3
import subprocess
import sys
from compression import zstd
from pathlib import Path
from uuid import UUID

from . import NO_WINDOW
from .dialogue import remaining
from .engines import launcher
from .index import identity
from .proxy import agent_env
from .sources import SOURCES, readonly

ERRORS = (
    OSError,
    IndexError,
    EOFError,
    zstd.ZstdError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    sqlite3.Error,
    subprocess.SubprocessError,
)
PROVIDERS = {"antigravity": "agy", "codebuddy": "workbuddy", "claude-code": "claude"}


def orca_db(home):
    if sys.platform == "darwin":
        return home / "Library/Application Support/orca/agent-session-domain.db"
    base = os.environ.get("APPDATA" if os.name == "nt" else "XDG_CONFIG_HOME")
    return (Path(base) if base else home / ".config") / "orca/agent-session-domain.db"


def binding(record):
    item = json.loads(record)
    chain = item.get("providerHandleChain")
    if not chain:
        return None
    handle = chain[-1]["handle"]
    kind = handle.get("agent") or handle.get("provider") or item["provider"]
    key = handle.get("threadId") or handle.get("nativeId") or handle.get("sessionId")
    return PROVIDERS.get(kind, kind), key


def orca_matches(lib, term):
    path = orca_db(lib.home)
    if not path.is_file() or lib.home != Path.home():
        return {}
    cmd = launcher("orca")
    if not cmd:
        return {}
    cmd += [
        "search",
        "--environment",
        "local",
        "--scope",
        "conversation",
        "--limit",
        "32",
        "--json",
        "--query",
        term,
    ]
    for root in lib.projects:
        cmd.extend(["--path", str(root)])
    hits = set()
    cursors = set()
    cursor = None
    while True:
        try:
            page = json.loads(
                subprocess.check_output(
                    cmd + (["--cursor", cursor] if cursor else []),
                    env=agent_env(),
                    timeout=remaining(30),
                    stderr=subprocess.DEVNULL,
                    creationflags=NO_WINDOW,
                )
            )["result"]
        except ERRORS:
            if hits:
                break
            raise
        for row in page["hits"]:
            if lib.allows_workspace(row["cwd"]):
                kind = row["agent"]
                hits.add((PROVIDERS.get(kind, kind), row["sessionId"]))
        cursor = page.get("nextCursor")
        if not cursor or cursor in cursors:
            break
        cursors.add(cursor)
    grouped = {}
    for kind, key in hits:
        if kind in lib.sources:
            grouped.setdefault(kind, set()).add(key)
    with readonly(path) as db:
        for sid, record in db.execute(
            "select session_id,record_json from agent_session_records"
        ):
            key = binding(record)
            if (key and key[0] in lib.sources and key in hits) or ("orca", sid) in hits:
                grouped.setdefault("orca", set()).add(sid)
    return grouped


def provider_ids(lib, source, term):
    home = lib.home
    fts = '"' + term.replace('"', '""') + '"'
    if source == "agy":
        for folder in ("antigravity-cli", "antigravity"):
            path = home / ".gemini" / folder / "conversation_summaries.db"
            if path.is_file():
                with readonly(path) as db:
                    for (sid,) in db.execute(
                        "select distinct conversation_id from conversations_fts where conversations_fts match ? and not archived",
                        (fts,),
                    ):
                        yield sid
    elif source == "workbuddy":
        path = home / ".workbuddy/workbuddy.db"
        if path.is_file():
            with readonly(path) as db:
                for (sid,) in db.execute(
                    "select id from sessions where deleted_at is null and instr(lower(coalesce(custom_title,title)),lower(?))>0",
                    (term,),
                ):
                    yield sid
    elif source == "dsh":
        path = Path(
            os.environ.get("MYPEOPLE_DSH_INDEX", home / ".dsh/session-query.sqlite")
        )
        if path.is_file() and path.is_absolute():
            with readonly(path) as db:
                if db.execute("pragma application_id").fetchone()[0] != 0x44534851:
                    return
                for (sid,) in db.execute(
                    "select distinct session_id from persisted_docs where persisted_docs match ? and type in ('user/message','assistant/message')",
                    (fts,),
                ):
                    yield sid


def key_id(kind, key):
    path = Path(key)
    if kind == "agy":
        return path.parts[3]
    if kind == "dsh":
        return path.parent.name
    if kind in ("workbuddy", "claude"):
        return path.stem
    return key


def matches(lib, kind, term, orca=None):
    if not term or kind not in lib.sources:
        return []
    try:
        ids = set(provider_ids(lib, kind, term))
        route = {"workbuddy": "titles", "agy": "fts", "dsh": "fts"}.get(kind)
        if not ids and orca:
            ids = orca.get(kind, set())
            route = "orca search"
        if not ids:
            return []
        hits = []
        for s in SOURCES[kind](lib.home):
            if key_id(kind, s.key) not in ids or not lib.allows_workspace(s.workspace):
                continue
            # Verify against the visible transcript, never expose provider snippets or tool events.
            seq = 0
            best = None
            for role, at, body in s.events():
                if role not in ("user", "assistant") or not body.strip():
                    continue
                seq += 1
                pos = body.casefold().find(term.casefold())
                if pos >= 0 or (not best and term.casefold() in s.title.casefold()):
                    best = {
                        "id": identity(kind, s.key),
                        "source": kind,
                        "seq": seq,
                        "at": at,
                        "role": role,
                        "title": s.title,
                        "excerpt": body[max(0, pos - 90) : pos + 230],
                        "provider": route,
                        "updated": s.updated,
                    }
            if best:
                hits.append(best)
        return hits
    except ERRORS:
        return []


def resolve(lib, sid, engine):
    kind = sid.split("-", 1)[0]
    if kind not in lib.sources or kind not in (engine["kind"], "orca"):
        return None
    for session in SOURCES[kind](lib.home):
        if identity(kind, session.key) != sid:
            continue
        if not lib.allows_workspace(session.workspace):
            return None
        if kind == "orca":
            with readonly(orca_db(lib.home)) as db:
                row = db.execute(
                    "select record_json from agent_session_records where session_id=?",
                    (session.key,),
                ).fetchone()
                target = binding(row[0]) if row else None
            if (
                not target
                or target[0] != engine["kind"]
                or target[0] not in lib.sources
            ):
                return None
            for origin in SOURCES[target[0]](lib.home):
                if key_id(target[0], origin.key) == target[1] and lib.allows_workspace(
                    origin.workspace
                ):
                    return origin
            return None
        return session
    return None


def parent(lib, sid, engine):
    kind = engine["kind"]
    item = resolve(lib, sid, engine)
    if not item:
        return None
    key = key_id(kind, item.key)
    if str(UUID(key)) != key:
        return None
    if kind == "codex":
        return key, None
    path = lib.home / item.key
    if kind == "agy" and path.parts[len(lib.home.parts) + 1] != "antigravity-cli":
        return None
    if kind == "claude":
        if (
            not Path(item.workspace).is_absolute()
            or path.parent.parent != lib.home / ".claude/projects"
        ):
            return None
        if (
            os.environ.get("CLAUDE_CONFIG_DIR")
            and Path(os.environ["CLAUDE_CONFIG_DIR"]).resolve()
            != (lib.home / ".claude").resolve()
        ):
            return None
        workspace = Path(item.workspace)
        if not workspace.is_dir():
            return None
        return key, workspace
    if kind == "workbuddy":
        with path.open("rb") as f:
            if json.loads(f.readline()).get("sessionId") != key:
                return None
    return key, path

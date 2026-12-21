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
from .sources import SOURCES, agy, claude, codex, dsh, orca, readonly, workbuddy

ORCA_MAX_PAGES = 5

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
    if lib.orca_unavailable:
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
    pages = 0
    while True:
        try:
            page = json.loads(
                subprocess.check_output(
                    cmd + (["--cursor", cursor] if cursor else []),
                    env=agent_env(),
                    timeout=remaining(30),
                    stderr=subprocess.PIPE,
                    creationflags=NO_WINDOW,
                )
            )
            if page.get("error", {}).get("code") == "runtime_unavailable":
                lib.orca_unavailable = True
                break
            page = page["result"]
            pages += 1
        except subprocess.CalledProcessError as exc:
            for data in (exc.output, exc.stderr):
                try:
                    if json.loads(data)["error"]["code"] == "runtime_unavailable":
                        lib.orca_unavailable = True
                        break
                except ValueError, TypeError, KeyError:
                    continue
            if hits or lib.orca_unavailable:
                break
            raise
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
        if pages >= ORCA_MAX_PAGES:
            lib.native_incomplete.add("orca")
            break
        cursors.add(cursor)
    if not hits:
        return {}
    grouped = {}
    for kind, key in hits:
        if kind in lib.sources:
            grouped.setdefault(kind, set()).add(key)
    external_keys = sorted({key for kind, key in hits if kind != "orca"})
    if external_keys:
        with readonly(path) as db:
            if all(
                k.isascii() and '"' not in k and "\\" not in k for k in external_keys
            ):
                rows = db.execute(
                    """select session_id,record_json from agent_session_records
                    where exists(select 1 from json_each(?) where instr(record_json,value)>0)""",
                    (json.dumps(external_keys),),
                )
            else:
                rows = db.execute(
                    "select session_id,record_json from agent_session_records"
                )
            for sid, record in rows:
                key = binding(record)
                if key and key[0] in lib.sources and key in hits:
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
    return matches_many(lib, kind, {term: orca})[term]


def matches_many(lib, kind, queries):
    hits = {term: [] for term in queries}
    if kind not in lib.sources:
        return hits
    targets = {}
    for term, orca_hits in queries.items():
        if not term:
            continue
        try:
            ids = set(provider_ids(lib, kind, term))
        except ERRORS:
            lib.native_incomplete.add(kind)
            continue
        route = {"workbuddy": "titles", "agy": "fts", "dsh": "fts"}.get(kind)
        if not ids and orca_hits:
            ids = orca_hits.get(kind, set())
            route = "orca search"
        for key in ids:
            targets.setdefault(key, []).append((term, term.casefold(), route))
    if not targets:
        return hits
    files = kind in ("agy", "workbuddy", "dsh", "claude")
    selection = (
        {
            "ids": set(targets),
            "cache": lib.session_paths,
            "incomplete": lib.native_incomplete,
        }
        if files
        else {}
    )
    if kind == "orca":
        selection = {"ids": set(targets)}
    try:
        with lib.workspace_cache():
            for s in SOURCES[kind](lib.home, **selection):
                terms = targets.get(key_id(kind, s.key))
                if not terms or not lib.allows_workspace(s.workspace):
                    continue
                try:
                    # Verify all keywords in one pass over the visible transcript.
                    seq = 0
                    best = {}
                    sid = identity(kind, s.key)
                    title = s.title.casefold()
                    for role, at, body in s.events():
                        if role not in ("user", "assistant") or not body.strip():
                            continue
                        seq += 1
                        folded = body.casefold()
                        for term, needle, route in terms:
                            pos = folded.find(needle)
                            if pos >= 0 or (term not in best and needle in title):
                                best[term] = {
                                    "id": sid,
                                    "source": kind,
                                    "seq": seq,
                                    "at": at,
                                    "role": role,
                                    "title": s.title,
                                    "excerpt": body[max(0, pos - 90) : pos + 230],
                                    "provider": route,
                                    "updated": s.updated,
                                }
                except ERRORS:
                    lib.native_incomplete.add(kind)
                    continue
                if best:
                    lib.session_keys[sid] = s.key
                for term, hit in best.items():
                    if files:
                        hit["_session"] = s
                    elif kind == "orca":
                        hit["_session"] = s.key
                    hits[term].append(hit)
    except ERRORS:
        lib.native_incomplete.add(kind)
    return hits


def _iter_source(lib, kind, *, exact=None, ids=None):
    reader = SOURCES[kind]
    if exact is not None and reader in (agy, workbuddy, dsh, claude):
        return reader(lib.home, exact=exact)
    if ids is not None:
        if reader in (agy, workbuddy, dsh, claude):
            return reader(lib.home, ids=ids, cache=lib.session_paths)
        if reader in (orca, codex):
            return reader(lib.home, ids=ids)
    return reader(lib.home)


def _lookup_key(lib, sid):
    key = lib.session_keys.get(sid)
    if key:
        return key
    if lib.path.is_file():
        try:
            with readonly(lib.path) as db:
                row = db.execute(
                    "select source_key from sessions where id=?", (sid,)
                ).fetchone()
                if row and row[0]:
                    return row[0]
        except sqlite3.Error:
            pass
    return None


def resolve(lib, sid, engine):
    kind = sid.split("-", 1)[0]
    if kind not in lib.sources or kind not in (engine["kind"], "orca"):
        return None
    key = _lookup_key(lib, sid)
    if key:
        candidates = (
            _iter_source(lib, kind, exact=key)
            if kind in ("agy", "workbuddy", "dsh", "claude")
            else _iter_source(lib, kind, ids={key})
        )
    else:
        candidates = SOURCES[kind](lib.home)
    for session in candidates:
        if identity(kind, session.key) != sid:
            continue
        if not lib.allows_workspace(session.workspace):
            return None
        lib.session_keys[sid] = session.key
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
            for origin in _iter_source(lib, target[0], ids={target[1]}):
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

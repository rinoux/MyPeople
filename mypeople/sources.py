"""Source-specific readers. Nothing here sends messages or resumes an agent."""

import hashlib
import json
import os
import sqlite3
import sys
from collections.abc import Callable, Iterable
from compression import zstd
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path


@dataclass
class Session:
    key: str
    revision: str
    title: str
    workspace: str
    updated: int
    events: Callable[[], Iterable]
    raw: Callable[[], Iterable] | None = None
    projection: bool = False


def stamp(value):
    if not value:
        return 0
    if isinstance(value, str) and not value.isdigit():
        return int(datetime.fromisoformat(value).timestamp())
    return int(value / 1000 if (value := int(value)) > 10**11 else value)


def text(value):
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    return "\n".join(
        b["text"]
        for b in value
        if isinstance(b, dict)
        and b.get("type") in ("text", "input_text", "output_text")
        and isinstance(b.get("text"), str)
    )


def resource(name, content):
    return "resource", str(name or "tool")[:100], content


@contextmanager
def readonly(path):
    # A WAL database needs the live WAL snapshot. Never force immutable mode on it.
    uri = path.as_uri() + "?mode=ro"
    if not any(Path(str(path) + s).exists() for s in ("-wal", "-journal")):
        uri += "&immutable=1"
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as conn:
        conn.execute("pragma query_only=ON")
        conn.execute("pragma temp_store=MEMORY")
        conn.execute("begin")
        yield conn


def projected(conn, key):
    sql = """SELECT created_at_ms,item_json FROM thread_items WHERE thread_id=?
        AND item_type IN ('userMessage','agentMessage','commandExecution','mcpToolCall','fileChange')
        ORDER BY rollout_ordinal"""
    for at, item in conn.execute(sql, (key,)):
        yield at, item.encode() if isinstance(item, str) else item


def codex_items(rows):
    for time, record in rows:
        obj = json.loads(record)
        kind = obj["type"]
        if kind == "userMessage":
            yield "user", stamp(time), text(obj.get("content"))
        elif kind == "agentMessage":
            yield "assistant", stamp(time), text(obj.get("text"))
        elif kind == "commandExecution":
            yield resource("command", obj.get("aggregatedOutput"))
        elif kind == "mcpToolCall":
            yield resource(obj.get("tool"), obj.get("result"))
        elif kind == "fileChange":
            yield resource(kind, [c.get("path") for c in obj.get("changes") or []])


def codex(home, *, ids=None):
    root = home / ".codex"
    state, history = root / "state_5.sqlite", root / "thread_history_1.sqlite"
    if state.is_file() and history.is_file():
        with readonly(state) as meta, readonly(history) as data:
            id_filter = (
                " in (select value from json_each(?))" if ids is not None else None
            )
            id_args = (json.dumps(list(ids)),) if ids is not None else ()
            positions = {}
            visible = set()
            for (
                key,
                ordinal,
                has_messages,
            ) in data.execute(
                """select p.thread_id,p.next_rollout_ordinal,
                exists(select 1 from thread_items t where t.thread_id=p.thread_id and item_type in ('userMessage','agentMessage'))
                from thread_history_projection_state p"""
                + (f" where p.thread_id{id_filter}" if id_filter else ""),
                id_args,
            ):
                positions[key] = ordinal
                if has_messages:
                    visible.add(key)
            base = (root / "sessions").resolve()
            for key, updated, title, cwd, rollout in meta.execute(
                "select id,updated_at_ms,title,cwd,rollout_path from threads where archived=0"
                + (f" and id{id_filter}" if id_filter else ""),
                id_args,
            ):
                path = Path(rollout or "")
                if (
                    path.suffix == ".jsonl"
                    and key not in visible
                    and path.is_file()
                    and not path.is_symlink()
                    and path.resolve().is_relative_to(base)
                ):
                    stat = path.stat()
                    yield Session(
                        key,
                        f"file/{stat.st_mtime_ns}/{stat.st_size}",
                        title or "",
                        cwd or "",
                        stamp(updated),
                        lambda f=path: records(f, "codex"),
                        lambda f=path: raw_lines(f),
                    )
                    continue
                if key in positions:
                    yield Session(
                        key,
                        f"{updated}/{positions[key]}",
                        title or "",
                        cwd or "",
                        stamp(updated),
                        lambda k=key: codex_items(projected(data, k)),
                        lambda k=key: projected(data, k),
                        True,
                    )
        return
    yield from files(home, ".codex/sessions", "*.jsonl", "codex")


def orca(home, *, ids=None):
    base = {
        "darwin": home / "Library/Application Support",
        "win32": Path(os.environ.get("APPDATA", home / "AppData/Roaming")),
    }
    root = base.get(
        sys.platform, Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    )
    path = root / "orca/agent-session-domain.db"
    if not path.is_file():
        return
    with readonly(path) as conn:
        condition = (
            "session_id in (select value from json_each(?))" if ids is not None else "1"
        )
        args = (json.dumps(list(ids)),) if ids is not None else ()
        workspaces = {}
        if conn.execute(
            "select 1 from sqlite_master where type='table' and name='journal_chat_state'"
        ).fetchone():
            for sid, workspace in conn.execute(
                "select session_id,workspace_id from journal_chat_state where "
                + condition,
                args,
            ):
                prefix, sep, folder = (workspace or "").partition("::")
                if sep and prefix and Path(folder).is_absolute():
                    workspaces[sid] = folder

        def entries(key):
            for role, payload in conn.execute(
                """select message_role,payload_json from journal_items
                where session_id=? and hidden=0 and message_role in ('user','assistant')
                order by epoch,ordinal""",
                (key,),
            ):
                data = json.loads(payload)
                yield (
                    role,
                    stamp(data.get("observedAt")),
                    text(data["body"].get("blocks")),
                )

        for (
            key,
            count,
            seq,
            rev,
        ) in conn.execute(
            f"""select session_id,count(*),max(sequence),sum(revision)
                from journal_items where hidden=0 and message_role in ('user','assistant')
                and {condition} group by session_id""",
            args,
        ):
            yield Session(
                key,
                f"{count}/{seq}/{rev}/{workspaces.get(key, '')}",
                "",
                workspaces.get(key, ""),
                0,
                lambda k=key: entries(k),
            )


def decode(source, obj):
    kind = obj.get("type")
    if source == "agy":
        if kind in ("USER_INPUT", "PLANNER_RESPONSE"):
            role = "user" if kind == "USER_INPUT" else "assistant"
            yield role, stamp(obj.get("created_at")), text(obj.get("content"))
            for call in obj.get("tool_calls") or []:
                yield resource(call.get("name"), call.get("args"))
        return
    if source == "dsh":
        data = obj.get("data") or {}
        if kind in ("user/message", "assistant/message"):
            yield (
                kind.split("/")[0],
                stamp(obj.get("time")),
                text(data.get("message", data).get("content")),
            )
        elif kind in ("tool/call", "tool/result"):
            yield resource(
                data.get("name", kind),
                data.get("arguments") or data.get("message", {}).get("content"),
            )
        return
    when = obj.get("timestamp")
    if source == "codex":
        if kind != "response_item":
            return
        obj = obj.get("payload") or {}
        kind = obj.get("type")
    if source == "claude":
        if kind not in ("user", "assistant") or obj.get("isApiErrorMessage"):
            return
        obj = obj.get("message") or {}
        kind = "message"
        blocks = obj.get("content")
        if isinstance(blocks, list):
            for block in blocks:
                if isinstance(block, dict) and block.get("type") in (
                    "tool_use",
                    "tool_result",
                ):
                    yield resource(
                        block.get("name", block["type"]),
                        block.get("input") or block.get("content"),
                    )
    if kind == "message" and obj.get("role") in ("user", "assistant"):
        yield obj["role"], stamp(when), text(obj.get("content"))
    elif kind in ("function_call", "function_call_result", "function_call_output"):
        yield resource(obj.get("name", kind), obj.get("arguments") or obj.get("output"))


def raw_lines(path):
    opener = zstd.open if path.suffix == ".zstd" else open
    with opener(path, "rb") as stream:
        for line in stream:
            if not line.strip():
                continue
            yield None, line


def records(path, source):
    for _, line in raw_lines(path):
        yield from decode(source, json.loads(line))


@lru_cache(maxsize=2048)
def cached_project_dirs(path, source, revision):
    return project_dirs(path, source)


@lru_cache(maxsize=4096)
def cached_workbuddy_session(path, fingerprint):
    if not fingerprint[4]:
        return None
    with path.open("rb") as stream:
        return json.loads(stream.readline()).get("sessionId")


def project_dirs(path, source):
    opener = zstd.open if source == "dsh" else open
    folders = set()
    try:
        with opener(path, "rb") as stream:
            for line in stream:
                stripped = line.strip()
                if not stripped:
                    continue
                if (
                    source == "claude"
                    and b"cwd" not in stripped
                    and b"\\u" not in stripped
                    and stripped.startswith(b"{")
                    and stripped.endswith(b"}")
                ):
                    continue
                item = json.loads(line)
                if source == "dsh" and item.get("type") != "session":
                    return ""
                cwd = item.get("cwd")
                if cwd:
                    if not isinstance(cwd, str) or not Path(cwd).is_absolute():
                        return ""
                    folders.add(cwd)
                if source == "dsh":
                    break
    except OSError, ValueError, AttributeError, zstd.ZstdError, EOFError:
        return ""
    if len(folders) == 1:
        return folders.pop()
    return json.dumps(sorted(folders)) if folders else ""


def transcript_paths(root, pattern, source, ids):
    resolved = root.resolve()
    for foldername, dirs, names in os.walk(root, onerror=raise_error):
        if source == "agy" and ids is not None and Path(foldername) == root:
            dirs[:] = [name for name in dirs if name in ids]
            continue
        if source == "agy" and Path(foldername).parent == root:
            # Current clients put the transcript in one fixed log directory alongside large artifact trees.
            log = Path(foldername) / ".system_generated" / "logs" / pattern
            if (
                log.is_file()
                and not log.is_symlink()
                and log.resolve().is_relative_to(resolved)
            ):
                dirs.clear()
                foldername = log.parent
                names = [pattern]
        if source == "agy":
            if pattern not in names:
                continue
            names = [pattern]
        for name in names:
            path = Path(foldername) / name
            if path.match(pattern):
                yield path


def files(
    home,
    folder,
    pattern,
    source,
    metadata=None,
    *,
    ids=None,
    cache=None,
    previous=None,
    exact=None,
    incomplete=None,
):
    root = home / folder
    if not root.is_dir():
        return
    resolved = root.resolve()
    paths = transcript_paths(root, pattern, source, ids)
    if exact is not None:
        path = home / exact
        if not path.is_relative_to(root) or not path.match(pattern):
            return
        paths = (path,)
    elif ids is not None and source != "agy":
        # Cache locations only. Authorization and file identity can change between queries.
        if root not in cache or not ids.issubset(cache[root]):
            by_id = {}
            for order, path in enumerate(paths):
                key = path.parent.name if source == "dsh" else path.stem
                by_id.setdefault(key, []).append((order, path))
            cache[root] = by_id
        paths = (
            p
            for _, p in sorted(item for key in ids for item in cache[root].get(key, ()))
        )
    for path in paths:
        try:
            if (
                path.is_symlink()
                or not path.resolve().is_relative_to(resolved)
                or not path.is_file()
            ):
                continue
            stat = path.stat()
            key = path.relative_to(home).as_posix()
            title, cwd = "", ""
            rev = f"{stat.st_dev}/{stat.st_ino}/{stat.st_ctime_ns}/{stat.st_mtime_ns}/{stat.st_size}/"
            if source in ("dsh", "claude"):
                fingerprint = (
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_ctime_ns,
                    stat.st_mtime_ns,
                    stat.st_size,
                )

                # The workspace is embedded in these files. Reuse it only when the
                # file and the stored workspace (which may be redacted) both match.
                old, workspace = previous(key) if previous else (None, None)
                if (
                    old
                    and old
                    == rev
                    + hashlib.sha256(str((title, workspace)).encode()).hexdigest()
                ):
                    cwd = workspace
                else:
                    cwd = cached_project_dirs(path, source, fingerprint)
            session = None
            if source == "workbuddy" and metadata is not None:
                fingerprint = (
                    stat.st_dev,
                    stat.st_ino,
                    stat.st_ctime_ns,
                    stat.st_mtime_ns,
                    stat.st_size,
                )
                old, _ = previous(key) if previous else (None, None)
                stem = path.stem
                if old and stem in metadata:
                    cand_title, cand_cwd = metadata[stem]
                    if (
                        old
                        == rev
                        + hashlib.sha256(
                            str((stem, cand_title, cand_cwd)).encode()
                        ).hexdigest()
                    ):
                        session, title, cwd = stem, cand_title, cand_cwd
                if session is None:
                    session = cached_workbuddy_session(path, fingerprint)
                    if session not in metadata:
                        continue
                    title, cwd = metadata[session]
            if source == "agy":
                key_id = path.relative_to(root).parts[0]
                title, cwd = metadata.get(key_id, ("", ""))
            if source == "workbuddy" and metadata is not None:
                rev += hashlib.sha256(str((session, title, cwd)).encode()).hexdigest()
            elif metadata is not None or source in ("dsh", "claude"):
                rev += hashlib.sha256(str((title, cwd)).encode()).hexdigest()
        except OSError, ValueError, TypeError, AttributeError, EOFError, zstd.ZstdError:
            if incomplete is None:
                raise
            incomplete.add(source)
            continue
        yield Session(
            key,
            rev,
            title or "",
            cwd or "",
            int(stat.st_mtime),
            lambda f=path: records(f, source),
            lambda f=path: raw_lines(f),
        )


def raise_error(error):
    raise error


def workbuddy(home, **selection):
    path = home / ".workbuddy/workbuddy.db"
    if not path.exists():
        return
    with readonly(path) as conn:
        sql = "select id,coalesce(custom_title,title),cwd from sessions where deleted_at is null"
        exact = selection.get("exact")
        rows = (
            conn.execute(sql + " and id=?", (Path(exact).stem,))
            if exact
            else conn.execute(sql)
        )
        metadata = {k: (title, cwd) for k, title, cwd in rows}
    yield from files(
        home, ".workbuddy/projects", "*.jsonl", "workbuddy", metadata, **selection
    )


def agy(home, **selection):
    for folder in ("antigravity", "antigravity-cli"):
        exact = selection.get("exact")
        if exact and not Path(exact).is_relative_to(Path(".gemini") / folder / "brain"):
            continue
        path = home / ".gemini" / folder / "conversation_summaries.db"
        metadata = {}
        if path.is_file():
            with readonly(path) as db:
                sql = "select conversation_id,title,workspace_uris from conversation_summaries"
                rows = (
                    db.execute(
                        sql + " where conversation_id=?", (Path(exact).parts[3],)
                    )
                    if exact
                    else db.execute(sql)
                )
                metadata = {k: (title, cwd) for k, title, cwd in rows}
        yield from files(
            home,
            f".gemini/{folder}/brain",
            "transcript.jsonl",
            "agy",
            metadata,
            **selection,
        )


type HistorySource = Callable[[Path], Iterable[Session]]


def claude(home, **selection):
    return files(home, ".claude/projects", "*.jsonl", "claude", **selection)


def dsh(home, **selection):
    return files(home, ".dsh/sessions", "*.jsonl.zstd", "dsh", **selection)


SOURCES: dict[str, HistorySource] = {
    "codex": codex,
    "agy": agy,
    "orca": orca,
    "workbuddy": workbuddy,
    "claude": claude,
    "dsh": dsh,
}

"""Local derived data. One transaction per source, one savepoint per session."""

import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from compression import zstd

from .sources import SOURCES, agy, claude, codex_items, decode, dsh, workbuddy

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions(
 id TEXT PRIMARY KEY,source TEXT,revision TEXT,title TEXT,workspace TEXT,updated INTEGER,source_key TEXT);
CREATE INDEX IF NOT EXISTS sessions_source_updated ON sessions(source, updated DESC);
CREATE TABLE IF NOT EXISTS prefixes(
 sid TEXT PRIMARY KEY, entries INTEGER, digest BLOB, seq INTEGER,rid INTEGER,latest INTEGER);
CREATE TABLE IF NOT EXISTS messages(
 sid TEXT,seq INTEGER,role TEXT,at INTEGER,body TEXT,PRIMARY KEY(sid,seq));
CREATE VIRTUAL TABLE IF NOT EXISTS idx USING fts5(words,content='',contentless_delete=1);
CREATE TABLE IF NOT EXISTS resources(
 sid TEXT,idx INTEGER,after_seq INTEGER,name TEXT,size INTEGER,PRIMARY KEY(sid,idx));
CREATE TABLE IF NOT EXISTS refs(sid TEXT,ref TEXT,PRIMARY KEY(sid,ref));
CREATE INDEX IF NOT EXISTS ref_lookup ON refs(ref);
CREATE TABLE IF NOT EXISTS scans(source TEXT PRIMARY KEY,at INTEGER,report TEXT);
"""
SECRET = re.compile(
    r"(?i)MPC(?:-[0-9a-f]{4}){6}|MP-[a-z][a-z0-9_-]{0,39}-[0-9a-f]{24}|\b(?:bearer\s+[^\s,;]+|(?:authorization|cookie|api[_-]?key|access[_-]?token|password|secret)\s*[\"']?\s*[:=]\s*[^\n]+|sk-[a-z0-9_-]{16,})"
)
WORDS = re.compile(r"[\u3400-\u9fff]+|[^\W_\u3400-\u9fff]+")
REF = re.compile(
    r"(?i)\b[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\b|(?<!\d)\d{10}(?!\d)|(?:pull-requests/|\bpr\s*#?)(\d{1,7})\b|(?<![a-z0-9])(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{8,40}(?![a-z0-9])"
)
ERRORS = (
    OSError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    EOFError,
    zstd.ZstdError,
    sqlite3.Error,
)


def redact(value):
    return (
        SECRET.sub("[REDACTED]", value)
        .replace("\x00", "")
        .encode("utf8", "replace")
        .decode()
    )


def tokens(value):
    for word in WORDS.findall(unicodedata.normalize("NFKC", value).casefold()):
        if "\u3400" <= word[0] <= "\u9fff" and len(word) > 1:
            for i in range(len(word) - 1):
                yield word[i : i + 2]
        else:
            yield word


def references(value):
    return {("pr:" + m[1]) if m[1] else m[0].lower() for m in REF.finditer(value)}


def identity(source, key):
    return source + "-" + hashlib.sha256(key.encode()).hexdigest()[:24]


def connect(path):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA temp_store=MEMORY")
    db.executescript(SCHEMA)
    try:
        with db:
            db.execute("begin immediate")
            if "source_key" not in {
                r[1] for r in db.execute("pragma table_info(sessions)")
            }:
                db.execute("alter table sessions add column source_key text")
    except sqlite3.OperationalError as exc:
        if "duplicate column" not in str(exc).lower():
            raise
    return db


def remove(db, sid):
    db.execute(
        "delete from idx where rowid in (select rowid from messages where sid=?)",
        (sid,),
    )
    for table in ("messages", "resources", "refs", "prefixes"):
        db.execute(f"delete from {table} where sid=?", (sid,))
    db.execute("delete from sessions where id=?", (sid,))


def ingest(db, source, sid, session):
    seq = rid = latest = 0
    title = redact(session.title)[:200]
    count = 0
    checksum = hashlib.sha256(
        json.dumps([session.title, session.workspace, session.projection]).encode()
    )

    def checked_rows():
        nonlocal count
        for at, raw in session.raw():
            checksum.update(f"{at}/{len(raw)}:".encode())
            checksum.update(raw)
            count += 1
            yield at, raw

    # Check the old prefix before skipping parsing. Edits and truncation must rebuild.
    previous = (
        db.execute(
            "select p.entries,p.digest,p.seq,p.rid,p.latest,s.title from prefixes p join sessions s on p.sid=s.id where p.sid=?",
            (sid,),
        ).fetchone()
        if session.raw
        else None
    )
    rows = checked_rows()
    if previous:
        for _ in range(previous[0]):
            if next(rows, None) is None:
                break
    if previous and count == previous[0] and checksum.digest() == previous[1]:
        seq, rid, latest, title = previous[2:]
    else:
        if previous:
            count = 0
            checksum = hashlib.sha256(
                json.dumps(
                    [session.title, session.workspace, session.projection]
                ).encode()
            )
            rows = checked_rows()
        remove(db, sid)
    old_seq, old_rid = seq, rid
    refs = references(title)
    if not session.raw:
        events = session.events()
    elif session.projection:
        events = codex_items(rows)
    else:
        events = (event for _, raw in rows for event in decode(source, json.loads(raw)))
    for role, at, body in events:
        if role == "resource":
            rid += 1
            db.execute(
                "insert into resources values(?,?,?,?,?)",
                (
                    sid,
                    rid,
                    seq,
                    redact(at),
                    len(body) if isinstance(body, str) else None,
                ),
            )
            continue
        if not body.strip():
            continue
        body = redact(body)
        if not title and role == "user":
            title = body[:100]
        latest = max(latest, at)
        seq += 1
        refs.update(references(body))
        mid = db.execute(
            "insert into messages values(?,?,?,?,?)", (sid, seq, role, at, body)
        ).lastrowid
        db.execute(
            "insert into idx(rowid,words) values(?,?)",
            (mid, " ".join(tokens((title + " " if seq == 1 else "") + body))),
        )
    db.executemany("insert or ignore into refs values(?,?)", ((sid, k) for k in refs))
    db.execute(
        "insert or replace into sessions(id,source,revision,title,workspace,updated,source_key) values(?,?,?,?,?,?,?)",
        (
            sid,
            source,
            session.revision,
            title,
            redact(session.workspace),
            latest or session.updated,
            session.key,
        ),
    )
    if session.raw:
        db.execute(
            "insert or replace into prefixes values(?,?,?,?,?,?)",
            (sid, count, checksum.digest(), seq, rid, latest),
        )
    return seq - old_seq, rid - old_rid


def sync(db, home, sources, allows_workspace=None):
    reports = {}
    for source in sources:
        start = time.monotonic()
        report = {
            "seen": 0,
            "changed": 0,
            "removed": 0,
            "messages_written": 0,
            "resources_written": 0,
            "errors": {},
        }
        try:
            old = {
                sid: (revision, workspace)
                for sid, revision, workspace in db.execute(
                    "select id,revision,workspace from sessions where source=?",
                    (source,),
                )
            }
            reader = SOURCES[source]
            skipped = set()
            if reader in (claude, dsh, workbuddy):
                sessions = reader(
                    home,
                    incomplete=skipped,
                    previous=lambda key, old=old, source=source: old.get(
                        identity(source, key), (None, None)
                    ),
                )
            elif reader is agy:
                sessions = reader(home, incomplete=skipped)
            else:
                sessions = reader(home)
            for session in sessions:
                if allows_workspace and not allows_workspace(session.workspace):
                    continue
                sid = identity(source, session.key)
                report["seen"] += 1
                old_rev, _ = old.pop(sid, (None, None))
                if old_rev == session.revision:
                    continue
                try:
                    with db:
                        db.execute("begin immediate")
                        current = db.execute(
                            "select revision from sessions where id=?", (sid,)
                        ).fetchone()
                        if current and (
                            current[0] == session.revision
                            or (old_rev is not None and current[0] != old_rev)
                        ):
                            continue
                        n, r = ingest(db, source, sid, session)
                        report["changed"] += 1
                        report["messages_written"] += n
                        report["resources_written"] += r
                except ERRORS as e:
                    report["errors"][sid] = type(e).__name__
            with db:
                db.execute("begin immediate")
                if skipped:
                    report["errors"]["metadata"] = "unreadable"
                removed = 0
                for sid, (old_rev, _) in old.items():
                    current = db.execute(
                        "select revision from sessions where id=?", (sid,)
                    ).fetchone()
                    if current and current[0] == old_rev:
                        remove(db, sid)
                        removed += 1
                report["removed"] = removed
                report["seconds"] = round(time.monotonic() - start, 3)
                db.execute(
                    "insert or replace into scans values(?,?,?)",
                    (source, int(time.time()), json.dumps(report)),
                )
        except ERRORS as e:
            report = {"failed": type(e).__name__}
        reports[source] = report
    return reports

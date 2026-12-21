"""Opt-in, bounded investigation of new, paired requests. No tool output or actions."""

import itertools
import json
import queue
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import closing
from pathlib import Path

from .desk import requests_write
from .dialogue import (
    DEADLINE,
    FAILURES,
    INSUFFICIENT,
    INVESTIGATION_SECONDS,
    LOCAL_PHASES,
    MAX_ROUNDS,
    Result,
    direct_channel,
    valid_message,
)
from .inbox import connect as connect_inbox
from .index import SOURCES, connect, sync
from .investigation import InvestigationManager, investigate, outside_scope
from .onboard import write
from .query import Library
from .reply_policy import effective
from .retention import DAY, ThreadGone, prune
from .runtime import NETWORK_PROGRESS, RETRY_STATS
from .tray import emit

manager = InvestigationManager()


def process(client, db, config):
    path = db.execute("pragma database_list").fetchone()[2]
    now = int(time.time())
    lease = 45 if path else INVESTIGATION_SECONDS + 180
    with db:
        row = db.execute(
            """insert into jobs(id,answer,done,attempts,retry)
          select i.id,j.answer,0,coalesce(j.attempts,0)+1,? from inbox i left join jobs j on i.id=j.id
          where j.id is null or (j.done=0 and j.retry<=?)
          order by i.id limit 1
          on conflict(id) do update set attempts=excluded.attempts,retry=excluded.retry
          returning id,answer,attempts""",
            (now + lease, now),
        ).fetchone()
    if not row:
        return False
    mid, answer, attempts = row
    stop = threading.Event()
    lost = threading.Event()

    def renew():
        with closing(connect_inbox(path)) as conn:
            while not stop.wait(10):
                try:
                    with conn:
                        updated = conn.execute(
                            "update jobs set retry=? where id=? and attempts=? and done=0 and retry>?",
                            (int(time.time()) + lease, mid, attempts, int(time.time())),
                        )
                    if not updated.rowcount:
                        lost.set()
                        return
                except sqlite3.OperationalError:
                    continue

    msg = json.loads(
        db.execute("select payload from inbox where id=?", (mid,)).fetchone()[0]
    )
    started = time.perf_counter()
    audit = {"id": mid, "attempt": attempts}

    def log(state, detail=""):
        print(
            json.dumps(
                {
                    **audit,
                    "state": state,
                    "detail": detail,
                    "elapsed_ms": round(1000 * (time.perf_counter() - started)),
                }
            ),
            file=sys.stderr,
            flush=True,
        )

    def owns_job():
        return (
            not lost.is_set()
            and db.execute(
                "select 1 from jobs where id=? and attempts=? and done=0 and retry>?",
                (mid, attempts, int(time.time())),
            ).fetchone()
            is not None
        )

    def activity(state, detail="", reply="", count=0):
        if msg.get("tracked"):
            emit(client, "activity", msg, state, detail, reply, count)

    def report(state, detail=""):
        if state in ("failed", "declined") and not owns_job():
            return
        log(state, detail)
        if msg.get("tracked"):
            client.call("report", mid=mid, state=state, detail=detail)
            if state != "processing":
                activity(state, detail)

    def conversation(thread):
        page = client.conversation(thread)
        messages = list(page["messages"])
        while page.get("more"):
            page = client.conversation(thread, after=messages[-1]["id"])
            messages.extend(page["messages"])
        return {**page, "messages": messages}

    def handle():
        channel = msg.get("channel") or direct_channel(
            msg["sender"], msg.get("recipient") or client.handle
        )
        try:
            settings = json.loads(config.read_text()) if config.exists() else {}
            policy = effective(settings, channel)
            enabled = "after" in policy and mid > policy["after"]
            allowed = enabled and (
                msg["sender"] in policy["from"] or policy["from"] == ["*"]
            )
        except ValueError, OSError, TypeError, KeyError, AttributeError:
            return report("failed", "configuration")
        if not allowed:
            return report("declined", "not_allowed" if enabled else "disabled")
        if not msg.get("tracked", True):
            return
        if outside_scope(msg["body"]) or not valid_message(msg["body"]):
            return report("declined", "scope")
        thread = msg["thread"]
        page = conversation(thread)
        history = page["messages"]
        typed = msg.get("kind") in ("ask", "followup")
        turn = msg.get("round_no") if typed else 1
        if typed and (
            not history
            or history[0]["id"] <= policy["after"]
            or type(turn) is not int
            or turn < 1
        ):
            return report("declined", "scope")
        if len(history) != 2 * turn - 1 or history[-1]["id"] != mid or page.get("more"):
            # A retry after losing the send receipt can find the reply already on the Hub.
            for request, reply in itertools.pairwise(history):
                if request["id"] == mid and reply.get("sender") == msg.get("recipient"):
                    activity(
                        "clarify" if reply.get("kind") == "clarify" else "answered",
                        reply=reply["body"],
                    )
                    return
            activity("skipped")
            return
        if typed:
            audit["round"] = turn
        age = (
            max(0, page.get("server_time", int(time.time())) - msg["created"])
            if "created" in msg
            else 0
        )
        if attempts > 1 and isinstance(
            getattr(client, "tray", None), queue.SimpleQueue
        ):
            retried = db.execute(
                "select max(at) from duty where mid=? and state='manual_retry'", (mid,)
            ).fetchone()[0]
            if retried is not None:
                age = max(0, int(time.time()) - retried)
        deadline = time.monotonic() + INVESTIGATION_SECONDS - age
        if not answer and age >= INVESTIGATION_SECONDS:
            return report("failed", "queue_timeout")
        report("accepted")
        if answer:
            result = Result.restore(answer, policy)
            if not result:
                with db:
                    db.execute(
                        "update jobs set answer=null where id=? and attempts=?",
                        (mid, attempts),
                    )
                return report("declined", "policy_changed")
        else:
            file = config.with_suffix("").with_suffix(".engine.json")
            try:
                engine = json.loads(file.read_text()) if file.exists() else None

                phases = queue.Queue(maxsize=1)

                def relay():
                    while (detail := phases.get()) is not None:
                        try:
                            report("processing", detail)
                        except ValueError, OSError:
                            log("progress_unavailable", detail)

                def progress(detail):
                    if detail in LOCAL_PHASES:
                        log("processing", detail)
                        activity("processing", detail)
                        return
                    if detail:
                        detail, _, count = detail.partition(":")
                        activity("processing", detail, count=int(count or 0))
                    try:
                        phases.get_nowait()
                    except queue.Empty:
                        pass
                    phases.put_nowait(detail)

                threading.Thread(target=relay, daemon=True).start()

                retries = []
                try:
                    with (
                        DEADLINE.set(deadline),
                        NETWORK_PROGRESS.set(progress),
                        RETRY_STATS.set(retries.append),
                    ):
                        if deadline <= time.monotonic():
                            raise TimeoutError
                        if typed or msg.get("image"):
                            dialogue = {
                                "round": turn,
                                "question": msg["body"],
                                "previous": [
                                    {
                                        "kind": m["kind"],
                                        "text": m["body"],
                                    }
                                    for m in history[:-1]
                                ],
                            }
                            key = (config, msg["sender"], channel, thread)
                            result = manager.run(
                                key,
                                history,
                                policy,
                                engine,
                                audit,
                                dialogue,
                                progress,
                                client=client,
                            )
                        else:
                            result = investigate(
                                policy,
                                msg["body"],
                                progress,
                                engine=engine,
                                audit=audit,
                            )
                finally:
                    audit["retry_count"] = len(retries)
                    audit["retry_ms"] = sum(
                        r["wait_ms"] + r["call_ms"] for r in retries
                    )
                    if retries:
                        audit["retry_steps"] = retries
                    progress(None)
                if result.kind == "clarify" and (
                    not typed
                    or turn >= MAX_ROUNDS
                    or requests_write(result.text)
                    or any(result.body == m["body"] for m in history)
                ):
                    result = INSUFFICIENT
                if "searches" in audit:
                    write(file.with_suffix(".last.json"), json.dumps(audit).encode())
            except (
                OSError,
                ValueError,
                sqlite3.Error,
                subprocess.SubprocessError,
                KeyError,
                TypeError,
                AttributeError,
            ) as exc:
                if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                    reason = "timeout"
                elif isinstance(exc, json.JSONDecodeError):
                    reason = "invalid_output"
                elif isinstance(exc, sqlite3.Error):
                    reason = "database"
                elif isinstance(exc, PermissionError):
                    reason = "permission"
                elif type(exc) is ValueError and str(exc) in FAILURES:
                    reason = str(exc)
                else:
                    reason = "investigation"
                if not owns_job():
                    return
                audit["failure"] = (
                    reason if reason != "investigation" else type(exc).__name__
                )
                write(file.with_suffix(".last.json"), json.dumps(audit).encode())
                return report("failed", reason)
            with db:
                if not db.execute(
                    "update jobs set answer=? where id=? and attempts=? and done=0 and retry>?",
                    (result.encode(policy), mid, attempts, int(time.time())),
                ).rowcount:
                    return
        latest = conversation(thread)["messages"]
        if len(latest) != len(history) or latest[-1]["id"] != mid:
            activity("skipped")
            return
        if (
            not config.exists()
            or effective(json.loads(config.read_text()), channel) != policy
        ):
            return report("declined", "policy_changed")
        if not owns_job():
            return
        if typed:
            kind = result.wire_kind
            client.call(
                "send",
                thread=thread,
                body=result.body,
                request_id=f"mypeople-auto-{mid}",
                **({"kind": kind, "prior": mid} if kind else {}),
            )
        else:
            client.reply(thread, result.body, "mypeople-auto-" + thread)
        final = "clarify" if result.kind == "clarify" else "answered"
        activity(final, reply=result.body)
        log(final)

    heartbeat = threading.Thread(target=renew, daemon=True) if path else None
    if heartbeat:
        heartbeat.start()
    try:
        try:
            handle()
        finally:
            stop.set()
            if heartbeat:
                heartbeat.join()
    except ThreadGone:
        activity("skipped")
        log("thread_gone")
    except ValueError, OSError:
        activity("retry")
        log("retry")
        with db:
            db.execute(
                "update jobs set retry=? where id=? and attempts=? and retry>?",
                (
                    int(time.time()) + min(300, 2 ** min(9, attempts)),
                    mid,
                    attempts,
                    int(time.time()),
                ),
            )
        return False
    with db:
        db.execute(
            "update jobs set done=1 where id=? and attempts=? and retry>?",
            (mid, attempts, int(time.time())),
        )
    return True


REFRESH_INTERVAL = 300


def refresh(path, stop=None):
    config = path.with_suffix(".auto.json")
    home = Path.home()
    while True:
        if stop is not None:
            if stop.wait(REFRESH_INTERVAL):
                return
        else:
            time.sleep(REFRESH_INTERVAL)
        try:
            settings = json.loads(config.read_text())
            policies = [
                effective(settings, None),
                settings.get("default", {}),
                *settings.get("channels", {}).values(),
            ]
            visited = set()
            for policy in policies:
                if (
                    "after" not in policy
                    or policy.get("local_only")
                    or not policy.get("from")
                ):
                    continue
                sources = policy["sources"]
                lib = Library(
                    home,
                    home / ".mypeople/index.sqlite",
                    SOURCES if sources == ["all"] else sources,
                    projects=policy.get("projects", ()),
                )
                if not lib.path.exists():
                    continue
                due = [k for k in lib.sources if (lib.path, k) not in visited]
                if not due:
                    continue
                with closing(connect(lib.path)) as db, lib.workspace_cache():
                    reports = sync(db, home, due, lib.allows_workspace)
                for source, r in reports.items():
                    visited.add((lib.path, source))
                    if r.get("errors") or r.get("failed"):
                        print(
                            json.dumps(
                                {
                                    "state": "sync_incomplete",
                                    "source": source,
                                    "errors": len(r.get("errors", {})),
                                    "failed": r.get("failed"),
                                }
                            ),
                            file=sys.stderr,
                            flush=True,
                        )
        except (
            ValueError,
            KeyError,
            TypeError,
            AttributeError,
            OSError,
            sqlite3.Error,
        ) as exc:
            print("Index refresh:", type(exc).__name__, file=sys.stderr, flush=True)


def run(client, path, wake, stop):
    threading.Thread(
        target=manager.reap, args=(path.with_suffix(".auto.json"),), daemon=True
    ).start()
    threading.Thread(target=refresh, args=(path, stop), daemon=True).start()
    second = threading.Thread(
        target=worker, args=(client, path, wake, stop), daemon=True
    )
    second.start()
    worker(client, path, wake, stop, maintenance=True)
    second.join()
    with manager.lock:
        idle = list(manager.idle.values())
        manager.idle.clear()
    for item in idle:
        item.close()


def worker(client, path, wake, stop, maintenance=False):
    config = path.with_suffix(".auto.json")
    with closing(connect_inbox(path)) as db:
        next_cleanup = time.monotonic() + DAY
        while not stop.is_set():
            try:
                daily = maintenance and time.monotonic() >= next_cleanup
                completed = process(client, db, config)
                if daily or completed:
                    if getattr(client, "tray", None):
                        # Serialize cleanup behind the terminal duty event.
                        emit(client, "cleanup")
                    else:
                        prune(db)
                    if daily:
                        next_cleanup = time.monotonic() + DAY
                if completed:
                    continue
            except (
                OSError,
                ValueError,
                KeyError,
                TypeError,
                sqlite3.Error,
                subprocess.SubprocessError,
            ) as exc:
                print("Worker:", type(exc).__name__, file=sys.stderr)
            wake.wait(timeout=5)
            wake.clear()

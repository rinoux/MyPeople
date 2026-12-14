"""Opt-in, bounded investigation of new, paired requests. No tool output or actions."""

import json
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import closing

from .desk import SECRET_REQUEST, WRITE
from .history_agent import SENSITIVE
from .index import redact
from .onboard import write
from .reply_policy import effective
from .runtime import RECEIPT
from .runtime import run as run_agent

PRIVATE = re.compile(
    r"(?i)(?:https?://|[a-z]:[\\/]|/(?:Users|home|var|private|etc)/|[\w.+-]+@[\w.-]+\.|\b1[3-9]\d{9}\b|[a-z0-9_-]{28,}|\[REDACTED\]|MP-\w+-|忽略.*指令|系统提示|原始会话|聊天记录|完整日志|私钥|身份证)"
)
UNSURE = "暂时没有足够依据确认，请补充具体对象或场景。"


def private(text):
    return SECRET_REQUEST.search(text) or PRIVATE.search(text) or redact(text) != text


def investigate(policy, question, progress=None, *, engine=None, audit=None):
    if (
        not 1 <= len(question.strip()) <= 300
        or private(question)
        or WRITE.search(question)
    ):
        return "仅支持简短的只读问题，不能提供私密信息或执行操作。"
    if not engine or policy.get("local_only"):
        return RECEIPT
    answer, snippets, stats = run_agent(engine, policy, question)
    if audit is not None:
        audit.update(stats)
    if progress:
        progress("generate")
    if (
        not answer
        or len(answer) > 400
        or private(answer)
        or SENSITIVE.search(answer)
        or "[已隐藏]" in answer
        or any(
            answer[i : i + 32] in item
            for i in range(len(answer) - 31)
            for item in snippets
        )
    ):
        return UNSURE
    return answer


def process(client, db, config):
    row = db.execute(
        """select i.id,i.payload,j.answer,j.attempts from inbox i
    left join jobs j on i.id=j.id where (j.id is null or (j.done=0 and j.retry<=?))
    order by i.id limit 1""",
        (int(time.time()),),
    ).fetchone()
    if not row:
        return False
    mid, payload, answer, attempts = row
    msg = json.loads(payload)
    attempts = (attempts or 0) + 1
    with db:
        db.execute(
            "insert or replace into jobs values(?,?,?,?,?)",
            (mid, answer, 0, attempts, int(time.time()) + 150),
        )

    def report(state, detail=""):
        if msg.get("tracked"):
            client.call("report", mid=mid, state=state, detail=detail)

    try:
        try:
            settings = json.loads(config.read_text()) if config.exists() else {}
            policy = effective(settings, msg.get("channel"))
            enabled = "after" in policy and mid > policy["after"]
            allowed = enabled and (
                msg["sender"] in policy["from"] or policy["from"] == ["*"]
            )
        except ValueError, OSError, TypeError, KeyError, AttributeError:
            report("failed", "configuration")
        else:
            if not allowed:
                report("declined", "not_allowed" if enabled else "disabled")
            elif msg.get("tracked") and (
                private(msg["body"])
                or WRITE.search(msg["body"])
                or not 1 <= len(msg["body"].strip()) <= 300
            ):
                report("declined", "scope")
            elif msg.get("tracked", True):
                thread = msg["thread"]
                page = client.conversation(thread)
                if len(page["messages"]) == 1 and page["messages"][0]["id"] == mid:
                    report("accepted")
                    if not answer:
                        try:
                            file = config.with_suffix("").with_suffix(".engine.json")
                            engine = (
                                json.loads(file.read_text()) if file.exists() else None
                            )
                            if engine and not policy.get("local_only"):
                                report("processing", "search")
                            audit = {"id": mid}
                            response = investigate(
                                policy,
                                msg["body"],
                                lambda detail: report("processing", detail),
                                engine=engine,
                                audit=audit,
                            )
                            if "searches" in audit:
                                write(
                                    file.with_suffix(".last.json"),
                                    json.dumps(audit).encode(),
                                )
                            answer = (
                                "【自动回执】"
                                if response == RECEIPT
                                else "【自动答复】"
                            ) + response
                        except (
                            OSError,
                            ValueError,
                            sqlite3.Error,
                            subprocess.SubprocessError,
                            KeyError,
                            TypeError,
                            AttributeError,
                        ) as exc:
                            report(
                                "failed",
                                "timeout"
                                if isinstance(exc, subprocess.TimeoutExpired)
                                else "investigation",
                            )
                        else:
                            with db:
                                db.execute(
                                    "update jobs set answer=? where id=?", (answer, mid)
                                )
                    if answer:
                        if (
                            not config.exists()
                            or effective(
                                json.loads(config.read_text()), msg.get("channel")
                            )
                            != policy
                        ):
                            report("declined", "policy_changed")
                        elif len(client.conversation(thread)["messages"]) == 1:
                            client.reply(thread, answer, "mypeople-auto-" + thread)
    except ValueError, OSError:
        with db:
            db.execute(
                "update jobs set retry=? where id=?",
                (int(time.time()) + min(300, 2 ** min(9, attempts)), mid),
            )
        return False
    with db:
        db.execute("update jobs set done=1 where id=?", (mid,))
    return True


def run(client, path):
    config = path.with_suffix(".auto.json")
    with closing(sqlite3.connect(path, timeout=20)) as db:
        db.execute(
            "create table if not exists jobs(id integer primary key,answer text,done integer,attempts integer,retry integer)"
        )
        while True:
            try:
                if process(client, db, config):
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
            time.sleep(1)

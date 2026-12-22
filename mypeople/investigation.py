"""Exclusive ownership of a local investigation, including its idle lifetime."""

import json
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import unquote, urlsplit

from .desk import SECRET_REQUEST, requests_write
from .dialogue import INSUFFICIENT, MAX_ROUNDS, WINDOW, Result, valid_message
from .history_agent import SENSITIVE
from .index import redact
from .live_fork import ERRORS, LiveFork, workspace_check
from .pictures import describe, download
from .reply_policy import effective
from .runtime import RECEIPT, AgentRuntime, rewrite
from .runtime import run as run_agent


@dataclass
class Investigation:
    policy: dict
    expires: float
    mid: int
    candidate: list | None = None
    branch: LiveFork | None = None
    excerpts: frozenset[str] = frozenset()
    observations: dict = field(default_factory=dict)

    def read_images(self, client, history, engine, progress, audit):
        observations = []
        for turn, msg in enumerate(history[::2], 1):
            digest = msg.get("image")
            if not digest:
                continue
            text = self.observations.get(digest)
            if not text and engine and not self.policy.get("local_only"):
                progress("image")
                try:
                    raw = download(client, msg["id"], digest)
                except ValueError as exc:
                    if str(exc) == "image_download":
                        raise
                    raise ValueError("invalid_image") from exc
                try:
                    text = describe(engine, raw)
                except (
                    ValueError,
                    OSError,
                    KeyError,
                    subprocess.SubprocessError,
                ) as exc:
                    if str(exc) == "isolation":
                        raise
                    audit["image_error"] = type(exc).__name__
                if text and not private(text) and not SENSITIVE.search(text):
                    self.observations[digest] = text
                else:
                    text = None
            observations.append({"round": turn, "description": text or None})
        return observations

    def close(self):
        if self.branch:
            self.branch.close()
            self.branch = None

    def direct(self, dialogue, audit):
        if not self.branch or not self.branch.child:
            return None
        start = time.monotonic()
        try:
            raw, continued = self.branch.follow(
                self.branch.parent, dialogue, workspace_check(self.policy), direct=True
            )
            data = json.loads(raw)
            if not isinstance(data, dict):
                raise TypeError("invalid result")
            text = data.get("answer")
            if (
                continued
                and data.get("status") == "verified"
                and isinstance(text, str)
                and text.strip()
            ):
                audit.update(
                    engine=self.branch.engine["kind"],
                    searches=0,
                    continued=True,
                    reused=True,
                    direct=True,
                    forks_released=0,
                    timing_ms={
                        "investigation": round((time.monotonic() - start) * 1000)
                    },
                )
                return Result("answer", text.strip())
        except ERRORS as exc:
            audit["fallback"] = type(exc).__name__
        self.close()
        self.candidate = None
        return None

    def ask(self, engine, dialogue, audit, progress):
        if self.branch and (
            self.branch.engine != engine or "image_observations" in dialogue
        ):
            self.close()
        if engine and not self.policy.get("local_only"):
            if progress and self.branch and self.branch.child:
                progress("verify")
            result = self.direct(dialogue, audit)
            if result:
                if progress:
                    progress("generate")
                return validate(result, self.excerpts)
            native = AgentRuntime.select(engine).native_source
            if native and set(self.policy["sources"]) & {"all", native}:
                self.branch = LiveFork(engine)
        scope = dict(self.policy, candidate=self.candidate, live=self.branch)
        result = investigate(
            scope,
            dialogue["question"],
            progress,
            engine=engine,
            audit=audit,
            dialogue=dialogue,
        )
        self.candidate = scope.get("selected")
        self.excerpts = scope.get("excerpts", frozenset())
        if self.branch and not (
            self.candidate
            and self.branch.child
            and self.branch.parent == self.candidate[1]
        ):
            self.close()
        return result


class InvestigationManager:
    def __init__(self, capacity=4):
        self.idle = {}
        self.lock = threading.Lock()
        self.capacity = capacity
        self._config_cache = {}

    def take(self, key, history, policy):
        with self.lock:
            item = self.idle.pop(key, None)
        if item:
            if (
                item.expires > time.monotonic()
                and len(history) >= 3
                and item.mid == history[-3]["id"]
                and item.policy == policy
                and (
                    history[-2]["kind"] == "answer"
                    or (item.observations and history[-2]["kind"] == "clarify")
                )
            ):
                item.mid = history[-1]["id"]
                return item
            item.close()
        return Investigation(policy, 0, history[-1]["id"])

    def run(
        self, key, history, policy, engine, audit, dialogue, progress, *, client=None
    ):
        item = self.take(key, history, policy)
        try:
            images = item.read_images(client, history, engine, progress, audit)
            if images:
                dialogue["image_observations"] = images
                audit["image_read"] = all(m["description"] for m in images)
            result = item.ask(engine, dialogue, audit, progress)
            if (
                images
                and not audit["image_read"]
                and result.kind in ("answer", "clarify", "insufficient")
            ):
                missing = "、".join(
                    str(m["round"]) for m in images if not m["description"]
                )
                result = Result(
                    result.kind,
                    f"【第{missing}轮未读图】" + result.text,
                )
            if not valid_message(result.body):
                result = OVERSIZE
            if result.kind == "clarify":
                item.close()
                item.candidate = None
            if dialogue["round"] < MAX_ROUNDS and (
                (result.kind == "answer" and item.candidate)
                or (
                    result.kind in ("answer", "clarify", "insufficient")
                    and item.observations
                )
            ):
                item.expires = time.monotonic() + WINDOW
                with self.lock:
                    old = self.idle.pop(key, None)
                    if len(self.idle) >= self.capacity:
                        old = self.idle.pop(next(iter(self.idle)))
                    self.idle[key] = item
                    audit["fork_idle"] = bool(item.branch)
                    item = None
                if old:
                    old.close()
            return result
        finally:
            if item:
                if item.branch and item.branch.child:
                    audit["forks_released"] = audit.get("forks_released", 0) + 1
                item.close()

    def sweep(self, config):
        with self.lock:
            items = [(k, v) for k, v in self.idle.items() if k[0] == config]
        if not items:
            return
        try:
            st = config.stat()
            fp = (st.st_dev, st.st_ino, st.st_ctime_ns, st.st_mtime_ns, st.st_size)
            cached = self._config_cache.get(config)
            if cached and cached[0] == fp:
                settings = cached[1]
            else:
                settings = json.loads(config.read_text())
                self._config_cache[config] = (fp, settings)
        except OSError, ValueError:
            self._config_cache.pop(config, None)
            settings = {}
        for key, item in items:
            try:
                valid = effective(settings, key[2]) == item.policy
            except AttributeError, TypeError:
                valid = False
            if valid and item.expires > time.monotonic():
                continue
            with self.lock:
                if self.idle.get(key) is not item:
                    continue
                del self.idle[key]
            item.close()
            print(
                json.dumps(
                    {"id": item.mid, "closed": "expired" if valid else "policy_changed"}
                ),
                file=sys.stderr,
                flush=True,
            )

    def reap(self, config):
        while True:
            time.sleep(2)
            self.sweep(config)


PRIVATE = re.compile(
    r"(?i)(?:https?://|[a-z]:[\\/]|/(?:Users|home|var|private|etc)/|[\w.+-]+@[\w.-]+\.|\b1[3-9]\d{9}\b|[a-z0-9_-]{28,}|\[REDACTED\]|MP-\w+-|忽略.*指令|系统提示|原始会话|聊天记录|完整日志|私钥|身份证)"
)


def private(text):
    topic = re.sub(
        r"(?i)(?:密码|令牌|token|cookie|密钥|凭据)(?=\s*(?:过期|刷新|失效|轮换|验证失败|重置流程|安全策略|校验失败))",
        "",
        text,
    )
    return SECRET_REQUEST.search(topic) or PRIVATE.search(text) or redact(text) != text


LINK = re.compile(r"https?://[^\s<>\[\]]+", re.IGNORECASE)
# Keep adjacent Chinese instructions visible when excluding URL paths from action detection.
URL_ASCII = re.compile(r"https?://[!-~]+", re.IGNORECASE)
CREDENTIAL = re.compile(
    r"(?:^|[?&#;])(?:sig(?:nature)?|[\w-]+-signature|auth|key|token|pwd|pass|credential|session(?:id)?|code)=",
    re.IGNORECASE,
)


def has_sensitive(text):
    # Check references as data. Preserve the original question for the investigator.
    for match in LINK.finditer(text):
        try:
            url = urlsplit(match[0].split("？", 1)[0])
            if (
                not url.hostname
                or url.username is not None
                or CREDENTIAL.search(unquote(match[0]))
            ):
                return True
        except ValueError:
            return True
    inspected = LINK.sub(lambda m: unquote(m[0].split("://", 1)[1]), text)
    return bool(private(inspected) or SENSITIVE.search(inspected))


def outside_scope(text):
    return bool(has_sensitive(text) or requests_write(URL_ASCII.sub(" ", text)))


def investigate(
    policy, question, progress=None, *, engine=None, audit=None, dialogue=None
):
    if not valid_message(question) or outside_scope(question):
        return Result("declined", "仅支持只读问题，不能提供私密信息或执行操作。")
    if policy.get("local_only"):
        return Result("receipt", "接收端已设置为仅收件，不会自动检索历史或回答。")
    if not engine:
        return Result("receipt", RECEIPT)
    answer, snippets, stats = run_agent(
        engine, policy, dialogue or question, progress=progress
    )
    if audit is not None:
        audit.update(stats)
    if progress:
        progress("generate")
    excerpts = frozenset(text.strip() for text in snippets if text.strip())
    if policy.get("live"):
        policy["excerpts"] = excerpts
    if not valid_message(answer.body) and answer.text:
        try:
            short = rewrite(
                engine,
                "答复超过传输容量，请保留关键结论、依据与不确定性，整理为 64 KiB 内的摘要。",
                answer.text,
            )
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            if str(exc) == "isolation":
                raise
            return OVERSIZE
        answer = (
            Result(answer.kind, "【摘要】" + short.strip())
            if short.strip()
            else OVERSIZE
        )
    return validate(answer, excerpts)


OVERSIZE = Result(
    "insufficient", "答复超过单条消息容量，无法完整发送。请按主题拆分提问。"
)


def validate(result, excerpts):
    if not result.text.strip():
        return INSUFFICIENT
    if not valid_message(result.body):
        return OVERSIZE
    # Redact individual references, but never forward credentials or entire historical passages.
    text = SENSITIVE.sub("[已隐藏]", result.text)
    if (
        not text.replace("[已隐藏]", "").strip()
        or private(text)
        or redact(result.text) != result.text
    ):
        return INSUFFICIENT
    # Index only the bounded reply, then merge overlapping matches before masking.
    width = 32
    if excerpts and len(text) >= width:
        windows = {text[i : i + width] for i in range(len(text) - width + 1)}
        matches = set()
        for excerpt in excerpts:
            for i in range(len(excerpt) - width + 1):
                part = excerpt[i : i + width]
                if part in windows:
                    matches.add(part)
        if matches:
            pieces = []
            end = 0
            for i in range(len(text) - width + 1):
                if text[i : i + width] not in matches:
                    continue
                if not end or i > end:
                    pieces.extend((text[end:i], "[已省略历史原文]"))
                end = i + width
            text = "".join(pieces) + text[end:]
    visible = text.replace("[已省略历史原文]", "").replace("[已隐藏]", "")
    if not visible.strip() or not valid_message(text):
        return INSUFFICIENT
    return Result(result.kind, text)

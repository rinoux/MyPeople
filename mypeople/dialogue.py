"""Local reply types and relay protocol limits."""

import hashlib
import json
import time
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

MAX_ROUNDS = 3
WINDOW = 15 * 60
REPLY_WAIT_SECONDS = 30 * 60
INVESTIGATION_SECONDS = REPLY_WAIT_SECONDS - 40

# Monotonic clocks are shared by processes on this device, never across the Hub.
DEADLINE = ContextVar("round_deadline", default=None)


def remaining(limit=INVESTIGATION_SECONDS):
    end = DEADLINE.get()
    if end is None:
        return limit
    left = end - time.monotonic()
    if left <= 0:
        raise TimeoutError
    return min(limit, left)


LOCAL_PHASES = {
    "tool_error": "本次查询失败",
    "already_read": "本页已读，没有新内容",
    "no_matches": "本次查询未找到匹配记录",
    "network_retry": "网络连接异常，正在重试",
    "network_resumed": "网络已恢复，继续调查",
}
PHASES = {
    "image": "正在分析附图",
    "search": "正在搜索会话",
    "read": "正在查阅相关记录",
    "verify": "正在结合会话核对你的问题",
    "review": "正在分析检索结果",
    "generate": "正在检查答复",
}
FAILURES = {
    "image_download": "接收端从 Hub 下载附图失败，请检查连接或访问权限",
    "invalid_image": "附图校验失败，请重新选择 PNG 或 JPEG",
    "authentication": "接收端登录校验失败",
    "desktop_unavailable": "接收端无法连接桌面服务",
    "rate_limit": "模型服务限流",
    "isolation": "工具隔离校验失败",
    "cli_failed": "接收端 CLI 执行失败",
    "no_search": "没有有效的检索或答复",
    "invalid_output": "模型或工具返回的数据格式异常",
    "history_tool": "接收端历史检索工具调用失败",
    "database": "接收端本地数据库异常",
    "permission": "接收端本地访问权限不足",
    "timeout": "本轮调查时间已用完",
    "queue_timeout": "等待接单时已用完调查时间",
    "model_timeout": "单次模型调用超时",
    "cli_exit": "接收端 CLI 异常退出",
    "cli_empty": "接收端 CLI 未返回有效结果",
    "configuration": "接收端配置异常",
    "investigation": "接收端调查失败，未提供更具体的原因",
}
MAX_CANDIDATES = 5
MESSAGE_BYTES = 64 * 1024


def direct_channel(left, right):
    # Match the standalone Hub even for inbox rows saved before the migration.
    pair = "\0".join(sorted((left, right)))
    return "dm:" + hashlib.sha256(pair.encode()).hexdigest()


def is_direct(channel):
    return bool(channel and channel.startswith("dm:") and len(channel) == 67)


def valid_message(text):
    return (
        isinstance(text, str)
        and bool(text.strip())
        and len(text.encode("utf-8")) <= MESSAGE_BYTES
    )


def fingerprint(policy):
    return hashlib.sha256(
        json.dumps(policy, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class Result:
    kind: Literal["answer", "clarify", "insufficient", "receipt", "declined"]
    text: str

    @classmethod
    def parse(cls, text, question):
        if text.startswith("【澄清】"):
            if (
                isinstance(question, dict)
                and question.get("round") in range(1, MAX_ROUNDS)
                and text[4:].strip()
            ):
                return cls("clarify", text[4:])
            return INSUFFICIENT
        if text.startswith("【证据不足】"):
            return cls(
                "insufficient",
                text.removeprefix("【证据不足】").strip() or INSUFFICIENT.text,
            )
        return cls("answer", text)

    @property
    def wire_kind(self):
        if self.kind == "receipt":
            return None
        return "clarify" if self.kind == "clarify" else "answer"

    @property
    def body(self):
        return {"clarify": "【澄清】", "receipt": "【自动回执】"}.get(
            self.kind, "【自动答复】"
        ) + self.text

    def encode(self, policy):
        return json.dumps(
            {"policy": fingerprint(policy), "kind": self.kind, "text": self.text},
            ensure_ascii=False,
        )

    @classmethod
    def restore(cls, raw, policy):
        try:
            data = json.loads(raw)
            if data["policy"] == fingerprint(policy):
                return cls(data["kind"], data["text"])
        except ValueError, KeyError, TypeError:
            pass
        return None


INSUFFICIENT = Result("insufficient", "暂时没有足够依据确认，请补充具体对象或场景。")

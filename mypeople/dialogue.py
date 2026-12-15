"""Local reply types and relay protocol limits."""

import hashlib
import json
from dataclasses import dataclass
from typing import Literal

MAX_ROUNDS = 3
WINDOW = 300
MAX_QUESTION = 300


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
                and text.endswith(("？", "?"))
                and 5 < len(text) <= 184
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

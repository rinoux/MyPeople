"""Local CLI discovery and isolated headless profiles."""

import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

from . import NO_WINDOW
from .dialogue import INVESTIGATION_SECONDS, remaining
from .onboard import write
from .proxy import PROXY_KEYS, agent_env

BUNDLED = {
    "dsh": "/Applications/DeepSeek Harness.app/Contents/Resources/runtime/cli/bin/dsh",
    "orca": "/Applications/Orca.app/Contents/Resources/bin/orca",
    "workbuddy": "/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/dist/codebuddy-lite-wb.mjs",
}


def launcher(kind):
    path = BUNDLED.get(kind)
    bundled = sys.platform == "darwin" and path and Path(path).is_file()
    if kind == "workbuddy" and bundled:
        node = shutil.which("node")
        return [node, path] if node else []
    exe = shutil.which("codebuddy" if kind == "workbuddy" else kind)
    if exe:
        return [exe]
    return [path] if bundled else []


def orca_agents():
    cmd = launcher("orca")
    if not cmd:
        raise ValueError("Orca CLI unavailable")
    try:
        result = subprocess.check_output(
            [*cmd, "agent", "installed", "--environment", "local", "--json"],
            stderr=subprocess.DEVNULL,
            env=agent_env(),
            timeout=8,
            creationflags=NO_WINDOW,
        )
        rows = json.loads(result)["result"]["agents"]
        agents = [
            {"antigravity": "agy", "codebuddy": "workbuddy"}.get(row["id"], row["id"])
            for row in sorted(rows, key=lambda r: not r.get("default"))
        ]
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
    ):
        raise ValueError("Cannot discover local Orca agents") from None
    return [a for a in agents if a in RUNTIMES]


class AgentRuntime:
    broker = False
    native_source = None

    def __init__(self, engine):
        self.engine = engine

    @classmethod
    def select(cls, engine):
        adapter = RUNTIMES.get(engine["kind"])
        if not adapter:
            raise ValueError("isolation")
        return adapter(engine)

    def command(self, folder, py, args, snapshot):
        raise NotImplementedError


class AntigravityRuntime(AgentRuntime):
    broker = True

    def command(self, folder, py, args, snapshot):
        deny = [
            "command(*)",
            "read_file(*)",
            "write_file(*)",
            "read_url(*)",
            "execute_url(*)",
            "mcp(*)",
        ]
        settings = {"permissions": {"deny": deny, "allow": []}}
        return [
            self.engine["exe"],
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--effort",
            "low",
            "--mode",
            "plan",
            "--sandbox",
            "--disable-slash-commands",
            "--settings",
            json.dumps(settings),
        ]


# Only keep infrastructure from the shipped profile. New plugins start disabled.
DSH_BASE = {
    "remote-access",
    "config-editor",
    "subprocess",
    "bash-sandbox",
    "pwsh-sandbox",
    "shell-env",
    "timer",
    "llm",
    "deepseek-llm-api-extensions",
    "session",
    "session-log-deepseek",
    "typert",
    "typert-loader",
    "typert-gateway",
    "session-title",
    "agent",
    "agent-default-model",
    "llm-retry",
    "settings",
    "authorization",
    "deepseek-account",
    "deepseek-auth",
    "credentials",
    "llm-pi-ai",
    "session-persistence-jsonl",
    "session-data-persisted",
    "session-query-sqlite",
    "working-directory",
    "working-directory-context",
    "session-projection",
    "agent-preset-registry",
    "storage",
    "storage-json",
    "storage-domain",
    "session-projection-cache",
    "cli-account",
    "sandbox",
    "sandbox-policy",
    "approval",
    "permission",
    "token-meter",
    "compaction-basic",
    "timeout-policy",
    "tool-result-pruner",
    "tools",
    "tool-registry-native",
    "system-prompt",
    "agent-loop",
    "fs-sandbox",
    "llm-deepseek",
    "llm-deepseek-account",
    "headless-startup",
    "headless-runner",
}


class DshRuntime(AgentRuntime):
    broker = True

    def command(self, folder, py, args, snapshot):
        cmd = [self.engine["exe"], "headless"]
        tree = subprocess.check_output(
            [*cmd, "--dump-config"],
            cwd=folder,
            stderr=subprocess.DEVNULL,
            env=agent_env(),
            timeout=8,
            creationflags=NO_WINDOW,
        ).decode()
        ids = re.findall(r"^- id: ([\w-]+)$", tree, re.MULTILINE)
        if len(ids) != tree.count("- id: ") or not {
            "headless-runner",
            "credentials",
            "session-persistence-jsonl",
            "session-query-sqlite",
            "tool-bash",
            "tool-fs",
        } <= set(ids):
            raise ValueError("isolation")
        patch = [{"id": i, "disabled": True} for i in ids if i not in DSH_BASE]
        # The headless profile disables the local credential service by default.
        patch.extend(
            [
                {"id": "credentials", "disabled": False},
                {
                    "id": "session-persistence-jsonl",
                    "config": {"root": str(folder / "sessions")},
                },
                {
                    "id": "session-query-sqlite",
                    "config": {"path": ":memory:", "openAt": "never"},
                },
            ]
        )
        path = folder / "isolate.yml"
        write(path, json.dumps(patch).encode())
        return [
            *cmd,
            "--patch",
            str(path),
            "--permission-mode",
            "read-only",
            "--approval-policy",
            "never",
            "-",
        ]


DISABLED = [
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "hooks",
    "multi_agent",
    "memories",
    "browser_use",
    "computer_use",
    "image_generation",
    "mcp_connection_sharing",
]


class ClaudeRuntime(AgentRuntime):
    # Safe mode keeps OAuth but does not load even an explicit history MCP.
    broker = True

    def command(self, folder, py, args, snapshot):
        return [
            self.engine["exe"],
            "-p",
            "--safe-mode",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--strict-mcp-config",
            "--tools",
            "",
            "--permission-mode",
            "dontAsk",
            "--mcp-config",
            '{"mcpServers":{}}',
            "--output-format",
            "stream-json",
            "--verbose",
        ]


class WorkBuddyRuntime(AgentRuntime):
    @property
    def broker(self):
        return self.engine.get("prefix") == [BUNDLED["workbuddy"]]

    def command(self, folder, py, args, snapshot):
        engine = self.engine
        if self.broker:
            return [
                engine["exe"],
                str(Path(__file__).with_name("workbuddy.mjs")),
                BUNDLED["workbuddy"],
            ]
        config = {"mcpServers": {"history": {"command": str(py), "args": args}}}
        return [
            engine["exe"],
            "-p",
            "--setting-sources",
            "user",
            "--settings",
            '{"disableAllHooks":true}',
            "--no-session-persistence",
            "--strict-mcp-config",
            "--tools",
            "",
            "--permission-mode",
            "dontAsk",
            *(
                []
                if snapshot
                else [
                    "--allowedTools",
                    "mcp__history__search_history,mcp__history__read_history,mcp__history__fork_history",
                ]
            ),
            "--mcp-config",
            json.dumps({"mcpServers": {}} if snapshot else config),
            "--output-format",
            "text",
        ]


_CODEX_AUTH_RE = re.compile(
    r"(?i)\b(?:insufficient_quota|quota exceeded|payment required|invalid api key|incorrect api key|unauthorized|authentication|not logged in|login required|please log in)\b"
    r"|\b(?:http|status(?:\s+code)?|error)\D{0,8}402\b"
)
_CODEX_RATE_RE = re.compile(
    r"(?i)\b(?:rate[_ ]?limit|too many requests|usage limit)\b"
    r"|\b(?:http|status(?:\s+code)?|error)\D{0,8}429\b"
)
_CODEX_CONFIG_RE = re.compile(
    r"(?i)\b(?:model_not_found|unknown model|unsupported model)\b"
    r"|\bmodel\b[^\n]{0,40}\bdoes not exist\b"
)


def classify_codex_error(text):
    value = text or ""
    low = value.lower()
    if (
        "not supported when using codex with a chatgpt account" in low
        or _CODEX_AUTH_RE.search(value)
        or (
            "subscription" in low
            and any(
                word in low
                for word in (
                    "expired",
                    "required",
                    "inactive",
                    "upgrade",
                    "not included",
                    "not active",
                )
            )
        )
    ):
        return "authentication"
    if _CODEX_RATE_RE.search(value):
        return "rate_limit"
    if _CODEX_CONFIG_RE.search(value):
        return "configuration"
    return None


def codex_restrictions():
    # Keep provider and model settings, but never start user-configured MCP servers.
    root = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    cfg = root / "config.toml"
    settings = ['web_search="disabled"', "project_doc_max_bytes=0", "notify=[]"]
    if cfg.is_file():
        config = tomllib.loads(cfg.read_text(encoding="utf-8-sig"))
        for name in config.get("mcp_servers", {}):
            if (
                not name.replace("-", "").replace("_", "").isalnum()
                or name == "history"
            ):
                raise ValueError("isolation")
            settings.append("mcp_servers." + name + ".enabled=false")
    return settings


class CodexRuntime(AgentRuntime):
    native_source = "codex"

    def command(self, folder, py, args, snapshot):
        engine = self.engine
        cmd = [
            engine["exe"],
            "exec",
            "--ephemeral",
            "--skip-git-repo-check",
            "--sandbox",
            "read-only",
        ]
        if engine.get("model"):
            cmd.extend(["-m", engine["model"]])
        for feature in DISABLED:
            cmd.extend(["--disable", feature])
        for setting in codex_restrictions() + (
            []
            if snapshot
            else [
                "mcp_servers.history.command=" + json.dumps(str(py)),
                "mcp_servers.history.args=" + json.dumps(args),
                "mcp_servers.history.env_vars=" + json.dumps(PROXY_KEYS),
                "mcp_servers.history.required=true",
                'mcp_servers.history.default_tools_approval_mode="approve"',
                f"mcp_servers.history.tool_timeout_sec={max(1, int(remaining(INVESTIGATION_SECONDS)))}",
            ]
        ):
            cmd.extend(["-c", setting])
        return [*cmd, "--json", "-o", str(folder / "answer"), "-"]


RUNTIMES = {
    "codex": CodexRuntime,
    "claude": ClaudeRuntime,
    "workbuddy": WorkBuddyRuntime,
    "agy": AntigravityRuntime,
    "dsh": DshRuntime,
}

"""Local installation checks. Do not enumerate conversations or publish results."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import NO_WINDOW
from .engines import launcher
from .proxy import agent_env
from .sources import SOURCES


def acp_command(source, folder):
    if source == "agy" and (exe := shutil.which("agy")):
        return [
            exe,
            "acp",
            "--app-data-dir",
            "antigravity-cli",
            "--include-default-customizations=false",
            "--sandbox",
        ]
    if source == "workbuddy":
        cmd = launcher(source)
        if not cmd:
            return None
        return [
            *cmd,
            "--acp",
            "--setting-sources",
            "",
            "--settings",
            '{"disableAllHooks":true}',
            "--strict-mcp-config",
            "--tools",
            "",
            "--permission-mode",
            "dontAsk",
        ]
    return None


def acp_probe(source):
    with tempfile.TemporaryDirectory(prefix="mypeople-acp-") as folder:
        cmd = acp_command(source, folder)
        if not cmd:
            return None
        request = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": 1,
                "clientCapabilities": {},
                "clientInfo": {"name": "MyPeople", "version": "0.1"},
            },
        }
        try:
            with subprocess.Popen(
                cmd,
                cwd=folder,
                env={**agent_env(), "HOME": folder, "USERPROFILE": folder},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            ) as proc:
                try:
                    out, _ = proc.communicate(
                        json.dumps(request).encode() + b"\n", timeout=5
                    )
                except subprocess.TimeoutExpired:
                    proc.kill()
                    out, _ = proc.communicate()
            for line in out.splitlines():
                if not line.startswith(b"{"):
                    continue
                msg = json.loads(line)
                if msg.get("id") == 1 and "result" in msg:
                    caps = msg["result"]["agentCapabilities"].get(
                        "sessionCapabilities", {}
                    )
                    return [k for k in ("list", "fork", "close", "delete") if k in caps]
        except OSError, ValueError, KeyError, TypeError, AttributeError:
            pass
        return None


def inspect_sources(engine):
    home = Path.home()
    appdata = {
        "darwin": home / "Library/Application Support",
        "win32": Path(os.environ.get("APPDATA", home / "AppData/Roaming")),
    }.get(sys.platform, Path(os.environ.get("XDG_CONFIG_HOME", home / ".config")))
    roots = {
        "codex": [home / ".codex/sessions", home / ".codex/state_5.sqlite"],
        "claude": [home / ".claude/projects"],
        "agy": [
            home / ".gemini" / folder / "brain"
            for folder in ("antigravity", "antigravity-cli")
        ],
        "dsh": [home / ".dsh/sessions"],
        "workbuddy": [home / ".workbuddy/workbuddy.db"],
        "orca": [appdata / "orca/agent-session-domain.db"],
    }
    result = {}
    for source in SOURCES:
        present = any(p.exists() for p in roots[source])
        item = {"present": present, "route": "snapshot"}
        if (
            source in ("codex", "agy", "claude", "workbuddy")
            and engine["kind"] == source
            and (source != "workbuddy" or engine.get("prefix"))
        ):
            item["route"] = "native/snapshot"
        if source == engine["kind"] == "dsh" and os.name == "posix":
            item["route"] = "seed/snapshot"
        if source == "orca" and engine["kind"] in (
            "codex",
            "claude",
            "agy",
            "workbuddy",
        ):
            item["route"] = "delegate/snapshot"
        if present and source in ("agy", "workbuddy"):
            item["acp"] = acp_probe(source)
        result[source] = item
    return result

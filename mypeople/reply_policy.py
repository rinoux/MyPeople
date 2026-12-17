"""Local reply settings. Project roots never travel through the Hub."""

import json
import os
import shutil
import sys
from pathlib import Path

from .dialogue import is_direct
from .onboard import write


def codex_path():
    exe = shutil.which("codex")
    if os.name == "nt" and (not exe or Path(exe).suffix != ".exe"):
        directory = Path(os.environ["APPDATA"]) / "npm/node_modules/@openai/codex"
        exe = next(
            directory.glob("node_modules/@openai/codex-win32-*/vendor/*/bin/codex.exe"),
            None,
        )
    if not exe and sys.platform == "darwin":
        candidate = Path(
            "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
        )
        if candidate.is_file():
            exe = candidate
    return str(Path(exe).absolute()) if exe else None


def cursor(client):
    after = 0
    while True:
        page = client.inbox(after)
        after = page["after"]
        if not page["more"]:
            return after


def validate_roots(add):
    updated = []
    for entry in add:
        root = Path(entry)
        if not root.is_absolute() or not root.is_dir() or root.is_symlink():
            raise ValueError("请指定已存在的项目绝对目录")
        resolved = root.resolve(strict=True)
        if (
            root != resolved
            or resolved.parent == resolved
            or resolved == Path.home().resolve()
        ):
            raise ValueError("请指定具体项目的真实目录")
        if str(resolved) not in updated:
            updated.append(str(resolved))
    return updated


def initialize_defaults(client, roots=()):
    config = client.inbox_path.with_suffix(".auto.json")
    settings = json.loads(config.read_text()) if config.exists() else {}
    if "default" in settings or (not settings and config.exists()):
        return
    exe = settings.get("codex") or codex_path()
    settings["default"] = {
        "from": ["*"],
        "sources": ["all"],
        "codex": exe,
        "model": settings.get("model"),
        "after": cursor(client),
        "projects": list(roots),
    }
    write(config, json.dumps(settings).encode())


def effective(settings, channel):
    default = settings.get("default", {})
    if channel:
        scopes = settings.get("channels", {})
        if channel in scopes:
            return scopes[channel]
        if not is_direct(channel):
            return default
        # A migrated pair keeps the owner's private limits, including disabled and cursor.
    if "after" in settings or settings.get("disabled"):
        return {k: v for k, v in settings.items() if k not in ("default", "channels")}
    return default


def projects(client, channel, add):
    if channel and channel not in client.contacts(channel).get("channels", []):
        raise ValueError("未知频道")
    config = client.inbox_path.with_suffix(".auto.json")
    raw = config.read_bytes() if config.exists() else b"{}"
    settings = json.loads(raw)
    policy = effective(settings, channel)
    roots = policy.get("projects", [])
    enabled = "after" in policy
    if not add:
        return {
            "channel": channel,
            "enabled": enabled,
            "projects": roots,
            "unrestricted": enabled and not roots,
        }
    if not enabled:
        raise ValueError("该范围已停用自动回复，未更改")
    updated = roots.copy()
    for root in validate_roots(add):
        if root not in updated:
            updated.append(root)
    if updated != roots:
        policy = {**policy, "projects": updated, "after": cursor(client)}
        if channel:
            settings.setdefault("channels", {})[channel] = policy
        else:
            settings.update(policy)
        if config.read_bytes() != raw:
            raise ValueError("设置已变化，请重新核对")
        write(config, json.dumps(settings).encode())
    return {
        "channel": channel,
        "enabled": True,
        "projects": updated,
        "unrestricted": False,
        "previously_unrestricted": not roots,
    }

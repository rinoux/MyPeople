"""Configure the selected host only. Preserve unrelated MCP entries."""

import json
import os
import plistlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import tomlkit

from . import NO_WINDOW
from .dialogue import REPLY_WAIT_SECONDS

HOSTS = {
    "dsh": (".dsh/skills", ".mypeople/dsh.json"),
    "codex": (".codex/skills", ".codex/config.toml"),
    "agy": (".gemini/config/skills", ".gemini/config/mcp_config.json"),
    "claude": (".claude/skills", ".claude.json"),
    "workbuddy": (".workbuddy/skills", ".workbuddy/mcp.json"),
}


def write(path, content):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(content)
    os.replace(f.name, path)


def host_config(host):
    path = Path.home() / HOSTS[host][1]
    if path.is_symlink():
        raise ValueError("Refusing to overwrite linked configuration")
    old = path.read_text(encoding="utf8") if path.exists() else ""
    if host == "codex":
        doc = tomlkit.parse(old)
        servers = doc.setdefault("mcp_servers", tomlkit.table())
    else:
        doc = json.loads(old or "{}")
        servers = doc.setdefault("mcpServers", {})
    return path, old, doc, servers


def previous_connection(host):
    entry = host_config(host)[3].get("MyPeopleLink", {})
    if not Path(entry.get("command", "")).is_relative_to(
        Path.home() / ".mypeople/releases"
    ):
        return {}
    args = entry.get("args", [])
    return {
        flag: args[i + 1]
        for i, flag in enumerate(args[:-1])
        if flag in ("--url", "--profile", "--ca")
    }


def configure(host, params, *, check=False):
    path, old, doc, servers = host_config(host)
    name = "MyPeopleLink"
    if any(key.lower() == name.lower() and key != name for key in servers):
        raise ValueError("Existing MyPeopleLink with different spelling")
    entry = servers.get(name, {})
    if entry and (
        entry.get("command") != params[0]
        and not Path(entry.get("command", "")).is_relative_to(
            Path.home() / ".mypeople/releases"
        )
    ):
        raise ValueError("Existing MyPeopleLink belongs to another installation")
    if check:
        return
    entry.update(command=params[0], args=params[1:] + ["--send"])
    if host == "codex":
        entry["tool_timeout_sec"] = max(
            entry.get("tool_timeout_sec", 0), REPLY_WAIT_SECONDS + 60
        )
    if host in ("workbuddy", "claude"):
        entry["type"] = "stdio"
    servers[name] = entry
    content = (
        tomlkit.dumps(doc)
        if host == "codex"
        else json.dumps(doc, indent=2, ensure_ascii=False)
    )
    if old != content:
        if old:
            write(Path.home() / ".mypeople" / (host + ".before-link"), old.encode())
        write(path, content.encode())


def autostart(params):
    label = "com.rinoux.mypeople.inbox"
    params = [*params, "--daemon"]
    home = Path.home()
    log = home / ".mypeople/inbox.log"
    if sys.platform == "darwin":
        path = home / "Library/LaunchAgents" / (label + ".plist")
        domain = f"gui/{os.getuid()}"
        if path.exists() and plistlib.loads(path.read_bytes()).get("Label") != label:
            raise ValueError("Conflicting login job")
        content = plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": params,
                "RunAtLoad": True,
                "KeepAlive": True,
                "ThrottleInterval": 15,
                "ProcessType": "Background",
                "StandardErrorPath": str(log),
            }
        )
        if (
            path.exists()
            and path.read_bytes() == content
            and subprocess.run(
                ["launchctl", "print", domain + "/" + label],
                capture_output=True,
                check=False,
            ).returncode
            == 0
        ):
            return
        write(path, content)
        subprocess.run(
            ["launchctl", "bootout", domain + "/" + label],
            capture_output=True,
            check=False,
        )
        # bootout can return before launchd releases the previous job.
        command = ["launchctl", "bootstrap", domain, str(path)]
        for delay in (0.25, 0.5, 1, 2):
            result = subprocess.run(command, check=False, capture_output=True)
            if result.returncode != 5:
                result.check_returncode()
                return
            time.sleep(delay)
        subprocess.run(command, check=True)
    elif os.name == "nt":
        # Keep paths and arbitrary user names out of the PowerShell program text.
        env = {
            **os.environ,
            "MP_PY": str(Path(sys.executable).with_name("pythonw.exe")),
            "MP_ARGS": subprocess.list2cmdline(["-m", "mypeople.link", *params[1:]]),
        }
        subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                """
$ErrorActionPreference='Stop'
$name='MyPeopleInbox'
$user=[Security.Principal.WindowsIdentity]::GetCurrent().Name
$act=New-ScheduledTaskAction -Execute $env:MP_PY -Argument $env:MP_ARGS
$tr=New-ScheduledTaskTrigger -AtLogOn -User $user
$principal=New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
$settings=New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$old=Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
if($old){if($old.Actions[0].Arguments -notlike '*-m mypeople.link *'){throw 'Task name in use'}
Stop-ScheduledTask -TaskName $name}
Register-ScheduledTask -TaskName $name -Action $act -Trigger $tr -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName $name
""",
            ],
            check=True,
            env=env,
            creationflags=NO_WINDOW,
        )
    else:
        path = home / ".config/systemd/user/mypeople-inbox.service"
        command = " ".join(
            json.dumps(p, ensure_ascii=False).replace("%", "%%").replace("$", "$$")
            for p in params
        )
        write(
            path,
            (
                "[Unit]\nDescription=MyPeople inbox\n[Service]\nExecStart="
                + command
                + "\nRestart=always\nRestartSec=10\n[Install]\nWantedBy=default.target\n"
            ).encode(),
        )
        for args in (["daemon-reload"], ["enable", path.name], ["restart", path.name]):
            subprocess.run(["systemctl", "--user", *args], check=True)

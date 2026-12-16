"""Install or refresh the repository Skill and register this device with its Hub."""

import argparse
import getpass
import hashlib
import json
import os
import re
import secrets
import shutil
import sys
import tempfile
from pathlib import Path
from uuid import uuid4

from .link import SKILL_VERSION, Link
from .onboard import HOSTS, autostart, configure, previous_connection, write
from .proxy import remember_local_proxy
from .reply_policy import cursor, initialize_defaults, validate_roots
from .updates import check_install, enroll

SOURCE = Path(__file__).resolve().parents[1] / ".agents/skills/mypeople"
FILES = ("SKILL.md", "agents/openai.yaml")


def private_json(path):
    if path.is_symlink() or (os.name != "nt" and path.stat().st_mode & 0o077):
        raise ValueError("Use a private file with mode 600")
    return json.loads(path.read_text(encoding="utf8"))


def install(args):
    home = Path.home() / ".mypeople"
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    host = getattr(args, "host", None)
    old = previous_connection(host) if host else {}
    args.url = (args.url or old.get("--url", "")).rstrip("/")
    if not args.url:
        raise ValueError("First install requires --url https://your-hub")
    if args.url != old.get("--url", "").rstrip("/"):
        old = {}
    hub_id = hashlib.sha256(args.url.encode()).hexdigest()[:24]
    profile = args.profile or Path(
        old.get("--profile", home / f"hub-{hub_id}.mypeople.json")
    )
    ca = args.ca or (Path(old["--ca"]) if "--ca" in old else None)
    roots = validate_roots(getattr(args, "project", []))
    if host:
        check_install(SKILL_VERSION)
        exe = Path(sys.executable).parent / (
            "mypeople-link.exe" if os.name == "nt" else "mypeople-link"
        )
        params = [str(exe), "--profile", str(profile.absolute()), "--url", args.url]
        if ca:
            params.extend(["--ca", str(ca.absolute())])
        print(
            "MyPeople 默认向频道成员和配对联系人自动答复，检索本机已适配的历史来源。未限定项目时可能涉及私人会话。Codex 临时分支会将所选会话上下文交给模型，可能含未脱敏工具输出。可在本机限定项目或关闭。",
            flush=True,
        )
        configure(host, params, check=True)
    target = args.skills_dir / "mypeople"
    if target.is_symlink() or target.resolve() == SOURCE.resolve():
        raise ValueError("Choose a separate non-symlink installation directory")
    if args.action == "update" and not (target / "SKILL.md").is_file():
        raise ValueError("Skill missing. Use install first")
    files = list(FILES)
    if host in ("agy", "dsh") and not (SOURCE / "scripts/client").is_dir():
        files.append("scripts/contact.py")
    if host and (SOURCE / "scripts/client").is_dir():
        files.extend(
            str(p.relative_to(SOURCE).as_posix())
            for p in sorted((SOURCE / "scripts").rglob("*"))
            if p.is_file() and "__pycache__" not in p.parts
        )
    if target.exists():
        entries = {
            p.relative_to(target).as_posix() for p in target.rglob("*") if p.is_file()
        }
        # Older managed releases included the Hub public certificate in the Skill.
        if old.get("--ca") and ca:
            legacy = "scripts/client/certs/" + Path(old["--ca"]).name
            if (
                legacy in entries
                and (target / legacy).read_bytes() == Path(old["--ca"]).read_bytes()
            ):
                entries.remove(legacy)
        if (
            not (target / "SKILL.md").is_file()
            or entries - set(files)
            or any(p.is_symlink() for p in target.rglob("*"))
        ):
            raise ValueError(
                "Unmanaged files in target. Choose another skills directory"
            )
    if not all((SOURCE / f).is_file() for f in FILES):
        raise ValueError("Run from a MyPeople checkout after uv sync --frozen")
    invite = private_json(args.invite) if args.invite else None
    if not profile.exists() and not invite and (host or getattr(args, "code", False)):
        if sys.stdin.isatty():
            code = getpass.getpass("MyPeople 邀请码（输入不显示）: ").strip()
        else:
            code = sys.stdin.readline().strip()
        match = re.fullmatch(r"MP-([a-z][a-z0-9_-]{0,39})-([0-9a-f]{24})", code)
        if match:
            invite = {"handle": match[1], "invite": code}
        elif re.fullmatch(r"MPC(?:-[A-F0-9]{4}){6}", code.upper()):
            name = input("姓名或昵称: ").strip()
            default = getpass.getuser().lower()
            if not re.fullmatch("[a-z][a-z0-9_-]{0,39}", default):
                default = ""
            prompt = f"英文账号（回车确认 {default}）: " if default else "英文账号: "
            account = input(prompt).strip().lower() or default
            if not re.fullmatch("[a-z][a-z0-9_-]{0,39}", account):
                raise ValueError(
                    "账号需以英文字母开头，最多40位，可用字母、数字、下划线和短横线"
                )
            if not 1 <= len(name) <= 60 or not name.isprintable():
                raise ValueError("请输入1至60个可显示的字符作为昵称")
            invite = {"handle": account, "invite": code.upper(), "name": name}
        else:
            raise ValueError("请输入有效的 MyPeople 邀请码")
    client = Link(args.url, profile, ca=ca) if profile.exists() else None
    engine = None
    if host:
        from .runtime import check_engine

        config = client.inbox_path.with_suffix(".auto.json") if client else None
        # Older first installs keyed the policy by the pending credential filename.
        legacy = None
        if client and not config.exists():
            suffix = config.name.removeprefix(profile.stem)
            for stem in (profile.name + "." + client.handle, profile.name):
                candidate = profile.with_name(stem + suffix)
                if candidate.is_file():
                    legacy = candidate
                    break
        if roots and (legacy or (config and config.exists())):
            raise ValueError("已有回复设置，请在本机对话中给指定频道追加项目。")
        settings = json.loads(config.read_text()) if config and config.exists() else {}
        engine = check_engine(host, settings)
    device = home / "device-id"
    if not device.exists():
        with device.open("x") as f:
            f.write(uuid4().hex)
    device_id = device.read_text().strip()
    pending = profile.with_name(
        profile.name
        + ("." + invite["handle"] if invite and not args.invite else "")
        + ".pending"
    )
    if profile.exists():
        credentials = profile
    else:
        if not invite:
            raise ValueError("First install requires --invite or an existing profile")
        if not pending.exists():
            with os.fdopen(
                os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
            ) as f:
                json.dump(
                    {"handle": invite["handle"], "token": secrets.token_urlsafe(32)}, f
                )
        credentials = pending
    handle = private_json(credentials)["handle"]
    if invite and handle != invite["handle"]:
        raise ValueError("Invitation and profile do not match")
    if client is None:
        client = Link(args.url, credentials, ca=ca)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=target.parent, prefix=".mypeople-") as work:
        staged = Path(work) / "new"
        (staged / "agents").mkdir(parents=True)
        revision = hashlib.sha256()
        for file in files:
            (staged / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / file, staged / file)
            revision.update(hashlib.sha256((staged / file).read_bytes()).digest())
        registration = {
            "handle": handle,
            "device_id": device_id,
            "skill_revision": revision.hexdigest(),
            "skill_version": SKILL_VERSION,
        }
        extra = (
            {"invite": invite["invite"]} if invite and credentials == pending else {}
        )
        if extra and "name" in invite:
            extra["name"] = invite["name"]

        def register():
            ack = client.call("register", **registration, **extra)
            if ack != registration:
                raise ValueError("Hub did not confirm this device and revision")

        if credentials == pending:
            register()
            os.link(pending, profile)
            pending.unlink()
            client = Link(args.url, profile, ca=ca)
        else:
            account = client.contacts()
            if account["me"] != handle or "skill_versions" not in account:
                raise ValueError("请核对账号并先更新 MyPeople Hub，再更新 Skill。")
        if host:
            if legacy and not config.exists():
                previous = private_json(legacy)
                if "after" in previous.get("default", {}):
                    previous["default"]["after"] = cursor(client)
                write(config, json.dumps(previous).encode())
            initialize_defaults(client, roots)
        unchanged = target.exists() and all(
            (target / f).is_file()
            and (target / f).read_bytes() == (staged / f).read_bytes()
            for f in files
        )
        if not unchanged:
            previous = target.parent / (".mypeople-backup-" + uuid4().hex)
            if target.exists():
                target.rename(previous)
            try:
                staged.rename(target)
            except OSError:
                if previous.exists():
                    previous.rename(target)
                raise
            if previous.exists():
                shutil.rmtree(previous)
        if host:
            finish(host, params, client, handle, engine)
        if credentials != pending:
            register()
        return handle, "unchanged" if unchanged else args.action


def finish(host, params, client, handle, engine):
    with client.socket() as ws:
        ws.send(json.dumps({"action": "probe"}))
        if json.loads(ws.recv(timeout=10)) != {"type": "ready", "me": handle}:
            raise ValueError("Subscription failed")
    write(client.inbox_path.with_suffix(".engine.json"), json.dumps(engine).encode())
    enroll(host, SKILL_VERSION)
    configure(host, params)
    remember_local_proxy()
    autostart(params)


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["install", "update"])
    parser.add_argument(
        "--skills-dir", type=Path, default=Path.home() / ".codex/skills"
    )
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--host", choices=[*HOSTS, "orca"])
    parser.add_argument("--via", choices=HOSTS)
    parser.add_argument(
        "--code", action="store_true", help="read invite from hidden prompt or stdin"
    )
    parser.add_argument("--url")
    parser.add_argument("--profile", type=Path)
    parser.add_argument("--invite", type=Path)
    parser.add_argument("--ca", type=Path)
    args = parser.parse_args()
    if args.host == "orca":
        from .engines import orca_agents

        if not args.via:
            parser.error("Specify the active Orca agent with --via")
        try:
            if args.via not in orca_agents():
                parser.error("Agent not installed in local Orca")
        except ValueError as exc:
            parser.error(str(exc))
        args.host = args.via
        print("Orca uses the local host configuration of", args.host, flush=True)
    elif args.via:
        parser.error("--via requires --host orca")
    if args.host:
        args.skills_dir = Path.home() / HOSTS[args.host][0]
    try:
        handle, status = install(args)
    except (ValueError, OSError, KeyError) as exc:
        parser.exit(1, f"MyPeople setup failed: {exc}\n")
    print(f"MyPeople {SKILL_VERSION} {status}. Hub registered: {handle}")


if __name__ == "__main__":
    main()

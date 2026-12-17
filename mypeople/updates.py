"""Signed, device-wide updates. No Hub credentials are used to fetch assets."""

import hashlib
import io
import json
import os
import re
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from contextlib import closing, contextmanager
from pathlib import Path
from zipfile import ZipFile

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from . import NO_WINDOW
from .onboard import HOSTS, write
from .release_key import PUBLIC_KEY

RELEASES = "https://github.com/rinoux/MyPeople/releases"
PACKAGE = "MyPeople-Skill.zip"
HERE = Path(__file__).resolve().parents[1]


def home():
    return Path.home() / ".mypeople"


def state():
    path = home() / "current.json"
    return json.loads(path.read_bytes()) if path.exists() else {}


def release(name):
    if not re.fullmatch("[0-9a-f]{20}", name):
        raise ValueError("Invalid release")
    return home() / "releases" / name


def python(root):
    return root / (
        ".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python"
    )


def revision(folder):
    digest = hashlib.sha256()
    for p in sorted(folder.rglob("*")):
        if p.is_symlink():
            raise ValueError("Unmanaged link in Skill")
        if p.is_file() and "__pycache__" not in p.parts:
            digest.update(p.relative_to(folder).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(p.read_bytes()).digest())
    return digest.hexdigest()


def destination(host):
    return Path.home() / HOSTS[host][0] / "mypeople"


@contextmanager
def exclusive():
    with closing(sqlite3.connect(home() / "update.sqlite", timeout=0)) as lock:
        lock.execute("begin immediate")
        yield


def check_install(version):
    if not PUBLIC_KEY:
        return
    old = state()
    if old and numeric(old["version"]) > numeric(version):
        raise ValueError("Refusing downgrade")


def enroll(host, version):
    if not PUBLIC_KEY or HERE.parent != home() / "releases":
        return
    with exclusive():
        check_install(version)
        old = state()
        hosts = old.get("hosts", {})
        hosts[host] = revision(destination(host))
        current = {
            "version": version,
            "release": HERE.name,
            "hosts": hosts,
            "uv": shutil.which("uv"),
            "key": PUBLIC_KEY,
            "engine": host,
        }
        write(home() / "current.json", json.dumps(current).encode())


def numeric(value):
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,5})(?:\.(?:0|[1-9][0-9]{0,5})){2}", value):
        raise ValueError("Invalid version")
    return tuple(map(int, value.split(".")))


def fetch(url, limit):
    with httpx.stream("GET", url, follow_redirects=True, timeout=20) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_bytes():
            if len(data) + len(chunk) > limit:
                raise ValueError("Oversized asset")
            data.extend(chunk)
        return bytes(data)


def manifest(version=None):
    path = "latest/download"
    if version is not None:
        numeric(version)
        path = f"download/v{version}"
    envelope = json.loads(fetch(f"{RELEASES}/{path}/update.json", 4096))
    payload = envelope["payload"].encode()
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(PUBLIC_KEY)).verify(
        bytes.fromhex(envelope["signature"]), payload
    )
    info = json.loads(payload)
    numeric(info["version"])
    if version is not None and info["version"] != version:
        raise ValueError("Release target mismatch")
    return info


def latest(current, plan=None):
    target = None
    if plan is not None:
        if plan["mode"] not in ("auto", "managed"):
            raise ValueError("Unknown update mode")
        target = plan["version"]
        if target and numeric(target) <= numeric(current["version"]):
            target = None
        if plan["mode"] == "managed" and not target:
            return None
    info = manifest(target)
    if numeric(info["version"]) <= numeric(current["version"]):
        return None
    return info


def stage(info, current):
    url = f"{RELEASES}/download/v{info['version']}/{PACKAGE}"
    data = fetch(url, 16 << 20)
    if hashlib.sha256(data).hexdigest() != info["sha256"]:
        raise ValueError("Bad package digest")
    with (
        tempfile.TemporaryDirectory(dir=home()) as tmp,
        ZipFile(io.BytesIO(data)) as archive,
    ):
        if sum(p.file_size for p in archive.infolist()) > 64 << 20:
            raise ValueError("Oversized contents")
        for path in archive.namelist():
            if (
                not path.startswith("mypeople/")
                or "\\" in path
                or ":" in path
                or ".." in path.split("/")
            ):
                raise ValueError("Invalid package path")
        archive.extractall(tmp)
        root = Path(tmp) / "mypeople"
        prepare = runpy.run_path(str(root / "scripts/join.py"))["prepare"]
        tool = prepare(root, root / "scripts/client", current["uv"] or "uv")
    candidate = tool.parents[2]
    if candidate == release(current["release"]):
        raise ValueError("Duplicate package")
    return candidate


def validate(candidate, current, info, client):
    policy = client.inbox_path.with_suffix(".auto.json")
    subprocess.run(
        [
            str(python(candidate)),
            "-I",
            "-B",
            "-m",
            "mypeople.updates",
            info["version"],
            PUBLIC_KEY,
            current["engine"],
            str(policy),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=sys.stderr if sys.platform == "win32" else None,
        check=True,
        timeout=240,
        creationflags=NO_WINDOW,
    )


def images_enabled():
    current = state() if PUBLIC_KEY else {}
    if "images" in current:
        return current["images"]
    if not current:
        return True
    # The old launcher writes only the previous release ID at first activation.
    if numeric(current["version"]) < (0, 3, 3):
        return False
    if current["version"] == "0.3.6" and current.get("previous"):
        path = release(current["previous"]) / "pyproject.toml"
        return path.exists() and numeric(
            tomllib.loads(path.read_text())["project"]["version"]
        ) >= (0, 3, 3)
    return True


def activate(candidate, current, info, client, ready, start):
    source = candidate / ".agents/skills/mypeople"
    digest = revision(source)
    new = {
        **current,
        "version": info["version"],
        "release": candidate.name,
        "previous": current["release"],
        "images": images_enabled(),
        "hosts": dict.fromkeys(current["hosts"], digest),
    }
    with exclusive(), tempfile.TemporaryDirectory(dir=home()) as tmp:
        if state() != current:
            raise ValueError("Concurrent install")
        backups = []
        registering = False
        try:
            for host, before in current["hosts"].items():
                dest = destination(host)
                if dest.is_symlink() or revision(dest) != before:
                    raise ValueError("Modified Skill")
                staged = Path(tmp) / (host + "-new")
                shutil.copytree(
                    source, staged, ignore=shutil.ignore_patterns("__pycache__")
                )
                backup = Path(tmp) / host
                dest.rename(backup)
                backups.append((backup, dest))
                staged.rename(dest)
            registration = {
                "handle": client.handle,
                "device_id": (home() / "device-id").read_text().strip(),
                "skill_version": new["version"],
                "skill_revision": digest,
            }
            if "update_seq" in info:
                registration["update_seq"] = str(info["update_seq"])
            registering = True
            if (
                not ready()
                or client.call("register", **registration) != registration
                or not ready()
            ):
                raise ValueError("Update health check failed")
            start()
            if not ready():
                raise RuntimeError("Listener exited during activation")
            write(home() / "current.json", json.dumps(new).encode())
        except BaseException:
            for backup, dest in reversed(backups):
                if dest.exists():
                    dest.rename(Path(tmp) / (backup.name + "-failed"))
                backup.rename(dest)
            if registering:
                registration.pop("update_seq", None)
                registration.update(
                    skill_version=current["version"],
                    skill_revision=current["hosts"][current["engine"]],
                )
                client.call("register", **registration)
            raise
    return new


if __name__ == "__main__":
    if sys.platform == "win32":
        # Older pythonw launchers pass unwritable handles. Even a successful
        # probe then exits with 120 when Python flushes its output.
        sys.stdout = open(os.devnull, "w", encoding="utf-8")  # noqa: SIM115 - keep open through interpreter shutdown
        sys.stderr = (home() / "inbox.log").open("a", encoding="utf-8")

    from .link import SKILL_VERSION
    from .runtime import check_engine

    expected, key, host, config = sys.argv[1:]
    if SKILL_VERSION != expected or key != PUBLIC_KEY:
        raise SystemExit("Package identity mismatch")
    engine = Path(config).with_suffix("").with_suffix(".engine.json")
    check_engine(host, {}, installed=json.loads(engine.read_text()))

"""Sign a reproducible Skill locally or verify the tag before publishing."""

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tomllib
from pathlib import Path

from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

root = Path(__file__).resolve().parents[1]


def git(*args):
    return subprocess.check_output(["git", *args], cwd=root).decode().strip()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["tag", "verify"])
    parser.add_argument("tag")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if args.tag != "v" + version:
        raise SystemExit("Tag does not match pyproject.toml")
    if args.action == "tag" and git("status", "--porcelain"):
        raise SystemExit("Commit changes before signing")
    public = (root / "tools/release.pub").read_text().strip()
    args.out.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, str(root / "tools/pack.py"), str(args.out)],
        env={**os.environ, "MYPEOPLE_PUBLIC_KEY": public},
        check=True,
    )
    archive = args.out / "MyPeople-Skill.zip"
    manifest = {
        "version": version,
        "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
        "commit": git("rev-parse", "HEAD"),
    }
    # Only these two transition tags must be readable by frozen launchers.
    if version in ("0.3.6", "0.3.7"):
        manifest["permissions"] = 1 if version == "0.3.6" else 2
    raw = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    if args.action == "tag":
        path = Path.home() / ".config/mypeople-release/signing.key"
        if path.is_symlink() or path.stat().st_mode & 0o077:
            raise SystemExit("Expected a private signing key with mode 0600")
        key = Ed25519PrivateKey.from_private_bytes(path.read_bytes())
        if key.public_key().public_bytes_raw().hex() != public:
            raise SystemExit("Signing key mismatch")
        envelope = {"payload": raw.decode(), "signature": key.sign(raw).hex()}
    else:
        ref = "refs/tags/" + args.tag
        if git("rev-parse", ref + "^{commit}") != manifest["commit"]:
            raise SystemExit("Tag does not reference this checkout")
        envelope = json.loads(git("for-each-ref", "--format=%(contents)", ref))
        if envelope["payload"] != raw.decode():
            raise SystemExit("Tag payload does not match rebuilt release")
    Ed25519PublicKey.from_public_bytes(bytes.fromhex(public)).verify(
        bytes.fromhex(envelope["signature"]), raw
    )
    output = args.out / "update.json"
    output.write_text(json.dumps(envelope), encoding="utf8")
    if args.action == "tag":
        git("tag", "-a", args.tag, "-F", str(output.resolve()), manifest["commit"])
    print("Verified", args.tag, manifest["sha256"])


if __name__ == "__main__":
    main()

"""Run with uv run --no-project --python 3.14 scripts/join.py HOST."""

import argparse
import hashlib
import os
import shutil
import subprocess
from pathlib import Path


def prepare(root, package, uv):
    files = {Path(f): package / f for f in ("pyproject.toml", "uv.lock")}
    files.update(
        {Path("mypeople") / p.name: p for p in (package / "mypeople").glob("*.py")}
    )
    for pattern in (
        "tray_ui/*",
        "tray_ui/icons/*",
        "workbuddy.mjs",
        "workbuddian/*.mjs",
        "workbuddian/LICENSE",
    ):
        for file in (package / "mypeople").glob(pattern):
            if file.is_file():
                files[file.relative_to(package)] = file
    for name in ("SKILL.md", "agents/openai.yaml"):
        files[Path(".agents/skills/mypeople") / name] = root / name
    # Keep the portable installer in the installed Skill as well.
    payload = Path(".agents/skills/mypeople/scripts")
    files[payload / "join.py"] = Path(__file__).resolve()
    files[payload / "contact.py"] = root / "scripts/contact.py"
    for path, source in list(files.items()):
        if path.parts[0] != ".agents":
            files[payload / "client" / path] = source
    stamp = hashlib.sha256()
    for path in sorted(files):
        stamp.update(str(path).encode())
        stamp.update(hashlib.sha256(files[path].read_bytes()).digest())
    release = Path.home() / ".mypeople/releases" / stamp.hexdigest()[:20]
    for path, source in files.items():
        dest = release / path
        dest.parent.mkdir(
            mode=0o755 if os.name == "nt" else 0o700, parents=True, exist_ok=True
        )
        if dest.exists():
            if dest.read_bytes() != source.read_bytes():
                raise SystemExit("Local release changed. Check the installation.")
        else:
            shutil.copyfile(source, dest)
    subprocess.run(
        [uv, "sync", "--frozen", "--no-dev", "--python", "3.14"],
        cwd=release,
        check=True,
        stdin=subprocess.DEVNULL,
    )
    tool = release / (
        ".venv/Scripts/mypeople-skill.exe"
        if os.name == "nt"
        else ".venv/bin/mypeople-skill"
    )
    return tool


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "host", choices=("codex", "claude", "agy", "workbuddy", "dsh", "orca")
    )
    parser.add_argument("--via", choices=("codex", "claude", "agy", "workbuddy", "dsh"))
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--url")
    parser.add_argument("--ca", type=Path)
    parser.add_argument("--invite", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    package = root / "scripts/client"
    if not package.exists():
        package = root.parents[2]
    tool = prepare(root, package, "uv")
    command = [str(tool), "install", "--host", args.host]
    if args.via:
        command.extend(["--via", args.via])
    if args.url:
        command.extend(["--url", args.url])
    for flag, path in [("--ca", args.ca), ("--invite", args.invite)]:
        if path:
            command.extend([flag, str(path.resolve(strict=True))])
    for project in args.project:
        command.extend(["--project", project])
    raise SystemExit(
        subprocess.run(command, cwd=tool.parents[2], check=False).returncode
    )


if __name__ == "__main__":
    main()

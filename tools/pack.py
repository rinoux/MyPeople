"""Build the shareable Skill from an allowlist. No local profiles or caches."""

import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile, ZipInfo

root = Path(__file__).resolve().parents[1]
skill = root / ".agents/skills/mypeople"
name = "MyPeople-Skill.zip"
target = (
    Path(sys.argv[1]).expanduser() if len(sys.argv) > 1 else Path.home() / "Downloads"
)
if target.is_dir():
    target /= name
if len(sys.argv) > 2 or target.name != name:
    raise SystemExit("Usage: python tools/pack.py [directory or MyPeople-Skill.zip]")

with TemporaryDirectory(dir=target.parent) as tmp:
    archive = Path(tmp) / name
    # The Mac signer and the Linux runner must hash identical bytes.
    with ZipFile(archive, "x") as out:
        for name in (
            "SKILL.md",
            "agents/openai.yaml",
            "scripts/join.py",
            "scripts/contact.py",
        ):
            out.writestr(ZipInfo("mypeople/" + name), (skill / name).read_bytes())
        for file in [
            root / "pyproject.toml",
            root / "uv.lock",
            *sorted((root / "mypeople").glob("*.py")),
            root / "mypeople/tray_ui/index.html",
            root / "mypeople/tray_ui/panel.js",
            root / "mypeople/tray_ui/style.css",
            *sorted((root / "mypeople/tray_ui/icons").glob("*.png")),
            *sorted((root / "mypeople/tray_ui/icons").glob("*.ico")),
            root / "mypeople/workbuddy.mjs",
            *sorted((root / "mypeople/workbuddian").glob("*.mjs")),
            root / "mypeople/workbuddian/LICENSE",
        ]:
            dest = "mypeople/scripts/client/" + file.relative_to(root).as_posix()
            if file.name == "release_key.py" and (
                key := os.getenv("MYPEOPLE_PUBLIC_KEY")
            ):
                out.writestr(
                    ZipInfo(dest),
                    file.read_text().replace(
                        'PUBLIC_KEY = ""', f'PUBLIC_KEY = "{bytes.fromhex(key).hex()}"'
                    ),
                )
            else:
                out.writestr(ZipInfo(dest), file.read_bytes())
    archive.replace(target)
print(target)

"""Build the shareable Skill from an allowlist. No local profiles or caches."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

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
    with ZipFile(archive, "x", compression=ZIP_DEFLATED) as out:
        for name in (
            "SKILL.md",
            "agents/openai.yaml",
            "scripts/join.py",
            "scripts/contact.py",
        ):
            out.write(skill / name, "mypeople/" + name)
        for file in [
            root / "pyproject.toml",
            root / "uv.lock",
            *sorted((root / "mypeople").glob("*.py")),
            root / "mypeople/workbuddy.mjs",
            *sorted((root / "mypeople/workbuddian").glob("*.mjs")),
            root / "mypeople/workbuddian/LICENSE",
        ]:
            out.write(
                file, "mypeople/scripts/client/" + file.relative_to(root).as_posix()
            )
    archive.replace(target)
print(target)

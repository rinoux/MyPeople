"""Call the managed MyPeopleLink from a Skill outside the host tool timeout."""

import argparse
import asyncio
import base64
import json
import subprocess
import sys
import tempfile
from pathlib import Path


async def call(entry, tool, image):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=entry["command"], args=entry["args"])
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def progress(current, total, message):
            if message:
                print(message, file=sys.stderr, flush=True)

        args = json.load(sys.stdin)
        if image:
            if (
                tool not in ("ask_contact", "continue_contact", "inform_contact")
                or image.is_symlink()
                or not image.is_file()
                or image.suffix.lower() not in (".png", ".jpg", ".jpeg")
            ):
                raise SystemExit("Select an authorized PNG or JPEG for a message.")
            with image.open("rb") as stream:
                data = stream.read(12 * 1024 * 1024 + 1)
            if not data or len(data) > 12 * 1024 * 1024:
                raise SystemExit("Empty image or over 12 MiB")
            args["image_base64"] = base64.b64encode(data).decode()
        result = await client.call_tool(tool, args, progress_callback=progress)
        if result.isError:
            raise SystemExit("MyPeopleLink call failed")
        if tool == "read_image":
            block = result.content[0]
            if block.type != "image" or block.mimeType not in (
                "image/png",
                "image/jpeg",
            ):
                raise SystemExit("No image")
            suffix = ".png" if block.mimeType == "image/png" else ".jpg"
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as temp:
                temp.write(base64.b64decode(block.data, validate=True))
            print(json.dumps({"image_path": temp.name}))
            return
        print(json.dumps(result.structuredContent, ensure_ascii=False))


if __name__ == "__main__":
    root = Path.home() / ".mypeople"
    parser = argparse.ArgumentParser()
    parser.add_argument("tool")
    parser.add_argument("--image", type=Path)
    parser.add_argument("--agy", action="store_const", const="agy", dest="host")
    parser.add_argument(
        "--host", default="dsh", choices=("dsh", "agy", "codex", "claude", "workbuddy")
    )
    options = parser.parse_args()
    host = options.host or "dsh"
    if host == "codex":
        import tomllib

        entry = tomllib.loads(
            (Path.home() / ".codex/config.toml").read_text(encoding="utf8")
        )["mcp_servers"]["MyPeopleLink"]
    else:
        config = (
            Path.home()
            / {
                "agy": ".gemini/config/mcp_config.json",
                "claude": ".claude.json",
                "workbuddy": ".workbuddy/mcp.json",
                "dsh": ".mypeople/dsh.json",
            }[host]
        )
        entry = json.loads(config.read_text(encoding="utf8"))["mcpServers"][
            "MyPeopleLink"
        ]
    exe = Path(entry["command"]).resolve(strict=True)
    if not exe.is_relative_to((root / "releases").resolve()) or exe.name not in (
        "mypeople-link",
        "mypeople-link.exe",
    ):
        raise SystemExit("Expected a managed MyPeople installation")
    py = exe.with_name("python.exe" if sys.platform == "win32" else "python")
    if Path(sys.prefix) != py.parent.parent:
        raise SystemExit(
            subprocess.call(
                [str(py), "-I", str(Path(__file__).resolve()), *sys.argv[1:]]
            )
        )
    asyncio.run(call(entry, options.tool, options.image))

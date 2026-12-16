"""Call the managed MyPeopleLink from a Skill outside the host tool timeout."""

import asyncio
import json
import subprocess
import sys
from pathlib import Path


async def call(entry, tool):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=entry["command"], args=entry["args"])
    async with stdio_client(params) as streams, ClientSession(*streams) as client:
        await client.initialize()

        async def progress(current, total, message):
            if message:
                print(message, file=sys.stderr, flush=True)

        result = await client.call_tool(
            tool, json.load(sys.stdin), progress_callback=progress
        )
        if result.isError:
            raise SystemExit("MyPeopleLink call failed")
        print(json.dumps(result.structuredContent, ensure_ascii=False))


if __name__ == "__main__":
    root = Path.home() / ".mypeople"
    config = root / "dsh.json"
    if sys.argv[1:2] == ["--agy"]:
        config = Path.home() / ".gemini/config/mcp_config.json"
    entry = json.loads(config.read_text(encoding="utf8"))["mcpServers"]["MyPeopleLink"]
    exe = Path(entry["command"]).resolve(strict=True)
    if not exe.is_relative_to((root / "releases").resolve()) or exe.name not in (
        "mypeople-link",
        "mypeople-link.exe",
    ):
        raise SystemExit("Expected a managed MyPeople installation")
    py = exe.with_name("python.exe" if sys.platform == "win32" else "python")
    if len(sys.argv) != (3 if sys.argv[1:2] == ["--agy"] else 2):
        raise SystemExit("Usage: contact.py [--agy] TOOL < arguments.json")
    if Path(sys.prefix) != py.parent.parent:
        raise SystemExit(
            subprocess.call(
                [str(py), "-I", str(Path(__file__).resolve()), *sys.argv[1:]]
            )
        )
    asyncio.run(call(entry, sys.argv[-1]))

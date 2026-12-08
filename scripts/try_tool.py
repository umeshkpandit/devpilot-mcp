"""Call a DevPilot tool from the terminal, without any MCP client application.

    python scripts/try_tool.py                         # list the tools
    python scripts/try_tool.py get_repository_info owner=vercel repo=next.js
    python scripts/try_tool.py get_file_contents owner=vercel repo=next.js \\
        path=package.json start_line=1 end_line=20

Arguments are ``name=value`` pairs. Numbers, true/false and null are converted;
everything else is passed as text.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def parse_arguments(pairs: list[str]) -> dict[str, Any]:
    arguments: dict[str, Any] = {}
    for pair in pairs:
        name, separator, value = pair.partition("=")
        if not separator or not name:
            raise SystemExit(f"Expected name=value, got {pair!r}")
        try:
            arguments[name] = json.loads(value)
        except json.JSONDecodeError:
            arguments[name] = value
    return arguments


async def main(argv: list[str]) -> int:
    server = StdioServerParameters(
        command=sys.executable, args=[str(PROJECT_ROOT / "server.py")], cwd=str(PROJECT_ROOT)
    )
    async with Client(server) as client:
        if not argv:
            for tool in (await client.list_tools()).tools:
                required = tool.input_schema.get("required", [])
                optional = [name for name in tool.input_schema["properties"] if name not in required]
                print(f"{tool.name}\n    required: {', '.join(required)}")
                if optional:
                    print(f"    optional: {', '.join(optional)}")
            return 0

        result = await client.call_tool(argv[0], parse_arguments(argv[1:]))
        if result.is_error:
            print("ERROR:", "".join(block.text for block in result.content), file=sys.stderr)
            return 1
        print(json.dumps(result.structured_content, indent=2, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))

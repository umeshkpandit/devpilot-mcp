"""DevPilot MCP server entry point.

Builds the server and registers the tool modules. Tool logic lives in
``tools/``; GitHub API access lives in ``github_api/``.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.mcpserver import MCPServer

from github_api.client import GitHubClient
from tools import register_tools

SERVER_NAME = "DevPilot"
SERVER_INSTRUCTIONS = (
    "AI-powered GitHub developer assistant. Use these tools to inspect GitHub "
    "repositories: metadata, files, code search, commits, and pull requests."
)


def create_server(client: GitHubClient | None = None) -> MCPServer:
    """Create a DevPilot server with all tool modules registered.

    Args:
        client: GitHub client shared by every tool; defaults to one built from
            the environment. The server closes it on shutdown.
    """
    github = client or GitHubClient()

    @asynccontextmanager
    async def lifespan(_: MCPServer) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await github.aclose()

    server = MCPServer(name=SERVER_NAME, instructions=SERVER_INSTRUCTIONS, lifespan=lifespan)
    register_tools(server, github)
    return server


mcp = create_server()


def main() -> None:
    """Run the server over stdio."""
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

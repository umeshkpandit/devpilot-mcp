"""MCP tool definitions.

Each module exposes ``register(server, client)``, which attaches its tools to
the server. Tools validate input, call into ``github_api/``, and shape the result;
they never make HTTP requests themselves.
"""

from __future__ import annotations

from mcp.server.mcpserver import MCPServer

from github_api.client import GitHubClient
from tools import commits, files, pull_requests, repository


def register_tools(server: MCPServer, client: GitHubClient) -> None:
    """Register every DevPilot tool module on ``server``, sharing one ``client``."""
    for module in (repository, files, commits, pull_requests):
        module.register(server, client)

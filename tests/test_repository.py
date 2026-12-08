"""Tests for repository information: the GitHub API operation and the MCP tool.

All HTTP is mocked; nothing here contacts GitHub.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from mcp import Client, StdioServerParameters

from config import load_settings
from github_api.client import (
    GitHubClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    GitHubResponseError,
    GitHubServerError,
)
from github_api.repositories import Repository, get_repository
from server import create_server

pytestmark = pytest.mark.anyio

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "ghp_SuperSecretToken1234567890"

Handler = Callable[[httpx.Request], httpx.Response]

# Trimmed copy of a real ``GET /repos/{owner}/{repo}`` payload.
REPO_PAYLOAD: dict[str, Any] = {
    "id": 1296269,
    "name": "Hello-World",
    "full_name": "octocat/Hello-World",
    "private": False,
    "owner": {"login": "octocat", "id": 1, "type": "User"},
    "html_url": "https://github.com/octocat/Hello-World",
    "description": "My first repository on GitHub!",
    "fork": False,
    "url": "https://api.github.com/repos/octocat/Hello-World",
    "created_at": "2011-01-26T19:01:12Z",
    "updated_at": "2024-05-01T10:20:30Z",
    "pushed_at": "2024-04-30T08:00:00Z",
    "stargazers_count": 2500,
    "watchers_count": 2500,
    "language": "Python",
    "forks_count": 1800,
    "open_issues_count": 42,
    "license": {"key": "mit", "name": "MIT License", "spdx_id": "MIT"},
    "topics": ["demo", "octocat"],
    "visibility": "public",
    "default_branch": "main",
    "permissions": {"admin": False, "push": False, "pull": True},
}

EXPECTED: dict[str, Any] = {
    "name": "Hello-World",
    "full_name": "octocat/Hello-World",
    "description": "My first repository on GitHub!",
    "owner": "octocat",
    "visibility": "public",
    "html_url": "https://github.com/octocat/Hello-World",
    "language": "Python",
    "stars": 2500,
    "forks": 1800,
    "open_issues": 42,
    "default_branch": "main",
    "license": "MIT License",
    "created_at": "2011-01-26T19:01:12Z",
    "updated_at": "2024-05-01T10:20:30Z",
    "topics": ["demo", "octocat"],
}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Recorder:
    """Handler that records requests and replies with a fixed response."""

    def __init__(
        self, status: int = 200, body: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._status = status
        self._body = REPO_PAYLOAD if body is None else body
        self._headers = headers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, json=self._body, headers=self._headers)


def make_client(handler: Handler, env: dict[str, str] | None = None) -> GitHubClient:
    return GitHubClient(load_settings(env or {}), transport=httpx.MockTransport(handler))


def error_text(result: Any) -> str:
    assert result.is_error
    return "".join(block.text for block in result.content)


# --- github_api.repositories.get_repository --------------------------------


async def test_get_repository_requests_owner_repo_endpoint() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await get_repository(client, "octocat", "Hello-World")

    assert len(recorder.requests) == 1
    assert recorder.requests[0].method == "GET"
    assert recorder.requests[0].url.path == "/repos/octocat/Hello-World"


async def test_get_repository_maps_github_fields() -> None:
    async with make_client(Recorder()) as client:
        repository = await get_repository(client, "octocat", "Hello-World")

    assert isinstance(repository, Repository)
    assert repository.model_dump(mode="json") == EXPECTED


async def test_get_repository_uses_null_for_unavailable_values() -> None:
    payload = {
        **REPO_PAYLOAD,
        "description": None,
        "language": None,
        "license": None,
    }
    del payload["topics"]
    async with make_client(Recorder(body=payload)) as client:
        repository = await get_repository(client, "octocat", "Hello-World")

    assert repository.description is None
    assert repository.language is None
    assert repository.license is None
    assert repository.topics == []


async def test_get_repository_derives_visibility_from_private_flag() -> None:
    payload = {**REPO_PAYLOAD, "private": True}
    del payload["visibility"]
    async with make_client(Recorder(body=payload)) as client:
        repository = await get_repository(client, "octocat", "Hello-World")

    assert repository.visibility == "private"


async def test_get_repository_missing_repository_raises_not_found() -> None:
    async with make_client(Recorder(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubNotFoundError):
            await get_repository(client, "octocat", "nope")


@pytest.mark.parametrize(
    "owner",
    ["", " ", "-leading", "trailing-", "has space", "has/slash", "dots.not.ok", "a" * 40, "../x"],
)
async def test_get_repository_rejects_invalid_owner(owner: str) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match="owner"):
            await get_repository(client, owner, "repo")

    assert recorder.requests == []


@pytest.mark.parametrize(
    "repo", ["", " ", ".", "..", "has space", "has/slash", "q?x=1", "a" * 101, "name#frag"]
)
async def test_get_repository_rejects_invalid_repo(repo: str) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match="repo"):
            await get_repository(client, "octocat", repo)

    assert recorder.requests == []


@pytest.mark.parametrize(
    ("owner", "repo"),
    [("octocat", "Hello-World"), ("a", "b"), ("my-org", ".github"), ("o", "repo_name.js")],
)
async def test_get_repository_accepts_valid_names(owner: str, repo: str) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await get_repository(client, owner, repo)

    assert recorder.requests[0].url.path == f"/repos/{owner}/{repo}"


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (500, None, GitHubServerError),
        (403, {"X-RateLimit-Remaining": "0"}, GitHubRateLimitError),
    ],
)
async def test_get_repository_propagates_client_errors(
    status: int, headers: dict[str, str] | None, expected: type[Exception]
) -> None:
    async with make_client(Recorder(status, {"message": "boom"}, headers)) as client:
        with pytest.raises(expected):
            await get_repository(client, "octocat", "Hello-World")


@pytest.mark.parametrize("body", [[], {"name": "only-a-name"}, {**REPO_PAYLOAD, "owner": None}])
async def test_get_repository_unexpected_payload_raises_response_error(body: Any) -> None:
    async with make_client(Recorder(body=body)) as client:
        with pytest.raises(GitHubResponseError):
            await get_repository(client, "octocat", "Hello-World")


# --- MCP tool: get_repository_info (in-memory MCP transport) ----------------


async def test_initialize_handshake_identifies_devpilot() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        assert mcp_client.server_info.name == "DevPilot"


async def test_server_exposes_get_repository_info() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = (await mcp_client.list_tools()).tools

    assert "get_repository_info" in [tool.name for tool in tools]


async def test_tool_schema_requires_owner_and_repo_and_is_read_only() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = (await mcp_client.list_tools()).tools
    tool = next(tool for tool in tools if tool.name == "get_repository_info")

    assert tool.description
    assert tool.input_schema["required"] == ["owner", "repo"]
    assert set(tool.input_schema["properties"]) == {"owner", "repo"}
    assert all(p["type"] == "string" for p in tool.input_schema["properties"].values())
    assert set(tool.output_schema["properties"]) == set(EXPECTED)
    assert tool.annotations.read_only_hint is True


async def test_tool_returns_structured_repository_info() -> None:
    recorder = Recorder()
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(
            "get_repository_info", {"owner": "octocat", "repo": "Hello-World"}
        )

    assert not result.is_error
    assert result.structured_content == EXPECTED
    assert recorder.requests[0].url.path == "/repos/octocat/Hello-World"


async def test_tool_reports_missing_repository_clearly() -> None:
    client = make_client(Recorder(404, {"message": "Not Found"}))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            "get_repository_info", {"owner": "octocat", "repo": "nope"}
        )

    text = error_text(result)
    assert "octocat/nope" in text
    assert "not found" in text.lower()
    assert "Traceback" not in text


@pytest.mark.parametrize(
    ("arguments", "field"),
    [
        ({"owner": "bad owner", "repo": "x"}, "owner"),
        ({"owner": "a" * 40, "repo": "x"}, "owner"),
        ({"owner": "octocat", "repo": "a/b"}, "repo"),
        ({"owner": "octocat", "repo": ""}, "repo"),
    ],
)
async def test_tool_reports_invalid_input_without_calling_github(
    arguments: dict[str, str], field: str
) -> None:
    recorder = Recorder()
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool("get_repository_info", arguments)

    assert f"Invalid {field}" in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_rejects_missing_required_argument() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        result = await mcp_client.call_tool("get_repository_info", {"owner": "octocat"})

    assert result.is_error


async def test_tool_reports_rate_limit_with_retry_hint() -> None:
    client = make_client(Recorder(429, {"message": "slow down"}, {"Retry-After": "30"}))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            "get_repository_info", {"owner": "octocat", "repo": "Hello-World"}
        )

    assert "rate limit" in error_text(result).lower()
    assert "30" in error_text(result)


async def test_tool_hides_unexpected_internal_errors() -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("internal detail: /Users/secret/path")

    async with Client(create_server(make_client(explode))) as mcp_client:
        result = await mcp_client.call_tool(
            "get_repository_info", {"owner": "octocat", "repo": "Hello-World"}
        )

    assert "internal detail" not in error_text(result)
    assert "unexpected" in error_text(result).lower()


async def test_tool_errors_never_contain_the_token() -> None:
    client = make_client(
        Recorder(401, {"message": f"Bad credentials {TOKEN}"}), {"GITHUB_TOKEN": TOKEN}
    )
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            "get_repository_info", {"owner": "octocat", "repo": "Hello-World"}
        )

    assert TOKEN not in error_text(result)
    assert "authentication" in error_text(result).lower()


async def test_server_shutdown_closes_the_github_client() -> None:
    client = make_client(Recorder())
    async with Client(create_server(client)):
        assert not client.is_closed

    assert client.is_closed


# --- real STDIO transport ---------------------------------------------------


async def test_stdio_server_handshake_and_tool_listing() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(PROJECT_ROOT / "server.py")], cwd=str(PROJECT_ROOT)
    )
    async with Client(params) as mcp_client:
        assert mcp_client.server_info.name == "DevPilot"
        tools = (await mcp_client.list_tools()).tools

    assert "get_repository_info" in [tool.name for tool in tools]

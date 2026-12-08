"""Tests for commit history: the GitHub API operation and the MCP tool."""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client

from github_api.client import GitHubNotFoundError, GitHubRequestError, GitHubResponseError
from github_api.commits import COMMIT_MESSAGE_MAX_CHARS, CommitHistory, list_commits
from server import create_server
from tests.helpers import TOKEN, Recorder, error_text, explode, make_client

pytestmark = pytest.mark.anyio
TOOL = "list_commits"
NEXT_LINK = {"Link": '<https://api.github.com/repositories/1/commits?page=2>; rel="next"'}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def commit(sha: str, message: str = "fix: hydration mismatch", **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sha": sha,
        "commit": {
            "author": {"name": "Ada Lovelace", "email": "ada@example.com", "date": "2026-11-20T10:15:30Z"},
            "committer": {"name": "GitHub", "email": "noreply@github.com", "date": "2026-11-20T10:16:00Z"},
            "message": message,
        },
        "html_url": f"https://github.com/vercel/next.js/commit/{sha}",
        "author": {"login": "ada", "id": 1},
        "committer": {"login": "web-flow", "id": 2},
        "parents": [],
    }
    payload.update(overrides)
    return payload


DEFAULT = [commit("a" * 40), commit("b" * 40, "feat(app): add route\n\nLonger body here.")]


async def history(body: Any = None, headers: dict[str, str] | None = None, **kwargs: Any) -> tuple[CommitHistory, Recorder]:
    recorder = Recorder(body=DEFAULT if body is None else body, headers=headers)
    async with make_client(recorder) as client:
        return await list_commits(client, "vercel", "next.js", **kwargs), recorder


async def call_tool(handler: Any, env: dict[str, str] | None = None, **arguments: Any) -> Any:
    arguments = {"owner": "vercel", "repo": "next.js", **arguments}
    async with Client(create_server(make_client(handler, env))) as mcp_client:
        return await mcp_client.call_tool(TOOL, arguments)


# --- list_commits: request ---------------------------------------------------


async def test_requests_commits_endpoint_with_default_pagination() -> None:
    _, recorder = await history()

    request = recorder.requests[0]
    assert request.method == "GET"
    assert request.url.path == "/repos/vercel/next.js/commits"
    assert dict(request.url.params) == {"per_page": "20", "page": "1"}
    assert len(recorder.requests) == 1


async def test_filters_are_sent_as_query_parameters() -> None:
    _, recorder = await history(
        ref="canary",
        path="packages/next/src/server",
        author="ada",
        since="2026-11-01",
        until="2026-11-20T12:00:00+05:30",
        page=2,
        per_page=50,
    )

    assert dict(recorder.requests[0].url.params) == {
        "sha": "canary",
        "path": "packages/next/src/server",
        "author": "ada",
        "since": "2026-11-01T00:00:00Z",
        "until": "2026-11-20T06:30:00Z",
        "per_page": "50",
        "page": "2",
    }


async def test_blank_filters_are_ignored() -> None:
    found, recorder = await history(ref="", path="", author="", since="", until="")

    assert dict(recorder.requests[0].url.params) == {"per_page": "20", "page": "1"}
    assert (found.ref, found.path, found.author, found.since, found.until) == (None,) * 5


async def test_nextjs_route_path_filter_is_passed_through() -> None:
    _, recorder = await history(path="app/(shop)/[slug]/page.tsx")

    assert dict(recorder.requests[0].url.params)["path"] == "app/(shop)/[slug]/page.tsx"


# --- list_commits: mapping ---------------------------------------------------


async def test_maps_commits() -> None:
    found, _ = await history(ref="canary")

    assert found.model_dump(mode="json") == {
        "owner": "vercel",
        "repo": "next.js",
        "ref": "canary",
        "path": None,
        "author": None,
        "since": None,
        "until": None,
        "page": 1,
        "per_page": 20,
        "commits": [
            {
                "sha": "a" * 40,
                "message": "fix: hydration mismatch",
                "author_name": "Ada Lovelace",
                "author_login": "ada",
                "date": "2026-11-20T10:15:30Z",
                "html_url": f"https://github.com/vercel/next.js/commit/{'a' * 40}",
            },
            {
                "sha": "b" * 40,
                "message": "feat(app): add route\n\nLonger body here.",
                "author_name": "Ada Lovelace",
                "author_login": "ada",
                "date": "2026-11-20T10:15:30Z",
                "html_url": f"https://github.com/vercel/next.js/commit/{'b' * 40}",
            },
        ],
        "count": 2,
        "has_more": False,
    }


async def test_author_email_is_not_exposed() -> None:
    found, _ = await history()

    assert "ada@example.com" not in found.model_dump_json()


async def test_has_more_follows_link_header() -> None:
    found, _ = await history(headers=NEXT_LINK)

    assert found.has_more is True


async def test_commit_without_linked_account_or_git_author() -> None:
    body = [commit("c" * 40, author=None), {"sha": "d" * 40, "commit": {"message": "m", "author": None}}]
    found, _ = await history(body)

    assert found.commits[0].author_login is None
    assert found.commits[0].author_name == "Ada Lovelace"
    assert found.commits[1].model_dump() == {
        "sha": "d" * 40, "message": "m", "author_name": None, "author_login": None,
        "date": None, "html_url": None,
    }


async def test_long_messages_are_shortened() -> None:
    found, _ = await history([commit("e" * 40, "x" * (COMMIT_MESSAGE_MAX_CHARS + 500))])

    message = found.commits[0].message
    assert len(message) <= COMMIT_MESSAGE_MAX_CHARS + 20
    assert message.endswith("[truncated]")


async def test_empty_history() -> None:
    found, _ = await history([])

    assert (found.commits, found.count, found.has_more) == ([], 0, False)


# --- list_commits: failures and validation -----------------------------------


@pytest.mark.parametrize(
    "body", ["text", {"message": "x"}, ["x"], [{"commit": {"message": "no sha"}}], [{"sha": "abc"}], [{"sha": 5, "commit": {"message": "m"}}]]
)
async def test_unexpected_payload_raises_response_error(body: Any) -> None:
    with pytest.raises(GitHubResponseError):
        await history(body)


async def test_missing_repository_raises_not_found() -> None:
    async with make_client(Recorder(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubNotFoundError):
            await list_commits(client, "vercel", "nope")


async def test_empty_repository_raises_request_error() -> None:
    async with make_client(Recorder(409, {"message": "Git Repository is empty."})) as client:
        with pytest.raises(GitHubRequestError, match="empty"):
            await list_commits(client, "vercel", "empty")


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"repo": "a/b"}, "Invalid repo"),
        ({"ref": "bad ref"}, "Invalid ref"),
        ({"path": "../x"}, "Invalid path"),
        ({"path": "%2e%2e/x"}, "Invalid path"),
        ({"author": "two words"}, "Invalid author"),
        ({"author": "a" * 101}, "Invalid author"),
        ({"author": "x\x00"}, "Invalid author"),
        ({"since": "yesterday"}, "Invalid since"),
        ({"until": "2026-13-45"}, "Invalid until"),
        ({"since": "2026-11-20", "until": "2026-11-01"}, "Invalid until"),
        ({"page": 0}, "Invalid page"),
        ({"per_page": 0}, "Invalid per_page"),
        ({"per_page": 101}, "Invalid per_page"),
    ],
)
async def test_invalid_input_is_rejected_before_any_request(arguments: dict[str, Any], match: str) -> None:
    recorder = Recorder(body=DEFAULT)
    arguments = {"owner": "vercel", "repo": "next.js", **arguments}
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match=match):
            await list_commits(client, **arguments)

    assert recorder.requests == []


# --- MCP tool ----------------------------------------------------------------


async def test_tool_schema() -> None:
    async with Client(create_server(make_client(Recorder(body=DEFAULT)))) as mcp_client:
        tools = {tool.name: tool for tool in (await mcp_client.list_tools()).tools}

    tool = tools[TOOL]
    properties = tool.input_schema["properties"]
    assert tool.input_schema["required"] == ["owner", "repo"]
    assert set(properties) == {
        "owner", "repo", "ref", "path", "author", "since", "until", "page", "per_page",
    }
    assert properties["per_page"]["default"] == 20
    assert tool.annotations.read_only_hint is True
    assert "commit" in tool.description


async def test_tool_returns_structured_history() -> None:
    recorder = Recorder(body=DEFAULT, headers=NEXT_LINK)
    result = await call_tool(recorder, ref="canary", path="packages/next", per_page=2)

    assert not result.is_error
    data = result.structured_content
    assert dict(recorder.requests[0].url.params) == {
        "sha": "canary", "path": "packages/next", "per_page": "2", "page": "1",
    }
    assert data["count"] == 2
    assert data["has_more"] is True
    assert data["commits"][0]["sha"] == "a" * 40
    assert data["commits"][0]["date"] == "2026-11-20T10:15:30Z"


async def test_tool_reports_missing_repository_or_ref() -> None:
    result = await call_tool(Recorder(404, {"message": "Not Found"}), ref="nope")

    text = error_text(result)
    assert "vercel/next.js" in text
    assert "'nope'" in text
    assert "not found" in text.lower()


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"since": "yesterday"}, "Invalid since"),
        ({"path": "/abs"}, "Invalid path"),
        ({"per_page": 1000}, "Invalid per_page"),
    ],
)
async def test_tool_reports_invalid_input_without_calling_github(arguments: dict[str, Any], expected: str) -> None:
    recorder = Recorder(body=DEFAULT)
    result = await call_tool(recorder, **arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_reports_empty_repository() -> None:
    result = await call_tool(Recorder(409, {"message": "Git Repository is empty."}))

    assert "empty" in error_text(result)


async def test_tool_hides_unexpected_internal_errors() -> None:
    text = error_text(await call_tool(explode))

    assert "internal detail" not in text
    assert "unexpected" in text.lower()


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_tool_errors_never_contain_the_token(status: int) -> None:
    result = await call_tool(Recorder(status, {"message": f"bad {TOKEN}"}), {"GITHUB_TOKEN": TOKEN})

    assert TOKEN not in error_text(result)

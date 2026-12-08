"""Tests for code search: the GitHub API operation and the MCP tool."""

from __future__ import annotations

from typing import Any

import pytest
from mcp import Client

from github_api.client import GitHubAPIError, GitHubAuthenticationError, GitHubResponseError
from github_api.search import SEARCH_MAX_RESULTS, CodeSearchResults, search_code
from server import create_server
from tests.helpers import TOKEN, Recorder, error_text, explode, make_client

pytestmark = pytest.mark.anyio
TOOL = "search_code"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def item(path: str, fragments: list[str] | None = None, **overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "sha": f"sha-{path}",
        "url": f"https://api.github.com/repositories/1/contents/{path}",
        "html_url": f"https://github.com/vercel/next.js/blob/abc/{path}",
        "repository": {"full_name": "vercel/next.js", "private": False},
        "score": 1.0,
        "text_matches": [
            {"object_type": "FileContent", "property": "content", "fragment": f, "matches": []}
            for f in (fragments or [])
        ],
    }
    payload.update(overrides)
    return payload


def results(items: list[dict[str, Any]], total: int | None = None, **overrides: Any) -> dict[str, Any]:
    payload = {
        "total_count": len(items) if total is None else total,
        "incomplete_results": False,
        "items": items,
    }
    payload.update(overrides)
    return payload


DEFAULT = results(
    [
        item("app/layout.tsx", ["export const metadata: Metadata = {"]),
        item("app/(shop)/[slug]/page.tsx", ["generateMetadata", "export async function"]),
    ]
)


async def search(body: Any = None, **kwargs: Any) -> tuple[CodeSearchResults, Recorder]:
    recorder = Recorder(body=DEFAULT if body is None else body)
    arguments = {"owner": "vercel", "repo": "next.js", "query": "generateMetadata", **kwargs}
    async with make_client(recorder) as client:
        return await search_code(client, **arguments), recorder


async def call_tool(handler: Any, env: dict[str, str] | None = None, **arguments: Any) -> Any:
    arguments = {"owner": "vercel", "repo": "next.js", "query": "generateMetadata", **arguments}
    async with Client(create_server(make_client(handler, env))) as mcp_client:
        return await mcp_client.call_tool(TOOL, arguments)


# --- search_code: request ----------------------------------------------------


async def test_search_requests_search_endpoint_scoped_to_repository() -> None:
    _, recorder = await search()

    request = recorder.requests[0]
    assert request.method == "GET"
    assert request.url.path == "/search/code"
    assert dict(request.url.params) == {
        "q": "generateMetadata repo:vercel/next.js",
        "per_page": "10",
        "page": "1",
    }
    assert request.headers["Accept"] == "application/vnd.github.text-match+json"
    assert len(recorder.requests) == 1


async def test_search_adds_filters_and_pagination() -> None:
    _, recorder = await search(
        query="use client", path="src/app", language="TypeScript", extension="tsx", page=3, per_page=25
    )

    params = dict(recorder.requests[0].url.params)
    assert params["q"] == "use client repo:vercel/next.js path:src/app language:TypeScript extension:tsx"
    assert (params["page"], params["per_page"]) == ("3", "25")


async def test_blank_filters_are_ignored() -> None:
    _, recorder = await search(path="", language="", extension="")

    assert dict(recorder.requests[0].url.params)["q"] == "generateMetadata repo:vercel/next.js"


# --- search_code: mapping ----------------------------------------------------


async def test_search_maps_results() -> None:
    found, _ = await search()

    assert found.model_dump() == {
        "owner": "vercel",
        "repo": "next.js",
        "query": "generateMetadata",
        "path": None,
        "language": None,
        "extension": None,
        "page": 1,
        "per_page": 10,
        "total_count": 2,
        "incomplete_results": False,
        "items": [
            {
                "name": "layout.tsx",
                "path": "app/layout.tsx",
                "sha": "sha-app/layout.tsx",
                "html_url": "https://github.com/vercel/next.js/blob/abc/app/layout.tsx",
                "fragments": ["export const metadata: Metadata = {"],
            },
            {
                "name": "page.tsx",
                "path": "app/(shop)/[slug]/page.tsx",
                "sha": "sha-app/(shop)/[slug]/page.tsx",
                "html_url": "https://github.com/vercel/next.js/blob/abc/app/(shop)/[slug]/page.tsx",
                "fragments": ["generateMetadata", "export async function"],
            },
        ],
        "count": 2,
        "has_more": False,
        "notice": None,
    }


async def test_search_with_no_results() -> None:
    found, _ = await search(results([]))

    assert (found.items, found.count, found.total_count, found.has_more) == ([], 0, 0, False)


async def test_fragments_are_limited_and_only_taken_from_file_content() -> None:
    entry = item("a.ts", ["one", "two", "three", "four", "x" * 900])
    entry["text_matches"].insert(0, {"property": "path", "fragment": "path-fragment"})
    found, _ = await search(results([entry]))

    fragments = found.items[0].fragments
    assert fragments[:2] == ["one", "two"]
    assert len(fragments) == 3
    assert "path-fragment" not in fragments


async def test_long_fragments_are_shortened() -> None:
    found, _ = await search(results([item("a.ts", ["x" * 900])]))

    assert len(found.items[0].fragments[0]) <= 301


async def test_missing_optional_item_fields_default_safely() -> None:
    found, _ = await search(results([{"name": "a.ts", "path": "a.ts"}]))

    assert found.items[0].model_dump() == {
        "name": "a.ts", "path": "a.ts", "sha": None, "html_url": None, "fragments": [],
    }


@pytest.mark.parametrize(
    ("total", "page", "per_page", "has_more"),
    [(25, 1, 10, True), (25, 3, 10, False), (10, 1, 10, False), (5000, 10, 100, False)],
)
async def test_has_more_reflects_remaining_reachable_results(
    total: int, page: int, per_page: int, has_more: bool
) -> None:
    found, _ = await search(results([item("a.ts")], total=total), page=page, per_page=per_page)

    assert found.has_more is has_more


async def test_notice_when_more_matches_exist_than_github_serves() -> None:
    found, _ = await search(results([item("a.ts")], total=SEARCH_MAX_RESULTS + 1))

    assert "1,000" in found.notice


async def test_notice_when_github_reports_incomplete_results() -> None:
    found, _ = await search(results([item("a.ts")], incomplete_results=True))

    assert found.incomplete_results is True
    assert "incomplete" in found.notice


# --- search_code: failures and validation ------------------------------------


@pytest.mark.parametrize(
    "body",
    ["text", [], {"items": []}, {"total_count": "many", "items": []}, {"total_count": 1, "items": [{"name": "x"}]}, {"total_count": 1, "items": ["x"]}, {"total_count": 1, "items": {}}],
)
async def test_unexpected_payload_raises_response_error(body: Any) -> None:
    with pytest.raises(GitHubResponseError):
        await search(body)


async def test_unauthenticated_search_raises_authentication_error() -> None:
    recorder = Recorder(401, {"message": "Requires authentication"})
    async with make_client(recorder) as client:
        with pytest.raises(GitHubAuthenticationError):
            await search_code(client, "vercel", "next.js", "foo")


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"repo": "a/b"}, "Invalid repo"),
        ({"query": ""}, "Invalid query"),
        ({"query": "   "}, "Invalid query"),
        ({"query": "x" * 257}, "Invalid query"),
        ({"query": "a\x00b"}, "Invalid query"),
        ({"query": "foo repo:other/secret"}, "Invalid query"),
        ({"query": "foo ORG:acme"}, "Invalid query"),
        ({"query": "user:someone foo"}, "Invalid query"),
        ({"path": "../etc"}, "Invalid path"),
        ({"path": "/abs"}, "Invalid path"),
        ({"path": "my dir/x"}, "Invalid path"),
        ({"language": "type script"}, "Invalid language"),
        ({"language": "ts repo:x/y"}, "Invalid language"),
        ({"extension": ".tsx"}, "Invalid extension"),
        ({"extension": "t x"}, "Invalid extension"),
        ({"page": 0}, "Invalid page"),
        ({"per_page": 0}, "Invalid per_page"),
        ({"per_page": 101}, "Invalid per_page"),
        ({"page": 11, "per_page": 100}, "Invalid page"),
    ],
)
async def test_invalid_input_is_rejected_before_any_request(
    arguments: dict[str, Any], match: str
) -> None:
    recorder = Recorder(body=DEFAULT)
    arguments = {"owner": "vercel", "repo": "next.js", "query": "foo", **arguments}
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match=match):
            await search_code(client, **arguments)

    assert recorder.requests == []


@pytest.mark.parametrize("query", ["useEffect(", "className=\"flex\"", "a:b", "path/to", "reporter: x"])
async def test_ordinary_code_queries_are_accepted(query: str) -> None:
    _, recorder = await search(query=query)

    assert dict(recorder.requests[0].url.params)["q"].startswith(query)


# --- MCP tool ----------------------------------------------------------------


async def test_tool_schema() -> None:
    async with Client(create_server(make_client(Recorder(body=DEFAULT)))) as mcp_client:
        tools = {tool.name: tool for tool in (await mcp_client.list_tools()).tools}

    tool = tools[TOOL]
    properties = tool.input_schema["properties"]
    assert tool.input_schema["required"] == ["owner", "repo", "query"]
    assert set(properties) == {
        "owner", "repo", "query", "path", "language", "extension", "page", "per_page",
    }
    assert properties["per_page"]["default"] == 10
    assert properties["page"]["default"] == 1
    assert tool.annotations.read_only_hint is True
    assert "default branch" in tool.description
    assert "GITHUB_TOKEN" in tool.description


async def test_tool_returns_structured_results() -> None:
    recorder = Recorder(body=DEFAULT)
    result = await call_tool(recorder, language="TypeScript")

    assert not result.is_error
    data = result.structured_content
    assert data["count"] == 2
    assert data["language"] == "TypeScript"
    assert data["items"][1]["path"] == "app/(shop)/[slug]/page.tsx"
    assert data["items"][1]["fragments"] == ["generateMetadata", "export async function"]


async def test_tool_explains_that_search_needs_a_token() -> None:
    result = await call_tool(Recorder(401, {"message": "Requires authentication"}))

    text = error_text(result)
    assert "GITHUB_TOKEN" in text
    assert "requires" in text.lower()


async def test_tool_reports_unsearchable_repository() -> None:
    body = {"message": "Validation Failed", "errors": [{"message": "The listed users and repositories cannot be searched", "resource": "Search", "field": "q", "code": "invalid"}]}
    result = await call_tool(Recorder(422, body))

    assert "vercel/next.js" in error_text(result)
    assert "Validation Failed" in error_text(result)


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"query": " "}, "Invalid query"),
        ({"query": "x repo:a/b"}, "Invalid query"),
        ({"path": "../x"}, "Invalid path"),
        ({"per_page": 500}, "Invalid per_page"),
        ({"owner": "bad owner"}, "Invalid owner"),
    ],
)
async def test_tool_reports_invalid_input_without_calling_github(
    arguments: dict[str, Any], expected: str
) -> None:
    recorder = Recorder(body=DEFAULT)
    result = await call_tool(recorder, **arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_reports_rate_limit() -> None:
    result = await call_tool(Recorder(403, {"message": "secondary rate limit"}, {"Retry-After": "60"}))

    assert "rate limit" in error_text(result).lower()
    assert "60" in error_text(result)


async def test_tool_hides_unexpected_internal_errors() -> None:
    text = error_text(await call_tool(explode))

    assert "internal detail" not in text
    assert "unexpected" in text.lower()


@pytest.mark.parametrize("status", [401, 403, 422, 500])
async def test_tool_errors_never_contain_the_token(status: int) -> None:
    result = await call_tool(Recorder(status, {"message": f"bad {TOKEN}"}), {"GITHUB_TOKEN": TOKEN})

    assert TOKEN not in error_text(result)


async def test_api_errors_are_github_api_errors() -> None:
    with pytest.raises(GitHubAPIError):
        await search({"unexpected": True})

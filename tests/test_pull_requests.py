"""Tests for pull request details: the GitHub API operation and the MCP tool."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from mcp import Client, StdioServerParameters

from github_api.client import GitHubNotFoundError, GitHubResponseError, GitHubServerError
from github_api.pull_requests import (
    PR_BODY_MAX_CHARS,
    PR_FILES_MAX,
    PullRequest,
    get_pull_request,
)
from server import create_server
from tests.helpers import ALL_TOOLS, TOKEN, Recorder, error_text, explode, make_client

pytestmark = pytest.mark.anyio
TOOL = "get_pull_request"
PROJECT_ROOT = Path(__file__).resolve().parent.parent
PR_PATH = "/repos/vercel/next.js/pulls/42"
FILES_PATH = f"{PR_PATH}/files"
HEAD_SHA = "f" * 40


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def pr_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "number": 42,
        "title": "Fix hydration mismatch in app router",
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "user": {"login": "ada"},
        "body": "Fixes #41.\n\nExplains the change.",
        "html_url": "https://github.com/vercel/next.js/pull/42",
        "base": {"ref": "canary", "sha": "0" * 40, "repo": {"full_name": "vercel/next.js"}},
        "head": {"ref": "fix/hydration", "sha": HEAD_SHA, "repo": {"full_name": "ada/next.js"}},
        "labels": [{"name": "bug"}, {"name": "area: app"}],
        "requested_reviewers": [{"login": "grace"}],
        "created_at": "2026-11-18T09:00:00Z",
        "updated_at": "2026-11-20T10:00:00Z",
        "closed_at": None,
        "merged_at": None,
        "merged_by": None,
        "commits": 3,
        "additions": 120,
        "deletions": 15,
        "changed_files": 2,
        "comments": 4,
        "review_comments": 6,
    }
    payload.update(overrides)
    return payload


FILES = [
    {"filename": "app/(shop)/[slug]/page.tsx", "status": "modified", "additions": 100, "deletions": 15, "changes": 115, "patch": "@@ -1 +1 @@ SECRET-PATCH"},
    {"filename": "lib/new-name.ts", "status": "renamed", "additions": 20, "deletions": 0, "changes": 20, "previous_filename": "lib/old-name.ts"},
]


def routes(pr: Any = None, files: Any = None, pr_status: int = 200, files_status: int = 200) -> Recorder:
    return Recorder(
        routes={
            PR_PATH: (pr_status, pr_payload() if pr is None else pr),
            FILES_PATH: (files_status, FILES if files is None else files),
        }
    )


async def fetch(recorder: Recorder, number: int = 42) -> PullRequest:
    async with make_client(recorder) as client:
        return await get_pull_request(client, "vercel", "next.js", number)


async def call_tool(handler: Any, env: dict[str, str] | None = None, **arguments: Any) -> Any:
    arguments = {"owner": "vercel", "repo": "next.js", "pull_number": 42, **arguments}
    async with Client(create_server(make_client(handler, env))) as mcp_client:
        return await mcp_client.call_tool(TOOL, arguments)


# --- get_pull_request: request -----------------------------------------------


async def test_requests_pull_request_then_its_files() -> None:
    recorder = routes()
    await fetch(recorder)

    assert recorder.paths == [PR_PATH, FILES_PATH]
    assert recorder.requests[0].url.query == b""
    assert dict(recorder.requests[1].url.params) == {"per_page": str(PR_FILES_MAX)}
    assert all(request.method == "GET" for request in recorder.requests)


# --- get_pull_request: mapping -----------------------------------------------


async def test_maps_pull_request() -> None:
    pull = await fetch(routes())

    assert pull.model_dump(mode="json") == {
        "owner": "vercel",
        "repo": "next.js",
        "number": 42,
        "title": "Fix hydration mismatch in app router",
        "state": "open",
        "draft": False,
        "merged": False,
        "mergeable": True,
        "author": "ada",
        "body": "Fixes #41.\n\nExplains the change.",
        "body_truncated": False,
        "html_url": "https://github.com/vercel/next.js/pull/42",
        "base_ref": "canary",
        "head_ref": "fix/hydration",
        "head_sha": HEAD_SHA,
        "head_repo": "ada/next.js",
        "labels": ["bug", "area: app"],
        "requested_reviewers": ["grace"],
        "created_at": "2026-11-18T09:00:00Z",
        "updated_at": "2026-11-20T10:00:00Z",
        "closed_at": None,
        "merged_at": None,
        "merged_by": None,
        "commits": 3,
        "additions": 120,
        "deletions": 15,
        "changed_files": 2,
        "comments": 4,
        "review_comments": 6,
        "files": [
            {"filename": "app/(shop)/[slug]/page.tsx", "status": "modified", "additions": 100, "deletions": 15, "changes": 115, "previous_filename": None},
            {"filename": "lib/new-name.ts", "status": "renamed", "additions": 20, "deletions": 0, "changes": 20, "previous_filename": "lib/old-name.ts"},
        ],
        "files_truncated": False,
        "notice": None,
    }


async def test_merged_pull_request() -> None:
    pull = await fetch(
        routes(pr_payload(state="closed", merged=True, mergeable=None, merged_at="2026-11-21T08:00:00Z", closed_at="2026-11-21T08:00:00Z", merged_by={"login": "grace"}))
    )

    assert (pull.state, pull.merged, pull.merged_by, pull.mergeable) == ("closed", True, "grace", None)
    assert pull.merged_at is not None


async def test_missing_optional_values_become_null() -> None:
    payload = pr_payload(body=None, user=None, labels=[], requested_reviewers=[])
    payload["head"] = {"ref": "gone", "sha": HEAD_SHA, "repo": None}
    for key in ("commits", "additions", "deletions", "comments", "review_comments", "mergeable", "draft"):
        del payload[key]
    pull = await fetch(routes(payload))

    assert (pull.body, pull.author, pull.head_repo, pull.commits, pull.draft) == (None, None, None, None, None)
    assert (pull.labels, pull.requested_reviewers) == ([], [])


async def test_long_body_is_shortened_and_flagged() -> None:
    pull = await fetch(routes(pr_payload(body="x" * (PR_BODY_MAX_CHARS + 1))))

    assert len(pull.body) == PR_BODY_MAX_CHARS
    assert pull.body_truncated is True
    assert "description" in pull.notice


async def test_file_list_at_limit_is_flagged_when_pr_changes_more_files() -> None:
    files = [{"filename": f"f{i}.ts", "status": "added"} for i in range(PR_FILES_MAX)]
    pull = await fetch(routes(pr_payload(changed_files=250), files))

    assert len(pull.files) == PR_FILES_MAX
    assert pull.files_truncated is True
    assert "250" in pull.notice
    assert pull.files[0].model_dump() == {
        "filename": "f0.ts", "status": "added", "additions": 0, "deletions": 0, "changes": 0, "previous_filename": None,
    }


async def test_patches_are_not_included() -> None:
    pull = await fetch(routes())

    assert "SECRET-PATCH" not in pull.model_dump_json()


# --- get_pull_request: failures and validation -------------------------------


@pytest.mark.parametrize(
    "pr", ["text", [], {"title": "no number"}, pr_payload(number="x"), pr_payload(head=None), pr_payload(base="b"), pr_payload(labels="bug"), pr_payload(title=None)]
)
async def test_unexpected_pull_request_payload_raises_response_error(pr: Any) -> None:
    with pytest.raises(GitHubResponseError):
        await fetch(routes(pr))


@pytest.mark.parametrize("files", ["text", {"message": "x"}, ["x"], [{"status": "added"}]])
async def test_unexpected_files_payload_raises_response_error(files: Any) -> None:
    with pytest.raises(GitHubResponseError):
        await fetch(routes(files=files))


async def test_missing_pull_request_raises_not_found_without_requesting_files() -> None:
    recorder = routes({"message": "Not Found"}, pr_status=404)
    with pytest.raises(GitHubNotFoundError):
        await fetch(recorder)

    assert recorder.paths == [PR_PATH]


async def test_files_request_failure_propagates() -> None:
    with pytest.raises(GitHubServerError):
        await fetch(routes(files={"message": "boom"}, files_status=500))


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"repo": "a/b"}, "Invalid repo"),
        ({"number": 0}, "Invalid pull_number"),
        ({"number": -5}, "Invalid pull_number"),
        ({"number": True}, "Invalid pull_number"),
    ],
)
async def test_invalid_input_is_rejected_before_any_request(arguments: dict[str, Any], match: str) -> None:
    recorder = routes()
    arguments = {"owner": "vercel", "repo": "next.js", "number": 42, **arguments}
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match=match):
            await get_pull_request(client, **arguments)

    assert recorder.requests == []


# --- MCP tool ----------------------------------------------------------------


async def test_tool_schema() -> None:
    async with Client(create_server(make_client(routes()))) as mcp_client:
        tools = {tool.name: tool for tool in (await mcp_client.list_tools()).tools}

    tool = tools[TOOL]
    assert tool.input_schema["required"] == ["owner", "repo", "pull_number"]
    assert set(tool.input_schema["properties"]) == {"owner", "repo", "pull_number"}
    assert tool.input_schema["properties"]["pull_number"]["type"] == "integer"
    assert tool.annotations.read_only_hint is True
    assert "head_sha" in tool.description


async def test_tool_returns_structured_pull_request() -> None:
    result = await call_tool(routes())

    assert not result.is_error
    data = result.structured_content
    assert (data["number"], data["state"], data["head_sha"]) == (42, "open", HEAD_SHA)
    assert [f["filename"] for f in data["files"]] == ["app/(shop)/[slug]/page.tsx", "lib/new-name.ts"]
    assert data["created_at"] == "2026-11-18T09:00:00Z"


async def test_tool_reports_missing_pull_request() -> None:
    result = await call_tool(routes({"message": "Not Found"}, pr_status=404))

    text = error_text(result)
    assert "#42" in text
    assert "vercel/next.js" in text
    assert "not found" in text.lower()


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({"pull_number": 0}, "Invalid pull_number"), ({"owner": "bad owner"}, "Invalid owner"), ({"repo": ".."}, "Invalid repo")],
)
async def test_tool_reports_invalid_input_without_calling_github(arguments: dict[str, Any], expected: str) -> None:
    recorder = routes()
    result = await call_tool(recorder, **arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_reports_server_error() -> None:
    result = await call_tool(Recorder(502, {"message": "bad gateway"}))

    assert "502" in error_text(result)


async def test_tool_hides_unexpected_internal_errors() -> None:
    text = error_text(await call_tool(explode))

    assert "internal detail" not in text
    assert "unexpected" in text.lower()


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_tool_errors_never_contain_the_token(status: int) -> None:
    result = await call_tool(Recorder(status, {"message": f"bad {TOKEN}"}), {"GITHUB_TOKEN": TOKEN})

    assert TOKEN not in error_text(result)


# --- whole server ------------------------------------------------------------


async def test_server_exposes_exactly_six_tools_all_read_only() -> None:
    async with Client(create_server(make_client(routes()))) as mcp_client:
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools] == ALL_TOOLS
    assert all(tool.annotations.read_only_hint for tool in tools)
    assert all(tool.output_schema for tool in tools)


async def test_review_workflow_across_tools_on_one_shared_client() -> None:
    import base64

    source = "export default function Page() {\n  return null\n}\n"
    file_path = "/repos/vercel/next.js/contents/app/(shop)/[slug]/page.tsx"
    recorder = Recorder(
        routes={
            PR_PATH: (200, pr_payload()),
            FILES_PATH: (200, FILES),
            file_path: (200, {"type": "file", "encoding": "base64", "size": len(source), "name": "page.tsx", "content": base64.b64encode(source.encode()).decode()}),
            "/repos/vercel/next.js/commits": (200, []),
            "/search/code": (200, {"total_count": 0, "incomplete_results": False, "items": []}),
        }
    )
    repo = {"owner": "vercel", "repo": "next.js"}
    async with Client(create_server(make_client(recorder))) as mcp_client:
        pull = (await mcp_client.call_tool(TOOL, {**repo, "pull_number": 42})).structured_content
        changed = pull["files"][0]["filename"]
        contents = await mcp_client.call_tool("get_file_contents", {**repo, "path": changed, "ref": pull["head_sha"]})
        commits = await mcp_client.call_tool("list_commits", {**repo, "ref": pull["head_sha"], "path": changed})
        found = await mcp_client.call_tool("search_code", {**repo, "query": "Page"})

    assert contents.structured_content["content"] == source
    assert contents.structured_content["ref"] == HEAD_SHA
    assert commits.structured_content["count"] == 0
    assert found.structured_content["count"] == 0
    assert dict(recorder.requests[2].url.params) == {"ref": HEAD_SHA}


async def test_stdio_server_initializes_and_lists_exactly_six_tools() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(PROJECT_ROOT / "server.py")], cwd=str(PROJECT_ROOT)
    )
    async with Client(params) as mcp_client:
        assert mcp_client.server_info.name == "DevPilot"
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools] == ALL_TOOLS

"""Tests for directory listing: the GitHub API operation and the MCP tool.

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
    GitHubAPIError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubResponseError,
    GitHubServerError,
)
from github_api.repositories import (
    CONTENTS_API_MAX_ENTRIES,
    DirectoryListing,
    PathNotDirectoryError,
    list_directory,
)
from server import create_server

pytestmark = pytest.mark.anyio

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "ghp_SuperSecretToken1234567890"
TOOL = "list_repository_files"

Handler = Callable[[httpx.Request], httpx.Response]


def entry(name: str, kind: str = "file", size: int = 0, parent: str = "") -> dict[str, Any]:
    """Build a Contents API entry shaped like GitHub's."""
    path = f"{parent}/{name}" if parent else name
    view = "tree" if kind == "dir" else "blob"
    return {
        "name": name,
        "path": path,
        "sha": f"sha-{name}",
        "size": size,
        "url": f"https://api.github.com/repos/octocat/Hello-World/contents/{path}?ref=main",
        "html_url": f"https://github.com/octocat/Hello-World/{view}/main/{path}",
        "git_url": f"https://api.github.com/repos/octocat/Hello-World/git/blobs/sha-{name}",
        "download_url": (
            f"https://raw.githubusercontent.com/octocat/Hello-World/main/{path}"
            if kind == "file"
            else None
        ),
        "type": kind,
        "_links": {},
    }


ROOT_PAYLOAD: list[dict[str, Any]] = [
    entry("composer.json", size=3120),
    entry("lib", "dir"),
    entry("README.md", size=5400),
    entry("app", "dir"),
    entry(".gitignore", size=120),
    entry("Dev", "dir"),
]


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
        self._body = ROOT_PAYLOAD if body is None else body
        self._headers = headers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, json=self._body, headers=self._headers)


def make_client(handler: Handler, env: dict[str, str] | None = None) -> GitHubClient:
    return GitHubClient(load_settings(env or {}), transport=httpx.MockTransport(handler))


def error_text(result: Any) -> str:
    assert result.is_error
    return "".join(block.text for block in result.content)


# --- github_api.repositories.list_directory: requests -----------------------


async def test_root_listing_requests_contents_endpoint_without_path() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    request = recorder.requests[0]
    assert request.method == "GET"
    assert request.url.path == "/repos/octocat/Hello-World/contents"
    assert request.url.query == b""
    assert isinstance(listing, DirectoryListing)
    assert (listing.owner, listing.repo, listing.path, listing.ref) == (
        "octocat",
        "Hello-World",
        "",
        None,
    )


async def test_nested_listing_requests_contents_path() -> None:
    body = [entry("Magento", "dir", parent="app/code")]
    recorder = Recorder(body=body)
    async with make_client(recorder) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "app/code")

    assert recorder.requests[0].url.path == "/repos/octocat/Hello-World/contents/app/code"
    assert listing.path == "app/code"
    assert listing.items[0].path == "app/code/Magento"


async def test_trailing_slash_is_normalised() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "app/")

    assert recorder.requests[0].url.path == "/repos/octocat/Hello-World/contents/app"
    assert listing.path == "app"


@pytest.mark.parametrize("ref", ["2.4-develop", "v1.0.0", "feature/login", "a" * 40])
async def test_ref_is_sent_as_query_parameter(ref: str) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "app", ref)

    assert dict(recorder.requests[0].url.params) == {"ref": ref}
    assert listing.ref == ref


async def test_blank_ref_means_default_branch() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "", "")

    assert recorder.requests[0].url.query == b""
    assert listing.ref is None


@pytest.mark.parametrize(
    ("path", "raw_path"),
    [
        ("docs/My File.md", b"/repos/o/r/contents/docs/My%20File.md"),
        ("a_b/c-d/.github", b"/repos/o/r/contents/a_b/c-d/.github"),
        ("src/v1.2.3/file.name.txt", b"/repos/o/r/contents/src/v1.2.3/file.name.txt"),
        ("weird/what?.txt", b"/repos/o/r/contents/weird/what%3F.txt"),
        ("weird/c#", b"/repos/o/r/contents/weird/c%23"),
        ("weird/100%.txt", b"/repos/o/r/contents/weird/100%25.txt"),
        ("..hidden/a..b", b"/repos/o/r/contents/..hidden/a..b"),
    ],
)
async def test_legitimate_paths_are_accepted_and_encoded(path: str, raw_path: bytes) -> None:
    recorder = Recorder(body=[])
    async with make_client(recorder) as client:
        listing = await list_directory(client, "o", "r", path)

    assert recorder.requests[0].url.raw_path == raw_path
    assert listing.path == path


# --- list_directory: mapping -------------------------------------------------


async def test_directories_and_files_are_distinguished() -> None:
    async with make_client(Recorder()) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    kinds = {item.name: item.type for item in listing.items}
    assert kinds["app"] == "dir"
    assert kinds["README.md"] == "file"


async def test_directories_come_first_then_alphabetical() -> None:
    async with make_client(Recorder()) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    assert [item.name for item in listing.items] == [
        "app",
        "Dev",
        "lib",
        ".gitignore",
        "composer.json",
        "README.md",
    ]
    assert listing.count == 6
    assert listing.truncated is False
    assert listing.notice is None


async def test_file_metadata_is_mapped() -> None:
    async with make_client(Recorder()) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    readme = next(item for item in listing.items if item.name == "README.md")
    assert readme.model_dump() == {
        "name": "README.md",
        "path": "README.md",
        "type": "file",
        "size": 5400,
        "sha": "sha-README.md",
        "html_url": "https://github.com/octocat/Hello-World/blob/main/README.md",
        "download_url": "https://raw.githubusercontent.com/octocat/Hello-World/main/README.md",
    }


async def test_directory_metadata_is_mapped() -> None:
    async with make_client(Recorder()) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    app = next(item for item in listing.items if item.name == "app")
    assert app.model_dump() == {
        "name": "app",
        "path": "app",
        "type": "dir",
        "size": 0,
        "sha": "sha-app",
        "html_url": "https://github.com/octocat/Hello-World/tree/main/app",
        "download_url": None,
    }


async def test_missing_optional_fields_default_safely() -> None:
    body = [{"name": "x.txt", "path": "x.txt", "type": "file"}]
    async with make_client(Recorder(body=body)) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    assert listing.items[0].model_dump() == {
        "name": "x.txt",
        "path": "x.txt",
        "type": "file",
        "size": 0,
        "sha": None,
        "html_url": None,
        "download_url": None,
    }


async def test_symlinks_and_submodules_are_kept_and_unknown_types_dropped() -> None:
    body = [
        entry("link", "symlink"),
        entry("vendor-lib", "submodule"),
        entry("mystery", "hologram"),
        entry("src", "dir"),
    ]
    async with make_client(Recorder(body=body)) as client:
        listing = await list_directory(client, "octocat", "Hello-World")

    assert [(item.name, item.type) for item in listing.items] == [
        ("src", "dir"),
        ("link", "symlink"),
        ("vendor-lib", "submodule"),
    ]
    assert listing.count == 3


async def test_empty_directory_returns_empty_listing() -> None:
    async with make_client(Recorder(body=[])) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "empty")

    assert listing.items == []
    assert listing.count == 0
    assert listing.truncated is False


async def test_listing_at_api_limit_is_flagged_as_possibly_incomplete() -> None:
    body = [entry(f"f{i:04}.txt", size=1) for i in range(CONTENTS_API_MAX_ENTRIES)]
    async with make_client(Recorder(body=body)) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "big")

    assert listing.count == 1000
    assert listing.truncated is True
    assert listing.notice is not None
    assert "1,000" in listing.notice
    assert "incomplete" in listing.notice


async def test_listing_just_below_api_limit_is_complete() -> None:
    body = [entry(f"f{i:04}.txt") for i in range(CONTENTS_API_MAX_ENTRIES - 1)]
    async with make_client(Recorder(body=body)) as client:
        listing = await list_directory(client, "octocat", "Hello-World", "big")

    assert listing.truncated is False


# --- list_directory: failures ------------------------------------------------


async def test_missing_path_raises_not_found() -> None:
    async with make_client(Recorder(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubNotFoundError):
            await list_directory(client, "octocat", "Hello-World", "nope")


@pytest.mark.parametrize("kind", ["file", "symlink", "submodule"])
async def test_non_directory_path_raises_path_not_directory(kind: str) -> None:
    body = {**entry("README.md", kind, size=5400), "content": "c2VjcmV0", "encoding": "base64"}
    async with make_client(Recorder(body=body)) as client:
        with pytest.raises(PathNotDirectoryError) as excinfo:
            await list_directory(client, "octocat", "Hello-World", "README.md")

    assert isinstance(excinfo.value, GitHubAPIError)
    assert excinfo.value.entry_type == kind
    assert "README.md" in str(excinfo.value)
    assert "c2VjcmV0" not in str(excinfo.value)


@pytest.mark.parametrize(
    "body",
    [
        "just a string",
        {"message": "no type here"},
        [{"path": "no-name", "type": "file"}],
        ["not-an-object"],
        [{"name": "x", "path": "x", "type": "file", "size": "huge"}],
    ],
)
async def test_unexpected_payload_raises_response_error(body: Any) -> None:
    async with make_client(Recorder(body=body)) as client:
        with pytest.raises(GitHubResponseError):
            await list_directory(client, "octocat", "Hello-World")


async def test_server_errors_propagate_from_client() -> None:
    async with make_client(Recorder(503, {"message": "down"})) as client:
        with pytest.raises(GitHubServerError):
            await list_directory(client, "octocat", "Hello-World")


# --- list_directory: validation ---------------------------------------------


async def _assert_rejected(match: str, **kwargs: Any) -> None:
    arguments = {"owner": "octocat", "repo": "Hello-World", **kwargs}
    recorder = Recorder()
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match=match):
            await list_directory(client, **arguments)
    assert recorder.requests == []


async def test_invalid_owner_is_rejected() -> None:
    await _assert_rejected("Invalid owner", owner="bad owner")


async def test_invalid_repo_is_rejected() -> None:
    await _assert_rejected("Invalid repo", repo="a/b")


@pytest.mark.parametrize("path", ["/etc/passwd", "/", "//app", "\\app", "C:\\Windows", "C:/x"])
async def test_absolute_paths_are_rejected(path: str) -> None:
    await _assert_rejected("Invalid path", path=path)


@pytest.mark.parametrize(
    "path", ["..", "../secrets", "app/../../etc", "app/..", "./app", "app/./code", "..\\x"]
)
async def test_path_traversal_is_rejected(path: str) -> None:
    await _assert_rejected("Invalid path", path=path)


@pytest.mark.parametrize(
    "path",
    [
        "%2e%2e/secrets",
        "app/%2E%2E/x",
        "..%2fsecrets",
        "app%2F..%2Fx",
        "%252e%252e/secrets",
        "%2Fetc/passwd",
        "..%5cx",
        "app/%00",
    ],
)
async def test_encoded_traversal_is_rejected(path: str) -> None:
    await _assert_rejected("Invalid path", path=path)


@pytest.mark.parametrize("path", ["app\x00/x", "app\n/x", "a\tb", "app\x7f"])
async def test_null_bytes_and_control_characters_in_path_are_rejected(path: str) -> None:
    await _assert_rejected("Invalid path", path=path)


@pytest.mark.parametrize(
    "path", ["https://evil.example.com/x", "http://evil.example.com", "//evil.example.com/x"]
)
async def test_urls_are_rejected_as_paths(path: str) -> None:
    await _assert_rejected("Invalid path", path=path)


async def test_empty_path_segments_and_overlong_paths_are_rejected() -> None:
    await _assert_rejected("Invalid path", path="app//code")
    await _assert_rejected("Invalid path", path="a/" * 3000)


@pytest.mark.parametrize(
    "ref", ["a" * 256, "main\x00", "main\nX-Evil: 1", "has space", "a..b", "-flag", "main\x7f"]
)
async def test_invalid_refs_are_rejected(ref: str) -> None:
    await _assert_rejected("Invalid ref", ref=ref)


# --- MCP tool: list_repository_files (in-memory MCP transport) ---------------


async def test_server_exposes_both_repository_and_listing_tools() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools][:2] == ["get_repository_info", TOOL]


async def test_tool_schema_and_description() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = {tool.name: tool for tool in (await mcp_client.list_tools()).tools}

    tool = tools[TOOL]
    properties = tool.input_schema["properties"]
    assert tool.input_schema["required"] == ["owner", "repo"]
    assert set(properties) == {"owner", "repo", "path", "ref"}
    assert properties["path"]["default"] == ""
    assert properties["ref"]["default"] is None
    assert tool.annotations.read_only_hint is True
    assert set(tool.output_schema["properties"]) == {
        "owner",
        "repo",
        "path",
        "ref",
        "items",
        "count",
        "truncated",
        "notice",
    }
    for phrase in ("root", "director", "branch, tag or commit"):
        assert phrase in tool.description


async def test_tool_returns_structured_listing_with_defaults() -> None:
    recorder = Recorder(body=[entry("README.md", size=5400), entry("app", "dir")])
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert not result.is_error
    assert recorder.requests[0].url.path == "/repos/octocat/Hello-World/contents"
    assert result.structured_content == {
        "owner": "octocat",
        "repo": "Hello-World",
        "path": "",
        "ref": None,
        "items": [
            {
                "name": "app",
                "path": "app",
                "type": "dir",
                "size": 0,
                "sha": "sha-app",
                "html_url": "https://github.com/octocat/Hello-World/tree/main/app",
                "download_url": None,
            },
            {
                "name": "README.md",
                "path": "README.md",
                "type": "file",
                "size": 5400,
                "sha": "sha-README.md",
                "html_url": "https://github.com/octocat/Hello-World/blob/main/README.md",
                "download_url": (
                    "https://raw.githubusercontent.com/octocat/Hello-World/main/README.md"
                ),
            },
        ],
        "count": 2,
        "truncated": False,
        "notice": None,
    }


async def test_tool_passes_path_and_ref_through() -> None:
    recorder = Recorder(body=[])
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(
            TOOL, {"owner": "magento", "repo": "magento2", "path": "app/code", "ref": "2.4.7"}
        )

    request = recorder.requests[0]
    assert request.url.path == "/repos/magento/magento2/contents/app/code"
    assert dict(request.url.params) == {"ref": "2.4.7"}
    assert result.structured_content["path"] == "app/code"
    assert result.structured_content["ref"] == "2.4.7"


async def test_tool_accepts_explicit_null_ref() -> None:
    recorder = Recorder(body=[])
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(
            TOOL, {"owner": "magento", "repo": "magento2", "path": "", "ref": None}
        )

    assert not result.is_error
    assert recorder.requests[0].url.query == b""


async def test_tool_reports_missing_path_clearly() -> None:
    client = make_client(Recorder(404, {"message": "Not Found"}))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            TOOL, {"owner": "octocat", "repo": "Hello-World", "path": "nope", "ref": "dev"}
        )

    text = error_text(result)
    assert "'nope'" in text
    assert "octocat/Hello-World" in text
    assert "'dev'" in text
    assert "not found" in text.lower()


async def test_tool_reports_file_path_as_not_a_directory() -> None:
    client = make_client(Recorder(body=entry("README.md", size=5400)))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            TOOL, {"owner": "octocat", "repo": "Hello-World", "path": "README.md"}
        )

    text = error_text(result)
    assert "README.md" in text
    assert "file" in text
    assert "not a directory" in text


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"owner": "bad owner", "repo": "x"}, "Invalid owner"),
        ({"owner": "octocat", "repo": "a/b"}, "Invalid repo"),
        ({"owner": "octocat", "repo": "x", "path": "../etc"}, "Invalid path"),
        ({"owner": "octocat", "repo": "x", "path": "/abs"}, "Invalid path"),
        ({"owner": "octocat", "repo": "x", "path": "%2e%2e/x"}, "Invalid path"),
        ({"owner": "octocat", "repo": "x", "ref": "bad ref"}, "Invalid ref"),
    ],
)
async def test_tool_reports_invalid_input_without_calling_github(
    arguments: dict[str, str], expected: str
) -> None:
    recorder = Recorder()
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_reports_rate_limit() -> None:
    client = make_client(Recorder(429, {"message": "slow down"}, {"Retry-After": "30"}))
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert "rate limit" in error_text(result).lower()


async def test_tool_surfaces_truncation_notice() -> None:
    body = [entry(f"f{i:04}.txt") for i in range(CONTENTS_API_MAX_ENTRIES)]
    async with Client(create_server(make_client(Recorder(body=body)))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert result.structured_content["truncated"] is True
    assert "incomplete" in result.structured_content["notice"]


async def test_tool_hides_unexpected_internal_errors() -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("internal detail: /Users/secret/path")

    async with Client(create_server(make_client(explode))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert "internal detail" not in error_text(result)
    assert "unexpected" in error_text(result).lower()


@pytest.mark.parametrize("status", [401, 403, 404, 500])
async def test_tool_errors_never_contain_the_token(status: int) -> None:
    client = make_client(
        Recorder(status, {"message": f"problem with {TOKEN}"}), {"GITHUB_TOKEN": TOKEN}
    )
    async with Client(create_server(client)) as mcp_client:
        result = await mcp_client.call_tool(
            TOOL, {"owner": "octocat", "repo": "Hello-World", "path": "app"}
        )

    assert TOKEN not in error_text(result)


async def test_tool_output_never_contains_the_token() -> None:
    recorder = Recorder()
    async with Client(create_server(make_client(recorder, {"GITHUB_TOKEN": TOKEN}))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert recorder.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in result.model_dump_json()


async def test_both_tools_work_on_one_server() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/contents"):
            return httpx.Response(200, json=ROOT_PAYLOAD)
        return httpx.Response(
            200,
            json={
                "name": "Hello-World",
                "full_name": "octocat/Hello-World",
                "owner": {"login": "octocat"},
                "html_url": "https://github.com/octocat/Hello-World",
            },
        )

    arguments = {"owner": "octocat", "repo": "Hello-World"}
    async with Client(create_server(make_client(handler))) as mcp_client:
        info = await mcp_client.call_tool("get_repository_info", arguments)
        files = await mcp_client.call_tool(TOOL, arguments)

    assert info.structured_content["full_name"] == "octocat/Hello-World"
    assert files.structured_content["count"] == 6


# --- real STDIO transport ---------------------------------------------------


async def test_stdio_server_lists_the_listing_tool() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(PROJECT_ROOT / "server.py")], cwd=str(PROJECT_ROOT)
    )
    async with Client(params) as mcp_client:
        assert mcp_client.server_info.name == "DevPilot"
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools][:2] == ["get_repository_info", TOOL]

"""Tests for reading file contents: the GitHub API operation and the MCP tool.

All HTTP is mocked; nothing here contacts GitHub.
"""

from __future__ import annotations

import base64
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
    MAX_FILE_SIZE_BYTES,
    FileContents,
    FileNotTextError,
    FileTooLargeError,
    PathNotFileError,
    get_file_contents,
    validate_line_range,
)
from server import create_server
from tools.files import DEFAULT_MAX_CHARS, MAX_MAX_CHARS, MIN_MAX_CHARS

pytestmark = pytest.mark.anyio

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TOKEN = "ghp_SuperSecretToken1234567890"
TOOL = "get_file_contents"
ALL_TOOLS = ["get_repository_info", "list_repository_files", "get_file_contents"]
SECRET_MARKER = "RAW-RESPONSE-MARKER-9f3a"

PHP_SOURCE = """<?php
declare(strict_types=1);

namespace Magento\\Catalog\\Model;

class Product extends \\Magento\\Catalog\\Model\\AbstractModel
{
    public function getName(): string
    {
        return (string) $this->_getData('name'); // naïve café ✓
    }
}
"""
JSON_SOURCE = '{\n    "name": "magento/magento2ce",\n    "require": {"php": "~8.2.0||~8.3.0"}\n}\n'
XML_SOURCE = (
    '<?xml version="1.0"?>\n'
    '<config xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
    '    <preference for="A\\Api" type="A\\Model" />\n'
    "</config>\n"
)
PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06"

Handler = Callable[[httpx.Request], httpx.Response]


def github_base64(data: bytes) -> str:
    """Base64 with a newline every 60 characters, as GitHub returns it."""
    encoded = base64.b64encode(data).decode("ascii")
    return "".join(encoded[i : i + 60] + "\n" for i in range(0, len(encoded), 60))


def file_payload(
    text: str | bytes = "hello\n", path: str = "README.md", **overrides: Any
) -> dict[str, Any]:
    """Build a Contents API file object shaped like GitHub's.

    ``text`` is the file body; ``overrides`` replace raw response fields.
    """
    data = text.encode("utf-8") if isinstance(text, str) else text
    name = path.rsplit("/", 1)[-1]
    payload: dict[str, Any] = {
        "type": "file",
        "encoding": "base64",
        "size": len(data),
        "name": name,
        "path": path,
        "content": github_base64(data),
        "sha": "3d21ec53a331a6f037a91c368710b99387d012c1",
        "url": f"https://api.github.com/repos/octocat/Hello-World/contents/{path}",
        "git_url": "https://api.github.com/repos/octocat/Hello-World/git/blobs/3d21ec",
        "html_url": f"https://github.com/octocat/Hello-World/blob/main/{path}",
        "download_url": f"https://raw.githubusercontent.com/octocat/Hello-World/main/{path}",
        "_links": {},
    }
    payload.update(overrides)
    return payload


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
        self._body = file_payload() if body is None else body
        self._headers = headers

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, json=self._body, headers=self._headers)


def make_client(handler: Handler, env: dict[str, str] | None = None) -> GitHubClient:
    return GitHubClient(load_settings(env or {}), transport=httpx.MockTransport(handler))


def error_text(result: Any) -> str:
    assert result.is_error
    return "".join(block.text for block in result.content)


async def read(body: Any, path: str = "README.md", **kwargs: Any) -> FileContents:
    async with make_client(Recorder(body=body)) as client:
        return await get_file_contents(client, "octocat", "Hello-World", path, **kwargs)


async def call_tool(handler: Handler, env: dict[str, str] | None = None, **arguments: Any) -> Any:
    arguments = {"owner": "octocat", "repo": "Hello-World", "path": "README.md", **arguments}
    async with Client(create_server(make_client(handler, env))) as mcp_client:
        return await mcp_client.call_tool(TOOL, arguments)


# --- get_file_contents: successful reads -------------------------------------


async def test_reads_base64_utf8_file_into_model() -> None:
    recorder = Recorder(body=file_payload("hello wörld ✓\n"))
    async with make_client(recorder) as client:
        result = await get_file_contents(client, "octocat", "Hello-World", "README.md")

    assert isinstance(result, FileContents)
    assert result.model_dump() == {
        "owner": "octocat",
        "repo": "Hello-World",
        "path": "README.md",
        "name": "README.md",
        "sha": "3d21ec53a331a6f037a91c368710b99387d012c1",
        "size": len("hello wörld ✓\n".encode()),
        "ref": None,
        "content": "hello wörld ✓\n",
        "encoding": "utf-8",
        "truncated": False,
        "notice": None,
        "start_line": 1,
        "end_line": 1,
        "total_lines": 1,
    }


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("app/code/Magento/Catalog/Model/Product.php", PHP_SOURCE),
        ("composer.json", JSON_SOURCE),
        ("app/code/Magento/Catalog/etc/di.xml", XML_SOURCE),
    ],
    ids=["php", "json", "xml"],
)
async def test_source_files_round_trip_exactly(path: str, source: str) -> None:
    result = await read(file_payload(source, path), path)

    assert result.content == source
    assert result.name == path.rsplit("/", 1)[-1]
    assert result.path == path
    assert "\\n" not in base64.b64encode(result.content.encode()).decode()


async def test_nested_path_requests_contents_endpoint_once_on_api_host() -> None:
    path = "app/code/Magento/Catalog/Model/Product.php"
    recorder = Recorder(body=file_payload(PHP_SOURCE, path))
    async with make_client(recorder) as client:
        await get_file_contents(client, "magento", "magento2", path)

    assert len(recorder.requests) == 1
    request = recorder.requests[0]
    assert request.method == "GET"
    assert request.url.host == "api.github.com"
    assert request.url.path == f"/repos/magento/magento2/contents/{path}"
    assert request.url.query == b""


async def test_path_segments_are_percent_encoded() -> None:
    recorder = Recorder(body=file_payload(path="docs/My File #1?.md"))
    async with make_client(recorder) as client:
        result = await get_file_contents(client, "o", "r", "docs/My File #1?.md")

    assert recorder.requests[0].url.raw_path == b"/repos/o/r/contents/docs/My%20File%20%231%3F.md"
    assert result.path == "docs/My File #1?.md"


TSX_SOURCE = """import type { Metadata } from 'next'

export const metadata: Metadata = { title: 'Blog' }

export default async function Page({ params }: { params: Promise<{ slug: string }> }) {
  const { slug } = await params
  return <h1 className="text-2xl">{slug} \u2013 caf\u00e9</h1>
}
"""


@pytest.mark.parametrize(
    "path",
    [
        "app/(marketing)/blog/[slug]/page.tsx",
        "app/docs/[[...slug]]/page.tsx",
        "app/@modal/(.)photo/[id]/page.tsx",
        "src/app/api/users/[id]/route.ts",
        "pages/_app.tsx",
        "next.config.mjs",
    ],
)
async def test_nextjs_route_paths_are_read(path: str) -> None:
    recorder = Recorder(body=file_payload(TSX_SOURCE, path))
    async with make_client(recorder) as client:
        result = await get_file_contents(client, "vercel", "next.js", path)

    assert recorder.requests[0].url.path == f"/repos/vercel/next.js/contents/{path}"
    assert b"[" not in recorder.requests[0].url.raw_path
    assert result.path == path
    assert result.content == TSX_SOURCE


@pytest.mark.parametrize(
    "ref",
    ["2.4-develop", "2.4.7", "feature/login", "0a1b2c3d4e5f60718293a4b5c6d7e8f901234567"],
    ids=["branch", "tag", "branch-with-slash", "commit-sha"],
)
async def test_ref_is_sent_as_the_only_query_parameter(ref: str) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        result = await get_file_contents(client, "octocat", "Hello-World", "README.md", ref)

    assert dict(recorder.requests[0].url.params) == {"ref": ref}
    assert result.ref == ref


@pytest.mark.parametrize("ref", [None, ""])
async def test_no_query_parameter_without_ref(ref: str | None) -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        result = await get_file_contents(client, "octocat", "Hello-World", "README.md", ref)

    assert recorder.requests[0].url.query == b""
    assert result.ref is None


async def test_empty_file_returns_empty_content() -> None:
    result = await read(file_payload(""))

    assert result.content == ""
    assert result.size == 0
    assert result.truncated is False


async def test_utf8_byte_order_mark_is_removed() -> None:
    result = await read(file_payload(b"\xef\xbb\xbf<?php echo 1;"))

    assert result.content == "<?php echo 1;"


async def test_file_at_the_size_limit_is_read() -> None:
    result = await read(file_payload("a" * MAX_FILE_SIZE_BYTES))

    assert len(result.content) == MAX_FILE_SIZE_BYTES == 1024 * 1024


async def test_missing_optional_metadata_defaults_safely() -> None:
    payload = file_payload(path="src/app.py")
    del payload["sha"], payload["name"]
    result = await read(payload, "src/app.py")

    assert result.sha is None
    assert result.name == "app.py"


# --- FileContents.truncated_to ----------------------------------------------


def _contents(text: str) -> FileContents:
    return FileContents.from_text(
        owner="o", repo="r", path="f.txt", name="f.txt", sha=None, size=len(text.encode()),
        ref=None, text=text,
    )


def test_truncated_to_keeps_content_that_fits() -> None:
    original = _contents("x" * 1000)

    assert original.truncated_to(1000) == original
    assert original.truncated_to(5000) == original


def test_truncated_to_cuts_and_explains() -> None:
    result = _contents("ab" * 1000).truncated_to(1500)

    assert result.content == ("ab" * 1000)[:1500]
    assert result.truncated is True
    assert result.notice is not None
    assert "1,500" in result.notice
    assert "2,000" in result.notice
    assert result.size == 2000


# --- get_file_contents: invalid or unsupported files -------------------------


async def test_directory_raises_path_not_file() -> None:
    body = [{"name": "Model", "path": "app/Model", "type": "dir"}]
    with pytest.raises(PathNotFileError) as excinfo:
        await read(body, "app")

    assert isinstance(excinfo.value, GitHubAPIError)
    assert excinfo.value.entry_type == "dir"
    assert "directory" in str(excinfo.value)


@pytest.mark.parametrize("kind", ["symlink", "submodule"])
async def test_symlink_and_submodule_raise_path_not_file(kind: str) -> None:
    body = file_payload(path="link", type=kind, target="../../etc/passwd")
    with pytest.raises(PathNotFileError) as excinfo:
        await read(body, "link")

    assert excinfo.value.entry_type == kind
    assert kind in str(excinfo.value)
    assert "passwd" not in str(excinfo.value)


async def test_missing_file_raises_not_found() -> None:
    async with make_client(Recorder(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubNotFoundError):
            await get_file_contents(client, "octocat", "Hello-World", "nope.txt")


@pytest.mark.parametrize(
    "data",
    [PNG_BYTES, b"\xff\xfe\x00h\x00i", b"caf\xe9 latin-1", b"valid ascii\x00with null"],
    ids=["png", "utf16", "latin1", "null-byte"],
)
async def test_binary_or_non_utf8_content_raises_file_not_text(data: bytes) -> None:
    with pytest.raises(FileNotTextError) as excinfo:
        await read(file_payload(data, "logo.png"), "logo.png")

    assert isinstance(excinfo.value, GitHubAPIError)
    assert "logo.png" in str(excinfo.value)
    assert "PNG" not in str(excinfo.value)


@pytest.mark.parametrize(
    "overrides",
    [
        {"content": f"!!!{SECRET_MARKER}!!!"},
        {"content": "aGVsbG8"},
        {"content": None},
        {"content": 12345},
        {"encoding": "utf-16"},
        {"encoding": None},
        {"size": "big"},
        {"size": None},
        {"type": "hologram"},
        {"type": None},
    ],
    ids=[
        "invalid-base64", "bad-padding", "null-content", "non-string-content",
        "unexpected-encoding", "null-encoding", "non-int-size", "null-size",
        "unknown-type", "null-type",
    ],
)
async def test_malformed_file_payload_raises_response_error(overrides: dict[str, Any]) -> None:
    with pytest.raises(GitHubResponseError) as excinfo:
        await read(file_payload(**overrides))

    assert SECRET_MARKER not in str(excinfo.value)


async def test_missing_content_field_raises_response_error() -> None:
    payload = file_payload()
    del payload["content"]

    with pytest.raises(GitHubResponseError, match="content"):
        await read(payload)


@pytest.mark.parametrize("body", ["a string", 42, {"message": SECRET_MARKER}, [SECRET_MARKER]])
async def test_unexpected_response_shape_raises_response_error(body: Any) -> None:
    with pytest.raises(GitHubAPIError) as excinfo:
        await read(body)

    assert SECRET_MARKER not in str(excinfo.value)


async def test_file_larger_than_limit_raises_file_too_large() -> None:
    body = file_payload(size=MAX_FILE_SIZE_BYTES + 1, content="", encoding="none")
    with pytest.raises(FileTooLargeError) as excinfo:
        await read(body, "big.sql")

    assert isinstance(excinfo.value, GitHubAPIError)
    assert excinfo.value.size == MAX_FILE_SIZE_BYTES + 1
    assert "1,048,577" in str(excinfo.value)
    assert "1 MiB" in str(excinfo.value)


async def test_understated_size_does_not_bypass_the_limit() -> None:
    body = file_payload("a" * (MAX_FILE_SIZE_BYTES + 10), size=10)

    with pytest.raises(FileTooLargeError):
        await read(body)


@pytest.mark.parametrize(
    "overrides",
    [{"content": "", "encoding": "none"}, {"content": ""}, {"content": "\n"}],
    ids=["encoding-none", "empty-content", "blank-content"],
)
async def test_unavailable_content_for_non_empty_file_raises(overrides: dict[str, Any]) -> None:
    with pytest.raises(GitHubResponseError, match="did not include the content"):
        await read(file_payload(size=5000, **overrides))


async def test_server_errors_propagate_from_client() -> None:
    async with make_client(Recorder(502, {"message": "bad gateway"})) as client:
        with pytest.raises(GitHubServerError):
            await get_file_contents(client, "octocat", "Hello-World", "README.md")


# --- get_file_contents: validation -------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"repo": "a/b"}, "Invalid repo"),
        ({"path": ""}, "Invalid path"),
        ({"path": "/etc/passwd"}, "Invalid path"),
        ({"path": "../secrets.txt"}, "Invalid path"),
        ({"path": "app/../../x"}, "Invalid path"),
        ({"path": "%2e%2e/secrets.txt"}, "Invalid path"),
        ({"path": "app%2F..%2Fx"}, "Invalid path"),
        ({"path": "%252e%252e/x"}, "Invalid path"),
        ({"path": "a\x00b"}, "Invalid path"),
        ({"path": "https://evil.example.com/x"}, "Invalid path"),
        ({"ref": "bad ref"}, "Invalid ref"),
        ({"ref": "a..b"}, "Invalid ref"),
        ({"ref": "x" * 256}, "Invalid ref"),
        ({"ref": "main\nX-Evil: 1"}, "Invalid ref"),
    ],
)
async def test_invalid_input_is_rejected_before_any_request(
    arguments: dict[str, str], match: str
) -> None:
    arguments = {"owner": "octocat", "repo": "Hello-World", "path": "README.md", **arguments}
    recorder = Recorder()
    async with make_client(recorder) as client:
        with pytest.raises(ValueError, match=match):
            await get_file_contents(client, **arguments)

    assert recorder.requests == []


# --- MCP tool: registration --------------------------------------------------


async def test_server_exposes_the_three_file_and_repository_tools() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools][:3] == ALL_TOOLS


async def test_tool_schema_and_description() -> None:
    async with Client(create_server(make_client(Recorder()))) as mcp_client:
        tools = {tool.name: tool for tool in (await mcp_client.list_tools()).tools}

    tool = tools[TOOL]
    properties = tool.input_schema["properties"]
    assert tool.input_schema["required"] == ["owner", "repo", "path"]
    assert set(properties) == {
        "owner", "repo", "path", "ref", "max_chars", "start_line", "end_line",
    }
    assert properties["start_line"]["default"] is None
    assert properties["end_line"]["default"] is None
    assert properties["start_line"]["minimum"] == 1
    assert properties["end_line"]["minimum"] == 1
    assert properties["ref"]["default"] is None
    assert properties["max_chars"]["default"] == DEFAULT_MAX_CHARS == 20_000
    assert properties["max_chars"]["minimum"] == MIN_MAX_CHARS == 1_000
    assert properties["max_chars"]["maximum"] == MAX_MAX_CHARS == 100_000
    assert tool.annotations.read_only_hint is True
    assert set(tool.output_schema["properties"]) == {
        "owner", "repo", "path", "name", "sha", "size", "ref",
        "content", "encoding", "truncated", "notice",
        "start_line", "end_line", "total_lines",
    }
    assert "start_line" in tool.description
    assert "text file" in tool.description


# --- MCP tool: output and limits ---------------------------------------------


async def test_tool_returns_structured_file_contents() -> None:
    path = "app/code/Magento/Catalog/Model/Product.php"
    recorder = Recorder(body=file_payload(PHP_SOURCE, path))
    result = await call_tool(recorder, owner="magento", repo="magento2", path=path, ref="2.4.7")

    assert not result.is_error
    assert dict(recorder.requests[0].url.params) == {"ref": "2.4.7"}
    assert result.structured_content == {
        "owner": "magento",
        "repo": "magento2",
        "path": path,
        "name": "Product.php",
        "sha": "3d21ec53a331a6f037a91c368710b99387d012c1",
        "size": len(PHP_SOURCE.encode()),
        "ref": "2.4.7",
        "content": PHP_SOURCE,
        "encoding": "utf-8",
        "truncated": False,
        "notice": None,
        "start_line": 1,
        "end_line": PHP_SOURCE.count("\n"),
        "total_lines": PHP_SOURCE.count("\n"),
    }


async def test_tool_accepts_explicit_null_ref() -> None:
    recorder = Recorder()
    result = await call_tool(recorder, ref=None)

    assert not result.is_error
    assert recorder.requests[0].url.query == b""


@pytest.mark.parametrize("length", [DEFAULT_MAX_CHARS - 1, DEFAULT_MAX_CHARS])
async def test_content_within_default_max_chars_is_returned_whole(length: int) -> None:
    result = await call_tool(Recorder(body=file_payload("a" * length)))

    assert len(result.structured_content["content"]) == length
    assert result.structured_content["truncated"] is False
    assert result.structured_content["notice"] is None


async def test_content_over_default_max_chars_is_truncated_with_notice() -> None:
    text = "".join(chr(ord("a") + i % 26) for i in range(DEFAULT_MAX_CHARS + 5000))
    result = await call_tool(Recorder(body=file_payload(text)))

    data = result.structured_content
    assert data["content"] == text[:DEFAULT_MAX_CHARS]
    assert data["truncated"] is True
    assert "20,000" in data["notice"]
    assert "25,000" in data["notice"]
    assert "max_chars" in data["notice"]
    assert data["size"] == 25_000


@pytest.mark.parametrize(
    ("max_chars", "length", "truncated"),
    [
        (MIN_MAX_CHARS, MIN_MAX_CHARS - 1, False),
        (MIN_MAX_CHARS, MIN_MAX_CHARS, False),
        (MIN_MAX_CHARS, MIN_MAX_CHARS + 1, True),
        (MAX_MAX_CHARS, MAX_MAX_CHARS, False),
        (MAX_MAX_CHARS, MAX_MAX_CHARS + 1, True),
        (5_000, 4_999, False),
        (5_000, 12_345, True),
    ],
)
async def test_explicit_max_chars_boundaries(max_chars: int, length: int, truncated: bool) -> None:
    result = await call_tool(Recorder(body=file_payload("é" * length)), max_chars=max_chars)

    data = result.structured_content
    assert len(data["content"]) == min(length, max_chars)
    assert data["truncated"] is truncated
    assert (data["notice"] is not None) is truncated
    if truncated:
        assert f"{max_chars:,}" in data["notice"]
        assert f"{length:,}" in data["notice"]


@pytest.mark.parametrize("max_chars", [0, -1, 999, 100_001, 10**9])
async def test_out_of_range_max_chars_is_rejected_before_any_request(max_chars: int) -> None:
    recorder = Recorder()
    result = await call_tool(recorder, max_chars=max_chars)

    text = error_text(result)
    assert "Invalid max_chars" in text
    assert "1,000" in text and "100,000" in text
    assert "pydantic" not in text
    assert recorder.requests == []


@pytest.mark.parametrize("max_chars", ["lots", 1500.5, None])
async def test_non_integer_max_chars_is_rejected_before_any_request(max_chars: Any) -> None:
    recorder = Recorder()
    result = await call_tool(recorder, max_chars=max_chars)

    assert result.is_error
    assert recorder.requests == []


# --- MCP tool: error translation ---------------------------------------------


async def test_tool_reports_missing_file_clearly() -> None:
    recorder = Recorder(404, {"message": "Not Found"})
    result = await call_tool(recorder, path="src/nope.php", ref="dev")

    text = error_text(result)
    assert "'src/nope.php'" in text
    assert "octocat/Hello-World" in text
    assert "'dev'" in text
    assert "not found" in text.lower()


async def test_tool_reports_directory_and_points_to_listing_tool() -> None:
    result = await call_tool(Recorder(body=[]), path="app")

    text = error_text(result)
    assert "directory" in text
    assert "list_repository_files" in text


@pytest.mark.parametrize("kind", ["symlink", "submodule"])
async def test_tool_rejects_symlinks_and_submodules(kind: str) -> None:
    result = await call_tool(Recorder(body=file_payload(type=kind)), path="thing")

    assert kind in error_text(result)
    assert "not a regular file" in error_text(result)


async def test_tool_reports_binary_file_without_returning_bytes() -> None:
    result = await call_tool(Recorder(body=file_payload(PNG_BYTES, "logo.png")), path="logo.png")

    text = error_text(result)
    assert "binary" in text
    assert "PNG" not in text
    assert result.structured_content is None


async def test_tool_distinguishes_file_size_limit_from_output_truncation() -> None:
    body = file_payload(path="dump.sql", size=5_000_000, content="", encoding="none")
    result = await call_tool(Recorder(body=body), path="dump.sql", max_chars=MAX_MAX_CHARS)

    text = error_text(result)
    assert "5,000,000" in text
    assert "1 MiB" in text
    assert "max_chars" in text
    assert "truncat" not in text.lower() or "not" in text.lower()


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"owner": "bad owner"}, "Invalid owner"),
        ({"repo": "a/b"}, "Invalid repo"),
        ({"path": ""}, "Invalid path"),
        ({"path": "../etc/passwd"}, "Invalid path"),
        ({"path": "%2e%2e/x"}, "Invalid path"),
        ({"ref": "bad ref"}, "Invalid ref"),
    ],
)
async def test_tool_reports_invalid_input_without_calling_github(
    arguments: dict[str, str], expected: str
) -> None:
    recorder = Recorder()
    result = await call_tool(recorder, **arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_rejects_missing_path_argument() -> None:
    recorder = Recorder()
    async with Client(create_server(make_client(recorder))) as mcp_client:
        result = await mcp_client.call_tool(TOOL, {"owner": "octocat", "repo": "Hello-World"})

    assert result.is_error
    assert recorder.requests == []


async def test_tool_reports_rate_limit() -> None:
    result = await call_tool(Recorder(429, {"message": "slow down"}, {"Retry-After": "30"}))

    assert "rate limit" in error_text(result).lower()


async def test_tool_hides_unexpected_internal_errors() -> None:
    def explode(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("internal detail: /Users/secret/path")

    text = error_text(await call_tool(explode))

    assert "internal detail" not in text
    assert "Traceback" not in text
    assert "unexpected" in text.lower()


@pytest.mark.parametrize(
    "body",
    [
        file_payload(content=f"%%{SECRET_MARKER}%%"),
        file_payload(encoding=SECRET_MARKER),
        file_payload(type=SECRET_MARKER),
        {"message": SECRET_MARKER, "documentation_url": SECRET_MARKER},
        file_payload(f"{SECRET_MARKER}\x00".encode()),
    ],
    ids=["bad-base64", "bad-encoding", "bad-type", "error-object", "binary"],
)
async def test_tool_errors_do_not_leak_raw_response_data(body: Any) -> None:
    text = error_text(await call_tool(Recorder(body=body)))

    assert SECRET_MARKER not in text
    assert base64.b64encode(SECRET_MARKER.encode()).decode()[:16] not in text


# --- security ----------------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403, 404, 422, 500])
async def test_tool_errors_never_contain_the_token(status: int) -> None:
    recorder = Recorder(status, {"message": f"problem with {TOKEN}"})
    result = await call_tool(recorder, {"GITHUB_TOKEN": TOKEN})

    assert TOKEN not in error_text(result)


@pytest.mark.parametrize(
    "body", [file_payload(PNG_BYTES), file_payload(content="%%%"), [], file_payload(size=10**7)]
)
async def test_api_exceptions_never_contain_the_token(body: Any) -> None:
    async with make_client(Recorder(body=body), {"GITHUB_TOKEN": TOKEN}) as client:
        with pytest.raises(GitHubAPIError) as excinfo:
            await get_file_contents(client, "octocat", "Hello-World", "README.md")

    assert TOKEN not in f"{excinfo.value} {excinfo.value!r} {vars(excinfo.value)!r}"


async def test_successful_output_never_contains_the_token() -> None:
    recorder = Recorder()
    result = await call_tool(recorder, {"GITHUB_TOKEN": TOKEN})

    assert recorder.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert TOKEN not in result.model_dump_json()


async def test_download_url_is_never_requested() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json=file_payload(PHP_SOURCE, "a.php"))

    result = await call_tool(handler, {"GITHUB_TOKEN": TOKEN}, path="a.php")

    assert not result.is_error
    assert hosts == ["api.github.com"]


async def test_unavailable_content_does_not_fall_back_to_download_url() -> None:
    hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(200, json=file_payload(size=5000, content="", encoding="none"))

    result = await call_tool(handler)

    assert "did not include the content" in error_text(result)
    assert hosts == ["api.github.com"]


# --- line ranges: FileContents ----------------------------------------------

TEN_LINES = "".join(f"line {n}\n" for n in range(1, 11))


@pytest.mark.parametrize(
    ("text", "total", "end"),
    [
        ("", 0, None),
        ("one", 1, 1),
        ("one\n", 1, 1),
        ("one\ntwo", 2, 2),
        ("one\n\nthree\n", 3, 3),
        ("\n", 1, 1),
        ("a\r\nb\r\n", 2, 2),
        (TEN_LINES, 10, 10),
    ],
)
def test_whole_file_line_metadata(text: str, total: int, end: int | None) -> None:
    contents = _contents(text)

    assert contents.total_lines == total
    assert contents.start_line == (1 if total else None)
    assert contents.end_line == end
    assert contents.content == text


def test_select_lines_returns_inclusive_one_based_range() -> None:
    selected = _contents(TEN_LINES).select_lines(3, 5)

    assert selected.content == "line 3\nline 4\nline 5\n"
    assert (selected.start_line, selected.end_line, selected.total_lines) == (3, 5, 10)
    assert selected.truncated is False
    assert selected.notice is None
    assert selected.size == len(TEN_LINES)


@pytest.mark.parametrize(
    ("start", "end", "expected_first", "expected_range"),
    [
        (None, None, "line 1\n", (1, 10)),
        (4, None, "line 4\n", (4, 10)),
        (None, 2, "line 1\n", (1, 2)),
        (10, 10, "line 10\n", (10, 10)),
        (1, 1, "line 1\n", (1, 1)),
        (8, 500, "line 8\n", (8, 10)),
    ],
)
def test_select_lines_open_ended_and_clamped_ranges(
    start: int | None, end: int | None, expected_first: str, expected_range: tuple[int, int]
) -> None:
    selected = _contents(TEN_LINES).select_lines(start, end)

    assert selected.content.startswith(expected_first)
    assert (selected.start_line, selected.end_line) == expected_range
    assert selected.content.count("\n") == expected_range[1] - expected_range[0] + 1


def test_select_lines_preserves_missing_final_newline_and_crlf() -> None:
    assert _contents("a\nb\nc").select_lines(2, 3).content == "b\nc"
    assert _contents("a\r\nb\r\nc\r\n").select_lines(2, 2).content == "b\r\n"


def test_select_lines_only_splits_on_newlines() -> None:
    contents = _contents("a\x0cb\u2028c\nsecond\n")

    assert contents.total_lines == 2
    assert contents.select_lines(2, 2).content == "second\n"


@pytest.mark.parametrize(("start", "end"), [(11, None), (11, 20), (500, 500)])
def test_select_lines_start_beyond_end_of_file_is_an_error(start: int, end: int | None) -> None:
    with pytest.raises(ValueError, match="Invalid start_line .* only 10 lines"):
        _contents(TEN_LINES).select_lines(start, end)


def test_select_lines_on_empty_file() -> None:
    empty = _contents("")

    assert empty.select_lines(None, None) == empty
    assert empty.select_lines(1, 5).content == ""
    with pytest.raises(ValueError, match="Invalid start_line"):
        empty.select_lines(2, None)


@pytest.mark.parametrize(
    ("start", "end", "match"),
    [
        (0, None, "Invalid start_line"),
        (-3, None, "Invalid start_line"),
        (None, 0, "Invalid end_line"),
        (5, 4, "Invalid end_line"),
    ],
)
def test_validate_line_range_rejects_bad_ranges(start: int | None, end: int | None, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        validate_line_range(start, end)


def test_truncation_reports_lines_returned_and_where_to_continue() -> None:
    selected = _contents(TEN_LINES).select_lines(3, 10)  # "line N\n" is 7 chars
    cut = selected.truncated_to(21)

    assert cut.content == "line 3\nline 4\nline 5\n"
    assert (cut.start_line, cut.end_line, cut.total_lines) == (3, 5, 10)
    assert cut.truncated is True
    assert "start_line=6" in cut.notice


def test_truncation_inside_a_line_continues_from_that_line() -> None:
    cut = _contents(TEN_LINES).truncated_to(10)

    assert cut.content == "line 1\nlin"
    assert (cut.start_line, cut.end_line) == (1, 2)
    assert "start_line=2" in cut.notice


def test_truncation_inside_the_first_line_does_not_suggest_a_useless_start_line() -> None:
    cut = _contents("x" * 5000 + "\nshort\n").truncated_to(1000)

    assert (cut.start_line, cut.end_line) == (1, 1)
    assert "start_line=" not in cut.notice
    assert "line 1" in cut.notice.lower()
    assert "max_chars" in cut.notice


# --- line ranges: MCP tool ---------------------------------------------------


async def test_tool_returns_requested_line_range() -> None:
    recorder = Recorder(body=file_payload(TEN_LINES, "app/page.tsx"))
    result = await call_tool(recorder, path="app/page.tsx", start_line=4, end_line=6)

    data = result.structured_content
    assert data["content"] == "line 4\nline 5\nline 6\n"
    assert (data["start_line"], data["end_line"], data["total_lines"]) == (4, 6, 10)
    assert data["truncated"] is False
    assert data["notice"] is None
    assert data["size"] == len(TEN_LINES)
    assert len(recorder.requests) == 1


async def test_tool_reads_the_end_of_a_file_larger_than_the_output_maximum() -> None:
    lines = [f"const value{n} = {n};\n" for n in range(1, 8001)]
    text = "".join(lines)
    assert len(text) > MAX_MAX_CHARS
    result = await call_tool(Recorder(body=file_payload(text)), start_line=7990)

    data = result.structured_content
    assert data["content"] == "".join(lines[7989:])
    assert (data["start_line"], data["end_line"], data["total_lines"]) == (7990, 8000, 8000)
    assert data["truncated"] is False


async def test_tool_can_page_through_a_file_using_the_notice() -> None:
    lines = [f"row {n:05}\n" for n in range(1, 501)]  # 10 chars per line
    recorder = Recorder(body=file_payload("".join(lines)))
    collected, start = "", 1
    for _ in range(10):
        data = (await call_tool(recorder, start_line=start, max_chars=1000)).structured_content
        collected += data["content"]
        assert data["start_line"] == start
        if not data["truncated"]:
            break
        assert f"start_line={data['end_line'] + 1}" in data["notice"]
        start = data["end_line"] + 1

    assert collected == "".join(lines)
    assert data["end_line"] == 500


async def test_tool_applies_max_chars_within_the_selected_range() -> None:
    result = await call_tool(
        Recorder(body=file_payload("y" * 30 + "\n" + "z" * 5000 + "\n")), start_line=2, max_chars=1000
    )

    data = result.structured_content
    assert data["content"] == "z" * 1000
    assert (data["start_line"], data["end_line"], data["total_lines"]) == (2, 2, 2)
    assert data["truncated"] is True
    assert "1,000 of 5,001" in data["notice"]


async def test_tool_clamps_end_line_past_end_of_file() -> None:
    result = await call_tool(Recorder(body=file_payload(TEN_LINES)), start_line=9, end_line=999)

    data = result.structured_content
    assert data["content"] == "line 9\nline 10\n"
    assert (data["start_line"], data["end_line"]) == (9, 10)


async def test_tool_reports_start_line_beyond_end_of_file() -> None:
    result = await call_tool(Recorder(body=file_payload(TEN_LINES)), start_line=50)

    text = error_text(result)
    assert "Invalid start_line 50" in text
    assert "only 10 lines" in text


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"start_line": 0}, "Invalid start_line"),
        ({"start_line": -1}, "Invalid start_line"),
        ({"end_line": 0}, "Invalid end_line"),
        ({"start_line": 20, "end_line": 10}, "Invalid end_line"),
    ],
)
async def test_tool_rejects_bad_line_ranges_before_any_request(
    arguments: dict[str, int], expected: str
) -> None:
    recorder = Recorder()
    result = await call_tool(recorder, **arguments)

    assert expected in error_text(result)
    assert "pydantic" not in error_text(result)
    assert recorder.requests == []


async def test_tool_accepts_explicit_null_line_range() -> None:
    result = await call_tool(Recorder(body=file_payload(TEN_LINES)), start_line=None, end_line=None)

    data = result.structured_content
    assert data["content"] == TEN_LINES
    assert (data["start_line"], data["end_line"], data["total_lines"]) == (1, 10, 10)


async def test_tool_empty_file_has_null_line_numbers() -> None:
    data = (await call_tool(Recorder(body=file_payload("")))).structured_content

    assert (data["start_line"], data["end_line"], data["total_lines"]) == (None, None, 0)


# --- MCP integration ---------------------------------------------------------


async def test_all_three_tools_work_on_one_server_and_shared_client() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        if request.url.path.endswith("/contents/README.md"):
            return httpx.Response(200, json=file_payload("# Hello\n"))
        if request.url.path.endswith("/contents"):
            return httpx.Response(200, json=[{"name": "README.md", "path": "README.md", "type": "file"}])
        return httpx.Response(
            200,
            json={
                "name": "Hello-World",
                "full_name": "octocat/Hello-World",
                "owner": {"login": "octocat"},
                "html_url": "https://github.com/octocat/Hello-World",
            },
        )

    github = make_client(handler)
    shared_http = github._http
    repo = {"owner": "octocat", "repo": "Hello-World"}
    async with Client(create_server(github)) as mcp_client:
        info = await mcp_client.call_tool("get_repository_info", repo)
        listing = await mcp_client.call_tool("list_repository_files", repo)
        contents = await mcp_client.call_tool(TOOL, {**repo, "path": "README.md"})
        assert github._http is shared_http

    assert info.structured_content["full_name"] == "octocat/Hello-World"
    assert listing.structured_content["items"][0]["name"] == "README.md"
    assert contents.structured_content["content"] == "# Hello\n"
    assert seen == [
        "/repos/octocat/Hello-World",
        "/repos/octocat/Hello-World/contents",
        "/repos/octocat/Hello-World/contents/README.md",
    ]


async def test_stdio_server_initializes_and_lists_the_file_tools() -> None:
    params = StdioServerParameters(
        command=sys.executable, args=[str(PROJECT_ROOT / "server.py")], cwd=str(PROJECT_ROOT)
    )
    async with Client(params) as mcp_client:
        assert mcp_client.server_info.name == "DevPilot"
        tools = (await mcp_client.list_tools()).tools

    assert [tool.name for tool in tools][:3] == ALL_TOOLS

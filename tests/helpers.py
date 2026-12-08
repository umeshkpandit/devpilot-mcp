"""Shared helpers for tests that mock the GitHub API. Nothing here contacts GitHub."""

from __future__ import annotations

from typing import Any

import httpx

from config import load_settings
from github_api.client import GitHubClient

TOKEN = "ghp_SuperSecretToken1234567890"
ALL_TOOLS = [
    "get_repository_info",
    "list_repository_files",
    "get_file_contents",
    "search_code",
    "list_commits",
    "get_pull_request",
]


class Recorder:
    """Mock transport handler that records requests.

    ``body`` is the JSON reply for every request, unless ``routes`` maps a URL
    path to its own ``(status, body)`` pair.
    """

    def __init__(
        self,
        status: int = 200,
        body: Any = None,
        headers: dict[str, str] | None = None,
        routes: dict[str, tuple[int, Any]] | None = None,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self._status = status
        self._body = body
        self._headers = headers
        self._routes = routes or {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path in self._routes:
            status, body = self._routes[request.url.path]
            return httpx.Response(status, json=body)
        return httpx.Response(self._status, json=self._body, headers=self._headers)

    @property
    def paths(self) -> list[str]:
        return [request.url.path for request in self.requests]


def make_client(handler: Any, env: dict[str, str] | None = None) -> GitHubClient:
    return GitHubClient(load_settings(env or {}), transport=httpx.MockTransport(handler))


def error_text(result: Any) -> str:
    assert result.is_error
    return "".join(block.text for block in result.content)


def explode(request: httpx.Request) -> httpx.Response:
    raise RuntimeError("internal detail: /Users/secret/path")

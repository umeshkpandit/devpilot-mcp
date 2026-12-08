"""Asynchronous client for the GitHub REST API.

``GitHubClient`` owns one pooled ``httpx.AsyncClient`` and exposes a single
``request`` method. It handles authentication headers, response parsing,
pagination metadata, and translation of every failure into a
``GitHubAPIError`` subclass. Endpoint-specific logic lives elsewhere.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from types import TracebackType
from typing import Any, Literal, Self

import httpx
from pydantic import SecretStr

from config import Settings, get_settings

logger = logging.getLogger(__name__)

HttpMethod = Literal["GET", "POST", "PATCH", "DELETE"]
QueryValue = str | int | float | bool | None

_SUPPORTED_METHODS: frozenset[str] = frozenset({"GET", "POST", "PATCH", "DELETE"})
_DEFAULT_HEADERS: dict[str, str] = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "DevPilot",
}
_MAX_DETAIL_LENGTH = 200


# --- errors ----------------------------------------------------------------


class GitHubAPIError(Exception):
    """Base class for every failure raised by ``GitHubClient``.

    ``status_code`` is the HTTP status, or ``None`` when no response was
    received (network failure, timeout).
    """

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class GitHubAuthenticationError(GitHubAPIError):
    """401: the token is missing, invalid, or expired."""


class GitHubPermissionError(GitHubAPIError):
    """403: the credentials are valid but not allowed to do this."""


class GitHubNotFoundError(GitHubAPIError):
    """404: the resource does not exist or is not visible to these credentials."""


class GitHubRequestError(GitHubAPIError):
    """422 or another 4xx: GitHub rejected the request as invalid."""


class GitHubServerError(GitHubAPIError):
    """5xx: GitHub failed to process a valid request."""


class GitHubRateLimitError(GitHubAPIError):
    """429, or 403 caused by a primary or secondary rate limit.

    ``reset_at`` is when the primary quota resets; ``retry_after`` is the
    number of seconds GitHub asked the caller to wait. Either may be ``None``.
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int,
        reset_at: datetime | None = None,
        retry_after: int | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.reset_at = reset_at
        self.retry_after = retry_after


class GitHubConnectionError(GitHubAPIError):
    """The request never produced a response (DNS, connection, protocol)."""


class GitHubTimeoutError(GitHubConnectionError):
    """The request exceeded the configured timeout."""


class GitHubResponseError(GitHubAPIError):
    """GitHub returned a successful status with a body that is not valid JSON."""


# --- response --------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pagination:
    """URLs from the ``Link`` response header; ``None`` where absent."""

    next_url: str | None = None
    prev_url: str | None = None
    first_url: str | None = None
    last_url: str | None = None

    @property
    def has_next(self) -> bool:
        """Whether another page of results is available."""
        return self.next_url is not None


@dataclass(frozen=True, slots=True)
class GitHubResponse:
    """A successful GitHub API response.

    ``data`` is the decoded JSON body, or ``None`` for an empty body (204).
    """

    status_code: int
    data: Any
    pagination: Pagination


# --- client ----------------------------------------------------------------


class GitHubClient:
    """Reusable async GitHub REST client.

    Create one instance and share it; it keeps a single connection pool.
    Release it with ``async with GitHubClient() as client`` or ``aclose()``.
    """

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """Build the client.

        Args:
            settings: Configuration to use; defaults to ``get_settings()``.
            transport: Alternative httpx transport, e.g. ``httpx.MockTransport``.
        """
        settings = settings or get_settings()
        self._token: SecretStr | None = settings.github_token
        self._timeout = settings.request_timeout

        headers = dict(_DEFAULT_HEADERS)
        if self._token is not None:
            headers["Authorization"] = f"Bearer {self._token.get_secret_value()}"

        self._http = httpx.AsyncClient(
            base_url=str(settings.github_api_url),
            headers=headers,
            timeout=httpx.Timeout(self._timeout),
            follow_redirects=True,
            transport=transport,
        )

    def __repr__(self) -> str:
        return (
            f"GitHubClient(base_url={str(self._http.base_url)!r}, "
            f"authenticated={self._token is not None})"
        )

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.aclose()

    @property
    def is_closed(self) -> bool:
        """Whether the underlying HTTP client has been closed."""
        return self._http.is_closed

    async def aclose(self) -> None:
        """Close the connection pool. Safe to call more than once."""
        await self._http.aclose()

    async def request(
        self,
        method: HttpMethod,
        path: str,
        *,
        params: Mapping[str, QueryValue] | None = None,
        json: Any = None,
        accept: str | None = None,
    ) -> GitHubResponse:
        """Send a request to the GitHub REST API.

        Args:
            method: ``GET``, ``POST``, ``PATCH`` or ``DELETE``.
            path: API path such as ``/repos/octocat/hello-world``, or a full
                URL on the configured API host (e.g. ``pagination.next_url``).
            params: Query parameters; entries whose value is ``None`` are omitted.
            json: JSON-serialisable request body.
            accept: GitHub media type to request instead of the default
                ``application/vnd.github+json``; the response must still be JSON.

        Returns:
            The parsed response with pagination metadata.

        Raises:
            GitHubAPIError: A subclass describing the HTTP, network, timeout
                or parsing failure.
            ValueError: Unsupported method, or a URL on a different host.
        """
        if method not in _SUPPORTED_METHODS:
            raise ValueError(f"Unsupported HTTP method: {method!r}")
        target = self._validated_target(path)
        query = {k: v for k, v in (params or {}).items() if v is not None}

        try:
            response = await self._http.request(
                method,
                path,
                params=query or None,
                json=json,
                headers={"Accept": accept} if accept else None,
            )
        except httpx.TimeoutException:
            # ``from None``: the httpx error holds the request, including its headers.
            raise GitHubTimeoutError(
                f"GitHub request timed out after {self._timeout:g}s: {method} {target}"
            ) from None
        except httpx.RequestError as exc:
            detail = self._redact(f"{type(exc).__name__}: {exc}")[:_MAX_DETAIL_LENGTH]
            raise GitHubConnectionError(
                f"Could not reach GitHub for {method} {target} ({detail})"
            ) from None

        logger.debug("GitHub %s %s -> %d", method, target, response.status_code)

        if response.is_error:
            raise self._error_from_response(method, target, response)
        return GitHubResponse(
            status_code=response.status_code,
            data=self._parse_body(method, target, response),
            pagination=_pagination_from(response),
        )

    # --- internals ---------------------------------------------------------

    def _validated_target(self, path: str) -> str:
        """Return the URL path for messages; refuse URLs on a foreign host.

        The client attaches the token to every request, so a full URL is only
        accepted when it points at the configured API origin.
        """
        url = httpx.URL(path)
        if url.is_absolute_url:
            base = self._http.base_url
            if (url.scheme, url.host, url.port) != (base.scheme, base.host, base.port):
                raise ValueError(
                    f"Refusing to send a GitHub request to {url.host!r}; "
                    f"expected host {base.host!r}"
                )
        return url.path

    def _redact(self, text: str) -> str:
        """Remove the token from text, in case GitHub or a library echoed it."""
        if self._token is None:
            return text
        return text.replace(self._token.get_secret_value(), "[REDACTED]")

    def _parse_body(self, method: str, target: str, response: httpx.Response) -> Any:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise GitHubResponseError(
                f"GitHub returned a non-JSON response for {method} {target} "
                f"(status {response.status_code}, content type "
                f"{response.headers.get('Content-Type', 'unknown')!r})",
                status_code=response.status_code,
            ) from None

    def _error_from_response(
        self, method: str, target: str, response: httpx.Response
    ) -> GitHubAPIError:
        status = response.status_code
        detail = self._redact(_error_detail(response))[:_MAX_DETAIL_LENGTH]
        suffix = f": {detail}" if detail else ""
        where = f"{method} {target}"

        retry_after = _int_header(response, "Retry-After")
        exhausted = response.headers.get("X-RateLimit-Remaining") == "0"
        if status == 429 or (
            status == 403 and (exhausted or retry_after is not None or "rate limit" in detail.lower())
        ):
            reset_epoch = _int_header(response, "X-RateLimit-Reset")
            reset_at = (
                datetime.fromtimestamp(reset_epoch, tz=timezone.utc)
                if reset_epoch is not None
                else None
            )
            hints = []
            if retry_after is not None:
                hints.append(f"retry after {retry_after}s")
            if reset_at is not None:
                hints.append(f"quota resets at {reset_at.isoformat()}")
            hint = f" ({'; '.join(hints)})" if hints else ""
            return GitHubRateLimitError(
                f"GitHub rate limit exceeded for {where}{hint}{suffix}",
                status_code=status,
                reset_at=reset_at,
                retry_after=retry_after,
            )

        if status == 401:
            return GitHubAuthenticationError(
                f"GitHub authentication failed for {where}; check GITHUB_TOKEN{suffix}",
                status_code=status,
            )
        if status == 403:
            return GitHubPermissionError(
                f"GitHub denied access for {where}{suffix}", status_code=status
            )
        if status == 404:
            return GitHubNotFoundError(
                f"GitHub resource not found for {where}{suffix}", status_code=status
            )
        if status >= 500:
            return GitHubServerError(
                f"GitHub server error {status} for {where}{suffix}", status_code=status
            )
        return GitHubRequestError(
            f"GitHub rejected the request ({status}) for {where}{suffix}", status_code=status
        )


def _pagination_from(response: httpx.Response) -> Pagination:
    links = response.links
    return Pagination(
        next_url=links.get("next", {}).get("url"),
        prev_url=links.get("prev", {}).get("url"),
        first_url=links.get("first", {}).get("url"),
        last_url=links.get("last", {}).get("url"),
    )


def _int_header(response: httpx.Response, name: str) -> int | None:
    try:
        return int(response.headers[name])
    except (KeyError, ValueError):
        return None


def _error_detail(response: httpx.Response) -> str:
    """Extract GitHub's own ``message`` (and 422 field errors) from an error body.

    Only these documented fields are used; the raw body is never included.
    """
    try:
        body = response.json()
    except ValueError:
        return ""
    if not isinstance(body, dict):
        return ""

    message = body.get("message")
    detail = message if isinstance(message, str) else ""

    errors = body.get("errors")
    if isinstance(errors, list):
        parts = [
            f"{err.get('field', err.get('resource', '?'))}: "
            f"{err.get('code', err.get('message', '?'))}"
            for err in errors
            if isinstance(err, dict)
        ]
        if parts:
            detail = f"{detail} ({', '.join(parts)})" if detail else ", ".join(parts)

    return detail

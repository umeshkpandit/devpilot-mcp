"""Tests for the GitHub REST API client. No real network requests are made."""

from __future__ import annotations

import logging
import traceback
from collections.abc import Callable
from datetime import datetime, timezone

import httpx
import pytest

from config import load_settings
from github_api.client import (
    GitHubAPIError,
    GitHubAuthenticationError,
    GitHubClient,
    GitHubConnectionError,
    GitHubNotFoundError,
    GitHubPermissionError,
    GitHubRateLimitError,
    GitHubRequestError,
    GitHubResponseError,
    GitHubServerError,
    GitHubTimeoutError,
)

pytestmark = pytest.mark.anyio

TOKEN = "ghp_SuperSecretToken1234567890"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def make_client(handler: Handler, env: dict[str, str] | None = None) -> GitHubClient:
    return GitHubClient(load_settings(env or {}), transport=httpx.MockTransport(handler))


def respond(
    status: int, body: object = None, headers: dict[str, str] | None = None
) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json=body, headers=headers)

    return handler


class Recorder:
    """Handler that records the requests it receives and replies 200 {}."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(200, json={})


# --- successful requests ---------------------------------------------------


async def test_get_returns_parsed_json_and_status() -> None:
    async with make_client(respond(200, {"full_name": "octocat/hello"})) as client:
        response = await client.request("GET", "/repos/octocat/hello")

    assert response.status_code == 200
    assert response.data == {"full_name": "octocat/hello"}


async def test_request_targets_configured_api_url() -> None:
    recorder = Recorder()
    env = {"GITHUB_API_URL": "https://ghe.example.com/api/v3"}
    async with make_client(recorder, env) as client:
        await client.request("GET", "/repos/octocat/hello")

    assert str(recorder.requests[0].url) == "https://ghe.example.com/api/v3/repos/octocat/hello"


async def test_standard_github_headers_are_sent() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await client.request("GET", "/user")

    headers = recorder.requests[0].headers
    assert headers["Accept"] == "application/vnd.github+json"
    assert headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert headers["User-Agent"] == "DevPilot"


async def test_authorization_header_sent_when_token_configured() -> None:
    recorder = Recorder()
    async with make_client(recorder, {"GITHUB_TOKEN": TOKEN}) as client:
        await client.request("GET", "/user")

    assert recorder.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"


async def test_no_authorization_header_without_token() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await client.request("GET", "/user")

    assert "Authorization" not in recorder.requests[0].headers


async def test_query_parameters_are_encoded_and_none_values_dropped() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await client.request(
            "GET", "/search/code", params={"q": "foo bar", "per_page": 5, "page": None}
        )

    assert dict(recorder.requests[0].url.params) == {"q": "foo bar", "per_page": "5"}


async def test_json_body_is_sent_for_post() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await client.request("POST", "/repos/o/r/issues", json={"title": "Bug"})

    request = recorder.requests[0]
    assert request.method == "POST"
    assert request.headers["Content-Type"] == "application/json"
    assert request.content == b'{"title":"Bug"}'


async def test_accept_override_replaces_default_media_type_only() -> None:
    recorder = Recorder()
    async with make_client(recorder, {"GITHUB_TOKEN": TOKEN}) as client:
        await client.request("GET", "/search/code", accept="application/vnd.github.text-match+json")
        await client.request("GET", "/user")

    first, second = (request.headers for request in recorder.requests)
    assert first["Accept"] == "application/vnd.github.text-match+json"
    assert first["X-GitHub-Api-Version"] == "2022-11-28"
    assert first["Authorization"] == f"Bearer {TOKEN}"
    assert second["Accept"] == "application/vnd.github+json"


async def test_empty_response_body_yields_none_data() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    async with make_client(handler) as client:
        response = await client.request("DELETE", "/repos/o/r/issues/1/lock")

    assert response.status_code == 204
    assert response.data is None


async def test_pagination_links_are_exposed() -> None:
    link = (
        '<https://api.github.com/repos/o/r/commits?page=2>; rel="next", '
        '<https://api.github.com/repos/o/r/commits?page=7>; rel="last"'
    )
    async with make_client(respond(200, [], {"Link": link})) as client:
        response = await client.request("GET", "/repos/o/r/commits")

    assert response.pagination.next_url == "https://api.github.com/repos/o/r/commits?page=2"
    assert response.pagination.last_url == "https://api.github.com/repos/o/r/commits?page=7"
    assert response.pagination.prev_url is None
    assert response.pagination.has_next


async def test_pagination_is_empty_without_link_header() -> None:
    async with make_client(respond(200, [])) as client:
        response = await client.request("GET", "/repos/o/r/commits")

    assert response.pagination.next_url is None
    assert not response.pagination.has_next


async def test_next_url_from_pagination_can_be_requested() -> None:
    recorder = Recorder()
    async with make_client(recorder) as client:
        await client.request("GET", "https://api.github.com/repos/o/r/commits?page=2")

    assert str(recorder.requests[0].url) == "https://api.github.com/repos/o/r/commits?page=2"


async def test_url_on_another_host_is_rejected_before_sending() -> None:
    recorder = Recorder()
    async with make_client(recorder, {"GITHUB_TOKEN": TOKEN}) as client:
        with pytest.raises(ValueError, match="evil.example.com"):
            await client.request("GET", "https://evil.example.com/steal")

    assert recorder.requests == []


async def test_unsupported_method_is_rejected() -> None:
    async with make_client(Recorder()) as client:
        with pytest.raises(ValueError, match="PUT"):
            await client.request("PUT", "/user")  # type: ignore[arg-type]


# --- HTTP error mapping ----------------------------------------------------


async def test_401_raises_authentication_error() -> None:
    async with make_client(respond(401, {"message": "Bad credentials"})) as client:
        with pytest.raises(GitHubAuthenticationError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.status_code == 401
    assert "Bad credentials" in str(excinfo.value)


async def test_403_raises_permission_error() -> None:
    body = {"message": "Resource not accessible by personal access token"}
    headers = {"X-RateLimit-Remaining": "4999"}
    async with make_client(respond(403, body, headers)) as client:
        with pytest.raises(GitHubPermissionError) as excinfo:
            await client.request("GET", "/repos/o/private")

    assert excinfo.value.status_code == 403
    assert not isinstance(excinfo.value, GitHubRateLimitError)


async def test_404_raises_not_found_error_naming_the_path() -> None:
    async with make_client(respond(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubNotFoundError) as excinfo:
            await client.request("GET", "/repos/o/missing")

    assert excinfo.value.status_code == 404
    assert "/repos/o/missing" in str(excinfo.value)


async def test_422_raises_request_error_with_validation_details() -> None:
    body = {
        "message": "Validation Failed",
        "errors": [{"resource": "Search", "field": "q", "code": "missing"}],
    }
    async with make_client(respond(422, body)) as client:
        with pytest.raises(GitHubRequestError) as excinfo:
            await client.request("GET", "/search/code")

    assert excinfo.value.status_code == 422
    assert "Validation Failed" in str(excinfo.value)
    assert "q: missing" in str(excinfo.value)


async def test_403_with_exhausted_quota_raises_rate_limit_error() -> None:
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000000"}
    body = {"message": "API rate limit exceeded for 203.0.113.7."}
    async with make_client(respond(403, body, headers)) as client:
        with pytest.raises(GitHubRateLimitError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.status_code == 403
    assert excinfo.value.reset_at == datetime.fromtimestamp(1700000000, tz=timezone.utc)
    assert excinfo.value.retry_after is None


async def test_403_with_retry_after_raises_rate_limit_error() -> None:
    body = {"message": "You have exceeded a secondary rate limit."}
    async with make_client(respond(403, body, {"Retry-After": "60"})) as client:
        with pytest.raises(GitHubRateLimitError) as excinfo:
            await client.request("GET", "/search/code")

    assert excinfo.value.retry_after == 60


async def test_429_raises_rate_limit_error() -> None:
    async with make_client(respond(429, {"message": "Too many"}, {"Retry-After": "30"})) as client:
        with pytest.raises(GitHubRateLimitError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.status_code == 429
    assert excinfo.value.retry_after == 30
    assert "30" in str(excinfo.value)


async def test_rate_limit_error_tolerates_malformed_headers() -> None:
    headers = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "soon"}
    async with make_client(respond(403, {"message": "limit"}, headers)) as client:
        with pytest.raises(GitHubRateLimitError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.reset_at is None


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_5xx_raises_server_error(status: int) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="<html>Unicorn!</html>")

    async with make_client(handler) as client:
        with pytest.raises(GitHubServerError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.status_code == status
    assert "Unicorn" not in str(excinfo.value)


async def test_other_4xx_raises_request_error() -> None:
    async with make_client(respond(409, {"message": "Git Repository is empty."})) as client:
        with pytest.raises(GitHubRequestError) as excinfo:
            await client.request("GET", "/repos/o/empty/commits")

    assert excinfo.value.status_code == 409


async def test_all_errors_share_the_base_class() -> None:
    async with make_client(respond(404, {"message": "Not Found"})) as client:
        with pytest.raises(GitHubAPIError):
            await client.request("GET", "/nope")


# --- transport and parsing failures ---------------------------------------


async def test_connection_failure_raises_connection_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nodename nor servname provided", request=request)

    async with make_client(handler) as client:
        with pytest.raises(GitHubConnectionError) as excinfo:
            await client.request("GET", "/user")

    assert excinfo.value.status_code is None
    assert not isinstance(excinfo.value, GitHubTimeoutError)


async def test_timeout_raises_timeout_error_with_configured_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    async with make_client(handler, {"GITHUB_REQUEST_TIMEOUT": "7.5"}) as client:
        with pytest.raises(GitHubTimeoutError) as excinfo:
            await client.request("GET", "/user")

    assert "7.5" in str(excinfo.value)


async def test_configured_timeout_is_applied_to_requests() -> None:
    recorder = Recorder()
    async with make_client(recorder, {"GITHUB_REQUEST_TIMEOUT": "7.5"}) as client:
        await client.request("GET", "/user")

    assert set(recorder.requests[0].extensions["timeout"].values()) == {7.5}


async def test_invalid_json_in_success_response_raises_response_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>not json</html>")

    async with make_client(handler) as client:
        with pytest.raises(GitHubResponseError) as excinfo:
            await client.request("GET", "/user")

    assert "not json" not in str(excinfo.value)


# --- lifecycle -------------------------------------------------------------


async def test_http_client_is_reused_across_requests() -> None:
    async with make_client(Recorder()) as client:
        first = client._http
        await client.request("GET", "/a")
        await client.request("GET", "/b")
        assert client._http is first


async def test_context_manager_closes_the_client() -> None:
    async with make_client(Recorder()) as client:
        assert not client.is_closed

    assert client.is_closed


async def test_aclose_closes_the_client_and_is_idempotent() -> None:
    client = make_client(Recorder())

    await client.aclose()
    await client.aclose()

    assert client.is_closed


# --- credential safety -----------------------------------------------------


def _raise_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError(f"failed sending {request.headers['Authorization']}", request=request)


def _raise_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        respond(401, {"message": f"Bad credentials: {TOKEN}"}),
        respond(403, {"message": f"token {TOKEN} lacks scope"}),
        respond(404, {"message": "Not Found"}),
        respond(422, {"message": "Validation Failed", "errors": [{"field": TOKEN, "code": "x"}]}),
        respond(429, {"message": "slow down"}, {"Retry-After": "1"}),
        respond(500, {"message": f"oops {TOKEN}"}),
        _raise_connect,
        _raise_timeout,
    ],
    ids=["401", "403", "404", "422", "429", "500", "connect", "timeout"],
)
async def test_token_never_appears_in_errors_or_logs(
    handler: Handler, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    async with make_client(handler, {"GITHUB_TOKEN": TOKEN}) as client:
        with pytest.raises(GitHubAPIError) as excinfo:
            await client.request("GET", "/user", params={"q": "x"})

    error = excinfo.value
    rendered = "".join(traceback.format_exception(error))
    for text in (str(error), repr(error), repr(error.args), rendered, caplog.text):
        assert TOKEN not in text


async def test_token_not_in_client_repr_or_success_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    async with make_client(Recorder(), {"GITHUB_TOKEN": TOKEN}) as client:
        await client.request("GET", "/user")
        described = f"{client!r} {client} {vars(client)!r}"

    assert TOKEN not in described
    assert TOKEN not in caplog.text
    assert "authenticated=True" in described

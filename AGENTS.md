# AGENTS.md

Guidance for AI coding agents working in this repository.

## What this is

DevPilot is a read-only MCP server (stdio transport, MCP Python SDK 2.x) that lets Claude explore and review GitHub repositories. The server name is `DevPilot`. It exposes six tools: `get_repository_info`, `list_repository_files`, `get_file_contents`, `search_code`, `list_commits`, `get_pull_request`.

The main use case is reviewing **Next.js** repositories; Magento 2 is a secondary, optional case. Use Next.js examples (`vercel/next.js`, `app/(shop)/[slug]/page.tsx`, `next.config.mjs`) first in tool descriptions, fixtures and live checks.

## Commands

```bash
source .venv/bin/activate               # Python 3.12 venv; the code needs 3.11+
pip install -r requirements.txt         # or: uv pip install -r requirements.txt
python -m pytest -W error               # full suite, offline, warnings are errors
python -m pytest tests/test_commits.py -k tool -v   # one group of tests
python server.py                        # start the server on stdio
```

## Architecture

Three layers; each depends only on the one below it.

```text
server.py  →  tools/  →  github_api/  →  GitHub REST API
```

- `server.py` — `create_server(client=None)` builds the `MCPServer`, creates one shared `GitHubClient`, registers the tools and closes the client on shutdown.
- `config.py` — `Settings` from `GITHUB_TOKEN`, `GITHUB_API_URL`, `GITHUB_REQUEST_TIMEOUT`; `.env` is loaded from the project folder, not the working directory.
- `github_api/client.py` — `GitHubClient.request()` is the only place that makes HTTP calls. It maps every failure to a `GitHubAPIError` subclass and returns `GitHubResponse` (`status_code`, `data`, `pagination`).
- `github_api/repositories.py`, `search.py`, `commits.py`, `pull_requests.py` — one async function per operation; each validates input, calls the client and returns a frozen Pydantic model. The shared validators (`validate_owner`, `validate_repo`, `validate_path`, `validate_ref`, `validate_pagination`) live in `repositories.py`.
- `tools/*.py` — each module has `register(server, client)`. A tool calls one `github_api` function and returns its model, which the SDK publishes as structured output.

## Conventions

- **MCP SDK 2.x only.** Import `MCPServer` from `mcp.server.mcpserver`. `FastMCP` and other 1.x patterns do not exist in this SDK; check the installed package before copying examples. Field names are snake_case (`is_error`, `structured_content`, `input_schema`, `read_only_hint`).
- **Layering.** Nothing in `github_api/` imports `mcp`. Nothing in `tools/` makes HTTP requests or handles HTTP status codes.
- **Read-only.** Every tool is registered with `READ_ONLY` annotations and only issues GET requests. Do not add tools that write to GitHub without being asked.
- **Validate before requesting.** Invalid input raises `ValueError` with a message starting `Invalid <argument>` before any HTTP call. Validation lives in the API layer, not as schema constraints, because the SDK reports schema violations as raw pydantic dumps. Advertise numeric ranges with `json_schema_extra` and enforce them in code.
- **Errors.** API functions raise `ValueError` or a `GitHubAPIError` subclass. Tools translate them to `ToolError` with `tools._common.translate_errors`, which also hides unexpected exceptions behind a generic message. Unexpected response shapes become `GitHubResponseError`; never put raw response bodies in a message.
- **Honest limits.** When output is cut or GitHub returns a partial result, set the `truncated`-style flag and a `notice` saying what is missing and how to get it. Never return partial data as if it were complete.
- **Models.** Frozen Pydantic models; optional values are `None`, lists default to empty. Keep field names stable, since they are the tools' output schema.
- **Dependencies.** Do not add PyGithub or another HTTP client. Async tests use the anyio pytest plugin that ships with httpx/mcp; pytest-asyncio is not installed.

## Testing

- Write the test first and watch it fail before implementing.
- Tests never contact GitHub: use `httpx.MockTransport` through `tests/helpers.py` (`Recorder`, `make_client`, `error_text`). Older test files carry their own copies of these helpers.
- Test the API function directly, and the tool through the in-memory client: `async with Client(create_server(make_client(handler)))`.
- Every tool needs tests for: request shape, response mapping, invalid input rejected with no request sent, GitHub errors, the token never appearing in errors, and schema/registration.
- `tests/helpers.py::ALL_TOOLS` is the expected tool list, in registration order; update it when adding a tool.
- Live checks against GitHub are fine as extra verification, but must be read-only and are never part of the suite.

## Things to be careful about

- **The token.** It must never appear in an exception, log line, `repr` or tool output. `GitHubClient` redacts it from messages and raises network errors without chaining the httpx exception (which holds the request headers). Keep both behaviours.
- **Request targets.** `GitHubClient.request()` refuses URLs on another host. Never fetch `download_url` or any URL taken from a response body.
- **Paths.** Always build contents URLs with `_contents_url`, which percent-encodes each segment; Next.js paths contain `(`, `)`, `[`, `]` and `@`.
- **Line numbers.** Files are split on `\n` only so line numbers match GitHub's.
- **Rate limits.** Unauthenticated access is 60 requests per hour, and `get_pull_request` uses two requests per call. `search_code` needs a token.
- **Module-level server.** `server.py` builds `mcp = create_server()` at import time, which reads the environment. Tests should call `create_server(client)` with a mock client instead of using `server.mcp`.

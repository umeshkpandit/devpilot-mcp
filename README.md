# DevPilot — AI-Powered GitHub Developer Assistant

![Python](https://img.shields.io/badge/python-3.11%2B-blue)
![MCP](https://img.shields.io/badge/MCP%20SDK-2.x-8b98a9)
![Transport](https://img.shields.io/badge/transport-stdio-8b98a9)

An MCP (Model Context Protocol) server that lets Claude explore and review code in GitHub repositories. It is read-only: it never creates, changes or deletes anything on GitHub.

```
"Review PR 42 in my-org/my-next-app" → Claude calls DevPilot tools → GitHub REST API → structured results
```

![Demo](assets/devpilot-demo.gif)

A sharper version of the demo is in [`assets/devpilot-demo.mp4`](assets/devpilot-demo.mp4).

DevPilot is built mainly for reviewing **Next.js** repositories (App Router paths such as `app/(shop)/[slug]/page.tsx` work everywhere), and works with any other GitHub repository too.

## Tools

| Tool | What it does |
|---|---|
| `get_repository_info` | Repository metadata: description, language, stars, forks, default branch, license, topics |
| `list_repository_files` | Lists one directory (directories first), at any branch, tag or commit |
| `get_file_contents` | Reads a text file, optionally a line range, at any branch, tag or commit |
| `search_code` | Searches a repository's code and returns matching files with excerpts |
| `list_commits` | Recent commits, optionally filtered by branch, path, author or date |
| `get_pull_request` | Pull request details and its list of changed files |

Every tool returns structured output and a readable error when something goes wrong.

## Requirements

- Python 3.11 or newer
- A GitHub personal access token (optional, but recommended — see [Configuration](#configuration))

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env        # then edit .env
```

With [uv](https://docs.astral.sh/uv/) instead:

```bash
uv venv
uv pip install -r requirements.txt
cp .env.example .env
```

## Configuration

Settings are read from environment variables, or from a `.env` file in the project folder.

| Variable | Default | Purpose |
|---|---|---|
| `GITHUB_TOKEN` | *(none)* | GitHub personal access token |
| `GITHUB_API_URL` | `https://api.github.com` | Change only for GitHub Enterprise Server, e.g. `https://ghe.example.com/api/v3` |
| `GITHUB_REQUEST_TIMEOUT` | `30` | HTTP timeout in seconds |

Without a token DevPilot can still read public repositories, with these limits:

- GitHub allows only 60 requests per hour.
- `search_code` does not work; GitHub requires authentication for code search.
- Private repositories are not accessible.

A fine-grained token with read-only **Contents**, **Pull requests** and **Metadata** access to the repositories you want to review is enough. Never commit `.env`; it is ignored by git.

## Connect it to Claude

Use absolute paths, because MCP clients start the server from their own working directory.

**Claude Code**

```bash
claude mcp add devpilot -- /absolute/path/to/devpilot/.venv/bin/python /absolute/path/to/devpilot/server.py
```

**Claude Desktop** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "devpilot": {
      "command": "/absolute/path/to/devpilot/.venv/bin/python",
      "args": ["/absolute/path/to/devpilot/server.py"]
    }
  }
}
```

The token is picked up from the project's `.env`, so it does not need to be in the client configuration.

## Try it without an MCP client

`scripts/try_tool.py` starts the server and calls a tool straight from the terminal:

```bash
python scripts/try_tool.py                                   # list the tools and their arguments
python scripts/try_tool.py get_repository_info owner=vercel repo=next.js
python scripts/try_tool.py list_repository_files owner=vercel repo=next.js path=packages
python scripts/try_tool.py get_file_contents owner=vercel repo=next.js path=package.json start_line=1 end_line=20
python scripts/try_tool.py list_commits owner=vercel repo=next.js per_page=5
python scripts/try_tool.py get_pull_request owner=vercel repo=next.js pull_number=102277
python scripts/try_tool.py search_code owner=vercel repo=next.js query=generateMetadata extension=tsx
```

## Example prompts

- "What is `vercel/next.js` and what is its default branch?"
- "Show me the folder structure of `app/` in `my-org/my-next-app`."
- "Read `next.config.mjs` and `app/layout.tsx` and tell me how fonts are loaded."
- "Where is `generateMetadata` used in this repository?"
- "What changed in `src/components/` over the last two weeks?"
- "Review pull request 42 in `my-org/my-next-app`: list the changed files and read each one."

For a pull request review, Claude calls `get_pull_request`, then reads each changed file with `get_file_contents` using the pull request's `head_sha` as the ref.

## Limits to know about

| Area | Limit |
|---|---|
| File reading | Text files up to 1 MiB; binary files, symlinks and submodules are refused |
| File output | 20,000 characters per call by default (maximum 100,000); longer files are read in steps with `start_line` |
| Directory listing | One directory per call, not recursive; GitHub returns at most 1,000 entries |
| Code search | Default branch only; needs a token; GitHub serves at most 1,000 results |
| Pull requests | Up to 100 changed files are listed; diffs are not included |
| Retries | None; a rate-limit error says when to try again |

## Development

```bash
source .venv/bin/activate
python -m pytest -W error          # full suite; all HTTP is mocked, no network needed
python -m pytest tests/test_file_contents.py -k line -v
python server.py                   # start the server on stdio
```

## Regenerating the demo

The demo is an HTML animation rendered frame by frame. Preview it by opening `demo/demo.html?play` in a browser. To re-render (needs Node, Chrome, `playwright-core` and `ffmpeg`):

```bash
node demo/capture.mjs /path/to/node_modules/playwright-core /tmp/frames 20
ffmpeg -framerate 20 -i /tmp/frames/f%05d.png -c:v libx264 -pix_fmt yuv420p -crf 18 assets/devpilot-demo.mp4
ffmpeg -framerate 20 -i /tmp/frames/f%05d.png \
  -vf "fps=15,scale=960:-1:flags=lanczos,split[a][b];[a]palettegen=max_colors=128[p];[b][p]paletteuse" \
  assets/devpilot-demo.gif
```

The repository data shown in the demo is real DevPilot output for `umeshkpandit/neumorphic-sliding-login`.

## Project structure

```text
devpilot/
├── server.py              # builds the MCP server, shares one GitHub client, runs on stdio
├── config.py              # settings from environment variables / .env
├── github_api/            # GitHub REST integration; no MCP imports here
│   ├── client.py          # GitHubClient: HTTP, auth, errors, pagination
│   ├── repositories.py    # repository info, directory listing, file contents, input validators
│   ├── search.py          # code search
│   ├── commits.py         # commit history
│   └── pull_requests.py   # pull request details and changed files
├── tools/                 # MCP tool definitions; no HTTP here
│   ├── _common.py         # shared argument types and error translation
│   ├── repository.py      # get_repository_info
│   ├── files.py           # list_repository_files, get_file_contents, search_code
│   ├── commits.py         # list_commits
│   └── pull_requests.py   # get_pull_request
├── scripts/try_tool.py    # call a tool from the terminal
├── demo/                  # HTML animation and frame renderer for the demo video
├── assets/                # rendered demo video and GIF
└── tests/                 # pytest suite, one file per area
```

## Security

- The token is read from the environment only, sent only to the configured GitHub API host, and removed from every error message.
- Owner, repository, path and ref arguments are validated before any request; path traversal (including percent-encoded forms) is rejected.
- File contents are fetched through the GitHub API only; download URLs are never followed.

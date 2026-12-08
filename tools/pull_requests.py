"""Pull request tools."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from github_api.client import GitHubClient
from github_api.pull_requests import PullRequest, get_pull_request
from tools._common import READ_ONLY, Owner, Repo, translate_errors

_DESCRIPTION = (
    "Get the details of one GitHub pull request: title, description, author, state "
    "(open/closed, merged, draft), base and head branches, labels, requested reviewers, "
    "dates, size (commits, additions, deletions) and the list of changed files with "
    "per-file line counts.\n\n"
    "To review the proposed code, read a changed file with get_file_contents using the "
    "file's 'filename' as path and this result's 'head_sha' as ref. Diffs are not "
    "included. At most 100 changed files are listed; 'files_truncated' is true when the "
    "pull request changes more."
)


def register(server: MCPServer, client: GitHubClient) -> None:
    """Register pull request tools."""

    @server.tool(
        name="get_pull_request",
        title="Get GitHub pull request details",
        description=_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def get_pull_request_tool(
        owner: Owner,
        repo: Repo,
        pull_number: Annotated[
            int,
            Field(
                description="Pull request number, e.g. 42 for .../pull/42.",
                json_schema_extra={"minimum": 1},
            ),
        ],
    ) -> PullRequest:
        """Return one pull request, translating failures into tool errors."""
        with translate_errors(
            action="fetching the pull request",
            not_found=(
                f"Pull request #{pull_number} was not found in {owner}/{repo}. Check the "
                "owner, repository name and number; the repository may also be private "
                "and not accessible with the configured GitHub token."
            ),
        ):
            return await get_pull_request(client, owner, repo, pull_number)

"""Commit history tools."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from github_api.client import GitHubClient
from github_api.commits import CommitHistory, list_commits
from tools._common import READ_ONLY, Owner, Page, Repo, translate_errors

_DESCRIPTION = (
    "List recent commits in a GitHub repository, newest first: sha, message, author, "
    "date and URL for each commit.\n\n"
    "Use 'ref' to start from a branch, tag or commit SHA (default branch when omitted). "
    "Use 'path' to see only commits that touched a file or directory, e.g. "
    "'app/layout.tsx' or 'src/components', which is useful for understanding how code "
    "under review evolved. 'author', 'since' and 'until' narrow the history further.\n\n"
    "Results are paged: when 'has_more' is true, call again with the next 'page'. "
    "This lists commits only; it does not return diffs."
)


def register(server: MCPServer, client: GitHubClient) -> None:
    """Register commit history tools."""

    @server.tool(
        name="list_commits",
        title="List GitHub repository commits",
        description=_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def list_commits_tool(
        owner: Owner,
        repo: Repo,
        ref: Annotated[
            str | None,
            Field(
                description="Branch, tag or commit SHA to list history from, e.g. 'canary'. "
                "Null uses the default branch."
            ),
        ] = None,
        path: Annotated[
            str | None,
            Field(
                description="Only commits touching this file or directory, relative to the "
                "repository root, e.g. 'app/(shop)/[slug]/page.tsx'."
            ),
        ] = None,
        author: Annotated[
            str | None,
            Field(description="Only commits by this GitHub login or email address."),
        ] = None,
        since: Annotated[
            str | None,
            Field(
                description="Only commits at or after this ISO 8601 date or date-time, "
                "e.g. '2026-11-01' or '2026-11-01T09:30:00Z'."
            ),
        ] = None,
        until: Annotated[
            str | None,
            Field(description="Only commits at or before this ISO 8601 date or date-time."),
        ] = None,
        page: Page = 1,
        per_page: Annotated[
            int,
            Field(
                description="Commits per page.",
                json_schema_extra={"minimum": 1, "maximum": 100},
            ),
        ] = 20,
    ) -> CommitHistory:
        """Return one page of commit history, translating failures into tool errors."""
        at_ref = f" at ref '{ref}'" if ref else ""
        with translate_errors(
            action="listing commits",
            not_found=(
                f"Commits were not found for {owner}/{repo}{at_ref}. Check the owner, "
                "repository name and ref; the repository may also be private and not "
                "accessible with the configured GitHub token."
            ),
        ):
            return await list_commits(
                client,
                owner,
                repo,
                ref=ref,
                path=path,
                author=author,
                since=since,
                until=until,
                page=page,
                per_page=per_page,
            )

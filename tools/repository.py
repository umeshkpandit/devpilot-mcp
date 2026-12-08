"""Repository information tools."""

from __future__ import annotations

import logging
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from github_api.client import GitHubAPIError, GitHubClient, GitHubNotFoundError
from github_api.repositories import Repository, get_repository

logger = logging.getLogger(__name__)

_DESCRIPTION = (
    "Get metadata about a GitHub repository: description, owner, visibility, "
    "primary language, stars, forks, open issue count, default branch, license, "
    "topics, and creation/update dates.\n\n"
    "Use this when asked about a repository identified as 'owner/repo' or by a "
    "github.com URL; split it into the two arguments "
    "(magento/magento2 -> owner='magento', repo='magento2').\n\n"
    "Returns repository-level metadata only, not files, code, commits, or "
    "pull requests."
)


def register(server: MCPServer, client: GitHubClient) -> None:
    """Register repository information tools."""

    @server.tool(
        name="get_repository_info",
        description=_DESCRIPTION,
        title="Get GitHub repository info",
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def get_repository_info(
        owner: Annotated[
            str,
            Field(
                description="GitHub user or organisation that owns the repository, "
                "e.g. 'magento' for magento/magento2."
            ),
        ],
        repo: Annotated[
            str,
            Field(
                description="Repository name without the owner, "
                "e.g. 'magento2' for magento/magento2."
            ),
        ],
    ) -> Repository:
        """Return repository metadata, translating failures into tool errors."""
        try:
            return await get_repository(client, owner, repo)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except GitHubNotFoundError:
            raise ToolError(
                f"Repository '{owner}/{repo}' was not found. Check the owner and "
                "repository name; if it is private, the configured GitHub token "
                "may not have access to it."
            ) from None
        except GitHubAPIError as exc:
            raise ToolError(str(exc)) from None
        except Exception:
            logger.exception("Unexpected failure in get_repository_info")
            raise ToolError(
                "An unexpected internal error occurred while fetching the repository."
            ) from None

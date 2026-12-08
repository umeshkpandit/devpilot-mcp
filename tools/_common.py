"""Pieces shared by the tool modules: argument types and error translation."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Annotated

from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from github_api.client import GitHubAPIError, GitHubNotFoundError

logger = logging.getLogger(__name__)

READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=True)

Owner = Annotated[
    str,
    Field(
        description="GitHub user or organisation that owns the repository, "
        "e.g. 'vercel' for vercel/next.js."
    ),
]
Repo = Annotated[
    str,
    Field(description="Repository name without the owner, e.g. 'next.js' for vercel/next.js."),
]
Page = Annotated[
    int, Field(description="Page of results to return, starting at 1.", json_schema_extra={"minimum": 1})
]


@contextmanager
def translate_errors(*, action: str, not_found: str) -> Iterator[None]:
    """Turn failures inside the block into safe ``ToolError`` messages.

    Args:
        action: What the tool was doing, for the generic message, e.g. "listing commits".
        not_found: Message to show when GitHub answers 404.
    """
    try:
        yield
    except ToolError:
        raise
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    except GitHubNotFoundError:
        raise ToolError(not_found) from None
    except GitHubAPIError as exc:
        raise ToolError(str(exc)) from None
    except Exception:
        logger.exception("Unexpected failure while %s", action)
        raise ToolError(f"An unexpected internal error occurred while {action}.") from None

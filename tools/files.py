"""File and directory exploration, file reading, and code search tools."""

from __future__ import annotations

import logging
from typing import Annotated

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from github_api.client import (
    GitHubAPIError,
    GitHubAuthenticationError,
    GitHubClient,
    GitHubNotFoundError,
    GitHubRequestError,
)
from github_api.repositories import (
    DirectoryListing,
    FileContents,
    PathNotFileError,
    get_file_contents,
    list_directory,
    validate_line_range,
)
from github_api.search import CodeSearchResults, search_code
from tools._common import READ_ONLY, Owner, Page, Repo, translate_errors

logger = logging.getLogger(__name__)

DEFAULT_MAX_CHARS = 20_000
MIN_MAX_CHARS = 1_000
MAX_MAX_CHARS = 100_000

_OWNER_HELP = (
    "GitHub user or organisation that owns the repository, e.g. 'vercel' for vercel/next.js."
)
_REPO_HELP = "Repository name without the owner, e.g. 'next.js' for vercel/next.js."
_REF_HELP = (
    "Branch, tag or commit SHA to read from, e.g. 'canary' or 'v15.0.0'. "
    "Null uses the repository's default branch."
)

_READ_DESCRIPTION = (
    "Read the contents of one text file from a GitHub repository, for example to "
    "review source code or configuration (app/page.tsx, next.config.js, package.json, "
    "composer.json).\n\n"
    "'path' is the file path relative to the repository root; use list_repository_files "
    "to discover paths. Use 'ref' to select a branch, tag or commit SHA; omit it for the "
    "default branch.\n\n"
    "'content' is the decoded UTF-8 text. To read part of a file, pass 'start_line' "
    "and/or 'end_line' (1-based, inclusive); the result reports the 'start_line' and "
    "'end_line' actually returned and the file's 'total_lines'. Output is limited to "
    f"'max_chars' characters (default {DEFAULT_MAX_CHARS:,}, maximum {MAX_MAX_CHARS:,}); "
    "when the selection is longer, 'truncated' is true and 'notice' gives the "
    "start_line to continue from, so long files can be read in consecutive calls. "
    "Only text files up to "
    "1 MiB are supported: directories, binary files, symlinks, submodules and larger "
    "files return an error instead of content."
)

_LIST_DESCRIPTION = (
    "List the files and directories inside one directory of a GitHub repository.\n\n"
    "Leave 'path' empty to list the repository root; pass a directory path such as "
    "'app/code' to explore that directory. Use 'ref' to select a branch, tag or commit "
    "SHA; omit it for the default branch.\n\n"
    "Each item has a name, path, type ('dir', 'file', 'symlink' or 'submodule'), size "
    "in bytes, sha and URLs. Directories are listed first, then files, alphabetically. "
    "This lists a single directory and is not recursive: call it again with an item's "
    "path to go deeper. It does not return file contents. If 'truncated' is true the "
    "listing may be incomplete; see 'notice'."
)


_SEARCH_DESCRIPTION = (
    "Search the code of one GitHub repository for text, e.g. a function, component, "
    "hook, import or config key ('generateMetadata', 'use client', 'getServerSideProps'). "
    "Returns the matching files with short excerpts around each match.\n\n"
    "Narrow results with 'path' (a directory such as 'src/app'), 'language' (e.g. "
    "'TypeScript') or 'extension' (e.g. 'tsx'). Results are paged: when 'has_more' is "
    "true, call again with the next 'page'. Read a matching file with "
    "get_file_contents.\n\n"
    "Limits: GitHub searches the repository's default branch only, skips very large "
    "files, and requires authentication, so this tool needs GITHUB_TOKEN to be "
    "configured. Code search is also rate limited more strictly than other requests."
)


def register(server: MCPServer, client: GitHubClient) -> None:
    """Register file exploration tools."""

    @server.tool(
        name="list_repository_files",
        title="List GitHub repository files",
        description=_LIST_DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def list_repository_files(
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
        path: Annotated[
            str,
            Field(
                description="Directory path relative to the repository root, e.g. "
                "'app/code'. Empty string lists the root. No leading slash."
            ),
        ] = "",
        ref: Annotated[
            str | None,
            Field(
                description="Branch, tag or commit SHA to read from, e.g. '2.4-develop'. "
                "Null uses the repository's default branch."
            ),
        ] = None,
    ) -> DirectoryListing:
        """Return one directory listing, translating failures into tool errors."""
        try:
            return await list_directory(client, owner, repo, path, ref)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except GitHubNotFoundError:
            target = f"Path '{path}'" if path else "The root directory"
            at_ref = f" at ref '{ref}'" if ref else ""
            raise ToolError(
                f"{target} was not found in {owner}/{repo}{at_ref}. Check the owner, "
                "repository name, path and ref; the repository may also be empty, or "
                "private and not accessible with the configured GitHub token."
            ) from None
        except GitHubAPIError as exc:
            raise ToolError(str(exc)) from None
        except Exception:
            logger.exception("Unexpected failure in list_repository_files")
            raise ToolError(
                "An unexpected internal error occurred while listing repository files."
            ) from None

    @server.tool(
        name="get_file_contents",
        title="Read a GitHub repository file",
        description=_READ_DESCRIPTION,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True),
    )
    async def get_file_contents_tool(
        owner: Annotated[str, Field(description=_OWNER_HELP)],
        repo: Annotated[str, Field(description=_REPO_HELP)],
        path: Annotated[
            str,
            Field(
                description="File path relative to the repository root, e.g. "
                "'app/layout.tsx' or 'src/app/api/users/[id]/route.ts'. No leading slash."
            ),
        ],
        ref: Annotated[str | None, Field(description=_REF_HELP)] = None,
        max_chars: Annotated[
            int,
            Field(
                description="Maximum number of characters of file content to return. "
                "Longer files are cut to this length and flagged as truncated.",
                json_schema_extra={"minimum": MIN_MAX_CHARS, "maximum": MAX_MAX_CHARS},
            ),
        ] = DEFAULT_MAX_CHARS,
        start_line: Annotated[
            int | None,
            Field(
                description="First line to return, counting from 1. Null starts at "
                "the beginning of the file.",
                json_schema_extra={"minimum": 1},
            ),
        ] = None,
        end_line: Annotated[
            int | None,
            Field(
                description="Last line to return, inclusive. Null reads to the end of "
                "the file; a value past the last line is treated as the last line.",
                json_schema_extra={"minimum": 1},
            ),
        ] = None,
    ) -> FileContents:
        """Return one file's text, translating failures into tool errors."""
        if not MIN_MAX_CHARS <= max_chars <= MAX_MAX_CHARS:
            raise ToolError(
                f"Invalid max_chars {max_chars:,}: must be between {MIN_MAX_CHARS:,} "
                f"and {MAX_MAX_CHARS:,}."
            )
        try:
            validate_line_range(start_line, end_line)
            contents = await get_file_contents(client, owner, repo, path, ref)
            return contents.select_lines(start_line, end_line).truncated_to(max_chars)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        except GitHubNotFoundError:
            at_ref = f" at ref '{ref}'" if ref else ""
            raise ToolError(
                f"File '{path}' was not found in {owner}/{repo}{at_ref}. Check the owner, "
                "repository name, path and ref; the repository may also be private and "
                "not accessible with the configured GitHub token."
            ) from None
        except PathNotFileError as exc:
            hint = (
                " Use list_repository_files to see what it contains."
                if exc.entry_type == "dir"
                else " Reading it is not supported."
            )
            raise ToolError(f"{exc}.{hint}") from None
        except GitHubAPIError as exc:
            raise ToolError(str(exc)) from None
        except Exception:
            logger.exception("Unexpected failure in get_file_contents")
            raise ToolError(
                "An unexpected internal error occurred while reading the file."
            ) from None

    @server.tool(
        name="search_code",
        title="Search code in a GitHub repository",
        description=_SEARCH_DESCRIPTION,
        annotations=READ_ONLY,
    )
    async def search_code_tool(
        owner: Owner,
        repo: Repo,
        query: Annotated[
            str,
            Field(
                description="Text to search for in file contents, e.g. 'generateMetadata'. "
                "Do not add repo:, org: or user: qualifiers."
            ),
        ],
        path: Annotated[
            str | None,
            Field(description="Only search files under this directory, e.g. 'src/app'."),
        ] = None,
        language: Annotated[
            str | None,
            Field(description="Only search files in this language, e.g. 'TypeScript'."),
        ] = None,
        extension: Annotated[
            str | None,
            Field(description="Only search files with this extension, without the dot, e.g. 'tsx'."),
        ] = None,
        page: Page = 1,
        per_page: Annotated[
            int,
            Field(
                description="Matching files per page.",
                json_schema_extra={"minimum": 1, "maximum": 100},
            ),
        ] = 10,
    ) -> CodeSearchResults:
        """Return one page of code search results, translating failures into tool errors."""
        with translate_errors(
            action="searching code",
            not_found=f"Code search is not available for {owner}/{repo}.",
        ):
            try:
                return await search_code(
                    client,
                    owner,
                    repo,
                    query,
                    path=path,
                    language=language,
                    extension=extension,
                    page=page,
                    per_page=per_page,
                )
            except GitHubAuthenticationError:
                raise ToolError(
                    "Code search requires a valid GitHub token. Set GITHUB_TOKEN in the "
                    "DevPilot .env file (a token with read access to the repository) "
                    "and restart the server."
                ) from None
            except GitHubRequestError as exc:
                raise ToolError(
                    f"GitHub could not search {owner}/{repo}. Check that the repository "
                    f"exists and the configured token can read it. Details: {exc}"
                ) from None

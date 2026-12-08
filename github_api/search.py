"""Code search within one repository via GitHub's search API."""

from __future__ import annotations

import re
from typing import Any

from pydantic import BaseModel, ConfigDict, ValidationError

from github_api.client import GitHubClient, GitHubResponseError
from github_api.repositories import (
    validate_owner,
    validate_pagination,
    validate_path,
    validate_repo,
)

# GitHub serves at most this many results for any search, across all pages.
SEARCH_MAX_RESULTS = 1000
QUERY_MAX_LENGTH = 256
FRAGMENTS_PER_ITEM = 3
FRAGMENT_MAX_CHARS = 300

_TEXT_MATCH_MEDIA_TYPE = "application/vnd.github.text-match+json"
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_SCOPE_QUALIFIER = re.compile(r"(?:^|\s)(repo|org|user):", re.IGNORECASE)
_LANGUAGE_PATTERN = re.compile(r"[A-Za-z0-9+#._-]{1,40}")
_EXTENSION_PATTERN = re.compile(r"[A-Za-z0-9]{1,15}")


class CodeMatch(BaseModel):
    """One file that matched; ``fragments`` are excerpts around the matches."""

    model_config = ConfigDict(frozen=True)

    name: str
    path: str
    sha: str | None = None
    html_url: str | None = None
    fragments: list[str] = []


class CodeSearchResults(BaseModel):
    """One page of code search results for a repository.

    ``total_count`` is GitHub's count of matching files; ``count`` is how many
    are in ``items``. ``has_more`` says whether a further page can be fetched.
    """

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    query: str
    path: str | None
    language: str | None
    extension: str | None
    page: int
    per_page: int
    total_count: int
    incomplete_results: bool
    items: list[CodeMatch]
    count: int
    has_more: bool
    notice: str | None = None


def validate_query(query: str) -> str:
    """Return the trimmed search text, refusing qualifiers that change scope."""

    def invalid(reason: str) -> ValueError:
        shown = query if len(query) <= 80 else f"{query[:80]}..."
        return ValueError(f"Invalid query {shown!r}: {reason}.")

    text = query.strip()
    if not text:
        raise invalid("a search term is required")
    if len(text) > QUERY_MAX_LENGTH:
        raise invalid(f"longer than {QUERY_MAX_LENGTH} characters")
    if _CONTROL_CHARS.search(text):
        raise invalid("contains a control character")
    if _SCOPE_QUALIFIER.search(text):
        raise invalid(
            "repo:, org: and user: qualifiers are not allowed because the search is "
            "already limited to one repository"
        )
    return text


async def search_code(
    client: GitHubClient,
    owner: str,
    repo: str,
    query: str,
    *,
    path: str | None = None,
    language: str | None = None,
    extension: str | None = None,
    page: int = 1,
    per_page: int = 10,
) -> CodeSearchResults:
    """Search file contents in one repository via ``GET /search/code``.

    GitHub searches the default branch only and requires authentication.

    Args:
        query: Text to search for.
        path: Only search files under this directory.
        language: Only search files in this language, e.g. ``TypeScript``.
        extension: Only search files with this extension, e.g. ``tsx``.

    Raises:
        ValueError: An argument is invalid.
        GitHubAuthenticationError: No valid token is configured.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    owner, repo = validate_owner(owner), validate_repo(repo)
    text = validate_query(query)
    path = validate_path(path or "") or None
    if path and re.search(r"[\s\"']", path):
        raise ValueError(
            f"Invalid path {path!r}: paths containing spaces or quotes cannot be used "
            "as a search filter."
        )
    language = language or None
    if language and not _LANGUAGE_PATTERN.fullmatch(language):
        raise ValueError(f"Invalid language {language[:40]!r}: expected a name such as 'TypeScript'.")
    extension = extension or None
    if extension and not _EXTENSION_PATTERN.fullmatch(extension):
        raise ValueError(
            f"Invalid extension {extension[:40]!r}: expected letters and digits without "
            "a dot, e.g. 'tsx'."
        )
    validate_pagination(page, per_page)
    if page * per_page > SEARCH_MAX_RESULTS:
        raise ValueError(
            f"Invalid page {page}: GitHub only serves the first {SEARCH_MAX_RESULTS:,} "
            "search results."
        )

    terms = [text, f"repo:{owner}/{repo}"]
    if path:
        terms.append(f"path:{path}")
    if language:
        terms.append(f"language:{language}")
    if extension:
        terms.append(f"extension:{extension}")
    response = await client.request(
        "GET",
        "/search/code",
        params={"q": " ".join(terms), "per_page": per_page, "page": page},
        accept=_TEXT_MATCH_MEDIA_TYPE,
    )

    payload = response.data
    try:
        total = payload["total_count"]
        raw_items = payload["items"]
        if not isinstance(total, int) or not isinstance(raw_items, list):
            raise TypeError
        incomplete = bool(payload.get("incomplete_results", False))
        items = [
            CodeMatch(
                name=raw["name"],
                path=raw["path"],
                sha=raw.get("sha"),
                html_url=raw.get("html_url"),
                fragments=_fragments(raw.get("text_matches")),
            )
            for raw in raw_items
        ]
    except (AttributeError, KeyError, TypeError, ValidationError):
        raise GitHubResponseError(
            "GitHub returned an unexpected code search payload for GET /search/code",
            status_code=200,
        ) from None

    notices = []
    if incomplete:
        notices.append(
            "GitHub reported incomplete results (the search timed out, or GitHub has not "
            "fully indexed this repository for code search), so matches may be missing. "
            "An empty result here does not prove the text is absent."
        )
    if total > SEARCH_MAX_RESULTS:
        notices.append(
            f"{total:,} files match, but GitHub only serves the first "
            f"{SEARCH_MAX_RESULTS:,}; narrow the query or add filters to reach the rest."
        )
    return CodeSearchResults(
        owner=owner,
        repo=repo,
        query=text,
        path=path,
        language=language,
        extension=extension,
        page=page,
        per_page=per_page,
        total_count=total,
        incomplete_results=incomplete,
        items=items,
        count=len(items),
        has_more=page * per_page < min(total, SEARCH_MAX_RESULTS),
        notice=" ".join(notices) or None,
    )


def _fragments(text_matches: Any) -> list[str]:
    """Pick a few short excerpts of matching file content."""
    if not isinstance(text_matches, list):
        return []
    fragments: list[str] = []
    for match in text_matches:
        if not isinstance(match, dict) or match.get("property") != "content":
            continue
        fragment = match.get("fragment")
        if isinstance(fragment, str) and fragment:
            if len(fragment) > FRAGMENT_MAX_CHARS:
                fragment = fragment[:FRAGMENT_MAX_CHARS] + "…"
            fragments.append(fragment)
        if len(fragments) == FRAGMENTS_PER_ITEM:
            break
    return fragments

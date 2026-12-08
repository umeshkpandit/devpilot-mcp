"""Commit history for a repository."""

from __future__ import annotations

import re
from datetime import datetime, timezone

from pydantic import BaseModel, ConfigDict, ValidationError

from github_api.client import GitHubClient, GitHubResponseError
from github_api.repositories import (
    validate_owner,
    validate_pagination,
    validate_path,
    validate_ref,
    validate_repo,
)

COMMIT_MESSAGE_MAX_CHARS = 2000
AUTHOR_MAX_LENGTH = 100

_AUTHOR_PATTERN = re.compile(r"[^\s\x00-\x1f\x7f]{1,100}")


class CommitSummary(BaseModel):
    """One commit. ``author_login`` is the GitHub account, when one is linked."""

    model_config = ConfigDict(frozen=True)

    sha: str
    message: str
    author_name: str | None = None
    author_login: str | None = None
    date: datetime | None = None
    html_url: str | None = None


class CommitHistory(BaseModel):
    """One page of commits, newest first, with the filters that produced it."""

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    ref: str | None
    path: str | None
    author: str | None
    since: str | None
    until: str | None
    page: int
    per_page: int
    commits: list[CommitSummary]
    count: int
    has_more: bool


def _timestamp(name: str, value: str | None) -> datetime | None:
    """Parse an ISO 8601 date or date-time; a missing timezone means UTC."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(
            f"Invalid {name} {value[:40]!r}: expected an ISO 8601 date or date-time, "
            "e.g. '2026-11-01' or '2026-11-01T09:30:00Z'."
        ) from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _format(moment: datetime | None) -> str | None:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ") if moment else None


async def list_commits(
    client: GitHubClient,
    owner: str,
    repo: str,
    *,
    ref: str | None = None,
    path: str | None = None,
    author: str | None = None,
    since: str | None = None,
    until: str | None = None,
    page: int = 1,
    per_page: int = 20,
) -> CommitHistory:
    """List commits, newest first, via ``GET /repos/{owner}/{repo}/commits``.

    Args:
        ref: Branch, tag or commit SHA to start from; ``None`` is the default branch.
        path: Only commits that touched this file or directory.
        author: Only commits by this GitHub login or email address.
        since: Only commits at or after this ISO 8601 date or date-time.
        until: Only commits at or before this ISO 8601 date or date-time.

    Raises:
        ValueError: An argument is invalid.
        GitHubNotFoundError: The repository or ref does not exist.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    owner, repo = validate_owner(owner), validate_repo(repo)
    ref = validate_ref(ref)
    path = validate_path(path or "") or None
    author = author or None
    if author and not _AUTHOR_PATTERN.fullmatch(author):
        raise ValueError(
            f"Invalid author {author[:40]!r}: expected a GitHub login or email address "
            f"without spaces, at most {AUTHOR_MAX_LENGTH} characters."
        )
    since_at, until_at = _timestamp("since", since), _timestamp("until", until)
    if since_at and until_at and until_at < since_at:
        raise ValueError(f"Invalid until {until!r}: it must not be earlier than since.")
    validate_pagination(page, per_page)

    url = f"/repos/{owner}/{repo}/commits"
    response = await client.request(
        "GET",
        url,
        params={
            "sha": ref,
            "path": path,
            "author": author,
            "since": _format(since_at),
            "until": _format(until_at),
            "per_page": per_page,
            "page": page,
        },
    )

    payload = response.data
    try:
        if not isinstance(payload, list):
            raise TypeError
        commits = []
        for raw in payload:
            detail = raw["commit"]
            git_author = detail.get("author") or {}
            account = raw.get("author") or {}
            message = detail["message"]
            if len(message) > COMMIT_MESSAGE_MAX_CHARS:
                message = message[:COMMIT_MESSAGE_MAX_CHARS] + "… [truncated]"
            commits.append(
                CommitSummary(
                    sha=raw["sha"],
                    message=message,
                    author_name=git_author.get("name"),
                    author_login=account.get("login"),
                    date=git_author.get("date"),
                    html_url=raw.get("html_url"),
                )
            )
    except (AttributeError, KeyError, TypeError, ValidationError):
        raise GitHubResponseError(
            f"GitHub returned an unexpected commit list payload for GET {url}",
            status_code=200,
        ) from None

    return CommitHistory(
        owner=owner,
        repo=repo,
        ref=ref,
        path=path,
        author=author,
        since=_format(since_at),
        until=_format(until_at),
        page=page,
        per_page=per_page,
        commits=commits,
        count=len(commits),
        has_more=response.pagination.has_next,
    )

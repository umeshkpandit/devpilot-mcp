"""Pull request details, including the list of changed files."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, ValidationError

from github_api.client import GitHubClient, GitHubResponseError
from github_api.repositories import validate_owner, validate_repo

PR_BODY_MAX_CHARS = 10_000
# Changed files fetched with a pull request (one page of the files endpoint).
PR_FILES_MAX = 100


class PullRequestFile(BaseModel):
    """One file changed by a pull request. The diff itself is not included."""

    model_config = ConfigDict(frozen=True)

    filename: str
    status: str | None = None
    additions: int = 0
    deletions: int = 0
    changes: int = 0
    previous_filename: str | None = None


class PullRequest(BaseModel):
    """A pull request and the files it changes. Unavailable values are ``None``.

    ``head_sha`` identifies the proposed code and can be used as a ref to read
    the changed files. ``files`` holds at most ``PR_FILES_MAX`` entries.
    """

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    number: int
    title: str
    state: str
    draft: bool | None = None
    merged: bool | None = None
    mergeable: bool | None = None
    author: str | None = None
    body: str | None = None
    body_truncated: bool = False
    html_url: str | None = None
    base_ref: str
    head_ref: str
    head_sha: str
    head_repo: str | None = None
    labels: list[str] = []
    requested_reviewers: list[str] = []
    created_at: datetime | None = None
    updated_at: datetime | None = None
    closed_at: datetime | None = None
    merged_at: datetime | None = None
    merged_by: str | None = None
    commits: int | None = None
    additions: int | None = None
    deletions: int | None = None
    changed_files: int | None = None
    comments: int | None = None
    review_comments: int | None = None
    files: list[PullRequestFile] = []
    files_truncated: bool = False
    notice: str | None = None


def validate_pull_number(number: int) -> int:
    """Return ``number`` if it is a positive pull request number."""
    if isinstance(number, bool) or not isinstance(number, int) or number < 1:
        raise ValueError(f"Invalid pull_number {number!r}: expected a positive integer.")
    return number


async def get_pull_request(
    client: GitHubClient, owner: str, repo: str, number: int
) -> PullRequest:
    """Fetch a pull request and its changed files.

    Uses ``GET /repos/{owner}/{repo}/pulls/{number}`` followed by
    ``GET /repos/{owner}/{repo}/pulls/{number}/files``.

    Raises:
        ValueError: An argument is invalid.
        GitHubNotFoundError: The repository or pull request does not exist.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    owner, repo = validate_owner(owner), validate_repo(repo)
    number = validate_pull_number(number)
    url = f"/repos/{owner}/{repo}/pulls/{number}"

    data = (await client.request("GET", url)).data
    files_response = await client.request("GET", f"{url}/files", params={"per_page": PR_FILES_MAX})

    try:
        raw_files = files_response.data
        if not isinstance(raw_files, list):
            raise TypeError
        files = [
            PullRequestFile(
                filename=raw["filename"],
                status=raw.get("status"),
                additions=raw.get("additions") or 0,
                deletions=raw.get("deletions") or 0,
                changes=raw.get("changes") or 0,
                previous_filename=raw.get("previous_filename"),
            )
            for raw in raw_files
        ]

        body = data.get("body")
        body_truncated = isinstance(body, str) and len(body) > PR_BODY_MAX_CHARS
        if body_truncated:
            body = body[:PR_BODY_MAX_CHARS]
        changed_files = data.get("changed_files")
        files_truncated = files_response.pagination.has_next or (
            isinstance(changed_files, int) and changed_files > len(files)
        )
        notices = []
        if body_truncated:
            notices.append(
                f"The description was shortened to its first {PR_BODY_MAX_CHARS:,} characters."
            )
        if files_truncated:
            total = f"{changed_files:,}" if isinstance(changed_files, int) else "more"
            notices.append(
                f"This pull request changes {total} files; only the first {len(files)} "
                "are listed."
            )

        head, base = data["head"], data["base"]
        return PullRequest(
            owner=owner,
            repo=repo,
            number=data["number"],
            title=data["title"],
            state=data["state"],
            draft=data.get("draft"),
            merged=data.get("merged"),
            mergeable=data.get("mergeable"),
            author=(data.get("user") or {}).get("login"),
            body=body,
            body_truncated=body_truncated,
            html_url=data.get("html_url"),
            base_ref=base["ref"],
            head_ref=head["ref"],
            head_sha=head["sha"],
            head_repo=(head.get("repo") or {}).get("full_name"),
            labels=[label["name"] for label in data.get("labels") or []],
            requested_reviewers=[
                reviewer["login"] for reviewer in data.get("requested_reviewers") or []
            ],
            created_at=data.get("created_at"),
            updated_at=data.get("updated_at"),
            closed_at=data.get("closed_at"),
            merged_at=data.get("merged_at"),
            merged_by=(data.get("merged_by") or {}).get("login"),
            commits=data.get("commits"),
            additions=data.get("additions"),
            deletions=data.get("deletions"),
            changed_files=changed_files,
            comments=data.get("comments"),
            review_comments=data.get("review_comments"),
            files=files,
            files_truncated=files_truncated,
            notice=" ".join(notices) or None,
        )
    except (AttributeError, KeyError, TypeError, ValidationError):
        raise GitHubResponseError(
            f"GitHub returned an unexpected pull request payload for GET {url}",
            status_code=200,
        ) from None

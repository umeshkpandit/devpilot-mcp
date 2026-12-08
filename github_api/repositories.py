"""Repository metadata and contents: GitHub API operations and their models.

Functions here take a ``GitHubClient`` and return validated models. HTTP and
error handling stay in ``client.py``. The input validators defined here are
shared by the other API modules (``search``, ``commits``, ``pull_requests``).
"""

from __future__ import annotations

import base64
import binascii
import re
from datetime import datetime
from typing import Any, Literal, Self
from urllib.parse import quote, unquote

from pydantic import BaseModel, ConfigDict, ValidationError

from github_api.client import GitHubAPIError, GitHubClient, GitHubResponseError

OWNER_MAX_LENGTH = 39
REPO_MAX_LENGTH = 100
PATH_MAX_LENGTH = 4096
REF_MAX_LENGTH = 255

# The Contents API returns at most this many entries for one directory.
CONTENTS_API_MAX_ENTRIES = 1000
# Largest file DevPilot reads. GitHub omits inline content above 1 MB anyway.
MAX_FILE_SIZE_BYTES = 1024 * 1024

ContentType = Literal["file", "dir", "symlink", "submodule"]
_CONTENT_TYPES: frozenset[str] = frozenset({"file", "dir", "symlink", "submodule"})
_MAX_DECODE_ROUNDS = 5
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE_PREFIX = re.compile(r"[A-Za-z]:")

# GitHub logins: alphanumerics and single hyphens, no leading/trailing hyphen.
_OWNER_PATTERN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?")
_REPO_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,100}")


class Repository(BaseModel):
    """The repository details DevPilot exposes. Unavailable values are ``None``."""

    model_config = ConfigDict(frozen=True)

    name: str
    full_name: str
    description: str | None = None
    owner: str
    visibility: str | None = None
    html_url: str
    language: str | None = None
    stars: int | None = None
    forks: int | None = None
    open_issues: int | None = None
    default_branch: str | None = None
    license: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    topics: list[str] = []


class ContentEntry(BaseModel):
    """One entry of a repository directory."""

    model_config = ConfigDict(frozen=True)

    name: str
    path: str
    type: ContentType
    size: int = 0
    sha: str | None = None
    html_url: str | None = None
    download_url: str | None = None


class DirectoryListing(BaseModel):
    """The contents of one repository directory, directories first.

    ``truncated`` is true when GitHub's per-directory limit was reached, in
    which case ``notice`` explains that ``items`` may be incomplete.
    """

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    path: str
    ref: str | None
    items: list[ContentEntry]
    count: int
    truncated: bool = False
    notice: str | None = None


class FileContents(BaseModel):
    """The decoded text of one repository file, or a line range of it.

    ``size`` is the whole file's size in bytes on GitHub and ``total_lines``
    its line count. ``content`` is UTF-8 text covering lines ``start_line`` to
    ``end_line`` (1-based, inclusive; both ``None`` when no lines are
    returned). ``truncated`` and ``notice`` describe output shortening only.
    """

    model_config = ConfigDict(frozen=True)

    owner: str
    repo: str
    path: str
    name: str
    sha: str | None
    size: int
    ref: str | None
    content: str
    encoding: Literal["utf-8"] = "utf-8"
    truncated: bool = False
    notice: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    total_lines: int = 0

    @classmethod
    def from_text(
        cls,
        *,
        owner: str,
        repo: str,
        path: str,
        name: str,
        sha: str | None,
        size: int,
        ref: str | None,
        text: str,
    ) -> Self:
        """Build the whole-file result for ``text``, computing line metadata."""
        total = len(_split_lines(text))
        return cls(
            owner=owner,
            repo=repo,
            path=path,
            name=name,
            sha=sha,
            size=size,
            ref=ref,
            content=text,
            start_line=1 if total else None,
            end_line=total if total else None,
            total_lines=total,
        )

    def select_lines(self, start_line: int | None, end_line: int | None) -> Self:
        """Return a copy holding only lines ``start_line`` to ``end_line``.

        Call this on a whole-file result. Lines are 1-based and the range is
        inclusive; ``None`` means the first or last line. An ``end_line`` past
        the end of the file is clamped.

        Raises:
            ValueError: The range is malformed or starts after the last line.
        """
        validate_line_range(start_line, end_line)
        if start_line is None and end_line is None:
            return self
        first = start_line or 1
        if first > max(self.total_lines, 1):
            size = f"only {self.total_lines} lines" if self.total_lines else "no lines"
            raise ValueError(f"Invalid start_line {first}: the file has {size}.")
        last = min(end_line or self.total_lines, self.total_lines)
        selected = _split_lines(self.content)[first - 1 : last]
        return self.model_copy(
            update={
                "content": "".join(selected),
                "start_line": first if selected else None,
                "end_line": last if selected else None,
            }
        )

    def truncated_to(self, max_chars: int) -> Self:
        """Return a copy holding at most the first ``max_chars`` characters.

        ``end_line`` becomes the last line included, even partially, and
        ``notice`` says where to resume reading.
        """
        total = len(self.content)
        if total <= max_chars:
            return self
        cut = self.content[:max_chars]
        first = self.start_line or 1
        complete = cut.endswith("\n")
        last = first + cut.count("\n") - (1 if complete else 0)
        resume = last + 1 if complete else last
        advice = (
            f"to continue, call again with start_line={resume}, or request a larger "
            "max_chars."
            if resume > first
            else f"line {last} alone is longer than the output limit, so request a "
            "larger max_chars to see more of it."
        )
        return self.model_copy(
            update={
                "content": cut,
                "truncated": True,
                "end_line": last,
                "notice": (
                    f"Output truncated: showing the first {max_chars:,} of {total:,} "
                    "characters. This is an output limit, not a file-size limit. "
                    f"Returned lines {first}-{last} of {self.total_lines}; {advice}"
                ),
            }
        )


class PathNotFileError(GitHubAPIError):
    """The requested path exists but is a directory, symlink or submodule.

    ``entry_type`` is the GitHub content type found at the path.
    """

    def __init__(self, message: str, *, entry_type: str) -> None:
        super().__init__(message, status_code=200)
        self.entry_type = entry_type


class FileTooLargeError(GitHubAPIError):
    """The file is larger than ``MAX_FILE_SIZE_BYTES``; ``size`` is in bytes."""

    def __init__(self, message: str, *, size: int) -> None:
        super().__init__(message, status_code=200)
        self.size = size


class FileNotTextError(GitHubAPIError):
    """The file is binary or not valid UTF-8, so it cannot be returned as text."""

    def __init__(self, message: str) -> None:
        super().__init__(message, status_code=200)


class PathNotDirectoryError(GitHubAPIError):
    """The requested path exists but is a file, symlink or submodule.

    ``entry_type`` is the GitHub content type found at the path.
    """

    def __init__(self, message: str, *, entry_type: str) -> None:
        super().__init__(message, status_code=200)
        self.entry_type = entry_type


def validate_owner(owner: str) -> str:
    """Return ``owner`` if it is a well-formed GitHub user or organisation name."""
    if not _OWNER_PATTERN.fullmatch(owner):
        raise ValueError(
            f"Invalid owner {owner!r}: expected a GitHub user or organisation name "
            f"(letters, digits and hyphens, at most {OWNER_MAX_LENGTH} characters, "
            "not starting or ending with a hyphen)."
        )
    return owner


def validate_repo(repo: str) -> str:
    """Return ``repo`` if it is a well-formed GitHub repository name."""
    if repo in {".", ".."} or not _REPO_PATTERN.fullmatch(repo):
        raise ValueError(
            f"Invalid repo {repo!r}: expected a repository name without the owner "
            f"(letters, digits, '.', '-' and '_', at most {REPO_MAX_LENGTH} characters)."
        )
    return repo


def validate_path(path: str) -> str:
    """Return a normalised repository-relative path; ``""`` is the root.

    Rejects absolute paths, ``.``/``..`` segments (also when percent-encoded,
    however many times), backslashes, control characters and URLs. A single
    trailing slash is dropped. Spaces, dots, underscores, hyphens and other
    printable characters inside names are allowed.
    """

    def invalid(reason: str) -> ValueError:
        shown = path if len(path) <= 80 else f"{path[:80]}..."
        return ValueError(f"Invalid path {shown!r}: {reason}.")

    if len(path) > PATH_MAX_LENGTH:
        raise invalid(f"longer than {PATH_MAX_LENGTH} characters")

    # Check the path as given and every percent-decoded form of it.
    form = path
    for _ in range(_MAX_DECODE_ROUNDS + 1):
        if _CONTROL_CHARS.search(form):
            raise invalid("contains a null byte or control character")
        if "\\" in form:
            raise invalid("backslashes are not allowed; use '/' as the separator")
        if form.startswith("/") or _DRIVE_PREFIX.match(form) or "://" in form:
            raise invalid("must be relative to the repository root, not absolute or a URL")
        if any(segment in {".", ".."} for segment in form.split("/")):
            raise invalid("'.' and '..' path segments are not allowed")
        decoded = unquote(form)
        if decoded == form:
            break
        form = decoded
    else:
        raise invalid("too many layers of percent-encoding")

    normalised = path.removesuffix("/")
    if normalised and "" in normalised.split("/"):
        raise invalid("contains an empty path segment")
    return normalised


def validate_ref(ref: str | None) -> str | None:
    """Return a usable branch, tag or commit SHA, or ``None`` for the default branch."""
    if ref is None or ref == "":
        return None

    def invalid(reason: str) -> ValueError:
        shown = ref if len(ref) <= 80 else f"{ref[:80]}..."
        return ValueError(f"Invalid ref {shown!r}: {reason}.")

    if len(ref) > REF_MAX_LENGTH:
        raise invalid(f"longer than {REF_MAX_LENGTH} characters")
    if _CONTROL_CHARS.search(ref) or any(char.isspace() for char in ref):
        raise invalid("contains whitespace or a control character")
    if ".." in ref or ref.startswith("-"):
        raise invalid("not a valid branch, tag or commit SHA")
    return ref


def validate_line_range(start_line: int | None, end_line: int | None) -> None:
    """Check a 1-based, inclusive line range; ``None`` leaves a side open."""
    if start_line is not None and start_line < 1:
        raise ValueError(f"Invalid start_line {start_line}: line numbers start at 1.")
    if end_line is not None and end_line < 1:
        raise ValueError(f"Invalid end_line {end_line}: line numbers start at 1.")
    if start_line is not None and end_line is not None and end_line < start_line:
        raise ValueError(
            f"Invalid end_line {end_line}: it must not be less than start_line {start_line}."
        )


def validate_pagination(page: int, per_page: int, *, max_per_page: int = 100) -> None:
    """Check a 1-based page number and a page size of 1 to ``max_per_page``."""
    if isinstance(page, bool) or page < 1:
        raise ValueError(f"Invalid page {page}: page numbers start at 1.")
    if isinstance(per_page, bool) or not 1 <= per_page <= max_per_page:
        raise ValueError(
            f"Invalid per_page {per_page}: must be between 1 and {max_per_page}."
        )


def _split_lines(text: str) -> list[str]:
    """Split on ``\\n`` only, keeping line endings, so numbers match GitHub's."""
    parts = text.split("\n")
    lines = [part + "\n" for part in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    return lines


async def get_repository(client: GitHubClient, owner: str, repo: str) -> Repository:
    """Fetch a repository via ``GET /repos/{owner}/{repo}``.

    Raises:
        ValueError: ``owner`` or ``repo`` is not a valid GitHub name.
        GitHubNotFoundError: The repository does not exist or is not visible.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    path = f"/repos/{validate_owner(owner)}/{validate_repo(repo)}"
    response = await client.request("GET", path)
    return _repository_from_payload(response.data, path)


def _repository_from_payload(payload: Any, path: str) -> Repository:
    """Map GitHub's repository JSON onto ``Repository``."""
    try:
        license_info = payload.get("license") or {}
        visibility = payload.get("visibility")
        if visibility is None and "private" in payload:
            visibility = "private" if payload["private"] else "public"
        return Repository(
            name=payload["name"],
            full_name=payload["full_name"],
            description=payload.get("description"),
            owner=payload["owner"]["login"],
            visibility=visibility,
            html_url=payload["html_url"],
            language=payload.get("language"),
            stars=payload.get("stargazers_count"),
            forks=payload.get("forks_count"),
            open_issues=payload.get("open_issues_count"),
            default_branch=payload.get("default_branch"),
            license=license_info.get("name"),
            created_at=payload.get("created_at"),
            updated_at=payload.get("updated_at"),
            topics=payload.get("topics") or [],
        )
    except (AttributeError, KeyError, TypeError, ValidationError):
        raise GitHubResponseError(
            f"GitHub returned an unexpected repository payload for GET {path}",
            status_code=200,
        ) from None


async def list_directory(
    client: GitHubClient,
    owner: str,
    repo: str,
    path: str = "",
    ref: str | None = None,
) -> DirectoryListing:
    """List one directory via ``GET /repos/{owner}/{repo}/contents/{path}``.

    Args:
        path: Directory relative to the repository root; ``""`` is the root.
        ref: Branch, tag or commit SHA; ``None`` uses the default branch.

    Raises:
        ValueError: ``owner``, ``repo``, ``path`` or ``ref`` is invalid.
        GitHubNotFoundError: The repository, ref or path does not exist.
        PathNotDirectoryError: The path is a file, symlink or submodule.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    owner, repo = validate_owner(owner), validate_repo(repo)
    path, ref = validate_path(path), validate_ref(ref)

    url = _contents_url(owner, repo, path)
    response = await client.request("GET", url, params={"ref": ref})
    payload = response.data

    if isinstance(payload, dict) and payload.get("type") in _CONTENT_TYPES - {"dir"}:
        entry_type = payload["type"]
        raise PathNotDirectoryError(
            f"'{path}' in {owner}/{repo} is a {entry_type}, not a directory",
            entry_type=entry_type,
        )
    if not isinstance(payload, list):
        raise _unexpected_payload("directory listing", url)

    try:
        items = [
            ContentEntry(
                name=raw["name"],
                path=raw["path"],
                type=raw["type"],
                size=raw.get("size") or 0,
                sha=raw.get("sha"),
                html_url=raw.get("html_url"),
                download_url=raw.get("download_url"),
            )
            for raw in payload
            if raw["type"] in _CONTENT_TYPES
        ]
    except (KeyError, TypeError, ValidationError):
        raise _unexpected_payload("directory listing", url) from None
    items.sort(key=lambda item: (item.type != "dir", item.name.casefold(), item.name))

    truncated = len(payload) >= CONTENTS_API_MAX_ENTRIES
    notice = (
        f"GitHub's Contents API returns at most {CONTENTS_API_MAX_ENTRIES:,} entries per "
        "directory and this directory reached that limit, so this listing may be "
        "incomplete. Entries beyond the limit cannot be retrieved with this tool."
        if truncated
        else None
    )
    return DirectoryListing(
        owner=owner,
        repo=repo,
        path=path,
        ref=ref,
        items=items,
        count=len(items),
        truncated=truncated,
        notice=notice,
    )


async def get_file_contents(
    client: GitHubClient,
    owner: str,
    repo: str,
    path: str,
    ref: str | None = None,
) -> FileContents:
    """Read a text file via ``GET /repos/{owner}/{repo}/contents/{path}``.

    Only the Contents API on the configured host is used; ``download_url`` is
    never fetched. The whole decoded file is returned (see
    ``FileContents.truncated_to`` for shortening output).

    Args:
        path: File path relative to the repository root.
        ref: Branch, tag or commit SHA; ``None`` uses the default branch.

    Raises:
        ValueError: ``owner``, ``repo``, ``path`` or ``ref`` is invalid.
        GitHubNotFoundError: The repository, ref or file does not exist.
        PathNotFileError: The path is a directory, symlink or submodule.
        FileTooLargeError: The file exceeds ``MAX_FILE_SIZE_BYTES``.
        FileNotTextError: The file is binary or not valid UTF-8.
        GitHubResponseError: GitHub's response lacks usable file content.
        GitHubAPIError: Any other failure reported by ``GitHubClient``.
    """
    owner, repo = validate_owner(owner), validate_repo(repo)
    path, ref = validate_path(path), validate_ref(ref)
    if not path:
        raise ValueError("Invalid path '': a file path is required.")

    url = _contents_url(owner, repo, path)
    response = await client.request("GET", url, params={"ref": ref})
    payload = response.data
    where = f"'{path}' in {owner}/{repo}"

    if isinstance(payload, list):
        raise PathNotFileError(f"{where} is a directory, not a file", entry_type="dir")
    if not isinstance(payload, dict):
        raise _unexpected_payload("file", url)
    entry_type = payload.get("type")
    if entry_type in ("symlink", "submodule"):
        raise PathNotFileError(
            f"{where} is a {entry_type}, not a regular file", entry_type=entry_type
        )
    if entry_type != "file":
        raise _unexpected_payload("file", url)

    size = payload.get("size")
    if not isinstance(size, int) or isinstance(size, bool) or size < 0:
        raise _unexpected_payload("file", url)
    if size > MAX_FILE_SIZE_BYTES:
        raise _file_too_large(where, size)

    content = payload.get("content")
    if not isinstance(content, str):
        raise GitHubResponseError(
            f"GitHub's response for {where} has no usable content field", status_code=200
        )
    encoded = "".join(content.split())
    if size > 0 and (not encoded or payload.get("encoding") == "none"):
        raise GitHubResponseError(
            f"GitHub did not include the content of {where} ({size:,} bytes) in its "
            "response, so the file cannot be read",
            status_code=200,
        )
    if payload.get("encoding") != "base64":
        raise GitHubResponseError(
            f"GitHub returned the content of {where} in an unexpected encoding",
            status_code=200,
        )
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise GitHubResponseError(
            f"GitHub returned invalid Base64 content for {where}", status_code=200
        ) from None
    if len(data) > MAX_FILE_SIZE_BYTES:
        raise _file_too_large(where, len(data))

    try:
        if b"\x00" in data:
            raise ValueError("null byte")
        text = data.decode("utf-8-sig")
    except ValueError:  # includes UnicodeDecodeError
        raise FileNotTextError(
            f"{where} is not UTF-8 text (it is a binary file or uses another text "
            "encoding), so its contents cannot be returned as text"
        ) from None

    name = payload.get("name")
    sha = payload.get("sha")
    return FileContents.from_text(
        owner=owner,
        repo=repo,
        path=path,
        name=name if isinstance(name, str) and name else path.rsplit("/", 1)[-1],
        sha=sha if isinstance(sha, str) else None,
        size=size,
        ref=ref,
        text=text,
    )


def _contents_url(owner: str, repo: str, path: str) -> str:
    """Build the Contents API path, percent-encoding each path segment."""
    url = f"/repos/{owner}/{repo}/contents"
    if path:
        url += "/" + "/".join(quote(segment, safe="") for segment in path.split("/"))
    return url


def _file_too_large(where: str, size: int) -> FileTooLargeError:
    return FileTooLargeError(
        f"{where} is {size:,} bytes, which exceeds the 1 MiB "
        f"({MAX_FILE_SIZE_BYTES:,} bytes) file-size limit DevPilot supports. This is a "
        "limit on the file itself, not output truncation, so changing max_chars "
        "will not help.",
        size=size,
    )


def _unexpected_payload(what: str, url: str) -> GitHubResponseError:
    return GitHubResponseError(
        f"GitHub returned an unexpected {what} payload for GET {url}", status_code=200
    )

"""Upstream commit lookup shared by the protocol and product generators.

The generated modules record which upstream commit they came from. The lookup
asks the GitHub commits API for the latest commit touching the source file.
A failed lookup never stops generation: it records ``unknown`` instead and
prints the reason to stderr.

GitHub allows 60 unauthenticated requests an hour from one address, which a
shared CI runner can find already used up. A token in ``GH_TOKEN`` or
``GITHUB_TOKEN`` is sent when one is set; none is needed.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

UNKNOWN = "unknown"


@dataclass(frozen=True)
class UpstreamCommit:
    """The upstream commit a generated file was built from.

    Attributes:
        sha: Full commit hash, or ``unknown`` when the lookup failed
        date: Commit timestamp (ISO 8601, UTC), or ``unknown``. This is the
            commit's own timestamp, not the wall clock, so regenerating from
            the same upstream commit reproduces the file byte for byte.
    """

    sha: str = UNKNOWN
    date: str = UNKNOWN

    def header_lines(self) -> str:
        """Render the lines a generated module header carries."""
        return f"Upstream commit: {self.sha}\nUpstream commit timestamp: {self.date}"


def _github_token() -> str | None:
    """Return the GitHub token from the environment, in the order ``gh`` uses."""
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        if token := os.environ.get(name, "").strip():
            return token
    return None


def _failure_reason(exc: Exception) -> str:
    """Describe a failed lookup without repeating the token."""
    if isinstance(exc, HTTPError):
        remaining = exc.headers.get("X-RateLimit-Remaining", UNKNOWN)
        return f"{exc} (requests remaining: {remaining})"
    if isinstance(exc, OSError):
        return str(exc)
    # Only the type: http.client quotes a header it rejects, token included.
    return type(exc).__name__


def fetch_upstream_commit(repo: str, branch: str, path: str) -> UpstreamCommit:
    """Fetch the latest commit that touched ``path`` on ``branch`` of ``repo``.

    Args:
        repo: GitHub repository as ``owner/name``
        branch: Branch to inspect
        path: File path within the repository

    Returns:
        The commit, or an all-``unknown`` commit if the lookup fails
    """
    query = urlencode({"path": path, "sha": branch, "per_page": 1})
    url = f"https://api.github.com/repos/{repo}/commits?{query}"
    request = Request(url)
    if token := _github_token():
        # Unredirected, so urllib never forwards the token to another host.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    try:
        with urlopen(request, timeout=15) as response:  # nosec B310
            payload = json.loads(response.read())
        latest = payload[0]
        return UpstreamCommit(
            sha=str(latest["sha"]),
            date=str(latest["commit"]["committer"]["date"]),
        )
    except (OSError, HTTPException, ValueError, LookupError, TypeError) as exc:
        # Printed, not logged: the generators configure no logging, and the
        # library's NullHandler would discard the warning.
        print(
            f"Warning: Could not look up the latest {repo} commit for {path}, "
            f"recording it as {UNKNOWN}: {_failure_reason(exc)}",
            file=sys.stderr,
        )
        return UpstreamCommit()

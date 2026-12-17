"""The error codes and ``details`` readers that the Git credential helper shares.

Standard library only: ``git-credential-rvs`` explains a refused Git token with
them without loading the terminal output that :mod:`.errors` needs.
"""

from typing import Any


CODE_BETA_ACCESS_REQUIRED = "CodeBetaAccessRequired"
REPOSITORY_TARGET_AMBIGUOUS = "RepositoryTargetAmbiguous"

# Keys of ``details`` that may carry where to request Code access.
_ACCESS_LINK_KEYS = ("request_access_url", "access_url", "url")


def access_link(details: dict[str, Any] | None) -> str | None:
    """Return a link to request Code access from an error's details, when it has one."""
    for key in _ACCESS_LINK_KEYS:
        value = (details or {}).get(key)
        if isinstance(value, str) and value.startswith("https://"):
            return value
    return None


def ambiguous_match_urls(details: dict[str, Any] | None) -> list[str]:
    """The stable Git URLs of a ``RepositoryTargetAmbiguous`` answer's matches."""
    matches = (details or {}).get("matches")
    if not isinstance(matches, list):
        return []
    return [
        str(item["git_url"])
        for item in matches
        if isinstance(item, dict) and isinstance(item.get("git_url"), str)
    ]

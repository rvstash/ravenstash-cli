"""The API client of `rvs code` commands and Code route builders.

Commands get their client from :func:`code_client`, so tests can serve the
Code routes from a fake API by replacing this one factory. Calls on an existing
Git repository send no account selector: the server derives the account from
the Git repository.
"""

from ..api import code_path, segment
from ..client import ApiClient


def code_client(profile: str | None = None) -> ApiClient:
    """Return the signed-in API client of *profile* (the current profile by default)."""
    return ApiClient.from_profile(profile)


def repository_path(repository_ref: str, *parts: str | int) -> str:
    """Return ``/v0/code/repositories/<ref>[/<part>...]``; each part is one encoded segment.

    Pass fixed route words and caller values alike as separate parts:
    ``repository_path(ref, "pulls", 7, "merge")``.
    """
    segments = [segment(repository_ref), *(segment(str(part)) for part in parts)]
    return code_path("repositories/" + "/".join(segments))


def ref_segments(ref: str) -> str:
    """Encode a Git ref that ends a route (``{ref:path}``): its ``/`` stay separators.

    Raises ``ValueError`` for an empty, ``.``, or ``..`` component, which no
    Git ref name has.
    """
    return "/".join(segment(piece) for piece in ref.split("/"))

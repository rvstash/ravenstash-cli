"""``-L/--limit`` over the cursor pages of Code listings, as gh's listings take it."""

from typing import TYPE_CHECKING, Any

import typer

from ..api import COLLECTION_PAGE_LIMIT, collection_page, read_collection


if TYPE_CHECKING:
    from collections.abc import Callable

    from ..client import ApiClient


DEFAULT_LIMIT = 30


def limit_option(default: int = DEFAULT_LIMIT, noun: str = "items") -> Any:
    return typer.Option(default, "--limit", "-L", min=1, help=f"Maximum number of {noun} to fetch.")


def list_items(
    client: ApiClient,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    limit: int | None = DEFAULT_LIMIT,
) -> list[dict[str, Any]]:
    """Return up to *limit* items of a listing, following ``next_cursor`` (all when ``None``).

    ``None`` values in *params* are left out of the query.
    """
    return read_collection(client, path, params, max_items=limit).items


def filtered_items(
    client: ApiClient,
    path: str,
    params: dict[str, Any] | None = None,
    *,
    limit: int | None = DEFAULT_LIMIT,
    keep: Callable[[dict[str, Any]], bool],
) -> list[dict[str, Any]]:
    """Return up to *limit* items that *keep* accepts (all when ``None``), reading full pages.

    For filters the server does not offer (gh's ``--fork``, ``--topic``, ...).
    ``None`` values in *params* are left out of the query.
    """
    query = {key: value for key, value in (params or {}).items() if value is not None}
    kept: list[dict[str, Any]] = []
    cursor: str | None = None
    seen: set[str] = set()
    while True:
        page_query = {**query, "limit": COLLECTION_PAGE_LIMIT}
        if cursor is not None:
            page_query["cursor"] = cursor
        items, cursor = collection_page(client.get(path, params=page_query).json())
        kept.extend(item for item in items if keep(item))
        if (limit is not None and len(kept) >= limit) or cursor is None:
            return kept[:limit]
        if cursor in seen:
            raise ValueError("Ravenstash API collection repeated a cursor")
        seen.add(cursor)

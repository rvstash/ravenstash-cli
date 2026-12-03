"""Plan usage of an account: artifact reads and storage against the plan's limits.

`rvs art usage` shows the summary; native wrappers use it after a failed run to
say when a plan limit, rather than the package tool, stopped the command.
"""

from typing import TYPE_CHECKING, Any

from .. import output
from ..api import artifacts_path


if TYPE_CHECKING:
    from ..client import ApiClient


# The hint follows a failure that already happened; it must not hold up the exit.
HINT_TIMEOUT_SECONDS = 2.5


def fetch_usage(client: ApiClient, account_ref: str) -> dict[str, Any]:
    payload = client.get(artifacts_path("usage"), params={"account_ref": account_ref}).json()
    return _checked(payload)


def _checked(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError("Ravenstash returned an invalid usage summary.")
    for key in ("storage", "artifact_reads"):
        if not isinstance(payload.get(key), dict):
            raise ValueError("Ravenstash returned an invalid usage summary.")
    return payload


def _count(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _billing_url(usage: dict[str, Any]) -> str | None:
    url = usage.get("billing_url")
    return url if isinstance(url, str) and url else None


def reads_blocked(usage: dict[str, Any]) -> bool:
    """Whether reads stop: the allowance is used and it is a hard limit."""
    reads = usage["artifact_reads"]
    return (
        reads.get("available") is not False
        and reads.get("limit_reached") is True
        and reads.get("hard_limit") is not False
    )


def storage_full(usage: dict[str, Any]) -> bool:
    return usage["storage"].get("limit_reached") is True


def _reads_row(reads: dict[str, Any]) -> str:
    if reads.get("available") is False:
        return "not available right now"
    used = _count(reads.get("used")) or 0
    allowance = _count(reads.get("allowance"))
    if allowance is None:
        return f"{used:,} this period"
    notes = []
    if reads.get("hard_limit") is True:
        notes.append("hard limit")
    if reads.get("limit_reached") is True:
        notes.append("limit reached")
    suffix = f" ({', '.join(notes)})" if notes else ""
    return f"{used:,} of {allowance:,} this period{suffix}"


def _storage_row(storage: dict[str, Any]) -> str:
    used = output.decimal_bytes(_count(storage.get("used_bytes")) or 0)
    limit = _count(storage.get("limit_bytes"))
    if limit is None:
        return used
    reached = " (limit reached)" if storage.get("limit_reached") is True else ""
    return f"{used} of {output.decimal_bytes(limit)}{reached}"


def render_usage(usage: dict[str, Any], account: str) -> None:
    """Print the usage summary, or the summary as returned in JSON mode."""
    if output.is_json():
        output.kv({}, title="Usage", json_values={"account": account, **usage})
        return
    reads = usage["artifact_reads"]
    storage = usage["storage"]
    blocked = reads_blocked(usage)
    full = storage_full(usage)
    billing_url = _billing_url(usage)
    rows: dict[str, str | None] = {
        "Account": account,
        "Artifact reads": _reads_row(reads),
    }
    if reads.get("available") is not False:
        rows["Reads reset"] = output.utc_time(reads.get("reset_at"))
    rows["Storage"] = _storage_row(storage)
    output.kv(rows, title="Usage")
    if _count(storage.get("limit_bytes")) is not None:
        output.info("Packages cached through private mirrors count toward storage.")
    if blocked:
        output.info(_reads_message(reads, None))
    if full:
        output.info(_storage_message(None))
    if (blocked or full) and billing_url:
        output.info(f"To continue now, choose a paid plan: {billing_url}")


def _reads_message(reads: dict[str, Any], billing_url: str | None) -> str:
    reset = output.utc_time(reads.get("reset_at"))
    message = "This account has used its monthly artifact read allowance" + (
        f"; downloads and installs resume on {reset}." if reset else "."
    )
    if billing_url:
        message += f" To continue now, choose a paid plan: {billing_url}"
    return message


def _storage_message(billing_url: str | None) -> str:
    message = (
        "This account has reached its storage limit; packages cached through private "
        "mirrors count toward it. Free space by clearing a mirror cache or deleting packages"
    )
    if billing_url:
        return f"{message}, or choose a paid plan: {billing_url}"
    return f"{message}."


def limit_hint(usage: dict[str, Any], *, publishing: bool) -> str | None:
    """Return the one-line explanation of a reached plan limit, or ``None``."""
    billing_url = _billing_url(usage)
    message = None
    if publishing and storage_full(usage):
        message = _storage_message(billing_url)
    elif reads_blocked(usage):
        message = _reads_message(usage["artifact_reads"], billing_url)
    if message is None:
        return None
    if billing_url is None:
        message += " Run `rvs art usage` for details."
    return message


def print_limit_hint(profile_name: str, account_ref: str, *, publishing: bool) -> None:
    """After a failed native run, say on stderr when a plan limit stopped it.

    Best effort: one quick request, and any failure, including an interrupt,
    prints nothing. The native tool's exit status is never changed.
    """
    from ..client import ApiClient

    try:
        # Session and request problems were already reported, or do not matter here.
        with output.err_console.capture():
            client = ApiClient.from_profile(profile_name)
            response = client.get_once(
                artifacts_path("usage"),
                params={"account_ref": account_ref},
                timeout=HINT_TIMEOUT_SECONDS,
            )
            hint = limit_hint(_checked(response.json()), publishing=publishing)
    except Exception, SystemExit, KeyboardInterrupt:
        return
    if hint:
        output.warn(hint)

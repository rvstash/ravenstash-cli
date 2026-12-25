"""`rvs net policy`: read, test, and apply a private network's access policy.

A network's access policy is one HuJSON document (JSON with comments and
trailing commas) in the policy grammar of Tailscale: ``grants``, ``acls``,
``groups``, ``tagOwners``, ``hosts``, ``tests``, and the rest. Private Networks
keeps a network's newest saved versions (and always the one in force); older ones are
deleted. Only Network Admins read and change it.

``test`` asks the server whether a file is a valid policy whose ``tests`` hold,
and saves nothing. ``apply`` shows which device pairs gain or lose access, asks,
and saves the file as the next version; the server refuses a document that is
not valid, and a change made from an older version than the one in force.
"""

import sys
from pathlib import Path  # noqa: TC003 - Typer resolves command annotations at runtime.
from typing import Any

import typer

from .. import output
from ..client import ApiError
from ..code.cli import CodeTyper, confirm, yes_option
from ..identity import COMMAND
from . import render
from .context import (
    account_option,
    context,
    json_option,
    label,
    network_option,
    network_path,
    profile_option,
    resolve_network,
    write,
)
from .errors import NOT_FOUND, CodeError, UsageError, net_command


app = CodeTyper(name="policy", help="Read, test, and apply a private network's access policy.")

POLICY_INVALID = "PolicyInvalid"
# How many access changes `apply` lists before it only counts them.
SHOWN_CHANGES = 20
FILE_HELP = 'The policy file (HuJSON); "-" reads standard input.'


def _file_argument() -> Any:
    return typer.Argument(..., metavar="FILE", help=FILE_HELP)


def _object(payload: Any, what: str) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"the Private Networks {what} is not an object")
    return payload


def _read(path: str) -> str:
    # Here, because its imports are many and only the commands that take a file need them.
    from ..code.discussion import read_text_file

    text = read_text_file(path, what="policy")
    if not text.strip():
        raise UsageError(f"The policy file {path} is empty.")
    return text


def _location(item: dict[str, Any]) -> str:
    line, column = item.get("line"), item.get("column")
    if isinstance(line, int) and line > 0:
        return (
            f"line {line}, column {column}: "
            if isinstance(column, int) and column
            else f"line {line}: "
        )
    return ""


def _problems(result: dict[str, Any]) -> list[str]:
    """One line per error and failed test of a check result."""
    lines = [
        f"{_location(item)}{item.get('message')}"
        for item in result.get("errors") or []
        if isinstance(item, dict)
    ]
    for item in result.get("failed_tests") or []:
        if not isinstance(item, dict):
            continue
        kind = "ssh test" if item.get("kind") == "ssh" else "test"
        index = item.get("index")
        number = f" {index + 1}" if isinstance(index, int) else ""
        user = f" as {item.get('user')}" if item.get("user") else ""
        lines.append(
            f"{_location(item)}{kind}{number}: {item.get('src')} -> "
            f"{item.get('dst')}{user}: expected {item.get('want')}, got {item.get('got')}"
        )
    more = (result.get("error_count") or 0) + (result.get("failed_test_count") or 0) - len(lines)
    if more > 0:
        lines.append(f"... and {more} more")
    return lines


def _print_lines(lines: list[str], prefix: str = "  ") -> None:
    for line in lines:
        output.err_console.print(f"{prefix}{output.plain(line)}", markup=False, highlight=False)


def _check_or_stop(result: dict[str, Any]) -> None:
    """Print a check result's warnings; stop with ``PolicyInvalid`` when it is not valid."""
    for warning in result.get("warnings") or []:
        output.warn(str(warning))
    if result.get("valid") is True:
        return
    errors = result.get("error_count") or 0
    failed = result.get("failed_test_count") or 0
    raise CodeError(
        f"The policy is not valid: {errors} error(s), {failed} failed test(s).",
        code=POLICY_INVALID,
        lines=_problems(result),
        hint=f"Fix the file and run `{COMMAND} net policy test FILE` again."
        if errors or failed
        else None,
        details={"error_count": errors, "failed_test_count": failed},
    )


def _device(item: Any) -> str:
    if not isinstance(item, dict):
        return str(item)
    name = item.get("name")
    return f"{name} ({item.get('ref')})" if name else str(item.get("ref"))


def _changes(preview: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    for change in preview.get("changes") or []:
        if not isinstance(change, dict):
            continue
        pair = f"{_device(change.get('src'))} -> {_device(change.get('dst'))}"
        if change.get("gained"):
            lines.append(f"+ {pair}: {', '.join(map(str, change['gained']))}")
        if change.get("lost"):
            lines.append(f"- {pair}: {', '.join(map(str, change['lost']))}")
    return lines


@app.command("get")
@net_command
def policy_get(
    network: str | None = network_option(),
    version: int | None = typer.Option(
        None, "--version", min=1, metavar="N", help="A saved version instead of the one in force."
    ),
    output_file: Path | None = typer.Option(
        None,
        "--output",
        "-o",
        metavar="FILE",
        help="Write the policy to FILE, not standard output.",
    ),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Print a network's access policy, as saved, with renamed Teams under their new names.

    The text goes to standard output alone, so redirecting it to a file keeps only
    the policy. A network keeps only its newest versions: an older --version is
    not found.
    """
    as_json = render.use_json(json_output)
    net = context(profile, account)
    network_ref = resolve_network(net, network, fetch=False)["ref"]
    path = (
        network_path(network_ref, "policy")
        if version is None
        else network_path(network_ref, "policy", "versions", str(version))
    )
    try:
        policy = _object(net.client.get(path).json(), "policy")
    except ApiError as exc:
        if version is None or exc.status_code != 404:
            raise
        raise CodeError(
            f"No policy version {version} in this network.",
            code=NOT_FOUND,
            http_status=404,
            hint=(
                "A network keeps only its newest policy versions; older ones are deleted. "
                f"`{COMMAND} net policy get` prints the version in force."
            ),
        ) from None
    text = policy.get("text")
    if not isinstance(text, str):
        raise ValueError("the Private Networks policy has no text")
    if output_file is not None:
        try:
            output_file.write_text(text, encoding="utf-8")
        except OSError as exc:
            raise UsageError(f"Could not write {output_file}: {exc}") from None
    if as_json:
        render.print_json(policy)
        return
    summary = f"Policy version {policy.get('version')}"
    author = render.person_name(policy.get("author"))
    if author:
        summary += f" by {author}"
    if policy.get("message"):
        summary += f": {policy['message']}"
    if output_file is not None:
        output.note(f"{summary}. Wrote it to {output_file}.")
        return
    output.note(f"{summary}.")
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    sys.stdout.flush()


@app.command("test")
@net_command
def policy_test(
    file: str = _file_argument(),
    network: str | None = network_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Check a policy file against a network without saving it.

    The server checks the grammar, the names (people, Teams, groups, tags), and
    runs the file's `tests` and `sshTests` against the network's people. Exit
    status 1 when the policy is not valid.
    """
    as_json = render.use_json(json_output)
    text = _read(file)
    net = context(profile, account)
    network_ref = resolve_network(net, network, fetch=False)["ref"]
    result = _object(
        net.client.post(
            network_path(network_ref, "policy", "validate"), json={"text": text}, idempotent=True
        ).json(),
        "policy check",
    )
    if as_json:
        render.print_json(result)
    _check_or_stop(result)
    if not as_json:
        output.success(f"The policy is valid; {result.get('tests_run', 0)} test(s) passed.")


@app.command("apply")
@net_command
def policy_apply(
    file: str = _file_argument(),
    network: str | None = network_option(),
    message: str | None = typer.Option(
        None,
        "--message",
        "-m",
        metavar="TEXT",
        help="Why the policy changes, kept with the version.",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show which device pairs gain or lose access; save nothing."
    ),
    yes: bool = yes_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
    json_output: bool = json_option(),
) -> None:
    """Save a policy file as the network's next policy version.

    Shows which device pairs gain or lose access first, and asks. The server
    saves only a valid policy whose tests hold, and refuses the change when
    someone saved another version since the preview.
    """
    as_json = render.use_json(json_output)
    text = _read(file)
    net = context(profile, account)
    target = resolve_network(net, network, fetch=False)
    network_ref = target["ref"]
    preview = _object(
        net.client.post(
            network_path(network_ref, "policy", "preview"), json={"text": text}, idempotent=True
        ).json(),
        "policy preview",
    )
    if as_json and dry_run:
        render.print_json(preview)
    _check_or_stop(preview)
    base = preview.get("base_version")
    if not isinstance(base, int):
        raise ValueError("the Private Networks policy preview has no base version")
    if not as_json:
        gained, lost = preview.get("pairs_gained", 0), preview.get("pairs_lost", 0)
        if not gained and not lost:
            output.note(f"Against version {base}, no device pair gains or loses access.")
        else:
            output.note(
                f"Against version {base}: {gained} device pair(s) gain access, {lost} lose access."
            )
        if preview.get("incomplete"):
            output.warn("Only a part of the devices was compared; more may gain or lose access.")
        changes = _changes(preview)
        _print_lines(changes[:SHOWN_CHANGES])
        if len(changes) > SHOWN_CHANGES or preview.get("truncated"):
            _print_lines(["... and more; `--dry-run --json` lists the changes."])
    if dry_run:
        if not as_json:
            output.note("Dry run: nothing was saved.")
        return
    confirm(
        f"Save this policy as the next version of {label(target)}?",
        yes=yes,
        what="Applying a policy",
    )
    body: dict[str, Any] = {"text": text, "expected_version": base}
    if message is not None:
        body["message"] = message
    saved = _object(write(net, "PUT", network_path(network_ref, "policy"), body), "policy")
    if as_json:
        render.print_json(saved)
        return
    if saved.get("version") == base:
        output.note(f"The policy is unchanged; version {base} stays in force.")
        return
    output.success(f"Saved policy version {saved.get('version')} of {label(target)}.")


__all__ = ["app"]

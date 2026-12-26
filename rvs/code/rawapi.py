"""`rvs code api PATH`: raw requests to the Ravenstash API, as `gh api` sends GitHub's.

A relative PATH is below ``/v0/code/`` (``repositories/{repo}/pulls``); a PATH
that starts with ``/v0/`` is used as it is, except Secrets routes, which keep
their own client and output rules. ``{repo}`` in PATH and in ``-F`` values
becomes the ``cr_...`` reference of the Git repository of ``-R`` or of the
current checkout. The request is signed with the profile's session, refreshed
as for every other command; ``-H`` cannot replace the credential and nothing
prints it. Routes that answer with credentials (``mint-token`` and sign-in
routes) are refused, and so is setting a secret of CI: a field would put its
value on the command line.

Fields, as in gh: ``-f key=value`` adds a string, ``-F key=value`` a typed
value (``true``, ``false``, ``null``, integers, ``@FILE`` or ``@-`` for the
text of a file or standard input). ``key[sub]=value`` nests objects and
``key[]=value`` appends to an array (``key[]`` alone is an empty array). Fields
make the request a POST unless ``-X`` names the method; they go to the query
string of a GET and when ``--input`` gives the body. ``--paginate`` follows the
``next_cursor`` of a listing with its ``cursor`` parameter and prints each
page.

The response body prints exactly as received when stdout is not a terminal;
in a terminal, JSON is indented and control characters are replaced. ``--jq``
filters JSON as ``--jq`` does elsewhere. A status outside 200-299 (a 304 too,
as with ``gh api``) prints the body and then fails as other commands fail on
that answer (exit 1).
"""

import json
import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, unquote

import typer

from .. import config as cfg_mod
from .. import output
from ..api import (
    API_VERSION,
    CODE_PRODUCT,
    api_url,
    is_ci_secret_path,
    is_mint_token_path,
    is_secrets_path,
)
from ..identity import COMMAND
from . import jqfilter
from .cli import account_option, profile_option, repo_option
from .client import code_client
from .errors import INVALID_RESPONSE, CodeError, UsageError, code_command
from .selectors import select_repository


REPO_PLACEHOLDER = "{repo}"
_METHOD = re.compile(r"^[A-Za-z]+$")
_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_FIELD_KEY = re.compile(r"^(?P<name>[^\[\]]+)(?P<rest>(?:\[[^\[\]]*\])*)$")
_SUBKEY = re.compile(r"\[([^\[\]]*)\]")
_INTEGER = re.compile(r"^-?[0-9]+$")
_VERSION = re.compile(r"^v[0-9]+(?:(?:alpha|beta)[0-9]*)?$")
# Sign-in, session refresh, and CI exchange answer with credentials.
_AUTH_ROUTES = f"/{API_VERSION}/platform/auth/"
_EMPTY_ARRAY = object()


# ── Path ─────────────────────────────────────────────────────────────────────


def api_path(path: str) -> tuple[str, list[tuple[str, str]]]:
    """The absolute API path of *path* and the parameters of its query string."""
    route, _, query = path.partition("?")
    if "#" in route:
        # The rest would not be sent, so the checks below would see another path than the server.
        raise UsageError(f'Invalid API path "{path}": it cannot contain "#"; write %23.')
    stripped = route.lstrip("/")
    first = stripped.split("/", 1)[0]
    if _VERSION.match(first) and first != API_VERSION:
        raise UsageError(f'Invalid API path "{path}": this {COMMAND} uses /{API_VERSION}/ routes.')
    if first == API_VERSION:
        absolute = f"/{stripped}"
    else:
        absolute = f"/{API_VERSION}/{CODE_PRODUCT}/{stripped}"
    # The server decodes the path, so the checks below see it decoded too.
    decoded = unquote(absolute)
    if any(part in {".", ".."} for part in decoded.split("/")):
        raise UsageError(f'Invalid API path "{path}": it cannot contain "." or ".." segments.')
    try:
        api_url("https://api.invalid", absolute)
    except ValueError:
        raise UsageError(
            f'Invalid API path "{path}": pass a path below /{API_VERSION}/{CODE_PRODUCT}/, '
            f"such as repositories/{REPO_PLACEHOLDER}/pulls, or a whole /{API_VERSION}/... path."
        ) from None
    if is_secrets_path(absolute) or is_secrets_path(decoded):
        raise UsageError(
            f"`{COMMAND} code api` does not call Secrets routes.",
            hint=f"Use `{COMMAND} secrets`.",
        )
    if is_mint_token_path(decoded) or decoded.startswith(_AUTH_ROUTES):
        raise UsageError(
            f"`{COMMAND} code api` does not call routes that issue credentials.",
            hint=(
                f"git gets its Git tokens from the credential helper; `{COMMAND} auth login` "
                "signs in."
            ),
        )
    return absolute, parse_qsl(query, keep_blank_values=True)


def refuse_secret_value(verb: str, absolute: str) -> None:
    """Refuse the write that carries the value of a CI secret, whatever its body came from."""
    if verb in {"PUT", "POST", "PATCH"} and is_ci_secret_path(unquote(absolute)):
        raise UsageError(
            f"`{COMMAND} code api` does not send the values of secrets.",
            hint=(
                f"Use `{COMMAND} ci secret set`, which reads the value from a hidden prompt, "
                "standard input, or a file."
            ),
        )


# ── Fields ───────────────────────────────────────────────────────────────────


def _read_value_file(name: str) -> str:
    if name == "-":
        return sys.stdin.read()
    try:
        return Path(name).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise UsageError(f"Could not read the field file {name}: {exc}") from None


def _typed(value: str, repository_ref: str | None) -> Any:
    if value.startswith("@"):
        return _read_value_file(value[1:])
    if repository_ref is not None:
        value = value.replace(REPO_PLACEHOLDER, repository_ref)
    if value in {"true", "false"}:
        return value == "true"
    if value == "null":
        return None
    if _INTEGER.match(value):
        return int(value)
    return value


def _query_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def parse_fields(
    raw_fields: list[str], typed_fields: list[str], repository_ref: str | None
) -> list[tuple[str, Any]]:
    """The ``(key, value)`` pairs of ``-f`` and ``-F``, in that order, as gh reads them."""
    pairs: list[tuple[str, Any]] = []
    for option, items, typed in (("-f", raw_fields, False), ("-F", typed_fields, True)):
        for item in items:
            key, separator, value = item.partition("=")
            if not separator:
                if key.endswith("[]") and _FIELD_KEY.match(key):
                    pairs.append((key, _EMPTY_ARRAY))
                    continue
                raise UsageError(
                    f'Invalid value "{item}" for {option}: use KEY=VALUE '
                    "(or KEY[] alone for an empty array)."
                )
            if not _FIELD_KEY.match(key):
                raise UsageError(f'Invalid field name "{key}" for {option}.')
            pairs.append((key, _typed(value, repository_ref) if typed else value))
    return pairs


def json_body(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """The JSON object of *pairs*: ``key[sub]`` nests an object, ``key[]`` appends."""
    body: dict[str, Any] = {}
    for key, value in pairs:
        match = _FIELD_KEY.match(key)
        assert match is not None
        parts = [match.group("name"), *_SUBKEY.findall(match.group("rest"))]
        if "" in parts[:-1]:
            raise UsageError(f'Invalid field name "{key}": "[]" can only end a name.')
        target = body
        for part in parts[:-2] if parts[-1] == "" else parts[:-1]:
            child = target.setdefault(part, {})
            if not isinstance(child, dict):
                raise UsageError(f'Field "{key}" conflicts with another field.')
            target = child
        if parts[-1] == "":
            name = parts[-2]
            items = target.setdefault(name, [])
            if not isinstance(items, list):
                raise UsageError(f'Field "{key}" conflicts with another field.')
            if value is not _EMPTY_ARRAY:
                items.append(value)
            continue
        if parts[-1] in target:
            raise UsageError(f'Field "{key}" is given twice.')
        target[parts[-1]] = value
    return body


def query_parameters(pairs: list[tuple[str, Any]]) -> list[tuple[str, str]]:
    """*pairs* as query parameters, keys as written (an empty array adds nothing)."""
    return [(key, _query_text(value)) for key, value in pairs if value is not _EMPTY_ARRAY]


def parse_headers(items: list[str]) -> list[tuple[str, str]]:
    """``-H 'Name: value'`` headers; the credential header is rvs's own."""
    headers: list[tuple[str, str]] = []
    for item in items:
        name, separator, value = item.partition(":")
        name, value = name.strip(), value.strip()
        if not separator or not _HEADER_NAME.match(name) or any(c in value for c in "\r\n"):
            raise UsageError(f'Invalid value "{item}" for -H: use "NAME: VALUE".')
        if name.casefold() == "authorization":
            raise UsageError(f"-H cannot set Authorization: {COMMAND} signs every request itself.")
        headers.append((name, value))
    return headers


# ── Output ───────────────────────────────────────────────────────────────────


def _terminal() -> bool:
    return bool(getattr(sys.stdout, "isatty", lambda: False)())


def _write(text: str) -> None:
    sys.stdout.write(text)
    sys.stdout.flush()


def _write_bytes(data: bytes) -> None:
    sys.stdout.flush()
    buffer = getattr(sys.stdout, "buffer", None)
    if buffer is None:
        sys.stdout.write(data.decode("utf-8", errors="replace"))
    else:
        buffer.write(data)
        buffer.flush()


def _is_json(response: Any) -> bool:
    media_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    return media_type == "application/json" or media_type.endswith("+json")


def print_head(response: Any) -> None:
    """The status line and the response headers, then an empty line (``-i``)."""
    lines = [f"{response.http_version} {response.status_code} {response.reason_phrase}"]
    encoding = response.headers.encoding
    lines += [
        f"{name.decode(encoding)}: {value.decode(encoding)}" for name, value in response.headers.raw
    ]
    text = "\n".join(lines) + "\n\n"
    _write(output.plain(text) if _terminal() else text)


def print_body(response: Any, program: Any) -> None:
    """The body: filtered with *program*, indented JSON in a terminal, else as received."""
    if program is not None and response.is_success:
        if not response.content:
            return
        try:
            data = response.json()
        except ValueError:
            raise CodeError("jq: the response is not JSON.", code=jqfilter.JQ_FAILED) from None
        jqfilter.print_results(program, data)
        return
    content = response.content
    if not content:
        return
    if not _terminal():
        _write_bytes(content if content.endswith(b"\n") else content + b"\n")
        return
    text = response.text
    if _is_json(response):
        try:
            text = json.dumps(response.json(), indent=2, ensure_ascii=False)
        except ValueError:
            pass
    _write(output.plain(text.rstrip("\n")) + "\n")


# ── Command ──────────────────────────────────────────────────────────────────


def _next_cursor(response: Any) -> str | None:
    try:
        data = response.json()
    except ValueError:
        return None
    cursor = data.get("next_cursor") if isinstance(data, dict) else None
    if cursor is not None and not isinstance(cursor, str):
        raise CodeError(
            "Ravenstash returned an unexpected answer: next_cursor is not a string.",
            code=INVALID_RESPONSE,
        )
    return cursor or None


@code_command
def api(
    path: str = typer.Argument(
        ...,
        metavar="PATH",
        help=(
            "API path below /v0/code/, such as repositories/{repo}/pulls, or a whole "
            "/v0/... path. {repo} is the Git repository's cr_... reference."
        ),
    ),
    method: str | None = typer.Option(
        None,
        "--method",
        "-X",
        help="The HTTP method for the request. Default: GET, or POST with fields or --input.",
    ),
    raw_fields: list[str] | None = typer.Option(
        None, "--raw-field", "-f", metavar="KEY=VALUE", help="Add a string parameter."
    ),
    typed_fields: list[str] | None = typer.Option(
        None,
        "--field",
        "-F",
        metavar="KEY=VALUE",
        help=(
            "Add a typed parameter: true, false, null, and integers are JSON values, "
            "@FILE reads a file (@- standard input), and {repo} is replaced."
        ),
    ),
    input_file: str | None = typer.Option(
        None,
        "--input",
        metavar="FILE",
        help="The file to use as the request body (- for standard input).",
    ),
    header: list[str] | None = typer.Option(
        None, "--header", "-H", metavar="NAME:VALUE", help="Add an HTTP request header."
    ),
    paginate: bool = typer.Option(
        False, "--paginate", help="Make additional requests to fetch every page of a listing."
    ),
    jq_expression: str | None = typer.Option(
        None,
        "--jq",
        "-q",
        metavar="EXPRESSION",
        help="Filter the JSON response using a jq expression.",
    ),
    include: bool = typer.Option(
        False,
        "--include",
        "-i",
        help="Include the HTTP response status line and headers in the output.",
    ),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Make an authenticated request to the Ravenstash API and print the response."""
    raw_fields, typed_fields = raw_fields or [], typed_fields or []
    if method is not None and not _METHOD.match(method):
        raise UsageError(f'Invalid value "{method}" for --method: use an HTTP method, such as GET.')
    verb = (
        method.upper()
        if method
        else ("POST" if raw_fields or typed_fields or input_file else "GET")
    )
    if paginate and (verb != "GET" or input_file is not None):
        raise UsageError("--paginate works only with GET requests without --input.")
    headers = parse_headers(header or [])
    program = jqfilter.compile_expression(jq_expression) if jq_expression is not None else None
    absolute, query = api_path(path)
    refuse_secret_value(verb, absolute)

    profile_name = profile or cfg_mod.current_profile_name()
    needs_repository = REPO_PLACEHOLDER in path or any(
        REPO_PLACEHOLDER in item for item in typed_fields
    )
    if needs_repository:
        context = select_repository(repo, account=account, profile=profile_name)
        client, repository_ref = context.client, context.ref
        absolute, query = api_path(path.replace(REPO_PLACEHOLDER, repository_ref))
    else:
        client, repository_ref = code_client(profile_name), None
    pairs = parse_fields(raw_fields, typed_fields, repository_ref)

    content: bytes | None = None
    if input_file is not None:
        content = _read_input(input_file)
        query += query_parameters(pairs)
    elif verb in {"GET", "HEAD"}:
        query += query_parameters(pairs)
    elif pairs:
        content = json.dumps(json_body(pairs), ensure_ascii=False).encode("utf-8")
    if content is not None and not any(name.casefold() == "content-type" for name, _ in headers):
        headers.append(("Content-Type", "application/json"))

    seen: set[str] = set()
    cursor: str | None = None
    while True:
        page_query = query
        if cursor is not None:
            page_query = [(key, value) for key, value in query if key != "cursor"]
            page_query.append(("cursor", cursor))
        response = client.raw(verb, absolute, params=page_query, content=content, headers=headers)
        if include:
            print_head(response)
        print_body(response, program)
        client.raise_for_error(response)
        if not paginate:
            return
        cursor = _next_cursor(response)
        if cursor is None:
            return
        if cursor in seen:
            raise CodeError(
                "Ravenstash returned an unexpected answer: a listing repeated a cursor.",
                code=INVALID_RESPONSE,
            )
        seen.add(cursor)


def _read_input(name: str) -> bytes:
    if name == "-":
        return sys.stdin.buffer.read()
    try:
        return Path(name).read_bytes()
    except OSError as exc:
        raise UsageError(f"Could not read the input file {name}: {exc}") from None

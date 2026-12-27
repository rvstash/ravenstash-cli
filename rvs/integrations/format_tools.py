"""The package managers of the optional formats: Cargo, .NET, Go, and Composer.

`detect.py` asks these handlers only about formats in use on this machine (see
`session.formats_in_use`), so nobody else is sent to a wrapper that has no target.
"""

import re
from typing import TYPE_CHECKING

from .detect import (
    _NO_WRAPPER_NOTE,
    COMMAND,
    _truthy,
    basename,
    is_static,
    subcommand_index,
)


if TYPE_CHECKING:
    from collections.abc import Callable, Collection

    from .detect import Invocation, _Context


# ── Cargo ─────────────────────────────────────────────────────────────────────

_CARGO_VALUE_OPTIONS = frozenset({"--color", "--config", "-Z", "-C"})
_CARGO_FETCHES = frozenset(
    {"add", "bench", "build", "b", "check", "c", "clippy", "doc", "d", "fetch", "fix"}
    | {"generate-lockfile", "install", "metadata", "nextest", "package", "remove", "rm"}
    | {"run", "r", "rustc", "rustdoc", "test", "t", "tree", "update", "vendor"}
)
_CARGO_RUNS = frozenset({"bench", "nextest", "run", "r", "test", "t"})
# `--frozen` is `--locked` and `--offline`.
_CARGO_NO_FETCH = frozenset({"--offline", "--frozen", "--no-deps"})


def _before_separator(context: _Context) -> list[str]:
    texts = [word.text for word in context.args]
    return texts[: texts.index("--")] if "--" in texts else texts


def _cargo(context: _Context) -> Invocation | None:
    args = context.args
    # `cargo +nightly build` chooses the toolchain before anything else.
    start = 1 if args and args[0].text.startswith("+") else 0
    sub = subcommand_index(args[start:], _CARGO_VALUE_OPTIONS)
    if sub is None or args[start + sub].text not in _CARGO_FETCHES:
        return None
    options = _before_separator(context)
    name = args[start + sub].text
    offline = _CARGO_NO_FETCH if name == "metadata" else _CARGO_NO_FETCH - {"--no-deps"}
    if offline.intersection(options) or _truthy(context.env.get("CARGO_NET_OFFLINE", "")):
        return None
    return context.redirect(
        "cargo", [COMMAND, "cargo", *context.raw_args()], runs_code=name in _CARGO_RUNS
    )


# ── .NET ──────────────────────────────────────────────────────────────────────

_DOTNET_RESTORES = frozenset({"build", "pack", "publish", "restore", "run", "test", "watch"})
_DOTNET_RUNS = frozenset({"run", "test", "watch"})
_DOTNET_NO_RESTORE = frozenset({"--no-restore", "--no-build"})
_DOTNET_TOOL_INSTALLS = frozenset({"install", "restore", "update"})


def _dotnet(context: _Context) -> Invocation | None:
    args = context.args
    sub = subcommand_index(args, frozenset())
    if sub is None:
        return None
    name = args[sub].text
    words = [word.text for word in args[sub + 1 :] if not word.text.startswith("-")]
    if name in _DOTNET_RESTORES:
        if _DOTNET_NO_RESTORE.intersection(_before_separator(context)):
            return None
    elif not (
        # `dotnet add [PROJECT] package NAME`, and `dotnet package add NAME` since .NET 10.
        (name == "add" and "package" in words[:2])
        or (name == "package" and words[:1] in (["add"], ["update"]))
        or (name == "tool" and words[:1] and words[0] in _DOTNET_TOOL_INSTALLS)
    ):
        return None
    return context.redirect(
        "dotnet", [COMMAND, "dotnet", *context.raw_args()], runs_code=name in _DOTNET_RUNS
    )


def _nuget(context: _Context) -> Invocation | None:
    sub = subcommand_index(context.args, frozenset())
    if sub is None or context.args[sub].text not in {"install", "restore", "update"}:
        return None
    return context.advise("nuget", _NO_WRAPPER_NOTE.format(tool="nuget"))


# ── Go ────────────────────────────────────────────────────────────────────────

_GO_VALUE_OPTIONS = frozenset({"-C"})
_GO_FETCHES = frozenset({"build", "generate", "get", "install", "list", "run", "test", "vet"})
_GO_MOD_FETCHES = frozenset({"download", "graph", "tidy", "vendor", "verify", "why"})
_GO_RUNS = frozenset({"generate", "run", "test"})
_GO_VENDORED = re.compile(r"(^|\s)--?mod[= ]vendor(\s|$)")


def _go(context: _Context) -> Invocation | None:
    args = context.args
    sub = subcommand_index(args, _GO_VALUE_OPTIONS)
    if sub is None:
        return None
    name = args[sub].text
    if name in {"mod", "work"}:
        second = subcommand_index(args[sub + 1 :], _GO_VALUE_OPTIONS)
        action = args[sub + 1 + second].text if second is not None else None
        if action not in (_GO_MOD_FETCHES if name == "mod" else {"sync", "vendor"}):
            return None
    elif name not in _GO_FETCHES:
        return None
    options = f"{context.env.get('GOFLAGS', '')} {' '.join(word.text for word in args)}"
    if _GO_VENDORED.search(options) or context.env.get("GOPROXY", "").strip() == "off":
        return None
    return context.redirect("go", [COMMAND, "go", *context.raw_args()], runs_code=name in _GO_RUNS)


# ── Composer ──────────────────────────────────────────────────────────────────

_COMPOSER_VALUE_OPTIONS = frozenset({"-d", "--working-dir"})
_COMPOSER_INSTALLS = frozenset(
    {"create-project", "install", "i", "reinstall", "remove", "rm", "uninstall", "require", "r"}
    | {"update", "u", "upgrade"}
)
_PHP_VALUE_OPTIONS = frozenset({"-c", "-d"})
_COMPOSER_FILE_NOTE = (
    "`rvs composer` runs the Composer on PATH, not this file. If that Composer is acceptable, "
    "run `{suggestion}` so packages are fetched through the user's Ravenstash repository or "
    "mirror; otherwise this install is not rerouted."
)


def _composer_installs(context: _Context, start: int = 0) -> bool:
    args = context.args[start:]
    sub = subcommand_index(args, _COMPOSER_VALUE_OPTIONS)
    if sub is not None and args[sub].text == "global":
        # `composer global require` is `composer require` in the user's directory.
        args = args[sub + 1 :]
        sub = subcommand_index(args, _COMPOSER_VALUE_OPTIONS)
    if sub is None or args[sub].text not in _COMPOSER_INSTALLS:
        return False
    return not _truthy(context.env.get("COMPOSER_DISABLE_NETWORK", ""))


def _composer(context: _Context) -> Invocation | None:
    if not _composer_installs(context):
        return None
    return context.redirect("composer", [COMMAND, "composer", *context.raw_args()])


def _advise_composer_file(context: _Context, start: int) -> Invocation | None:
    if not _composer_installs(context, start):
        return None
    suggestion = context.suggest([COMMAND, "composer", *context.raw_args(start)])
    return context.advise("composer", _COMPOSER_FILE_NOTE.format(suggestion=suggestion), suggestion)


def _composer_phar(context: _Context) -> Invocation | None:
    return _advise_composer_file(context, 0)


def _php(context: _Context) -> Invocation | None:
    """`php composer.phar install` and `php /usr/local/bin/composer install`."""
    script = subcommand_index(context.args, _PHP_VALUE_OPTIONS)
    if script is None or not is_static(context.args[script]):
        return None
    if basename(context.args[script].text) not in {"composer", "composer.phar"}:
        return None
    return _advise_composer_file(context, script + 1)


# ── lookup ────────────────────────────────────────────────────────────────────

_HANDLERS: dict[str, tuple[str, Callable[[_Context], Invocation | None]]] = {
    "cargo": ("cargo", _cargo),
    "dotnet": ("nuget", _dotnet),
    "nuget": ("nuget", _nuget),
    "go": ("go", _go),
    "composer": ("composer", _composer),
    "composer.phar": ("composer", _composer_phar),
    "php": ("composer", _php),
}
# `go` alone is a common word; the others hardly are.
_KEYWORDS = {
    "cargo": r"cargo",
    "nuget": r"dotnet|nuget",
    "go": rf"go(?=\s+(?:{'|'.join(sorted(_GO_FETCHES))}|mod|work)\b)",
    "composer": r"composer",
}
LABELS = {"cargo": "Cargo", "nuget": "NuGet", "go": "Go", "composer": "Composer"}
COMMANDS = {"cargo": "cargo", "nuget": "dotnet", "go": "go", "composer": "composer"}


def handler(name: str, formats: Collection[str]) -> Callable[[_Context], Invocation | None] | None:
    """Return what detects the program *name*, when its format is one of *formats*."""
    kind, found = _HANDLERS.get(name, (None, None))
    return found if kind in formats else None


def has_keyword(text: str, formats: Collection[str] = tuple(_KEYWORDS)) -> bool:
    """Whether *text* names a package manager of one of *formats*."""
    names = "|".join(_KEYWORDS[kind] for kind in _KEYWORDS if kind in formats)
    return bool(names) and re.search(rf"(?<![\w.-])(?:{names})(?![\w-])", text) is not None

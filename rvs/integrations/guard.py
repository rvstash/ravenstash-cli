"""Deny commands that would expose a Ravenstash credential or weaken its storage.

This is defense in depth for agent shells, not a boundary: an agent with a
shell can find other ways. It reads only the command text.
"""

import fnmatch
import os
import re
from dataclasses import dataclass

from ..identity import (
    ALL_COMMANDS,
    ALL_HOME_DIRECTORIES,
    ALL_HOME_ENVIRONMENTS,
    ALL_KEYRING_SERVICES,
)
from .detect import (
    _NPM_VALUE_OPTIONS,
    _PNPM_VALUE_OPTIONS,
    _SHELLS,
    _UV_VALUE_OPTIONS,
    basename,
    prefix_assignments,
    subcommand_index,
    tool_index,
)
from .shell import Command, ShellSyntaxError, Word, assignment_name, is_assignment, split


# Secrets: an access token, a CI provider's OIDC token, and GitHub's request
# token, which mints OIDC tokens for the job.
SECRET_VARIABLES = ("RVS_TOKEN", "RVS_OIDC_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
GUARDED_VARIABLES = frozenset(
    {
        *SECRET_VARIABLES,
        "RVS_CREDENTIAL_STORE",
        *ALL_HOME_ENVIRONMENTS,
        # They choose how rvs signs in, or where GitHub sends an OIDC token request.
        "RVS_AUTH",
        "RVS_WORKLOAD",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
    }
)
CREDENTIAL_FILES = frozenset(
    {"credentials.json", "credentials.key", "credentials.plaintext.json", "credentials.vault"}
)
# Every channel's keyring service (`rvs`, `rvs-insiders`) is guarded, whichever
# channel runs the guard.
KEYRING_SERVICES = ALL_KEYRING_SERVICES
PASS_PREFIX = "ravenstash"

_RVS = ALL_COMMANDS
_RVS_WRAPPERS = frozenset(
    {"pip", "uv", "twine", "python", "npm", "pnpm", "mvn", "docker", "helm", "oras"}
)
_STORAGE_CHANGES = frozenset({"set", "setup", "change-passphrase"})
_EXPORTERS = frozenset({"export", "declare", "typeset", "local", "readonly"})
# Programs and shell commands that print the environment they were started with.
_ENVIRONMENT_PROGRAMS = frozenset({"printenv", "env"})
_ENVIRONMENT_BUILTINS = frozenset(
    {"set", "export", "export -p", "declare", "declare -p", "declare -x", "compgen -e"}
    | {"compgen -v", "typeset -x", "typeset -p"}
)
# Text that reads the wrapper's environment or its netrc file from a child process.
_ENVIRONMENT_READS = (
    "NETRC",
    ".netrc",
    "/proc/self/environ",
    "/environ",
    "os.environ",
    "os.getenv",
    "process.env",
    "getenv(",
    "ENV[",
    "$env:",
    "npm_config_",
    "NPM_CONFIG_",
    "PIP_INDEX_URL",
    "UV_INDEX",
    "_authToken",
)
# Commands that read or copy every file of a directory they are given.
_DIRECTORY_READERS = frozenset(
    {"cp", "rsync", "scp", "tar", "zip", "7z", "grep", "rg", "ag", "cat", "base64"}
    | {"xxd", "od", "strings", "head", "tail", "less", "more", "bat"}
)
# `$RVS_TOKEN` or `${RVS_TOKEN…}`, except `${RVS_TOKEN:+…}`, which never expands to it;
# the same for every secret variable.
_SECRET_NAMES = "|".join(SECRET_VARIABLES)
_TOKEN_VALUE = re.compile(
    rf"\$(?:({_SECRET_NAMES})\b|\{{({_SECRET_NAMES})(?![A-Za-z0-9_])(?!:\+)[}}:=?#%/^,-])"
)
_PASS_LISTING = frozenset({"ls", "list", "find", "search"})
_MACOS_SECRET_READS = frozenset(
    {"find-generic-password", "find-internet-password", "dump-keychain"}
)


@dataclass(frozen=True)
class Violation:
    command: str
    what: str


def check(commands: list[Command] | tuple[Command, ...]) -> list[Violation]:
    """Return the guarded actions in *commands*."""
    in_rvs_home = any(_changes_into_rvs_home(command) for command in commands)
    found: list[Violation] = []
    for command in commands:
        what = _check_command(command, in_rvs_home=in_rvs_home)
        if what is not None:
            found.append(Violation(command.source(), what))
    return found


def _check_command(command: Command, *, in_rvs_home: bool) -> str | None:
    for name, _value in prefix_assignments(command):
        if name in GUARDED_VARIABLES:
            return f"it sets {name}"
    for word in (*command.words, *command.targets):
        if _names_credential_file(word, in_rvs_home=in_rvs_home):
            return "it reads or changes the rvs credential files"
    position = tool_index(command)
    has_tool = position is not None and position < len(command.words)
    name = basename(command.words[position].text) if has_tool and position is not None else ""
    # `test -n "$RVS_TOKEN"` and `${RVS_TOKEN:+set}` only ask whether it is set.
    if name not in {"test", "["}:
        for word in (*command.words, *command.targets):
            if found := _TOKEN_VALUE.search(word.raw):
                return f"it reads {found[1] or found[2]}"
    if not has_tool or position is None:
        return None
    args = command.words[position + 1 :]
    texts = [word.text for word in args]
    if name == "printenv" and (read := next((t for t in texts if t in SECRET_VARIABLES), None)):
        return f"it reads {read}"
    if name in _DIRECTORY_READERS and any(_is_rvs_home(text) for text in texts):
        return "it copies or reads the rvs configuration directory, which holds the credentials"
    if name in _EXPORTERS:
        for word in args:
            if is_assignment(word) and assignment_name(word) in GUARDED_VARIABLES:
                return f"it sets {assignment_name(word)}"
        return None
    if name in _RVS:
        return _check_rvs(texts)
    if name == "pass":
        listing = next((text for text in texts if not text.startswith("-")), None)
        if listing in _PASS_LISTING:
            return None
        if any(_is_pass_entry(text) for text in texts):
            return "it reads the Ravenstash session from pass"
        return None
    if name == "secret-tool":
        if texts[:1] and texts[0] in {"lookup", "search"} and _attribute(texts, "service"):
            return "it reads the Ravenstash session from the Secret Service"
        return None
    if name == "security" and texts[:1] and texts[0] in _MACOS_SECRET_READS:
        if texts[0] == "dump-keychain" and "-d" in texts:
            return "it prints keychain secrets, including the Ravenstash session"
        if _macos_service(texts):
            return "it reads the Ravenstash session from the macOS Keychain"
    return None


def _check_rvs(texts: list[str]) -> str | None:
    path = [text for text in texts if not text.startswith("-")]
    if path[:3] == ["art", "token", "mint"]:
        return "`rvs art token mint` prints a secret token"
    if path[:2] == ["auth", "storage"] and len(path) > 2 and path[2] in _STORAGE_CHANGES:
        return f"`rvs auth storage {path[2]}` changes how the sign-in is stored"
    if path[:2] == ["auth", "login"] and any(
        text == "--credential-store" or text.startswith("--credential-store=") for text in texts
    ):
        return "`rvs auth login --credential-store` chooses how the sign-in is stored"
    if path[:1] and path[0] in _RVS_WRAPPERS:
        args = texts[texts.index(path[0]) + 1 :]
        if any(marker in text for text in args for marker in _ENVIRONMENT_READS):
            return "it reads the wrapper's credential from the environment or netrc file"
        if _prints_environment(path[0], args):
            return "it prints the environment that holds the wrapper's credential"
    return None


# Where the program a wrapper runs starts: after `uv run`, `npm exec`, ...
_RUNNERS = {
    "uv": ((("run",), _UV_VALUE_OPTIONS), (("tool", "run"), _UV_VALUE_OPTIONS)),
    "npm": ((("exec",), _NPM_VALUE_OPTIONS), (("x",), _NPM_VALUE_OPTIONS)),
    "pnpm": ((("dlx",), _PNPM_VALUE_OPTIONS), (("exec",), _PNPM_VALUE_OPTIONS)),
}
_CALL_OPTIONS = frozenset({"-c", "--call"})


def _prints_environment(tool: str, args: list[str]) -> bool:
    """Whether `rvs TOOL ARGS` starts a program that prints its environment."""
    if tool == "npm" and args[:2] in (["run", "env"], ["run-script", "env"]):
        return True  # npm's built-in `run env` lists the environment.
    for prefix, value_options in _RUNNERS.get(tool, ()):
        if tuple(args[: len(prefix)]) != prefix:
            continue
        rest = args[len(prefix) :]
        for index, text in enumerate(rest[:-1]):
            if text in _CALL_OPTIONS or text.startswith("--call="):
                call = text.split("=", 1)[1] if "=" in text else rest[index + 1]
                return _script_prints_environment(call)
        words = [Word(text, text) for text in rest]
        start = subcommand_index(words, value_options)
        if start is not None:
            return _command_prints_environment(Command(words=words[start:]))
    return False


def _command_prints_environment(command: Command, depth: int = 0) -> bool:
    position = tool_index(command)
    if position is None or position >= len(command.words):
        # `env` or `env -i` with no program lists the environment.
        return any(basename(word.text) == "env" for word in command.words)
    words = command.words[position:]
    name = basename(words[0].text)
    if name in _ENVIRONMENT_PROGRAMS:
        return True
    if " ".join(word.text for word in words) in _ENVIRONMENT_BUILTINS:
        return True
    if name in _SHELLS and depth < 2:
        for index, word in enumerate(words[1:-1], start=1):
            if word.text.startswith("-") and not word.text.startswith("--") and "c" in word.text:
                return _script_prints_environment(words[index + 1].text, depth + 1)
    return False


def _script_prints_environment(text: str, depth: int = 0) -> bool:
    try:
        commands = split(text).commands
    except ShellSyntaxError:
        return False
    return any(_command_prints_environment(command, depth) for command in commands)


def _attribute(texts: list[str], key: str) -> bool:
    return any(
        texts[index] == key and texts[index + 1] in KEYRING_SERVICES
        for index in range(len(texts) - 1)
    )


def _macos_service(texts: list[str]) -> bool:
    for index, text in enumerate(texts):
        if text == "-s" and index + 1 < len(texts) and texts[index + 1] in KEYRING_SERVICES:
            return True
        if text.startswith("-s") and text[2:] in KEYRING_SERVICES:
            return True
    return False


def _is_pass_entry(text: str) -> bool:
    entry = text.strip("/")
    return entry == PASS_PREFIX or entry.startswith(f"{PASS_PREFIX}/")


_HOME_PARTS = frozenset(
    {*ALL_HOME_DIRECTORIES}
    | {f"${name}" for name in ALL_HOME_ENVIRONMENTS}
    | {f"${{{name}}}" for name in ALL_HOME_ENVIRONMENTS}
)


def _rvs_home_prefixes() -> tuple[str, ...]:
    """Return every channel's configured home override, as written and expanded."""
    prefixes: list[str] = []
    for name in sorted(ALL_HOME_ENVIRONMENTS):
        configured = os.environ.get(name)
        if configured:
            prefixes.append(configured.replace("\\", "/").rstrip("/"))
            prefixes.append(os.path.expanduser(configured).replace("\\", "/").rstrip("/"))
    return tuple(prefixes)


def _in_rvs_home(path: str) -> bool:
    normalized = path.replace("\\", "/")
    if any(part in _HOME_PARTS for part in normalized.split("/")):
        return True
    return any(
        normalized == prefix or normalized.startswith(f"{prefix}/")
        for prefix in _rvs_home_prefixes()
    )


def _is_rvs_home(text: str) -> bool:
    """Whether *text* names the rvs configuration directory itself."""
    normalized = text.replace("\\", "/").rstrip("/")
    return normalized.rsplit("/", 1)[-1] in _HOME_PARTS or normalized in _rvs_home_prefixes()


def _names_credential_file(word: Word, *, in_rvs_home: bool) -> bool:
    for text in {word.text, word.raw}:
        normalized = text.replace("\\", "/")
        if "password-store/" in normalized and f"/{PASS_PREFIX}" in normalized:
            return True
        name = normalized.rsplit("/", 1)[-1].strip("'\"")
        directory = normalized[: len(normalized) - len(name)]
        if not any(fnmatch.fnmatchcase(file, name) for file in CREDENTIAL_FILES):
            continue
        if "/" in normalized and _in_rvs_home(directory):
            return True
        if "/" not in normalized and in_rvs_home:
            return True
    return False


def _changes_into_rvs_home(command: Command) -> bool:
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    if basename(command.words[position].text) not in {"cd", "pushd"}:
        return False
    return any(_in_rvs_home(word.raw) for word in command.words[position + 1 :])

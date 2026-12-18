"""Deny commands that would expose a Ravenstash credential or weaken its storage.

This is defense in depth for agent shells, not a boundary: an agent with a
shell can find other ways. It reads the command text and, for `git
credential`, which Git hosts the rvs configuration names.
"""

import fnmatch
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..code.hostconfig import known_git_host_origins
from .detect import (
    _NPM_VALUE_OPTIONS,
    _PNPM_VALUE_OPTIONS,
    _PYTHON_NAME,
    _SHELLS,
    _UV_VALUE_OPTIONS,
    basename,
    is_static,
    prefix_assignments,
    secrets_arguments,
    subcommand_index,
    tool_index,
)
from .shell import Command, ShellSyntaxError, Word, assignment_name, is_assignment, split


if TYPE_CHECKING:
    from collections.abc import Iterable, Sequence


# Secrets: an access token, a CI provider's OIDC token, and GitHub's request
# token, which mints OIDC tokens for the job.
SECRET_VARIABLES = ("RVS_TOKEN", "RVS_OIDC_TOKEN", "ACTIONS_ID_TOKEN_REQUEST_TOKEN")
GUARDED_VARIABLES = frozenset(
    {
        *SECRET_VARIABLES,
        "RVS_CREDENTIAL_STORE",
        "RVS_HOME",
        # They choose how rvs signs in, or where GitHub sends an OIDC token request.
        "RVS_AUTH",
        "RVS_WORKLOAD",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        # It makes `rvs secrets` follow an rvs.toml link nobody trusted.
        "RVS_SECRETS_TRUST_LINK",
    }
)
CREDENTIAL_FILES = frozenset(
    {"credentials.json", "credentials.key", "credentials.plaintext.json", "credentials.vault"}
)
# The links a person trusted for `rvs secrets`; its name is unique to rvs.
TRUST_FILES = frozenset({"trusted-links.toml"})
_PROFILE_FILE = "config.toml"
KEYRING_SERVICE = "rvs"
PASS_PREFIX = "ravenstash"

_RVS = frozenset({"rvs", "ravenstash"})
# The rvs launchers git and Docker run themselves; called directly, each prints a credential.
GIT_CREDENTIAL_HELPER = "git-credential-rvs"
DOCKER_CREDENTIAL_HELPER = "docker-credential-rvs"
_CREDENTIAL_HELPERS = {
    GIT_CREDENTIAL_HELPER: f"`{GIT_CREDENTIAL_HELPER}` prints a Ravenstash Git token; "
    "git runs it itself",
    DOCKER_CREDENTIAL_HELPER: f"`{DOCKER_CREDENTIAL_HELPER}` prints a Ravenstash registry "
    "credential; Docker runs it itself",
}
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
# A Ravenstash token: an account or session token, or a Git token.
_TOKEN_TEXT = re.compile(r"rvs_(?:ust|uot|oat|wis|slt|cgt_)[A-Za-z0-9_-]{20,}")
# git's own options before its subcommand that take a separate value.
_GIT_VALUE_OPTIONS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--super-prefix"}
    | {"--attr-source", "--list-cmds", "--exec-path"}
)
# `git credential fill` prints the credential; `approve` gives it to every helper.
_CREDENTIAL_ACTIONS = {
    "fill": "`git credential fill` prints the Git token for {host}",
    "approve": "`git credential approve` hands a Git token for {host} to other credential helpers",
}
_TRACE_REDACT = "GIT_TRACE_REDACT"
_CURL_VERBOSE = "GIT_CURL_VERBOSE"


@dataclass(frozen=True)
class Violation:
    command: str
    what: str


@dataclass(frozen=True)
class Confirmation:
    """A `rvs secrets` command that changes stored secrets, trust, or what a program loads."""

    command: str
    # The subcommand, such as ``set`` or ``change revert``.
    what: str


def check(commands: list[Command] | tuple[Command, ...], text: str = "") -> list[Violation]:
    """Return the guarded actions in *commands*, split from *text*.

    *text*, the whole command as written, also covers here-documents, which
    are not part of any command's words.
    """
    in_rvs_home = any(_changes_into_rvs_home(command) for command in commands)
    whole = text or "\n".join(command.source() for command in commands)
    found: list[Violation] = []
    for command in commands:
        what = _check_command(command, in_rvs_home=in_rvs_home) or _check_git(command, whole)
        if what is not None:
            found.append(Violation(command.source(), what))
    if _TOKEN_TEXT.search(whole):
        found.append(
            Violation(whole, "it contains a Ravenstash token, which must never be in a command")
        )
    if (redacting := _unredacted_trace(commands)) is not None:
        found.append(Violation(redacting.source(), "it turns off the redaction of git traces"))
    return found


# ── git ──────────────────────────────────────────────────────────────────────


def git_subcommand(command: Command) -> tuple[str, list[str]] | None:
    """Return the git subcommand of *command* and its arguments, when it runs git."""
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return None
    if basename(command.words[position].text) != "git":
        return None
    args = command.words[position + 1 :]
    index = subcommand_index(args, _GIT_VALUE_OPTIONS)
    if index is None:
        return None
    return args[index].text, [word.text for word in args[index + 1 :]]


def _host_pattern(origin: str) -> re.Pattern[str]:
    """Match a Git host as git's credential input or a URL names it: host, with a port if any."""
    parsed = urlsplit(origin)
    name = parsed.netloc if parsed.port is not None else (parsed.hostname or parsed.netloc)
    return re.compile(
        rf"(?<![A-Za-z0-9.-]){re.escape(name)}(?![A-Za-z0-9-]|\.[A-Za-z0-9])", re.IGNORECASE
    )


def named_git_hosts(text: str, origins: Iterable[str]) -> list[str]:
    """The Git host origins that *text* names."""
    return [origin for origin in origins if _host_pattern(origin).search(text)]


def _check_git(command: Command, text: str) -> str | None:
    found = git_subcommand(command)
    if found is None:
        return None
    subcommand, args = found
    if subcommand == "credential-rvs":
        return f"`git credential-rvs` runs {GIT_CREDENTIAL_HELPER}, which prints a Git token"
    action = next((arg for arg in args if not arg.startswith("-")), None)
    if subcommand != "credential" or action not in _CREDENTIAL_ACTIONS:
        return None
    hosts = named_git_hosts(text, known_git_host_origins())
    if not hosts:
        return None
    return _CREDENTIAL_ACTIONS[action].format(host=urlsplit(hosts[0]).netloc)


def _assignments(commands: Sequence[Command]) -> list[tuple[Command, str, str]]:
    """Every ``NAME=value`` the commands set: as prefixes, with `env`, or exported."""
    found: list[tuple[Command, str, str]] = []
    for command in commands:
        found += [(command, name, value) for name, value in prefix_assignments(command)]
        position = tool_index(command)
        if position is None or position >= len(command.words):
            continue
        if basename(command.words[position].text) in _EXPORTERS:
            found += [
                (command, assignment_name(word), word.text.split("=", 1)[1])
                for word in command.words[position + 1 :]
                if is_assignment(word)
            ]
    return found


def _git_false(value: str) -> bool:
    """git's reading of a boolean variable: false for 0, false, no, off, and empty."""
    text = value.strip().lower()
    if text in {"", "false", "no", "off"}:
        return True
    return text.lstrip("+-").isdigit() and int(text) == 0


def _unredacted_trace(commands: Sequence[Command]) -> Command | None:
    """The command that sets ``GIT_TRACE_REDACT`` off while git traces are on, if any."""
    assignments = _assignments(commands)
    tracing = any(
        (name == _CURL_VERBOSE or (name.startswith("GIT_TRACE") and name != _TRACE_REDACT))
        and not _git_false(value)
        for _command, name, value in assignments
    )
    if not tracing:
        return None
    return next(
        (
            command
            for command, name, value in assignments
            if name == _TRACE_REDACT and _git_false(value)
        ),
        None,
    )


def confirmations(commands: list[Command] | tuple[Command, ...]) -> list[Confirmation]:
    """Return the `rvs secrets` commands in *commands* that need the user's confirmation."""
    found: list[Confirmation] = []
    for command in commands:
        decision = _rvs_decision(command)
        if decision is not None and decision.ask is not None:
            found.append(Confirmation(command.source(), decision.ask))
    return found


def _check_command(command: Command, *, in_rvs_home: bool, depth: int = 0) -> str | None:
    for name, _value in prefix_assignments(command):
        if name in GUARDED_VARIABLES:
            return f"it sets {name}"
    for word in (*command.words, *command.targets):
        if _names_credential_file(word, in_rvs_home=in_rvs_home):
            return "it reads or changes the rvs credential files"
        if _names_trust_file(word, in_rvs_home=in_rvs_home):
            return "it reads or changes the trusted link files of `rvs secrets`"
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
        if (decision := _secrets_decision(args, depth)) is not None:
            return decision.deny
        return _check_rvs(texts)
    if name in _CREDENTIAL_HELPERS:
        return _CREDENTIAL_HELPERS[name]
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
        texts[index] == key and texts[index + 1] == KEYRING_SERVICE
        for index in range(len(texts) - 1)
    )


def _macos_service(texts: list[str]) -> bool:
    for index, text in enumerate(texts):
        if text == "-s" and index + 1 < len(texts) and texts[index + 1] == KEYRING_SERVICE:
            return True
        if text == f"-s{KEYRING_SERVICE}":
            return True
    return False


def _is_pass_entry(text: str) -> bool:
    entry = text.strip("/")
    return entry == PASS_PREFIX or entry.startswith(f"{PASS_PREFIX}/")


_HOME_PARTS = frozenset({".rvs", "$RVS_HOME", "${RVS_HOME}"})


def _rvs_home_prefixes() -> tuple[str, ...]:
    """Return the configured `RVS_HOME`, as written and expanded."""
    configured = os.environ.get("RVS_HOME")
    if not configured:
        return ()
    written = configured.replace("\\", "/").rstrip("/")
    return (written, os.path.expanduser(configured).replace("\\", "/").rstrip("/"))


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


def _names_trust_file(word: Word, *, in_rvs_home: bool) -> bool:
    """A word naming ``trusted-links.toml``, or a pattern in the rvs home that singles it out.

    A pattern that also matches the profile file, such as ``*.toml``, lists the
    directory rather than targeting the trust file.
    """
    for text in {word.text, word.raw}:
        normalized = text.replace("\\", "/")
        name = normalized.rsplit("/", 1)[-1].strip("'\"")
        if name in TRUST_FILES:
            return True
        if not any(char in name for char in "*?[") or fnmatch.fnmatchcase(_PROFILE_FILE, name):
            continue
        if not any(fnmatch.fnmatchcase(file, name) for file in TRUST_FILES):
            continue
        directory = normalized[: len(normalized) - len(name)]
        if ("/" in normalized and _in_rvs_home(directory)) or (
            "/" not in normalized and in_rvs_home
        ):
            return True
    return False


def _changes_into_rvs_home(command: Command) -> bool:
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    if basename(command.words[position].text) not in {"cd", "pushd"}:
        return False
    return any(_in_rvs_home(word.raw) for word in command.words[position + 1 :])


# ── rvs secrets ───────────────────────────────────────────────────────────────
#
# Secret values are credentials, so the commands that print or copy them, or
# that start a program which would, are denied with the rest of the guard. The
# commands that change stored secrets, trust, or what a program may load are
# asked about instead; the caller decides whether asks apply.


@dataclass(frozen=True)
class _Decision:
    deny: str | None = None
    ask: str | None = None


_SECRETS_GROUPS = frozenset({"project", "environment", "folder", "change"})
# Options of `rvs secrets` commands that take a value, so their values are not
# mistaken for arguments.
_SECRETS_VALUE_OPTIONS = frozenset(
    {"--project", "--env", "-e", "--path", "--profile", "-p", "--account", "--account-ref"}
    | {"--file", "--comment", "--message", "--format", "--on-conflict", "--references"}
    | {"--output", "-o", "--allow-env", "--to", "--limit", "--version", "--namespace"}
    | {"--description", "--tier", "--name", "--position"}
)
_SECRETS_HELP = frozenset({"--help", "-h"})
# Commands that read metadata only, or run a program the run rules let through.
_SECRETS_READS = frozenset(
    {("status",), ("list",), ("get",), ("history",), ("run",)}
    | {("change", "list"), ("change", "show"), ("project", "list"), ("project", "show")}
    | {("environment", "list"), ("folder", "list")}
)
_MAX_NESTED_RVS = 4

_RUN_PRINTS_ENVIRONMENT = "it starts a program under `rvs secrets run` that prints the environment"
_RUN_ONE_LINER = (
    "it runs a one-line script under `rvs secrets run`, which could print secret values"
)
_RUN_READS_ENVIRONMENT = "it reads the environment of a program started by `rvs secrets run`"
_RUN_STDIN_SCRIPT = (
    "it starts an interpreter under `rvs secrets run` that reads its script from standard "
    "input, which could print secret values"
)
_RUN_DYNAMIC_PROGRAM = (
    "the program it starts under `rvs secrets run` is known only when the shell runs it; "
    "write the program's name or path literally"
)


def _rvs_decision(command: Command, depth: int = 0) -> _Decision | None:
    """The `rvs secrets` decision for *command*, or ``None`` when it is not one."""
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return None
    if basename(command.words[position].text) not in _RVS:
        return None
    return _secrets_decision(command.words[position + 1 :], depth)


def _option_name(text: str) -> str:
    if text.startswith("--"):
        return text.split("=", 1)[0]
    return text[:2]


def _skip_option(words: list[Word], index: int, names: set[str]) -> int:
    """Record the option at *index* and return the index after it and its value."""
    text = words[index].text
    name = _option_name(text)
    names.add(name)
    glued = "=" in text if text.startswith("--") else len(text) > 2
    return index + (2 if name in _SECRETS_VALUE_OPTIONS and not glued else 1)


def _parse_options(words: list[Word]) -> tuple[set[str], list[Word]]:
    """Split a subcommand's words before ``--`` into option names and arguments."""
    names: set[str] = set()
    arguments: list[Word] = []
    index = 0
    while index < len(words):
        text = words[index].text
        if text.startswith("-") and text != "-":
            index = _skip_option(words, index, names)
            continue
        arguments.append(words[index])
        index += 1
    return names, arguments


def _next_command(words: list[Word], index: int, names: set[str]) -> tuple[str | None, int]:
    """Return the next command word from *index* and the index after it.

    Options before it are recorded in *names*. A ``--`` there ends the group's
    options, as in Click, so the word after it is the command.
    """
    while index < len(words):
        text = words[index].text
        if text == "--":
            following = index + 1
            if following < len(words):
                return words[following].text, following + 1
            return None, following
        if text.startswith("-") and text != "-":
            index = _skip_option(words, index, names)
            continue
        return text, index + 1
    return None, index


def _secrets_decision(args: list[Word], depth: int) -> _Decision | None:
    """Decide on `rvs [--json]… [--] secrets …`; *args* follow the `rvs` word.

    The command line is read the way Click dispatches it: root ``--json``
    flags and one ``--`` before ``secrets``, a ``--`` before a subcommand or a
    group's subcommand, then the subcommand's own options and arguments. After
    a subcommand's ``--`` every word is an argument, except under ``run``,
    which starts the program that follows its first ``--``.
    """
    start = secrets_arguments(args)
    if start is None:
        return None
    words = list(args[start:])
    options: set[str] = set()
    name, index = _next_command(words, 0, options)
    if name is None:
        return _Decision()  # the group's help
    command: tuple[str, ...] = (name,)
    if name in _SECRETS_GROUPS:
        inner, index = _next_command(words, index, options)
        if inner is None:
            return _Decision()
        command = (name, inner)
    rest = words[index:]
    split = next((position for position, word in enumerate(rest) if word.text == "--"), len(rest))
    before, after = rest[:split], rest[split + 1 :]
    more, arguments = _parse_options(before)
    options |= more
    if options & _SECRETS_HELP:
        return _Decision()  # help is printed before anything runs
    positional = arguments if command == ("run",) else [*arguments, *after]
    program = after if command == ("run",) else []
    if command == ("get",) and "--plain" in options:
        return _Decision(deny="`rvs secrets get --plain` prints a secret value")
    if command == ("export",):
        return _Decision(
            deny="`rvs secrets export` writes secret values where they can be read back"
        )
    if command == ("set",) and any("=" in word.text for word in positional):
        return _Decision(deny="`rvs secrets set KEY=VALUE` puts a secret value on the command line")
    if command == ("set",) and len(positional) > 1:
        return _Decision(deny="`rvs secrets set KEY VALUE` puts a secret value on the command line")
    if command == ("init",) and "--trust" in options:
        return _Decision(deny="trusting a link file is the user's decision")
    if command == ("run",):
        if program:
            inner = _run_decision(program, depth)
            if inner is not None and inner.deny is not None:
                return inner
            if "--allow-env" in options:
                return _Decision(ask="run --allow-env")
            return inner or _Decision()
        return _Decision(ask="run --allow-env") if "--allow-env" in options else _Decision()
    if command in _SECRETS_READS:
        return _Decision()
    return _Decision(ask=" ".join(command))


def _run_decision(program: list[Word], depth: int) -> _Decision | None:
    """Rules for the program `rvs secrets run` starts: its words follow ``--``.

    A runner such as `npx`, `npm exec`, `uv run` or `pnpm dlx` is seen
    through: the rules apply to the program it starts as well.
    """
    inner = Command(words=list(program))
    layers, runs_call_script = _runner_layers(inner)
    if any(_run_prints_environment(layer) for layer in layers):
        return _Decision(deny=_RUN_PRINTS_ENVIRONMENT)
    if runs_call_script or any(_one_liner(layer) for layer in layers):
        return _Decision(deny=_RUN_ONE_LINER)
    if any(_reads_script_from_stdin(layer) for layer in layers):
        return _Decision(deny=_RUN_STDIN_SCRIPT)
    if any(marker in word.text for word in program for marker in _ENVIRONMENT_READS):
        return _Decision(deny=_RUN_READS_ENVIRONMENT)
    if any(_program_is_dynamic(layer) for layer in layers):
        return _Decision(deny=_RUN_DYNAMIC_PROGRAM)
    if depth >= _MAX_NESTED_RVS:
        return _Decision(deny="it nests `rvs secrets run` too deeply to check")
    if (reason := _check_command(inner, in_rvs_home=False, depth=depth + 1)) is not None:
        return _Decision(deny=reason)
    return _rvs_decision(inner, depth + 1)


_DOCKER_VALUE_OPTIONS = frozenset(
    {"-H", "--host", "-c", "--context", "--config", "-l", "--log-level"}
    | {"--tlscacert", "--tlscert", "--tlskey"}
)
_COMPOSE_VALUE_OPTIONS = frozenset(
    {"-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory"}
    | {"--ansi", "--progress", "--parallel"}
)
_COMPOSE_RENDERS = frozenset({"config", "convert"})
_YARN_VALUE_OPTIONS = frozenset({"--cwd"})


def _compose_renders(args: list[Word]) -> bool:
    """`compose config` or `convert` without ``--no-interpolate`` prints resolved values."""
    start = subcommand_index(args, _COMPOSE_VALUE_OPTIONS)
    if start is None or args[start].text not in _COMPOSE_RENDERS:
        return False
    return not any(word.text == "--no-interpolate" for word in args)


# Runners named for a subcommand of another tool: `npx` is `npm exec`.
_RUNNER_ALIASES: dict[str, tuple[str, tuple[str, ...]]] = {
    "npx": ("npm", ("exec",)),
    "pnpx": ("pnpm", ("dlx",)),
    "uvx": ("uv", ("tool", "run")),
}
_MAX_RUNNERS = 3


def _runner(command: Command) -> tuple[bool, Command | None] | None:
    """For a runner (`npx`, `npm exec`, `uv run`, `pnpm dlx`, …), what it runs.

    Returns whether it runs a ``-c``/``--call`` script, and the program it
    starts otherwise; ``None`` when *command* is not a runner.
    """
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return None
    name = basename(command.words[position].text)
    tool, implied = _RUNNER_ALIASES.get(name, (name, ()))
    words = [*(Word(text, text) for text in implied), *command.words[position + 1 :]]
    for prefix, value_options in _RUNNERS.get(tool, ()):
        if tuple(word.text for word in words[: len(prefix)]) != prefix:
            continue
        rest = words[len(prefix) :]
        start = subcommand_index(rest, value_options)
        options = rest if start is None else rest[:start]
        if any(word.text in _CALL_OPTIONS or word.text.startswith("--call=") for word in options):
            return True, None
        return False, None if start is None else Command(words=rest[start:])
    return None


def _runner_layers(command: Command) -> tuple[list[Command], bool]:
    """*command* and the programs its runners start; whether one runs a ``-c`` script."""
    layers = [command]
    for _ in range(_MAX_RUNNERS):
        found = _runner(layers[-1])
        if found is None:
            break
        runs_call_script, inner = found
        if runs_call_script:
            return layers, True
        if inner is None:
            break
        layers.append(inner)
    return layers, False


def _program_is_dynamic(command: Command) -> bool:
    """Whether the program's name comes from an expansion, such as ``$X`` or ``$(…)``."""
    position = tool_index(command)
    return (
        position is not None
        and position < len(command.words)
        and not is_static(command.words[position])
    )


def _run_prints_environment(command: Command) -> bool:
    if _command_prints_environment(command):
        return True
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    name = basename(command.words[position].text)
    args = command.words[position + 1 :]
    tool, implied = _RUNNER_ALIASES.get(name, (name, ()))
    if tool in _RUNNERS and _prints_environment(tool, [*implied, *(word.text for word in args)]):
        return True  # `npx -c env`, `uv run env`, `pnpm dlx printenv`, ...
    if name == "docker":
        start = subcommand_index(args, _DOCKER_VALUE_OPTIONS)
        return (
            start is not None
            and args[start].text == "compose"
            and _compose_renders(args[start + 1 :])
        )
    if name == "docker-compose":
        return _compose_renders(args)
    if name in {"npm", "yarn"}:
        value_options = _NPM_VALUE_OPTIONS if name == "npm" else _YARN_VALUE_OPTIONS
        start = subcommand_index(args, value_options)
        if start is None:
            return False
        texts = [word.text for word in args[start : start + 2]]
        runs = ("run", "run-script") if name == "npm" else ("run",)
        return len(texts) == 2 and texts[0] in runs and texts[1] == "env"
    return False


_ONE_LINER_SHELLS = _SHELLS | {"fish"}
_POWERSHELL = frozenset({"pwsh", "powershell"})
_POWERSHELL_COMMANDS = ("command", "encodedcommand")
_POWERSHELL_ALIASES = frozenset({"ec", "enc"})
_PYTHON_VALUE_OPTIONS = frozenset({"-W", "-X", "--check-hash-based-pycs"})
_PYTHON_FLAGS = re.compile(r"-[bBdEhiIOPqRsSuvx]*c")
_NODE_EVALS = frozenset({"-e", "--eval", "-p", "--print", "-pe"})
_NODE_VALUE_OPTIONS = frozenset(
    {"-r", "--require", "--import", "--loader", "--experimental-loader", "-C", "--conditions"}
    | {"--env-file", "--input-type", "--title"}
)
_BUN_EVALS = frozenset({"-e", "--eval", "-p", "--print"})
# Perl and Ruby switches whose value is glued to them, so the rest of the
# cluster is not more switches.
_PERL_VALUE_SWITCHES = frozenset("MmIxdDCFiV")
_RUBY_VALUE_SWITCHES = frozenset("rICEFxTWK0")


def _cluster_has(text: str, wanted: str, value_switches: frozenset[str]) -> bool:
    if not text.startswith("-") or text.startswith("--") or text == "-":
        return False
    for switch in text[1:]:
        if switch in wanted:
            return True
        if switch in value_switches:
            return False
    return False


def _one_liner(command: Command) -> bool:
    """Whether *command* runs a script given on its command line."""
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    name = basename(command.words[position].text)
    texts = [word.text for word in command.words[position + 1 :]]
    if name in _ONE_LINER_SHELLS:
        for text in texts:
            if text == "--" or not text.startswith(("-", "+")):
                return False
            if text in {"-c", "--command"} or text.startswith("--command="):
                return True
            if not text.startswith("--") and "c" in text[1:]:
                return True
        return False
    if name in _POWERSHELL:
        for text in texts:
            if not text.startswith(("-", "/")):
                # Windows PowerShell runs a bare argument as a command.
                return name == "powershell"
            option = text.lstrip("-/").split(":", 1)[0].lower()
            if option and (
                option in _POWERSHELL_ALIASES
                or any(full.startswith(option) for full in _POWERSHELL_COMMANDS)
            ):
                return True
        return False
    if _PYTHON_NAME.fullmatch(name) or name == "py":
        skip = False
        for text in texts:
            if skip:
                skip = False
                continue
            if _PYTHON_FLAGS.match(text):
                return True
            if text in _PYTHON_VALUE_OPTIONS:
                skip = True
                continue
            if not text.startswith("-") or text == "-" or text.startswith("-m"):
                return False
        return False
    if name in {"node", "nodejs", "bun"}:
        evals = _NODE_EVALS if name != "bun" else _BUN_EVALS
        skip = False
        for text in texts:
            if skip:
                skip = False
                continue
            if text in evals or text.startswith(("--eval=", "--print=")):
                return True
            if text in _NODE_VALUE_OPTIONS:
                skip = True
                continue
            if not text.startswith("-"):
                return False
        return False
    if name == "perl":
        return any(_cluster_has(text, "eE", _PERL_VALUE_SWITCHES) for text in _options(texts))
    if name == "ruby":
        return any(_cluster_has(text, "e", _RUBY_VALUE_SWITCHES) for text in _options(texts))
    if name == "php":
        return any(text == "--run" or text.startswith("-r") for text in _options(texts))
    if name == "deno":
        return next((text for text in texts if not text.startswith("-")), None) == "eval"
    return False


def _options(texts: list[str]) -> list[str]:
    """The leading options of an interpreter, up to its script or ``--``."""
    found: list[str] = []
    for text in texts:
        if text == "--" or not text.startswith("-") or text == "-":
            break
        found.append(text)
    return found


_SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_PHP_VALUE_OPTIONS = frozenset({"-c", "-d", "-z"})
# Options that print something and exit before any script is read.
_SHELL_INFO_OPTIONS = frozenset({"--version", "--help"})
_PYTHON_INFO_OPTIONS = _SHELL_INFO_OPTIONS | {"-V", "-h"}
_INTERPRETER_INFO_OPTIONS = _PYTHON_INFO_OPTIONS | {"-v"}


def _interpreter_options(name: str) -> tuple[frozenset[str], frozenset[str]] | None:
    """The value options and exiting options of a shell or interpreter, else ``None``."""
    if name in _ONE_LINER_SHELLS:
        return _SHELL_VALUE_OPTIONS, _SHELL_INFO_OPTIONS
    if _PYTHON_NAME.fullmatch(name) or name == "py":
        return _PYTHON_VALUE_OPTIONS, _PYTHON_INFO_OPTIONS
    if name in {"node", "nodejs"}:
        return _NODE_VALUE_OPTIONS, _INTERPRETER_INFO_OPTIONS
    if name == "php":
        return _PHP_VALUE_OPTIONS, _INTERPRETER_INFO_OPTIONS
    if name in {"perl", "ruby"}:
        return frozenset(), _INTERPRETER_INFO_OPTIONS
    return None


def _reads_script_from_stdin(command: Command) -> bool:
    """Whether *command* is a shell or interpreter with no script, so it reads one from stdin.

    That is the here-string, here-document and pipe form of a one-liner, as in
    ``bash <<< env``, ``echo … | python3`` or ``bash -s < script``.
    """
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    name = basename(command.words[position].text)
    known = _interpreter_options(name)
    if known is None:
        return False
    value_options, info_options = known
    texts = [word.text for word in command.words[position + 1 :]]
    shell = name in _ONE_LINER_SHELLS
    skip = False
    for index, text in enumerate(texts):
        if skip:
            skip = False
            continue
        if text in info_options:
            return False
        if text == "--":
            # The next word is the script; none means standard input.
            return index + 1 >= len(texts) or texts[index + 1] == "-"
        if text == "-":
            return True
        if not text.startswith(("-", "+") if shell else "-"):
            return False  # a script file, a module, or a command
        if shell and not text.startswith("--") and "s" in text[1:]:
            return True  # `bash -s` reads its commands from standard input
        if text in value_options:
            skip = True
            continue
        if _PYTHON_NAME.fullmatch(name) and text.startswith("-m"):
            return False
        if name == "php" and text.startswith("-f"):
            return False
    return True

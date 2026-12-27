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
from urllib.parse import unquote, urlsplit

from ..code.hostconfig import known_git_host_origins
from ..identity import (
    ALL_CREDENTIAL_HELPERS,
    ALL_HOME_DIRECTORIES,
    ALL_HOME_ENVIRONMENTS,
    ALL_KEYRING_SERVICES,
)
from .detect import (
    _NPM_VALUE_OPTIONS,
    _PNPM_VALUE_OPTIONS,
    _PYTHON_NAME,
    _SHELLS,
    _UV_VALUE_OPTIONS,
    CLI_NAMES,
    HELP_OPTIONS,
    SECRETS_GROUP,
    TRACERS,
    basename,
    is_static,
    prefix_assignments,
    rvs_command_index,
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
        *ALL_HOME_ENVIRONMENTS,
        # They choose how rvs signs in, where GitHub sends an OIDC token request,
        # or which file rvs sends as the pod's service-account token.
        "RVS_AUTH",
        "RVS_WORKLOAD",
        "ACTIONS_ID_TOKEN_REQUEST_URL",
        "RVS_KUBERNETES_TOKEN_FILE",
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
# Every channel's keyring service (`rvs`, `rvs-insiders`) is guarded, whichever
# channel runs the guard.
KEYRING_SERVICES = ALL_KEYRING_SERVICES
PASS_PREFIX = "ravenstash"

# The launchers git and Docker run themselves, for every channel; called
# directly, each prints a credential.
_CREDENTIAL_HELPERS = {
    helper: (
        f"`{helper}` prints a Ravenstash Git token; git runs it itself"
        if helper.startswith("git-")
        else f"`{helper}` prints a Ravenstash registry credential; Docker runs it itself"
    )
    for helper in sorted(ALL_CREDENTIAL_HELPERS)
}
_RVS_WRAPPERS = frozenset(
    {"pip", "uv", "twine", "python", "npm", "pnpm", "mvn", "docker", "helm", "oras"}
    | {"cargo", "dotnet", "go", "composer"}
)
_STORAGE_CHANGES = frozenset({"set", "setup", "change-passphrase"})
_EXPORTERS = frozenset({"export", "declare", "typeset", "local", "readonly"})
# Programs and shell commands that print the environment they were started with.
_ENVIRONMENT_PROGRAMS = frozenset({"printenv", "env"})
_ENVIRONMENT_BUILTINS = frozenset(
    {"set", "export", "export -p", "declare", "declare -p", "declare -x", "compgen -e"}
    | {"compgen -v", "typeset -x", "typeset -p"}
)
# Programs whose own language reads the environment: jq's `env` and `$ENV`,
# and awk's `ENVIRON`.
_JQ_PROGRAMS = frozenset({"jq", "gojq", "jaq"})
_JQ_VALUE_OPTIONS = frozenset({"--indent", "-L", "--library-path"})
_JQ_PAIR_OPTIONS = frozenset({"--arg", "--argjson", "--slurpfile", "--rawfile"})
_JQ_ENVIRONMENT = re.compile(r"\$ENV\b|(?<![\w.$])env\b")
_AWK_PROGRAMS = frozenset({"awk", "gawk", "mawk", "nawk"})
_AWK_ENVIRONMENT = re.compile(r"\bENVIRON\b")
# `ps e` (BSD syntax, no dash) adds each process's environment to its line. The
# options below take the next word as their value, which is never read as flags.
_PS_VALUE_OPTIONS = frozenset(
    {"-p", "--pid", "-q", "--quick-pid", "--ppid", "-u", "-U", "--user", "--User", "-g", "-G"}
    | {"--group", "--Group", "-t", "--tty", "-s", "--sid", "-C", "-o", "-O", "--format"}
    | {"-k", "--sort", "--cols", "--columns", "--rows", "--lines", "--width"}
)
_PS_DASH_VALUE_LETTERS = frozenset("pqugGUtsCoOk")
_PS_BSD_VALUE_LETTERS = frozenset("pqUtoOk")
# `cmd /c` and `/k` run the rest of the line; `/r` is the same as `/c`.
_CMD_SCRIPT_SWITCHES = ("/c", "/k", "/r")
# Script names that suggest an environment dump, as `npm run env` (npm's built-in
# script lists the environment): `env`, `printenv`, or `env` with print, dump, ...
_SCRIPT_ENVIRONMENT_WORDS = frozenset({"env", "environ", "environment", "printenv"})
_SCRIPT_DUMP_WORDS = frozenset({"print", "dump", "show", "list", "debug", "printenv"})
# Tracers print what the traced program reads: ltrace each getenv() result, and
# strace the whole environment of every exec once abbreviation is off.
_STRACE_UNABBREVIATED = re.compile(r"--no-abbrev|-[a-zA-Z]*v.*|.*abbrev=.*")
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
    "CARGO_REGISTRIES_",
    "COMPOSER_AUTH",
    "NuGetPackageSourceCredentials",
    "NUGET_API_KEY",
)
# Text in the words of a program `rvs secrets run` starts that reads its environment.
_RUN_ENVIRONMENT_READS = (
    "os.environ",
    "os.getenv",
    "process.env",
    "getenv(",
    "ENV[",
    "$env:",
    "Deno.env",
)
# A process's environment file: `/proc/self/environ`, `/proc/$$/environ`, `/proc/1/environ`.
_PROC_ENVIRON = re.compile(r"/proc/[^/]+/environ")
# Paths an interpreter reads its script from that are its standard input.
_STDIN_PATH = re.compile(r"/dev/stdin|/dev/fd/\d+|/proc/[^/]+/fd/\d+")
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
    """A command that changes stored secrets, trust, or what a program loads."""

    command: str
    # The subcommand, such as ``set`` or ``change revert``, and the group it belongs to.
    what: str
    group: str = SECRETS_GROUP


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
    if f"git-{subcommand}" in ALL_CREDENTIAL_HELPERS:
        return f"`git {subcommand}` runs git-{subcommand}, which prints a Git token"
    action = next((arg for arg in args if not arg.startswith("-")), None)
    if subcommand != "credential" or action not in _CREDENTIAL_ACTIONS:
        return None
    hosts = named_git_hosts(text, known_git_host_origins(web=True))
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
    """Return the commands in *commands* that change secrets and need the user's confirmation."""
    found: list[Confirmation] = []
    for command in commands:
        decision = _rvs_decision(command)
        if decision is not None and decision.ask is not None:
            found.append(Confirmation(command.source(), decision.ask, decision.group))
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
    if name in CLI_NAMES:
        if _traced(command, position):
            return _TRACES_RVS
        open_ended = _open_ended(command, position)
        if (decision := _group_decision(args, depth, open_ended=open_ended)) is not None:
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


_YARN_VALUE_OPTIONS = frozenset({"--cwd"})
_COMPOSER_VALUE_OPTIONS = frozenset({"-d", "--working-dir"})
# Where the program a wrapper runs starts: after `uv run`, `npm exec`, ...
_RUNNERS = {
    "uv": ((("run",), _UV_VALUE_OPTIONS), (("tool", "run"), _UV_VALUE_OPTIONS)),
    "npm": ((("exec",), _NPM_VALUE_OPTIONS), (("x",), _NPM_VALUE_OPTIONS)),
    "pnpm": ((("dlx",), _PNPM_VALUE_OPTIONS), (("exec",), _PNPM_VALUE_OPTIONS)),
    "yarn": ((("exec",), _YARN_VALUE_OPTIONS), (("dlx",), frozenset({"-p", "--package"}))),
    "bun": ((("x",), frozenset({"-p", "--package"})),),
    "poetry": ((("run",), frozenset({"-C", "--directory", "-P", "--project"})),),
    "pipenv": ((("run",), frozenset()),),
    "hatch": ((("run",), frozenset()),),
    "direnv": ((("exec",), frozenset()),),
    "composer": ((("exec",), _COMPOSER_VALUE_OPTIONS),),
}
# Words a runner reads before the program: the directory of `direnv exec DIR`.
_RUNNER_OPERANDS = {"direnv": 1}
_CALL_OPTIONS = frozenset({"-c", "--call"})


def _prints_environment(tool: str, args: list[str]) -> bool:
    """Whether `rvs TOOL ARGS` starts a program that prints its environment."""
    if _runs_environment_script(tool, [Word(text, text) for text in args]):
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
        start = _runner_program(tool, words, value_options)
        if start is not None:
            return _command_prints_environment(Command(words=words[start:]))
    return False


def _runner_program(tool: str, words: list[Word], value_options: frozenset[str]) -> int | None:
    """The index of the program a runner starts, after its options and operands."""
    start = subcommand_index(words, value_options)
    if start is None:
        return None
    start += _RUNNER_OPERANDS.get(tool, 0)
    return start if start < len(words) else None


# Package managers that run a script of the project's file: `npm run NAME`, and `yarn NAME`.
_SCRIPT_RUNNERS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "npm": (_NPM_VALUE_OPTIONS, frozenset({"run", "run-script", "rum", "urn"})),
    "pnpm": (_PNPM_VALUE_OPTIONS, frozenset({"run", "run-script"})),
    "yarn": (_YARN_VALUE_OPTIONS, frozenset({"run"})),
    "bun": (frozenset({"--cwd", "-c", "--config"}), frozenset({"run"})),
    "composer": (_COMPOSER_VALUE_OPTIONS, frozenset({"run", "run-script"})),
}


def _environment_script(name: str) -> bool:
    """Whether a script name suggests an environment dump."""
    parts = [part for part in re.split(r"[:_.-]", name.lower()) if part]
    if parts in (["env"], ["printenv"]):
        return True
    return bool(_SCRIPT_ENVIRONMENT_WORDS.intersection(parts)) and bool(
        _SCRIPT_DUMP_WORDS.intersection(parts)
    )


def _runs_environment_script(tool: str, args: list[Word]) -> bool:
    """`npm run env`, `pnpm run print-env`, `bun run env`, `yarn env`, and similar."""
    known = _SCRIPT_RUNNERS.get(tool)
    if known is None:
        return False
    value_options, runs = known
    start = subcommand_index(args, value_options)
    if start is None:
        return False
    if args[start].text not in runs:
        # `yarn NAME` runs the script NAME when NAME is not a yarn command; so does Composer.
        return tool in {"yarn", "composer"} and _environment_script(args[start].text)
    rest = args[start + 1 :]
    script = subcommand_index(rest, value_options)
    return script is not None and _environment_script(rest[script].text)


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
    texts = [word.text for word in words[1:]]
    if name in _JQ_PROGRAMS:
        program = _jq_filter(texts)
        return program is not None and _JQ_ENVIRONMENT.search(program) is not None
    if name in _AWK_PROGRAMS:
        return any(_AWK_ENVIRONMENT.search(text) for text in texts)
    if name == "ps":
        return _ps_shows_environment(texts)
    if name == "cmd":
        script = _cmd_script(texts)
        return script is not None and _cmd_prints_environment(script)
    if name in _SHELLS and depth < 2:
        for index, word in enumerate(words[1:-1], start=1):
            if word.text.startswith("-") and not word.text.startswith("--") and "c" in word.text:
                return _script_prints_environment(words[index + 1].text, depth + 1)
    return False


def _jq_filter(texts: list[str]) -> str | None:
    """The filter jq reads from its command line: its first operand, unless ``-f`` names a file."""
    index = 0
    while index < len(texts):
        text = texts[index]
        if text == "--":
            return texts[index + 1] if index + 1 < len(texts) else None
        if text == "--from-file" or (
            text.startswith("-") and not text.startswith("--") and "f" in text
        ):
            return None
        if text in _JQ_PAIR_OPTIONS:
            index += 3
            continue
        if text.startswith("-") and text != "-":
            index += 2 if text in _JQ_VALUE_OPTIONS else 1
            continue
        return text
    return None


def _ps_shows_environment(texts: list[str]) -> bool:
    """Whether a `ps` command line holds the BSD ``e`` option (`ps e`, `ps auxe`)."""
    skip = False
    for text in texts:
        if skip:
            skip = False
            continue
        if text.startswith("--"):
            skip = text in _PS_VALUE_OPTIONS
            continue
        if text.startswith("-"):
            # `-o FORMAT` or a cluster ending in one, such as `-eo`; `-opid` holds its value.
            skip = len(text) > 1 and text[-1] in _PS_DASH_VALUE_LETTERS
            continue
        for letter in text:
            if letter == "e":
                return True
            if letter in _PS_BSD_VALUE_LETTERS:
                skip = text.endswith(letter)  # the value is the next word
                break
    return False


def _cmd_script(texts: list[str]) -> str | None:
    """The command line `cmd /c` or `cmd /k` runs, else ``None``."""
    for index, text in enumerate(texts):
        if not text.startswith("/"):
            return None
        if text.lower().startswith(_CMD_SCRIPT_SWITCHES):
            return " ".join([text[2:], *texts[index + 1 :]]).strip()
    return None


def _cmd_prints_environment(script: str) -> bool:
    """Whether a `cmd` command line runs `set`, which lists the variables (by prefix)."""
    for part in re.split(r"[&|()]+", script):
        first, _blank, rest = part.strip().lstrip("@").partition(" ")
        if first.strip('"').lower() == "set" and "=" not in rest:
            return True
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


def _names_trust_file(word: Word, *, in_rvs_home: bool) -> bool:
    """A word naming ``trusted-links.toml``, or a pattern in the rvs home that singles it out.

    A pattern that also matches the profile file, such as ``*.toml``, lists the
    directory rather than targeting the trust file.
    """
    for text in {word.text, word.raw}:
        if any(file in text for file in TRUST_FILES):
            return True  # also inside a script, such as `python -c "open('…/trusted-links.toml')"`
        normalized = text.replace("\\", "/")
        name = normalized.rsplit("/", 1)[-1].strip("'\"")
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


# ── rvs secrets and rvs ci secret ─────────────────────────────────────────────
#
# Secret values are credentials, so the commands that print or copy them, or
# that start a program which would, are denied with the rest of the guard. The
# commands that change stored secrets, trust, or what a program may load are
# asked about instead; the caller decides whether asks apply.


@dataclass(frozen=True)
class _Decision:
    deny: str | None = None
    ask: str | None = None
    # The group of the command that *ask* names.
    group: str = SECRETS_GROUP


_SECRETS_GROUPS = frozenset({"project", "environment", "folder", "change", "include"})
# Options of `rvs secrets` commands that take a value, so their values are not
# mistaken for arguments.
_SECRETS_VALUE_OPTIONS = frozenset(
    {"--project", "--env", "-e", "--path", "--profile", "-p", "--account", "--account-ref"}
    | {"--file", "--comment", "--message", "--format", "--on-conflict", "--references"}
    | {"--output", "-o", "--allow-env", "--to", "--limit", "--version", "--namespace"}
    | {"--resource-name", "--kube-namespace", "--watch-interval", "--key"}
    | {"--description", "--tier", "--name", "--position", "--source-env", "--source-path"}
)
# Commands that read metadata only.
_SECRETS_READS = frozenset(
    {("status",), ("list",), ("get",), ("history",), ("example-env",)}
    | {("change", "list"), ("change", "show"), ("project", "list"), ("project", "show")}
    | {("environment", "list"), ("folder", "list"), ("include", "list")}
)
# The secrets of CI jobs: `rvs ci secret`, the options of its changes that take
# a value, and gh's option for a value on the command line, which rvs refuses.
_CI_GROUP = "ci"
_CI_SECRET_GROUP = "secret"
_CI_SECRET_VALUE_OPTIONS = frozenset(
    {"--file", "--env-file", "-f", "--env", "-e", "--org", "-o", "--visibility", "-v"}
    | {"--repos", "-r", "--repo", "-R", "--account", "--profile"}
)
_CI_SECRET_BODY = frozenset({"--body", "-b"})
_CI_SECRET_CHANGES = frozenset({"set", "delete", "remove"})
# `rvs code api` on one secret of CI, its options that take a value, and those of its body.
_CODE_GROUP = "code"
_CODE_API = "api"
_API_BODY = frozenset({"--raw-field", "-f", "--field", "-F", "--input"})
_API_METHOD = frozenset({"--method", "-X"})
_API_VALUE_OPTIONS = (
    _API_BODY
    | _API_METHOD
    | {"--header", "-H", "--jq", "-q", "--repo", "-R", "--account", "--profile"}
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
_DYNAMIC_COMMAND = (
    "the rvs command it runs is known only when the shell runs it; write it literally"
)
_DYNAMIC_ARGUMENTS = (
    "its arguments are known only when the shell runs it, and one could be {option}; write "
    "them literally"
)
_TRACES_RVS = (
    "it traces rvs, which shows the credentials rvs reads and the secret values it passes on"
)
# Commands that an unknown word could turn into a denied one, and the option it could add.
_UNKNOWN_WORD_DENIALS: dict[tuple[str, ...], str] = {("get",): "--plain", ("init",): "--trust"}


def _rvs_decision(command: Command, depth: int = 0) -> _Decision | None:
    """The decision for a *command* about secrets, or ``None`` when it is not one."""
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return None
    if basename(command.words[position].text) not in CLI_NAMES:
        return None
    return _group_decision(
        command.words[position + 1 :], depth, open_ended=_open_ended(command, position)
    )


def _group_decision(args: list[Word], depth: int, *, open_ended: bool) -> _Decision | None:
    """Decide on a command about secrets; ``None`` for any other command."""
    return (
        _secrets_decision(args, depth, open_ended=open_ended)
        or _ci_secret_decision(args, open_ended=open_ended)
        or _code_api_decision(args, open_ended=open_ended)
    )


def _prefixes(command: Command, position: int) -> set[str]:
    return {basename(word.text) for word in command.words[:position] if is_static(word)}


def _traced(command: Command, position: int) -> bool:
    """Whether a tracer such as `strace` runs the program at *position*."""
    return bool(_prefixes(command, position) & TRACERS)


def _open_ended(command: Command, position: int) -> bool:
    """Whether `xargs` adds words that the command line does not show."""
    return "xargs" in _prefixes(command, position)


def _one_word(word: Word) -> bool:
    """Whether *word* stays one word: one double-quoted string, or a plain `~/path`.

    The shell neither splits nor globs either, so it cannot become an option.
    """
    raw = word.raw
    if len(raw) >= 2 and raw[0] == raw[-1] == '"' and raw.count('"') == 2:
        return True
    return raw.startswith("~") and not any(char in raw for char in "$`*?[{\\\"'")


def _unknown_words(words: list[Word]) -> bool:
    """Whether the shell may turn a word into options or arguments the guard cannot see.

    The double-quoted value of an option that takes one stays that option's
    value; any other expansion, glob, or substitution may become anything.
    """
    index = 0
    while index < len(words):
        word = words[index]
        if not word.literal:
            return True
        text = word.text
        if text.startswith("-") and text != "-":
            glued = "=" in text if text.startswith("--") else len(text) > 2
            if _option_name(text) in _SECRETS_VALUE_OPTIONS and not glued:
                value = words[index + 1] if index + 1 < len(words) else None
                if value is not None and not value.literal and not _one_word(value):
                    return True
                index += 2
                continue
        index += 1
    return False


def _option_name(text: str) -> str:
    if text.startswith("--"):
        return text.split("=", 1)[0]
    return text[:2]


def _skip_option(
    words: list[Word],
    index: int,
    names: set[str],
    valued: frozenset[str] = _SECRETS_VALUE_OPTIONS,
) -> int:
    """Record the option at *index* and return the index after it and its value."""
    text = words[index].text
    name = _option_name(text)
    names.add(name)
    glued = "=" in text if text.startswith("--") else len(text) > 2
    return index + (2 if name in valued and not glued else 1)


def _parse_options(
    words: list[Word], valued: frozenset[str] = _SECRETS_VALUE_OPTIONS
) -> tuple[set[str], list[Word]]:
    """Split a subcommand's words before ``--`` into option names and arguments."""
    names: set[str] = set()
    arguments: list[Word] = []
    index = 0
    while index < len(words):
        text = words[index].text
        if text.startswith("-") and text != "-":
            index = _skip_option(words, index, names, valued)
            continue
        arguments.append(words[index])
        index += 1
    return names, arguments


def _next_command(words: list[Word], index: int, names: set[str]) -> tuple[Word | None, int]:
    """Return the next command word from *index* and the index after it.

    Options before it are recorded in *names*. A ``--`` there ends the group's
    options, as in Click, so the word after it is the command.
    """
    while index < len(words):
        text = words[index].text
        if text == "--":
            following = index + 1
            if following < len(words):
                return words[following], following + 1
            return None, following
        if text.startswith("-") and text != "-":
            index = _skip_option(words, index, names)
            continue
        return words[index], index + 1
    return None, index


def _secrets_decision(
    args: list[Word], depth: int, *, open_ended: bool = False
) -> _Decision | None:
    """Decide on `rvs [--json]… [--] secrets …`; *args* follow the `rvs` word.

    The command line is read the way Click dispatches it: root ``--json``
    flags and one ``--`` before ``secrets``, a ``--`` before a subcommand or a
    group's subcommand, then the subcommand's own options and arguments. After
    a subcommand's ``--`` every word is an argument, except under ``run``,
    which starts the program that follows its first ``--``. *open_ended* means
    that more words follow, as `xargs` adds them.

    A word the shell expands could hold anything: it makes the command
    unknown when it names the command, and a possible ``--plain`` or
    ``--trust`` among the arguments of `get` or `init`.
    """
    command_at = rvs_command_index(args)
    if command_at < len(args) and not args[command_at].literal:
        return _Decision(deny=_DYNAMIC_COMMAND)
    if command_at >= len(args) or args[command_at].text != SECRETS_GROUP:
        return None
    words = list(args[command_at + 1 :])
    options: set[str] = set()
    found, index = _next_command(words, 0, options)
    if found is not None and not found.literal:
        return _Decision(deny=_DYNAMIC_COMMAND)
    if found is None:
        # The group's help, unless `xargs` names the command.
        return _Decision(deny=_DYNAMIC_COMMAND) if open_ended else _Decision()
    command: tuple[str, ...] = (found.text,)
    if found.text in _SECRETS_GROUPS:
        inner, index = _next_command(words, index, options)
        if inner is not None and not inner.literal:
            return _Decision(deny=_DYNAMIC_COMMAND)
        if inner is None:
            return _Decision(ask=found.text) if open_ended else _Decision()
        command = (found.text, inner.text)
    rest = words[index:]
    split = next((position for position, word in enumerate(rest) if word.text == "--"), len(rest))
    before, after = rest[:split], rest[split + 1 :]
    more, arguments = _parse_options(before)
    options |= more
    if options & HELP_OPTIONS:
        return _Decision()  # help is printed before anything runs
    positional = arguments if command == ("run",) else [*arguments, *after]
    program = after if command == ("run",) else []
    # Words after `--` are arguments: only those before it can become options.
    unknown = open_ended or _unknown_words(before)
    if unknown and (option := _UNKNOWN_WORD_DENIALS.get(command)) is not None:
        return _Decision(deny=_DYNAMIC_ARGUMENTS.format(option=option))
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
        inner = _run_decision(program, depth) if program else None
        if inner is not None and inner.deny is not None:
            return inner
        if "--allow-env" in options or unknown:
            # An unknown word may be an --allow-env.
            return _Decision(ask="run --allow-env")
        return inner or _Decision()
    if command in _SECRETS_READS:
        return _Decision()
    return _Decision(ask=" ".join(command))


def _ci_secret_decision(args: list[Word], *, open_ended: bool) -> _Decision | None:
    """Decide on `rvs ci secret …`: a value on the command line, or a change.

    `rvs` refuses such a value too, but only once it is in the transcript and
    in the list of processes.
    """
    command_at = rvs_command_index(args)
    if command_at >= len(args) or args[command_at].text != _CI_GROUP:
        return None
    words = list(args[command_at + 1 :])
    names: set[str] = set()
    group, index = _next_command(words, 0, names)
    if group is not None and not group.literal:
        return _Decision(deny=_DYNAMIC_COMMAND)
    if group is None:
        return _Decision(deny=_DYNAMIC_COMMAND) if open_ended else None
    if group.text != _CI_SECRET_GROUP:
        return None
    command, index = _next_command(words, index, names)
    if (command is None and open_ended) or (command is not None and not command.literal):
        return _Decision(deny=_DYNAMIC_COMMAND)
    if command is None or command.text not in _CI_SECRET_CHANGES:
        return _Decision()
    rest = words[index:]
    split = next((position for position, word in enumerate(rest) if word.text == "--"), len(rest))
    options, arguments = _parse_options(rest[:split], _CI_SECRET_VALUE_OPTIONS)
    arguments += rest[split + 1 :]
    if (names | options) & HELP_OPTIONS:
        return _Decision()
    if command.text == "set" and (
        options & _CI_SECRET_BODY
        or len(arguments) > 1
        or any("=" in word.text for word in arguments)
    ):
        return _Decision(deny="`rvs ci secret set` is given a secret value on the command line")
    return _Decision(ask=command.text, group=f"{_CI_GROUP} {_CI_SECRET_GROUP}")


def _code_api_decision(args: list[Word], *, open_ended: bool) -> _Decision | None:
    """Decide on `rvs code api …` for one secret of CI, or for the repositories that get it.

    A request to the secret itself carries its value. `rvs` refuses that too, but
    only once it is in the transcript. Any other change is one that `rvs ci secret`
    asks about.
    """
    command_at = rvs_command_index(args)
    if command_at >= len(args) or args[command_at].text != _CODE_GROUP:
        return None
    command, index = _next_command(args, command_at + 1, set())
    if command is None or command.text != _CODE_API:
        return None
    # Only here: the hook runs before many commands, and few are requests.
    from ..api import is_ci_secret_path

    request = _api_request(args[index:])
    routes = [_api_route(word.text) for word in request.arguments]
    if not any(
        is_ci_secret_path(parent)
        for route in routes
        for parent in (route, *(route[: found.start()] for found in re.finditer("/", route)))
    ):
        return None
    if request.names & HELP_OPTIONS:
        return _Decision()
    method = request.method or ("POST" if request.names & _API_BODY else "GET")
    if method in {"PUT", "POST", "PATCH"} and any(is_ci_secret_path(route) for route in routes):
        return _Decision(
            deny="`rvs code api` puts a secret value on the command line; "
            "`rvs ci secret set` reads it from a hidden prompt, standard input, or a file"
        )
    if method in {"GET", "HEAD"} and not (request.unclear or open_ended):
        return _Decision()
    return _Decision(ask=_CODE_API, group=_CODE_GROUP)


def _api_route(path: str) -> str:
    """The route of the API that `rvs code api` calls for *path*, decoded as the server does."""
    route = path.partition("?")[0].strip("/")
    return unquote(f"/{route}" if route.startswith("v0/") else f"/v0/code/{route}")


@dataclass
class _ApiRequest:
    """The words of `rvs code api`, read as its parser reads them."""

    names: set[str]
    arguments: list[Word]
    # The value of the last `-X` or `--method`, in capitals.
    method: str = ""
    # Whether the shell may turn a word into an option that the guard cannot see.
    unclear: bool = False


def _api_request(words: list[Word]) -> _ApiRequest:
    request = _ApiRequest(set(), [])
    waiting = iter(words)
    for word in waiting:
        text = word.text
        if text == "--":
            request.arguments += waiting
            break
        request.unclear = request.unclear or _may_be_option(word)
        if not text.startswith("-") or text == "-":
            request.arguments.append(word)
            continue
        # `--name=value`, or short options in one word, of which the last can take the rest.
        name, attached, value = text.partition("=")
        if not text.startswith("--"):
            position = 1
            while f"-{text[position]}" not in _API_VALUE_OPTIONS and position + 1 < len(text):
                request.names.add(f"-{text[position]}")
                position += 1
            name, value = f"-{text[position]}", text[position + 1 :]
            attached = value
        request.names.add(name)
        if name not in _API_VALUE_OPTIONS:
            continue
        if not attached and (following := next(waiting, None)) is not None:
            request.unclear = request.unclear or _splits(following)
            value = following.text
        if name in _API_METHOD:
            request.method = value.upper()
    return request


# `$NAME`, a command in backquotes, or `{a,b}`; `{repo}` stays as it is.
_SEVERAL_WORDS = re.compile(r"[$`]|\{[^{}]*(?:,|\.\.)")


def _splits(word: Word) -> bool:
    """Whether the shell may make several words of *word*, and an option of one."""
    return not word.literal and not _one_word(word) and _SEVERAL_WORDS.search(word.raw) is not None


def _may_be_option(word: Word) -> bool:
    return _splits(word) or (not word.literal and word.raw.startswith(('"$', '"`', "*", "?", "[")))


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
    if any(_reads_environment(word) for word in program):
        return _Decision(deny=_RUN_READS_ENVIRONMENT)
    if any(_traces_environment(layer) for layer in layers):
        return _Decision(deny=_RUN_READS_ENVIRONMENT)
    if any(_program_is_dynamic(layer) for layer in layers):
        return _Decision(deny=_RUN_DYNAMIC_PROGRAM)
    if depth >= _MAX_NESTED_RVS:
        return _Decision(deny="it nests `rvs secrets run` too deeply to check")
    if (reason := _check_command(inner, in_rvs_home=False, depth=depth + 1)) is not None:
        return _Decision(deny=reason)
    return _rvs_decision(inner, depth + 1)


def _reads_environment(word: Word) -> bool:
    """Whether a word of the program reads its environment: code, or an environ file."""
    text = word.text
    if any(marker in text for marker in _RUN_ENVIRONMENT_READS) or _PROC_ENVIRON.search(text):
        return True
    if text.rsplit("/", 1)[-1] == "environ":
        return True  # `cat environ` from within /proc/self
    # A glob such as `/proc/self/e*` that the shell expands to an environ file.
    return not word.literal and any(
        fnmatch.fnmatchcase(path, text) for path in ("/proc/self/environ", "/proc/1/environ")
    )


_DOCKER_VALUE_OPTIONS = frozenset(
    {"-H", "--host", "-c", "--context", "--config", "-l", "--log-level"}
    | {"--tlscacert", "--tlscert", "--tlskey"}
)
_COMPOSE_VALUE_OPTIONS = frozenset(
    {"-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory"}
    | {"--ansi", "--progress", "--parallel"}
)
_COMPOSE_RENDERS = frozenset({"config", "convert"})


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
    "bunx": ("bun", ("x",)),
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
        start = _runner_program(tool, rest, value_options)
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
    return _runs_environment_script(name, args)


def _traces_environment(command: Command) -> bool:
    """Whether a tracer before the program prints the values it reads from the environment."""
    position = tool_index(command)
    prefix = command.words[: len(command.words) if position is None else position]
    for index, word in enumerate(prefix):
        name = basename(word.text)
        if name == "ltrace":
            return True
        if name == "strace" and any(
            _STRACE_UNABBREVIATED.fullmatch(option.text) for option in prefix[index + 1 :]
        ):
            return True
    return False


def _shell_runs_program(command: Command) -> bool:
    """Whether a prefix hands the program to ``sh -c`` as a script.

    `flock FILE -c COMMAND` does, and so does `watch` without ``-x``, which
    joins its words; plain words there run as they would without it.
    """
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    words = command.words
    first = words[position].text
    if first in {"-c", "--command"} or first.startswith("--command="):
        return True
    for index in range(position):
        if not is_static(words[index]) or basename(words[index].text) != "watch":
            continue
        options = [word.text for word in words[index + 1 : position]]
        if not any(_WATCH_EXEC.fullmatch(text) for text in options):
            return any(_SHELL_SYNTAX.search(word.text) for word in words[position:])
    return False


_ONE_LINER_SHELLS = _SHELLS | {"fish", "tcsh", "csh", "nu", "xonsh"}
# Options that run the text they are given, besides `-c` and `--command`.
_SHELL_COMMAND_OPTIONS = {
    "fish": ("-C", "--init-command"),
    "nu": ("--commands", "-e", "--execute"),
}
_PYPY_NAME = re.compile(r"pypy(\d+(\.\d+)*)?")


def _is_python(name: str) -> bool:
    return bool(_PYTHON_NAME.fullmatch(name) or _PYPY_NAME.fullmatch(name)) or name == "py"


_WATCH_EXEC = re.compile(r"--exec|-[bcCdegprtw]*x.*")
# Anything but the characters of a plain word, which `sh -c` would read as syntax.
_SHELL_SYNTAX = re.compile(r"[^\w./:=,@%+-]")
# `script -c COMMAND` runs COMMAND with the user's shell; without -c, script
# starts that shell on standard input.
_SCRIPT_COMMAND = re.compile(r"--command(?:=.*)?|-[aefq]*c.*")
_SCRIPT_INFO_OPTIONS = frozenset({"--version", "--help", "-V", "-h"})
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
    if _shell_runs_program(command):
        return True
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    name = basename(command.words[position].text)
    texts = [word.text for word in command.words[position + 1 :]]
    if name == "script":
        return any(_SCRIPT_COMMAND.fullmatch(text) for text in texts)
    if name == "cmd":
        return _cmd_script(texts) is not None
    if name in _ONE_LINER_SHELLS:
        runs = _SHELL_COMMAND_OPTIONS.get(name, ())
        for text in texts:
            if text == "--" or not text.startswith(("-", "+")):
                return False
            if text in {"-c", "--command", *runs} or text.startswith(
                tuple(f"{option}=" for option in ("--command", *runs) if option.startswith("--"))
            ):
                return True
            if not text.startswith("--") and "c" in text[1:]:
                return True
            if name == "fish" and not text.startswith("--") and "C" in text[1:]:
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
    if _is_python(name):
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
        skip = False
        for text in texts:
            if skip:
                skip = False
                continue
            if text == "--run" or text.startswith("-r"):
                return True
            if text in _PHP_VALUE_OPTIONS:
                skip = True  # `php -d memory_limit=1G -r …`
                continue
            if text == "--" or not text.startswith("-") or text == "-":
                return False
        return False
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
    if _is_python(name):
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
    words = command.words[position + 1 :]
    texts = [word.text for word in words]
    if name == "script":
        return not _SCRIPT_INFO_OPTIONS.intersection(texts)
    if name == "cmd":
        return _cmd_script(texts) is None and "/?" not in texts
    known = _interpreter_options(name)
    if known is None:
        return False
    value_options, info_options = known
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
            # A script file, a module, or a command; `/dev/stdin` and `<(…)` are piped text.
            return bool(_STDIN_PATH.fullmatch(text)) or words[index].raw.startswith("<(")
        if shell and not text.startswith("--") and "s" in text[1:]:
            return True  # `bash -s` reads its commands from standard input
        if text in value_options:
            skip = True
            continue
        if _is_python(name) and text.startswith("-m"):
            return False
        if name == "php" and text.startswith("-f"):
            return False
    return True

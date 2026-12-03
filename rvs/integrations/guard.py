"""Deny commands that would expose a Ravenstash credential or weaken its storage.

This is defense in depth for agent shells, not a boundary: an agent with a
shell can find other ways. It reads only the command text.
"""

import os
from dataclasses import dataclass

from .detect import basename, prefix_assignments, tool_index
from .shell import Command, Word, assignment_name, is_assignment


GUARDED_VARIABLES = frozenset({"RVS_TOKEN", "RVS_CREDENTIAL_STORE", "RVS_HOME"})
CREDENTIAL_FILES = frozenset(
    {"credentials.json", "credentials.key", "credentials.plaintext.json", "credentials.vault"}
)
KEYRING_SERVICE = "rvs"
PASS_PREFIX = "ravenstash"

_RVS = frozenset({"rvs", "ravenstash"})
_RVS_WRAPPERS = frozenset(
    {"pip", "uv", "twine", "python", "npm", "pnpm", "mvn", "docker", "helm", "oras"}
)
_STORAGE_CHANGES = frozenset({"set", "setup", "change-passphrase"})
_EXPORTERS = frozenset({"export", "declare", "typeset", "local", "readonly"})
# Programs and shell commands that print the environment they were started with.
_ENVIRONMENT_PROGRAMS = frozenset({"printenv", "env"})
_ENVIRONMENT_BUILTINS = frozenset(
    {"set", "export", "export -p", "declare", "declare -p", "declare -x", "compgen -e"}
    | {"compgen -v", "typeset -x", "Get-ChildItem Env:", "gci env:"}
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
    if position is None or position >= len(command.words):
        return None
    name = basename(command.words[position].text)
    args = command.words[position + 1 :]
    texts = [word.text for word in args]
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
        tool_at = texts.index(path[0])
        for text in texts[tool_at + 1 :]:
            if basename(text) in _ENVIRONMENT_PROGRAMS or text.strip() in _ENVIRONMENT_BUILTINS:
                return "it prints the environment that holds the wrapper's credential"
            if any(marker in text for marker in _ENVIRONMENT_READS):
                return "it reads the wrapper's credential from the environment or netrc file"
    return None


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


def _rvs_home_markers() -> tuple[str, ...]:
    markers = [".rvs", "RVS_HOME"]
    configured = os.environ.get("RVS_HOME")
    if configured:
        markers.append(configured.replace("\\", "/").rstrip("/"))
    return tuple(markers)


def _in_rvs_home(path: str) -> bool:
    normalized = path.replace("\\", "/")
    parts = normalized.split("/")
    markers = _rvs_home_markers()
    if any(part in {".rvs", "$RVS_HOME", "${RVS_HOME}"} for part in parts):
        return True
    return any(marker.startswith("/") and normalized.startswith(marker) for marker in markers)


def _names_credential_file(word: Word, *, in_rvs_home: bool) -> bool:
    for text in {word.text, word.raw}:
        normalized = text.replace("\\", "/")
        if "password-store/" in normalized and f"/{PASS_PREFIX}" in normalized:
            return True
        name = normalized.rsplit("/", 1)[-1].strip("'\"")
        directory = normalized[: len(normalized) - len(name)]
        glob = any(char in name for char in "*?[")
        if name in CREDENTIAL_FILES or (glob and (name.startswith("cred") or name[:1] in "*?[")):
            if "/" in normalized and _in_rvs_home(directory):
                return True
            if "/" not in normalized and in_rvs_home and name in CREDENTIAL_FILES:
                return True
    return False


def _changes_into_rvs_home(command: Command) -> bool:
    position = tool_index(command)
    if position is None or position >= len(command.words):
        return False
    if basename(command.words[position].text) not in {"cd", "pushd"}:
        return False
    return any(_in_rvs_home(word.raw) for word in command.words[position + 1 :])

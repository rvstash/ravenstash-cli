"""Find package-manager invocations and the `rvs` command that replaces them.

Detection reads only the command text. It recognizes the forms an agent
reaches for (tool paths, command prefixes, aliases, global options before the
subcommand, and launchers) but makes no attempt to see through shell
indirection, which stays a documented coverage limit.
"""

import os
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from ..identity import ALL_COMMANDS, COMMAND
from .shell import Command, ShellSyntaxError, Word, assignment_name, is_assignment, split


if TYPE_CHECKING:
    from collections.abc import Callable, Collection


Action = Literal["redirect", "advise"]


@dataclass(frozen=True)
class Invocation:
    """A detected package-manager invocation."""

    action: Action
    tool: str
    original: str
    # The full `rvs` command, prefixes kept; `None` when no wrapper exists.
    suggestion: str | None = None
    # The command runs code (tests, scripts, a downloaded tool) after fetching.
    runs_code: bool = False
    # Why an advise-only invocation is not redirected.
    note: str = ""
    # The suggestion runs the same thing with only `rvs` added: no prefix such as
    # `sudo`, no tool path, and no dropped interpreter option. Only such an
    # invocation may be rewritten in place.
    exact: bool = True
    # The `rvs` form without its prefixes when the tool runs under `rvs secrets
    # run`, which removes Ravenstash credentials from the program it starts.
    under_secrets_run: str | None = None


@dataclass(frozen=True)
class Analysis:
    commands: tuple[Command, ...]
    invocations: tuple[Invocation, ...]
    # An install keyword appears where the splitter cannot place it.
    uncertain: bool = False
    parse_error: str | None = None
    # One command with no operator, substitution, redirection, assignment, or
    # reserved word.
    simple: bool = False


# ── helpers ───────────────────────────────────────────────────────────────────


def basename(text: str) -> str:
    name = text.replace("\\", "/").rsplit("/", 1)[-1].lower()
    for suffix in (".exe", ".cmd", ".bat"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def is_static(word: Word) -> bool:
    """Whether *word* names a fixed program: literal, or a literal path under `~/`."""
    if word.literal:
        return True
    rest = word.raw[2:]
    return word.raw.startswith("~/") and not any(char in rest for char in "$`*?[{~'\"\\")


def subcommand_index(args: list[Word], value_options: frozenset[str]) -> int | None:
    """Return the index of the first positional argument, skipping options and their values."""
    index = 0
    while index < len(args):
        text = args[index].text
        if text == "--":
            return index + 1 if index + 1 < len(args) else None
        if text.startswith("-") and text != "-":
            index += 2 if text in value_options else 1
            continue
        return index
    return None


def _options_before(args: list[Word], stop: int | None) -> list[str]:
    return [word.text for word in args[: len(args) if stop is None else stop]]


# Commands that run the command after their own options.
_ENV_VALUE_OPTIONS = frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"})
_SUDO_VALUE_OPTIONS = frozenset(
    {"-u", "--user", "-g", "--group", "-h", "--host", "-p", "--prompt", "-C", "--close-from"}
    | {"-D", "--chdir", "-r", "--role", "-t", "--type", "-T", "--command-timeout", "-U"}
    | {"--other-user"}
)
_XARGS_VALUE_OPTIONS = frozenset(
    {"-a", "--arg-file", "-d", "--delimiter", "-E", "-I", "-L", "-n", "--max-args", "-P"}
    | {"--max-procs", "-s", "--max-chars", "--process-slot-var"}
)
_TIMEOUT_VALUE_OPTIONS = frozenset({"-s", "--signal", "-k", "--kill-after"})
_TIME_VALUE_OPTIONS = frozenset({"-f", "--format", "-o", "--output"})
_NICE_VALUE_OPTIONS = frozenset({"-n", "--adjustment"})
_EXEC_VALUE_OPTIONS = frozenset({"-a"})
_STDBUF_VALUE_OPTIONS = frozenset({"-i", "-o", "-e"})
_IONICE_VALUE_OPTIONS = frozenset({"-c", "--class", "-n", "--classdata", "-p", "--pid"})
_WATCH_VALUE_OPTIONS = frozenset({"-n", "--interval", "-q", "--equexit", "-s", "--shotsdir"})
_STRACE_VALUE_OPTIONS = frozenset(
    {"-a", "-b", "-e", "-E", "-I", "-o", "-O", "-p", "-P", "-s", "-S", "-u", "-U", "-X"}
    | {"--output", "--attach", "--trace-path", "--string-limit", "--summary-sort-by"}
    | {"--user", "--env", "--interruptible", "--trace", "--signal", "--status", "--columns"}
    | {"--summary-columns", "--const-print-style", "--detach-on", "--trace-fds"}
)
_LTRACE_VALUE_OPTIONS = frozenset(
    {"-a", "--align", "-A", "-D", "--debug", "-e", "-F", "--config", "-l", "--library", "-n"}
    | {"--indent", "-o", "--output", "-p", "-s", "-u", "-w", "--where", "-x"}
)
_FLOCK_VALUE_OPTIONS = frozenset({"-w", "--wait", "--timeout", "-E", "--conflict-exit-code"})
_CHROOT_VALUE_OPTIONS = frozenset({"--userspec", "--groups"})
_PREFIX_VALUE_OPTIONS = {
    "env": _ENV_VALUE_OPTIONS,
    "sudo": _SUDO_VALUE_OPTIONS,
    "doas": _SUDO_VALUE_OPTIONS,
    "xargs": _XARGS_VALUE_OPTIONS,
    "timeout": _TIMEOUT_VALUE_OPTIONS,
    "time": _TIME_VALUE_OPTIONS,
    "nice": _NICE_VALUE_OPTIONS,
    "exec": _EXEC_VALUE_OPTIONS,
    "stdbuf": _STDBUF_VALUE_OPTIONS,
    "ionice": _IONICE_VALUE_OPTIONS,
    "command": frozenset(),
    "nohup": frozenset(),
    "setsid": frozenset(),
    "watch": _WATCH_VALUE_OPTIONS,
    "strace": _STRACE_VALUE_OPTIONS,
    "ltrace": _LTRACE_VALUE_OPTIONS,
    "flock": _FLOCK_VALUE_OPTIONS,
    "chroot": _CHROOT_VALUE_OPTIONS,
    "unbuffer": frozenset(),
    # A multi-call binary: `busybox env` runs its `env`.
    "busybox": frozenset(),
}
# Words a prefix reads after its options and before the program: the duration
# of `timeout`, the lock file of `flock`, and the new root of `chroot`.
_PREFIX_OPERANDS = {"timeout": 1, "flock": 1, "chroot": 1}


# The commands of every channel (`rvs`, `ravenstash`, `rvs-insiders`).
CLI_NAMES = ALL_COMMANDS
# Programs that print what the program after them reads and writes.
TRACERS = frozenset({"strace", "ltrace"})
HELP_OPTIONS = frozenset({"--help", "-h"})
_ROOT_JSON = "--json"
_END_OF_OPTIONS = "--"
SECRETS_GROUP = "secrets"


def rvs_command_index(words: list[Word], start: int = 0) -> int:
    """Return the index of the command word when ``words[start:]`` follow `rvs`.

    Click's root group reads any number of ``--json`` flags and one ``--``
    before the command, so ``rvs --json --json -- secrets`` runs the group too.
    """
    index = start
    while index < len(words) and words[index].text == _ROOT_JSON:
        index += 1
    if index < len(words) and words[index].text == _END_OF_OPTIONS:
        index += 1
    return index


def secrets_arguments(words: list[Word], start: int = 0) -> int | None:
    """Return the index after ``secrets`` when ``words[start:]`` follow `rvs` and name it."""
    index = rvs_command_index(words, start)
    if index < len(words) and words[index].text == SECRETS_GROUP:
        return index + 1
    return None


def secrets_run_end(words: list[Word], start: int = 0) -> int | None:
    """Return the index after ``--`` when *words* start ``rvs [--json] secrets run … --``.

    `rvs secrets run` splits its command line at the first ``--``: what follows
    is the program it starts, with the secrets in its environment. A ``--``
    between ``secrets`` and ``run`` only ends the group's options.
    """
    if start >= len(words) or not is_static(words[start]):
        return None
    if basename(words[start].text) not in CLI_NAMES:
        return None
    index = secrets_arguments(words, start + 1)
    if index is None:
        return None
    if index < len(words) and words[index].text == _END_OF_OPTIONS:
        index += 1
    if index >= len(words) or words[index].text != "run":
        return None
    for position in range(index + 1, len(words)):
        if words[position].text == _END_OF_OPTIONS:
            return position + 1
    return None


def tool_index(command: Command, *, through_secrets_run: bool = False) -> int | None:
    """Return the index of the word that names the program, after prefixes.

    ``None`` means the command runs nothing, for example ``command -v pip``.
    With *through_secrets_run*, `rvs secrets run [options] --` is one more
    prefix: the program after it is the one that runs.
    """
    words = command.words
    index = 0
    while index < len(words):
        if through_secrets_run and (end := secrets_run_end(words, index)) is not None:
            index = end
            continue
        name = basename(words[index].text) if is_static(words[index]) else ""
        value_options = _PREFIX_VALUE_OPTIONS.get(name)
        if value_options is None:
            return index
        index += 1
        while index < len(words):
            text = words[index].text
            if text == "--":
                index += 1
                break
            if name == "command" and text in {"-v", "-V"}:
                return None
            if text.startswith("-") and text != "-":
                index += 2 if text in value_options else 1
            elif name == "env" and is_assignment(words[index]):
                index += 1
            else:
                break
        index = min(index + _PREFIX_OPERANDS.get(name, 0), len(words))
    return None


def prefix_assignments(command: Command, position: int | None = None) -> list[tuple[str, str]]:
    """Return ``NAME=value`` pairs set for the program: leading ones and `env` arguments.

    *position* is the program's index when the caller found it another way.
    """
    found = [(assignment_name(word), word.text.split("=", 1)[1]) for word in command.assignments]
    if position is None:
        position = tool_index(command)
    for word in command.words[: len(command.words) if position is None else position]:
        if is_assignment(word):
            found.append((assignment_name(word), word.text.split("=", 1)[1]))
    return found


def _truthy(value: str) -> bool:
    return value.strip().lower() in {"1", "true", "yes", "on"}


# ── tool tables ───────────────────────────────────────────────────────────────

_PIP_GLOBAL_VALUE_OPTIONS = frozenset(
    {"--log", "--log-file", "--cache-dir", "--proxy", "--retries", "--timeout"}
    | {"--exists-action", "--trusted-host", "--cert", "--client-cert", "--python"}
    | {"--use-feature", "--use-deprecated", "--keyring-provider", "--resume-retries"}
)
_PIP_INSTALL_VALUE_OPTIONS = _PIP_GLOBAL_VALUE_OPTIONS | frozenset(
    {"-r", "--requirement", "-c", "--constraint", "-e", "--editable", "-t", "--target"}
    | {"--platform", "--python-version", "--implementation", "--abi", "--root", "--prefix"}
    | {"--src", "--upgrade-strategy", "-C", "--config-settings", "--global-option"}
    | {"--no-binary", "--only-binary", "--progress-bar", "--report", "-i", "--index-url"}
    | {"--extra-index-url", "-f", "--find-links", "--build-constraint", "--group", "-d"}
    | {"--dest", "-w", "--wheel-dir", "--output", "--uploaded-prior-to"}
)
_PIP_SUBCOMMANDS = frozenset({"install", "download", "wheel", "lock"})
_PIP_INDEXED_FILES = frozenset({"-r", "--requirement", "-c", "--constraint", "-e", "--editable"})
_VCS_PREFIXES = ("git+", "hg+", "svn+", "bzr+")

_UV_VALUE_OPTIONS = frozenset(
    {"--directory", "--project", "--cache-dir", "--config-file", "--color", "--python", "-p"}
    | {"--python-preference", "--allow-insecure-host", "--index", "--default-index"}
    | {"--index-url", "-i", "--extra-index-url", "--find-links", "-f", "--index-strategy"}
    | {"--keyring-provider", "--with", "--with-editable", "--with-requirements", "-w"}
    | {"--package", "--extra", "--group", "--only-group", "--no-group", "--env-file"}
    | {"--upgrade-package", "-P", "--reinstall-package", "--refresh-package"}
    | {"--no-binary-package", "--no-build-package", "--config-setting", "-C"}
    | {"--exclude-newer", "--exclude-newer-package", "--prerelease", "--resolution"}
    | {"--link-mode", "--python-platform", "--fork-strategy", "--from", "--script", "-s"}
    | {"--no-sources-package", "--constraints", "-c", "--overrides", "--build-constraints"}
    | {"-b", "-r", "--requirements", "--requirement", "--target", "--prefix", "-o"}
    | {"--output-file", "--rev", "--tag", "--branch", "--optional", "--dev-group", "--bounds"}
    | {"--preview-features", "--python-fetch", "--trusted-host"}
)
# `uv build` installs build requirements in an isolated environment.
_UV_INSTALLS = frozenset({"add", "remove", "sync", "lock", "build"})
_UV_PIP_INSTALLS = frozenset({"install", "sync", "compile"})
_UV_TOOL_INSTALLS = frozenset({"install", "upgrade"})

_NPM_VALUE_OPTIONS = frozenset(
    {"--registry", "--userconfig", "--globalconfig", "--prefix", "-C", "--cache"}
    | {"--loglevel", "--location", "-L", "--workspace", "-w", "--otp", "--tag", "--access"}
    | {"--scope", "--auth-type", "--package", "-p", "--call", "-c", "--omit", "--include"}
    | {"--install-strategy", "--before", "--node-options", "--script-shell", "--os", "--cpu"}
    | {"--libc"}
)
_NPM_INSTALLS = frozenset(
    {"install", "i", "in", "ins", "inst", "insta", "instal", "isnt", "isnta", "isntal"}
    | {"isntall", "add", "install-test", "it", "ci", "clean-install", "ic", "install-clean"}
    | {"isntall-clean", "cit", "install-ci-test", "clean-install-test", "sit", "update"}
    | {"up", "upgrade", "udpate", "dedupe", "ddp"}
)
_NPM_EXECS = frozenset({"exec", "x", "exe"})
_NPM_INITS = frozenset({"init", "create", "innit"})
_NPM_NO_FETCH = frozenset({"--offline", "--no", "--no-install", "--yes=false"})

_PNPM_VALUE_OPTIONS = frozenset(
    {"--registry", "--filter", "-F", "--filter-prod", "--dir", "-C", "--loglevel"}
    | {"--reporter", "--tag", "--access", "--otp", "--publish-branch", "--store-dir"}
    | {"--workspace-concurrency", "--virtual-store-dir", "--modules-dir", "--lockfile-dir"}
    | {"--cache-dir", "--global-dir", "--package"}
)
_PNPM_INSTALLS = frozenset(
    {"install", "i", "add", "update", "up", "upgrade", "fetch", "dedupe", "install-test", "it"}
    | {"import"}
)
_PNPM_RUNS = frozenset({"dlx", "create"})

_MVN_VALUE_OPTIONS = frozenset(
    {"-f", "--file", "-s", "--settings", "-gs", "--global-settings", "-t", "--toolchains"}
    | {"-gt", "--global-toolchains", "-P", "--activate-profiles", "-pl", "--projects"}
    | {"-rf", "--resume-from", "-T", "--threads", "-l", "--log-file", "-b", "--builder"}
    | {"-D", "--define", "-emp", "--encrypt-master-password", "-ep", "--encrypt-password"}
    | {"--color"}
)
_MVN_NO_RESOLVE = frozenset({"-v", "--version", "-version", "-h", "--help", "-o", "--offline"})

_GRADLE_NO_RESOLVE = frozenset({"-v", "--version", "-h", "--help", "-?", "--offline"})

_PIP_NAME = re.compile(r"pip(\d+(\.\d+)*)?")
_PYTHON_NAME = re.compile(r"python(\d+(\.\d+)*)?t?")

_NO_WRAPPER_NOTE = (
    "`{tool}` has no rvs wrapper, so this install does not go through the user's "
    "Ravenstash mirror. It is not blocked; tell the user if mirror protection matters here."
)
_ARCHIVE_NOTE = (
    "This pip install downloads a direct archive URL, which rvs cannot route through a "
    "Ravenstash mirror, so it is not rerouted. Tell the user if mirror protection matters here."
)
_DYNAMIC_NOTE = (
    "the hook cannot tell what `{command}` runs. If it installs packages, run it through "
    "rvs (`rvs {tool} …`) so packages are fetched through the user's Ravenstash mirror."
)
_MVNW_NOTE = (
    "`rvs mvn` runs the Maven on PATH, not the version this Maven wrapper pins. If that "
    "Maven is acceptable, run `{suggestion}` so the build resolves through the user's "
    "Ravenstash repository or mirror; otherwise this build is not rerouted."
)


# ── detection ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Context:
    command: Command
    position: int
    env: dict[str, str]
    cwd: str | None = None

    @property
    def tool_word(self) -> Word:
        return self.command.words[self.position]

    @property
    def args(self) -> list[Word]:
        return self.command.words[self.position + 1 :]

    def original(self) -> str:
        return self.command.source()

    def suggest(self, tokens: list[str]) -> str:
        """Return the `rvs` command, keeping assignments and prefixes as written."""
        kept = [word.raw for word in (*self.command.assignments, *self.command.words)]
        return " ".join([*kept[: len(self.command.assignments) + self.position], *tokens])

    def raw_args(self, start: int = 0) -> list[str]:
        return [word.raw for word in self.args[start:]]

    def asks_help(self) -> bool:
        args = [word.text for word in self.args]
        end = args.index("--") if "--" in args else len(args)
        return bool(HELP_OPTIONS.intersection(args[:end]))

    def redirect(
        self,
        tool: str,
        tokens: list[str],
        *,
        runs_code: bool = False,
        exact: bool = True,
        keeps_path: bool = False,
    ) -> Invocation:
        """Return a redirect to *tokens*.

        The suggestion is exact only when it runs the same thing with `rvs`
        added: no prefix, no `--help` (which `rvs` would answer itself), and no
        tool path unless *keeps_path* says the suggestion keeps it.
        """
        has_path = "/" in self.tool_word.text.replace("\\", "/")
        # `rvs secrets run … --` alone before the tool keeps the rewrite exact.
        bare = self.position in {0, secrets_run_end(self.command.words)}
        return Invocation(
            action="redirect",
            tool=tool,
            original=self.original(),
            suggestion=self.suggest(tokens),
            runs_code=runs_code,
            exact=exact and bare and (keeps_path or not has_path),
            under_secrets_run=" ".join(tokens) if self.under_secrets_run else None,
        )

    @property
    def under_secrets_run(self) -> bool:
        words = self.command.words
        return any(secrets_run_end(words, index) is not None for index in range(self.position))

    def advise(self, tool: str, note: str, suggestion: str | None = None) -> Invocation:
        return Invocation(
            action="advise",
            tool=tool,
            original=self.original(),
            suggestion=suggestion,
            note=note,
            exact=False,
        )


def detect(
    command: Command, cwd: str | None = None, formats: Collection[str] = ()
) -> Invocation | None:
    """Return the package-manager invocation in *command*, if any.

    *cwd* resolves a relative tool path when looking for the interpreter next
    to a pip; it is only read, never trusted for anything else. *formats* are the
    optional formats in use, whose tools are detected too.
    """
    position = tool_index(command, through_secrets_run=True)
    if position is None or position >= len(command.words):
        return None
    word = command.words[position]
    if not is_static(word):
        return None
    prefixes = command.words[:position]
    if any(is_static(prefix) and basename(prefix.text) in TRACERS for prefix in prefixes):
        # Under a tracer, the `rvs` form would show the credentials rvs passes on.
        return None
    context = _Context(command, position, dict(prefix_assignments(command, position)), cwd)
    name = basename(word.text)
    if name in CLI_NAMES:
        return None
    if _PIP_NAME.fullmatch(name):
        interpreter, verified = _pip_python(word, cwd)
        found = _pip(context, interpreter=interpreter, exact=verified)
    elif _PYTHON_NAME.fullmatch(name) or name == "py":
        found = _python(context)
    elif (handler := _handler(name, formats)) is not None:
        found = handler(context) or _dynamic_subcommand(context)
    else:
        return None
    if found is not None and found.action == "redirect" and not found.runs_code:
        # `pip install --help` fetches nothing, and `rvs pip install --help`
        # would show the wrapper's help. A runner's `-h` may be the program's.
        if context.asks_help():
            return None
    return found


def _handler(name: str, formats: Collection[str]) -> _Handler | None:
    if name in _HANDLERS or not formats:
        return _HANDLERS.get(name)
    from . import format_tools

    return format_tools.handler(name, formats)


def _dynamic_subcommand(context: _Context) -> Invocation | None:
    """Advise when a package manager's subcommand is an expansion, as in `npm $CMD`."""
    first = subcommand_index(context.args, frozenset())
    if first is None or context.args[first].literal:
        return None
    tool = basename(context.tool_word.text)
    return context.advise(tool, _DYNAMIC_NOTE.format(command=context.original(), tool=tool))


def _pip_python(word: Word, cwd: str | None) -> tuple[str | None, bool]:
    """Return the interpreter whose pip *word* names, and whether that is certain.

    `pip` and `pip3` on PATH need no interpreter: `rvs pip` runs the first of
    them on PATH. `pip3.12` on PATH is `python3.12`'s pip.
    A pip named by path uses the interpreter in the same directory: the
    first of `pythonX.Y`, `pythonX`, and `python` that exists there, or
    `python.exe` in a Windows `Scripts` directory.
    """
    text = word.text.replace("\\", "/")
    directory, _, name = text.rpartition("/")
    match = re.fullmatch(r"pip((\d+)(\.\d+)*)?(\.exe)?", name, flags=re.IGNORECASE)
    if match is None:
        return None, False
    version, major, windows = match.group(1) or "", match.group(2) or "", match.group(4) or ""
    if not directory:
        return (f"python{version}", True) if "." in version else (None, True)
    if windows or directory.lower().endswith("/scripts"):
        candidates = ["python.exe"]
    else:
        candidates = list(
            dict.fromkeys(name for name in (f"python{version}", f"python{major}", "python") if name)
        )
    base = Path(cwd or os.getcwd())
    for candidate in candidates:
        path = Path(f"{directory}/{candidate}").expanduser()
        if (base / path).is_file():
            return _interpreter_word(word, name, candidate), True
    # Not found from here (the command may change directory first): suggest the
    # likeliest interpreter, but never rewrite with it.
    return _interpreter_word(word, name, candidates[0]), False


def _interpreter_word(word: Word, pip_name: str, python: str) -> str:
    """Return *word* with its pip file name replaced by *python*, as shell text."""
    raw = word.raw
    if raw.endswith(pip_name):
        return raw[: len(raw) - len(pip_name)] + python
    return shlex.quote(word.text[: len(word.text) - len(pip_name)] + python)


def _pip(
    context: _Context, *, interpreter: str | None, exact: bool, args_start: int = 0
) -> Invocation | None:
    args = context.args[args_start:]
    sub = subcommand_index(args, _PIP_GLOBAL_VALUE_OPTIONS)
    if sub is None or args[sub].text not in _PIP_SUBCOMMANDS:
        return None
    if "--no-index" in [word.text for word in args]:
        return None  # It reaches no index.
    if args[sub].text == "install" and _only_archive_urls(args[sub + 1 :]):
        return context.advise("pip", _ARCHIVE_NOTE)
    tokens = [COMMAND, "pip"]
    if interpreter is not None:
        tokens += ["--rvs-python", interpreter]
    return context.redirect(
        "pip", tokens + context.raw_args(args_start), exact=exact, keeps_path=True
    )


def _only_archive_urls(args: list[Word]) -> bool:
    requirements: list[str] = []
    index = 0
    while index < len(args):
        text = args[index].text
        if text in _PIP_INDEXED_FILES or text.startswith(
            ("--requirement=", "--constraint=", "--editable=")
        ):
            return False
        if text.startswith("-") and text != "-":
            index += 2 if text in _PIP_INSTALL_VALUE_OPTIONS else 1
            continue
        requirements.append(text)
        index += 1
    return bool(requirements) and all(
        "://" in text and not text.lstrip().startswith(_VCS_PREFIXES) for text in requirements
    )


_PYTHON_VALUE_OPTIONS = frozenset({"-X", "-W", "--check-hash-based-pycs"})


def _python(context: _Context) -> Invocation | None:
    args = context.args
    index = 0
    while index < len(args):
        text = args[index].text
        if text == "-m" and index + 1 < len(args):
            module, start = args[index + 1].text, index + 2
            break
        if text.startswith("-m") and len(text) > 2:
            module, start = text[2:], index + 1
            break
        if text.startswith("-c") or text in {"-", "--"} or not text.startswith("-"):
            return None
        index += 2 if text in _PYTHON_VALUE_OPTIONS else 1
    else:
        return None
    # Interpreter options (`-I`, `-X utf8`) and the `py -3.12` launcher are not
    # carried into the `rvs` form, so it is not an exact replacement.
    plain = index == 0 and basename(context.tool_word.text) != "py"
    if module == "pip":
        return _pip(context, interpreter=context.tool_word.raw, exact=plain, args_start=start)
    if module == "build":
        # `rvs python` runs the active environment's `python`, not a named one.
        same = plain and basename(context.tool_word.text) == "python"
        return _build(context, start, exact=same)
    return None


def _build(context: _Context, start: int, *, exact: bool = True) -> Invocation | None:
    rest = [word.text for word in context.args[start:]]
    # Without isolation, build installs nothing.
    if "-n" in rest or "--no-isolation" in rest:
        return None
    tokens = [COMMAND, "python", "-m", "build", *context.raw_args(start)]
    return context.redirect("build", tokens, exact=exact)


def _uv_offline(context: _Context, options: list[str]) -> bool:
    if "--offline" in options or "--no-index" in options:
        return True
    return _truthy(context.env.get("UV_OFFLINE", ""))


def _uv(context: _Context) -> Invocation | None:
    args = context.args
    sub = subcommand_index(args, _UV_VALUE_OPTIONS)
    if sub is None:
        return None
    name = args[sub].text
    after = args[sub + 1 :]
    if name == "run":
        command_at = subcommand_index(after, _UV_VALUE_OPTIONS)
        options = _options_before(
            args, sub + 1 + (len(after) if command_at is None else command_at)
        )
        if _uv_offline(context, options) or "--no-sync" in options:
            return None
        if _truthy(context.env.get("UV_NO_SYNC", "")):
            return None
        return context.redirect("uv", [COMMAND, "uv", *context.raw_args()], runs_code=True)
    if _uv_offline(context, [word.text for word in args]):
        return None
    texts = [word.text for word in after]
    if name == "build" and "--no-build-isolation" in texts:
        return None
    if name in _UV_INSTALLS or (name == "venv" and "--seed" in texts):
        return context.redirect("uv", [COMMAND, "uv", *context.raw_args()])
    second = subcommand_index(after, _UV_VALUE_OPTIONS)
    action = after[second].text if second is not None else None
    if name == "pip" and action in _UV_PIP_INSTALLS:
        return context.redirect("uv", [COMMAND, "uv", *context.raw_args()])
    if name == "tool" and action in _UV_TOOL_INSTALLS:
        return context.redirect("uv", [COMMAND, "uv", *context.raw_args()])
    if name == "tool" and action == "run" and second is not None:
        command_at = subcommand_index(after[second + 1 :], _UV_VALUE_OPTIONS)
        if command_at is None:
            return None
        return context.redirect("uv", [COMMAND, "uv", *context.raw_args()], runs_code=True)
    return None


def _uvx(context: _Context) -> Invocation | None:
    args = context.args
    command_at = subcommand_index(args, _UV_VALUE_OPTIONS)
    if command_at is None or _uv_offline(context, _options_before(args, command_at)):
        return None
    return context.redirect(
        "uvx", [COMMAND, "uv", "tool", "run", *context.raw_args()], runs_code=True
    )


def _npm_offline(context: _Context, options: list[str]) -> bool:
    if _truthy(context.env.get("npm_config_offline", context.env.get("NPM_CONFIG_OFFLINE", ""))):
        return True
    return any(option in _NPM_NO_FETCH for option in options)


def _npm(context: _Context) -> Invocation | None:
    args = context.args
    sub = subcommand_index(args, _NPM_VALUE_OPTIONS)
    if sub is None:
        return None
    name = args[sub].text
    end = next((i for i, word in enumerate(args) if word.text == "--"), len(args))
    options = _options_before(args, end)
    second = subcommand_index(args[sub + 1 :], _NPM_VALUE_OPTIONS)
    audit_fix = name == "audit" and second is not None and args[sub + 1 + second].text == "fix"
    if name in _NPM_INSTALLS or audit_fix:
        if "--offline" in options or _npm_offline(context, []):
            return None
        return context.redirect("npm", [COMMAND, "npm", *context.raw_args()])
    if name in _NPM_EXECS:
        if _npm_offline(context, options):
            return None
        return context.redirect("npm", [COMMAND, "npm", *context.raw_args()], runs_code=True)
    if name in _NPM_INITS:
        initializer = subcommand_index(args[sub + 1 :], _NPM_VALUE_OPTIONS)
        if initializer is None or _npm_offline(context, options):
            return None
        return context.redirect("npm", [COMMAND, "npm", *context.raw_args()], runs_code=True)
    return None


def _npx(context: _Context) -> Invocation | None:
    args = context.args
    index = 0
    command_at: int | None = None
    has_call = False
    while index < len(args):
        text = args[index].text
        if text == "--":
            command_at = index + 1 if index + 1 < len(args) else None
            break
        if text.startswith("-") and text != "-":
            has_call = has_call or text in {"-c", "--call"} or text.startswith("--call=")
            index += 2 if text in _NPM_VALUE_OPTIONS else 1
            continue
        command_at = index
        break
    options = [word.text for word in args[: index if command_at is None else command_at]]
    if _npm_offline(context, options):
        return None
    raw = context.raw_args()
    if command_at is None:
        if not has_call:
            return None
        return context.redirect("npx", [COMMAND, "npm", "exec", *raw], runs_code=True)
    option_raw = [word for word in raw[:command_at] if word != "--"]
    tokens = [COMMAND, "npm", "exec", *option_raw, "--", *raw[command_at:]]
    return context.redirect("npx", tokens, runs_code=True)


def _pnpm(context: _Context) -> Invocation | None:
    args = context.args
    sub = subcommand_index(args, _PNPM_VALUE_OPTIONS)
    if sub is None:
        return None
    name = args[sub].text
    options = [word.text for word in args[:sub]] + [
        word.text for word in args[sub + 1 :] if word.text.startswith("-")
    ]
    if "--offline" in options:
        return None
    if name in _PNPM_INSTALLS:
        return context.redirect("pnpm", [COMMAND, "pnpm", *context.raw_args()])
    if name in _PNPM_RUNS:
        if subcommand_index(args[sub + 1 :], _PNPM_VALUE_OPTIONS) is None:
            return None
        return context.redirect("pnpm", [COMMAND, "pnpm", *context.raw_args()], runs_code=True)
    return None


def _pnpx(context: _Context) -> Invocation | None:
    if subcommand_index(context.args, _PNPM_VALUE_OPTIONS) is None:
        return None
    return context.redirect("pnpx", [COMMAND, "pnpm", "dlx", *context.raw_args()], runs_code=True)


def _maven_goal(context: _Context, no_resolve: frozenset[str]) -> bool:
    texts = [word.text for word in context.args]
    if any(text in no_resolve for text in texts):
        return False
    return subcommand_index(context.args, _MVN_VALUE_OPTIONS) is not None


def _mvn(context: _Context) -> Invocation | None:
    if not _maven_goal(context, _MVN_NO_RESOLVE):
        return None
    return context.redirect("mvn", [COMMAND, "mvn", *context.raw_args()])


def _mvnw(context: _Context) -> Invocation | None:
    if not _maven_goal(context, _MVN_NO_RESOLVE):
        return None
    suggestion = context.suggest([COMMAND, "mvn", *context.raw_args()])
    return context.advise("mvnw", _MVNW_NOTE.format(suggestion=suggestion), suggestion)


def _gradle(context: _Context) -> Invocation | None:
    texts = [word.text for word in context.args]
    if any(text in _GRADLE_NO_RESOLVE for text in texts):
        return None
    if subcommand_index(context.args, frozenset({"-p", "--project-dir", "-b", "-c"})) is None:
        return None
    return context.advise("gradle", _NO_WRAPPER_NOTE.format(tool=basename(context.tool_word.text)))


def _no_wrapper(subcommands: frozenset[str] | None, value_options: frozenset[str] = frozenset()):
    """Advise for a tool without a wrapper when it runs one of *subcommands*.

    ``None`` in *subcommands* also matches the tool run with no subcommand.
    """

    def handler(context: _Context) -> Invocation | None:
        sub = subcommand_index(context.args, value_options)
        name = context.args[sub].text if sub is not None else None
        if subcommands is not None and name not in subcommands:
            return None
        if "--offline" in [word.text for word in context.args]:
            return None
        return context.advise(
            basename(context.tool_word.text),
            _NO_WRAPPER_NOTE.format(tool=basename(context.tool_word.text)),
        )

    return handler


_YARN = frozenset({"install", "add", "up", "upgrade", "dlx", "create", "global"})
_BUN = frozenset({"add", "install", "i", "update", "x", "create", "a"})
_POETRY = frozenset({"add", "install", "update", "lock", "sync"})
_PIPX = frozenset({"install", "run", "inject", "upgrade", "upgrade-all", "reinstall"})
_PIPX = _PIPX | {"reinstall-all", "install-all"}


def _yarn(context: _Context) -> Invocation | None:
    sub = subcommand_index(context.args, frozenset({"--cwd", "--modules-folder", "--cache-folder"}))
    if sub is not None and context.args[sub].text not in _YARN:
        return None
    return context.advise("yarn", _NO_WRAPPER_NOTE.format(tool="yarn"))


type _Handler = Callable[[_Context], Invocation | None]
_HANDLERS: dict[str, _Handler] = {
    "pyproject-build": lambda context: _build(context, 0, exact=False),
    "uv": _uv,
    "uvx": _uvx,
    "npm": _npm,
    "npx": _npx,
    "pnpm": _pnpm,
    "pnpx": _pnpx,
    "mvn": _mvn,
    "mvnw": _mvnw,
    "gradle": _gradle,
    "gradlew": _gradle,
    "yarn": _yarn,
    "yarnpkg": _yarn,
    "bun": _no_wrapper(_BUN, frozenset({"--cwd", "-c", "--config"})),
    "bunx": _no_wrapper(None),
    "poetry": _no_wrapper(_POETRY, frozenset({"-C", "--directory", "-P", "--project"})),
    "pipx": _no_wrapper(_PIPX),
}


# ── whole commands ────────────────────────────────────────────────────────────

_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash"})
_INSTALL_KEYWORD = re.compile(
    r"(?<![\w.-])(pip[0-9.]*|uvx?|npx|npm|pnpm|pnpx|yarn|bunx?|poetry|pipx|mvnw?|gradlew?"
    r"|pyproject-build)(?![\w-])|-m\s*build\b",
    re.IGNORECASE,
)
_MAX_NESTING = 4


def has_install_keyword(text: str, formats: Collection[str] = ()) -> bool:
    if _INSTALL_KEYWORD.search(text) is not None:
        return True
    if not formats:
        return False
    from . import format_tools

    return format_tools.has_keyword(text, formats)


def _shell_string(command: Command, position: int) -> Word | bool:
    """Return the `-c` string of a shell invocation, ``True`` when it reads a script or stdin."""
    args = command.words[position + 1 :]
    index = 0
    while index < len(args):
        text = args[index].text
        if text == "--":
            break
        if text.startswith("-") and not text.startswith("--") and "c" in text[1:]:
            return args[index + 1] if index + 1 < len(args) else True
        if text in {"-o", "+o", "--rcfile", "--init-file"}:
            index += 2
            continue
        if not text.startswith(("-", "+")):
            break
        index += 1
    return True


def expand(commands: list[Command], depth: int = 0) -> tuple[list[Command], bool]:
    """Add the commands inside literal `sh -c` strings and `eval` arguments.

    Returns the commands and whether any part could not be read: a command
    named by a variable, `eval` of an expansion, a shell reading a script or
    stdin, or `source`.
    """
    found: list[Command] = []
    indirect = False
    for command in commands:
        found.append(command)
        position = tool_index(command, through_secrets_run=True)
        if position is None or position >= len(command.words):
            continue
        word = command.words[position]
        if not is_static(word):
            indirect = True
            continue
        name = basename(word.text)
        inner_text: str | None = None
        if name == "eval":
            inner = command.words[position + 1 :]
            if all(part.literal for part in inner):
                inner_text = " ".join(part.text for part in inner)
            else:
                indirect = True
        elif name in _SHELLS:
            string = _shell_string(command, position)
            if isinstance(string, Word):
                inner_text = string.text
            else:
                indirect = True
        elif name in {"source", "."}:
            indirect = True
        if inner_text is None:
            continue
        if depth >= _MAX_NESTING:
            indirect = True
            continue
        try:
            inner_commands = split(inner_text).commands
        except ShellSyntaxError:
            indirect = True
            continue
        for inner_command in inner_commands:
            inner_command.nested = True
        more, more_indirect = expand(inner_commands, depth + 1)
        found.extend(more)
        indirect = indirect or more_indirect
    return found, indirect


def analyze(text: str, cwd: str | None = None, formats: Collection[str] = ()) -> Analysis:
    """Split *text* and detect every package-manager invocation in it.

    The tools of Cargo, NuGet, Go, and Composer count only for the *formats* in use.
    """
    try:
        script = split(text)
    except ShellSyntaxError as exc:
        return Analysis((), (), uncertain=has_install_keyword(text, formats), parse_error=str(exc))
    commands, indirect = expand(script.commands)
    invocations = tuple(
        found for command in commands if (found := detect(command, cwd, formats)) is not None
    )
    simple = (
        len(commands) == 1
        and script.operators == 0
        and not script.nested
        and not commands[0].assignments
        and commands[0].redirects == 0
        and not commands[0].nested
        and not commands[0].reserved
    )
    uncertain = indirect and not invocations and has_install_keyword(text, formats)
    return Analysis(tuple(commands), invocations, uncertain=uncertain, simple=simple)

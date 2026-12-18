"""What `rvs secrets run` gives the program it starts, and what it refuses.

The child starts from rvs's own environment without the variables that can
authenticate as rvs, then receives the secrets of one bundle read. A secret
whose name makes the program, or a tool it starts, load code, run a command,
trust another server, or read another configuration file is refused unless the
command line names it with ``--allow-env``. Secrets named ``RVS_*`` are never
injected. Names are compared ignoring case, and a name ending in ``*`` is a
prefix. ``tests/fixtures/run-refused-names.json`` holds the same list.

`run` is not a sandbox: other processes of the same user can read a child's
environment.
"""

import os
import re
import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ..identity import COMMAND
from ..subprocesses import ENVIRONMENT_TOO_LARGE
from .errors import PROTECTED_VARIABLE, SecretsError
from .trust import TRUST_LINK_ENV


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, MutableMapping, Sequence


# Ordered categories of names `run` refuses, and `export --format github-env` too.
REFUSED_NAMES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Dynamic loaders", ("LD_*", "DYLD_*", "GCONV_PATH", "GLIBC_TUNABLES")),
    (
        "Language runtimes",
        (
            "PYTHONPATH",
            "PYTHONHOME",
            "PYTHONSTARTUP",
            "PYTHONUSERBASE",
            "PYTHONWARNINGS",
            "NODE_OPTIONS",
            "NODE_PATH",
            "NODE_REPL_EXTERNAL_MODULE",
            "PERL5OPT",
            "PERL5LIB",
            "PERLLIB",
            "PERL5DB",
            "RUBYOPT",
            "RUBYLIB",
            "PHPRC",
            "PHP_INI_SCAN_DIR",
            "JAVA_TOOL_OPTIONS",
            "_JAVA_OPTIONS",
            "JDK_JAVA_OPTIONS",
            "CLASSPATH",
            "DOTNET_STARTUP_HOOKS",
            "CORECLR_ENABLE_PROFILING",
            "CORECLR_PROFILER",
            "CORECLR_PROFILER_PATH*",
            "COR_ENABLE_PROFILING",
            "COR_PROFILER",
            "COR_PROFILER_PATH",
        ),
    ),
    (
        "Shell startup",
        ("BASH_ENV", "PROMPT_COMMAND", "PS4", "SHELLOPTS", "BASHOPTS", "ZDOTDIR", "BASH_FUNC_*"),
    ),
    (
        "Command hooks",
        (
            "GIT_SSH",
            "GIT_SSH_COMMAND",
            "GIT_ASKPASS",
            "SSH_ASKPASS",
            "GIT_EXTERNAL_DIFF",
            "GIT_CONFIG*",
            "GIT_PROXY_COMMAND",
            "GIT_EXEC_PATH",
            "GIT_TEMPLATE_DIR",
            "GIT_DIR",
            "GIT_PAGER",
            "GIT_EDITOR",
            "GIT_SEQUENCE_EDITOR",
            "PAGER",
            "MANPAGER",
            "EDITOR",
            "VISUAL",
            "LESSOPEN",
            "LESSCLOSE",
            "BROWSER",
        ),
    ),
    (
        "Toolchain wrappers",
        (
            "CC",
            "CXX",
            "CPP",
            "LD",
            "CFLAGS",
            "CXXFLAGS",
            "CPPFLAGS",
            "LDFLAGS",
            "RUSTC",
            "RUSTC_WRAPPER",
            "RUSTC_WORKSPACE_WRAPPER",
            "RUSTFLAGS",
            "GOFLAGS",
            "MAVEN_OPTS",
            "GRADLE_OPTS",
            "JAVA_OPTS",
            "NPM_CONFIG_*",
        ),
    ),
    (
        "Package sources",
        (
            "PIP_INDEX_URL",
            "PIP_EXTRA_INDEX_URL",
            "PIP_FIND_LINKS",
            "UV_INDEX_URL",
            "UV_EXTRA_INDEX_URL",
            "UV_INDEX",
            "UV_DEFAULT_INDEX",
            "UV_FIND_LINKS",
        ),
    ),
    (
        "Tool configuration",
        (
            "KUBECONFIG",
            "AWS_CONFIG_FILE",
            "AWS_SHARED_CREDENTIALS_FILE",
            "PIP_CONFIG_FILE",
            "DOCKER_CONFIG",
        ),
    ),
    (
        "Network redirection and trust",
        (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "NODE_EXTRA_CA_CERTS",
            "SSL_CERT_FILE",
            "SSL_CERT_DIR",
            "REQUESTS_CA_BUNDLE",
            "CURL_CA_BUNDLE",
            "DOCKER_HOST",
        ),
    ),
    (
        "CI identity tokens",
        ("ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"),
    ),
    (
        "Session variables",
        (
            "HOME",
            "PATH",
            "PWD",
            "USER",
            "SHELL",
            "TERM",
            "TERMINFO",
            "MAIL",
            "XAUTHORITY",
            "PS1",
            "PS2",
            "XDG_*",
            "LC_*",
            "PATHEXT",
            "COMSPEC",
            "PSModulePath",
        ),
    ),
    ("Ravenstash", ("RVS_*",)),
)

# Secrets with this prefix are never injected; --allow-env never admits them.
RESERVED_PREFIX = "RVS_"

# Variables `run` also removes from the child, besides the control credentials
# every child loses. The short-lived RVS_NATIVE_TOKEN and RVS_NETRC are kept,
# so the native configuration snippets keep working in the program.
RUN_REMOVED_VARIABLES = ("RVS_GITHUB_TOKEN", "RVS_OCI_CREDENTIAL_FILE", TRUST_LINK_ENV)

POSIX_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

# Linux: one "KEY=VALUE\0" string (MAX_ARG_STRLEN), and the room left for
# arguments and environment together below the kernel's limit.
MAX_ARG_STRLEN = 131_072
ARG_MAX_HEADROOM = 4_096
FALLBACK_ARG_MAX = 131_072
POINTER_BYTES = 8
# Windows: one "NAME=VALUE" in UTF-16 code units.
WINDOWS_MAX_VARIABLE_UNITS = 32_767
SHOWN_NAMES = 10
EXPORT_HINT = (
    f"Use {COMMAND} secrets export --format json -o FILE and read the file in the program."
)


def _patterns() -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    exact: dict[str, str] = {}
    prefixes: list[tuple[str, str]] = []
    for _category, names in REFUSED_NAMES:
        for name in names:
            if name.endswith("*"):
                prefixes.append((name[:-1].upper(), name))
            else:
                exact[name.upper()] = name
    return exact, tuple(prefixes)


_EXACT, _PREFIXES = _patterns()


def refused_entry(key: str) -> str | None:
    """Return the refused-list entry that *key* matches, ignoring case, or ``None``."""
    upper = key.upper()
    if upper in _EXACT:
        return _EXACT[upper]
    return next((name for prefix, name in _PREFIXES if upper.startswith(prefix)), None)


def is_reserved(key: str) -> bool:
    """Whether *key* is an ``RVS_*`` name, which is never injected."""
    return key.upper().startswith(RESERVED_PREFIX)


def is_posix_name(key: str) -> bool:
    return POSIX_NAME_RE.fullmatch(key) is not None


def sort_keys(keys: Iterable[str]) -> list[str]:
    """Sort names ignoring case, as every listing of `rvs secrets` does."""
    return sorted(keys, key=lambda key: (key.lower(), key))


def shown(names: Sequence[str], limit: int = SHOWN_NAMES) -> str:
    """Join names for a message: at most *limit*, then "+N more"."""
    listed = ", ".join(names[:limit])
    if len(names) > limit:
        listed += f", +{len(names) - limit} more"
    return listed


def refuse_reserved(keys: Iterable[str]) -> None:
    reserved = sort_keys(key for key in keys if is_reserved(key))
    if reserved:
        raise SecretsError(
            "Secrets named RVS_* are reserved for the Ravenstash CLI and are never injected: "
            f"{shown(reserved, 20)}. Rename them.",
            code=PROTECTED_VARIABLE,
            details={"keys": reserved},
        )


def refuse_unadmitted(keys: Iterable[str], allowed: Collection[str]) -> None:
    admitted = {name.upper() for name in allowed}
    refused = sort_keys(
        key for key in keys if refused_entry(key) is not None and key.upper() not in admitted
    )
    if refused:
        raise SecretsError(
            f"Secrets named {shown(refused, 20)} can load code into the program or redirect "
            "its tools. Pass --allow-env NAME for each one you expect.",
            code=PROTECTED_VARIABLE,
            details={"keys": refused},
        )


def check_names(keys: Sequence[str], allowed: Collection[str]) -> None:
    """Refuse ``RVS_*`` secrets, then refused names the command line did not admit.

    Every secret of the bundle is checked, before ``--preserve-env`` applies,
    so the outcome never depends on the caller's environment.
    """
    refuse_reserved(keys)
    refuse_unadmitted(keys, allowed)


# ── the child environment ─────────────────────────────────────────────────────


def merge[Name: (str, bytes)](
    environment: MutableMapping[Name, Name],
    secrets: Iterable[tuple[Name, Name]],
    *,
    preserve: bool,
    ignore_case: bool,
) -> list[Name]:
    """Add *secrets* to *environment* in place; return the names already set.

    A secret replaces an inherited variable of the same name, unless
    *preserve* keeps the inherited one. Windows compares names ignoring case,
    and the secret's spelling replaces the inherited one.
    """

    def fold(name: Name) -> Name:
        return name.upper() if ignore_case else name

    names = {fold(name): name for name in environment}
    met: list[Name] = []
    for name, value in secrets:
        existing = names.get(fold(name))
        if existing is not None:
            met.append(name)
            if preserve:
                continue
            del environment[existing]
        environment[name] = value
        names[fold(name)] = name
    return met


@dataclass
class ChildEnvironment:
    """The environment for the program, and the names the notes mention."""

    variables: dict[bytes, bytes] | dict[str, str]
    replaced: list[str]
    non_posix: list[str]


def posix_environment(secrets: Sequence[tuple[str, str]], *, preserve: bool) -> ChildEnvironment:
    """Build the POSIX child environment as bytes, so inherited bytes stay unchanged."""
    from ..subprocesses import child_environment_bytes

    variables = child_environment_bytes(remove=RUN_REMOVED_VARIABLES)
    met = merge(
        variables,
        [(key.encode("utf-8"), value.encode("utf-8")) for key, value in secrets],
        preserve=preserve,
        ignore_case=False,
    )
    replaced = [] if preserve else sort_keys(name.decode("utf-8") for name in met)
    return ChildEnvironment(variables, replaced=replaced, non_posix=_non_posix(secrets))


def windows_environment(
    secrets: Sequence[tuple[str, str]],
    *,
    preserve: bool,
    inherited: Mapping[str, str] | None = None,
) -> ChildEnvironment:
    """Build the Windows child environment; names are merged ignoring case."""
    from ..subprocesses import child_environment

    variables = dict(child_environment() if inherited is None else inherited)
    removed = {name.upper() for name in RUN_REMOVED_VARIABLES}
    for name in [name for name in variables if name.upper() in removed]:
        del variables[name]
    met = merge(variables, list(secrets), preserve=preserve, ignore_case=True)
    replaced = [] if preserve else sort_keys(met)
    return ChildEnvironment(variables, replaced=replaced, non_posix=_non_posix(secrets))


def _non_posix(secrets: Sequence[tuple[str, str]]) -> list[str]:
    return sort_keys(key for key, _value in secrets if not is_posix_name(key))


def notes(child: ChildEnvironment) -> list[str]:
    """Notes about the environment; they name keys only, never values."""
    lines: list[str] = []
    if child.replaced:
        count = len(child.replaced)
        noun = "variable" if count == 1 else "variables"
        lines.append(
            f"Replaced {count} inherited {noun}: {shown(child.replaced)} "
            "(use --preserve-env to keep them)."
        )
    if child.non_posix:
        count = len(child.non_posix)
        if count == 1:
            lines.append(
                "1 secret has a name that is not a POSIX variable name (it contains . or -): "
                f"{shown(child.non_posix)}. It is set anyway."
            )
        else:
            lines.append(
                f"{count} secrets have names that are not POSIX variable names (contain . or "
                f"-): {shown(child.non_posix)}. They are set anyway."
            )
    return lines


# ── size checks ───────────────────────────────────────────────────────────────


def _kib(size: int) -> int:
    return -(-size // 1024)


def too_large(total: int, limit: int) -> SecretsError:
    """The `EnvironmentTooLarge` refusal for a whole environment."""
    return SecretsError(
        "The selected secrets are too large for a process environment "
        f"({_kib(total):,} KiB in total; the limit here is {limit // 1024:,} KiB). {EXPORT_HINT}",
        code=ENVIRONMENT_TOO_LARGE,
    )


def _variable_too_large(name: str, size: int) -> SecretsError:
    return SecretsError(
        f"{name} is too large for a process environment variable ({_kib(size):,} KiB; the "
        f"limit here is {MAX_ARG_STRLEN // 1024:,} KiB). {EXPORT_HINT}",
        code=ENVIRONMENT_TOO_LARGE,
    )


def _windows_too_long(name: str, units: int) -> SecretsError:
    return SecretsError(
        f"{name} is too long for a Windows environment variable ({units:,} UTF-16 units; the "
        f"limit is {WINDOWS_MAX_VARIABLE_UNITS:,}). {EXPORT_HINT}",
        code=ENVIRONMENT_TOO_LARGE,
    )


def arg_max() -> int | None:
    """The kernel's limit for arguments and environment together, when known."""
    try:
        value = os.sysconf("SC_ARG_MAX")
    except ValueError, OSError, AttributeError:
        return None
    return value if value > 0 else None


def argument_limit(maximum: int | None) -> int:
    return maximum - ARG_MAX_HEADROOM if maximum else FALLBACK_ARG_MAX


def posix_size(variables: Mapping[bytes, bytes], argv: Sequence[str]) -> int:
    """Bytes `execve` copies: every string with its NUL, and a pointer for each."""
    strings = sum(len(name) + len(value) + 2 for name, value in variables.items())
    strings += sum(len(os.fsencode(argument)) + 1 for argument in argv)
    return strings + POINTER_BYTES * (len(variables) + len(argv) + 2)


def check_posix_size(
    variables: Mapping[bytes, bytes],
    argv: Sequence[str],
    *,
    linux: bool,
    maximum: int | None,
) -> None:
    """Refuse an environment the kernel would reject with ``E2BIG``.

    Linux limits each ``KEY=VALUE`` string to 128 KiB; every POSIX system
    limits arguments and environment together.
    """
    if linux:
        for name, value in sorted(variables.items()):
            size = len(name) + len(value) + 2
            if size > MAX_ARG_STRLEN:
                raise _variable_too_large(name.decode("utf-8", "replace"), size)
    total = posix_size(variables, argv)
    limit = argument_limit(maximum)
    if total > limit:
        raise too_large(total, limit)


def check_windows_size(variables: Mapping[str, str]) -> None:
    """Refuse a ``NAME=VALUE`` longer than Windows allows one variable to be."""
    for name in sort_keys(variables):
        units = len(f"{name}={variables[name]}".encode("utf-16-le")) // 2
        if units > WINDOWS_MAX_VARIABLE_UNITS:
            raise _windows_too_long(name, units)


def check_size(child: ChildEnvironment, argv: Sequence[str]) -> None:
    if os.name == "nt":
        check_windows_size(child.variables)  # type: ignore[arg-type]
        return
    check_posix_size(
        child.variables,  # type: ignore[arg-type]
        argv,
        linux=sys.platform.startswith("linux"),
        maximum=arg_max(),
    )


def prepare(
    secrets: Sequence[tuple[str, str]],
    argv: Sequence[str],
    *,
    allowed: Collection[str],
    preserve: bool,
) -> ChildEnvironment:
    """Apply the policy to a bundle and build the child environment, or refuse."""
    check_names([key for key, _value in secrets], allowed)
    if os.name == "nt":
        child = windows_environment(secrets, preserve=preserve)
    else:
        child = posix_environment(secrets, preserve=preserve)
    check_size(child, argv)
    return child


__all__ = [
    "REFUSED_NAMES",
    "RUN_REMOVED_VARIABLES",
    "ChildEnvironment",
    "arg_max",
    "argument_limit",
    "check_names",
    "check_posix_size",
    "check_windows_size",
    "is_posix_name",
    "is_reserved",
    "merge",
    "notes",
    "posix_environment",
    "posix_size",
    "prepare",
    "refused_entry",
    "shown",
    "sort_keys",
    "too_large",
    "windows_environment",
]

"""Cargo adapter: the target is in a temporary `--config` file, and the token in a variable.

For one run the target takes the place of crates.io. `Cargo.toml` and `Cargo.lock` keep naming
crates.io, so they work without Ravenstash too.
"""

import json
import os
import secrets
import subprocess
import tomllib
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from .. import output
from ..publishing import PublishItem, clean_display
from ..runtime import tools
from ..subprocesses import child_environment, find_program
from .adapter import NativeAdapter
from .common import (
    append_native_options,
    arg_value,
    nearest_named_files,
    positionals,
    remove_value_options,
    separator_index,
)
from .pin import PinSource


if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping

    from .common import PackageOperation, RegistryRoute


# The name that every setup of Ravenstash gives the registry, and so what a `Cargo.toml` says.
_REGISTRY = "ravenstash"
# For a project that already uses that name for another address.
_OTHER_REGISTRY = "ravenstash-target"
_CONFIG_NAMES = ("config", "config.toml")
_VALUE_OPTIONS = frozenset({"--color", "--config", "--explain", "-C", "-Z"})
_YANK_VALUE_OPTIONS = frozenset({"--index", "--registry", "--token", "--vers", "--version"})

# What never asks a registry.
_LOCAL = frozenset(
    {"clean", "config", "fmt", "help", "init", "locate-project", "new", "pkgid", "read-manifest"}
    | {"report", "uninstall", "verify-project", "version"}
)
# What fetches without running a build script, a test, or the program itself.
_NO_CODE = frozenset(
    {"add", "fetch", "generate-lockfile", "info", "login", "logout", "metadata", "owner"}
    | {"remove", "rm", "search", "tree", "update", "vendor", "yank"}
)
_BUILDS = frozenset(
    {"b", "bench", "build", "c", "check", "d", "doc", "fix", "install", "package", "publish"}
    | {"r", "run", "rustc", "rustdoc", "t", "test"}
)
# Short names, which a person can give another meaning. Cargo reads them as any other alias.
_ALIASES = frozenset({"b", "c", "d", "r", "rm", "t"})
# Cargo wants these to name a registry when another one takes the place of crates.io.
_NAME_A_REGISTRY = frozenset({"info", "login", "logout", "owner", "publish", "search", "yank"})
# Programs beside Cargo that hand `--config` on to it. Cargo gives them nothing of its own.
_FORWARDS_CONFIG = {
    "clippy": None,
    "nextest": frozenset({"archive", "bench", "list", "r", "run"}),
}
_CRATES_IO = ("https://github.com/rust-lang/crates.io-index", "https://index.crates.io")


class Cargo(NativeAdapter):
    name = "cargo"
    kind = "cargo"
    env_prefixes = ("CARGO_REGISTRY_", "CARGO_REGISTRIES_")
    project_files = (
        *(f".cargo/{name}" for name in _CONFIG_NAMES),
        "Cargo.toml",
        "Cargo.lock",
    )

    def command_prefix(self) -> list[str]:
        return [tools.require("cargo", install_kind="system")]

    def needs_target(self, native_args: list[str]) -> bool:
        index = _command_index(native_args)
        if index is None or native_args[index] in _LOCAL:
            return False
        return native_args[index + 1 : index + 2] not in (["--help"], ["-h"])

    def operations(self, argv: list[str]) -> tuple[PackageOperation, ...]:
        # Cargo reads the index before it changes anything, with the same token.
        writes = self.is_publishing(argv) or _command(argv) == "yank"
        return ("read", "publish") if writes else ("read",)

    def is_publishing(self, argv: list[str]) -> bool:
        return _command(argv) == "publish" and not {"-n", "--dry-run"}.intersection(argv)

    def runs_code(self, argv: list[str]) -> bool:
        return _command(argv) not in _NO_CODE

    def publish_items(self, argv: list[str]) -> list[PublishItem]:
        items = [
            PublishItem(
                f"Cargo {package['name']} {package['version']}",
                (f"Cargo packs it from {Path(package['manifest_path']).parent}",),
            )
            for package in _published_packages(self.command_prefix(), argv)
        ]
        return items or [PublishItem("Cargo publish", ("Cargo chooses the crates.",))]

    def confirmation(self, argv: list[str], env: Mapping[str, str]) -> str | None:
        del env
        if _command(argv) != "yank" or "--undo" in argv:
            return None
        crate = next(iter(_words(argv)[1:]), "the crate of this project")
        version = arg_value(argv, "--version") or arg_value(argv, "--vers")
        return (
            f"Yank {f'{crate}@{version}' if version else crate}? New builds no longer choose "
            "this version. A Cargo.lock that already has it still works."
        )

    def inject(
        self,
        cmd: list[str],
        native_arg_start: int,
        env: dict[str, str],
        route: RegistryRoute,
        temp_dir: Path,
        *,
        isolate: bool,
    ) -> None:
        argv = cmd[native_arg_start:]
        if len(self.operations(argv)) > 1:
            # Cargo itself finds this address in the index. A mirror has none, and stops here.
            _ = route.publish_url
        registries = _registries(argv, env)
        addresses: dict[str, set[str]] = {}
        for registry, index in registries.items():
            addresses.setdefault(_variable(registry, "TOKEN"), set()).add(index)
        name = _name_for(route.read_url, registries, addresses, env)
        files = _indexes([*_given_configurations(argv), *_configurations(argv, env)])
        if route.read_url in {index for other, index in files.items() if other != name}:
            # Cargo refuses an address with two names in the files, but not when a variable names
            # it. It then prints a note about a name with `-`, so this is only for two names.
            env[_variable(name, "INDEX")] = route.read_url
        file = temp_dir / "cargo.toml"
        # Only a file or an option can replace a source; no variable does.
        text = (
            f"[registries.{json.dumps(name)}]\n"
            f"index = {json.dumps(route.read_url)}\n"
            'credential-provider = "cargo:token"\n\n'
            f"[source.crates-io]\nreplace-with = {json.dumps(name)}\n"
        )
        if _names_a_source(name, argv, env):
            # `replace-with` takes a source of this name before the registry.
            text += f"\n[source.{json.dumps(name)}]\nregistry = {json.dumps(route.read_url)}\n"
        file.write_text(text, encoding="utf-8")
        self._add_options(cmd, native_arg_start, env, name, file)

        tokens = {**dict(route.scoped_tokens), route.read_url: route.package_token}
        shared: set[str] = set()
        for registry, index in {**registries, name: route.read_url}.items():
            if index not in tokens:
                continue
            variable = _variable(registry, "TOKEN")
            if len(addresses.get(variable, ())) > 1:
                shared.add(variable)
                continue
            env[variable] = f"Bearer {tokens[index]}"
            env[_variable(registry, "CREDENTIAL_PROVIDER")] = "cargo:token"
        if shared:
            names = sorted(name for name in registries if _variable(name, "TOKEN") in shared)
            output.warn(
                f"The Cargo configuration names the registries {clean_display(', '.join(names))}. "
                "Cargo reads one credential for these names, because it does not look at capitals, "
                "`-`, and `_` there. Their addresses differ, so `rvs` gives them none. Rename one."
            )
        if route.read_url.startswith("sparse+http://"):
            # Over plain HTTP, Cargo asks for HTTP/2 inside the request itself, and some servers
            # then drop the body of a publish. HTTPS has no such question.
            env.setdefault("CARGO_HTTP_MULTIPLEXING", "false")
        if isolate:
            _use_empty_home(env, temp_dir / "cargo-home")

    def _add_options(
        self,
        cmd: list[str],
        native_arg_start: int,
        env: Mapping[str, str],
        name: str,
        file: Path,
    ) -> None:
        command = _command(cmd[native_arg_start:])
        if command in _NAME_A_REGISTRY:
            remove_value_options(cmd, {"--index", "--registry"}, native_arg_start)
            index = _command_index(cmd[native_arg_start:]) or 0
            start = native_arg_start + index + 1
            cmd[start:start] = ["--registry", name]
        config = ["--config", str(file)]
        if command in _FORWARDS_CONFIG:
            parts = _FORWARDS_CONFIG[command]
            if parts is None or not parts.isdisjoint(_words(cmd[native_arg_start:])[1:2]):
                append_native_options(cmd, config, native_arg_start)
            return
        if _is_other_program(cmd[native_arg_start:], env):
            output.warn(
                f"`cargo {command}` is a program of its own, and Cargo does not give it the target "
                "of this run. `rvs art native config cargo` prints the configuration that a "
                "project needs for it."
            )
        argv = cmd[native_arg_start:]
        behind = (_command_index(argv) or 0) + 1
        if command in (_NO_CODE | _BUILDS) - _ALIASES and _option_values(
            argv[behind : separator_index(argv, 0)], "--config"
        ):
            # Cargo then forgets each `--config` in front of the command, but not of an alias.
            start = native_arg_start + behind
        else:
            # `cargo +nightly` chooses the toolchain, and only as the first argument.
            start = native_arg_start + bool(argv and argv[0].startswith("+"))
        cmd[start:start] = config

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del argv
        return [_home(env) / name for name in _CONFIG_NAMES]

    def pin_source(self, argv: list[str]) -> PinSource | None:
        """The registry that a file of the project puts in the place of crates.io."""
        names = tuple(f".cargo/{name}" for name in _CONFIG_NAMES)
        home = _home(os.environ).resolve()
        found = [
            (path, data)
            for path in nearest_named_files(names, self.project_dir(argv))
            # A CI job may have Cargo's home in the project, where it is the project's file too.
            if path.resolve().parent != home or (home.parent / "Cargo.toml").is_file()
            for data in _read_configuration(path, set())
        ]
        for path, data in found:
            name = _replacement(data)
            if name is not None:
                # Cargo reads the files together, so another one can have the address.
                address = _address_of([data for _path, data in found], name)
                return PinSource("cargo", path, address) if address is not None else None
        return None

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        manifest = arg_value(argv, "--manifest-path", "-m")
        return [base / manifest, (base / manifest).with_name("Cargo.lock")] if manifest else []

    def project_dir(self, argv: list[str]) -> Path:
        directory = _directory(argv).resolve()
        if _command(argv) == "install":
            # Cargo reads the configuration there, and not here. It goes up from the path as it is
            # written, also through a link.
            directory /= arg_value(argv[: separator_index(argv, 0)], "--path") or ""
        return directory

    def named_registries(self, argv: list[str], env: Mapping[str, str]) -> dict[str, str]:
        return {
            f"the {name} registry the Cargo configuration names": index
            for name, index in _registries(argv, env).items()
        }

    def file_sources(self, path: Path) -> list[str] | None:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        if path.name == "Cargo.lock":
            keys = {"source"}
        elif path.name == "Cargo.toml":
            keys = {"git", "registry-index"}
        else:
            data = {key: data.get(key, {}) for key in ("registries", "source")}
            keys = {"git", "index", "registry"}
        # The target takes the place of crates.io, whatever names it.
        return [
            text
            for text in _values(data, keys)
            if not any(address in text for address in _CRATES_IO)
        ]


def _command_index(args: list[str]) -> int | None:
    """The position of Cargo's command, after `+toolchain` and the options of Cargo itself."""
    is_value = False
    for index, arg in enumerate(args):
        if is_value:
            is_value = False
        elif arg in _VALUE_OPTIONS:
            is_value = True
        elif not arg.startswith(("+", "-")):
            return index
    return None


def _command(args: list[str]) -> str:
    index = _command_index(args)
    return "" if index is None else args[index]


def _words(args: list[str]) -> list[str]:
    """Cargo's command and the words after it, without options."""
    return positionals(args[_command_index(args) or 0 :], _VALUE_OPTIONS | _YANK_VALUE_OPTIONS)


def _variable(registry: str, field: str) -> str:
    return f"CARGO_REGISTRIES_{registry.upper().replace('-', '_')}_{field}"


def _home(env: Mapping[str, str]) -> Path:
    return Path(env.get("CARGO_HOME") or Path.home() / ".cargo").expanduser()


def _directory(argv: list[str]) -> Path:
    """Where Cargo runs: `-C` in front of the command changes the directory first."""
    return Path.cwd() / (arg_value(argv[: _command_index(argv) or 0], "-C") or "")


def _given_configurations(argv: list[str]) -> Iterator[dict]:
    """What `--config` of the command says, the one that counts most first: the last."""
    seen: set[Path] = set()
    for value in reversed(_option_values(argv[: separator_index(argv, 0)], "--config")):
        file = _directory(argv) / value
        if file.is_file():
            yield from _read_configuration(file, seen)
            continue
        try:
            yield from _with_included(tomllib.loads(value), _directory(argv), seen)
        except tomllib.TOMLDecodeError:
            # Cargo says itself what is wrong with it.
            continue


def _configurations(argv: list[str], env: Mapping[str, str]) -> Iterator[dict]:
    """The configuration files of the project, nearest first, and that of the home."""
    names = tuple(f".cargo/{name}" for name in _CONFIG_NAMES)
    home = [_home(env) / name for name in _CONFIG_NAMES]
    seen: set[Path] = set()
    for path in [*nearest_named_files(names, Cargo().project_dir(argv)), *home]:
        yield from _read_configuration(path, seen)


def _read_configuration(path: Path, seen: set[Path]) -> Iterator[dict]:
    """The configuration in *path*, and then those that it includes."""
    if path.resolve() in seen:
        return
    seen.add(path.resolve())
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        # Cargo says itself what is wrong with its file.
        return
    yield from _with_included(data, path.parent, seen)


def _with_included(data: dict, base: Path, seen: set[Path]) -> Iterator[dict]:
    yield data
    included = data.get("include")
    # The later one counts more.
    for item in reversed(included if isinstance(included, list) else [included]):
        name = item.get("path") if isinstance(item, dict) else item
        if isinstance(name, str):
            yield from _read_configuration(base / name, seen)


def _registries(argv: list[str], env: Mapping[str, str]) -> dict[str, str]:
    """The registries that the configuration names, with the address of each index."""
    found = _indexes(_given_configurations(argv))
    for name, index in _indexes(_configurations(argv, env)).items():
        found.setdefault(name, env.get(_variable(name, "INDEX"), index))
    for variable, index in env.items():
        name = variable.removeprefix("CARGO_REGISTRIES_").removesuffix("_INDEX")
        if variable == _variable(name, "INDEX"):
            # Cargo takes this address for every spelling of the name.
            found.setdefault(name.lower(), index)
            found.setdefault(name, index)
    return found


def _indexes(configurations: Iterable[dict]) -> dict[str, str]:
    """The address of each registry in *configurations*, of which the first counts most."""
    found: dict[str, str] = {}
    for data in configurations:
        registries = data.get("registries")
        for name, registry in registries.items() if isinstance(registries, dict) else ():
            index = registry.get("index") if isinstance(registry, dict) else None
            if isinstance(index, str):
                found.setdefault(name, index)
    return found


def _name_for(
    target: str,
    registries: Mapping[str, str],
    addresses: Mapping[str, set[str]],
    env: Mapping[str, str],
) -> str:
    """The name of the *target* for this run.

    The token goes to every registry that reads the variable of this name, so no address but
    that of the target may be there (*addresses*).
    """
    own = [name for name, index in registries.items() if index == target]
    # For Cargo, a name from a variable counts more than one from a file.
    own.sort(key=lambda name: env.get(_variable(name, "INDEX")) != target)
    for name in (*own, _REGISTRY, _OTHER_REGISTRY):
        if addresses.get(_variable(name, "TOKEN"), {target}) == {target}:
            return name
    return f"{_OTHER_REGISTRY}-{secrets.token_hex(4)}"


def _replacement(data: dict) -> str | None:
    """The name of the source that a configuration puts in the place of crates.io."""
    sources = data.get("source")
    crates_io = sources.get("crates-io") if isinstance(sources, dict) else None
    name = crates_io.get("replace-with") if isinstance(crates_io, dict) else None
    return name if isinstance(name, str) else None


def _address_of(configurations: list[dict], name: str) -> str | None:
    """The address of the source or registry *name*; none for a folder or a Git server."""
    # A source of the name counts before a registry.
    for section, key in (("source", "registry"), ("registries", "index")):
        for data in configurations:
            tables = data.get(section)
            table = tables.get(name) if isinstance(tables, dict) else None
            if isinstance(table, dict):
                address = table.get(key)
                return address if isinstance(address, str) else None
    return None


def _names_a_source(name: str, argv: list[str], env: Mapping[str, str]) -> bool:
    """Whether the configuration has a `[source.NAME]` that is a registry."""
    for data in _configurations(argv, env):
        sources = data.get("source")
        source = sources.get(name) if isinstance(sources, dict) else None
        if isinstance(source, dict) and "registry" in source:
            return True
    return False


def _is_other_program(argv: list[str], env: Mapping[str, str]) -> bool:
    """Whether `cargo COMMAND` runs a `cargo-COMMAND` that is not part of Cargo."""
    command = _command(argv)
    if command in _LOCAL | _NO_CODE | _BUILDS:
        return False
    program = f"cargo-{command}"
    # Cargo looks in its home first, which need not be on PATH.
    own = {**env, "PATH": str(_home(env) / "bin")}
    if find_program(program, own) is None and find_program(program, env) is None:
        return False
    return not any(command in (data.get("alias") or {}) for data in _configurations(argv, env))


def _use_empty_home(env: dict[str, str], home: Path) -> None:
    own = _home(env)
    env["CARGO_HOME"] = str(home)
    # `cargo install` puts programs in the home, which is gone after this run.
    env.setdefault("CARGO_INSTALL_ROOT", str(own))
    text = "Cargo's home directory is empty for this run, so it downloads every crate again."
    above = own.parent in [Path.cwd(), *Path.cwd().parents]
    if above and any((own / name).is_file() for name in _CONFIG_NAMES):
        text += f" It still reads the configuration in {own}: that directory is above this one."
    output.note(text)


def _published_packages(command: list[str], argv: list[str]) -> list[dict]:
    """The crates that `cargo publish` takes, or none when Cargo cannot say it."""
    index = _command_index(argv) or 0
    manifest = arg_value(argv, "--manifest-path", "-m")
    question = ["metadata", "--no-deps", "--format-version", "1"]
    if manifest:
        question += ["--manifest-path", manifest]
    try:
        completed = subprocess.run(
            [*command, *argv[:index], *question],
            capture_output=True,
            check=False,
            timeout=30,
            env=child_environment(),
        )
        data = json.loads(completed.stdout) if completed.returncode == 0 else {}
    except OSError, ValueError, subprocess.TimeoutExpired:
        return []
    packages = data.get("packages", [])
    chosen = [*_option_values(argv, "-p"), *_option_values(argv, "--package")]
    if chosen:
        # A choice may be `name@version`, and may have `*` in it.
        names = [value.partition("@")[0] for value in chosen]
        return [
            package
            for package in packages
            if any(fnmatchcase(package["name"], name) for name in names)
        ]
    # `publish = false` is an empty list here; Cargo leaves these out of a workspace.
    packages = [package for package in packages if package.get("publish") != []]
    if {"--all", "--workspace"}.intersection(argv):
        left_out = _option_values(argv, "--exclude")
        return [
            package
            for package in packages
            if not any(fnmatchcase(package["name"], name) for name in left_out)
        ]
    nearest = [Path(manifest)] if manifest else nearest_named_files(("Cargo.toml",))[:1]
    own = {path.resolve() for path in nearest}
    here = [package for package in packages if Path(package["manifest_path"]) in own]
    members = data.get("workspace_default_members", [])
    return here or [package for package in packages if package["id"] in members]


def _option_values(argv: list[str], option: str) -> list[str]:
    """The values of an option that may be there several times, in their order."""
    return [
        value if arg == option else arg.partition("=")[2]
        for arg, value in pairwise([*argv, ""])
        if arg == option or arg.startswith(f"{option}=")
    ]


def _values(value: object, keys: set[str]) -> Iterator[str]:
    """The texts under *keys*, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key in keys and isinstance(item, str):
                yield item
            else:
                yield from _values(item, keys)
    elif isinstance(value, list):
        for item in value:
            yield from _values(item, keys)

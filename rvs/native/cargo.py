"""Cargo adapter: the target is in a temporary `--config` file, and the token in a variable.

For one run the target takes the place of crates.io. `Cargo.toml` and `Cargo.lock` keep naming
crates.io, so they work without Ravenstash too.
"""

import json
import subprocess
import tomllib
from fnmatch import fnmatchcase
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING

from .. import output
from ..publishing import PublishItem
from ..runtime import tools
from ..subprocesses import child_environment, find_program
from .adapter import NativeAdapter
from .common import (
    append_native_options,
    arg_value,
    nearest_named_files,
    positionals,
    remove_value_options,
)


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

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
        if len(self.operations(cmd[native_arg_start:])) > 1:
            # Cargo itself finds this address in the index. A mirror has none, and stops here.
            _ = route.publish_url
        registries = _registries(env)
        name = next(
            (name for name, index in registries.items() if index == route.read_url),
            _OTHER_REGISTRY if _REGISTRY in registries else _REGISTRY,
        )
        file = temp_dir / "cargo.toml"
        # Only a file or an option can replace a source; no variable does.
        file.write_text(
            f"[registries.{json.dumps(name)}]\n"
            f"index = {json.dumps(route.read_url)}\n"
            'credential-provider = "cargo:token"\n\n'
            f"[source.crates-io]\nreplace-with = {json.dumps(name)}\n",
            encoding="utf-8",
        )
        self._add_options(cmd, native_arg_start, env, name, file)

        tokens = {**dict(route.scoped_tokens), route.read_url: route.package_token}
        for registry, index in {**registries, name: route.read_url}.items():
            if index in tokens:
                env[_variable(registry, "TOKEN")] = f"Bearer {tokens[index]}"
                env[_variable(registry, "CREDENTIAL_PROVIDER")] = "cargo:token"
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
        if _is_other_program(command, env):
            output.warn(
                f"`cargo {command}` is a program of its own, and Cargo does not give it the target "
                "of this run. `rvs art native config cargo` prints the configuration that a "
                "project needs for it."
            )
        # `cargo +nightly` chooses the toolchain, and only as the first argument.
        first = cmd[native_arg_start : native_arg_start + 1]
        start = native_arg_start + bool(first and first[0].startswith("+"))
        cmd[start:start] = config

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del argv
        return [_home(env) / name for name in _CONFIG_NAMES]

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        manifest = arg_value(argv, "--manifest-path", "-m")
        return [base / manifest, (base / manifest).with_name("Cargo.lock")] if manifest else []

    def named_registries(self, argv: list[str], env: Mapping[str, str]) -> dict[str, str]:
        del argv
        return {
            f"the {name} registry the Cargo configuration names": index
            for name, index in _registries(env).items()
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


def _configurations(env: Mapping[str, str]) -> Iterator[dict]:
    """The configuration files of this directory, nearest first, and that of the home."""
    names = tuple(f".cargo/{name}" for name in _CONFIG_NAMES)
    home = [_home(env) / name for name in _CONFIG_NAMES]
    for path in [*nearest_named_files(names), *(path for path in home if path.is_file())]:
        try:
            yield tomllib.loads(path.read_text(encoding="utf-8"))
        except OSError, UnicodeError, tomllib.TOMLDecodeError:
            # Cargo says itself what is wrong with its file.
            continue


def _registries(env: Mapping[str, str]) -> dict[str, str]:
    """The registries that the configuration files name, with the address of each index."""
    found: dict[str, str] = {}
    for data in _configurations(env):
        registries = data.get("registries")
        for name, registry in registries.items() if isinstance(registries, dict) else ():
            index = registry.get("index") if isinstance(registry, dict) else None
            if isinstance(index, str):
                found.setdefault(name, index)
    return found


def _is_other_program(command: str, env: Mapping[str, str]) -> bool:
    """Whether `cargo COMMAND` runs a `cargo-COMMAND` that is not part of Cargo."""
    if command in _LOCAL | _NO_CODE | _BUILDS:
        return False
    program = f"cargo-{command}"
    # Cargo looks in its home first, which need not be on PATH.
    own = {**env, "PATH": str(_home(env) / "bin")}
    if find_program(program, own) is None and find_program(program, env) is None:
        return False
    return not any(command in (data.get("alias") or {}) for data in _configurations(env))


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
    values = [arg.partition("=")[2] for arg in argv if arg.startswith(f"{option}=")]
    return [
        *values,
        *(value for arg, value in pairwise(argv) if arg == option),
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

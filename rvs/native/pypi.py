"""pip, uv, Twine, and pypa/build adapters."""

import os
from pathlib import Path
from typing import TYPE_CHECKING

from .. import output
from ..publishing import pypi_publish_items
from ..runtime import tools
from .adapter import AddressQuestion, NativeAdapter
from .common import (
    append_native_options,
    arg_value,
    nearest_named_files,
    positionals,
    remove_value_options,
    separator_index,
    write_netrc,
)
from .pin import PinSource, uv_pin_source


if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..publishing import PublishItem
    from .common import PackageOperation, RegistryRoute


# `rvs python` runs only pypa/build; other Python code never receives credentials.
_BUILD_MODULE = ["-m", "build"]


def requirement_includes(argv: list[str]) -> list[str]:
    """Return requirement and constraint files named by pip-style arguments."""
    found: list[str] = []
    for index, arg in enumerate(argv):
        if arg in {"-r", "--requirement", "-c", "--constraint", "--build-constraint"}:
            if index + 1 < len(argv):
                found.append(argv[index + 1])
        elif arg.startswith(("--requirement=", "--constraint=", "--build-constraint=")):
            found.append(arg.split("=", 1)[1])
        elif arg.startswith(("-r", "-c")) and len(arg) > 2 and not arg.startswith("--"):
            found.append(arg[2:])
    return found


def _interpreter_prefix(interpreter: str) -> Path:
    """Return the likely `sys.prefix` of *interpreter* without running it.

    Virtual environments and standard installations keep the interpreter in
    `bin` (`Scripts` in a Windows virtual environment) under the prefix.
    """
    directory = Path(interpreter).parent
    return directory.parent if directory.name in {"bin", "Scripts"} else directory


def _pip_config_files(env: Mapping[str, str], interpreter: str | None = None) -> list[Path]:
    candidates: list[Path] = []
    if env.get("PIP_CONFIG_FILE"):
        candidates.append(Path(env["PIP_CONFIG_FILE"]).expanduser())
    # pip reads a site file from its interpreter's prefix: the chosen
    # interpreter's environment, or else the active virtual environment.
    site = _interpreter_prefix(interpreter) if interpreter else env.get("VIRTUAL_ENV")
    if site:
        candidates.append(Path(site) / ("pip.ini" if os.name == "nt" else "pip.conf"))
    candidates.extend(
        [
            Path.cwd() / "pip.conf",
            Path.home() / ".config/pip/pip.conf",
            Path.home() / ".pip/pip.conf",
            Path("/etc/pip.conf"),
        ]
    )
    return candidates


# uv's global options that take a separate value. They may precede the
# subcommand (`uv --directory app run`), so their value is not the subcommand.
_UV_GLOBAL_VALUE_OPTIONS = frozenset(
    {
        "--allow-insecure-host",
        "--cache-dir",
        "--color",
        "--config-file",
        "--directory",
        "--preview-features",
        "--project",
        "--python-fetch",
        "--python-preference",
        "--trusted-host",
    }
)


# uv's top-level commands. A first positional that is none of them means a
# global option this release does not know took a value.
_UV_COMMANDS = frozenset(
    {"add", "auth", "build", "cache", "export", "format", "generate-shell-completion", "help"}
    | {"init", "lock", "pip", "publish", "python", "remove", "run", "self", "sync", "tool"}
    | {"tree", "venv", "version", "workspace"}
)


def uv_command(argv: list[str]) -> list[str]:
    """Return uv's subcommand words: `["run", ...]`, `["tool", "run", ...]`.

    Only global options may come between `uv`, a command group such as `tool`,
    and its subcommand, so the first positionals are the command path. Nothing
    after `--` is uv's.
    """
    return positionals(argv[: separator_index(argv, 0)], _UV_GLOBAL_VALUE_OPTIONS)


def _uv_config_files(env: Mapping[str, str]) -> list[Path]:
    candidates = nearest_named_files(("uv.toml", "pyproject.toml"))
    if env.get("UV_CONFIG_FILE"):
        candidates.append(Path(env["UV_CONFIG_FILE"]).expanduser())
    candidates.append(Path.home() / ".config/uv/uv.toml")
    return candidates


class Pip(NativeAdapter):
    name = "pip"
    kind = "pypi"
    env_prefixes = ("PIP_",)

    def __init__(self, interpreter: str | None = None) -> None:
        # `--rvs-python`: run `INTERPRETER -m pip` instead of the first pip on PATH.
        self.interpreter = interpreter

    def command_prefix(self) -> list[str]:
        if self.interpreter:
            return [self.interpreter, "-m", "pip"]
        return tools.pip_cmd()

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
        url = route.pypi_index_url
        write_netrc(env, [url], route.package_token, temp_dir)
        env["PIP_INDEX_URL"] = url
        if isolate:
            env["PIP_CONFIG_FILE"] = os.devnull
        if len(cmd) <= native_arg_start:
            return
        if cmd[native_arg_start] not in {"install", "download", "wheel", "index", "lock"}:
            return
        remove_value_options(cmd, {"--index-url", "-i"}, native_arg_start)
        cmd[native_arg_start + 1 : native_arg_start + 1] = ["--index-url", url]

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del argv
        return _pip_config_files(env, self.interpreter)

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        return [base / name for name in requirement_includes(argv) if "://" not in name]

    def source_notes(self) -> tuple[str, ...]:
        return ("pip combines candidates across indexes; extra indexes have no lower priority.",)


class Uv(NativeAdapter):
    name = "uv"
    kind = "pypi"
    env_prefixes = ("UV_", "NETRC")
    project_files = ("uv.lock", "uv.toml", "pyproject.toml")

    def command_prefix(self) -> list[str]:
        return [tools.require("uv", install_kind="system")]

    def is_publishing(self, argv: list[str]) -> bool:
        # The subcommand only: `uv run -- twine publish` and `uv add publish` read.
        command = uv_command(argv)
        if command[:1] and command[0] not in _UV_COMMANDS:
            # An unknown global option took a value: treat any `publish` as one,
            # so the upload never goes to uv's default index.
            return "publish" in command
        return command[:1] == ["publish"]

    def runs_code(self, argv: list[str]) -> bool:
        # `uv tool uvx` is the hidden spelling of `uv tool run` that `uvx` uses.
        command = uv_command(argv)
        return command[:1] == ["run"] or command[:2] in (["tool", "run"], ["tool", "uvx"])

    def publish_items(self, argv: list[str]) -> list[PublishItem]:
        return pypi_publish_items(argv, command="publish", default_dist=True)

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
        token = route.package_token
        publishing = self.is_publishing(cmd[native_arg_start:])
        # A project pin keeps its own spelling of the address, so `uv.lock`
        # records what plain uv would record from the project configuration.
        index = route.pinned_address or route.pypi_index_url
        urls = [route.pypi_index_url, index]
        if publishing:
            urls.append(route.pypi_upload_url)
        write_netrc(env, urls, token, temp_dir)
        remove_value_options(cmd, {"--default-index", "--index-url"}, native_arg_start)
        env["UV_DEFAULT_INDEX"] = index
        env["UV_INDEX_URL"] = index
        if publishing:
            remove_value_options(cmd, {"--publish-url", "--index"}, native_arg_start)
            append_native_options(cmd, ["--publish-url", route.pypi_upload_url], native_arg_start)
            env["UV_PUBLISH_URL"] = route.pypi_upload_url
            env["UV_PUBLISH_USERNAME"] = "__token__"
            env["UV_PUBLISH_PASSWORD"] = token
        if isolate:
            env["UV_NO_CONFIG"] = "1"
            env["UV_NO_ENV_FILE"] = "1"

    def address_question(
        self, command: list[str], env: Mapping[str, str], route: RegistryRoute
    ) -> AddressQuestion:
        del route
        # It prints the settings of `uv pip compile` and does nothing else. The commands that
        # show the index in another way need a Python interpreter, which uv may not have yet.
        arguments = ["--show-settings", "pip", "compile", "-"]
        return AddressQuestion([*command, *arguments], env["UV_DEFAULT_INDEX"])

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del argv
        return _uv_config_files(env)

    def pin_source(self, argv: list[str]) -> PinSource | None:
        return uv_pin_source(self.project_dir(argv))

    def project_dir(self, argv: list[str]) -> Path:
        base = Path(arg_value(argv, "--directory", "-C") or os.getcwd()).resolve()
        project = arg_value(argv, "--project")
        return (base / project).resolve() if project else base

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        files = [base / name for name in requirement_includes(argv) if "://" not in name]
        config = arg_value(argv, "--config-file")
        if config:
            files.append(base / config)
        return files


class Twine(NativeAdapter):
    name = "twine"
    kind = "pypi"
    env_prefixes = ("TWINE_",)

    def command_prefix(self) -> list[str]:
        return [tools.require("twine", install_kind="system")]

    def operations(self, argv: list[str]) -> tuple[PackageOperation, ...]:
        del argv
        return ("publish",)

    def is_publishing(self, argv: list[str]) -> bool:
        return "upload" in argv

    def publish_items(self, argv: list[str]) -> list[PublishItem]:
        return pypi_publish_items(argv, command="upload", default_dist=False)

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
        del temp_dir, isolate
        remove_value_options(
            cmd,
            {"--repository-url", "--username", "-u", "--password", "-p"},
            native_arg_start,
        )
        if "upload" in cmd[native_arg_start:]:
            # Also as an argument: a twine that does not get these variables, as in a
            # container, would send the files to the public PyPI.
            first = cmd.index("upload", native_arg_start) + 1
            cmd[first:first] = ["--repository-url", route.pypi_upload_url]
        env["TWINE_REPOSITORY_URL"] = route.pypi_upload_url
        env["TWINE_USERNAME"] = "__token__"
        env["TWINE_PASSWORD"] = route.package_token
        env.setdefault("TWINE_NON_INTERACTIVE", "1")

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del env
        candidates: list[Path] = []
        config_file = arg_value(argv, "--config-file")
        if config_file:
            candidates.append(Path(config_file).expanduser())
        candidates.append(Path.home() / ".pypirc")
        return candidates


class Build(NativeAdapter):
    """`python -m build`: pypa/build installs build requirements with pip or uv."""

    name = "python"
    kind = "pypi"
    env_prefixes = ("PIP_", "UV_", "NETRC")

    @property
    def advisory(self) -> str:
        return "build"

    def command_prefix(self) -> list[str]:
        return [tools.python(), *_BUILD_MODULE]

    def native_args(self, argv: list[str]) -> list[str]:
        """Return pypa/build's own arguments, refusing any other Python invocation."""
        if argv[: len(_BUILD_MODULE)] != _BUILD_MODULE:
            output.fatal(
                "rvs python only runs `python -m build`. Run other Python commands directly; "
                "rvs does not pass Ravenstash access to them."
            )
        return argv[len(_BUILD_MODULE) :]

    def needs_target(self, native_args: list[str]) -> bool:
        # A build without isolation installs nothing. Only exact spellings: a
        # missed combined flag merely injects unused access.
        unisolated = "--no-isolation" in native_args or "-n" in native_args
        return super().needs_target(native_args) and not unisolated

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
        # pypa/build passes its environment to the pip or uv process that installs
        # build requirements, so no argument changes are needed.
        del cmd, native_arg_start
        url = route.pypi_index_url
        write_netrc(env, [url], route.package_token, temp_dir)
        env["PIP_INDEX_URL"] = url
        env["UV_DEFAULT_INDEX"] = url
        env["UV_INDEX_URL"] = url
        if isolate:
            env["PIP_CONFIG_FILE"] = os.devnull
            env["UV_NO_CONFIG"] = "1"

    def address_question(
        self, command: list[str], env: Mapping[str, str], route: RegistryRoute
    ) -> AddressQuestion:
        del route
        code = "import os; print(os.environ.get('PIP_INDEX_URL', ''))"
        return AddressQuestion([command[0], "-c", code], env["PIP_INDEX_URL"])

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        candidates = _pip_config_files(env)
        if arg_value(argv, "--installer") == "uv":
            candidates.extend(_uv_config_files(env))
        return candidates

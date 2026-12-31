""".NET adapter: a temporary `nuget.config` names the target, and the token is in a variable.

For one run the target takes the place of every source of the NuGet configuration. NuGet then
reads that one file only, so `rvs` copies the other settings of the person into it.
"""

import glob
import os
import re
import secrets
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import urlsplit

from .. import output
from ..publishing import PublishItem, clean_display
from ..runtime import tools
from ..subprocesses import child_environment
from .adapter import NativeAdapter
from .common import (
    append_native_options,
    arg_value,
    nearest_named_files,
    positionals,
    remove_value_options,
    separator_index,
)
from .pin import display_path, source_of_targets


if TYPE_CHECKING:
    from collections.abc import Mapping

    from .common import PackageOperation, RegistryRoute
    from .pin import PinSource


# Commands whose second word says what they do.
_GROUPS = frozenset({"new", "nuget", "package", "tool", "workload"})
# `dotnet add [PROJECT] package NAME`, which is `dotnet package add NAME` too since .NET 10.
_VERB_FIRST = frozenset({"add", "list", "remove"})

# What never asks a source for a package.
_LOCAL = frozenset(
    {"", "build-server", "clean", "completions", "dev-certs", "exec", "help", "reference"}
    | {"sdk", "sln", "solution", "user-jwts", "user-secrets", "vstest"}
)
_LOCAL_ACTIONS = {
    "new": frozenset({"", "list", "search", "uninstall"}),
    "package": frozenset({"", "remove"}),
    "tool": frozenset({"", "list", "run", "search", "uninstall"}),
    "workload": frozenset(
        {"", "clean", "config", "elevate", "history", "list", "search", "uninstall"}
    ),
}
_PUSH = ("nuget", "push")
_DELETE = ("nuget", "delete")
_CHANGES = frozenset({_PUSH, _DELETE})
_TOOL_INSTALLS = frozenset({("tool", "install"), ("tool", "restore"), ("tool", "update")})
_TOOL_RUNS = frozenset({("dnx", ""), ("tool", "exec")})
# Every other command may run the build of the project, its tests, or a program.
_NO_CODE_GROUPS = frozenset({"new", "nuget", "package", "restore", "workload"})

# Most commands read the file that this property of MSBuild names. The environment sets it, and a
# project that sets it itself wins, but not over the `-p:` that these take ...
_FILE_PROPERTY = "RestoreConfigFile"
_BY_PROPERTY = frozenset({"build", "msbuild", "pack", "publish", "restore", "run", "test"})
_GIVEN_FILE = re.compile(rf"(?:--?|/)p(?:roperty)?:(?:.*;)?{_FILE_PROPERTY}=([^;]+).*", re.I)
# ... these have an option instead ...
_BY_OPTION = frozenset(
    {("package", "download"), ("package", "search")}
    | {("workload", action) for action in ("install", "repair", "restore", "update")}
    | _TOOL_INSTALLS
    | _TOOL_RUNS
)
# ... `package list` has it only beside one of these ...
_ASKS_SOURCES = frozenset({"--deprecated", "--outdated", "--vulnerable"})
# ... and these only look into the directory they run in.
_BY_DIRECTORY = _CHANGES | {("new", "details"), ("new", "install"), ("new", "update")}

# The commands with `--source` and `--configfile`; some do not show them in their help. `run` gives
# what it does not know to the program, `test` to the tests, and `new` to the template.
_HAS_SOURCES = frozenset(
    {"build", "dnx", "nuget", "pack", "package", "publish", "restore", "tool", "workload"}
)
_HAS_SHORT_SOURCE = frozenset({"nuget", "package", "restore", "workload"})

_PUSH_VALUE_OPTIONS = frozenset(
    {"--api-key", "--configfile", "--source", "--symbol-api-key", "--symbol-source", "--timeout"}
    | {"-k", "-s", "-sk", "-ss", "-t"}
)
# Before NuGet 7.6 no variable takes the key of a push. The client then sends the package once
# without a credential, and the server reads no more than this of it.
_KEY_VARIABLE_SINCE = (7, 6)
_WITHOUT_CREDENTIAL = 16 * 1024 * 1024

# The credential of a source is in a variable with its name.
_CREDENTIAL = "NuGetPackageSourceCredentials_"
NUGET_ORG = "https://api.nuget.org/v3/index.json"
NUGET_ORG_HOSTS = frozenset({"api.nuget.org", "nuget.org", "www.nuget.org"})
CONFIG_NAMES = ("nuget.config", "NuGet.config", "NuGet.Config")
# The sections about the sources that the target takes the place of.
_SOURCE_SECTIONS = frozenset(
    {"activePackageSource", "apikeys", "clientCertificates", "disabledPackageSources"}
    | {"packageSourceCredentials", "packageSourceMapping", "packageSources"}
)
_PATH_SECTIONS = frozenset({"auditSources", "fallbackPackageFolders"})
_PATH_SETTINGS = frozenset({"globalpackagesfolder", "repositorypath"})

_WITHHELD_HINT = (
    "NuGet also says that a version does not exist (NU1101, NU1102) when the target withholds "
    "it, for its age or by a rule. The page of the package in Ravenstash says why."
)


class _Command(NamedTuple):
    group: str = ""
    action: str = ""
    # The position behind these words, where an option is always one of this command.
    end: int = 0

    @property
    def name(self) -> tuple[str, str]:
        return self.group, self.action


class Dotnet(NativeAdapter):
    name = "dotnet"
    kind = "nuget"
    # MSBuild reads its properties from the environment too.
    env_prefixes = ("RestoreAdditionalProjectSources", "RestoreSources")
    project_files = ("Directory.Build.props", "Directory.Build.targets")

    def command_prefix(self) -> list[str]:
        return [tools.require("dotnet", install_kind="system")]

    def needs_target(self, native_args: list[str]) -> bool:
        command = _command(native_args)
        if command.group in _LOCAL or command.group.lower().endswith((".dll", ".exe")):
            return False
        if command.group == "nuget" and command.name not in _CHANGES:
            return False
        if command.action in _LOCAL_ACTIONS.get(command.group, ()):
            return False
        own = native_args[: separator_index(native_args, 0)]
        if command.group == "test" and _tests_are_built(own):
            return False
        asks_for_help = own[command.end : command.end + 1] in (["--help"], ["-h"], ["-?"])
        return not asks_for_help and {"--no-build", "--no-restore"}.isdisjoint(own)

    def operations(self, argv: list[str]) -> tuple[PackageOperation, ...]:
        return ("publish",) if _command(argv).name in _CHANGES else ("read",)

    def is_publishing(self, argv: list[str]) -> bool:
        return _command(argv).name == _PUSH

    def runs_code(self, argv: list[str]) -> bool:
        command = _command(argv)
        return command.group not in _NO_CODE_GROUPS and command.name not in _TOOL_INSTALLS

    def preflight(self, argv: list[str], command: list[str]) -> None:
        name = _command(argv).name
        if name == ("package", "update"):
            output.fatal(
                "`dotnet package update` only looks at the sources of the project, so it cannot "
                "use the target. `rvs dotnet add package NAME` takes the newest version of NAME."
            )
        if name != _PUSH:
            return
        files = _pushed_files(argv)
        if not files:
            output.fatal("There is no package to push: name a `.nupkg` file that exists.")
        if _has_option(argv, "--symbol-source", "-ss") and not (
            _has_option(argv, "--symbol-api-key", "-sk") or os.environ.get("NUGET_SYMBOL_API_KEY")
        ):
            output.fatal(
                "`--symbol-source` is another server, and without a key of its own NuGet sends it "
                'the credential of the target. Add `--symbol-api-key KEY`, with `""` as the KEY '
                "when it needs none, or set NUGET_SYMBOL_API_KEY."
            )
        large = [path for path in files if path.stat().st_size > _WITHOUT_CREDENTIAL]
        if large and _nuget_version(command) < _KEY_VARIABLE_SINCE:
            output.fatal(
                f"{clean_display(large[0].name)} is larger than 16 MiB, which `rvs` can push only "
                "with NuGet 7.6 or later. .NET SDK 10.0.300 has it."
            )

    def publish_items(self, argv: list[str]) -> list[PublishItem]:
        return [_publish_item(path) for path in _pushed_files(argv)]

    def confirmation(self, argv: list[str], env: Mapping[str, str]) -> str | None:
        del env
        command = _command(argv)
        if command.name != _DELETE:
            return None
        package = " ".join(positionals(argv[command.end :], _PUSH_VALUE_OPTIONS)[:2])
        return (
            f"Unlist {package or 'this version'}? New projects no longer find it. A project that "
            "names exactly this version still gets it."
        )

    def run_directory(self, argv: list[str], temp_dir: Path) -> Path | None:
        return temp_dir if _command(argv).name in _BY_DIRECTORY else None

    def after_failure(self, argv: list[str]) -> None:
        if _command(argv).name in {("package", "add"), ("restore", ""), *_TOOL_INSTALLS}:
            output.note(_WITHHELD_HINT)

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
        changes = _command(argv).name in _CHANGES
        address = route.publish_url if changes else route.read_url
        settings = _Settings()
        if not isolate:
            own = _own_configuration(argv) or env.get(_FILE_PROPERTY)
            for path in [Path(own)] if own else _configuration_files(self.project_dir(argv), env):
                settings.add(path.absolute())
            if not changes:
                _say_what_is_left_out(settings, address)
        file = temp_dir / "nuget.config"
        source = settings.write(file, address)
        cmd[native_arg_start:] = _arguments(argv, file, source)
        env[_FILE_PROPERTY] = str(file)
        other = self._other_configuration(argv)
        if other:
            output.warn(
                f"{clean_display(display_path(other))} sets {_FILE_PROPERTY}, so this command takes "
                "packages from the sources of that file, and not from the target. `restore`, "
                "`build`, `run`, `test`, `pack`, and `publish` do use the target."
            )
        # A source of that other file may have one of these names, and another address.
        own_names = [] if other else settings.names_of(route.read_url)
        for name in (source, *own_names):
            env[f"{_CREDENTIAL}{name}"] = f"Username=__token__;Password={route.package_token}"
        if changes:
            env["NUGET_API_KEY"] = route.package_token

    def _other_configuration(self, argv: list[str]) -> Path | None:
        """The file of the project whose RestoreConfigFile wins over the one of this run."""
        command = _command(argv)
        if _takes_properties(command) or command.name in _BY_OPTION | _BY_DIRECTORY:
            return None
        base = self.project_dir(argv)
        files = [
            *self.extra_source_files(argv, base),
            *nearest_named_files(self.project_files, base),
        ]
        return next((path for path in files if _sets_configuration(path)), None)

    def project_dir(self, argv: list[str]) -> Path:
        group = _command(argv).group
        if group not in {"dnx", "new", "nuget", "tool", "workload"}:
            words = positionals(argv[: separator_index(argv, 0)], frozenset())[1:]
            if group == "run" or group.endswith(".cs"):
                # These are for the program.
                words = []
            for word in (arg_value(argv, "--project"), *words):
                path = Path.cwd() / word if word else None
                if path is not None and path.is_dir():
                    return path
                if path is not None and re.search(r"proj$|^\.sln", path.suffix) and path.is_file():
                    return path.parent
        return Path.cwd()

    def pin_source(self, argv: list[str]) -> PinSource | None:
        own = _own_configuration(argv)
        return _first_target([Path(own)]) if own else super().pin_source(argv)

    def project_source(self, directory: Path) -> PinSource | None:
        """The first address of a target in the nearest `nuget.config` that has one."""
        return _first_target(nearest_named_files(CONFIG_NAMES, directory))

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        del argv
        return sorted(base.glob("*.*proj"))

    def file_sources(self, path: Path) -> list[str] | None:
        return [
            element.text or ""
            for element in ET.parse(path).iter()
            if element.tag.rpartition("}")[2] in self.env_prefixes
        ]


@dataclass(frozen=True)
class FileSources:
    addresses: tuple[str, ...]
    # Whether the sources of the files before this one do not count.
    clears: bool
    # Whether it says which packages come from which source.
    maps: bool


def file_package_sources(path: Path) -> FileSources:
    """The package sources that one configuration file names."""
    settings = _Settings()
    settings.add(path)
    root = ET.parse(path).getroot() if path.is_file() else ET.Element("configuration")
    return FileSources(
        tuple(settings.sources().values()),
        clears=root.find("packageSources/clear") is not None,
        maps=root.find("packageSourceMapping/packageSource") is not None,
    )


class _Settings:
    """What the configuration files say together: a later file wins over the ones before it."""

    def __init__(self) -> None:
        self._sections: dict[str, list[ET.Element]] = {}

    def add(self, path: Path) -> None:
        try:
            root = ET.parse(path).getroot()
        except OSError:
            return
        except ET.ParseError:
            output.fatal(f"The NuGet configuration {clean_display(str(path))} is not valid XML.")
        for section in root:
            items = self._sections.setdefault(section.tag, [])
            for item in section:
                if item.tag == "clear":
                    items.clear()
                    continue
                if section.tag in _PATH_SECTIONS or _key(item) in _PATH_SETTINGS:
                    _make_absolute(item, path.parent)
                same = (item.tag, _key(item))
                items[:] = [other for other in items if (other.tag, _key(other)) != same]
                items.append(item)

    def sources(self) -> dict[str, str]:
        """The addresses of the sources that are switched on, by name."""
        off = {
            _key(item)
            for item in self._sections.get("disabledPackageSources", [])
            if item.get("value", "").lower() == "true"
        }
        return {
            item.get("key", ""): item.get("value", "")
            for item in self._sections.get("packageSources", [])
            if _key(item) not in off
        }

    def names_of(self, address: str) -> list[str]:
        """The sources of the person with *address*, whose names no other address has.

        NuGet takes the SDK of a project (`Sdk="NAME/VERSION"`) from them, and not from the
        source of the run.
        """
        others = {
            _key(item)
            for section in ("auditSources", "packageSources")
            for item in self._sections.get(section, [])
            if item.get("value") != address
        }
        return [
            name
            for name, value in self.sources().items()
            if value == address and name.lower() not in others and "=" not in name
        ]

    def write(self, file: Path, address: str) -> str:
        """Write a configuration with *address* as its source, and return the name it has there."""
        sections = {
            tag: items for tag, items in self._sections.items() if tag not in _SOURCE_SECTIONS
        }
        audit = sections.setdefault("auditSources", [])
        names = {_key(item) for item in audit}
        # The other sources of an audit keep their credentials.
        credentials = [
            item
            for item in self._sections.get("packageSourceCredentials", [])
            if _source_name(item.tag) in names
        ]
        # The target has no list of vulnerable packages.
        hosts = [_host(value) for value in self.sources().values()]
        if not audit and (not hosts or not NUGET_ORG_HOSTS.isdisjoint(hosts)):
            audit.append(ET.Element("add", key="nuget.org", value=NUGET_ORG))
        # The credential goes to whatever has this name, in a file that `rvs` does not know too.
        source = f"ravenstash_{secrets.token_hex(4)}"
        add = ET.Element("add", key=source, value=address)
        if address.startswith("http://"):
            add.set("allowInsecureConnections", "true")

        root = ET.Element("configuration")
        # NuGet still reads the file of the person beside this one when it finds it by directory.
        for tag, items in {
            "packageSources": [ET.Element("clear"), add],
            "disabledPackageSources": [ET.Element("clear")],
            "packageSourceMapping": [ET.Element("clear")],
            "packageSourceCredentials": credentials,
            **sections,
        }.items():
            ET.SubElement(root, tag).extend(items)
        ET.ElementTree(root).write(file, encoding="utf-8", xml_declaration=True)
        file.chmod(0o600)
        return source


def _command(argv: list[str]) -> _Command:
    own = argv[: separator_index(argv, 0)]
    if own and own[0].startswith("-") and own[0] not in {"-d", "--diagnostics"}:
        # `dotnet --info`, and options of the host in front of a program.
        return _Command()
    words = [(position, arg) for position, arg in enumerate(own) if not arg.startswith("-")]
    if not words:
        return _Command()
    (position, first), others = words[0], words[1:]
    if first in _VERB_FIRST:
        for place, word in others[:2]:
            if word in {"package", "reference"}:
                return _Command(word, first, place + 1)
        return _Command()
    if first in _GROUPS and others:
        return _Command(first, others[0][1], others[0][0] + 1)
    return _Command(first, "", position + 1)


def _takes_properties(command: _Command) -> bool:
    # `dotnet app.cs` is `dotnet run app.cs`.
    return command.group in _BY_PROPERTY or command.group.endswith(".cs")


def _sets_configuration(path: Path) -> bool:
    """Whether a project file sets RestoreConfigFile also when the environment has it."""
    try:
        elements = list(ET.parse(path).iter())
    except OSError, ET.ParseError:
        return False
    name = _FILE_PROPERTY.lower()
    return any(
        element.tag.rpartition("}")[2].lower() == name
        # `Condition="'$(RestoreConfigFile)' == ''"` is only a default.
        and f"$({name})" not in element.get("Condition", "").lower()
        for element in elements
    )


def _tests_are_built(own: list[str]) -> bool:
    """Whether `dotnet test` gets an assembly: it then is `dotnet vstest`, and restores nothing."""
    return any(
        arg.lower().endswith((".dll", ".exe"))
        and not arg.startswith("-")
        and before not in {"-p", "--property"}
        for before, arg in pairwise(["", *own])
    )


def _has_option(argv: list[str], *names: str) -> bool:
    """Whether an option is there. For NuGet, one with nothing behind its `=` or `:` is not."""
    own = (re.split("[:=]", arg, maxsplit=1) for arg in argv[: separator_index(argv, 0)])
    return any(name in names and value != [""] for name, *value in own)


def _with_equal_sign(arg: str, names: set[str]) -> str:
    """`--source=x` for `--source:x`, which is the same for .NET."""
    name, colon, value = arg.partition(":")
    return f"{name}={value}" if colon and name in names else arg


def _remove(args: list[str], names: set[str]) -> None:
    end = separator_index(args, 0)
    args[:end] = [_with_equal_sign(arg, names) for arg in args[:end]]
    remove_value_options(args, names, 0)


def _own_configuration(argv: list[str]) -> str | None:
    own = argv[: separator_index(argv, 0)]
    group = _command(argv).group
    if group in _HAS_SOURCES:
        # `package list` calls it `--config`, which is another option of other commands.
        short = "--config" if group == "package" else None
        args = [_with_equal_sign(arg, {"--config", "--configfile"}) for arg in own]
        if value := arg_value(args, "--configfile", short):
            return value
    given = [found[1] for arg in own if (found := _GIVEN_FILE.fullmatch(arg))]
    return given[-1] if given else None


def _arguments(argv: list[str], file: Path, source: str) -> list[str]:
    """The arguments for a run with the configuration *file*, in which *source* is the target."""
    name = _command(argv).name
    result = list(argv)
    if name[0] in _HAS_SOURCES:
        names = {"--source", "-s"} if name[0] in _HAS_SHORT_SOURCE else {"--source"}
        _remove(result, names)
        if result != argv and name not in _CHANGES:
            output.note("`--source` has no effect: the target is the only source of this run.")
        _remove(result, {"--configfile"})
        if name[0] == "package":
            _remove(result, {"--config"})
    options: list[str] = []
    if name in _CHANGES:
        _remove(result, {"--api-key", "-k"})
        options = ["--source", source]
    elif name in _BY_OPTION or (name == ("package", "list") and _ASKS_SOURCES & {*argv}):
        options = ["--configfile", str(file)]
    if name == _DELETE and "--non-interactive" not in result:
        # `rvs` has asked already.
        options.append("--non-interactive")
    if _takes_properties(_command(argv)):
        # The last one counts.
        append_native_options(result, [f"-p:{_FILE_PROPERTY}={file}"], 0)
    end = _command(result).end
    behind = result[end:]
    if name in _BY_DIRECTORY:
        behind = _from_another_directory(name, behind)
    return [*result[:end], *options, *behind]


def _from_another_directory(name: tuple[str, str], args: list[str]) -> list[str]:
    """The same arguments, with the full paths of the files they name."""
    if name == _DELETE:
        return args
    if name != _PUSH:
        # A package of templates is a name, a file, or a directory.
        return [str(Path(arg).absolute()) if Path(arg).exists() else arg for arg in args]
    packages = positionals(args, _PUSH_VALUE_OPTIONS)
    return [
        path
        for arg in args
        for path in ([str(file) for file in _packages(arg)] if arg in packages else [arg])
    ]


def _packages(pattern: str) -> list[Path]:
    """The files that one argument of a push stands for: NuGet itself expands `*` and `**`."""
    if not {"*", "?"}.intersection(pattern):
        path = Path(pattern).absolute()
        return [path] if path.is_file() else []
    suffix = ".snupkg" if pattern.lower().endswith(".snupkg") else ".nupkg"
    names = glob.glob(pattern.replace("[", "[[]"), recursive=True)
    found = sorted(Path(name).absolute() for name in names)
    return [path for path in found if path.suffix.lower() == suffix and path.is_file()]


def _pushed_files(argv: list[str]) -> list[Path]:
    arguments = positionals(argv[_command(argv).end :], _PUSH_VALUE_OPTIONS)
    return [path for argument in arguments for path in _packages(argument)]


def _publish_item(path: Path) -> PublishItem:
    identity = "NuGet (ID and version unavailable)"
    try:
        with zipfile.ZipFile(path) as archive:
            [entry] = [
                entry
                for entry in archive.infolist()
                if "/" not in entry.filename and entry.filename.lower().endswith(".nuspec")
            ]
            if entry.file_size <= 1024 * 1024:
                manifest = ET.fromstring(archive.read(entry))
                package = manifest.findtext("{*}metadata/{*}id")
                version = manifest.findtext("{*}metadata/{*}version")
                if package and version:
                    identity = f"NuGet {package.strip()} {version.strip()}"
    except OSError, ValueError, RuntimeError, zipfile.BadZipFile, ET.ParseError:
        pass
    return PublishItem(identity, (str(path),), 1)


def _nuget_version(command: list[str]) -> tuple[int, int]:
    try:
        completed = subprocess.run(
            [*command, "nuget", "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=30,
            # A global.json here may choose another SDK than the run gets.
            cwd=tempfile.gettempdir(),
            env=child_environment(),
        )
    except OSError, subprocess.TimeoutExpired:
        return (0, 0)
    found = re.search(r"(\d+)\.(\d+)\.\d+", completed.stdout)
    return (int(found[1]), int(found[2])) if found else (0, 0)


def _first_target(files: list[Path]) -> PinSource | None:
    for path in files:
        found = file_package_sources(path)
        source = source_of_targets("nuget", path, found.addresses)
        if source is not None or found.clears:
            return source
    return None


def _configuration_files(start: Path, env: Mapping[str, str]) -> list[Path]:
    """The files NuGet reads for a project in *start*; the last one counts most."""
    if sys.platform == "win32":
        user = Path(env.get("APPDATA", "")) / "NuGet"
        machine, more = Path(env.get("ProgramFiles(x86)", "")) / "NuGet" / "Config", user / "config"
    else:
        home = Path(env.get("DOTNET_CLI_HOME") or Path.home()) / ".nuget"
        user, more = home / "NuGet", home / "config"
        shared = "/Library/Application Support" if sys.platform == "darwin" else "/etc/opt"
        machine = Path(shared) / "NuGet" / "Config"
    return [
        *sorted(machine.glob("*.[cC]onfig")),
        *sorted(more.glob("*.[cC]onfig")),
        user / "NuGet.Config",
        *reversed(nearest_named_files(CONFIG_NAMES, start)),
    ]


def _say_what_is_left_out(settings: _Settings, address: str) -> None:
    names = [
        name
        for name, value in settings.sources().items()
        if value != address and _host(value) not in NUGET_ORG_HOSTS
    ]
    if names:
        output.note(
            "The target takes the place of the sources in the NuGet configuration for this run. "
            f"Left out: {clean_display(', '.join(names))}."
        )


def _key(item: ET.Element) -> str:
    return (item.get("key") or item.get("name") or "").lower()


def _source_name(tag: str) -> str:
    """The source an element of `packageSourceCredentials` is about: a space is `_x0020_`."""
    return re.sub(r"_x([0-9A-Fa-f]{4})_", lambda code: chr(int(code[1], 16)), tag).lower()


def _make_absolute(item: ET.Element, base: Path) -> None:
    value = item.get("value", "")
    if value and "://" not in value and not value.startswith(("%", "~", "$")):
        item.set("value", str(base / value))


def _host(address: str) -> str:
    try:
        return (urlsplit(address).hostname or "").lower()
    except ValueError:
        return ""

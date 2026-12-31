"""The per-tool contract that the native launcher drives.

Each wrapped package manager is one adapter: it classifies a command, previews a
publish, injects short-lived credentials, and names the files whose sources the
launcher compares with the selected target. The launcher owns everything else.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar


if TYPE_CHECKING:
    from collections.abc import Mapping

    from ..artifacts.targets import PackageFormat
    from ..publishing import PublishItem
    from .common import PackageOperation, RegistryRoute
    from .pin import PinSource


# Help and version do not resolve packages and need no account or target.
NO_TARGET_ARGS = (["--version"], ["-V"], ["--help"], ["-h"], ["help"])


@dataclass(frozen=True)
class AddressQuestion:
    """A command of the tool that prints where it gets packages from, and the right answer."""

    command: list[str]
    address: str
    # Variables for this command alone.
    env: dict[str, str] = field(default_factory=dict)


class NativeAdapter:
    name: ClassVar[str]
    kind: ClassVar[PackageFormat]
    # Environment variable prefixes whose values may name additional sources.
    env_prefixes: ClassVar[tuple[str, ...]] = ()
    # Project files searched upward from the project directory for other sources.
    project_files: ClassVar[tuple[str, ...]] = ()
    # What to do about a lockfile that names addresses outside the target.
    lockfile_advice: ClassVar[str] = ""

    @property
    def advisory(self) -> str:
        """The `tool_advisories` entry for this client."""
        return self.name

    def command_prefix(self) -> list[str]:
        raise NotImplementedError

    def native_args(self, argv: list[str]) -> list[str]:
        """Return the arguments passed to the tool after its command prefix."""
        return argv

    def needs_target(self, native_args: list[str]) -> bool:
        return native_args not in NO_TARGET_ARGS

    def operations(self, argv: list[str]) -> tuple[PackageOperation, ...]:
        return ("publish",) if self.is_publishing(argv) else ("read",)

    def is_publishing(self, argv: list[str]) -> bool:
        del argv
        return False

    def runs_code(self, argv: list[str]) -> bool:
        """Whether the command fetches packages and then runs code (`uv run`, `npm exec`).

        That code keeps the credential in its environment for the whole run, so
        the launcher asks for the shortest one.
        """
        del argv
        return False

    def publish_items(self, argv: list[str]) -> list[PublishItem]:
        raise NotImplementedError

    def confirmation(self, argv: list[str], env: Mapping[str, str]) -> str | None:
        """Return the question to confirm before a change that is not a publish."""
        del argv, env
        return None

    def preflight(self, argv: list[str], command: list[str]) -> None:
        """Print advisories that need the resolved executable, before the run."""
        del argv, command

    def run_directory(self, argv: list[str], temp_dir: Path) -> Path | None:
        """Return the directory the tool runs in, when it is not the current one."""
        del argv, temp_dir
        return None

    def before_run(self, argv: list[str]) -> None:
        del argv

    def after_failure(self, argv: list[str]) -> None:
        del argv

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
        raise NotImplementedError

    def address_question(
        self, command: list[str], env: Mapping[str, str], route: RegistryRoute
    ) -> AddressQuestion | None:
        """Return how to ask the tool for its address, after `inject` has filled *env*.

        None when the address is among the arguments, which always reach the tool: without
        the credential in *env*, the target then refuses the run.
        """
        del command, env, route
        return None

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        """Return native configuration files that may name sources."""
        del argv, env
        return []

    def project_dir(self, argv: list[str]) -> Path:
        del argv
        return Path.cwd()

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        del argv, base
        return []

    def source_notes(self) -> tuple[str, ...]:
        """Extra warnings shown when sources outside the target were detected."""
        return ()

    def env_values(self, env: Mapping[str, str]) -> list[str]:
        return [
            value
            for key, value in env.items()
            if key.startswith(self.env_prefixes) and isinstance(value, str)
        ]

    def named_registries(self, argv: list[str], env: Mapping[str, str]) -> dict[str, str]:
        """Return the other registries the project names, with a description of each.

        The key goes into a sentence, such as `the @acme registry the project .npmrc
        names`; the value is the address as the file writes it. The launcher gets a
        read credential for each one that is a Ravenstash target of the profile and
        passes them on as `RegistryRoute.scoped_tokens`.
        """
        del argv, env
        return {}

    def file_sources(self, path: Path) -> list[str] | None:
        """Return the texts of a configuration or project file that name package sources.

        None leaves the file to the parsers of `sources.py`. The launcher reads the
        addresses out of the texts and warns about those outside the target.
        """
        del path
        return None

    def pin_source(self, argv: list[str]) -> PinSource | None:
        """Return the default package source the project configures, if the tool has one.

        Whether it pins a Ravenstash target is decided against the profile's
        registry hosts (see `pin.py`).
        """
        return self.project_source(self.project_dir(argv))

    def project_source(self, directory: Path) -> PinSource | None:
        """The same for the project in *directory*, without a command of the tool."""
        del directory
        return None

    def existing_config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        return [path for path in self.config_files(argv, env) if path.is_file()]

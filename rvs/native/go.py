"""Go adapter: `GOPROXY` is the target alone, and the token is in a temporary netrc file.

No other source is left to warn about: the variables of this process win over the settings
that `go env -w` saved, and a `go.mod` names modules, never a server.
"""

import json
import subprocess
from typing import TYPE_CHECKING

from .. import output
from ..runtime import tools
from ..subprocesses import child_environment
from .adapter import AddressQuestion, NativeAdapter
from .common import positionals, write_netrc


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from .common import RegistryRoute


_VALUE_OPTIONS = frozenset({"-C"})
# Commands that need no module, and those of `go mod` and `go work` that only edit a file or
# print the help.
_LOCAL_COMMANDS = frozenset({"bug", "clean", "env", "fmt", "help", "telemetry", "version"})
_LOCAL_PARTS = {"mod": {"", "edit", "init"}, "work": {"", "edit", "init", "use"}}
# `go tool NAME` builds and runs a tool that go.mod names.
_RUNS_CODE = frozenset({"generate", "run", "test", "tool"})
# What adds modules to go.sum, and so asks the checksum database about them.
_ADDS_SUMS = frozenset({"get", "install", "mod", "work"})
# A go.mod may name another toolchain, which a question must not download.
_THIS_TOOLCHAIN = {"GOTOOLCHAIN": "local"}
_CHECKSUM_HINT = (
    "Go looks up modules that are new to go.sum in a public checksum database, which does not "
    "know private ones. If it could not verify a private module, name yours once:\n"
    "  go env -w GONOSUMDB='corp.example/*'"
)


class Go(NativeAdapter):
    name = "go"
    kind = "go"

    def command_prefix(self) -> list[str]:
        return [tools.require("go", install_kind="system")]

    def needs_target(self, native_args: list[str]) -> bool:
        command, *parts = [*positionals(native_args, _VALUE_OPTIONS), ""]
        if not command or command in _LOCAL_COMMANDS:
            return False
        return parts[0] not in _LOCAL_PARTS.get(command, ())

    def runs_code(self, argv: list[str]) -> bool:
        return not _RUNS_CODE.isdisjoint(positionals(argv, _VALUE_OPTIONS)[:1])

    def after_failure(self, argv: list[str]) -> None:
        if _ADDS_SUMS.isdisjoint(positionals(argv, _VALUE_OPTIONS)[:1]):
            return
        settings = _settings(self.command_prefix(), child_environment())
        private = settings.get("GONOSUMDB") or settings.get("GOPRIVATE")
        if settings and not private and settings.get("GOSUMDB") != "off":
            output.note(_CHECKSUM_HINT)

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
        # The address alone: after `,direct` or `|` Go would get a module that this target
        # withholds from somewhere else.
        env["GOPROXY"] = route.read_url
        # Without it, Go never asks a proxy for the modules that GOPRIVATE names.
        env["GONOPROXY"] = "none"
        write_netrc(env, [route.read_url], route.package_token, temp_dir, ports=True)
        if isolate:
            env["GOENV"] = "off"
        # Go reads the netrc file unless GOAUTH, new in Go 1.24, names something else.
        auth = _settings(cmd[:native_arg_start], env).get("GOAUTH", "")
        if auth == "off":
            env["GOAUTH"] = "netrc"
        elif auth and "netrc" not in (part.strip() for part in auth.split(";")):
            env["GOAUTH"] = f"netrc;{auth}"

    def address_question(
        self, command: list[str], env: Mapping[str, str], route: RegistryRoute
    ) -> AddressQuestion:
        del route
        return AddressQuestion([*command, "env", "GOPROXY"], env["GOPROXY"], _THIS_TOOLCHAIN)


def _settings(command: list[str], env: Mapping[str, str]) -> dict[str, str]:
    """The settings that count, from *env* or from the file of `go env -w`."""
    try:
        completed = subprocess.run(
            [*command, "env", "-json", "GOAUTH", "GONOSUMDB", "GOPRIVATE", "GOSUMDB"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
            env={**env, **_THIS_TOOLCHAIN},
        )
        found = json.loads(completed.stdout) if completed.returncode == 0 else {}
    except OSError, ValueError, subprocess.TimeoutExpired:
        return {}
    return {name: value for name, value in found.items() if isinstance(value, str)}

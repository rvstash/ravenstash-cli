"""Registry routes and argument/credential helpers shared by native-tool adapters."""

import json
import netrc
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse

from .. import output
from ..artifacts.routing import CanonicalRouter, npm_auth_token_key, registry_address


if TYPE_CHECKING:
    from ..artifacts.targets import PackageFormat


PackageOperation = Literal["read", "publish", "delete"]

_ROUTER = CanonicalRouter()


@dataclass(frozen=True)
class RegistryRoute:
    kind: PackageFormat
    read_base_url: str
    push_base_url: str | None
    # Opaque server-issued native path without its outer slashes.
    native_path: str
    package_token: str = field(repr=False)
    # Maven looks up credentials by repository ID. A per-run random ID cannot be
    # claimed in advance by a project POM that points elsewhere.
    maven_server_id: str = field(default_factory=lambda: f"rvs-{secrets.token_hex(12)}")
    # The profile and the account that own the target, for the plan-limit hint.
    profile_name: str | None = field(default=None, kw_only=True)
    account_ref: str | None = field(default=None, kw_only=True)
    # How the target is named to the user, such as `repo:acme/frontend`.
    target_display: str | None = field(default=None, kw_only=True)
    # The project's pinned address exactly as its configuration writes it, when
    # the target is the project pin: a tool told this string records it as is.
    pinned_address: str | None = field(default=None, kw_only=True)
    # The root (`BASE/in/ar_x/`) of the Ravenstash target the project pins,
    # used by this run or not; None in a project without a pin.
    pin_root: str | None = field(default=None, kw_only=True)
    # `(registry address, token)` for the other Ravenstash targets the project
    # names (see `NativeAdapter.named_registries`).
    scoped_tokens: tuple[tuple[str, str], ...] = field(default=(), kw_only=True, repr=False)

    @property
    def read_url(self) -> str:
        """The address the tool reads from, as `rvs art endpoint` prints it."""
        return registry_address(self.kind, self.read_base_url, self.native_path)

    @property
    def publish_url(self) -> str:
        """The address the tool publishes to; a private mirror has none."""
        if self.push_base_url is None:
            output.fatal("The selected private mirror is read-only.")
        return registry_address(self.kind, self.push_base_url, self.native_path, publish=True)

    @property
    def pypi_index_url(self) -> str:
        return _ROUTER.pypi_index_url(
            self.read_base_url,
            self.native_path,
        )

    @property
    def pypi_upload_url(self) -> str:
        if self.push_base_url is None:
            output.fatal("The selected private mirror is read-only.")
        return _ROUTER.pypi_upload_url(
            self.push_base_url,
            self.native_path,
        )

    @property
    def npm_registry_url(self) -> str:
        return _ROUTER.npm_registry_url(
            self.read_base_url,
            self.native_path,
        )

    @property
    def npm_upload_registry_url(self) -> str:
        if self.push_base_url is None:
            output.fatal("The selected private mirror is read-only.")
        return _ROUTER.npm_upload_registry_url(
            self.push_base_url,
            self.native_path,
        )

    @property
    def maven_repo_url(self) -> str:
        return _ROUTER.maven_repo_url(
            self.read_base_url,
            self.native_path,
        )

    @property
    def maven_upload_url(self) -> str:
        if self.push_base_url is None:
            output.fatal("The selected private mirror is read-only.")
        return _ROUTER.maven_upload_url(
            self.push_base_url,
            self.native_path,
        )


def arg_value(argv: list[str], option: str, short: str | None = None) -> str | None:
    for index, arg in enumerate(argv):
        if arg == option and index + 1 < len(argv):
            return argv[index + 1]
        if short and arg == short and index + 1 < len(argv):
            return argv[index + 1]
        prefix = f"{option}="
        if arg.startswith(prefix):
            return arg.removeprefix(prefix)
    return None


def separator_index(cmd: list[str], native_arg_start: int) -> int:
    """Return the index of the first `--` in the native arguments, or `len(cmd)`.

    Arguments after `--` belong to the program the tool runs (`npm exec -- eslint
    --fix`), so the wrapper never changes or adds anything there.
    """
    for index in range(native_arg_start, len(cmd)):
        if cmd[index] == "--":
            return index
    return len(cmd)


def append_native_options(cmd: list[str], options: list[str], native_arg_start: int) -> None:
    """Add *options* at the end of the tool's own arguments, before any `--`."""
    end = separator_index(cmd, native_arg_start)
    cmd[end:end] = options


def remove_value_options(
    cmd: list[str],
    option_names: set[str],
    native_arg_start: int,
) -> None:
    end = separator_index(cmd, native_arg_start)
    cleaned = cmd[:native_arg_start]
    skip_next = False
    for arg in cmd[native_arg_start:end]:
        if skip_next:
            skip_next = False
            continue
        if arg in option_names:
            skip_next = True
            continue
        if any(arg.startswith(f"{option}=") for option in option_names):
            continue
        cleaned.append(arg)
    cmd[:] = [*cleaned, *cmd[end:]]


def nearest_named_files(names: tuple[str, ...], start: Path | None = None) -> list[Path]:
    found: list[Path] = []
    base = start or Path.cwd()
    for directory in (base, *base.parents):
        for name in names:
            candidate = directory / name
            if candidate.exists() and candidate.is_file():
                found.append(candidate)
    return found


def positionals(argv: list[str], value_options: frozenset[str]) -> list[str]:
    """Return arguments that are not options or the values of *value_options*."""
    found: list[str] = []
    skip_value = False
    for arg in argv:
        if skip_value:
            skip_value = False
        elif arg in value_options:
            skip_value = True
        elif not arg.startswith("-"):
            found.append(arg)
    return found


def inject_npm_auth(env: dict[str, str], urls: list[str], token: str, prefix: str) -> None:
    for url in urls:
        env[f"{prefix}{npm_auth_token_key(url)}"] = token


def _netrc_value(value: str) -> str:
    """Return *value* for a netrc file, in quotes only when it cannot do without.

    The `go` command does not know quotes: it takes them as part of the value.
    """
    plain = value and not any(char.isspace() or char in "\"'#\\" for char in value)
    return value if plain else json.dumps(value)


def write_netrc(
    env: dict[str, str],
    urls: list[str],
    token: str,
    temp_dir: Path,
    *,
    ports: bool = False,
) -> None:
    """Point `NETRC` at a temporary copy of the user's file with *token* for the hosts of *urls*.

    Most tools look up the host alone. `go` looks up the host with its port when the
    address has one, and *ports* writes that entry: the host alone is another service there.
    """
    parsed = [url for url in map(urlparse, urls) if url.hostname is not None]
    hosts = sorted(
        {
            url.netloc.rsplit("@", 1)[-1] if ports and url.port is not None else str(url.hostname)
            for url in parsed
        }
    )
    if not hosts:
        return
    netrc_path = temp_dir / "netrc"
    original = Path(env.get("NETRC", str(Path.home() / ".netrc"))).expanduser()
    preserved = ""
    if original.is_file():
        try:
            existing = netrc.netrc(str(original))
        except OSError, netrc.NetrcParseError:
            output.fatal("Cannot read native netrc credentials; repair the file before retrying.")
        for host in hosts:
            existing.hosts.pop(host, None)
        for host, (login, account, password) in existing.hosts.items():
            entry = "default" if host == "default" else f"machine {_netrc_value(host)}"
            entry += f" login {_netrc_value(login or '')}"
            if account:
                entry += f" account {_netrc_value(account)}"
            entry += f" password {_netrc_value(password or '')}\n"
            preserved += entry
    lines = [f"machine {host} login __token__ password {token}" for host in hosts]
    netrc_path.write_text(preserved + "\n".join(lines) + "\n", encoding="utf-8")
    netrc_path.chmod(0o600)
    env["NETRC"] = str(netrc_path)

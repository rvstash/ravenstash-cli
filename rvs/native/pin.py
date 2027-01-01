"""The project pin: the Ravenstash target a project names in its own tool configuration.

A project pins a target by naming a Ravenstash address as its default package
source, in the configuration file its package tool already reads:

- uv: the `default = true` index (or the legacy `index-url`) of the nearest
  `uv.toml`, or of the nearest `pyproject.toml` that has a `[tool.uv]` table,
  searched from the workspace root as uv does;
- npm and pnpm: the `registry=` line of the project `.npmrc`;
- Composer: the first Ravenstash address among the `repositories` of `composer.json`;
- Cargo: the registry that takes the place of crates.io in `.cargo/config.toml`;
- .NET: the first Ravenstash address among the package sources of `nuget.config`.

The address alone identifies the target. Ravenstash serves three address
shapes below the profile's own registry hosts, the same ones `rvs art endpoint`
prints:

- `in/ar_...` on the read host: one private repository, whoever reads it;
- `o/SOURCE` on the mirror host: the Ravenstash-provided mirror of SOURCE of
  the account rvs acts for (the address names no account);
- `c/NAME` on the mirror host: the custom mirror NAME of that account.

Any other address, including one on another environment's hosts, is not a pin:
the wrappers keep their usual selection and source warnings for it.
"""

import fnmatch
import json
import re
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

from .. import config as cfg_mod
from ..artifacts.routing import CARGO_SPARSE_PREFIX


if TYPE_CHECKING:
    from collections.abc import Iterable

    from ..config import PackageRegistryEndpoints


PinFamily = Literal["uv", "npm", "composer", "cargo", "nuget"]
PinTargetType = Literal["repository", "official_mirror", "custom_mirror"]

# The last path segment of a format's read address below the target's root.
_READ_ENDINGS = {"pypi": "simple", "nuget": "index.json"}

_TARGET_ADDRESS = re.compile(
    r"(?:sparse\+)?https?://.*/(?:in/ar_[^/]+|[co]/[^/]+)(?:/|/index\.json)?"
)

# npm's own public registry; lockfiles written against it name this host.
NPMJS_HOST = "registry.npmjs.org"


@dataclass(frozen=True)
class PinSource:
    """The default package source a project file names, recognized or not."""

    family: PinFamily
    path: Path
    # The address exactly as the file writes it.
    address: str
    # Later addresses of the file with the shape of a target, for when *address* is none here.
    others: tuple[str, ...] = ()


@dataclass(frozen=True)
class PinAddress:
    """A Ravenstash address of the profile, parsed into its target."""

    target_type: PinTargetType
    # A target the selection syntax accepts: `in/ar_...`, `mirror:SOURCE`, or
    # `custom-mirror:NAME`.
    selector: str
    # The server's native path for the target, without outer slashes.
    native_path: str


@dataclass(frozen=True)
class ProjectPin:
    source: PinSource
    target: PinAddress
    # The target's root with a trailing slash (`BASE/in/ar_x/`), as lockfile
    # addresses on it start.
    root: str | None = None


def source_of_targets(family: PinFamily, path: Path, addresses: Iterable[str]) -> PinSource | None:
    """The *addresses* of a file with the shape of a target, on whatever server."""
    found = [address for address in addresses if _TARGET_ADDRESS.fullmatch(address)]
    return PinSource(family, path, found[0], tuple(found[1:])) if found else None


def display_path(path: Path) -> str:
    """*path* relative to the working directory when it is below it."""
    try:
        return str(path.relative_to(Path.cwd()))
    except ValueError:
        return str(path)


def address_host(address: str) -> str:
    """Name another registry in a message by its host alone.

    Its path, query, or user part may carry a credential (some registries put
    an entitlement token in the path), so only the host is ever printed. A
    value that is not a URL, such as `${REGISTRY}`, is shown as it is.
    """
    if "://" not in address:
        return address
    try:
        parts = urlsplit(address)
        host, port = parts.hostname, parts.port
    except ValueError:
        host, port = None, None
    if not host:
        return "an address rvs cannot read"
    return f"{host}:{port}" if port else host


def _origin(url: str) -> tuple[str, str, int] | None:
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").rstrip(".").lower()
        scheme = parts.scheme.lower()
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError:
        return None
    if scheme not in {"http", "https"} or not host:
        return None
    return scheme, host, port


def _segments_below(base_url: str, url: str) -> list[str] | None:
    """Return the path segments of *url* below *base_url*, or None if it is not below it."""
    if _origin(base_url) is None or _origin(base_url) != _origin(url):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.query or parts.fragment:
        return None
    base_path = urlsplit(base_url).path.rstrip("/")
    path = parts.path
    if base_path and not (path == base_path or path.startswith(base_path + "/")):
        return None
    return [segment for segment in path[len(base_path) :].split("/") if segment]


def classify_address(
    address: str, endpoints: PackageRegistryEndpoints, kind: str
) -> PinAddress | None:
    """Return the target a Ravenstash read address names, or None.

    *address* is a read address: a PyPI index ends with `simple/`, a NuGet source
    with `index.json`, and any other registry is the target's root, which Cargo
    writes as `sparse+https://...`. Publish addresses are not pins.
    """
    if kind == "cargo":
        address = address.removeprefix(CARGO_SPARSE_PREFIX)
    # Development profiles may serve both families below one origin, so a
    # shape that does not fit one base is still tried against the other.
    for base, mirror in ((endpoints.read_base_url, False), (endpoints.mirror_base_url, True)):
        segments = _segments_below(base, address)
        if segments is None:
            continue
        if (ending := _READ_ENDINGS.get(kind)) is not None:
            if segments[-1:] != [ending]:
                continue
            segments = segments[:-1]
        if len(segments) != 2:
            continue
        prefix, name = segments
        if not mirror and prefix == "in" and name.startswith("ar_"):
            return PinAddress("repository", f"in/{name}", f"in/{name}")
        if mirror and prefix == "o":
            return PinAddress("official_mirror", f"mirror:{name}", f"o/{name}")
        if mirror and prefix == "c":
            return PinAddress("custom_mirror", f"custom-mirror:{name}", f"c/{name}")
    return None


def ravenstash_root(url: str, endpoints: PackageRegistryEndpoints) -> str | None:
    """Return the target root (`BASE/in/ar_x`, no slash) a Ravenstash URL is under, or None.

    Unlike `classify_address`, *url* may continue below the target, as a
    package file address in a lockfile does.
    """
    bare = url.split("#", 1)[0].split("?", 1)[0]
    for base, mirror in ((endpoints.read_base_url, False), (endpoints.mirror_base_url, True)):
        segments = _segments_below(base, bare)
        if segments is None or len(segments) < 2:
            continue
        prefix, name = segments[:2]
        if (not mirror and prefix == "in" and name.startswith("ar_")) or (
            mirror and prefix in {"o", "c"}
        ):
            return f"{base.rstrip('/')}/{prefix}/{name}"
    return None


# uv ------------------------------------------------------------------------


def _toml(path: Path) -> dict | None:
    if not path.is_file():
        return None
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return None


def _uv_tool(data: dict | None) -> dict | None:
    tool = data.get("tool") if data is not None else None
    settings = tool.get("uv") if isinstance(tool, dict) else None
    return settings if isinstance(settings, dict) else None


def _workspace_member(root: Path, workspace: dict, project: Path) -> bool:
    relative = project.relative_to(root).as_posix()
    if relative == ".":
        return True

    def matches(key: str) -> bool:
        patterns = workspace.get(key)
        return isinstance(patterns, list) and any(
            isinstance(pattern, str) and fnmatch.fnmatchcase(relative, pattern.strip("/"))
            for pattern in patterns
        )

    return matches("members") and not matches("exclude")


def uv_workspace_root(start: Path) -> Path | None:
    """Return the root of the uv workspace the project at *start* belongs to, or None."""
    project = next(
        (
            directory
            for directory in (start, *start.parents)
            if (directory / "pyproject.toml").is_file()
        ),
        None,
    )
    if project is None:
        return None
    for directory in (project, *project.parents):
        workspace = (_uv_tool(_toml(directory / "pyproject.toml")) or {}).get("workspace")
        if isinstance(workspace, dict) and _workspace_member(directory, workspace, project):
            return directory
    return None


def uv_config_file(start: Path) -> Path | None:
    """Return the file uv reads its project settings from, as uv finds it.

    uv takes the nearest directory with a `uv.toml`, or with a `pyproject.toml`
    that has a `[tool.uv]` table; a `uv.toml` wins over the `pyproject.toml`
    beside it. In a workspace the search starts at the workspace root: uv
    ignores the settings of its members.
    """
    begin = uv_workspace_root(start) or start
    for directory in (begin, *begin.parents):
        uv_toml = directory / "uv.toml"
        if uv_toml.is_file():
            return uv_toml
        pyproject = directory / "pyproject.toml"
        if _uv_tool(_toml(pyproject)) is not None:
            return pyproject
    return None


def uv_settings(path: Path, data: dict) -> dict:
    """Return uv's settings table of a parsed `uv.toml` or `pyproject.toml`."""
    if path.name == "uv.toml":
        return data
    tool = data.get("tool")
    settings = tool.get("uv") if isinstance(tool, dict) else None
    return settings if isinstance(settings, dict) else {}


def uv_indexes(settings: dict) -> list[dict]:
    indexes = settings.get("index")
    if not isinstance(indexes, list):
        return []
    return [item for item in indexes if isinstance(item, dict)]


def uv_default_source(path: Path) -> PinSource | None:
    """Return the default index *path* names, or None when it names none."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, tomllib.TOMLDecodeError:
        return None
    settings = uv_settings(path, data)
    for index in uv_indexes(settings):
        if index.get("default") is True and isinstance(index.get("url"), str):
            return PinSource("uv", path, index["url"])
    legacy = settings.get("index-url")
    if isinstance(legacy, str):
        return PinSource("uv", path, legacy)
    return None


def uv_pin_source(start: Path) -> PinSource | None:
    config = uv_config_file(start)
    return uv_default_source(config) if config is not None else None


# npm and pnpm ----------------------------------------------------------------


def _package_json(directory: Path) -> dict | None:
    path = directory / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError, UnicodeError, ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def npm_project_root(start: Path) -> Path | None:
    """Return the directory whose `.npmrc` is the project configuration.

    npm reads the project `.npmrc` at its local prefix: the nearest directory
    with a `package.json`, or the root of the workspace that directory belongs
    to. pnpm's workspace root has a `pnpm-workspace.yaml`.
    """
    nearest = next(
        (
            directory
            for directory in (start, *start.parents)
            if (directory / "package.json").is_file()
            or (directory / "pnpm-workspace.yaml").is_file()
        ),
        None,
    )
    if nearest is None:
        return None
    for directory in nearest.parents:
        if (directory / "pnpm-workspace.yaml").is_file():
            return directory
        data = _package_json(directory)
        if data and data.get("workspaces"):
            return directory
    return nearest


def npmrc_entries(path: Path) -> list[tuple[str, str]]:
    """Return the `key=value` settings of an npmrc file, in order."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError, UnicodeError:
        return []
    return parse_npmrc(text)


def parse_npmrc(text: str) -> list[tuple[str, str]]:
    """Return the top-level `key=value` settings of npmrc *text*, in order.

    Settings after a `[section]` header belong to that section, not to npm's
    configuration, and are left out.
    """
    entries: list[tuple[str, str]] = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("["):
            break
        if not stripped or stripped.startswith(("#", ";")) or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        entries.append((key.strip(), value))
    return entries


def npmrc_registry(path: Path) -> str | None:
    registry = None
    for key, value in npmrc_entries(path):
        if key == "registry":
            registry = value
    return registry


def npmrc_scoped_registries(path: Path) -> dict[str, str]:
    """Return `@scope -> registry` from the `@scope:registry=` lines of *path*."""
    scoped: dict[str, str] = {}
    for key, value in npmrc_entries(path):
        scope, separator, setting = key.partition(":")
        if separator and setting == "registry" and scope.startswith("@") and len(scope) > 1:
            scoped[scope] = value
    return scoped


def npm_pin_source(start: Path) -> PinSource | None:
    root = npm_project_root(start)
    if root is None:
        return None
    npmrc = root / ".npmrc"
    address = npmrc_registry(npmrc) if npmrc.is_file() else None
    return PinSource("npm", npmrc, address) if address else None


# Both -------------------------------------------------------------------------


def recognize(
    source: PinSource | None, endpoints: PackageRegistryEndpoints, kind: str
) -> ProjectPin | None:
    if source is None:
        return None
    for address in (source.address, *source.others):
        target = classify_address(address, endpoints, kind)
        if target is not None:
            root = ravenstash_root(address, endpoints)
            return ProjectPin(
                replace(source, address=address, others=()),
                target,
                f"{root}/" if root is not None else None,
            )
    return None


def profile_pin(
    source: PinSource | None, profile_name: str, kind: cfg_mod.PackageFormat
) -> ProjectPin | None:
    """The pin that *source* is for the profile, or None when it names none of its targets."""
    if source is None:
        return None
    try:
        endpoints = cfg_mod.load().active_profile(profile_name).native_registries.package(kind)
    except ValueError:
        return None
    return recognize(source, endpoints, kind)


def selection_is_pin(saved: cfg_mod.ArtifactTarget, pin: ProjectPin) -> bool:
    """Whether the saved selection is the target the project pins."""
    if pin.target.target_type == "repository":
        return saved.stable_selector == pin.target.selector
    name = pin.target.native_path.split("/", 1)[1]
    return saved.target_type == pin.target.target_type and saved.mirror_name_cache == name


def same_target(pin: ProjectPin, native_path: str) -> bool:
    return pin.target.native_path == native_path.strip("/")

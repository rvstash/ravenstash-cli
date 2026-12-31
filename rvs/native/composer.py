"""Composer adapter: the target is in a temporary home directory, and the token in a variable.

Composer has no option for the repositories of a project. It reads them from `composer.json`,
and from `config.json` in its home directory. So a run gets a home directory of its own, with
everything of the person's. For one run the target takes the place of packagist.org, and
`composer.json` is not changed.
"""

import json
import os
import shutil
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeGuard
from urllib.parse import urlsplit

from .. import output
from ..runtime import tools
from .adapter import AddressQuestion, NativeAdapter
from .common import arg_value, positionals, remove_value_options
from .pin import source_of_targets


if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

    from .common import RegistryRoute
    from .pin import PinSource


_DIRECTORY_OPTIONS = frozenset({"--working-dir", "-d"})
# What never asks a repository for a package. Only packagist.org has an answer to `search`,
# and Composer looks for packages in the same way while `init` asks its questions.
_LOCAL = frozenset(
    {"", "about", "cc", "check-platform-reqs", "clear-cache", "clearcache", "completion"}
    | {"config", "dump-autoload", "dumpautoload", "help", "init", "licenses", "list", "search"}
    | {"self-update", "selfupdate", "status", "suggests", "validate"}
)
# Every other command may run a plugin or a script, of the project or of a package.
_NO_CODE = frozenset(
    {"audit", "browse", "depends", "diagnose", "fund", "home", "info", "outdated", "prohibits"}
    | {"show", "why", "why-not"}
)
_UPDATES = frozenset({"u", "update", "upgrade"})
# Words of `update` that stand for `--lock`, and not for a package.
_LOCK_WORDS = frozenset({"lock", "mirrors", "nothing"})

# The files of the home directory beside `config.json`. The last three are the packages of
# `composer global`, whose plugins take part in every run.
_HOME_FILES = ("auth.json", "keys.dev.pub", "keys.tags.pub")
_HOME_PROJECT = ("composer.json", "composer.lock", "vendor")

# The names under which a project switches packagist.org off.
PACKAGIST_NAMES = frozenset({"packagist", "packagist.org"})


class Composer(NativeAdapter):
    name = "composer"
    kind = "composer"
    lockfile_advice = (
        "Composer downloads a locked package from the address in composer.lock. "
        "`rvs composer update --lock` replaces the addresses with those of the target, and "
        "keeps every version."
    )

    def command_prefix(self) -> list[str]:
        program = Path(tools.require("composer", install_kind="system"))
        archive = program.with_name("composer.phar")
        if program.suffix.lower() == ".bat" and archive.is_file():
            # A batch file gets its arguments through cmd.exe, which removes the `^` of a version.
            return [tools.require("php", install_kind="system"), str(archive)]
        return [str(program)]

    def needs_target(self, native_args: list[str]) -> bool:
        command, *names = [*_words(native_args), ""]
        if command == "archive":
            # Without a name it packs the project itself.
            return bool(names[:-1])
        return command not in _LOCAL and {"--help", "-h"}.isdisjoint(native_args)

    def runs_code(self, argv: list[str]) -> bool:
        return _NO_CODE.isdisjoint(_words(argv)[:1])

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
        own_home = _home(env)
        home = temp_dir / "composer-home"
        home.mkdir()
        (home / "config.json").write_text(
            json.dumps(_settings(own_home, env, route, isolate=isolate), indent=4),
            encoding="utf-8",
        )
        is_global = _is_global(argv)
        if not isolate:
            for name in _HOME_FILES if is_global else (*_HOME_FILES, *_HOME_PROJECT):
                _link(own_home / name, home / name)
        env["COMPOSER_AUTH"] = _credentials(
            env, route, [own_home / "auth.json", self.project_dir(argv) / "auth.json"]
        )
        if is_global:
            # `composer global` is the same command in the home directory (`run_directory`).
            # The temporary one would take the packages with it.
            del cmd[native_arg_start + argv.index(positionals(argv, _DIRECTORY_OPTIONS)[0])]
            remove_value_options(cmd, set(_DIRECTORY_OPTIONS), native_arg_start)
            env.pop("COMPOSER", None)
        env["COMPOSER_HOME"] = str(home)

    def address_question(
        self, command: list[str], env: Mapping[str, str], route: RegistryRoute
    ) -> AddressQuestion:
        # `composer config` creates the files that it does not find, and the files in the home
        # directory of the run are links to the person's. So the question gets another one.
        home = Path(env["COMPOSER_HOME"]).with_name("composer-question")
        home.mkdir()
        target = {"type": "composer", "url": route.read_url}
        settings = {"repositories": [target, {"packagist.org": False}]}
        (home / "config.json").write_text(json.dumps(settings), encoding="utf-8")
        own = {"COMPOSER_HOME": str(home), "COMPOSER_CACHE_DIR": str(home / "cache")}
        # The list has an answer without `config.json` too, where `config repositories` fails.
        arguments = ["config", "--global", "--list", "--no-plugins", "--no-interaction"]
        return AddressQuestion([*command, *arguments], route.read_url, own)

    def run_directory(self, argv: list[str], temp_dir: Path) -> Path | None:
        del temp_dir
        if not _is_global(argv):
            return None
        home = self.project_dir(argv)
        home.mkdir(parents=True, exist_ok=True)
        return home

    def project_dir(self, argv: list[str]) -> Path:
        if _is_global(argv):
            return _home(os.environ)
        return Path(arg_value(argv, "--working-dir", "-d") or Path.cwd()).resolve()

    # ── what the project names ──

    def config_files(self, argv: list[str], env: Mapping[str, str]) -> list[Path]:
        del argv
        return [_home(env) / "config.json"]

    def extra_source_files(self, argv: list[str], base: Path) -> list[Path]:
        manifest = self._manifest(argv, base)
        command, *names = [*_words(argv), ""]
        if command in _UPDATES and _LOCK_WORDS.issuperset(names[:-1]):
            # It writes every address of the lock file again.
            return [manifest]
        return [manifest, _lock_of(manifest)]

    def file_sources(self, path: Path) -> list[str] | None:
        data = json.loads(path.read_text(encoding="utf-8"))
        if path.name == "composer.lock":
            packages = [*data.get("packages", []), *data.get("packages-dev", [])]
            return [
                url
                for package in packages
                for url in _urls(package.get("dist") or package.get("source"))
            ]
        return list(_urls(data.get("repositories")))

    def pin_source(self, argv: list[str]) -> PinSource | None:
        return _first_target(self._manifest(argv, self.project_dir(argv)))

    def project_source(self, directory: Path) -> PinSource | None:
        return _first_target(manifest_and_lock(directory)[0])

    def named_registries(self, argv: list[str], env: Mapping[str, str]) -> dict[str, str]:
        del env
        manifest = self._manifest(argv, self.project_dir(argv))
        return {
            f"the repository {_place(address)} that {manifest.name} names": address
            for address in _composer_repositories(manifest)
        }

    def _manifest(self, argv: list[str], base: Path) -> Path:
        return base / "composer.json" if _is_global(argv) else manifest_and_lock(base)[0]


def manifest_and_lock(directory: Path) -> tuple[Path, Path]:
    """The two files of the project in *directory*, which the variable `COMPOSER` can rename."""
    manifest = directory / (os.environ.get("COMPOSER", "").strip() or "composer.json")
    return manifest, _lock_of(manifest)


def _lock_of(manifest: Path) -> Path:
    if manifest.suffix == ".json":
        return manifest.with_suffix(".lock")
    return manifest.with_name(f"{manifest.name}.lock")


# ── the arguments ─────────────────────────────────────────────────────────────


def _is_global(argv: list[str]) -> bool:
    """Whether it is `composer global …`, which Composer takes in any shorter form."""
    first = "".join(positionals(argv, _DIRECTORY_OPTIONS)[:1])
    return bool(first) and "global".startswith(first)


def _words(argv: list[str]) -> list[str]:
    """Composer's command and the words after it, without `global` and without options."""
    return positionals(argv, _DIRECTORY_OPTIONS)[_is_global(argv) :]


# ── the home directory ────────────────────────────────────────────────────────


def _home(env: Mapping[str, str]) -> Path:
    """Composer's home directory, found as Composer finds it."""
    if own := env.get("COMPOSER_HOME"):
        return Path(own).absolute()
    if sys.platform == "win32":
        return Path(env.get("APPDATA") or Path.home()) / "Composer"
    found = [Path.home() / ".composer"]
    if _uses_xdg(env):
        found.insert(0, Path(env.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "composer")
    return next((path for path in found if path.is_dir()), found[0])


def _cache(env: Mapping[str, str], home: Path) -> Path:
    """Composer's cache directory for *home*, found as Composer finds it."""
    in_home = home / "cache"
    if env.get("COMPOSER_HOME"):
        return in_home
    if sys.platform == "win32":
        local = env.get("LOCALAPPDATA")
        return Path(local) / "Composer" if local else in_home
    if sys.platform == "darwin":
        return Path.home() / "Library/Caches/composer"
    if not _uses_xdg(env) or (home == Path.home() / ".composer" and in_home.is_dir()):
        return in_home
    return Path(env.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "composer"


def _uses_xdg(env: Mapping[str, str]) -> bool:
    return any(name.startswith("XDG_") for name in env) or Path("/etc/xdg").is_dir()


def _settings(
    home: Path, env: Mapping[str, str], route: RegistryRoute, *, isolate: bool
) -> dict[str, Any]:
    """The `config.json` of the run: the person's, with the target before their repositories."""
    path = home / "config.json"
    settings: dict[str, Any] = {}
    if path.is_file() and not isolate:
        try:
            text = path.read_text(encoding="utf-8")
            # Composer puts its home directory in the place of these letters.
            settings = json.loads(text.replace("{$home}", json.dumps(home.as_posix())[1:-1]))
        except (OSError, ValueError) as exc:
            output.fatal(f"Cannot read {path}, a configuration file of Composer: {exc}")
        if not isinstance(settings, dict):
            output.fatal(f"{path}, a configuration file of Composer, is not a JSON object.")
    config = settings.get("config")
    settings["config"] = config = dict(config) if isinstance(config, dict) else {}
    # Without this the cache would be in the temporary directory.
    config.setdefault("cache-dir", _cache(env, home).as_posix())
    if route.read_url.startswith("http://"):
        # The registry of this profile has no TLS, as a local one.
        config["secure-http"] = False
    target = {"type": "composer", "url": route.read_url}
    others = settings.get("repositories")
    if isinstance(others, dict):
        kept = {name: item for name, item in others.items() if name not in PACKAGIST_NAMES}
        settings["repositories"] = {"target-of-this-run": target, **kept, "packagist.org": False}
    else:
        kept_list = others if isinstance(others, list) else []
        settings["repositories"] = [target, *kept_list, {"packagist.org": False}]
    return settings


def _link(source: Path, link: Path) -> None:
    # Composer creates `auth.json` when it saves a credential that the person typed.
    if not source.exists() and not (source.name == "auth.json" and source.parent.is_dir()):
        return
    try:
        link.symlink_to(source, target_is_directory=source.is_dir())
    except OSError:
        # Windows gives links only to some accounts.
        if source.is_dir():
            shutil.copytree(source, link, symlinks=True)
        elif source.is_file():
            shutil.copy2(source, link)


# ── the credentials ───────────────────────────────────────────────────────────


def _credentials(env: Mapping[str, str], route: RegistryRoute, files: list[Path]) -> str:
    """`COMPOSER_AUTH` for the run: the person's own, with the token of the target's host."""
    text = env.get("COMPOSER_AUTH")
    try:
        found = json.loads(text) if text else {}
    except ValueError:
        found = None
    if not isinstance(found, dict):
        output.fatal("COMPOSER_AUTH is not a JSON object, so Composer could not read it either.")
    credentials: dict[str, Any] = found
    # Composer keeps one credential for each host.
    tokens = {urlsplit(route.read_url).netloc: route.package_token}
    unreadable = {
        _place(address)
        for address, token in route.scoped_tokens
        if tokens.setdefault(urlsplit(address).netloc, token) != token
    }
    for place in sorted(unreadable):
        output.warn(
            f"composer.json also names the repository {place}, and Composer sends one credential "
            "to each host. This run cannot read that repository. Make it an upstream of the "
            "target instead."
        )
    for name, token in tokens.items():
        # Of two kinds of credentials for a host, Composer takes the last: a bearer token.
        bearer = any(name in _section(_json(file), "bearer") for file in files)
        for kind in ("bearer", "http-basic"):
            credentials[kind] = {
                other: value
                for other, value in _section(credentials, kind).items()
                if other != name
            }
        if bearer:
            credentials["bearer"][name] = token
        else:
            credentials["http-basic"][name] = {"username": "__token__", "password": token}
    return json.dumps({kind: value for kind, value in credentials.items() if value})


def _section(data: object, name: str) -> dict[str, Any]:
    section = data.get(name) if isinstance(data, dict) else None
    return section if isinstance(section, dict) else {}


# ── the files of the project ──────────────────────────────────────────────────


def _json(path: Path) -> object:
    """The content of *path*, or None: Composer says itself what is wrong with a file."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None


def _first_target(manifest: Path) -> PinSource | None:
    return source_of_targets("composer", manifest, _composer_repositories(manifest))


def _composer_repositories(manifest: Path) -> list[str]:
    """The addresses of the Composer repositories that *manifest* names, in its order."""
    data = _json(manifest)
    repositories = data.get("repositories") if isinstance(data, dict) else None
    if isinstance(repositories, dict):
        repositories = list(repositories.values())
    return [
        item["url"]
        for item in (repositories if isinstance(repositories, list) else [])
        if is_registry(item)
    ]


def is_registry(item: object) -> TypeGuard[dict[str, Any]]:
    """Whether an entry of `repositories` is a Composer repository, and not a folder or Git."""
    return (
        isinstance(item, dict)
        and item.get("type") == "composer"
        and isinstance(item.get("url"), str)
    )


def _place(address: str) -> str:
    """The last two parts of a repository's address, such as `in/ar_abcdefgh`."""
    return "/".join(urlsplit(address).path.rstrip("/").split("/")[-2:])


def _urls(value: object) -> Iterator[str]:
    """The texts under `url`, at any depth."""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "url" and isinstance(item, str):
                yield item
            else:
                yield from _urls(item)
    elif isinstance(value, list):
        for item in value:
            yield from _urls(item)

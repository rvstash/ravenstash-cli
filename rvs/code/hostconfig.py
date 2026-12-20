"""A profile's Git hosts, read from the rvs configuration with the standard library only.

The Git credential helper (``git-credential-rvs``) and the Claude Code hook run
for many commands and must start fast, so they never import the CLI. This
module reads just enough of ``~/.rvs/config.toml`` to answer one question:
which ``scheme://host[:port]`` origins are the Git hosts of a profile, and
which web addresses (``web_git_bases``) also serve its Git repositories. It
selects the profile as every rvs command does (``--profile``, then
``RVS_PROFILE``, then the shell session, then ``default_profile``) and uses
the production Git hosts until a profile has discovered its own. A
configuration it cannot read is reported as unknown (``None``), never guessed.
"""

import hashlib
import os
import tomllib
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from ..paths import rvs_home


if TYPE_CHECKING:
    from collections.abc import Sequence


# The production Git hosts; ``rvs.config`` has the same defaults (a test keeps them equal).
DEFAULT_GIT_HOSTS = ("https://git.rvsta.sh", "https://git.ravenstash.com")
_DEFAULT_PORTS = {"https": 443, "http": 80}


def origin(protocol: str, host: str) -> str | None:
    """Return the ``scheme://host[:port]`` origin of what git sends a credential helper.

    *host* may carry a port; a default port is dropped and the name is
    lowercased, as the stored Git hosts are. ``None`` when the protocol is
    not HTTP(S) or the host cannot be read.
    """
    scheme = protocol.strip().lower()
    if scheme not in _DEFAULT_PORTS or not host or any(char in host for char in "/?#@\\"):
        return None
    try:
        parsed = urlsplit(f"{scheme}://{host.strip()}")
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not hostname:
        return None
    hostname = hostname.rstrip(".")
    netloc = f"[{hostname}]" if ":" in hostname else hostname
    if port is not None and port != _DEFAULT_PORTS[scheme]:
        netloc = f"{netloc}:{port}"
    return f"{scheme}://{netloc}"


def base_url_origin(value: str) -> str | None:
    """Return the origin of a Git host base URL (``scheme://host[:port]`` without a path)."""
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if parsed.path.strip("/") or parsed.query or parsed.fragment:
        return None
    return origin(parsed.scheme, parsed.netloc)


def netloc(base_url: str) -> str:
    """``host[:port]`` of a Git host base URL, as messages and ``HOST/NAMESPACE/REPO`` name it."""
    return urlsplit(base_url).netloc.lower()


def display_hosts(base_urls: Sequence[str]) -> str:
    """The Git hosts for a message: ``git.rvsta.sh and git.ravenstash.com``."""
    names = [netloc(url) for url in base_urls]
    if len(names) <= 1:
        return "".join(names)
    return f"{', '.join(names[:-1])} and {names[-1]}"


def matching_host(value: str, base_urls: Sequence[str]) -> str | None:
    """The base URL of *base_urls* that *value* names, or ``None``.

    *value* is a base URL, ``host[:port]``, or a host name that only one of
    them has.
    """
    text = value.strip().rstrip("/")
    if "://" in text:
        wanted = base_url_origin(text)
        return next((url for url in base_urls if base_url_origin(url) == wanted), None)
    lowered = text.lower()
    exact = [url for url in base_urls if netloc(url) == lowered]
    if exact:
        return exact[0]
    by_name = [url for url in base_urls if (urlsplit(url).hostname or "") == lowered]
    return by_name[0] if len(by_name) == 1 else None


def read_config() -> dict | None:
    """Return the parsed configuration file, ``{}`` when there is none, ``None`` if unreadable."""
    path = rvs_home() / "config.toml"
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    try:
        raw = tomllib.loads(data.decode("utf-8"))
    except UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    return raw


def _session_profile() -> str | None:
    session_id = os.environ.get("RVS_SESSION_ID", "").strip()
    if not session_id:
        return None
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    try:
        with (rvs_home() / "sessions" / f"{digest}.toml").open("rb") as handle:
            profile = tomllib.load(handle).get("profile")
    except OSError, tomllib.TOMLDecodeError:
        return None
    return profile if isinstance(profile, str) and profile else None


def selected_profile(raw: dict, explicit: str | None = None) -> str:
    """Return the profile an rvs command would use: as ``rvs.config.current_profile_name``."""
    if explicit:
        return explicit
    from_environment = os.environ.get("RVS_PROFILE")
    if from_environment:
        return from_environment
    from_session = _session_profile()
    if from_session:
        return from_session
    default = raw.get("default_profile")
    return default if isinstance(default, str) and default else "default"


def git_host_origins(profile: str | None = None) -> tuple[str, ...] | None:
    """Return the origins of *profile*'s Git hosts (the selected profile by default).

    ``None`` when the configuration cannot be read; the production hosts for a
    profile that is not saved yet or has not discovered its Git hosts.
    """
    raw = read_config()
    if raw is None:
        return None
    profiles = raw.get("profiles", {})
    if not isinstance(profiles, dict):
        return None
    stored = profiles.get(selected_profile(raw, profile))
    if stored is None:
        return DEFAULT_GIT_HOSTS
    if not isinstance(stored, dict):
        return None
    code = stored.get("code")
    if code is None:
        return DEFAULT_GIT_HOSTS
    hosts = code.get("git_hosts") if isinstance(code, dict) else None
    if not isinstance(hosts, dict):
        return None
    found: list[str] = []
    for key in ("internal", "global"):
        value = hosts.get(key)
        if value is None and key == "global":
            continue
        normalized = base_url_origin(value) if isinstance(value, str) else None
        if normalized is None:
            return None
        found.append(normalized)
    return tuple(found)


def _stored_code(raw: dict, profile: str | None) -> dict | None:
    profiles = raw.get("profiles", {})
    stored = profiles.get(selected_profile(raw, profile)) if isinstance(profiles, dict) else None
    code = stored.get("code") if isinstance(stored, dict) else None
    return code if isinstance(code, dict) else None


def _web_bases(code: dict | None) -> list[tuple[str, str]]:
    """``(origin, path)`` of each well-formed stored web address base; others are skipped."""
    items = code.get("web_git_bases") if code is not None else None
    found: list[tuple[str, str]] = []
    for item in items if isinstance(items, list) else ():
        value = item.get("base") if isinstance(item, dict) else None
        if not isinstance(value, str):
            continue
        try:
            parsed = urlsplit(value.strip())
        except ValueError:
            continue
        base_origin = origin(parsed.scheme, parsed.netloc)
        if base_origin is not None and not parsed.query and not parsed.fragment:
            found.append((base_origin, parsed.path.strip("/")))
    return found


def web_git_bases(profile: str | None = None) -> tuple[tuple[str, str], ...]:
    """Return ``(origin, path)`` of *profile*'s web address bases (the selected profile by default).

    Empty when the configuration cannot be read or the profile has discovered none.
    """
    raw = read_config()
    return tuple(_web_bases(_stored_code(raw, profile))) if raw else ()


def is_web_git_address(
    target_origin: str, path: str | None, bases: Sequence[tuple[str, str]]
) -> bool:
    """Whether git's *path* on *target_origin* is below one of the web address *bases*.

    Without a path (``credential.useHttpPath`` off), nothing names a Git
    repository there, so the answer is no.
    """
    if not path:
        return False
    wanted = path.strip("/")
    return any(
        base_origin == target_origin
        and (not prefix or wanted == prefix or wanted.startswith(f"{prefix}/"))
        for base_origin, prefix in bases
    )


def undiscovered_profile(profile: str | None = None) -> tuple[str, bool] | None:
    """Return *profile* (the selected one by default) when it has not discovered its Git hosts.

    That is a profile that is not saved, or saved without the ``code`` table
    that `rvs auth login` writes; the answer is its name and whether it is
    the default profile. ``None`` when it has discovered them, or when the
    configuration cannot be read.
    """
    raw = read_config()
    if raw is None:
        return None
    name = selected_profile(raw, profile)
    profiles = raw.get("profiles", {})
    stored = profiles.get(name) if isinstance(profiles, dict) else None
    if isinstance(stored, dict) and stored.get("code") is not None:
        return None
    if stored is not None and not isinstance(stored, dict):
        return None
    default = raw.get("default_profile")
    return name, name == (default if isinstance(default, str) and default else "default")


def known_git_host_origins(*, web: bool = False) -> tuple[str, ...]:
    """Every Git host rvs may know of: the production ones and each saved profile's.

    For checks that must not miss a Git host, whichever profile is selected; an
    unreadable or malformed configuration adds nothing. With *web*, the
    origins of the profiles' web address bases too, where the credential
    helper also mints Git tokens.
    """
    found: dict[str, None] = dict.fromkeys(DEFAULT_GIT_HOSTS)
    raw = read_config() or {}
    profiles = raw.get("profiles")
    for stored in profiles.values() if isinstance(profiles, dict) else ():
        code = stored.get("code") if isinstance(stored, dict) else None
        hosts = code.get("git_hosts") if isinstance(code, dict) else None
        for value in hosts.values() if isinstance(hosts, dict) else ():
            origin = base_url_origin(value) if isinstance(value, str) else None
            if origin is not None:
                found[origin] = None
        if web:
            found.update((base_origin, None) for base_origin, _ in _web_bases(code))
    return tuple(found)

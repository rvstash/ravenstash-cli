"""Unauthenticated discovery of Git hosting endpoints (``GET /v0/code/meta``).

As for the native registries (:mod:`rvs.artifacts.meta`), rvs reads the route
after a device login and after each access-token refresh and stores the
answer in the profile's optional ``code`` table. Discovery is advisory: a
failure, such as the ``404`` of an API without Code, keeps what is stored and
never fails the command that triggered it. Before the first discovery the
production Git hosts are the defaults, and a `rvs code` command tries the
discovery once itself.
"""

import logging
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

import httpx2 as httpx

from .. import config as cfg_mod
from ..api import api_url, code_path, validate_api_version
from ..client import ApiRouteRetiredError, check_route_lifecycle, rvs_user_agent
from . import hostconfig
from .errors import feature_not_enabled


logger = logging.getLogger(__name__)

_DISCOVERY_TIMEOUT_SECONDS = 5.0

# Features a server lists in ``features``; the set is open.
FEATURE_REPOSITORIES = "repositories"
FEATURE_PULLS = "pulls"
FEATURE_ISSUES = "issues"
FEATURE_LABELS = "labels"
FEATURE_MILESTONES = "milestones"
FEATURE_STATUSES = "statuses"
FEATURE_WEBHOOKS = "webhooks"
FEATURE_IMPORTS = "imports"
FEATURE_RELEASES = "releases"
FEATURE_FORKS = "forks"
FEATURE_DEPLOY_KEYS = "deploy_keys"
# Branches, commits, tags, comparisons, the README, and source archives.
FEATURE_BROWSE = "browse"
# Line comments of pull requests, and reading and dismissing one review.
FEATURE_REVIEW_COMMENTS = "review_comments"

Realm = Literal["internal", "global"]
DiscoveryResult = Literal["changed", "unchanged", "failed"]

# Profiles whose discovery this process already tried, so a command tries once.
_attempted: set[str] = set()


def sync_code_meta(
    profile: str,
    base_url: str,
    *,
    http_client: httpx.Client | None = None,
) -> DiscoveryResult:
    """Refresh *profile*'s stored Code endpoints and report the outcome."""
    _attempted.add(profile)
    url = api_url(base_url, code_path("meta"))
    headers = {"Accept": "application/json", "User-Agent": rvs_user_agent()}
    try:
        if http_client is None:
            with httpx.Client(timeout=_DISCOVERY_TIMEOUT_SECONDS) as client:
                response = client.get(url, headers=headers)
        else:
            response = http_client.get(url, headers=headers, timeout=_DISCOVERY_TIMEOUT_SECONDS)
        check_route_lifecycle(response)
        validate_api_version(response)
        if not response.is_success:
            logger.info(
                "Code discovery failed for profile %s: HTTP %s", profile, response.status_code
            )
            return "failed"
        discovered = cfg_mod.parse_code_endpoints(response.json(), profile_name=profile)
        current = cfg_mod.load().profiles.get(profile)
        if current is None:
            return "unchanged"
        if current.code == discovered:
            return "unchanged"
        cfg_mod.set_profile_metadata(profile, code=discovered)
    except ApiRouteRetiredError:
        raise
    except Exception:  # Discovery is advisory; it must never fail the triggering command.
        logger.info(
            "Code discovery failed for profile %s; keeping stored endpoints",
            profile,
            exc_info=True,
        )
        return "failed"
    return "changed"


def code_endpoints(
    profile_name: str | None = None, *, discover: bool = True
) -> cfg_mod.CodeEndpoints:
    """Return the profile's discovered Code endpoints, or the production defaults.

    When nothing is stored yet and *discover* is true, the route is read once per
    process first (for example after an upgrade, before the next refresh).
    """
    cfg = cfg_mod.load()
    name = profile_name or cfg_mod.current_profile_name(cfg)
    profile = cfg.profiles.get(name)
    if profile is not None and profile.code is not None:
        return profile.code
    if discover and profile is not None and name not in _attempted:
        try:
            sync_code_meta(name, profile.api_url)
        except ApiRouteRetiredError:
            pass  # The command's own request reports it.
        stored = cfg_mod.load().profiles.get(name)
        if stored is not None and stored.code is not None:
            return stored.code
    return cfg_mod.DEFAULT_CODE_ENDPOINTS


@dataclass(frozen=True)
class GitHosts:
    """A profile's Git hosts: ``scheme://host[:port]`` base URLs, and SSH."""

    internal: str
    global_: str | None
    ssh_port: int | None

    @classmethod
    def from_endpoints(cls, endpoints: cfg_mod.CodeEndpoints) -> GitHosts:
        return cls(
            internal=endpoints.internal_git_host,
            global_=endpoints.global_git_host,
            ssh_port=endpoints.ssh.port if endpoints.ssh is not None else None,
        )

    def base_urls(self) -> list[str]:
        return [url for url in (self.internal, self.global_) if url is not None]

    def realm_for(self, scheme: str, hostname: str, port: int | None) -> Realm | None:
        """Return the realm of an HTTP(S) URL's origin when it is one of the Git hosts.

        The origin is compared as the credential helper compares git's host
        (:func:`hostconfig.origin`), so `rvs code` and git agree on a Git host.
        """
        if not hostname:
            return None
        host = f"[{hostname}]" if ":" in hostname else hostname
        origin = hostconfig.origin(scheme, f"{host}:{port}" if port is not None else host)
        if origin is None:
            return None
        if origin == hostconfig.base_url_origin(self.internal):
            return "internal"
        if self.global_ is not None and origin == hostconfig.base_url_origin(self.global_):
            return "global"
        return None

    def hostnames(self) -> set[str]:
        """Host names (without ports) of the Git hosts, which also serve Git over SSH."""
        return {urlsplit(url).hostname or "" for url in self.base_urls()} - {""}

    def display(self) -> str:
        return hostconfig.display_hosts(self.base_urls())


def git_hosts(profile_name: str | None = None) -> GitHosts:
    return GitHosts.from_endpoints(code_endpoints(profile_name))


def has_feature(feature: str, profile_name: str | None = None) -> bool:
    """Whether the server offers *feature*; true while the features are unknown."""
    features = code_endpoints(profile_name).features
    return features is None or feature in features


def require_feature(feature: str, profile_name: str | None = None) -> None:
    """Fail locally with ``FeatureNotEnabled`` when the server lists features without *feature*."""
    if not has_feature(feature, profile_name):
        raise feature_not_enabled(feature)


def minimum_git_version(profile_name: str | None = None) -> str | None:
    return code_endpoints(profile_name).minimum_git_version

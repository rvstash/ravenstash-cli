"""Release identity of the Ravenstash CLI.

This module is the single runtime source of the names under which the CLI is
published, installed, and updated. Build and release tooling reads the same
values from ``packaging/identity.env``; the test suite keeps the two files, the
standalone installers, and every other embedded copy in agreement. It also holds
the published names of the Ravenstash Private Networks client packages that
``rvs net install`` sets up.

A build belongs to one release channel. The stable channel installs ``rvs``;
the insiders channel installs ``rvs-insiders`` beside it, built from the
``insiders`` branch. The two never share an executable name, a state directory,
or a keychain entry, so neither can read, migrate, or replace the other's state.
Each channel's credential helpers for Docker and git are named after its
command (``docker-credential-rvs``, ``git-credential-rvs-insiders``).
Source trees always select the stable channel; an insiders build rewrites only
the ``CHANNEL`` line below (``packaging/scripts/apply_channel.py``).

The ``rvs`` Python package and the ``RVS_*`` environment variables that hold no
local state (tokens, profiles, endpoints) are the same in every channel.
"""

# Release channel of this build. Keep the exact form: the build rewrites it.
CHANNEL = "stable"


class ChannelNames:
    """The executable, state, and asset names that differ between channels."""

    __slots__ = (
        "aliases",
        "asset_stem",
        "command",
        "home_directory",
        "home_environment",
        "keyring_service",
        "product_name",
        "runtime_directory",
    )

    def __init__(
        self,
        *,
        product_name: str,
        command: str,
        aliases: tuple[str, ...],
        home_directory: str,
        home_environment: str,
        keyring_service: str,
        runtime_directory: str,
        asset_stem: str,
    ) -> None:
        self.product_name = product_name
        # Executable users run and its aliases; the Docker credential helper
        # is named after the command.
        self.command = command
        self.aliases = aliases
        # User state: directory below the home directory and its override variable.
        self.home_directory = home_directory
        self.home_environment = home_environment
        # OS keyring service of the credential store and the vault agent's
        # runtime directory.
        self.keyring_service = keyring_service
        self.runtime_directory = runtime_directory
        # Stem of the release assets and of the portable installation receipt.
        self.asset_stem = asset_stem

    @property
    def credential_helper(self) -> str:
        """Return the Docker credential-helper executable of this channel."""
        return f"docker-credential-{self.command}"

    @property
    def git_credential_helper(self) -> str:
        """Return the git credential-helper executable of this channel."""
        return f"git-credential-{self.command}"

    @property
    def executables(self) -> tuple[str, ...]:
        """Return every executable a release of this channel installs."""
        return (self.command, *self.aliases, self.credential_helper, self.git_credential_helper)

    @property
    def receipt_name(self) -> str:
        """Return the receipt written beside the launcher of a portable install."""
        return f"{self.asset_stem}-install.json"


CHANNELS = {
    "stable": ChannelNames(
        product_name="Ravenstash CLI",
        command="rvs",
        aliases=("ravenstash",),
        home_directory=".rvs",
        home_environment="RVS_HOME",
        keyring_service="rvs",
        runtime_directory="rvs",
        asset_stem="ravenstash-cli",
    ),
    "insiders": ChannelNames(
        product_name="Ravenstash CLI Insiders",
        command="rvs-insiders",
        aliases=(),
        home_directory=".rvs-insiders",
        home_environment="RVS_INSIDERS_HOME",
        keyring_service="rvs-insiders",
        runtime_directory="rvs-insiders",
        asset_stem="ravenstash-cli-insiders",
    ),
}
NAMES = CHANNELS[CHANNEL]
INSIDERS = CHANNEL == "insiders"

PRODUCT_NAME = NAMES.product_name
COMMAND = NAMES.command
EXECUTABLES = NAMES.executables
CREDENTIAL_HELPER = NAMES.credential_helper
GIT_CREDENTIAL_HELPER = NAMES.git_credential_helper
HOME_DIRECTORY = NAMES.home_directory
HOME_ENVIRONMENT = NAMES.home_environment
KEYRING_SERVICE = NAMES.keyring_service
RUNTIME_DIRECTORY = NAMES.runtime_directory

# GitHub repository that owns the source and the signed release assets.
REPOSITORY = "rvstash/ravenstash-cli"
REPOSITORY_URL = f"https://github.com/{REPOSITORY}"
RELEASE_API = f"https://api.github.com/repos/{REPOSITORY}"
RELEASE_DOWNLOAD_ROOT = f"{REPOSITORY_URL}/releases/download"
NIX_FLAKE = f"github:{REPOSITORY}"

# Python project, Debian package, and Nix package and profile element. Every
# channel builds the same Python project; only the stable channel publishes
# Debian and Nix packages.
PACKAGE_NAME = "ravenstash-cli"
# Stem of every release asset and of the root directory in a portable archive.
ASSET_STEM = NAMES.asset_stem

# Public release storage: the signed APT repository and channel manifest.
RELEASES_URL = "https://releases.ravenstash.com"
DISTRIBUTION_NAMESPACE = "ravenstash"
APT_REPOSITORY_URL = f"{RELEASES_URL}/{DISTRIBUTION_NAMESPACE}/apt"
CHANNELS_URL = f"{RELEASES_URL}/{DISTRIBUTION_NAMESPACE}/channels.json"

# APT client files and the pinned release key bundled in ``rvs.resources``.
KEYRING_NAME = "ravenstash-cli.gpg"
SOURCE_LIST_NAME = "ravenstash-cli.list"
SIGNING_KEY_NAME = "ravenstash-cli.asc"
APT_KEYRING_PATH = f"/etc/apt/keyrings/{KEYRING_NAME}"
APT_SOURCE_PATH = f"/etc/apt/sources.list.d/{SOURCE_LIST_NAME}"

# Receipt written beside the launcher of a portable installation.
RECEIPT_NAME = NAMES.receipt_name

# Package-manager identifiers; each is completed by a release channel.
HOMEBREW_CASK = "ravenstash-cli"
WINGET_PACKAGE = "Ravenstash.RavenstashCLI"

# Ravenstash Private Networks client packages and their signed repositories, which
# `rvs net install` sets up. The Private Networks client repository publishes them under
# these names (its rvsnet package constants); they are not the CLI's own.
NET_PACKAGES_URL = f"{RELEASES_URL}/net"
NET_PACKAGE = "rvs-net"
NET_TRAY_PACKAGE = "rvs-net-tray"
NET_APT_KEYRING_NAME = "rvs-net-archive-keyring.gpg"
NET_APT_KEYRING_PATH = f"/usr/share/keyrings/{NET_APT_KEYRING_NAME}"
NET_APT_SOURCE_PATH = "/etc/apt/sources.list.d/rvs-net.list"
NET_RPM_KEY_NAME = "rvs-net.asc"
NET_RPM_KEY_PATH = "/etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net"
NET_DNF_REPO_PATH = "/etc/yum.repos.d/rvs-net.repo"
NET_ZYPPER_REPO_PATH = "/etc/zypp/repos.d/rvs-net.repo"
# apk finds a key by its file name, so the name is part of the trust.
NET_APK_KEY_NAME = "rvs-net-1.rsa.pub"
NET_APK_KEY_PATH = f"/etc/apk/keys/{NET_APK_KEY_NAME}"


def archive_name(version: str, target: str) -> str:
    """Return the portable archive asset for one release target."""
    suffix = ".zip" if target.startswith("windows-") else ".tar.gz"
    return f"{archive_root(version, target)}{suffix}"


def archive_root(version: str, target: str) -> str:
    """Return the only top-level directory of a portable archive."""
    return f"{ASSET_STEM}-v{version}-{target}"


def checksums_name(version: str) -> str:
    """Return the signed checksum inventory asset of a release."""
    return f"{ASSET_STEM}-v{version}-checksums.txt"


def debian_package_name(version: str, architecture: str) -> str:
    """Return the Debian package asset for one architecture."""
    return f"{PACKAGE_NAME}_{version}_{architecture}.deb"


def homebrew_cask(channel: str) -> str:
    """Return the Homebrew cask token for a release channel such as ``v0``."""
    return f"{HOMEBREW_CASK}@{channel.removeprefix('v')}"


def winget_package(channel: str) -> str:
    """Return the WinGet package identifier for a release channel such as ``v0``."""
    return f"{WINGET_PACKAGE}.{channel}"


# Names of every channel. The credential guard protects the state of all of
# them, whichever channel runs it.
ALL_COMMANDS = frozenset(
    name for names in CHANNELS.values() for name in (names.command, *names.aliases)
)
ALL_HOME_DIRECTORIES = frozenset(names.home_directory for names in CHANNELS.values())
ALL_HOME_ENVIRONMENTS = frozenset(names.home_environment for names in CHANNELS.values())
ALL_KEYRING_SERVICES = frozenset(names.keyring_service for names in CHANNELS.values())
ALL_CREDENTIAL_HELPERS = frozenset(
    helper
    for names in CHANNELS.values()
    for helper in (names.credential_helper, names.git_credential_helper)
)

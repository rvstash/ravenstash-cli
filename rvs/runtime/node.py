"""Install Node.js runtimes from the official nodejs.org binary distribution.

Downloads from: https://nodejs.org/dist/v{version}/node-v{version}-linux-{arch}.tar.xz

Installs to: ~/.rvs/runtimes/node/<full_version>/
"""

import hashlib
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx2 as httpx

from .. import output
from ..openpgp import VerificationError, keybox_signing_keys, verify_detached_with_keys
from ._install import (
    RUNTIMES_DIR,
    download,
    extract,
    load_command,
    runtime_platform,
    write_env_file,
    write_shim,
)
from .versions import version_key


_INDEX_URL = "https://nodejs.org/dist/index.json"
# Every release key, those of former releasers too: older releases are signed with them.
_RELEASE_KEYS_COMMIT = "aa9c60e03ede6da1e133786ee621a6083b3a5e71"
_RELEASE_KEYRING_SHA256 = "2d5a087531d38843270f5e42961fb930f67f577d9c99028c05afce1c4e2ffe21"
_RELEASE_KEYRING_URL = (
    f"https://raw.githubusercontent.com/nodejs/release-keys/{_RELEASE_KEYS_COMMIT}/gpg/pubring.kbx"
)
# This key was revoked because malware may have copied it on 2026-12-09. The keyring does not
# say so. Of the releases signed with it, only those from before that day count, each with the
# SHA-256 of its SHASUMS256.txt: a date in a signature proves nothing once a key is stolen.
_STOLEN_KEY = bytes.fromhex("CC68F5A3106FF448322E48ED27F5E38D5B0A215F")
_RELEASES_BEFORE_THE_THEFT = {
    "20.13.0": "a5d654503be93f33da0f0877c59d21262cf59365f7fa066ac258a74aaa11bc0e",
    "20.13.1": "e25d7bced722d7b0d1f589b6768733eacf6f9a1bc21f6f03bc643e1791253c16",
    "20.14.0": "46d37b49b64fa74a5e7d1dbae104c7ee6dd25529e72ba22f111f9c0071a5eea7",
    "20.15.0": "cdf1f59c645bd36d5d77197673887db10f4a5bc41182feb3b08e65951f03a46f",
    "20.16.0": "5358218ef19083960f5373b88e1a85f44bccf902ad16ff50eee13e3b8c9cf668",
    "20.17.0": "c949f1775eb9eb7cd8c2ab4172fbce5437069c4f4fcd6360f8f90cf278849dc5",
    "20.18.1": "74f47c6be3c28525ee7c04d785314e82c80c08696db15b8bf7e978b3eba7080f",
    "20.18.3": "72dc51933b18d36c2e2be5cae0bf0741e61118ad3d97568b817882de1ef65337",
    "20.19.0": "5af768d268e09e75c7a4a5cbd6e1c1ae93d211a71a9100f8d46666ecd1a3e61d",
    "20.19.3": "0f51e2f7af51a5224bff57045aa47ae14d148932a37f3150c71071314cbf7de7",
    "20.19.5": "c3173406d6a3b75dca2480fe763a5a8427643d5bf381dc26e2749909b6a8a71d",
    "20.19.6": "c023030edf75df654b4d2bdbf33e99bbe71d6e35cf0558f05521b0189f544032",
    "20.20.0": "7fde9276fbbd072cc4589c2dfe0c559536903ff18a03b8d8d07aae77b9b9f349",
    "20.20.1": "5016bb93cf8663a5409d6fffd04272fa72cc75043bc56ab77dbbdfce7beb7760",
    "20.20.2": "c6f74825d6ddf350ef06600c67fec6ea2f7996cf438a78c3cb2a89b29d4320ed",
    "22.22.0": "782c13291346fa7b5ac3ce3d6f0a466a1c9c317a30471a3f65f9ab7f6f7156c0",
    "22.22.1": "b4e0a68b3fd205e27a000f5722d7932cf31c1e0b6b3d9101bcb153abfd5d8023",
    "22.22.3": "b99296390cb403042da79c14d81e681076a9ac03af062d13f840dadc4ec751b3",
    "22.23.2": "778ac5b2fcdbd68d9c0ae9f4310674faa3af0910bd0d18e7f6597787c40a3e39",
    "23.6.0": "4b024d007e6cf2c83498df036c5f08b82ea31019589d3de4b165335be3b8c994",
    "24.13.0": "10002931019dcfc77706da05664dc133bdffba06c3bf3571102a7b37cb58f15c",
}
_MAX_SIGNED_MANIFEST_BYTES = 16 * 1024 * 1024

# nodejs.org arch strings
_ARCH_MAP = {"x64": "x64", "aarch64": "arm64"}


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def _resolve_full_version(version: str) -> str:
    """Resolve ``latest``, a major (``"20"``), or a major.minor (``"20.11"``)
    version to the newest matching release; a full version must exist."""
    output.info("Fetching Node.js release index ...")
    with httpx.Client(timeout=30.0) as hx:
        resp = hx.get(_INDEX_URL)
        resp.raise_for_status()
        releases: list[dict[str, Any]] = resp.json()

    available = [str(release["version"]).lstrip("v") for release in releases]
    requested = version.strip().lower().lstrip("v").rstrip(".")
    matches = [
        candidate
        for candidate in available
        if requested == "latest" or candidate == requested or candidate.startswith(f"{requested}.")
    ]
    if not matches:
        output.fatal(f"No Node.js release found for '{version}'.")
    return max(matches, key=_version_key)


def _verified_archive_digest(version: str, archive_name: str, temp_dir: Path) -> str:
    keyring = temp_dir / "nodejs-release-keyring.kbx"
    checksums = temp_dir / "SHASUMS256.txt"
    signature = temp_dir / "SHASUMS256.txt.sig"
    download(
        _RELEASE_KEYRING_URL,
        keyring,
        expected_sha256=_RELEASE_KEYRING_SHA256,
    )
    for filename, destination in (
        ("SHASUMS256.txt", checksums),
        ("SHASUMS256.txt.sig", signature),
    ):
        download_url = f"https://nodejs.org/dist/v{version}/{filename}"
        with httpx.stream("GET", download_url, follow_redirects=True, timeout=30.0) as response:
            response.raise_for_status()
            if response.url.scheme != "https":
                output.fatal("Node.js checksum material redirected to a non-HTTPS URL.")
            downloaded = 0
            with destination.open("wb") as target:
                for chunk in response.iter_bytes(65536):
                    downloaded += len(chunk)
                    if downloaded > _MAX_SIGNED_MANIFEST_BYTES:
                        output.fatal("Node.js checksum material exceeds the safety limit.")
                    target.write(chunk)
    manifest = checksums.read_bytes()
    try:
        key = verify_detached_with_keys(
            manifest,
            signature.read_bytes(),
            keybox_signing_keys(keyring.read_bytes()),
            now=int(time.time()),
        )
    except VerificationError as exc:
        output.fatal(f"Node.js release signature verification failed: {exc}.")
    if key.fingerprint == _STOLEN_KEY and hashlib.sha256(
        manifest
    ).hexdigest() != _RELEASES_BEFORE_THE_THEFT.get(version):
        output.fatal(
            f"Node.js {version} is signed with a release key that was revoked on 2026-12-09 because "
            "it may be stolen, and it is not one of the releases signed before that day. Nothing "
            "was installed."
        )
    for line in checksums.read_text(encoding="utf-8").splitlines():
        digest, separator, filename = line.partition("  ")
        if separator and filename == archive_name:
            return digest
    output.fatal(f"Node.js signed manifest does not contain {archive_name}.")


def install(version: str) -> Path:
    """Download and install Node.js *version* to ``~/.rvs/runtimes/node/``.

    *version* may be ``latest``, a major (``"20"``), major.minor (``"20.11"``), or
    full version string (``"20.11.0"``). Returns the installation directory.
    """
    platform_target = runtime_platform()
    if platform_target.system == "linux" and platform_target.libc == "musl":
        output.fatal(
            "Node.js does not publish official musl binaries. Install Node.js "
            "with the system package manager; rvs will use it from PATH."
        )
    arch = _ARCH_MAP[platform_target.arch]

    full_ver = _resolve_full_version(version)
    dest = RUNTIMES_DIR / "node" / full_ver

    if dest.exists():
        output.info(f"Node.js {full_ver} already installed at {dest}")
        return dest

    os_name = {"linux": "linux", "macos": "darwin", "windows": "win"}[platform_target.system]
    extension = (
        "zip" if platform_target.windows else ("tar.gz" if os_name == "darwin" else "tar.xz")
    )
    target = f"{os_name}-{arch}"
    url = f"https://nodejs.org/dist/v{full_ver}/node-v{full_ver}-{target}.{extension}"
    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        archive_name = url.split("/")[-1]
        archive = temp_dir / archive_name
        expected_sha256 = _verified_archive_digest(full_ver, archive_name, temp_dir)
        download(url, archive, expected_sha256=expected_sha256)
        required_node = "node.exe" if platform_target.windows else "bin/node"
        extract(archive, dest, required_paths=(required_node,))

    bin_dir = dest if platform_target.windows else dest / "bin"
    for exe in ("node", "npm", "npx", "corepack"):
        executable = (
            f"{exe}.exe"
            if platform_target.windows and exe in {"node", "corepack"}
            else (f"{exe}.cmd" if platform_target.windows else exe)
        )
        if (bin_dir / executable).exists():
            write_shim(exe, bin_dir / executable, runtime_kind="node")

    write_env_file()
    output.success(f"Node.js {full_ver} installed at {dest}")
    output.info(f"Add to PATH: {load_command(windows=platform_target.windows)}")
    return dest


def list_installed() -> list[tuple[str, Path]]:
    """Return [(version, path), ...] for all rvs-managed Node.js installations."""
    base = RUNTIMES_DIR / "node"
    if not base.exists():
        return []
    return sorted(
        [(p.name, p) for p in base.iterdir() if p.is_dir()],
        key=lambda t: version_key(t[0]),
    )


def find(version_prefix: str) -> Path | None:
    """Return the newest installed Node.js matching *version_prefix*."""
    vp = version_prefix.lstrip("v").rstrip(".")
    if not vp:
        installed = list_installed()
        return installed[-1][1] if installed else None
    matches = [path for ver, path in list_installed() if ver == vp or ver.startswith(vp + ".")]
    return matches[-1] if matches else None


def node_bin(version_prefix: str) -> Path | None:
    """Return the ``node`` binary path for *version_prefix*, or None."""
    base = find(version_prefix)
    if base is None:
        return None
    return base / "node.exe" if os.name == "nt" else base / "bin" / "node"

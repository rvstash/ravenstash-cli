"""What `rvs net install` trusts, and how it checks what it downloads.

The Private Networks client's repositories and releases are signed with three kinds of key,
and this module pins each one. Nothing else adds trust: no option, file, or
environment variable. A downloaded key is checked against its pin before it is
written anywhere, and a package manager is only ever pointed at a checked copy.

- :data:`OPENPGP_FINGERPRINTS`: the v4 fingerprints (40 hexadecimal digits, upper
  case) of the OpenPGP repository key that signs the APT and RPM repositories
  and the Arch packages. A downloaded key file (the APT keyring, the armored key
  for rpm and pacman) must hold this key and nothing else: every primary key and
  subkey in it must be pinned, and it may carry only key, user ID, and signature
  packets.
- :data:`APK_KEY_SHA256`: the SHA-256 (lower-case hexadecimal) of
  ``rvs-net-1.rsa.pub``, the public key of the Alpine repository.
- :data:`RELEASE_ROOT_KEYS`: the Private Networks release root public keys, as the PEM text
  of the Private Networks client's ``rvsnet.DistsignRootKeys``. A root key signs the
  bundle of release signing keys (``distsign.pub``); a signing key signs each
  track's ``manifest.json``, which names the latest version and the SHA-256 of
  every release archive. Arch installs read their version from it; archive
  installs also check the archive against it.

No key is pinned yet: the repository keys do not exist, and the release root keys
wait for the first published release. All three are empty, and an install that
needs one stops with ``NetKeyNotPinned`` before it downloads anything. When the
repository keys exist, their owner publishes the OpenPGP fingerprint and the
SHA-256 of the Alpine key, and pins them here with the root keys.
"""

import base64
import hashlib
import json
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .. import identity
from ..openpgp import (
    PUBLIC_KEY_TAG,
    PUBLIC_SUBKEY_TAG,
    SIGNATURE_TAG,
    USER_ATTRIBUTE_TAG,
    USER_ID_TAG,
    VerificationError,
    dearmor,
    ed25519_verify,
    packets,
    v4_fingerprint,
)
from .errors import CodeError


if TYPE_CHECKING:
    from collections.abc import Collection, Iterable
    from pathlib import Path


OPENPGP_FINGERPRINTS: frozenset[str] = frozenset()
APK_KEY_SHA256: frozenset[str] = frozenset()
RELEASE_ROOT_KEYS = ""

KEY_NOT_PINNED = "NetKeyNotPinned"
KEY_MISMATCH = "NetKeyMismatch"
RELEASE_UNVERIFIED = "NetReleaseUnverified"

# What a method needs pinned.
OPENPGP = "openpgp"
APK = "apk"
RELEASE_ROOTS = "release-roots"
_TRUST_NAMES = {
    OPENPGP: "OpenPGP key for the Private Networks APT, RPM, and Arch packages",
    APK: "Alpine key for the Private Networks APK repository",
    RELEASE_ROOTS: "Private Networks release root key",
}

_KEY_PACKETS = frozenset(
    {SIGNATURE_TAG, PUBLIC_KEY_TAG, USER_ID_TAG, PUBLIC_SUBKEY_TAG, USER_ATTRIBUTE_TAG}
)
_ARMOR_BEGIN = b"-----BEGIN PGP PUBLIC KEY BLOCK-----"
_ARMOR_END = b"-----END PGP PUBLIC KEY BLOCK-----"
_ED25519_KEY_SIZE = 32
_ED25519_SIGNATURE_SIZE = 64
_VERSION_RE = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)", re.ASCII)
_SHA256_RE = re.compile(r"[0-9a-f]{64}", re.ASCII)
_ARCHIVE_DIRECTORIES = frozenset({"systemd", "openrc"})
# The files a Linux release archive holds: the CLI and the daemon at its top
# level, and the service files below systemd/ and openrc/.
ARCHIVE_FILES = frozenset(
    {
        "rvs-net",
        "rvs-netd",
        "LICENSE",
        "systemd/rvs-netd.service",
        "systemd/rvs-netd.defaults",
        "systemd/rvs-net-online.target",
        "systemd/rvs-net-wait-online.service",
        "openrc/rvs-netd",
        "openrc/rvs-netd.confd",
    }
)


# ── Pins ─────────────────────────────────────────────────────────────────────


def pinned(kind: str) -> bool:
    """Whether this rvs pins the key that *kind* needs."""
    if kind == OPENPGP:
        return bool(OPENPGP_FINGERPRINTS)
    if kind == APK:
        return bool(APK_KEY_SHA256)
    return bool(RELEASE_ROOT_KEYS.strip())


def missing(kinds: Iterable[str]) -> list[str]:
    """The names of the keys among *kinds* that this rvs does not pin."""
    return [_TRUST_NAMES[kind] for kind in kinds if not pinned(kind)]


def _update_hint() -> str:
    """How to get a build that pins the client's keys; insiders builds do not update themselves."""
    if identity.INSIDERS:
        return (
            "Rerun the insiders install script: "
            "a newer build that pins the Private Networks keys can install Private Networks."
        )
    return (
        f"Update {identity.COMMAND} (`{identity.COMMAND} update`): "
        "a release that pins the Private Networks keys can install Private Networks."
    )


def require(kinds: Iterable[str]) -> None:
    """Stop with ``NetKeyNotPinned`` unless every key *kinds* need is pinned."""
    names = missing(kinds)
    if names:
        raise CodeError(
            f"This {identity.COMMAND} pins no {' and no '.join(names)} yet, "
            "so it cannot check what it would download, and installs nothing.",
            code=KEY_NOT_PINNED,
            hint=_update_hint(),
        )


def format_fingerprint(fingerprint: str) -> str:
    """A fingerprint in groups of four, as GnuPG prints it."""
    return " ".join(fingerprint[index : index + 4] for index in range(0, len(fingerprint), 4))


# ── Repository keys ──────────────────────────────────────────────────────────


def _key_packets(data: bytes) -> bytes:
    """The binary packets of a key file: binary, or exactly one armored public key block."""
    if not data.lstrip().startswith(b"-----BEGIN "):
        return data
    text = data.strip()
    first_line = text.split(b"\n", 1)[0].rstrip(b"\r")
    # Only one block: rpm and pacman-key would import every block of a file.
    one_block = text.count(b"-----BEGIN ") == 1 and text.count(b"-----END ") == 1
    if first_line != _ARMOR_BEGIN or not text.endswith(_ARMOR_END) or not one_block:
        raise VerificationError("the key file is not exactly one armored public key block")
    return dearmor(text)


def openpgp_fingerprints(data: bytes) -> tuple[list[str], list[str]]:
    """The fingerprints of the primary keys and of the subkeys in a public key file."""
    primaries: list[str] = []
    subkeys: list[str] = []
    for tag, body in packets(_key_packets(data)):
        if tag not in _KEY_PACKETS:
            raise VerificationError(f"the key file holds an OpenPGP packet of type {tag}")
        if tag in {PUBLIC_KEY_TAG, PUBLIC_SUBKEY_TAG}:
            if not body or body[0] != 4:
                raise VerificationError("the key file holds a key that is not an OpenPGP v4 key")
            found = primaries if tag == PUBLIC_KEY_TAG else subkeys
            found.append(v4_fingerprint(body).hex().upper())
    if not primaries:
        raise VerificationError("the key file holds no public key")
    return primaries, subkeys


def check_openpgp_key(data: bytes, url: str) -> list[str]:
    """Check a downloaded OpenPGP key file against the pins; return its primary fingerprints."""
    require([OPENPGP])
    try:
        primaries, subkeys = openpgp_fingerprints(data)
    except VerificationError as exc:
        raise _mismatch(url, str(exc)) from exc
    unknown = [item for item in (*primaries, *subkeys) if item not in OPENPGP_FINGERPRINTS]
    if unknown:
        raise _mismatch(
            url, f"it holds the key {format_fingerprint(unknown[0])}, which is not pinned"
        )
    return primaries


def check_apk_key(data: bytes, url: str) -> str:
    """Check a downloaded Alpine key file against the pins; return its SHA-256."""
    require([APK])
    digest = hashlib.sha256(data).hexdigest()
    if digest not in APK_KEY_SHA256:
        raise _mismatch(url, f"its SHA-256 is {digest}, which is not pinned")
    return digest


def _mismatch(url: str, reason: str) -> CodeError:
    return CodeError(
        f"The key at {url} is not the pinned Private Networks key: {reason}. "
        "Nothing was installed.",
        code=KEY_MISMATCH,
        hint=(
            "Someone may have changed the key or the connection. Check RVS_NET_PACKAGES_URL "
            f"and your network, and update {identity.COMMAND} if Private Networks changed its keys."
        ),
    )


# ── Release manifests ────────────────────────────────────────────────────────


def _unverified(message: str) -> CodeError:
    return CodeError(
        f"{message}. Nothing was installed.",
        code=RELEASE_UNVERIFIED,
        hint="Someone may have changed the release or the connection; try again later.",
    )


def pem_keys(text: str | bytes, kind: str) -> list[bytes]:
    """The 32-byte Ed25519 keys of a bundle of PEM blocks of type *kind*.

    Anything but those blocks and white space makes it invalid.
    """
    raw = text.encode("ascii", "replace") if isinstance(text, str) else text
    pattern = re.compile(
        rb"-----BEGIN "
        + kind.encode()
        + rb"-----\s*([A-Za-z0-9+/=\s]*?)\s*-----END "
        + kind.encode()
        + rb"-----"
    )
    keys: list[bytes] = []
    position = 0
    for match in pattern.finditer(raw):
        if raw[position : match.start()].strip():
            raise VerificationError(f"the {kind} bundle holds something else")
        try:
            key = base64.b64decode(b"".join(match.group(1).split()), validate=True)
        except ValueError as exc:
            raise VerificationError(f"a {kind} is not valid base64") from exc
        if len(key) != _ED25519_KEY_SIZE:
            raise VerificationError(f"a {kind} is not an Ed25519 key")
        keys.append(key)
        position = match.end()
    if raw[position:].strip() or not keys:
        raise VerificationError(f"the {kind} bundle is not valid")
    return keys


def root_keys() -> list[bytes]:
    """The pinned release root keys."""
    require([RELEASE_ROOTS])
    return pem_keys(RELEASE_ROOT_KEYS, "ROOT PUBLIC KEY")


def signing_keys(bundle: bytes, signature: bytes) -> list[bytes]:
    """The release signing keys of *bundle* (``distsign.pub``), once a root key signed it."""
    roots = root_keys()
    if len(signature) != _ED25519_SIGNATURE_SIZE or not any(
        ed25519_verify(root, bundle, signature) for root in roots
    ):
        raise _unverified(
            "The Private Networks release signing keys are not signed by a pinned root key"
        )
    try:
        return pem_keys(bundle, "SIGNING PUBLIC KEY")
    except VerificationError as exc:
        raise _unverified(
            f"The Private Networks release signing keys are not valid ({exc})"
        ) from exc


def check_signed(data: bytes, signature: bytes, keys: Collection[bytes], what: str) -> None:
    """Check a release file's signature: Ed25519 over its BLAKE2s-256 hash and length."""
    message = hashlib.blake2s(data).digest() + len(data).to_bytes(8, "little")
    if len(signature) != _ED25519_SIGNATURE_SIZE or not any(
        ed25519_verify(key, message, signature) for key in keys
    ):
        raise _unverified(f"The signature of {what} is not valid")


@dataclass(frozen=True)
class ReleaseFile:
    """One release archive that a channel manifest names."""

    name: str
    size: int
    sha256: str


@dataclass(frozen=True)
class ChannelManifest:
    """A track's latest release: its version, and its archives by ``GOOS/GOARCH``."""

    track: str
    version: str
    files: dict[str, ReleaseFile]


def archive_name(version: str, goos: str, goarch: str) -> str:
    """The release archive of a version and platform, as the Private Networks client names it."""
    extension = ".zip" if goos in {"windows", "darwin"} else ".tgz"
    return f"rvs-net_{version}_{goos}_{goarch}{extension}"


def parse_manifest(data: bytes, track: str) -> ChannelManifest:
    """Read a verified ``manifest.json`` and check it as the Private Networks client does."""
    try:
        payload: Any = json.loads(data)
    except ValueError as exc:
        raise _unverified("The Private Networks release manifest is not JSON") from exc
    if not isinstance(payload, dict):
        raise _unverified("The Private Networks release manifest is not an object")
    version = payload.get("version")
    files = payload.get("files")
    if payload.get("schema") != 1:
        raise _unverified("The Private Networks release manifest has an unknown schema")
    if payload.get("track") != track:
        raise _unverified(f"The Private Networks release manifest is not for the {track} track")
    if not isinstance(version, str) or _VERSION_RE.fullmatch(version) is None:
        raise _unverified("The Private Networks release manifest has an invalid version")
    if not isinstance(files, dict) or not files:
        raise _unverified("The Private Networks release manifest lists no files")
    parsed: dict[str, ReleaseFile] = {}
    for platform, entry in files.items():
        goos, _, goarch = str(platform).partition("/")
        if (
            not isinstance(entry, dict)
            or entry.get("name") != archive_name(version, goos, goarch)
            or not isinstance(entry.get("size"), int)
            or isinstance(entry.get("size"), bool)
            or entry["size"] <= 0
            or not isinstance(entry.get("sha256"), str)
            or _SHA256_RE.fullmatch(entry["sha256"]) is None
        ):
            raise _unverified(
                f"The Private Networks release manifest has an invalid entry for {platform}"
            )
        parsed[platform] = ReleaseFile(entry["name"], entry["size"], entry["sha256"])
    return ChannelManifest(track, version, parsed)


# ── Release archives ─────────────────────────────────────────────────────────


def check_archive(path: Path, expected: ReleaseFile) -> None:
    """Check a downloaded archive's size and SHA-256 against the verified manifest."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    if size != expected.size or digest.hexdigest() != expected.sha256:
        raise _unverified(f"{expected.name} does not match the signed release manifest")


def extract_archive(path: Path, destination: Path, required: Collection[str]) -> None:
    """Extract a checked release archive, which may hold only the known files.

    Each of *required* must be a regular file in it.
    """
    import tarfile

    try:
        with tarfile.open(path, "r:gz") as bundle:
            members = bundle.getmembers()
            names: set[str] = set()
            for member in members:
                name = member.name.removeprefix("./").rstrip("/")
                if member.isdir() and name in _ARCHIVE_DIRECTORIES:
                    continue
                if not member.isreg() or name not in ARCHIVE_FILES or name in names:
                    raise _unverified(f"{path.name} holds an unexpected entry: {member.name}")
                names.add(name)
            absent = sorted(set(required) - names)
            if absent:
                raise _unverified(f"{path.name} has no {absent[0]}")
            bundle.extractall(destination, filter="data")
    except (tarfile.TarError, OSError, EOFError) as exc:
        raise _unverified(f"{path.name} cannot be read ({exc})") from exc


__all__ = [
    "APK",
    "APK_KEY_SHA256",
    "ARCHIVE_FILES",
    "KEY_MISMATCH",
    "KEY_NOT_PINNED",
    "OPENPGP",
    "OPENPGP_FINGERPRINTS",
    "RELEASE_ROOTS",
    "RELEASE_ROOT_KEYS",
    "RELEASE_UNVERIFIED",
    "ChannelManifest",
    "ReleaseFile",
    "archive_name",
    "check_apk_key",
    "check_archive",
    "check_openpgp_key",
    "check_signed",
    "extract_archive",
    "format_fingerprint",
    "missing",
    "openpgp_fingerprints",
    "parse_manifest",
    "pem_keys",
    "pinned",
    "require",
    "root_keys",
    "signing_keys",
]

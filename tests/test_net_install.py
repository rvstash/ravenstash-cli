"""`rvs net install`: detection, the method, the plan, the pinned keys, and the steps.

Nothing here changes the test machine: the system is a :class:`System` value,
downloads come from ``httpx2_mock``, and the privileged steps go to a recorder
instead of ``sudo``. The keys are synthetic: the OpenPGP keys of
``release_signing``, and Ed25519 release keys made from fixed seeds by the
signer below, which follows RFC 8032 and is checked against its first test
vector.
"""

import base64
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Any

import pytest
from release_signing import (
    OTHER_P,
    OTHER_Q,
    PUBLIC_KEY_TAG,
    TEST_KEY_FINGERPRINT,
    armor,
    fingerprint,
    old_format_packet,
    public_key_body,
)
from rvs import identity, openpgp
from rvs.net import client_program, install_plan, install_trust, installer
from rvs.net.errors import CodeError
from rvs.net.install_plan import (
    AddLine,
    MethodChoice,
    Run,
    Staged,
    System,
    Write,
    build_plan,
    choose_method,
)
from rvs.subprocesses import ChildStatus


BASE = "https://releases.ravenstash.com/net"
KEYRING_URL = f"{BASE}/apt/rvs-net-archive-keyring.gpg"
RPM_KEY_URL = f"{BASE}/rpm/rvs-net.asc"
APK_KEY_URL = f"{BASE}/apk/rvs-net-1.rsa.pub"
VERSION = "0.2.0"
USER_ID_TAG = 13
SUBKEY_TAG = 14
SECRET_KEY_TAG = 5

DEBIAN = {"ID": "debian", "PRETTY_NAME": "Debian GNU/Linux 13 (trixie)", "VERSION_ID": "13"}
FEDORA = {"ID": "fedora", "PRETTY_NAME": "Fedora Linux 43 (Server Edition)"}
OPENSUSE = {"ID": "opensuse-leap", "ID_LIKE": "suse opensuse", "PRETTY_NAME": "openSUSE Leap 16.0"}
ALPINE = {"ID": "alpine", "PRETTY_NAME": "Alpine Linux v3.23"}
ARCH = {"ID": "arch", "PRETTY_NAME": "Arch Linux"}
GENTOO = {"ID": "gentoo", "PRETTY_NAME": "Gentoo Linux"}
TOOLS = {
    "apt": {"apt-get", "dpkg-query"},
    "dnf": {"dnf", "rpm"},
    "zypper": {"zypper", "rpm"},
    "apk": {"apk"},
    "pacman": {"pacman", "pacman-key"},
}


def system(os_release: dict[str, str] | None = None, **overrides: Any) -> System:
    """A Linux system: Debian on x86-64 with systemd, used by ada through sudo."""
    release = DEBIAN if os_release is None else os_release
    family = System(kernel="linux", machine="x86_64", os_release=release).family
    values: dict[str, Any] = {
        "kernel": "linux",
        "machine": "x86_64",
        "os_release": release,
        "service": "systemd",
        "root": False,
        "tools": frozenset({"sudo", *TOOLS.get(family or "", set())}),
        "user": "ada",
    }
    values.update(overrides)
    return System(**values)


def plan_for(sys: System, method: str = "auto", **options: Any) -> install_plan.Plan:
    options.setdefault("track", "stable")
    options.setdefault("tray", False)
    options.setdefault("base", BASE)
    return build_plan(sys, choose_method(sys, method), **options)


def steps(plan: install_plan.Plan) -> list[str]:
    return [install_plan.step_lines(step, sudo=False)[0] for step in plan.steps]


# ── Ed25519 release keys (RFC 8032) ──────────────────────────────────────────


def _encode(point: Any) -> bytes:
    x, y, z, _t = point
    inverse = pow(z, openpgp._P - 2, openpgp._P)
    x, y = x * inverse % openpgp._P, y * inverse % openpgp._P
    return (y | (x & 1) << 255).to_bytes(32, "little")


class Ed25519Key:
    """An Ed25519 key from a 32-byte seed."""

    def __init__(self, seed: bytes) -> None:
        digest = hashlib.sha512(seed).digest()
        scalar = int.from_bytes(digest[:32], "little")
        scalar &= (1 << 254) - 8
        scalar |= 1 << 254
        self._scalar = scalar
        self._prefix = digest[32:]
        self.public = _encode(openpgp._point_multiply(scalar, openpgp._BASE))

    def sign(self, message: bytes) -> bytes:
        nonce = int.from_bytes(hashlib.sha512(self._prefix + message).digest(), "little")
        nonce %= openpgp._L
        r = _encode(openpgp._point_multiply(nonce, openpgp._BASE))
        challenge = hashlib.sha512(r + self.public + message).digest()
        k = int.from_bytes(challenge, "little") % openpgp._L
        return r + ((nonce + k * self._scalar) % openpgp._L).to_bytes(32, "little")

    def pem(self, kind: str) -> str:
        return f"-----BEGIN {kind}-----\n{base64.b64encode(self.public).decode()}\n-----END {kind}-----\n"

    def sign_file(self, data: bytes) -> bytes:
        return self.sign(hashlib.blake2s(data).digest() + len(data).to_bytes(8, "little"))


ROOT = Ed25519Key(hashlib.sha256(b"net test root").digest())
OTHER_ROOT = Ed25519Key(hashlib.sha256(b"another root").digest())
SIGNING = Ed25519Key(hashlib.sha256(b"net test signing").digest())


def test_the_test_signer_matches_rfc_8032() -> None:
    key = Ed25519Key(
        bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    )
    assert key.public.hex() == ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")
    assert key.sign(b"").hex() == (
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"
    )


# ── Key files ────────────────────────────────────────────────────────────────


OTHER_KEY_BODY = public_key_body(OTHER_P * OTHER_Q)
OTHER_FINGERPRINT = fingerprint(OTHER_KEY_BODY)


def key_packets(*bodies: bytes, tag: int = PUBLIC_KEY_TAG) -> bytes:
    data = b""
    for body in bodies or (public_key_body(),):
        data += old_format_packet(tag, body)
        data += old_format_packet(
            USER_ID_TAG, b"Ravenstash Private Networks packages <test@example.test>"
        )
    return data


KEYRING = key_packets()
ARMORED_KEY = armor(KEYRING, block="PUBLIC KEY BLOCK", headers=("Comment: test",))
APK_KEY = b"-----BEGIN PUBLIC KEY-----\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEA\n-----END PUBLIC KEY-----\n"


@pytest.fixture
def pinned(monkeypatch) -> None:
    """Pin the synthetic keys, through the module's own constants."""
    monkeypatch.setattr(install_trust, "OPENPGP_FINGERPRINTS", frozenset({TEST_KEY_FINGERPRINT}))
    monkeypatch.setattr(
        install_trust, "APK_KEY_SHA256", frozenset({hashlib.sha256(APK_KEY).hexdigest()})
    )
    monkeypatch.setattr(install_trust, "RELEASE_ROOT_KEYS", ROOT.pem("ROOT PUBLIC KEY"))


@pytest.fixture
def unpinned(monkeypatch) -> None:
    """This rvs as shipped today: no key is pinned."""
    monkeypatch.setattr(install_trust, "OPENPGP_FINGERPRINTS", frozenset())
    monkeypatch.setattr(install_trust, "APK_KEY_SHA256", frozenset())
    monkeypatch.setattr(install_trust, "RELEASE_ROOT_KEYS", "")


def test_shipped_pins_are_well_formed() -> None:
    for item in install_trust.OPENPGP_FINGERPRINTS:
        assert len(item) == 40
        assert item == item.upper()
        bytes.fromhex(item)
    for item in install_trust.APK_KEY_SHA256:
        assert len(item) == 64
        assert item == item.lower()
        bytes.fromhex(item)
    if install_trust.RELEASE_ROOT_KEYS.strip():
        assert install_trust.root_keys()


def test_only_code_adds_trust() -> None:
    # No environment variable, option, or file adds a trusted key.
    import inspect

    source = inspect.getsource(install_trust)
    assert "import os" not in source
    assert "environ[" not in source
    assert "getenv(" not in source


def test_the_fingerprints_of_a_key_file(pinned) -> None:
    assert install_trust.openpgp_fingerprints(KEYRING) == ([TEST_KEY_FINGERPRINT], [])
    assert install_trust.openpgp_fingerprints(ARMORED_KEY) == ([TEST_KEY_FINGERPRINT], [])
    crlf = armor(KEYRING, block="PUBLIC KEY BLOCK", newline="\r\n")
    assert install_trust.check_openpgp_key(crlf, KEYRING_URL) == [TEST_KEY_FINGERPRINT]
    with_subkey = KEYRING + old_format_packet(SUBKEY_TAG, OTHER_KEY_BODY)
    assert install_trust.openpgp_fingerprints(with_subkey) == (
        [TEST_KEY_FINGERPRINT],
        [OTHER_FINGERPRINT],
    )


def test_an_empty_pin_set_fails_closed(unpinned) -> None:
    for check, data, url in (
        (install_trust.check_openpgp_key, KEYRING, KEYRING_URL),
        (install_trust.check_apk_key, APK_KEY, APK_KEY_URL),
    ):
        with pytest.raises(CodeError) as caught:
            check(data, url)
        assert caught.value.code == "NetKeyNotPinned"
    with pytest.raises(CodeError) as caught:
        install_trust.root_keys()
    assert caught.value.code == "NetKeyNotPinned"
    assert "installs nothing" in caught.value.message
    assert install_trust.missing([install_trust.OPENPGP, install_trust.APK]) == [
        "OpenPGP key for the Private Networks APT, RPM, and Arch packages",
        "Alpine key for the Private Networks APK repository",
    ]
    assert caught.value.hint == (
        "Update rvs (`rvs update`): a release that pins the Private Networks keys "
        "can install Private Networks."
    )


def test_an_insiders_build_without_the_pins_points_to_its_install_script(
    unpinned, monkeypatch
) -> None:
    # Insiders builds do not update themselves, so `update` is not the way to new pins.
    monkeypatch.setattr(identity, "INSIDERS", True)
    monkeypatch.setattr(identity, "COMMAND", "rvs-insiders")
    with pytest.raises(CodeError) as caught:
        install_trust.require([install_trust.OPENPGP])
    assert "This rvs-insiders pins no OpenPGP key" in caught.value.message
    assert caught.value.hint is not None
    assert "insiders install script" in caught.value.hint
    assert "update" not in caught.value.hint


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (key_packets(OTHER_KEY_BODY), f"holds the key {OTHER_FINGERPRINT[:4]}"),
        # A second key next to the pinned one would be trusted by the package manager.
        (key_packets(public_key_body(), OTHER_KEY_BODY), "which is not pinned"),
        (KEYRING + old_format_packet(SUBKEY_TAG, OTHER_KEY_BODY), "which is not pinned"),
        (
            ARMORED_KEY + armor(key_packets(OTHER_KEY_BODY), block="PUBLIC KEY BLOCK"),
            "exactly one armored public key block",
        ),
        (b"garbage\n" + ARMORED_KEY, "invalid OpenPGP packet header"),
        (ARMORED_KEY.replace(b"PUBLIC KEY", b"PRIVATE KEY"), "exactly one armored"),
        (KEYRING + old_format_packet(SECRET_KEY_TAG, b"\x04"), "packet of type 5"),
        (old_format_packet(PUBLIC_KEY_TAG, b"\x05" + public_key_body()[1:]), "not an OpenPGP v4"),
        (old_format_packet(USER_ID_TAG, b"just a name"), "holds no public key"),
        (b"", "holds no public key"),
    ],
)
def test_a_key_that_is_not_the_pinned_one_is_refused(pinned, data: bytes, reason: str) -> None:
    with pytest.raises(CodeError) as caught:
        install_trust.check_openpgp_key(data, KEYRING_URL)
    assert caught.value.code == "NetKeyMismatch"
    assert reason in caught.value.message
    assert KEYRING_URL in caught.value.message


def test_the_alpine_key_must_have_a_pinned_digest(pinned) -> None:
    assert install_trust.check_apk_key(APK_KEY, APK_KEY_URL) == hashlib.sha256(APK_KEY).hexdigest()
    with pytest.raises(CodeError) as caught:
        install_trust.check_apk_key(APK_KEY + b"\n", APK_KEY_URL)
    assert caught.value.code == "NetKeyMismatch"


def test_fingerprints_read_in_groups() -> None:
    assert install_trust.format_fingerprint("0123456789ABCDEF") == "0123 4567 89AB CDEF"


# ── Release manifests and archives ───────────────────────────────────────────


def tgz(files: dict[str, bytes], *, extra: list[tarfile.TarInfo] | None = None) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as bundle:
        for name, data in files.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o755
            bundle.addfile(member, io.BytesIO(data))
        for member in extra or []:
            bundle.addfile(member)
    return buffer.getvalue()


ARCHIVE_FILES = {
    name: f"{name} contents\n".encode() for name in sorted(install_trust.ARCHIVE_FILES)
}


def release(
    archive: bytes | None = None, *, track: str = "stable", version: str = VERSION
) -> dict[str, bytes]:
    """The signed release-channel files of a track, by URL."""
    archive = tgz(ARCHIVE_FILES) if archive is None else archive
    name = f"rvs-net_{version}_linux_amd64.tgz"
    manifest = json.dumps(
        {
            "schema": 1,
            "track": track,
            "version": version,
            "upstreamVersion": "1.92.0",
            "published": "2026-12-18T00:00:00Z",
            "files": {
                "linux/amd64": {
                    "name": name,
                    "size": len(archive),
                    "sha256": hashlib.sha256(archive).hexdigest(),
                }
            },
        }
    ).encode()
    bundle = SIGNING.pem("SIGNING PUBLIC KEY").encode()
    return {
        f"{BASE}/distsign.pub": bundle,
        f"{BASE}/distsign.pub.sig": ROOT.sign(bundle),
        f"{BASE}/{track}/manifest.json": manifest,
        f"{BASE}/{track}/manifest.json.sig": SIGNING.sign_file(manifest),
        f"{BASE}/{track}/{name}": archive,
    }


def test_a_signed_manifest_names_the_version(pinned) -> None:
    files = release()
    keys = install_trust.signing_keys(
        files[f"{BASE}/distsign.pub"], files[f"{BASE}/distsign.pub.sig"]
    )
    assert keys == [SIGNING.public]
    manifest = files[f"{BASE}/stable/manifest.json"]
    install_trust.check_signed(manifest, files[f"{BASE}/stable/manifest.json.sig"], keys, "it")
    parsed = install_trust.parse_manifest(manifest, "stable")
    assert parsed.version == VERSION
    assert parsed.files["linux/amd64"].name == f"rvs-net_{VERSION}_linux_amd64.tgz"


def test_signing_keys_need_a_pinned_root(pinned, monkeypatch) -> None:
    bundle = SIGNING.pem("SIGNING PUBLIC KEY").encode()
    for signature in (OTHER_ROOT.sign(bundle), b"short", ROOT.sign(bundle + b"\n")):
        with pytest.raises(CodeError) as caught:
            install_trust.signing_keys(bundle, signature)
        assert caught.value.code == "NetReleaseUnverified"
    # A root-signed bundle that is not a bundle of signing keys.
    bad = ROOT.pem("ROOT PUBLIC KEY").encode()
    with pytest.raises(CodeError, match="not valid"):
        install_trust.signing_keys(bad, ROOT.sign(bad))
    monkeypatch.setattr(
        install_trust,
        "RELEASE_ROOT_KEYS",
        OTHER_ROOT.pem("ROOT PUBLIC KEY") + ROOT.pem("ROOT PUBLIC KEY"),
    )
    assert install_trust.signing_keys(bundle, ROOT.sign(bundle)) == [SIGNING.public]


@pytest.mark.parametrize(
    "text",
    [
        "",
        "junk\n" + ROOT.pem("ROOT PUBLIC KEY"),
        ROOT.pem("ROOT PUBLIC KEY") + "junk",
        "-----BEGIN ROOT PUBLIC KEY-----\nAAAA\n-----END ROOT PUBLIC KEY-----\n",
        "-----BEGIN ROOT PUBLIC KEY-----\n!!!!\n-----END ROOT PUBLIC KEY-----\n",
    ],
)
def test_a_bad_key_bundle_is_refused(text: str) -> None:
    with pytest.raises(openpgp.VerificationError):
        install_trust.pem_keys(text, "ROOT PUBLIC KEY")


def test_a_manifest_signature_must_hold(pinned) -> None:
    manifest = release()[f"{BASE}/stable/manifest.json"]
    for signature in (OTHER_ROOT.sign_file(manifest), SIGNING.sign_file(manifest + b" "), b""):
        with pytest.raises(CodeError) as caught:
            install_trust.check_signed(manifest, signature, [SIGNING.public], "the manifest")
        assert caught.value.code == "NetReleaseUnverified"


def _manifest(**changes: Any) -> bytes:
    payload = json.loads(release()[f"{BASE}/stable/manifest.json"])
    payload.update(changes)
    return json.dumps(payload).encode()


@pytest.mark.parametrize(
    ("data", "reason"),
    [
        (b"{", "not JSON"),
        (b"[]", "not an object"),
        (_manifest(schema=2), "unknown schema"),
        (_manifest(track="unstable"), "not for the stable track"),
        (_manifest(version="0.2"), "invalid version"),
        (_manifest(version="../0.2.0"), "invalid version"),
        (_manifest(files={}), "lists no files"),
        (
            _manifest(files={"linux/amd64": {"name": "x.tgz", "size": 1, "sha256": "0" * 64}}),
            "invalid entry",
        ),
        (
            _manifest(
                files={
                    "linux/amd64": {
                        "name": f"rvs-net_{VERSION}_linux_amd64.tgz",
                        "size": True,
                        "sha256": "0" * 64,
                    }
                }
            ),
            "invalid entry",
        ),
        (
            _manifest(
                files={
                    "linux/amd64": {
                        "name": f"rvs-net_{VERSION}_linux_amd64.tgz",
                        "size": 1,
                        "sha256": "XY",
                    }
                }
            ),
            "invalid entry",
        ),
    ],
)
def test_an_invalid_manifest_is_refused(data: bytes, reason: str) -> None:
    with pytest.raises(CodeError, match=reason):
        install_trust.parse_manifest(data, "stable")


def test_an_archive_must_match_the_manifest_and_hold_only_known_files(tmp_path) -> None:
    good = tgz(ARCHIVE_FILES)
    expected = install_trust.ReleaseFile("a.tgz", len(good), hashlib.sha256(good).hexdigest())
    path = tmp_path / "a.tgz"
    path.write_bytes(good)
    install_trust.check_archive(path, expected)
    install_trust.extract_archive(path, tmp_path / "out", ["rvs-net", "systemd/rvs-netd.service"])
    assert (tmp_path / "out" / "systemd" / "rvs-netd.service").read_bytes() == ARCHIVE_FILES[
        "systemd/rvs-netd.service"
    ]

    path.write_bytes(good + b"x")
    with pytest.raises(CodeError, match="does not match the signed release manifest"):
        install_trust.check_archive(path, expected)

    link = tarfile.TarInfo("rvs-netd")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/shadow"
    cases = {
        "unexpected entry: evil": tgz({"evil": b"x"}),
        "unexpected entry: rvs-netd": tgz({"rvs-net": b"x"}, extra=[link]),
        "has no rvs-netd": tgz({"rvs-net": b"x"}),
        "cannot be read": b"not a tarball",
    }
    for reason, data in cases.items():
        path.write_bytes(data)
        with pytest.raises(CodeError, match=reason):
            install_trust.extract_archive(path, tmp_path / "bad", ["rvs-net", "rvs-netd"])
    directory = tarfile.TarInfo("systemd")
    directory.type = tarfile.DIRTYPE
    path.write_bytes(tgz({"rvs-net": b"x", "rvs-netd": b"y"}, extra=[directory]))
    install_trust.extract_archive(path, tmp_path / "dirs", ["rvs-net", "rvs-netd"])


# ── Detection ────────────────────────────────────────────────────────────────


def test_os_release_is_read_like_a_shell_would(tmp_path) -> None:
    first = tmp_path / "etc-os-release"
    fallback = tmp_path / "usr-os-release"
    fallback.write_text("ID=fallback\n", encoding="utf-8")
    first.write_text(
        '# comment\nNAME="Debian GNU/Linux"\nID=debian\nID_LIKE="ubuntu debian"\n'
        "PRETTY_NAME='Debian GNU/Linux 13 (trixie)'\nbroken line\nlower=no\nBAD=\"unclosed\n",
        encoding="utf-8",
    )
    fields = install_plan.read_os_release([tmp_path / "missing", first, fallback])
    assert fields == {
        "NAME": "Debian GNU/Linux",
        "ID": "debian",
        "ID_LIKE": "ubuntu debian",
        "PRETTY_NAME": "Debian GNU/Linux 13 (trixie)",
    }
    assert install_plan.read_os_release([tmp_path / "missing", fallback]) == {"ID": "fallback"}
    assert install_plan.read_os_release([tmp_path / "missing"]) == {}


def test_the_running_service_manager(tmp_path) -> None:
    assert install_plan.service_manager(tmp_path) is None
    (tmp_path / "run/openrc").mkdir(parents=True)
    (tmp_path / "run/openrc/softlevel").write_text("default", encoding="utf-8")
    assert install_plan.service_manager(tmp_path) == "openrc"
    (tmp_path / "run/systemd/system").mkdir(parents=True)
    assert install_plan.service_manager(tmp_path) == "systemd"


@pytest.mark.parametrize(
    ("release", "family"),
    [
        (DEBIAN, "apt"),
        ({"ID": "ubuntu", "ID_LIKE": "debian"}, "apt"),
        ({"ID": "raspbian", "ID_LIKE": "debian"}, "apt"),
        ({"ID": "linuxmint", "ID_LIKE": "ubuntu debian"}, "apt"),
        (FEDORA, "dnf"),
        ({"ID": "rocky", "ID_LIKE": "rhel centos fedora"}, "dnf"),
        ({"ID": "almalinux", "ID_LIKE": "rhel centos fedora"}, "dnf"),
        (OPENSUSE, "zypper"),
        ({"ID": "opensuse-tumbleweed", "ID_LIKE": "opensuse suse"}, "zypper"),
        ({"ID": "opensuse-slowroll"}, "zypper"),
        ({"ID": "sles", "ID_LIKE": "suse"}, "zypper"),
        (ALPINE, "apk"),
        (ARCH, "pacman"),
        ({"ID": "manjaro", "ID_LIKE": "arch"}, "pacman"),
        ({"ID": "endeavouros", "ID_LIKE": "arch"}, "pacman"),
        (GENTOO, None),
        ({}, None),
    ],
)
def test_the_distribution_family(release: dict[str, str], family: str | None) -> None:
    assert system(release).family == family


@pytest.mark.parametrize(
    ("machine", "arch"),
    [
        ("x86_64", "amd64"),
        ("AMD64", "amd64"),
        ("aarch64", "arm64"),
        ("armv7l", "arm"),
        ("armv6l", "arm"),
        ("riscv64", None),
        ("i686", None),
    ],
)
def test_the_architecture(machine: str, arch: str | None) -> None:
    assert system(machine=machine).arch == arch


def test_a_system_is_named_after_its_os_release() -> None:
    assert system().name == "Debian GNU/Linux 13 (trixie)"
    assert system({"NAME": "Foo"}).name == "Foo"
    assert system({"ID": "bar"}).name == "bar"
    assert system({}).name == "Linux"


def test_detection_reads_this_system(monkeypatch, tmp_path) -> None:
    import platform

    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(install_plan, "read_os_release", lambda: dict(ALPINE))
    monkeypatch.setattr(install_plan, "service_manager", lambda: "openrc")
    monkeypatch.setattr(
        install_plan,
        "system_program",
        lambda name: f"/sbin/{name}" if name in {"apk", "sudo"} else None,
    )
    monkeypatch.setattr(install_plan.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setenv("SUDO_USER", "ada")
    found = install_plan.detect_system()
    assert found == System(
        kernel="linux",
        machine="aarch64",
        os_release=ALPINE,
        service="openrc",
        root=True,
        tools=frozenset({"apk", "sudo"}),
        user="ada",
    )
    monkeypatch.setenv("SUDO_USER", "root")
    assert install_plan.detect_system().user is None
    monkeypatch.setattr(install_plan.os, "geteuid", lambda: 1000, raising=False)
    monkeypatch.setattr(install_plan.getpass, "getuser", lambda: "Not A User")
    assert install_plan.detect_system().user is None
    monkeypatch.setattr(install_plan.getpass, "getuser", lambda: (_ for _ in ()).throw(OSError()))
    assert install_plan.detect_system().user is None

    monkeypatch.setattr(platform, "system", lambda: "Darwin")
    monkeypatch.setattr(platform, "machine", lambda: "arm64")
    assert install_plan.detect_system() == System(kernel="darwin", machine="arm64")


def test_programs_are_found_in_system_directories_only(monkeypatch, tmp_path) -> None:
    program = tmp_path / "apt-get"
    program.write_text("#!/bin/sh\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(install_plan, "SYSTEM_DIRECTORIES", (str(tmp_path / "none"),))
    assert install_plan.system_program("apt-get") is None
    monkeypatch.setattr(install_plan, "SYSTEM_DIRECTORIES", (str(tmp_path),))
    assert install_plan.system_program("apt-get") == str(program)


# ── The method ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("sys", "method"),
    [
        (system(), "apt"),
        (system(FEDORA), "dnf"),
        (system(OPENSUSE), "zypper"),
        (system(ALPINE, service="openrc"), "apk"),
        (system(ARCH), "pacman"),
        (system(machine="armv7l"), "apt"),
    ],
)
def test_auto_picks_the_distributions_package_manager(sys: System, method: str) -> None:
    assert choose_method(sys, "auto") == MethodChoice(method)


def test_auto_falls_back_to_the_release_archive() -> None:
    assert choose_method(system(GENTOO), "auto") == MethodChoice(
        "archive",
        "Gentoo Linux has no Private Networks package repository, "
        "so rvs installs the release archive",
    )
    assert choose_method(system(FEDORA, tools=frozenset({"sudo"})), "auto") == MethodChoice(
        "archive", "dnf is not installed, so rvs installs the release archive instead"
    )
    assert choose_method(system(FEDORA, machine="armv7l"), "auto") == MethodChoice(
        "archive",
        "the dnf packages are not built for armv7l, so rvs installs the release archive instead",
    )


def test_an_explicit_method_must_work_here() -> None:
    assert choose_method(system(), "archive") == MethodChoice("archive")
    for method, reason in (("dnf", "dnf is not installed"), ("apk", "apk is not installed")):
        with pytest.raises(CodeError) as caught:
            choose_method(system(), method)
        assert caught.value.code == "NetInstallUnsupported"
        assert reason in caught.value.message
        assert caught.value.exit_code == 1


@pytest.mark.parametrize(
    ("kernel", "name"),
    [("windows", "Windows"), ("darwin", "macOS"), ("freebsd", "freebsd")],
)
def test_other_operating_systems_are_not_supported_yet(kernel: str, name: str) -> None:
    with pytest.raises(CodeError) as caught:
        choose_method(System(kernel=kernel, machine="x86_64"), "auto")
    assert caught.value.code == "NetInstallUnsupported"
    assert caught.value.message == (
        f"rvs net install installs the Private Networks client on Linux, not on {name}."
    )
    assert caught.value.hint == client_program.INSTALL_BY_HAND.get(kernel)


def test_an_unknown_architecture_is_not_supported() -> None:
    with pytest.raises(CodeError, match="no client for the riscv64 architecture"):
        choose_method(system(machine="riscv64"), "auto")


# ── Plans ────────────────────────────────────────────────────────────────────


def test_the_apt_plan_reads_as_the_steps_it_runs(unpinned) -> None:
    plan = plan_for(system())
    assert install_plan.plan_lines(plan) == [
        "Ravenstash Private Networks install",
        "  System:   Debian GNU/Linux 13 (trixie), amd64, systemd",
        "  Method:   apt, stable track",
        "  Packages: rvs-net",
        "",
        "rvs downloads and checks, without privileges:",
        f"  1. {KEYRING_URL}",
        "     must hold only the pinned OpenPGP key (none pinned yet)",
        "",
        "Then it runs, as root, through sudo:",
        "  1. sudo install -D -m 0644 <rvs-net-archive-keyring.gpg> "
        "/usr/share/keyrings/rvs-net-archive-keyring.gpg",
        "  2. Write /etc/apt/sources.list.d/rvs-net.list:",
        "       deb [signed-by=/usr/share/keyrings/rvs-net-archive-keyring.gpg] "
        f"{BASE}/apt stable main",
        "  3. sudo apt-get update",
        "  4. sudo apt-get install --yes rvs-net",
        "  5. sudo systemctl enable --now rvs-netd",
        "  6. sudo rvs-net set --operator=ada",
    ]
    assert plan.notes == ["Then join a private network: rvs net up"]


def test_a_plan_names_the_pinned_key(pinned) -> None:
    lines = install_plan.plan_lines(plan_for(system()))
    assert (
        "     must hold only the pinned OpenPGP key "
        + install_trust.format_fingerprint(TEST_KEY_FINGERPRINT)
        in lines
    )


def test_the_apt_plan_with_the_tray_as_root_on_the_unstable_track(unpinned) -> None:
    plan = plan_for(system(root=True, user="ada"), track="unstable", tray=True)
    lines = install_plan.plan_lines(plan)
    assert "Then it runs, as root:" in lines
    assert not any("sudo" in line for line in lines)
    assert steps(plan)[1:] == [
        "Write /etc/apt/sources.list.d/rvs-net.list:",
        "apt-get update",
        "apt-get install --yes rvs-net rvs-net-tray",
        "systemctl enable --now rvs-netd",
        "rvs-net set --operator=ada",
    ]
    assert plan.steps[1] == Write(
        "/etc/apt/sources.list.d/rvs-net.list",
        "deb [signed-by=/usr/share/keyrings/rvs-net-archive-keyring.gpg] "
        f"{BASE}/apt unstable main\n",
    )
    assert plan.notes == [
        "Start the tray from the application menu, or: systemctl --user enable --now rvs-net-tray",
        "Then join a private network: rvs net up",
    ]


def test_the_dnf_plan(unpinned) -> None:
    plan = plan_for(system(FEDORA), tray=True)
    assert [fetch.url for fetch in plan.fetches] == [RPM_KEY_URL]
    assert steps(plan) == [
        "install -D -m 0644 <rvs-net.asc> /etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net",
        "rpm --import /etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net",
        "Write /etc/yum.repos.d/rvs-net.repo:",
        "dnf install --assumeyes rvs-net rvs-net-tray",
        "systemctl enable --now rvs-netd",
        "rvs-net set --operator=ada",
    ]
    # The repository's key is the checked local copy: dnf never fetches a key itself.
    assert plan.steps[2] == Write(
        "/etc/yum.repos.d/rvs-net.repo",
        "[rvs-net]\nname=Ravenstash Private Networks\n"
        f"baseurl={BASE}/rpm/stable/$basearch\n"
        "enabled=1\ngpgcheck=1\nrepo_gpgcheck=1\n"
        "gpgkey=file:///etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net\n",
    )


def test_the_zypper_plan(unpinned) -> None:
    plan = plan_for(system(OPENSUSE), track="unstable")
    assert steps(plan) == [
        "install -D -m 0644 <rvs-net.asc> /etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net",
        "rpm --import /etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net",
        "Write /etc/zypp/repos.d/rvs-net.repo:",
        "zypper --non-interactive refresh rvs-net",
        "zypper --non-interactive install rvs-net",
        "systemctl enable --now rvs-netd",
        "rvs-net set --operator=ada",
    ]
    write = plan.steps[2]
    assert isinstance(write, Write)
    assert f"baseurl={BASE}/rpm/unstable/$basearch\n" in write.content
    assert "autorefresh=1\ntype=rpm-md\n" in write.content
    # No --gpg-auto-import-keys: zypper trusts only the key rpm imported.
    assert not any("auto-import" in line for line in steps(plan))


def test_the_apk_plan(unpinned) -> None:
    plan = plan_for(system(ALPINE, service="openrc", machine="aarch64"))
    assert [(fetch.url, fetch.check) for fetch in plan.fetches] == [
        (APK_KEY_URL, "its SHA-256 must be a pinned one")
    ]
    assert steps(plan) == [
        "install -D -m 0644 <rvs-net-1.rsa.pub> /etc/apk/keys/rvs-net-1.rsa.pub",
        "Add to /etc/apk/repositories (in place of an earlier Private Networks line):",
        "apk add --update-cache rvs-net",
        "rc-update add rvs-netd default",
        "rc-service rvs-netd start",
        "rvs-net set --operator=ada",
    ]
    assert plan.steps[1] == AddLine("/etc/apk/repositories", f"{BASE}/apk/stable", f"{BASE}/apk/")


def test_the_pacman_plan_before_and_after_the_manifest(unpinned) -> None:
    sys = system(ARCH, machine="aarch64")
    plan = plan_for(sys, tray=True)
    assert [fetch.url for fetch in plan.fetches] == [f"{BASE}/stable/manifest.json", RPM_KEY_URL]
    assert steps(plan) == [
        "pacman-key --add <rvs-net.asc>",
        "pacman-key --lsign-key FINGERPRINT",
        "pacman -U --noconfirm "
        f"{BASE}/arch/stable/rvs-net-VERSION-1-aarch64.pkg.tar.zst "
        f"{BASE}/arch/stable/rvs-net-tray-VERSION-1-aarch64.pkg.tar.zst",
        "systemctl enable --now rvs-netd",
        "rvs-net set --operator=ada",
    ]
    assert install_plan.plan_lines(plan)[-1] == (
        "VERSION is the latest release of the stable track, read from its signed manifest."
    )
    resolved = plan_for(sys, version=VERSION, fingerprints=[TEST_KEY_FINGERPRINT])
    assert steps(resolved)[1:3] == [
        f"pacman-key --lsign-key {TEST_KEY_FINGERPRINT}",
        f"pacman -U --noconfirm {BASE}/arch/stable/rvs-net-{VERSION}-1-aarch64.pkg.tar.zst",
    ]
    assert "  Version:  0.2.0" in install_plan.plan_lines(resolved)


def test_the_archive_plan_with_systemd(unpinned) -> None:
    plan = plan_for(system(GENTOO))
    assert plan.reason and "release archive" in plan.reason
    assert plan.service_files == "systemd"
    assert [fetch.url for fetch in plan.fetches] == [
        f"{BASE}/stable/manifest.json",
        f"{BASE}/stable/rvs-net_VERSION_linux_amd64.tgz",
    ]
    assert steps(plan) == [
        "install -D -m 0755 <archive/rvs-netd> /usr/sbin/rvs-netd",
        "install -D -m 0755 <archive/rvs-net> /usr/bin/rvs-net",
        "install -D -m 0644 <archive/systemd/rvs-netd.service> /etc/systemd/system/rvs-netd.service",
        "install -D -m 0644 <archive/systemd/rvs-net-wait-online.service> "
        "/etc/systemd/system/rvs-net-wait-online.service",
        "install -D -m 0644 <archive/systemd/rvs-net-online.target> "
        "/etc/systemd/system/rvs-net-online.target",
        "install -D -m 0644 <archive/systemd/rvs-netd.defaults> /etc/default/rvs-netd"
        "   (only if /etc/default/rvs-netd does not exist)",
        "systemctl daemon-reload",
        "systemctl enable --now rvs-netd",
        "rvs-net set --operator=ada",
    ]
    assert (
        "  Note:     Gentoo Linux has no Private Networks package repository, "
        "so rvs installs the release archive." in install_plan.plan_lines(plan)
    )


def test_the_archive_plan_with_openrc_and_without_a_service_manager(unpinned) -> None:
    plan = plan_for(system(GENTOO, service="openrc", machine="armv7l"))
    assert plan.service_files == "openrc"
    assert plan.fetches[1].url == f"{BASE}/stable/rvs-net_VERSION_linux_arm.tgz"
    assert steps(plan)[2:] == [
        "install -D -m 0755 <archive/openrc/rvs-netd> /etc/init.d/rvs-netd",
        "install -D -m 0644 <archive/openrc/rvs-netd.confd> /etc/conf.d/rvs-netd"
        "   (only if /etc/conf.d/rvs-netd does not exist)",
        "rc-update add rvs-netd default",
        "rc-service rvs-netd start",
        "rvs-net set --operator=ada",
    ]
    # An Alpine container: OpenRC's files, nothing started.
    container = plan_for(system(ALPINE, service=None), method="archive")
    assert container.service_files == "openrc"
    assert not any(step.startswith("rc-") for step in steps(container))
    assert container.notes[0].startswith("No running systemd or OpenRC was found")
    assert "sudo rvs-netd --state=/var/lib/rvs-net/rvs-netd.state" in container.notes[0]
    plain = plan_for(system(GENTOO, service=None))
    assert plain.service_files == "systemd"
    assert "systemctl daemon-reload" not in steps(plain)
    assert install_plan.plan_lines(plain)[1].endswith("no service manager running")


def test_a_tray_without_a_running_daemon_or_user_is_a_next_step(unpinned) -> None:
    plan = plan_for(system(service=None), tray=True)
    assert plan.notes[1] == (
        "Let a user other than root manage Private Networks: sudo rvs-net set --operator=USER"
    )
    plan = plan_for(system(root=True, user=None), tray=True)
    assert not any("operator" in step for step in steps(plan))
    assert plan.notes[0] == (
        "Let a user other than root manage Private Networks: rvs-net set --operator=USER"
    )


@pytest.mark.parametrize(
    ("sys", "what"), [(system(ALPINE), "Alpine"), (system(GENTOO), "release archive")]
)
def test_the_tray_needs_a_tray_package(unpinned, sys: System, what: str) -> None:
    with pytest.raises(CodeError) as caught:
        plan_for(sys, tray=True)
    assert caught.value.code == "NetInstallUnsupported"
    assert what in caught.value.message


def test_the_plan_as_json(unpinned) -> None:
    plan = plan_for(system(ALPINE, service="openrc"))
    data = install_plan.plan_json(plan, install_trust.missing(plan.trust))
    assert data["system"] == {
        "name": "Alpine Linux v3.23",
        "id": "alpine",
        "arch": "amd64",
        "service": "openrc",
        "root": False,
    }
    assert data["method"] == "apk"
    assert data["packages"] == ["rvs-net"]
    assert data["downloads"] == [{"url": APK_KEY_URL, "check": "its SHA-256 must be a pinned one"}]
    assert data["steps"][0] == {
        "run": [
            "sudo",
            "install",
            "-D",
            "-m",
            "0644",
            "<rvs-net-1.rsa.pub>",
            "/etc/apk/keys/rvs-net-1.rsa.pub",
        ]
    }
    assert data["steps"][1] == {
        "add_line": "/etc/apk/repositories",
        "line": f"{BASE}/apk/stable",
        "replaces": f"{BASE}/apk/",
    }
    assert data["missing_keys"] == ["Alpine key for the Private Networks APK repository"]
    archive = install_plan.plan_json(plan_for(system(GENTOO)))
    assert {
        "run": [
            "sudo",
            "install",
            "-D",
            "-m",
            "0644",
            "<archive/systemd/rvs-netd.defaults>",
            "/etc/default/rvs-netd",
        ],
        "unless_exists": "/etc/default/rvs-netd",
    } in archive["steps"]
    write = install_plan.plan_json(plan_for(system()))["steps"][1]
    assert write["write"] == "/etc/apt/sources.list.d/rvs-net.list"


def test_commands_are_quoted_for_a_shell() -> None:
    assert install_plan.command_text(("echo", "a b", Staged("k.gpg"))) == "echo 'a b' <k.gpg>"


# ── An installed client ──────────────────────────────────────────────────────


def queries(monkeypatch, answers: dict[str, tuple[int, str]]) -> list[list[str]]:
    """Answer read-only package queries by their package name; record them."""
    asked: list[list[str]] = []

    def query(argv):
        asked.append(list(argv))
        return answers.get(argv[-1], (1, ""))

    monkeypatch.setattr(install_plan, "_query", query)
    return asked


@pytest.mark.parametrize(
    ("sys", "answers", "found"),
    [
        (
            system(),
            {"rvs-net": (0, "ii  0.2.0-1\n"), "rvs-net-tray": (1, "")},
            install_plan.Installed("apt", "0.2.0-1", False),
        ),
        (system(), {"rvs-net": (0, "rc  0.2.0-1\n")}, None),
        (
            system(FEDORA),
            {"rvs-net": (0, "0.2.0-1"), "rvs-net-tray": (0, "0.2.0-1")},
            install_plan.Installed("dnf", "0.2.0-1", True),
        ),
        (
            system(OPENSUSE),
            {"rvs-net": (0, "0.2.0-1")},
            install_plan.Installed("zypper", "0.2.0-1", False),
        ),
        (
            system(ALPINE),
            {"rvs-net": (0, "rvs-net\n")},
            install_plan.Installed("apk", None, False),
        ),
        (
            system(ARCH),
            {"rvs-net": (0, "rvs-net 0.2.0-1\n")},
            install_plan.Installed("pacman", "0.2.0-1", False),
        ),
        (system(GENTOO), {"rvs-net": (0, "")}, None),
    ],
)
def test_an_installed_package_is_found(monkeypatch, tmp_path, sys, answers, found) -> None:
    monkeypatch.setattr(install_plan, "DAEMON_PATHS", (str(tmp_path / "rvs-netd"),))
    queries(monkeypatch, answers)
    assert install_plan.installed(sys) == found


def test_an_archive_install_counts_once_all_it_needs_is_there(monkeypatch, tmp_path) -> None:
    daemon, client, unit = (tmp_path / name for name in ("rvs-netd", "rvs-net", "unit"))
    monkeypatch.setattr(install_plan, "DAEMON_PATHS", (str(daemon),))
    monkeypatch.setattr(install_plan, "SYSTEM_DIRECTORIES", (str(tmp_path),))
    monkeypatch.setattr(install_plan, "SERVICE_PATHS", {"systemd": (str(unit),)})
    queries(monkeypatch, {})
    whole = install_plan.Installed("archive", None, False)

    # An install that stopped after any of its files starts over.
    assert install_plan.installed(system()) is None
    daemon.write_text("", encoding="utf-8")
    assert install_plan.installed(system()) is None
    client.write_text("", encoding="utf-8")
    client.chmod(0o755)
    assert install_plan.installed(system()) is None
    assert install_plan.installed(system(service=None)) == whole
    unit.write_text("", encoding="utf-8")
    assert install_plan.installed(system()) == whole


RUNS = {
    "is-enabled rvs-netd": (0, "enabled\n"),
    "is-active rvs-netd": (0, "active\n"),
    "show default": (0, "             rvs-netd | default\n                 sshd | default\n"),
    "rvs-netd status": (0, " * status: started\n"),
}
START = "systemctl enable --now rvs-netd"
OPERATOR = "rvs-net set --operator=ada"
UNLESS = "   (only if no operator is set)"


@pytest.mark.parametrize(
    ("sys", "answers", "wanted"),
    [
        pytest.param(
            system(), {**RUNS, "debug prefs": (0, '{"OperatorUser": "bob"}')}, [], id="ok"
        ),
        pytest.param(system(), {**RUNS, "debug prefs": (0, "{}")}, [OPERATOR], id="no-operator"),
        pytest.param(system(), {**RUNS, "debug prefs": (0, "?")}, [], id="unreadable"),
        pytest.param(system(), {**RUNS, "debug prefs": (1, "")}, [], id="no-answer"),
        pytest.param(system(user=None), {**RUNS, "debug prefs": (0, "{}")}, [], id="no-user"),
        pytest.param(system(), {}, [START, OPERATOR + UNLESS], id="stopped"),
        pytest.param(
            system(),
            {**RUNS, "is-enabled rvs-netd": (1, "disabled\n")},
            [START, OPERATOR + UNLESS],
            id="not-at-boot",
        ),
        pytest.param(system(service=None), {}, [], id="container"),
        pytest.param(
            system(ALPINE, service="openrc"),
            {**RUNS, "debug prefs": (0, '{"OperatorUser": "bob"}')},
            [],
            id="openrc",
        ),
        pytest.param(
            system(ALPINE, service="openrc", user=None),
            {**RUNS, "show default": (0, "                 sshd | default\n")},
            ["rc-update add rvs-netd default", "rc-service rvs-netd start"],
            id="openrc-not-at-boot",
        ),
    ],
)
def test_the_steps_an_installed_client_still_needs(monkeypatch, sys, answers, wanted) -> None:
    monkeypatch.setattr(
        install_plan, "_query", lambda argv: answers.get(" ".join(argv[1:]), (1, ""))
    )
    found = install_plan.missing_steps(sys)
    assert [install_plan.step_lines(step, sudo=False)[0] for step in found] == wanted


@pytest.mark.skipif(sys.platform == "win32", reason="runs a shell script as the package tool")
def test_package_queries_run_read_only_tools(monkeypatch, tmp_path) -> None:
    tool = tmp_path / "dpkg-query"
    tool.write_text('#!/bin/sh\necho "ii  0.2.0-1"\n', encoding="utf-8")
    tool.chmod(0o755)
    monkeypatch.setattr(install_plan, "SYSTEM_DIRECTORIES", (str(tmp_path),))
    assert install_plan._query(["dpkg-query", "--show", "rvs-net"]) == (0, "ii  0.2.0-1\n")
    assert install_plan._query(["missing-tool"]) == (127, "")
    tool.write_bytes(b"\x7fELF not really")
    assert install_plan._query(["dpkg-query"])[0] != 0


@pytest.mark.parametrize(
    ("found", "line"),
    [
        (
            "apt",
            "Upgrade it with: sudo apt-get update && sudo apt-get install --only-upgrade rvs-net",
        ),
        ("dnf", "Upgrade it with: sudo dnf upgrade --refresh rvs-net"),
        ("zypper", "Upgrade it with: sudo zypper refresh && sudo zypper update rvs-net"),
        ("apk", "Upgrade it with: sudo apk upgrade --update-cache rvs-net"),
        (
            "pacman",
            f"Upgrade it with: sudo pacman -U {BASE}/arch/stable/rvs-net-VERSION-1-x86_64.pkg.tar.zst",
        ),
        ("archive", "Upgrade it with: sudo rvs-net update"),
    ],
)
def test_the_upgrade_path_goes_through_the_package_manager(found: str, line: str) -> None:
    lines = install_plan.upgrade_lines(
        system(), install_plan.Installed(found, None, False), base=BASE, track="stable", tray=False
    )
    assert lines[0] == line


def test_the_upgrade_path_adds_the_tray_when_asked(monkeypatch) -> None:
    def lines(method: str, tray: bool) -> list[str]:
        return install_plan.upgrade_lines(
            system(root=True),
            install_plan.Installed(method, None, tray),
            base=BASE,
            track="unstable",
            tray=True,
        )

    assert lines("apt", False) == [
        "Upgrade it with: apt-get update && apt-get install --only-upgrade rvs-net",
        "Add the tray with: apt-get install rvs-net-tray",
    ]
    assert lines("dnf", True) == ["Upgrade it with: dnf upgrade --refresh rvs-net rvs-net-tray"]
    assert lines("zypper", False)[1] == "Add the tray with: zypper install rvs-net-tray"
    assert lines("pacman", False)[1:] == [
        f"VERSION is the latest release in {BASE}/unstable/manifest.json (Arch packages come without a repository database).",
        f"Add the tray with: pacman -U {BASE}/arch/unstable/rvs-net-tray-VERSION-1-x86_64.pkg.tar.zst",
    ]
    assert lines("dnf", False)[1] == "Add the tray with: dnf install rvs-net-tray"
    assert len(lines("apk", False)) == 1


# ── The command ──────────────────────────────────────────────────────────────


class Host:
    """The command's view of a host: a fixed system, package queries, and a step recorder."""

    def __init__(self, monkeypatch, tmp_path: Path, sys: System) -> None:
        self.runs: list[list[str]] = []
        self.stdout: set[int | None] = set()
        self.staged: dict[str, bytes] = {}
        self.exit_codes: dict[int, ChildStatus] = {}
        self.existing: set[str] = set()
        self.files: dict[str, str] = {}
        monkeypatch.setattr(install_plan, "detect_system", lambda: sys)
        monkeypatch.setattr(install_plan, "DAEMON_PATHS", (str(tmp_path / "no-daemon"),))
        monkeypatch.setattr(install_plan, "_query", lambda argv: (1, ""))
        monkeypatch.setattr(install_plan, "missing_steps", lambda _system: [])
        monkeypatch.setattr(
            install_plan,
            "system_program",
            lambda name: (
                None
                if name in {"missing"} or (name == "sudo" and "sudo" not in sys.tools)
                else f"/usr/bin/{name}"
            ),
        )
        monkeypatch.setattr(installer, "spawn_and_wait", self.spawn)
        monkeypatch.setattr(installer, "_exists", lambda path: path in self.existing)
        monkeypatch.setattr(installer, "_read", lambda path: self.files.get(path, ""))

    def spawn(self, argv, env, *, stdout=None) -> ChildStatus:
        assert env["PATH"] == ":".join(install_plan.SYSTEM_DIRECTORIES)
        self.runs.append(list(argv))
        self.stdout.add(stdout)
        # Read what a step installs while it is still staged.
        for argument in argv:
            if "rvs-net-install-" in argument and Path(argument).is_file():
                self.staged[argv[-1]] = Path(argument).read_bytes()
        return self.exit_codes.get(len(self.runs), ChildStatus(exit_code=0))


@pytest.fixture
def host(monkeypatch, tmp_path):
    def make(sys: System | None = None) -> Host:
        return Host(monkeypatch, tmp_path, sys or system())

    return make


def serve(net_env, files: dict[str, bytes]) -> None:
    for url, content in files.items():
        net_env.code.mock.add_response(method="GET", url=url, content=content)


def test_install_with_apt_checks_the_key_then_runs_each_step(net_env, host, pinned) -> None:
    machine = host()
    serve(net_env, {KEYRING_URL: KEYRING})

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 0, result.output
    assert machine.runs == [
        [
            "/usr/bin/sudo",
            "/usr/bin/install",
            "-D",
            "-m",
            "0644",
            machine.runs[0][5],
            "/usr/share/keyrings/rvs-net-archive-keyring.gpg",
        ],
        [
            "/usr/bin/sudo",
            "/usr/bin/install",
            "-D",
            "-m",
            "0644",
            machine.runs[1][5],
            "/etc/apt/sources.list.d/rvs-net.list",
        ],
        ["/usr/bin/sudo", "/usr/bin/apt-get", "update"],
        ["/usr/bin/sudo", "/usr/bin/apt-get", "install", "--yes", "rvs-net"],
        ["/usr/bin/sudo", "/usr/bin/systemctl", "enable", "--now", "rvs-netd"],
        ["/usr/bin/sudo", "/usr/bin/rvs-net", "set", "--operator=ada"],
    ]
    assert machine.staged["/usr/share/keyrings/rvs-net-archive-keyring.gpg"] == KEYRING
    assert (
        machine.staged["/etc/apt/sources.list.d/rvs-net.list"]
        == (
            f"deb [signed-by=/usr/share/keyrings/rvs-net-archive-keyring.gpg] {BASE}/apt stable main\n"
        ).encode()
    )
    # The staging directory is gone afterwards.
    assert not Path(machine.runs[0][5]).exists()
    assert machine.stdout == {None}
    assert "Installed the Private Networks client." in result.stdout
    assert "Then join a private network: rvs net up" in result.stdout
    assert "Step 3: sudo apt-get update" in result.stderr


def test_install_refuses_a_key_that_is_not_pinned_before_any_step(net_env, host, pinned) -> None:
    machine = host()
    serve(net_env, {KEYRING_URL: key_packets(OTHER_KEY_BODY)})

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert machine.runs == []
    assert "is not the pinned Private Networks key" in result.stderr
    assert "Nothing was installed." in result.stderr


def test_install_without_pinned_keys_fails_closed_before_downloading(
    net_env, host, unpinned
) -> None:
    machine = host()

    result = net_env.invoke("install", "--yes", root_json=True)

    assert result.exit_code == 1
    error = json.loads(result.stderr.strip().splitlines()[-1])
    assert error["code"] == "NetKeyNotPinned"
    assert machine.runs == []
    assert net_env.code.mock.get_requests() == []


def test_a_dry_run_downloads_and_changes_nothing(net_env, host, monkeypatch, unpinned) -> None:
    machine = host()
    monkeypatch.setattr(installer.tempfile, "mkdtemp", lambda **_: pytest.fail("staged files"))

    result = net_env.invoke("install", "--dry-run", "--tray")

    assert result.exit_code == 0, result.output
    assert machine.runs == []
    assert net_env.code.mock.get_requests() == []
    assert "Then it runs, as root, through sudo:" in result.stdout
    assert "sudo apt-get install --yes rvs-net rvs-net-tray" in result.stdout
    assert result.stdout.endswith(
        "Afterwards:\n"
        "  Start the tray from the application menu, or: "
        "systemctl --user enable --now rvs-net-tray\n"
        "  Then join a private network: rvs net up\n"
    )
    assert "the install would stop before it downloads anything" in " ".join(result.stderr.split())


def test_a_dry_run_with_pinned_keys_as_json(net_env, host, pinned) -> None:
    host(system(FEDORA, tools=frozenset({"dnf", "rpm"})))

    result = net_env.invoke("install", "--dry-run", root_json=True)

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["method"] == "dnf"
    assert data["missing_keys"] == []
    assert "sudo is not installed" in result.stderr


@pytest.mark.parametrize(("kernel", "name"), [("windows", "Windows"), ("darwin", "macOS")])
def test_windows_and_macos_point_to_their_installers(net_env, host, kernel: str, name: str) -> None:
    machine = host(System(kernel=kernel, machine="x86_64"))

    result = net_env.invoke("install", "--dry-run")

    assert result.exit_code == 1
    stderr = " ".join(result.stderr.split())
    assert f"installs the Private Networks client on Linux, not on {name}." in stderr
    assert "Ravenstash support gives you the client" in stderr
    assert "run this command again" not in stderr
    assert machine.runs == []


def test_an_installed_client_is_reported_with_its_upgrade_path(net_env, host, monkeypatch) -> None:
    machine = host()
    queries(monkeypatch, {"rvs-net": (0, "ii  0.2.0-1"), "rvs-net-tray": (1, "")})

    result = net_env.invoke("install", "--tray")

    assert result.exit_code == 0, result.output
    assert "The Private Networks client 0.2.0-1 is already installed, with apt." in result.stdout
    assert "sudo apt-get install --only-upgrade rvs-net" in result.stdout
    assert "Add the tray with: sudo apt-get install rvs-net-tray" in result.stdout
    assert machine.runs == []
    assert net_env.code.mock.get_requests() == []


def test_an_installed_client_as_json(net_env, host, monkeypatch) -> None:
    host()
    queries(monkeypatch, {"rvs-net": (0, "ii  0.2.0-1"), "rvs-net-tray": (0, "ii  0.2.0-1")})

    result = net_env.invoke("install", root_json=True)

    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["installed"] == {"method": "apt", "version": "0.2.0-1", "tray": True}
    assert any("--only-upgrade" in line for line in data["upgrade"])
    assert data["steps"] == []


def test_installing_again_finishes_what_a_failed_step_left_undone(
    net_env, host, pinned, monkeypatch
) -> None:
    machine = host()
    serve(net_env, {KEYRING_URL: KEYRING})
    # The package is installed, then its service does not start.
    machine.exit_codes[5] = ChildStatus(exit_code=1)
    failed = net_env.invoke("install", "--yes")
    assert failed.exit_code == 1
    assert "Step 5 failed: sudo systemctl enable --now rvs-netd" in failed.stderr
    assert "then run rvs net install again" in failed.stderr

    machine.runs.clear()
    machine.exit_codes.clear()
    queries(monkeypatch, {"rvs-net": (0, "ii  0.2.0-1")})
    steps = [Run(("systemctl", "enable", "--now", "rvs-netd")), Run(("rvs-net", "set"), None, True)]
    monkeypatch.setattr(install_plan, "missing_steps", lambda _system: steps)

    shown = net_env.invoke("install", "--dry-run", root_json=True)
    assert shown.exit_code == 0, shown.output
    assert json.loads(shown.stdout)["steps"] == [
        {"run": ["sudo", "systemctl", "enable", "--now", "rvs-netd"]},
        {"run": ["sudo", "rvs-net", "set"], "unless_operator": True},
    ]
    refused = net_env.invoke("install")
    assert refused.exit_code == 1
    assert "pass --yes" in refused.stderr
    net_env.interactive()
    declined = net_env.invoke("install", input="n\n")
    assert declined.exit_code == 1
    assert "Nothing was changed." in declined.stderr
    assert machine.runs == []

    finished = net_env.invoke("install", input="y\n")

    assert finished.exit_code == 0, finished.output
    assert "Its installation is not finished." in finished.stdout
    assert "Run these steps?" in finished.stderr
    assert machine.runs == [
        ["/usr/bin/sudo", "/usr/bin/systemctl", "enable", "--now", "rvs-netd"],
        ["/usr/bin/sudo", "/usr/bin/rvs-net", "set"],
    ]

    # An operator that the client had before its service stopped stays.
    machine.runs.clear()
    monkeypatch.setattr(install_plan, "operator", lambda: "bob")
    kept = net_env.invoke("install", "--yes")
    assert kept.exit_code == 0, kept.output
    assert "bob is the operator already" in kept.stderr
    assert len(machine.runs) == 1


def test_install_needs_a_confirmation(net_env, host, pinned) -> None:
    machine = host()

    result = net_env.invoke("install")

    assert result.exit_code == 1
    assert "pass --yes" in result.stderr
    # Refused before any download.
    assert net_env.code.mock.get_requests() == []

    serve(net_env, {KEYRING_URL: KEYRING})
    net_env.interactive()
    declined = net_env.invoke("install", input="n\n")
    assert declined.exit_code == 1
    assert "Nothing was installed." in declined.stderr
    assert machine.runs == []


def test_an_interactive_install_asks_after_showing_the_plan(net_env, host, pinned) -> None:
    machine = host(system(ALPINE, service="openrc"))
    machine.files["/etc/apk/repositories"] = (
        f"https://dl-cdn.alpinelinux.org/alpine/v3.23/main\n{BASE}/apk/unstable\n"
    )
    serve(net_env, {APK_KEY_URL: APK_KEY})
    net_env.interactive()

    result = net_env.invoke("install", input="y\n")

    assert result.exit_code == 0, result.output
    assert "Run these steps?" in result.stderr
    assert machine.staged["/etc/apk/keys/rvs-net-1.rsa.pub"] == APK_KEY
    # The earlier Private Networks line gives way to the new track's.
    assert (
        machine.staged["/etc/apk/repositories"]
        == (f"https://dl-cdn.alpinelinux.org/alpine/v3.23/main\n{BASE}/apk/stable\n").encode()
    )
    assert [run[1:] for run in machine.runs[2:]] == [
        ["/usr/bin/apk", "add", "--update-cache", "rvs-net"],
        ["/usr/bin/rc-update", "add", "rvs-netd", "default"],
        ["/usr/bin/rc-service", "rvs-netd", "start"],
        ["/usr/bin/rvs-net", "set", "--operator=ada"],
    ]


def test_install_with_pacman_reads_the_version_from_the_signed_manifest(
    net_env, host, pinned
) -> None:
    machine = host(system(ARCH, root=True, user=None))
    files = release()
    del files[f"{BASE}/stable/rvs-net_{VERSION}_linux_amd64.tgz"]
    serve(net_env, {**files, RPM_KEY_URL: ARMORED_KEY})

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 0, result.output
    assert machine.runs[0][:2] == ["/usr/bin/pacman-key", "--add"]
    assert machine.staged[machine.runs[0][2]] == ARMORED_KEY
    assert machine.runs[1:] == [
        ["/usr/bin/pacman-key", "--lsign-key", TEST_KEY_FINGERPRINT],
        [
            "/usr/bin/pacman",
            "-U",
            "--noconfirm",
            f"{BASE}/arch/stable/rvs-net-{VERSION}-1-x86_64.pkg.tar.zst",
        ],
        ["/usr/bin/systemctl", "enable", "--now", "rvs-netd"],
    ]
    assert f"  Version:  {VERSION}" in result.stdout


def test_install_from_the_archive_checks_it_against_the_manifest(net_env, host, pinned) -> None:
    machine = host(system(GENTOO))
    machine.existing.add("/etc/default/rvs-netd")
    serve(net_env, release())

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 0, result.output
    installed = {
        run[-1]: machine.staged.get(run[-1]) for run in machine.runs if run[1].endswith("/install")
    }
    assert installed["/usr/sbin/rvs-netd"] == ARCHIVE_FILES["rvs-netd"]
    assert installed["/usr/bin/rvs-net"] == ARCHIVE_FILES["rvs-net"]
    assert (
        installed["/etc/systemd/system/rvs-netd.service"]
        == ARCHIVE_FILES["systemd/rvs-netd.service"]
    )
    # An existing settings file is kept.
    assert "/etc/default/rvs-netd" not in installed
    assert "/etc/default/rvs-netd exists; keeping it." in result.stderr
    assert machine.runs[-3:] == [
        ["/usr/bin/sudo", "/usr/bin/systemctl", "daemon-reload"],
        ["/usr/bin/sudo", "/usr/bin/systemctl", "enable", "--now", "rvs-netd"],
        ["/usr/bin/sudo", "/usr/bin/rvs-net", "set", "--operator=ada"],
    ]


def test_an_archive_that_is_not_the_signed_one_is_refused(net_env, host, pinned) -> None:
    machine = host(system(GENTOO))
    files = release()
    files[f"{BASE}/stable/rvs-net_{VERSION}_linux_amd64.tgz"] = tgz({"rvs-net": b"evil"})
    serve(net_env, files)

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert "larger than expected" in result.stderr or "does not match" in result.stderr
    assert machine.runs == []


def test_a_release_without_this_platform_is_refused(net_env, host, pinned) -> None:
    machine = host(system(GENTOO, machine="aarch64"))
    files = release()
    del files[f"{BASE}/stable/rvs-net_{VERSION}_linux_amd64.tgz"]
    serve(net_env, files)

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert "has no archive for linux/arm64" in result.stderr
    assert machine.runs == []


def test_json_output_is_not_mixed_with_the_output_of_the_steps(net_env, host, pinned) -> None:
    machine = host()
    serve(net_env, {KEYRING_URL: KEYRING})

    result = net_env.invoke("install", "--yes", root_json=True)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["method"] == "apt"
    # apt-get and the others write to standard error.
    assert machine.stdout == {2}


def test_a_failed_step_stops_the_install(net_env, host, pinned) -> None:
    machine = host()
    machine.exit_codes[3] = ChildStatus(exit_code=100)
    serve(net_env, {KEYRING_URL: KEYRING})

    result = net_env.invoke("install", "--yes", root_json=True)

    assert result.exit_code == 1
    error = json.loads(result.stderr.strip().splitlines()[-1])
    assert error["code"] == "NetInstallFailed"
    assert error["message"] == "Step 3 failed: sudo apt-get update (exit status 100)."
    assert len(machine.runs) == 3


def test_a_step_stopped_by_a_signal_ends_rvs_the_same_way(
    net_env, host, pinned, monkeypatch
) -> None:
    machine = host()
    machine.exit_codes[4] = ChildStatus(signal=2)
    ended: list[ChildStatus] = []
    monkeypatch.setattr(
        installer,
        "exit_like",
        lambda status: ended.append(status) or (_ for _ in ()).throw(SystemExit(130)),
    )
    serve(net_env, {KEYRING_URL: KEYRING})

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 130
    assert ended == [ChildStatus(signal=2)]
    assert "Step 4 failed" in result.stderr


def test_a_missing_program_stops_the_install(net_env, host, pinned, monkeypatch) -> None:
    machine = host()
    serve(net_env, {KEYRING_URL: KEYRING})
    original = install_plan.build_plan

    def with_a_missing_program(*args, **kwargs):
        plan = original(*args, **kwargs)
        plan.steps = [Run(("missing", "x"))]
        return plan

    monkeypatch.setattr(install_plan, "build_plan", with_a_missing_program)

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert "Step 1 needs missing, which is not installed." in result.stderr
    assert machine.runs == []


def test_without_root_or_sudo_the_install_stops(net_env, host, pinned) -> None:
    machine = host(system(tools=frozenset({"apt-get", "dpkg-query"})))

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert "needs root, and sudo is not installed" in result.stderr
    assert machine.runs == []


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ({"status_code": 404}, "HTTP 404"),
        ({"content": b"x" * (1024 * 1024 + 1)}, "larger than expected"),
    ],
)
def test_a_failed_download_installs_nothing(net_env, host, pinned, answer, message) -> None:
    machine = host()
    net_env.code.mock.add_response(method="GET", url=KEYRING_URL, **answer)

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 1
    assert message in result.stderr
    assert machine.runs == []


def test_an_unreachable_server_installs_nothing(net_env, host, pinned) -> None:
    import httpx2

    machine = host()
    net_env.code.mock.add_exception(httpx2.ConnectError("no route"), url=KEYRING_URL)

    result = net_env.invoke("install", "--yes", root_json=True)

    assert result.exit_code == 1
    error = json.loads(result.stderr.strip().splitlines()[-1])
    assert error["code"] == "NetDownloadFailed"
    assert error["message"] == f"Could not download {KEYRING_URL}: no route. Nothing was installed."
    assert machine.runs == []


def test_system_files_are_read_as_text(tmp_path) -> None:
    path = tmp_path / "repositories"
    assert installer._read(str(path)) == ""
    assert not installer._exists(str(path))
    path.write_text("x\n", encoding="utf-8")
    assert installer._read(str(path)) == "x\n"
    assert installer._exists(str(path))


def test_the_packages_url_can_be_overridden(net_env, host, pinned, monkeypatch) -> None:
    machine = host()
    monkeypatch.setenv("RVS_NET_PACKAGES_URL", "https://mirror.example.test/net/")
    net_env.code.mock.add_response(
        method="GET",
        url="https://mirror.example.test/net/apt/rvs-net-archive-keyring.gpg",
        content=KEYRING,
    )

    result = net_env.invoke("install", "--yes")

    assert result.exit_code == 0, result.output
    assert machine.staged["/etc/apt/sources.list.d/rvs-net.list"].endswith(
        b"https://mirror.example.test/net/apt stable main\n"
    )


@pytest.mark.parametrize(
    "value", ["http://mirror.example.test/net", "https://x/net?a=b", "file:///tmp"]
)
def test_the_packages_url_must_be_https(net_env, host, monkeypatch, value: str) -> None:
    host()
    monkeypatch.setenv("RVS_NET_PACKAGES_URL", value)

    result = net_env.invoke("install", "--dry-run")

    assert result.exit_code == 2
    assert "RVS_NET_PACKAGES_URL must be an https:// URL" in result.stderr


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--track", "beta"], 'Invalid value "beta" for --track: use stable or unstable.'),
        (["--method", "yum"], 'Invalid value "yum" for --method'),
    ],
)
def test_options_are_checked(net_env, host, arguments: list[str], message: str) -> None:
    host()

    result = net_env.invoke("install", *arguments)

    assert result.exit_code == 2
    assert message in result.stderr


def test_the_group_help_lists_install(net_env) -> None:
    result = net_env.invoke("--help")

    assert result.exit_code == 0
    assert " install " in result.stdout
    assert "Install the Private Networks client on this Linux device" in result.stdout

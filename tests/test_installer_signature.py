"""The shell installer's OpenSSL check of release signatures, used on macOS.

macOS ships no GnuPG, so the installer verifies the signed checksum inventory
with the system OpenSSL (LibreSSL) instead. These tests run that shell function
against the synthetic release key with the platform's own OpenSSL: LibreSSL in
``/usr/bin/openssl`` on macOS, OpenSSL elsewhere.
"""

import platform
import re
import shutil
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from release_signing import (
    DIGESTS,
    OTHER_P,
    OTHER_Q,
    SHA256,
    SHA512,
    SIGNATURE_TAG,
    TOY_EXPONENT,
    TOY_P,
    TOY_Q,
    armor,
    fingerprint,
    inventory,
    mpi,
    old_format_packet,
    public_key_body,
    rsa_sign,
    signature_header,
    signed_message,
)
from rvs import update_trust


if TYPE_CHECKING:
    from collections.abc import Callable


INSTALLER = Path(__file__).parents[1] / "packaging" / "install.sh"
TOY_MODULUS = TOY_P * TOY_Q
TOY_KEY_BYTES = (TOY_MODULUS.bit_length() + 7) // 8
OPENSSL = "/usr/bin/openssl" if platform.system() == "Darwin" else shutil.which("openssl")

pytestmark = pytest.mark.skipif(
    platform.system() == "Windows" or shutil.which("bash") is None or OPENSSL is None,
    reason="the shell installer's OpenSSL check needs bash and openssl",
)


def _installer_function(name: str) -> str:
    source = INSTALLER.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n", source, re.MULTILINE | re.DOTALL)
    assert match is not None
    return match.group(0)


def _pem(modulus: int, exponent: int = TOY_EXPONENT) -> bytes:
    # cryptography is not installed on Windows, where these tests are skipped.
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    return (
        rsa.RSAPublicNumbers(exponent, modulus)
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    )


def _signature_body(
    subject: bytes,
    *,
    signature_type: int = 0x00,
    hash_algorithm: int = SHA512,
    p: int = TOY_P,
    q: int = TOY_Q,
) -> bytes:
    """A v4 signature packet body in GnuPG's layout, with selectable fields."""
    issuer = fingerprint(public_key_body(p * q))
    header = bytearray(signature_header(hash_algorithm, issuer=issuer))
    header[1] = signature_type
    message = signed_message(subject, bytes(header))
    issuer_key_id = bytes([9, 16]) + bytes.fromhex(issuer)[-8:]
    return (
        bytes(header)
        + len(issuer_key_id).to_bytes(2, "big")
        + issuer_key_id
        + DIGESTS[hash_algorithm](message).digest()[:2]
        + mpi(rsa_sign(message, hash_algorithm, p=p, q=q))
    )


def _new_format_packet(tag: int, body: bytes) -> bytes:
    length = len(body)
    if length < 192:
        encoded = bytes([length])
    else:
        length -= 192
        encoded = bytes([(length >> 8) + 192, length & 0xFF])
    return bytes([0xC0 | tag]) + encoded + body


def _armored(packet: bytes, *, headers: tuple[str, ...] = (), newline: str = "\n") -> bytes:
    return armor(packet, block="SIGNATURE", headers=headers, newline=newline)


def _verify(
    tmp_path: Path,
    document: bytes,
    signature: bytes,
    *,
    public_key: bytes | None = None,
    key_bytes: int = TOY_KEY_BYTES,
) -> bool:
    assert OPENSSL is not None
    (tmp_path / "inventory.txt").write_bytes(document)
    (tmp_path / "inventory.txt.asc").write_bytes(signature)
    (tmp_path / "key.pem").write_bytes(public_key or _pem(TOY_MODULUS))
    script = "\n".join(
        [
            "set -euo pipefail",
            _installer_function("verify_signature_with_openssl"),
            'verify_signature_with_openssl "$@"',
        ]
    )
    result = subprocess.run(
        [
            "bash",
            "-c",
            script,
            "bash",
            OPENSSL,
            str(tmp_path / "key.pem"),
            str(key_bytes),
            str(tmp_path / "inventory.txt"),
            str(tmp_path / "inventory.txt.asc"),
            str(tmp_path / "work"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.stderr == ""
    return result.returncode == 0


def test_accepts_a_release_signature(tmp_path: Path) -> None:
    subject = inventory()
    signature = _armored(old_format_packet(SIGNATURE_TAG, _signature_body(subject)))

    assert _verify(tmp_path, subject, signature)


def test_pads_a_signature_shorter_than_the_key(tmp_path: Path) -> None:
    # About one signature in 256 has a leading zero octet, which OpenPGP omits.
    header = signature_header(SHA512, issuer=fingerprint(public_key_body(TOY_MODULUS)))
    for index in range(4096):
        subject = inventory() + f"# {index}\n".encode()
        value = rsa_sign(signed_message(subject, header), SHA512)
        if value.bit_length() <= 8 * (TOY_KEY_BYTES - 1):
            break
    else:
        pytest.fail("no short signature found")
    body = _signature_body(subject)
    assert body.endswith(mpi(value))
    signature = _armored(old_format_packet(SIGNATURE_TAG, body))

    assert _verify(tmp_path, subject, signature)


def test_accepts_new_format_framing_and_armor_headers_with_crlf(tmp_path: Path) -> None:
    subject = inventory()
    packet = _new_format_packet(SIGNATURE_TAG, _signature_body(subject))
    signature = _armored(packet, headers=("Comment: release",), newline="\r\n")

    assert _verify(tmp_path, subject, signature)


def test_rejects_a_changed_document(tmp_path: Path) -> None:
    subject = inventory()
    signature = _armored(old_format_packet(SIGNATURE_TAG, _signature_body(subject)))

    assert not _verify(tmp_path, subject + b"# appended\n", signature)


def test_rejects_a_signature_by_another_key(tmp_path: Path) -> None:
    subject = inventory()
    body = _signature_body(subject, p=OTHER_P, q=OTHER_Q)
    signature = _armored(old_format_packet(SIGNATURE_TAG, body))
    other_key_bytes = (OTHER_P * OTHER_Q).bit_length() // 8 + 1

    assert not _verify(tmp_path, subject, signature, key_bytes=other_key_bytes)


@pytest.mark.parametrize(
    "options",
    [
        pytest.param({"hash_algorithm": SHA256}, id="sha256"),
        pytest.param({"signature_type": 0x01}, id="text-document"),
    ],
)
def test_rejects_signatures_the_release_workflow_does_not_write(
    tmp_path: Path, options: dict[str, int]
) -> None:
    subject = inventory()
    signature = _armored(old_format_packet(SIGNATURE_TAG, _signature_body(subject, **options)))

    assert not _verify(tmp_path, subject, signature)


@pytest.mark.parametrize(
    "change",
    [
        pytest.param(lambda packet: packet + packet, id="second-packet"),
        pytest.param(lambda packet: packet[:-1], id="truncated"),
        pytest.param(lambda packet: packet[:40], id="cut-in-header"),
        pytest.param(lambda packet: bytes([0x80 | 6 << 2 | 1]) + packet[1:], id="not-a-signature"),
    ],
)
def test_rejects_malformed_packets(tmp_path: Path, change: Callable[[bytes], bytes]) -> None:
    subject = inventory()
    packet = old_format_packet(SIGNATURE_TAG, _signature_body(subject))
    signature = _armored(change(packet))

    assert not _verify(tmp_path, subject, signature)


def test_rejects_an_unarmored_or_unterminated_signature(tmp_path: Path) -> None:
    subject = inventory()
    packet = old_format_packet(SIGNATURE_TAG, _signature_body(subject))
    unterminated = _armored(packet).replace(b"-----END PGP SIGNATURE-----\n", b"")

    assert not _verify(tmp_path, subject, packet)
    assert not _verify(tmp_path, subject, unterminated)


def test_embedded_key_is_the_pinned_release_key() -> None:
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    source = INSTALLER.read_text(encoding="utf-8")
    match = re.search(
        r'^readonly signing_key_pem="(-----BEGIN PUBLIC KEY-----\n.*?\n-----END PUBLIC KEY-----)"$',
        source,
        re.MULTILINE | re.DOTALL,
    )
    assert match is not None
    embedded = serialization.load_pem_public_key(match.group(1).encode("ascii"))
    assert isinstance(embedded, rsa.RSAPublicKey)
    pinned = update_trust._release_key()

    assert embedded.public_numbers() == rsa.RSAPublicNumbers(pinned.exponent, pinned.modulus)
    assert f'readonly signing_key_rsa_bytes="{(pinned.key_size + 7) // 8}"' in source
    assert f'readonly signing_key_fingerprint="{update_trust.SIGNING_KEY_FINGERPRINT}"' in source


def test_macos_installation_needs_no_gnupg() -> None:
    source = INSTALLER.read_text(encoding="utf-8")
    portable = _installer_function("install_portable_archive")
    macos_branches = re.findall(
        r'^  if \[\[ "\$system_name" == "macos" \]\]; then\n(.*?)^  else\n',
        portable,
        re.MULTILINE | re.DOTALL,
    )

    assert "brew install gnupg" not in source
    assert len(macos_branches) == 2
    assert all("gpg" not in branch for branch in macos_branches)
    macos_tools = "required_commands=(awk curl dd install mktemp od shasum tar /usr/bin/openssl)"
    assert macos_tools in macos_branches[0]
    assert "verify_signature_with_openssl /usr/bin/openssl" in macos_branches[1]

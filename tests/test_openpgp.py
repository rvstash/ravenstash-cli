"""In-process OpenPGP verification against real Node.js release material.

The fixtures under ``fixtures/nodejs`` are public: the Node.js release keyring
that ``rvs`` pins, and the signed ``SHASUMS256.txt`` manifests of a few
releases chosen to cover each kind of signing key in that keyring.
"""

import hashlib
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from rvs import openpgp
from rvs.openpgp import VerificationError, keybox_signing_keys, verify_detached_with_keys
from rvs.runtime import node as node_rt


if TYPE_CHECKING:
    from collections.abc import Callable


FIXTURES = Path(__file__).parent / "fixtures" / "nodejs"
KEYBOX = (FIXTURES / "release-keys-pubring.kbx").read_bytes()
KEYS = keybox_signing_keys(KEYBOX)
# 2026-12-01T00:00:00Z
NOW = 1796083200


def _manifest(version: str) -> tuple[bytes, bytes]:
    stem = FIXTURES / f"v{version}-SHASUMS256.txt"
    return stem.read_bytes(), stem.with_name(f"{stem.name}.sig").read_bytes()


def _key_ids(keys: list[openpgp.PublicKey]) -> set[str]:
    return {key.key_id.hex().upper() for key in keys}


def _packet(tag: int, body: bytes) -> bytes:
    return bytes([0xC0 | tag, 255]) + len(body).to_bytes(4, "big") + body


def _subpacket(kind: int, value: bytes, *, critical: bool = False) -> bytes:
    return bytes([len(value) + 1, kind | (0x80 if critical else 0)]) + value


def _keybox(*blocks: bytes) -> bytes:
    header = (32).to_bytes(4, "big") + b"\x01\x01\x00\x02KBXf" + bytes(20)
    blobs = [
        (16 + len(block)).to_bytes(4, "big")
        + b"\x02\x01\x00\x00"
        + (16).to_bytes(4, "big")
        + len(block).to_bytes(4, "big")
        + block
        for block in blocks
    ]
    return header + b"".join(blobs)


def _keyblock_for(key_id: str) -> bytes:
    for block in openpgp._keybox_blocks(KEYBOX):
        if key_id in _key_ids(openpgp._transferable_key_signing_keys(block)):
            return block
    raise AssertionError(key_id)


def _self_signature(signature_type: int, issuer: bytes, *extra: bytes) -> bytes:
    hashed = _subpacket(2, (NOW - 10).to_bytes(4, "big")) + _subpacket(33, b"\x04" + issuer)
    hashed += b"".join(extra)
    body = bytes([4, signature_type, 22, 8]) + len(hashed).to_bytes(2, "big") + hashed
    return _packet(openpgp.SIGNATURE_TAG, body + b"\x00\x00\x00\x00" + b"\x00\x01\x01" * 2)


def _primary_fingerprint(block: bytes) -> bytes:
    body = next(body for tag, body in openpgp.packets(block) if tag == openpgp.PUBLIC_KEY_TAG)
    return openpgp.v4_fingerprint(body)


def _resigned(signature: bytes, hashed: bytes) -> bytes:
    """Replace the hashed area of a real signature; its cryptography then no longer matches."""
    ((_tag, body),) = openpgp.packets(signature)
    hashed_end = 6 + int.from_bytes(body[4:6])
    rebuilt = body[:4] + len(hashed).to_bytes(2, "big") + hashed + body[hashed_end:]
    return _packet(openpgp.SIGNATURE_TAG, rebuilt)


# ── Ed25519 ───────────────────────────────────────────────────────────────────

# RFC 8032, section 7.1, tests 1 to 3.
RFC8032 = [
    (
        "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a",
        "",
        "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e06522490155"
        "5fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b",
    ),
    (
        "3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c",
        "72",
        "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da"
        "085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00",
    ),
    (
        "fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025",
        "af82",
        "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac"
        "18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a",
    ),
]


@pytest.mark.parametrize(("public", "message", "signature"), RFC8032)
def test_ed25519_accepts_rfc8032_vectors(public: str, message: str, signature: str) -> None:
    assert openpgp.ed25519_verify(
        bytes.fromhex(public), bytes.fromhex(message), bytes.fromhex(signature)
    )


@pytest.mark.parametrize(("public", "message", "signature"), RFC8032)
def test_ed25519_rejects_changed_message_or_signature(
    public: str, message: str, signature: str
) -> None:
    key, data, sig = bytes.fromhex(public), bytes.fromhex(message), bytearray.fromhex(signature)
    assert not openpgp.ed25519_verify(key, data + b"\x00", bytes(sig))
    sig[0] ^= 1
    assert not openpgp.ed25519_verify(key, data, bytes(sig))


def test_ed25519_rejects_malformed_inputs() -> None:
    public, message, signature = (bytes.fromhex(value) for value in RFC8032[0])
    order = 2**252 + 27742317777372353535851937790883648493
    s = int.from_bytes(signature[32:], "little")
    assert not openpgp.ed25519_verify(
        public, message, signature[:32] + (s + order).to_bytes(32, "little")
    )
    assert not openpgp.ed25519_verify(public[:31], message, signature)
    assert not openpgp.ed25519_verify(public, message, signature[:63])
    # y = p does not decode to a point.
    assert not openpgp.ed25519_verify((2**255 - 19).to_bytes(32, "little"), message, signature)


# ── Pinned Node.js keyring ────────────────────────────────────────────────────


def test_fixture_is_the_keyring_rvs_pins() -> None:
    assert hashlib.sha256(KEYBOX).hexdigest() == node_rt._RELEASE_KEYRING_SHA256


def test_keyring_yields_signing_keys_but_not_encryption_subkeys() -> None:
    ids = _key_ids(KEYS)

    assert {"20B1A390B168D356", "4DAA80D1E737BC9F", "27F5E38D5B0A215F", "04CD3F2FDE079578"} <= ids
    # Encryption-only subkeys: cv25519 and RSA.
    assert not {"039F94E89826F891", "C0AB7FA4DC8F4063", "900A296076CFC675"} & ids


@pytest.mark.parametrize(
    ("version", "key_id"),
    [
        pytest.param("24.23.0", "20B1A390B168D356", id="ed25519-primary"),
        pytest.param("24.12.0", "4DAA80D1E737BC9F", id="ed25519-subkey"),
        pytest.param("20.20.2", "27F5E38D5B0A215F", id="rsa-primary"),
        pytest.param("22.15.0", "04CD3F2FDE079578", id="rsa-subkey"),
        # Signed after the pinned keyring's expiry for this key; gpgv accepts it too.
        pytest.param("26.5.1", "8BEAB4DFCF555EF4", id="after-pinned-expiry"),
    ],
)
def test_real_release_manifests_verify(version: str, key_id: str) -> None:
    manifest, signature = _manifest(version)

    key = verify_detached_with_keys(manifest, signature, KEYS, now=NOW)

    assert key.key_id.hex().upper() == key_id


def test_signature_from_a_key_outside_the_keyring_is_rejected() -> None:
    manifest, signature = _manifest("24.2.0")

    with pytest.raises(VerificationError, match="outside the pinned keyring"):
        verify_detached_with_keys(manifest, signature, KEYS, now=NOW)


@pytest.mark.parametrize("version", ["24.23.0", "20.20.2"])
def test_changed_manifest_is_rejected(version: str) -> None:
    manifest, signature = _manifest(version)
    changed = manifest.replace(b"node-v", b"node-x", 1)

    with pytest.raises(VerificationError):
        verify_detached_with_keys(changed, signature, KEYS, now=NOW)


@pytest.mark.parametrize("version", ["24.23.0", "20.20.2"])
def test_signature_cannot_vouch_for_another_release(version: str) -> None:
    _manifest_bytes, signature = _manifest(version)
    other, _other_signature = _manifest("24.12.0")

    with pytest.raises(VerificationError):
        verify_detached_with_keys(other, signature, KEYS, now=NOW)


def test_key_with_a_forged_digest_prefix_still_fails_the_signature_check() -> None:
    manifest, signature = _manifest("24.23.0")
    ((_tag, body),) = openpgp.packets(signature)
    hashed_end = 6 + int.from_bytes(body[4:6])
    prefix_at = hashed_end + 2 + int.from_bytes(body[hashed_end : hashed_end + 2])
    changed = manifest + b"\n"
    digest = hashlib.sha256(
        changed + body[:hashed_end] + b"\x04\xff" + hashed_end.to_bytes(4, "big")
    )
    forged = body[:prefix_at] + digest.digest()[:2] + body[prefix_at + 2 :]

    with pytest.raises(VerificationError, match=r"^OpenPGP signature is invalid$"):
        verify_detached_with_keys(changed, _packet(2, forged), KEYS, now=NOW)


# ── Key state from the keyring ────────────────────────────────────────────────


def test_revoked_subkey_cannot_sign() -> None:
    block = _keyblock_for("4DAA80D1E737BC9F")
    issuer = _primary_fingerprint(block)
    revoked = block + _self_signature(0x28, issuer)
    keys = keybox_signing_keys(_keybox(revoked))
    manifest, signature = _manifest("24.12.0")

    assert "4DAA80D1E737BC9F" not in _key_ids(keys)
    assert _key_ids(keys)  # The primary key still signs.
    with pytest.raises(VerificationError, match="outside the pinned keyring"):
        verify_detached_with_keys(manifest, signature, keys, now=NOW)


def test_revoked_primary_key_revokes_its_subkeys() -> None:
    block = _keyblock_for("4DAA80D1E737BC9F")
    issuer = _primary_fingerprint(block)
    (primary, *rest) = openpgp.packets(block)
    revoked = _packet(*primary) + _self_signature(0x20, issuer)
    revoked += b"".join(_packet(tag, body) for tag, body in rest)

    assert keybox_signing_keys(_keybox(revoked)) == []


def test_revocation_by_another_key_is_ignored() -> None:
    block = _keyblock_for("4DAA80D1E737BC9F")
    revoked = block + _self_signature(0x28, bytes(20))

    assert "4DAA80D1E737BC9F" in _key_ids(keybox_signing_keys(_keybox(revoked)))


def test_newest_binding_without_the_sign_flag_disables_the_subkey() -> None:
    block = _keyblock_for("4DAA80D1E737BC9F")
    issuer = _primary_fingerprint(block)
    encrypt_only = _subpacket(27, b"\x0c")
    rebound = block + _self_signature(0x18, issuer, encrypt_only)
    # The appended binding's creation time is later than the original one.

    assert "4DAA80D1E737BC9F" not in _key_ids(keybox_signing_keys(_keybox(rebound)))


# ── Signature policy ──────────────────────────────────────────────────────────


def _hashed_area(signature: bytes) -> bytes:
    ((_tag, body),) = openpgp.packets(signature)
    return body[6 : 6 + int.from_bytes(body[4:6])]


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda hashed: hashed + _subpacket(20, bytes(8), critical=True), "critical subpacket"),
        (lambda hashed: _subpacket(33, b"\x04" + bytes(20)), "no creation time"),
        (
            lambda hashed: hashed + _subpacket(3, (1).to_bytes(4, "big")),
            "^signature has expired$",
        ),
    ],
    ids=["unknown-critical", "no-creation-time", "expired"],
)
def test_signature_policy_fails_closed(change: Callable[[bytes], bytes], message: str) -> None:
    manifest, signature = _manifest("24.23.0")
    rebuilt = _resigned(signature, change(_hashed_area(signature)))

    with pytest.raises(VerificationError, match=message):
        verify_detached_with_keys(manifest, rebuilt, KEYS, now=NOW)


@pytest.mark.parametrize(
    ("offset", "value", "message"),
    [
        (0, 3, "unsupported OpenPGP signature version"),
        (1, 0x01, "not a binary-document signature"),
        (2, 17, "unsupported OpenPGP signature algorithm"),
        (3, 2, "unsupported OpenPGP signature hash"),
    ],
)
def test_signature_header_fails_closed(offset: int, value: int, message: str) -> None:
    manifest, signature = _manifest("24.23.0")
    ((_tag, body),) = openpgp.packets(signature)
    changed = body[:offset] + bytes([value]) + body[offset + 1 :]

    with pytest.raises(VerificationError, match=message):
        verify_detached_with_keys(manifest, _packet(2, changed), KEYS, now=NOW)


def test_more_than_one_packet_is_rejected() -> None:
    manifest, signature = _manifest("24.23.0")

    with pytest.raises(VerificationError, match="expected one OpenPGP signature packet"):
        verify_detached_with_keys(manifest, signature + signature, KEYS, now=NOW)


# ── Keybox framing ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("keybox", "message"),
    [
        (b"", "keyring is empty"),
        (b"\x00\x00\x00\x20\x01", "truncated keybox blob"),
        (b"\x00" * 32, "invalid keybox blob length"),
        ((32).to_bytes(4, "big") + b"\x01\x01\x00\x02KBXg" + bytes(20), "not a GnuPG keybox"),
        (_keybox() + (6).to_bytes(4, "big") + b"\x03\x01", "unsupported blob type"),
        (
            _keybox()
            + (16).to_bytes(4, "big")
            + b"\x02\x01\x00\x00"
            + (16).to_bytes(4, "big")
            + (1).to_bytes(4, "big"),
            "outside its blob",
        ),
    ],
    ids=["empty", "truncated", "zero-length", "bad-magic", "x509-blob", "keyblock-outside"],
)
def test_malformed_keybox_fails_closed(keybox: bytes, message: str) -> None:
    with pytest.raises(VerificationError, match=message):
        keybox_signing_keys(keybox)


def test_deleted_keybox_blobs_are_skipped() -> None:
    deleted = (8).to_bytes(4, "big") + b"\x00\x01\x00\x00"

    assert keybox_signing_keys(_keybox() + deleted) == []

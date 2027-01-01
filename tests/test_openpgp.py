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


def test_keyring_yields_exactly_the_bound_signing_keys() -> None:
    # Every key and signing subkey of the pinned keyring has valid self-signatures
    # and back-signatures.  A keyring pin change that alters this set needs review.
    assert _key_ids(KEYS) == {
        "04CD3F2FDE079578",
        "09FE44734EB7990E",
        "1F10027AF002F8B0",
        "20B1A390B168D356",
        "21D900FFDB233756",
        "23EFEFE93C4CFFFE",
        "27F5E38D5B0A215F",
        "3C7824F39A895758",
        "45D265CD0412B8B5",
        "45F5EEBD813DAE8E",
        "4DAA80D1E737BC9F",
        "50A3051F888C628D",
        "7341B15C070877AC",
        "7405533BE57C7D57",
        "7434390BDBE9B9C5",
        "770F7A9A5AE15600",
        "8BEAB4DFCF555EF4",
        "92EF661D867B9DFA",
        "933B01F40B5CA946",
        "973F295594EC4689",
        "97B01419BD92F80A",
        "B01FBB92821C587A",
        "B63B535A4C206CA9",
        "C43CEC45C17AB93C",
        "C77ABFA00DDBF2B7",
        "C97EC7A07EDE3FC1",
        "D3A89613643B6201",
        "D7062848A1AB005C",
        "E4A7D232B936D2FD",
        "F07496B3EB3C1762",
        "F13993A75599653C",
    }
    # Encryption-only subkeys: cv25519 and RSA.
    assert not {"039F94E89826F891", "C0AB7FA4DC8F4063", "900A296076CFC675"} & _key_ids(KEYS)


@pytest.mark.parametrize(
    ("version", "key_id"),
    [
        pytest.param("24.23.0", "20B1A390B168D356", id="ed25519-primary"),
        pytest.param("24.12.0", "4DAA80D1E737BC9F", id="ed25519-subkey"),
        pytest.param("20.20.2", "27F5E38D5B0A215F", id="rsa-primary"),
        pytest.param("22.15.0", "04CD3F2FDE079578", id="rsa-subkey"),
        pytest.param("24.2.0", "21D900FFDB233756", id="key-of-a-former-releaser"),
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
    others = [key for key in KEYS if key.key_id.hex().upper() != "21D900FFDB233756"]

    with pytest.raises(VerificationError, match="outside the pinned keyring"):
        verify_detached_with_keys(manifest, signature, others, now=NOW)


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
#
# These tests build small keyrings from Ed25519 keys whose secrets they know, so
# each self-signature is either real or forged on purpose.

KEY_CREATED = NOW - 1000
USER_ID = b"Release Signer <release@example.invalid>"


def _ed25519_secret(seed: bytes) -> int:
    digest = hashlib.sha512(seed).digest()
    return (int.from_bytes(digest[:32], "little") & ((1 << 254) - 8)) | (1 << 254)


def _encode_point(point: tuple[int, int, int, int]) -> bytes:
    inverse = pow(point[2], openpgp._P - 2, openpgp._P)
    x, y = point[0] * inverse % openpgp._P, point[1] * inverse % openpgp._P
    return (y | (x & 1) << 255).to_bytes(32, "little")


def _ed25519_public(seed: bytes) -> bytes:
    return _encode_point(openpgp._point_multiply(_ed25519_secret(seed), openpgp._BASE))


def _ed25519_sign(seed: bytes, message: bytes) -> bytes:
    """RFC 8032 signing, for test keys only."""
    secret = _ed25519_secret(seed)
    prefix = hashlib.sha512(seed).digest()[32:]
    public = _ed25519_public(seed)
    nonce = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % openpgp._L
    r = _encode_point(openpgp._point_multiply(nonce, openpgp._BASE))
    challenge = int.from_bytes(hashlib.sha512(r + public + message).digest(), "little")
    s = (nonce + challenge % openpgp._L * secret) % openpgp._L
    return r + s.to_bytes(32, "little")


def _mpi(value: bytes) -> bytes:
    number = int.from_bytes(value)
    bits = number.bit_length()
    return bits.to_bytes(2, "big") + number.to_bytes((bits + 7) // 8, "big")


class _Key:
    def __init__(self, seed: int, created: int = KEY_CREATED) -> None:
        self.seed = bytes([seed]) * 32
        self.body = (
            b"\x04"
            + created.to_bytes(4, "big")
            + b"\x16\x09"
            + openpgp._ED25519_OID
            + _mpi(b"\x40" + _ed25519_public(self.seed))
        )
        self.fingerprint = openpgp.v4_fingerprint(self.body)
        self.key_id = self.fingerprint[-8:].hex().upper()

    def framed(self) -> bytes:
        return b"\x99" + len(self.body).to_bytes(2, "big") + self.body


PRIMARY = _Key(1)
SUBKEY = _Key(2)
OTHER = _Key(3)


def _sign(
    signer: _Key,
    signature_type: int,
    signed: bytes,
    *hashed_extra: bytes,
    issuer: _Key | None = None,
    unhashed: bytes = b"",
    created: int = NOW - 10,
    hash_algorithm: int = 8,
) -> bytes:
    """Return a v4 signature packet body; ``issuer`` names a key other than the signer."""
    claimed = issuer or signer
    hashed = _subpacket(2, created.to_bytes(4, "big"))
    hashed += _subpacket(33, b"\x04" + claimed.fingerprint) + b"".join(hashed_extra)
    header = bytes([4, signature_type, 22, hash_algorithm]) + len(hashed).to_bytes(2, "big")
    header += hashed
    hasher = {2: hashlib.sha1, 8: hashlib.sha256}[hash_algorithm]
    digest = hasher(signed + header + b"\x04\xff" + len(header).to_bytes(4, "big")).digest()
    signature = _ed25519_sign(signer.seed, digest)
    return (
        header
        + len(unhashed).to_bytes(2, "big")
        + unhashed
        + digest[:2]
        + _mpi(signature[:32])
        + _mpi(signature[32:])
    )


def _user_id(user_id: bytes = USER_ID) -> bytes:
    return b"\xb4" + len(user_id).to_bytes(4, "big") + user_id


def _certification(
    *extra: bytes,
    signer: _Key = PRIMARY,
    user_id: bytes = USER_ID,
    created: int = NOW - 10,
    hash_algorithm: int = 8,
) -> bytes:
    signed = PRIMARY.framed() + _user_id(user_id)
    flags = _subpacket(27, b"\x03")
    body = _sign(
        signer,
        0x13,
        signed,
        flags,
        *extra,
        issuer=PRIMARY,
        created=created,
        hash_algorithm=hash_algorithm,
    )
    return _packet(openpgp.SIGNATURE_TAG, body)


def _binding(
    flags: int = 0x02,
    *,
    signer: _Key = PRIMARY,
    back_signer: _Key | None = SUBKEY,
    back_type: int = 0x19,
    created: int = NOW - 10,
) -> bytes:
    signed = PRIMARY.framed() + SUBKEY.framed()
    unhashed = b""
    if back_signer is not None:
        back = _sign(back_signer, back_type, signed, issuer=SUBKEY, created=created)
        unhashed = bytes([255]) + (len(back) + 1).to_bytes(4, "big") + b"\x20" + back
    body = _sign(
        signer,
        0x18,
        signed,
        _subpacket(27, bytes([flags])),
        issuer=PRIMARY,
        unhashed=unhashed,
        created=created,
    )
    return _packet(openpgp.SIGNATURE_TAG, body)


def _revocation(signature_type: int, *, signer: _Key = PRIMARY) -> bytes:
    signed = PRIMARY.framed() + (SUBKEY.framed() if signature_type == 0x28 else b"")
    return _packet(openpgp.SIGNATURE_TAG, _sign(signer, signature_type, signed, issuer=PRIMARY))


def _primary_packets(certification: bytes | None = None) -> bytes:
    return (
        _packet(openpgp.PUBLIC_KEY_TAG, PRIMARY.body)
        + _packet(openpgp.USER_ID_TAG, USER_ID)
        + (_certification() if certification is None else certification)
    )


def _subkey_packets(*signatures: bytes) -> bytes:
    return _packet(openpgp.PUBLIC_SUBKEY_TAG, SUBKEY.body) + b"".join(signatures or (_binding(),))


def _signers(block: bytes) -> set[str]:
    return _key_ids(keybox_signing_keys(_keybox(block)))


def _data_signature(signer: _Key, subject: bytes) -> bytes:
    return _packet(openpgp.SIGNATURE_TAG, _sign(signer, 0x00, subject))


def test_the_test_signer_matches_rfc8032() -> None:
    seed = bytes.fromhex("9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
    public, _message, signature = RFC8032[0]

    assert _ed25519_public(seed).hex() == public
    assert _ed25519_sign(seed, b"").hex() == signature


def test_bound_primary_key_and_subkey_sign() -> None:
    keys = keybox_signing_keys(_keybox(_primary_packets() + _subkey_packets()))

    assert _key_ids(keys) == {PRIMARY.key_id, SUBKEY.key_id}
    for signer in (PRIMARY, SUBKEY):
        key = verify_detached_with_keys(b"data", _data_signature(signer, b"data"), keys, now=NOW)
        assert key.key_id.hex().upper() == signer.key_id


def test_direct_key_signature_validates_the_primary_key() -> None:
    direct = _sign(PRIMARY, 0x1F, PRIMARY.framed(), _subpacket(27, b"\x03"))
    block = _packet(openpgp.PUBLIC_KEY_TAG, PRIMARY.body) + _packet(openpgp.SIGNATURE_TAG, direct)

    assert _signers(block) == {PRIMARY.key_id}


@pytest.mark.parametrize(
    "certification",
    [
        pytest.param(_certification(signer=OTHER), id="forged"),
        pytest.param(_certification(user_id=b"Someone Else"), id="other-user-id"),
        pytest.param(_certification(hash_algorithm=2), id="sha1"),
        pytest.param(
            _certification(_subpacket(20, bytes(8), critical=True)), id="unknown-critical"
        ),
        pytest.param(_certification(created=KEY_CREATED - 1), id="older-than-key"),
    ],
)
def test_key_without_a_valid_self_signature_is_not_trusted(certification: bytes) -> None:
    # Not even its correctly bound subkey: the whole key is invalid.
    assert _signers(_primary_packets(certification) + _subkey_packets()) == set()


def test_understood_critical_key_flags_are_accepted() -> None:
    critical = _subpacket(27, b"\x03", critical=True)
    body = _sign(PRIMARY, 0x13, PRIMARY.framed() + _user_id(), critical)

    assert _signers(_primary_packets(_packet(openpgp.SIGNATURE_TAG, body))) == {PRIMARY.key_id}


@pytest.mark.parametrize(
    "binding",
    [
        pytest.param(_binding(signer=OTHER), id="forged-binding"),
        pytest.param(_binding(back_signer=None), id="no-back-signature"),
        pytest.param(_binding(back_signer=OTHER), id="forged-back-signature"),
        pytest.param(_binding(back_type=0x18), id="wrong-back-signature-type"),
        pytest.param(_binding(created=KEY_CREATED - 1), id="older-than-subkey"),
        pytest.param(_binding(0x0C), id="encryption-only"),
    ],
)
def test_subkey_signs_only_with_a_valid_binding_and_back_signature(binding: bytes) -> None:
    block = _primary_packets() + _subkey_packets(binding)
    keys = keybox_signing_keys(_keybox(block))

    assert _key_ids(keys) == {PRIMARY.key_id}
    with pytest.raises(VerificationError, match="outside the pinned keyring"):
        verify_detached_with_keys(b"data", _data_signature(SUBKEY, b"data"), keys, now=NOW)


def test_encryption_subkey_needs_no_back_signature() -> None:
    block = _primary_packets() + _subkey_packets(_binding(0x0C, back_signer=None))

    assert _signers(block) == {PRIMARY.key_id}


@pytest.mark.parametrize(("signer", "trusted"), [(PRIMARY, False), (OTHER, True)])
def test_only_a_verified_subkey_revocation_revokes(signer: _Key, *, trusted: bool) -> None:
    block = _primary_packets() + _subkey_packets(_binding(), _revocation(0x28, signer=signer))

    assert (SUBKEY.key_id in _signers(block)) is trusted
    assert PRIMARY.key_id in _signers(block)


@pytest.mark.parametrize("after_user_id", [False, True])
@pytest.mark.parametrize(("signer", "trusted"), [(PRIMARY, False), (OTHER, True)])
def test_only_a_verified_key_revocation_revokes_the_key_and_subkeys(
    signer: _Key, *, trusted: bool, after_user_id: bool
) -> None:
    revocation = _revocation(0x20, signer=signer)
    primary = _packet(openpgp.PUBLIC_KEY_TAG, PRIMARY.body)
    user_id = _packet(openpgp.USER_ID_TAG, USER_ID) + _certification()
    head = primary + user_id + revocation if after_user_id else primary + revocation + user_id

    expected = {PRIMARY.key_id, SUBKEY.key_id} if trusted else set()
    assert _signers(head + _subkey_packets()) == expected


@pytest.mark.parametrize(("signer", "trusted"), [(PRIMARY, False), (OTHER, True)])
def test_newest_verified_binding_decides_whether_a_subkey_signs(
    signer: _Key, *, trusted: bool
) -> None:
    newer = _binding(0x0C, signer=signer, back_signer=None, created=NOW - 5)
    block = _primary_packets() + _subkey_packets(_binding(), newer)

    assert (SUBKEY.key_id in _signers(block)) is trusted


def test_malformed_self_signatures_are_ignored() -> None:
    certification = _certification()
    ((_tag, body),) = openpgp.packets(certification)
    truncated = _packet(openpgp.SIGNATURE_TAG, body[:8])
    bad_mpi = _packet(openpgp.SIGNATURE_TAG, body[:-1])

    assert _signers(_primary_packets(truncated + bad_mpi + certification)) == {PRIMARY.key_id}
    assert _signers(_primary_packets(truncated + bad_mpi)) == set()


def test_key_with_an_unsupported_primary_algorithm_is_skipped() -> None:
    dsa = b"\x04" + KEY_CREATED.to_bytes(4, "big") + b"\x11" + _mpi(b"\x01")

    assert _signers(_packet(openpgp.PUBLIC_KEY_TAG, dsa) + _subkey_packets()) == set()


@pytest.mark.parametrize(
    ("block", "message"),
    [
        (_packet(openpgp.USER_ID_TAG, USER_ID), "user ID precedes its primary key"),
        (_packet(openpgp.PUBLIC_SUBKEY_TAG, SUBKEY.body), "subkey precedes its primary key"),
        (_packet(openpgp.SIGNATURE_TAG, b""), "has no primary key"),
        (_primary_packets() + _primary_packets(), "more than one primary key"),
    ],
    ids=["user-id-first", "subkey-first", "no-primary", "two-primaries"],
)
def test_malformed_keyblock_fails_closed(block: bytes, message: str) -> None:
    with pytest.raises(VerificationError, match=message):
        keybox_signing_keys(_keybox(block))


@pytest.mark.parametrize(
    ("exponent", "supported"), [(1, False), (2, False), (65536, False), (3, True), (65537, True)]
)
def test_rsa_keys_need_an_odd_public_exponent_of_at_least_three(
    exponent: int, *, supported: bool
) -> None:
    modulus = (1 << 2047) | 1
    body = b"\x04" + KEY_CREATED.to_bytes(4, "big") + b"\x01"
    body += _mpi(modulus.to_bytes(256, "big")) + _mpi(exponent.to_bytes(4, "big"))

    assert (openpgp._key_material(body) is not None) is supported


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

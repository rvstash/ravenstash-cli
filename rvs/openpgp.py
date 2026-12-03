"""Narrow, dependency-free OpenPGP verification for pinned public keys.

``rvs`` verifies signed release material in process so that portable,
macOS, and Windows installations need no system ``gpg``.  This module reads
binary or ASCII-armored OpenPGP packets, GnuPG keybox (``.kbx``) keyrings,
and v4 detached binary-document signatures made with RSA (PKCS #1 v1.5) or
legacy-format Ed25519 keys.  Anything else fails closed.

Keys come only from files whose bytes are pinned by the caller, so self- and
binding signatures inside a keyring are read for key flags and revocation but
are not re-verified.  Like ``gpgv``, which trusts every key of its keyring,
verification does not enforce key expiry: the pin is the trust decision, and a
pinned keyring can predate a signer's extended expiry.
"""

import base64
import hashlib
import hmac
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator, Sequence


class VerificationError(ValueError):
    """Signed material or a key is malformed, unsupported, or has an invalid signature."""


SIGNATURE_TAG = 2
PUBLIC_KEY_TAG = 6
USER_ID_TAG = 13
PUBLIC_SUBKEY_TAG = 14

_RSA_ALGORITHMS = frozenset({1, 3})  # RSA (encrypt or sign), RSA sign-only
_EDDSA_LEGACY = 22
_ED25519_OID = bytes.fromhex("2b06010401da470f01")
_MIN_RSA_BITS = 2048

# Hash algorithm ID -> (constructor, DER prefix of the PKCS #1 v1.5 DigestInfo).
HASH_ALGORITHMS: dict[int, tuple[Callable[[bytes], Any], bytes]] = {
    8: (hashlib.sha256, bytes.fromhex("3031300d060960864801650304020105000420")),
    9: (hashlib.sha384, bytes.fromhex("3041300d060960864801650304020205000430")),
    10: (hashlib.sha512, bytes.fromhex("3051300d060960864801650304020305000440")),
}

# Signature types (RFC 4880, section 5.2.1).
_BINARY_DOCUMENT = 0x00
_CERTIFICATIONS = frozenset({0x10, 0x11, 0x12, 0x13})
_SUBKEY_BINDING = 0x18
_DIRECT_KEY = 0x1F
_KEY_REVOCATION = 0x20
_SUBKEY_REVOCATION = 0x28

# Signature subpacket types.
_CREATION_TIME = 2
_SIGNATURE_EXPIRATION = 3
_ISSUER = 16
_KEY_FLAGS = 27
_ISSUER_FINGERPRINT = 33
_SIGN_DATA_FLAG = 0x02
# Critical subpackets a data signature may carry; any other critical one fails.
_UNDERSTOOD_CRITICAL = frozenset(
    {_CREATION_TIME, _SIGNATURE_EXPIRATION, _ISSUER, _ISSUER_FINGERPRINT}
)


# ── Packets ───────────────────────────────────────────────────────────────────


def dearmor(value: bytes) -> bytes:
    """Return the binary payload of one ASCII-armored block, or ``value`` unchanged."""
    if not value.startswith(b"-----BEGIN PGP "):
        return value
    try:
        lines = value.decode("ascii").splitlines()
    except UnicodeDecodeError as exc:
        raise VerificationError("OpenPGP armor is invalid") from exc
    payload: list[str] = []
    in_payload = False
    for line in lines[1:]:
        if line.startswith("-----END PGP "):
            break
        if not in_payload:
            if not line:
                in_payload = True
            continue
        if line.startswith("="):
            continue
        if line:
            payload.append(line)
    if not payload:
        raise VerificationError("OpenPGP armor contains no payload")
    try:
        return base64.b64decode("".join(payload), validate=True)
    except (ValueError, UnicodeError) as exc:
        raise VerificationError("OpenPGP armor is invalid") from exc


def packets(value: bytes) -> Iterator[tuple[int, bytes]]:
    """Yield ``(tag, body)`` for each packet; partial and indeterminate lengths fail."""
    offset = 0
    while offset < len(value):
        header = value[offset]
        offset += 1
        if not header & 0x80:
            raise VerificationError("invalid OpenPGP packet header")
        if header & 0x40:
            tag = header & 0x3F
            if offset >= len(value):
                raise VerificationError("truncated OpenPGP packet")
            first = value[offset]
            offset += 1
            if first < 192:
                length = first
            elif first < 224:
                if offset >= len(value):
                    raise VerificationError("truncated OpenPGP packet length")
                length = ((first - 192) << 8) + value[offset] + 192
                offset += 1
            elif first == 255:
                if offset + 4 > len(value):
                    raise VerificationError("truncated OpenPGP packet length")
                length = int.from_bytes(value[offset : offset + 4])
                offset += 4
            else:
                raise VerificationError("partial OpenPGP packet lengths are unsupported")
        else:
            tag = (header >> 2) & 0x0F
            length_type = header & 0x03
            size = (1, 2, 4, 0)[length_type]
            if size == 0 or offset + size > len(value):
                raise VerificationError("indeterminate or truncated OpenPGP packet")
            length = int.from_bytes(value[offset : offset + size])
            offset += size
        end = offset + length
        if end > len(value):
            raise VerificationError("truncated OpenPGP packet body")
        yield tag, value[offset:end]
        offset = end


def read_mpi(value: bytes, offset: int) -> tuple[int, int]:
    """Read one canonical multiprecision integer; return it and the next offset."""
    if offset + 2 > len(value):
        raise VerificationError("truncated OpenPGP MPI")
    bits = int.from_bytes(value[offset : offset + 2])
    size = (bits + 7) // 8
    start = offset + 2
    end = start + size
    if end > len(value):
        raise VerificationError("truncated OpenPGP MPI")
    integer = int.from_bytes(value[start:end])
    if integer.bit_length() != bits:
        raise VerificationError("non-canonical OpenPGP MPI")
    return integer, end


def v4_fingerprint(key_body: bytes) -> bytes:
    """Return the 20-byte v4 fingerprint of a public-key or public-subkey packet body."""
    framed = b"\x99" + len(key_body).to_bytes(2, "big") + key_body
    return hashlib.sha1(framed, usedforsecurity=False).digest()


# ── Ed25519 (RFC 8032) verification ───────────────────────────────────────────
#
# Verification handles only public values, so this straightforward
# extended-coordinate implementation needs no constant-time arithmetic.

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)

_Point = tuple[int, int, int, int]


def _point_add(left: _Point, right: _Point) -> _Point:
    a = (left[1] - left[0]) * (right[1] - right[0]) % _P
    b = (left[1] + left[0]) * (right[1] + right[0]) % _P
    c = 2 * left[3] * right[3] * _D % _P
    d = 2 * left[2] * right[2] % _P
    e, f, g, h = b - a, d - c, d + c, b + a
    return e * f % _P, g * h % _P, f * g % _P, e * h % _P


def _point_multiply(scalar: int, point: _Point) -> _Point:
    result: _Point = (0, 1, 1, 0)
    while scalar:
        if scalar & 1:
            result = _point_add(result, point)
        point = _point_add(point, point)
        scalar >>= 1
    return result


def _points_equal(left: _Point, right: _Point) -> bool:
    return (left[0] * right[2] - right[0] * left[2]) % _P == 0 and (
        left[1] * right[2] - right[1] * left[2]
    ) % _P == 0


def _recover_x(y: int, sign: int) -> int | None:
    if y >= _P:
        return None
    x2 = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    if x2 == 0:
        return None if sign else 0
    x = pow(x2, (_P + 3) // 8, _P)
    if (x * x - x2) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - x2) % _P:
        return None
    if x & 1 != sign:
        x = _P - x
    return x


def _decompress(encoded: bytes) -> _Point | None:
    y = int.from_bytes(encoded, "little")
    sign = y >> 255
    y &= (1 << 255) - 1
    x = _recover_x(y, sign)
    if x is None:
        return None
    return x, y, 1, x * y % _P


_BASE_Y = 4 * pow(5, _P - 2, _P) % _P
_BASE_X = _recover_x(_BASE_Y, 0)
assert _BASE_X is not None
_BASE: _Point = (_BASE_X, _BASE_Y, 1, _BASE_X * _BASE_Y % _P)


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    """Return whether ``signature`` is a valid Ed25519 signature of ``message``."""
    if len(public_key) != 32 or len(signature) != 64:
        return False
    a = _decompress(public_key)
    r = _decompress(signature[:32])
    if a is None or r is None:
        return False
    s = int.from_bytes(signature[32:], "little")
    if s >= _L:
        return False
    h = (
        int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little")
        % _L
    )
    return _points_equal(_point_multiply(s, _BASE), _point_add(r, _point_multiply(h, a)))


# ── Keys and keyrings ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PublicKey:
    """One signing-capable primary key or subkey from a pinned keyring."""

    fingerprint: bytes
    algorithm: int
    created: int
    rsa: tuple[int, int] | None = None  # (modulus, exponent)
    ed25519: bytes | None = None

    @property
    def key_id(self) -> bytes:
        return self.fingerprint[-8:]


@dataclass
class _KeyState:
    body: bytes
    signatures: list[bytes]


@dataclass(frozen=True)
class _Signature:
    version_body: bytes
    signature_type: int
    algorithm: int
    hash_algorithm: int
    hashed_end: int
    created: int | None
    expires_after: int | None
    key_flags: int | None
    issuers: frozenset[bytes]
    unknown_critical: bool
    signature_offset: int


def _subpackets(area: bytes) -> Iterator[tuple[int, bool, bytes]]:
    offset = 0
    while offset < len(area):
        first = area[offset]
        if first < 192:
            length, offset = first, offset + 1
        elif first < 255:
            if offset + 2 > len(area):
                raise VerificationError("truncated OpenPGP subpacket length")
            length = ((first - 192) << 8) + area[offset + 1] + 192
            offset += 2
        else:
            if offset + 5 > len(area):
                raise VerificationError("truncated OpenPGP subpacket length")
            length = int.from_bytes(area[offset + 1 : offset + 5])
            offset += 5
        if length == 0 or offset + length > len(area):
            raise VerificationError("truncated OpenPGP subpacket")
        kind = area[offset]
        yield kind & 0x7F, bool(kind & 0x80), area[offset + 1 : offset + length]
        offset += length


def _parse_signature(body: bytes) -> _Signature:
    if len(body) < 6 or body[0] != 4:
        raise VerificationError("unsupported OpenPGP signature version")
    hashed_end = 6 + int.from_bytes(body[4:6])
    if hashed_end + 2 > len(body):
        raise VerificationError("truncated OpenPGP signature metadata")
    unhashed_end = hashed_end + 2 + int.from_bytes(body[hashed_end : hashed_end + 2])
    if unhashed_end + 2 > len(body):
        raise VerificationError("truncated OpenPGP signature")
    created = expires_after = key_flags = None
    issuers: set[bytes] = set()
    unknown_critical = False
    for area, hashed in ((body[6:hashed_end], True), (body[hashed_end + 2 : unhashed_end], False)):
        for kind, critical, value in _subpackets(area):
            if hashed and critical and kind not in _UNDERSTOOD_CRITICAL:
                unknown_critical = True
            if kind == _ISSUER and len(value) == 8:
                issuers.add(value)
            elif kind == _ISSUER_FINGERPRINT and len(value) == 21 and value[0] == 4:
                issuers.add(value[-8:])
            elif not hashed:
                continue
            elif kind == _CREATION_TIME and len(value) == 4:
                created = int.from_bytes(value)
            elif kind == _SIGNATURE_EXPIRATION and len(value) == 4:
                expires_after = int.from_bytes(value)
            elif kind == _KEY_FLAGS and value:
                key_flags = value[0]
    return _Signature(
        version_body=body,
        signature_type=body[1],
        algorithm=body[2],
        hash_algorithm=body[3],
        hashed_end=hashed_end,
        created=created,
        expires_after=expires_after,
        key_flags=key_flags,
        issuers=frozenset(issuers),
        unknown_critical=unknown_critical,
        signature_offset=unhashed_end,
    )


def _key_material(body: bytes) -> tuple[int, int, tuple[int, int] | None, bytes | None] | None:
    """Return ``(created, algorithm, rsa, ed25519)`` or ``None`` for an unsupported key."""
    if len(body) < 6 or body[0] != 4:
        return None
    created = int.from_bytes(body[1:5])
    algorithm = body[5]
    if algorithm in _RSA_ALGORITHMS:
        modulus, offset = read_mpi(body, 6)
        exponent, _offset = read_mpi(body, offset)
        if modulus.bit_length() < _MIN_RSA_BITS:
            return None
        return created, algorithm, (modulus, exponent), None
    if algorithm == _EDDSA_LEGACY:
        oid_length = body[6] if len(body) > 6 else 0
        if body[7 : 7 + oid_length] != _ED25519_OID:
            return None
        point, _offset = read_mpi(body, 7 + oid_length)
        encoded = point.to_bytes(33, "big") if point.bit_length() <= 263 else b""
        if len(encoded) != 33 or encoded[0] != 0x40:
            return None
        return created, algorithm, None, encoded[1:]
    return None


def _newest(signatures: Sequence[_Signature]) -> _Signature | None:
    return max(signatures, key=lambda signature: signature.created or 0, default=None)


def _signing_key(state: _KeyState, binding: _Signature | None) -> PublicKey | None:
    material = _key_material(state.body)
    if material is None or binding is None:
        return None
    created, algorithm, rsa, ed25519 = material
    # A missing key-flags subpacket predates key flags and permits signing.
    if binding.key_flags is not None and not binding.key_flags & _SIGN_DATA_FLAG:
        return None
    return PublicKey(v4_fingerprint(state.body), algorithm, created, rsa, ed25519)


def _transferable_key_signing_keys(block: bytes) -> list[PublicKey]:
    primary: _KeyState | None = None
    subkeys: list[_KeyState] = []
    current: _KeyState | None = None
    for tag, body in packets(block):
        if tag == PUBLIC_KEY_TAG:
            if primary is not None:
                raise VerificationError("keyring block holds more than one primary key")
            # User-ID packets do not change ``current``, so certifications
            # that follow them stay with the primary key.
            primary = current = _KeyState(body, [])
        elif tag == PUBLIC_SUBKEY_TAG:
            if primary is None:
                raise VerificationError("keyring subkey precedes its primary key")
            current = _KeyState(body, [])
            subkeys.append(current)
        elif tag == SIGNATURE_TAG and current is not None:
            current.signatures.append(body)
    if primary is None:
        raise VerificationError("keyring block has no primary key")

    primary_id = v4_fingerprint(primary.body)[-8:]

    def self_signatures(state: _KeyState) -> list[_Signature]:
        parsed = []
        for body in state.signatures:
            try:
                signature = _parse_signature(body)
            except VerificationError:
                continue
            if primary_id in signature.issuers:
                parsed.append(signature)
        return parsed

    primary_signatures = self_signatures(primary)
    if any(sig.signature_type == _KEY_REVOCATION for sig in primary_signatures):
        return []
    keys = []
    primary_binding = _newest(
        [
            sig
            for sig in primary_signatures
            if sig.signature_type in _CERTIFICATIONS or sig.signature_type == _DIRECT_KEY
        ]
    )
    key = _signing_key(primary, primary_binding)
    if key is not None:
        keys.append(key)
    for subkey in subkeys:
        signatures = self_signatures(subkey)
        if any(sig.signature_type == _SUBKEY_REVOCATION for sig in signatures):
            continue
        binding = _newest([sig for sig in signatures if sig.signature_type == _SUBKEY_BINDING])
        key = _signing_key(subkey, binding)
        if key is not None:
            keys.append(key)
    return keys


def _keybox_blocks(keybox: bytes) -> Iterator[bytes]:
    """Yield the OpenPGP keyblock of every blob in a GnuPG keybox file."""
    offset = 0
    first = True
    while offset < len(keybox):
        if offset + 6 > len(keybox):
            raise VerificationError("truncated keybox blob")
        length = int.from_bytes(keybox[offset : offset + 4])
        kind = keybox[offset + 4]
        if length < 6 or offset + length > len(keybox):
            raise VerificationError("invalid keybox blob length")
        blob = keybox[offset : offset + length]
        if first:
            if kind != 1 or length < 12 or blob[8:12] != b"KBXf":
                raise VerificationError("keyring is not a GnuPG keybox")
            first = False
        elif kind == 2:
            if length < 16 or blob[5] != 1:
                raise VerificationError("unsupported keybox OpenPGP blob")
            start = int.from_bytes(blob[8:12])
            size = int.from_bytes(blob[12:16])
            if start < 16 or start + size > length:
                raise VerificationError("keybox keyblock lies outside its blob")
            yield blob[start : start + size]
        elif kind != 0:
            raise VerificationError("keybox holds an unsupported blob type")
        offset += length
    if first:
        raise VerificationError("keyring is empty")


def keybox_signing_keys(keybox: bytes) -> list[PublicKey]:
    """Return the unrevoked, signing-capable keys of a pinned GnuPG keybox."""
    keys: list[PublicKey] = []
    for block in _keybox_blocks(keybox):
        keys.extend(_transferable_key_signing_keys(block))
    return keys


# ── Detached signatures ───────────────────────────────────────────────────────


def _signature_matches(key: PublicKey, signature: _Signature, digest: bytes) -> bool:
    body = signature.version_body
    if key.rsa is not None and signature.algorithm in _RSA_ALGORITHMS:
        modulus, exponent = key.rsa
        value, end = read_mpi(body, signature.signature_offset + 2)
        if end != len(body) or value >= modulus:
            return False
        size = (modulus.bit_length() + 7) // 8
        digest_info = HASH_ALGORITHMS[signature.hash_algorithm][1] + digest
        padding = size - len(digest_info) - 3
        if padding < 8:
            return False
        expected = b"\x00\x01" + b"\xff" * padding + b"\x00" + digest_info
        return hmac.compare_digest(pow(value, exponent, modulus).to_bytes(size, "big"), expected)
    if key.ed25519 is not None and signature.algorithm == _EDDSA_LEGACY:
        r, offset = read_mpi(body, signature.signature_offset + 2)
        s, end = read_mpi(body, offset)
        if end != len(body) or r.bit_length() > 256 or s.bit_length() > 256:
            return False
        return ed25519_verify(key.ed25519, digest, r.to_bytes(32, "big") + s.to_bytes(32, "big"))
    return False


def verify_detached_with_keys(
    subject: bytes, detached_signature: bytes, keys: Sequence[PublicKey], *, now: int
) -> PublicKey:
    """Verify one v4 binary-document signature; return the key that made it."""
    found = list(packets(dearmor(detached_signature)))
    if len(found) != 1 or found[0][0] != SIGNATURE_TAG:
        raise VerificationError("expected one OpenPGP signature packet")
    signature = _parse_signature(found[0][1])
    if signature.signature_type != _BINARY_DOCUMENT:
        raise VerificationError("signature is not a binary-document signature")
    if signature.hash_algorithm not in HASH_ALGORITHMS:
        raise VerificationError("unsupported OpenPGP signature hash")
    if signature.algorithm not in _RSA_ALGORITHMS | {_EDDSA_LEGACY}:
        raise VerificationError("unsupported OpenPGP signature algorithm")
    if signature.unknown_critical:
        raise VerificationError("signature has an unsupported critical subpacket")
    if signature.created is None:
        raise VerificationError("signature has no creation time")
    if signature.expires_after and signature.created + signature.expires_after <= now:
        raise VerificationError("signature has expired")

    body = signature.version_body
    signed_header = body[: signature.hashed_end]
    trailer = b"\x04\xff" + len(signed_header).to_bytes(4, "big")
    digest = HASH_ALGORITHMS[signature.hash_algorithm][0](
        subject + signed_header + trailer
    ).digest()
    if digest[:2] != body[signature.signature_offset : signature.signature_offset + 2]:
        raise VerificationError("OpenPGP signature digest prefix does not match")

    candidates = [key for key in keys if not signature.issuers or key.key_id in signature.issuers]
    if not candidates:
        raise VerificationError("signature was made by a key outside the pinned keyring")
    for key in candidates:
        if signature.created < key.created:
            continue
        if _signature_matches(key, signature, digest):
            return key
    raise VerificationError("OpenPGP signature is invalid")

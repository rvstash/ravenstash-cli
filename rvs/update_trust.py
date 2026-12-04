"""Minimal verification for Ravenstash's pinned OpenPGP release key.

The release key is an RSA v4 OpenPGP key and release metadata uses detached
binary-document signatures.  Keeping this verifier deliberately narrow gives
portable and Windows builds the same trust root without requiring a system
``gpg`` installation.  Unsupported packet, key, signature, or hash algorithms
fail closed.
"""

import hmac
from dataclasses import dataclass
from importlib.resources import files

from .identity import SIGNING_KEY_NAME
from .openpgp import HASH_ALGORITHMS, VerificationError, dearmor, packets, read_mpi, v4_fingerprint


__all__ = ["SIGNING_KEY_FINGERPRINT", "VerificationError", "verify_detached"]

SIGNING_KEY_FINGERPRINT = "3B7C20FC370D1A7C813DF3A2E9679F951AD8BAA0"


@dataclass(frozen=True)
class _RSAKey:
    exponent: int
    modulus: int

    @property
    def key_size(self) -> int:
        return self.modulus.bit_length()


def _release_key() -> _RSAKey:
    armored = files("rvs.resources").joinpath(SIGNING_KEY_NAME).read_bytes()
    found = list(packets(dearmor(armored)))
    try:
        body = next(body for tag, body in found if tag == 6)
    except StopIteration as exc:
        raise VerificationError("release key has no public-key packet") from exc
    if len(body) < 6 or body[0] != 4 or body[5] not in {1, 3}:
        raise VerificationError("release key is not a supported RSA v4 key")
    fingerprint = v4_fingerprint(body).hex().upper()
    if fingerprint != SIGNING_KEY_FINGERPRINT:
        raise VerificationError("release key fingerprint does not match the pinned identity")
    modulus, offset = read_mpi(body, 6)
    exponent, _offset = read_mpi(body, offset)
    return _RSAKey(exponent, modulus)


def verify_detached(subject: bytes, detached_signature: bytes) -> None:
    """Verify one detached binary-document signature from the release key."""

    found = list(packets(dearmor(detached_signature)))
    if len(found) != 1 or found[0][0] != 2:
        raise VerificationError("expected one OpenPGP signature packet")
    body = found[0][1]
    if len(body) < 12 or body[0] != 4 or body[1] != 0 or body[2] not in {1, 3}:
        raise VerificationError("unsupported OpenPGP release signature")
    hash_algorithm = HASH_ALGORITHMS.get(body[3])
    if hash_algorithm is None:
        raise VerificationError("unsupported OpenPGP signature hash")
    hashed_length = int.from_bytes(body[4:6])
    hashed_end = 6 + hashed_length
    if hashed_end + 4 > len(body):
        raise VerificationError("truncated OpenPGP signature metadata")
    unhashed_length = int.from_bytes(body[hashed_end : hashed_end + 2])
    digest_prefix_offset = hashed_end + 2 + unhashed_length
    signature_offset = digest_prefix_offset + 2
    if signature_offset > len(body):
        raise VerificationError("truncated OpenPGP signature")
    signed_header = body[:hashed_end]
    trailer = b"\x04\xff" + len(signed_header).to_bytes(4, "big")
    hash_constructor, digest_info_prefix = hash_algorithm
    digest = hash_constructor(subject + signed_header + trailer).digest()
    if digest[:2] != body[digest_prefix_offset:signature_offset]:
        raise VerificationError("OpenPGP signature digest prefix does not match")
    signature_integer, end = read_mpi(body, signature_offset)
    if end != len(body):
        raise VerificationError("unexpected data after OpenPGP signature")
    key = _release_key()
    size = (key.key_size + 7) // 8
    if signature_integer >= key.modulus:
        raise VerificationError("OpenPGP release signature is invalid")
    encoded = pow(signature_integer, key.exponent, key.modulus).to_bytes(size, "big")
    digest_info = digest_info_prefix + digest
    padding_size = size - len(digest_info) - 3
    if padding_size < 8:
        raise VerificationError("OpenPGP release key is too small for its signature hash")
    expected = b"\x00\x01" + (b"\xff" * padding_size) + b"\x00" + digest_info
    if not hmac.compare_digest(encoded, expected):
        raise VerificationError("OpenPGP release signature is invalid")

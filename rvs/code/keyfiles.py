"""Reading and checking public key files: `rvs ssh-key add`, `rvs gpg-key add`, and deploy keys.

A private key never leaves the machine: input that holds one is refused before
any request, with a hint to pass the public key instead.
"""

import base64
import codecs
import hashlib
import re
import socket
from dataclasses import dataclass
from pathlib import Path

import typer

from .cli import stdin_is_terminal
from .errors import UsageError


PRIVATE_KEY_REFUSED = "PrivateKeyRefused"
INVALID_SSH_PUBLIC_KEY = "InvalidSshPublicKey"
INVALID_GPG_KEY = "InvalidGpgKey"
TITLE_MAX_LENGTH = 100

# PEM and OpenSSH private keys: "-----BEGIN [<kind> ]PRIVATE KEY-----".
_PEM_PRIVATE_KEY = re.compile(r"-{5}BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-{5}")
_PUTTY_PRIVATE_KEY = re.compile(r"^PuTTY-User-Key-File-\d+:", re.MULTILINE)
_PGP_PRIVATE_KEY = re.compile(r"-{5}BEGIN PGP PRIVATE KEY BLOCK-{5}")
_PGP_PUBLIC_KEY = re.compile(r"-{5}BEGIN PGP PUBLIC KEY BLOCK-{5}")
_SSH_PUBLIC_KEY = re.compile(
    r"(?P<type>[A-Za-z0-9][A-Za-z0-9@._+-]*)\s+(?P<blob>[A-Za-z0-9+/]+={0,2})(?:\s+(?P<comment>.*))?"
)


def read_key_input(source: str | None, *, what: str) -> bytes:
    """Read a key from a file, or from stdin for ``-`` (or nothing, when stdin is piped)."""
    if source is None or source == "-":
        if source is None and stdin_is_terminal():
            raise UsageError(
                f"Pass the {what} file, or - to read it from stdin.",
            )
        return typer.get_binary_stream("stdin").read()
    try:
        return Path(source).expanduser().read_bytes()
    except OSError as exc:
        raise UsageError(
            f"Could not read {source}: {exc.strerror or exc}.", code="FileNotReadable"
        ) from exc


def _text(data: bytes, *, refusal: UsageError) -> str:
    """Decode a key file as UTF-8, or as UTF-16 with a byte order mark; refuse binary data.

    Windows PowerShell 5.1 writes UTF-16 when it redirects output to a file.
    """
    try:
        if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
            text = data.decode("utf-16")
        else:
            text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise refusal from None
    if "\0" in text:
        raise refusal
    return text


def _private_key_refusal(hint: str) -> UsageError:
    return UsageError(
        "This is a private key; it was not sent.", code=PRIVATE_KEY_REFUSED, hint=hint
    )


@dataclass(frozen=True)
class SshPublicKey:
    line: str
    key_type: str
    comment: str | None
    fingerprint: str


def ssh_fingerprint(blob: bytes) -> str:
    """The SHA-256 fingerprint of a public key blob, as `ssh-keygen -l` prints it."""
    digest = hashlib.sha256(blob).digest()
    return "SHA256:" + base64.b64encode(digest).decode().rstrip("=")


def parse_ssh_public_key(data: bytes) -> SshPublicKey:
    """Check one OpenSSH public key line, refusing private keys without sending them."""
    pub_hint = "Pass the public key: the .pub file next to it, such as ~/.ssh/id_ed25519.pub."
    invalid = UsageError(
        "This is not an OpenSSH public key (`<type> <base64> [comment]`, as in a .pub file).",
        code=INVALID_SSH_PUBLIC_KEY,
        hint=pub_hint,
    )
    text = _text(data, refusal=invalid)
    if _PEM_PRIVATE_KEY.search(text) or _PUTTY_PRIVATE_KEY.search(text):
        raise _private_key_refusal(pub_hint)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if len(lines) != 1:
        if len(lines) > 1:
            raise UsageError(
                "Pass one public key: the input has more than one line.",
                code=INVALID_SSH_PUBLIC_KEY,
                hint=pub_hint,
            )
        raise invalid
    match = _SSH_PUBLIC_KEY.fullmatch(lines[0])
    if match is None:
        raise invalid
    try:
        blob = base64.b64decode(match["blob"], validate=True)
    except ValueError:
        raise invalid from None
    comment = (match["comment"] or "").strip() or None
    return SshPublicKey(lines[0], match["type"], comment, ssh_fingerprint(blob))


def default_title(comment: str | None, fallback: str | None = None) -> str:
    """The key comment, else *fallback*, else this computer's host name, cut to the server's length."""
    title = comment or fallback or socket.gethostname() or "SSH key"
    return title[:TITLE_MAX_LENGTH]


def armored_gpg_public_key(data: bytes) -> str:
    """Check an armored GPG public key block, refusing secret keys without sending them.

    Line endings become ``\\n``: a key saved on Windows is sent as one saved elsewhere.
    """
    hint = "Pass the armored public key, as `gpg --armor --export KEY-ID` prints it."
    invalid = UsageError(
        "This is not an armored GPG public key block.", code=INVALID_GPG_KEY, hint=hint
    )
    text = _text(data, refusal=invalid).replace("\r\n", "\n").replace("\r", "\n")
    if _PGP_PRIVATE_KEY.search(text):
        raise _private_key_refusal(hint)
    if not _PGP_PUBLIC_KEY.search(text):
        raise invalid
    return text

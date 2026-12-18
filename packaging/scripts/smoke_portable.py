"""Smoke-test a native portable bundle without network credentials."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from release_identity import ASSET_STEM, COMMAND, EXECUTABLES


ROOT = Path(__file__).resolve().parents[2]
COMMANDS = EXECUTABLES


def _cli_identity():
    """The names the bundled CLI runs with, which must be this build's channel."""
    sys.path.insert(0, str(ROOT))
    from rvs import identity

    if identity.EXECUTABLES != COMMANDS:
        raise SystemExit(
            "rvs/identity.py and packaging/identity.env name different executables: "
            f"{identity.EXECUTABLES} and {COMMANDS}"
        )
    return identity


def _reported_version(executable: Path, environment: dict[str, str]) -> str:
    result = subprocess.run(
        [str(executable), "--version"],
        check=True,
        env=environment,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _verify_update_archive(
    archive: Path,
    scratch: Path,
    version: str,
    target: str,
    suffix: str,
    environment: dict[str, str],
    product_name: str,
) -> None:
    """Unpack the release archive exactly as `rvs update --apply` does."""
    from rvs.portable_update import UpdateError, extract_release

    if not archive.is_file():
        raise SystemExit(f"missing release archive: {archive}")
    # A just-run Windows executable can stay locked briefly; leftovers are build output.
    with tempfile.TemporaryDirectory(
        prefix="smoke-update-", dir=scratch, ignore_cleanup_errors=True
    ) as work:
        try:
            extracted = extract_release(archive, Path(work) / "extracted", version, target)
        except UpdateError as exc:
            raise SystemExit(f"rvs update would reject {archive.name}: {exc}") from exc
        for name in COMMANDS:
            path = extracted / f"{name}{suffix}"
            if path.is_symlink() or not path.is_file():
                raise SystemExit(f"the updater did not unpack a regular executable: {path.name}")
        reported = _reported_version(extracted / f"{COMMAND}{suffix}", environment)
        if reported != f"{product_name} {version}":
            raise SystemExit(f"unpacked archive version mismatch: {reported}")
    print(f"rvs update accepts {archive.name}")


def main() -> None:
    identity = _cli_identity()
    bundle = Path(sys.argv[1]).resolve()
    named = re.fullmatch(
        rf"{re.escape(ASSET_STEM)}-v(?P<version>.+)-"
        r"(?P<target>(?:linux(?:-musl)?|macos|windows)-(?:amd64|arm64))",
        bundle.name,
    )
    if named is None:
        raise SystemExit(f"unexpected bundle directory name: {bundle.name}")
    suffix = ".exe" if os.name == "nt" else ""
    for name in COMMANDS:
        path = bundle / f"{name}{suffix}"
        if not path.is_file():
            raise SystemExit(f"missing executable: {path}")
    environment = os.environ.copy()
    environment.pop("RVS_TOKEN", None)
    temporary_home = bundle.parent / "smoke-home"
    temporary_home.mkdir(mode=0o700, exist_ok=True)
    environment[identity.HOME_ENVIRONMENT] = str(temporary_home / identity.HOME_DIRECTORY)
    version = _reported_version(bundle / f"{COMMAND}{suffix}", environment)
    if version != f"{identity.PRODUCT_NAME} {named.group('version')}":
        raise SystemExit(f"bundle version mismatch: {version}")
    print(version)
    # Every alias of the launcher answers as the launcher; credential helpers
    # speak their own protocol and are checked by name above.
    for name in COMMANDS[1:]:
        if "-credential-" in name:
            continue
        alias = _reported_version(bundle / f"{name}{suffix}", environment)
        if alias != version:
            raise SystemExit(f"{name} reports {alias}, not {version}")
    subprocess.run(
        [str(bundle / f"{COMMAND}{suffix}"), "--help"],
        check=True,
        env=environment,
        stdout=subprocess.DEVNULL,
    )
    status = subprocess.run(
        [str(bundle / f"{COMMAND}{suffix}"), "auth", "status"],
        check=False,
        env=environment,
        stdout=subprocess.DEVNULL,
    )
    if status.returncode != 1:
        raise SystemExit(f"unexpected unauthenticated status exit code: {status.returncode}")
    # The Git credential helper answers nothing for a host that is not a Ravenstash Git host.
    helper = subprocess.run(
        [str(bundle / f"{identity.GIT_CREDENTIAL_HELPER}{suffix}"), "get"],
        input="protocol=https\nhost=example.com\n\n",
        check=False,
        env=environment,
        capture_output=True,
        text=True,
    )
    if (helper.returncode, helper.stdout) != (0, ""):
        raise SystemExit(f"unexpected Git credential helper answer: {helper.returncode}")
    archive_suffix = ".zip" if named.group("target").startswith("windows-") else ".tar.gz"
    archive = (
        Path(sys.argv[2]).resolve()
        if len(sys.argv) > 2
        else ROOT / "dist" / "release" / f"{bundle.name}{archive_suffix}"
    )
    _verify_update_archive(
        archive,
        bundle.parent,
        named.group("version"),
        named.group("target"),
        suffix,
        environment,
        identity.PRODUCT_NAME,
    )


if __name__ == "__main__":
    main()

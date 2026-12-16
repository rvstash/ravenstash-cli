"""Certify that a signed-in session survives an upgrade from the latest stable release.

It installs the previous release with its public installer, signs in through a
loopback stand-in for the sign-in API (``fake_device_api``), and upgrades the
same installation, either to a frozen bundle built from this checkout or to a
published release candidate through ``rvs update``. The upgraded ``rvs`` must
then read, refresh, move, and remove that session without help.

On macOS the session is in the login Keychain. A Keychain item trusts the
application that created it, so a different application must ask the user for
access; nobody can answer on a runner, so that request shows up here as a
command that fails or never finishes. The trusted applications of the item
are printed before and after the upgrade to show why.

The Keychain identifies an unsigned application by the code directory hash of
its executable. The frozen ``rvs`` executable is the PyInstaller bootloader,
and the Python code lives beside it, so a release that changes only Python code
keeps the same executable: macOS then trusts the upgraded build at once, and
the certification expects that instead of the request for access.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from fake_device_api import FakeDeviceApi
from release_identity import ASSET_STEM, IDENTITY


REPOSITORY = IDENTITY["RAVENSTASH_CLI_REPOSITORY"]
INSTALLER_ASSET = f"{ASSET_STEM}-install.sh"
STEP_TIMEOUT_SECONDS = 90
# Short enough that the first authenticated call after the upgrade refreshes.
ACCESS_SECONDS = 10


class Session:
    def __init__(self, root: Path, profile: str) -> None:
        self.root = root
        self.profile = profile
        self.install_root = root / "install"
        self.bin_directory = root / "bin"
        self.rvs = self.bin_directory / "rvs"
        self.environment = os.environ.copy()
        for name in ("RVS_TOKEN", "RVS_PROFILE", "RVS_CREDENTIAL_STORE"):
            self.environment.pop(name, None)
        self.environment.update(
            {
                "RVS_HOME": str(root / "rvs-home"),
                "RVS_INSTALL_METHOD": "portable",
                "RVS_INSTALL_ROOT": str(self.install_root),
                "RVS_INSTALL_BIN_DIR": str(self.bin_directory),
                "PATH": f"{self.bin_directory}{os.pathsep}{os.environ.get('PATH', '')}",
            }
        )
        self.results: list[tuple[str, bool, str]] = []

    def run(self, *arguments: str, timeout: int = STEP_TIMEOUT_SECONDS) -> tuple[int | None, str]:
        """Run a command; return its exit code (None when it never finished) and output."""
        try:
            completed = subprocess.run(
                list(arguments),
                env=self.environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            output = "".join(
                part.decode(errors="replace") if isinstance(part, bytes) else (part or "")
                for part in (exc.stdout, exc.stderr)
            )
            return None, output
        return completed.returncode, f"{completed.stdout}{completed.stderr}"

    def rvs_command(self, *arguments: str) -> tuple[int | None, str]:
        return self.run(str(self.rvs), *arguments)

    def check(self, name: str, ok: bool, detail: str) -> bool:
        self.results.append((name, ok, detail))
        print(f"{'PASS' if ok else 'FAIL'} {name}: {detail}", flush=True)
        return ok

    def status_values(self) -> tuple[int | None, dict[str, str], str]:
        code, output = self.rvs_command("--json", "auth", "status", "--profile", self.profile)
        values: dict[str, str] = {}
        for line in output.splitlines():
            try:
                payload = json.loads(line)
            except ValueError:
                continue
            if isinstance(payload, dict) and isinstance(payload.get("values"), dict):
                values = payload["values"]
        return code, values, output


def _describe(code: int | None, output: str) -> str:
    if code is None:
        return (
            f"no answer within {STEP_TIMEOUT_SECONDS} s (on macOS: the Keychain is asking "
            f"for access)\n{output.strip()}"
        )
    return f"exit {code}\n{output.strip()}"


def _install_previous(session: Session, version: str) -> None:
    url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/{INSTALLER_ASSET}"
    installer = session.root / INSTALLER_ASSET
    with urllib.request.urlopen(url, timeout=60) as response:
        installer.write_bytes(response.read())
    code, output = session.run("bash", str(installer), timeout=600)
    if code != 0:
        raise SystemExit(f"installing rvs {version} failed: {_describe(code, output)}")


def _version(session: Session) -> str:
    code, output = session.rvs_command("--version")
    match = re.search(r"(\d+\.\d+\.\d+\S*)", output)
    if code != 0 or match is None:
        raise SystemExit(f"rvs --version failed: {_describe(code, output)}")
    return match.group(1)


def _keychain_entries(profile: str) -> str:
    """Return the Keychain records of the profile's session, with their access lists."""
    if sys.platform != "darwin":
        return "(not macOS)"
    completed = subprocess.run(
        ["security", "dump-keychain", "-a"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    records = re.split(r"\n(?=keychain: )", completed.stdout)
    accounts = {f'"acct"<blob>="{profile}"', f'"acct"<blob>="{profile}:refresh"'}
    selected = [
        record
        for record in records
        if '"svce"<blob>="rvs"' in record and any(account in record for account in accounts)
    ]
    return "\n".join(selected) if selected else f"(no Keychain record for {profile})"


def _code_directory_hash(executable: Path) -> str | None:
    """The hash the Keychain trusts an unsigned application by, if ``codesign`` reports one."""
    if shutil.which("codesign") is None:
        return None
    result = subprocess.run(
        ["codesign", "--display", "--verbose=3", str(executable)],
        capture_output=True,
        text=True,
        check=False,
        timeout=STEP_TIMEOUT_SECONDS,
    )
    match = re.search(r"^CDHash=([0-9a-f]+)$", result.stdout + result.stderr, re.MULTILINE)
    return match.group(1) if match else None


def _upgrade_to_bundle(session: Session, bundle: Path) -> None:
    version_code, version_output = session.run(str(bundle / "rvs"), "--version")
    match = re.search(r"(\d+\.\d+\.\d+\S*)", version_output)
    if version_code != 0 or match is None:
        raise SystemExit(f"the bundle does not run: {_describe(version_code, version_output)}")
    target = session.install_root / match.group(1)
    if target.exists():
        # The previous release has the same version as this checkout.
        target = session.install_root / f"{match.group(1)}+certification"
    # The installer's layout: one directory per version and a ``current`` link.
    shutil.copytree(bundle, target, symlinks=True)
    current = session.install_root / "current"
    staged = session.install_root / ".current-certification"
    staged.unlink(missing_ok=True)
    staged.symlink_to(target.name)
    staged.replace(current)


def _upgrade_to_candidate(session: Session, candidate: str) -> None:
    code, output = session.rvs_command("update", "--candidate", candidate, "--apply", "--yes")
    if code != 0:
        raise SystemExit(f"rvs update --candidate {candidate} failed: {_describe(code, output)}")


def _sign_in(session: Session, api: FakeDeviceApi, version: str) -> bool:
    code, output = session.rvs_command(
        "auth", "login", "--profile", session.profile, "--api-url", api.url,
        "--no-browser", "--credential-store", "keyring",
    )  # fmt: skip
    return session.check(f"sign in with rvs {version}", code == 0, _describe(code, output))


def certify(
    previous: str, bundle: Path | None, candidate: str | None, *, expect_approval: bool
) -> list[tuple[str, bool, str]]:
    with tempfile.TemporaryDirectory(prefix="rvs-upgrade-") as directory:
        session = Session(Path(directory), f"upgrade-{secrets.token_hex(4)}")
        _install_previous(session, previous)
        installed = _version(session)
        session.check("install previous release", installed == previous, f"rvs {installed}")

        with FakeDeviceApi(access_seconds=ACCESS_SECONDS) as api:
            if not _sign_in(session, api, installed):
                return session.results
            code, values, output = session.status_values()
            session.check(
                f"rvs {installed} reads its own session",
                code == 0 and values.get("Authenticated") == "yes",
                _describe(code, output),
            )
            print(f"Keychain before the upgrade:\n{_keychain_entries(session.profile)}", flush=True)
            previous_hash = _code_directory_hash(session.install_root / installed / "rvs")

            if candidate is not None:
                _upgrade_to_candidate(session, candidate)
            else:
                assert bundle is not None
                _upgrade_to_bundle(session, bundle)
            upgraded = _version(session)
            session.check("upgrade", upgraded != installed, f"rvs {installed} -> {upgraded}")
            upgraded_hash = _code_directory_hash(session.install_root / "current" / "rvs")
            if expect_approval and previous_hash is not None and previous_hash == upgraded_hash:
                print(
                    f"rvs {upgraded} has the same executable as rvs {installed} "
                    f"(CDHash {upgraded_hash}): the Keychain trusts it without asking.",
                    flush=True,
                )
                expect_approval = False

            code, values, output = session.status_values()
            if expect_approval:
                # The Keychain entries trust only the build that wrote them: without a
                # terminal, rvs must stop at once instead of waiting for a dialog.
                # whoami prints the error itself, which status does not.
                whoami_code, whoami_output = session.rvs_command(
                    "auth", "whoami", "--profile", session.profile
                )
                session.check(
                    "without a terminal, the upgraded rvs stops at once for Keychain approval",
                    code == 69
                    and values.get("session_state") == "store_locked"
                    and "Always Allow" in output,
                    f"{_describe(code, output)}\nwhoami: {_describe(whoami_code, whoami_output)}",
                )
                # Remove that session with the build its entries trust, then go on with
                # a session the upgraded build writes itself.
                session.run(
                    str(session.install_root / installed / "rvs"),
                    "auth", "logout", "--profile", session.profile,
                    timeout=60,
                )  # fmt: skip
                session.profile = f"upgraded-{secrets.token_hex(4)}"
                if not _sign_in(session, api, upgraded):
                    return session.results
                code, values, output = session.status_values()
            session.check(
                "upgraded rvs reads the session",
                code == 0 and values.get("session_state") == "ready",
                _describe(code, output),
            )
            requests_before = len(api.requests)
            # The access token has expired by now, so this refresh rewrites both entries.
            time.sleep(ACCESS_SECONDS + 1)
            code, output = session.rvs_command("auth", "whoami", "--profile", session.profile)
            refreshed = any(
                request.startswith("POST /v0/platform/auth/device/refresh")
                for request in api.requests[requests_before:]
            )
            session.check(
                "upgraded rvs refreshes and rewrites the session",
                code == 0 and refreshed and "certification" in output,
                f"refreshed: {refreshed}; {_describe(code, output)}",
            )
            print(f"Keychain after the refresh:\n{_keychain_entries(session.profile)}", flush=True)
            for store in ("file", "keyring"):
                code, output = session.rvs_command(
                    "auth", "storage", "set", store, "--profile", session.profile
                )
                session.check(f"move the session to {store}", code == 0, _describe(code, output))
            code, output = session.rvs_command("auth", "logout", "--profile", session.profile)
            session.check("sign out", code == 0, _describe(code, output))
            code, values, output = session.status_values()
            session.check(
                "nothing is left after signing out",
                values.get("session_state") == "signed_out",
                _describe(code, output),
            )
        return session.results


def _summary(previous: str, target: str, results: list[tuple[str, bool, str]]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = [
        f"## Signed-in upgrade from {previous} to {target}",
        "",
        "| Check | Result |",
        "|---|---|",
    ]
    lines += [f"| {name} | {'pass' if ok else 'FAIL'} |" for name, ok, _detail in results]
    with Path(path).open("a", encoding="utf-8") as summary:
        summary.write("\n".join(lines) + "\n\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--previous", required=True, help="Stable version to upgrade from.")
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("--bundle", type=Path, help="Frozen bundle directory to upgrade to.")
    target.add_argument("--candidate", help="Published release candidate to update to.")
    parser.add_argument(
        "--expect-keychain-approval",
        action="store_true",
        help="Expect macOS to ask before the upgraded build reads entries the old one wrote.",
    )
    args = parser.parse_args()
    results = certify(
        args.previous, args.bundle, args.candidate, expect_approval=args.expect_keychain_approval
    )
    _summary(args.previous, args.candidate or "this build", results)
    failed = [name for name, ok, _detail in results if not ok]
    if failed:
        raise SystemExit(f"failed: {', '.join(failed)}")


if __name__ == "__main__":
    main()

"""Certify credential-store selection and the credential file lock with a frozen rvs bundle."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def _doctor(executable: Path, environment: dict[str, str]) -> tuple[int, dict, str]:
    result = subprocess.run(
        [str(executable), "--json", "auth", "storage", "doctor"],
        env=environment,
        stdin=subprocess.DEVNULL,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    values: dict = {}
    for line in result.stdout.splitlines():
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        if isinstance(payload, dict) and isinstance(payload.get("values"), dict):
            values = payload["values"]
    return result.returncode, values, f"{result.stdout}\n{result.stderr}".strip()


def _environment(home: Path, store: str | None) -> dict[str, str]:
    environment = os.environ.copy()
    for name in ("RVS_TOKEN", "RVS_PROFILE", "RVS_CREDENTIAL_STORE"):
        environment.pop(name, None)
    environment["RVS_HOME"] = str(home)
    if store is not None:
        environment["RVS_CREDENTIAL_STORE"] = store
    return environment


def _certify_choice(executable: Path, expect_keyring: str, expect_choice: str) -> None:
    with tempfile.TemporaryDirectory(prefix="rvs-store-choice-") as directory:
        code, values, output = _doctor(executable, _environment(Path(directory) / ".rvs", None))
    if values.get("keyring") != expect_keyring:
        raise SystemExit(f"expected keyring {expect_keyring!r}, got {values!r}\n{output}")
    choice = values.get("automatic_choice") or "none"
    if choice != expect_choice:
        raise SystemExit(f"expected automatic choice {expect_choice!r}, got {choice!r}\n{output}")
    if expect_keyring != "locked" and code != 0:
        raise SystemExit(f"doctor failed ({code}) for the automatic choice\n{output}")
    print(f"automatic choice: {choice} (keyring {expect_keyring})")


def _certify_file_lock(executable: Path, processes: int) -> None:
    with tempfile.TemporaryDirectory(prefix="rvs-file-lock-") as directory:
        environment = _environment(Path(directory) / ".rvs", "file")
        with ThreadPoolExecutor(max_workers=processes) as pool:
            results = list(
                pool.map(lambda _index: _doctor(executable, environment), range(processes * 3))
            )
        failures = [output for code, _values, output in results if code != 0]
        if failures:
            raise SystemExit("concurrent credential-file writers failed:\n" + failures[0])
        code, values, output = _doctor(executable, environment)
        if code != 0 or not str(values.get("write_read_delete_check", "")).startswith("passed"):
            raise SystemExit(f"credential file unusable after concurrent writers\n{output}")
    print(f"credential file lock: {processes * 3} concurrent writers passed")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("bundle", type=Path)
    parser.add_argument(
        "--expect-keyring", required=True, choices=["available", "locked", "absent"]
    )
    parser.add_argument("--expect-choice", required=True, choices=["keyring", "file", "none"])
    parser.add_argument("--file-lock", action="store_true", help="Also certify the file lock.")
    arguments = parser.parse_args()

    suffix = ".exe" if os.name == "nt" else ""
    executable = arguments.bundle.resolve() / f"rvs{suffix}"
    if not executable.is_file():
        raise SystemExit(f"rvs launcher is missing: {executable}")
    _certify_choice(executable, arguments.expect_keyring, arguments.expect_choice)
    if arguments.file_lock:
        _certify_file_lock(executable, processes=8)


if __name__ == "__main__":
    main()

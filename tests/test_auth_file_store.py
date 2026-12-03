import json
import multiprocessing
import os
import stat
from typing import TYPE_CHECKING

import pytest
from rvs import config as cfg_mod
from rvs.auth import file_store


if TYPE_CHECKING:
    from pathlib import Path


pytestmark = pytest.mark.skipif(
    os.name == "nt", reason="the credential file is not used on Windows"
)

TOKEN = "rvs_ust" + "A" * 43

# Permission bits do not restrict root, which runs the musl release build in a container.
unless_root = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0, reason="root ignores permission bits"
)


@pytest.fixture
def config_dir(monkeypatch, tmp_path: Path) -> Path:
    directory = tmp_path / ".rvs"
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", directory)
    return directory


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_round_trip_rewrite_and_delete(config_dir: Path) -> None:
    file_store.set("default", "first")
    file_store.set("default:refresh", "refresh")
    file_store.set("default", "second")

    assert file_store.get("default") == "second"
    assert file_store.get("default:refresh") == "refresh"
    file_store.delete("default")
    assert file_store.get("default") is None
    assert file_store.get("default:refresh") == "refresh"


def test_files_are_private(config_dir: Path) -> None:
    file_store.set("default", "secret")

    assert _mode(config_dir) == 0o700
    assert _mode(file_store.path()) == 0o600
    assert _mode(file_store.key_path()) == 0o600


def test_stored_data_contains_no_token_text(config_dir: Path) -> None:
    file_store.set("default", TOKEN)

    for path in config_dir.iterdir():
        if path.is_file():
            content = path.read_bytes()
            assert b"rvs_" not in content
            assert TOKEN.encode() not in content


def test_delete_without_a_store_creates_nothing(config_dir: Path) -> None:
    file_store.delete("default")

    assert not config_dir.exists()


def test_missing_key_is_a_clear_error(config_dir: Path) -> None:
    file_store.set("default", "secret")
    file_store.key_path().unlink()

    with pytest.raises(file_store.FileStoreError, match=r"key file .* is missing") as raised:
        file_store.get("default")

    assert "rvs auth login" in str(raised.value)


def test_tampered_file_is_a_clear_error(config_dir: Path) -> None:
    file_store.set("default", "secret")
    payload = json.loads(file_store.path().read_text(encoding="utf-8"))
    ciphertext = bytearray(payload["ciphertext"].encode())
    ciphertext[5] = ord("A") if ciphertext[5] != ord("A") else ord("B")
    payload["ciphertext"] = ciphertext.decode()
    file_store.path().write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(file_store.FileStoreError, match="changed or truncated"):
        file_store.get("default")


def test_truncated_file_is_a_clear_error(config_dir: Path) -> None:
    file_store.set("default", "secret")
    file_store.path().write_text('{"version": 1', encoding="utf-8")

    with pytest.raises(file_store.FileStoreError, match="not valid JSON"):
        file_store.get("default")


def test_unsafe_permissions_are_refused(config_dir: Path) -> None:
    file_store.set("default", "secret")
    file_store.path().chmod(0o644)

    with pytest.raises(file_store.FileStoreError, match="unsafe permissions"):
        file_store.get("default")


def _write_legacy(config_dir: Path, credentials: dict[str, str]) -> None:
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = config_dir / "credentials.plaintext.json"
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump({"version": 1, "credentials": credentials}, stream)


def test_legacy_plaintext_file_is_converted_on_first_use(config_dir: Path) -> None:
    _write_legacy(config_dir, {"qa": TOKEN})

    assert file_store.exists()
    assert file_store.get("qa") == TOKEN
    assert not file_store.legacy_path().exists()
    assert b"rvs_" not in file_store.path().read_bytes()


def test_a_newer_legacy_file_wins_over_older_entries(config_dir: Path) -> None:
    file_store.set("qa", "old-token")
    file_store.set("other", "kept")
    _write_legacy(config_dir, {"qa": "fresh-token"})

    assert file_store.get("qa") == "fresh-token"
    assert file_store.get("other") == "kept"


@unless_root
def test_read_only_store_is_still_readable(config_dir: Path) -> None:
    file_store.set("default", "secret")
    config_dir.chmod(0o500)
    try:
        assert file_store.writable() is False
        assert file_store.get("default") == "secret"
    finally:
        config_dir.chmod(0o700)


def _rotate(directory: str, profile: str, rounds: int, barrier: object) -> None:
    from rvs import config as worker_cfg

    worker_cfg.CONFIG_DIR = __import__("pathlib").Path(directory)
    barrier.wait()  # type: ignore[attr-defined]
    for index in range(rounds):
        file_store.set(f"{profile}:refresh", f"{profile}-{index}")


def test_concurrent_refreshes_of_two_profiles_keep_both_rotated_tokens(
    config_dir: Path,
) -> None:
    file_store.set("seed", "seed")
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    rounds = 40
    workers = [
        context.Process(target=_rotate, args=(str(config_dir), profile, rounds, barrier))
        for profile in ("first", "second")
    ]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join(60)
        assert worker.exitcode == 0

    assert file_store.get("first:refresh") == f"first-{rounds - 1}"
    assert file_store.get("second:refresh") == f"second-{rounds - 1}"
    assert file_store.get("seed") == "seed"

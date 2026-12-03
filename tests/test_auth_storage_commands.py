"""`rvs auth status`, `rvs auth storage set`, logout, and exit code 69."""

import json
import os
import subprocess
import sys
from typing import TYPE_CHECKING, Any

import pytest
from rvs import cli, entrypoint, output
from rvs import config as cfg_mod
from rvs.auth import commands as auth_cmd
from rvs.auth import credentials as auth_mod
from rvs.auth import file_store, os_keyring, stores
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path


runner = CliRunner()
posix_only = pytest.mark.skipif(os.name == "nt", reason="file store and vault are POSIX-only")

# Permission bits do not restrict root, which runs the musl release build in a container.
unless_root = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0, reason="root ignores permission bits"
)
FUTURE = "2099-01-01T00:00:00+00:00"


def _isolate(monkeypatch, tmp_path: Path, store: str | None) -> Path:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir(mode=0o700)
    pinned = f'credential_store = "{store}"\n' if store else ""
    (config_dir / "config.toml").write_text(
        f"""schema_version = 2
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
{pinned}credential_type = "expiring"
expires_at = "{FUTURE}"
refresh_expires_at = "{FUTURE}"
""",
        encoding="utf-8",
    )
    (config_dir / "credential-storage-version").write_text("2\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    monkeypatch.delenv("RVS_TOKEN", raising=False)
    monkeypatch.delenv("RVS_PROFILE", raising=False)
    monkeypatch.chdir(tmp_path)
    return config_dir


@pytest.fixture
def keyring(memory_keyring: Any) -> dict[str, str]:
    return memory_keyring.values


@pytest.fixture
def json_output():
    output.set_json(True)
    yield
    output.set_json(False)


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.startswith("{")]


# ── login ─────────────────────────────────────────────────────────────────────


def test_login_with_a_locked_keyring_exits_like_a_stopped_command(
    keyring_presence, json_output, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, None)
    keyring_presence("locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: False)

    result = runner.invoke(auth_cmd.app, ["login"])

    assert result.exit_code == 69
    error = _json_lines(result.output)[-1]
    assert error["session_state"] == "store_locked"
    assert error["credential_store"] == "keyring"
    assert "Your keyring is locked" in error["message"]


# ── status ────────────────────────────────────────────────────────────────────


def test_status_reports_ready_with_session_state(
    keyring_presence, monkeypatch, tmp_path: Path, keyring: dict[str, str], json_output
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("available")
    keyring["default"] = "access"

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 0, result.output
    values = _json_lines(result.stdout)[0]["values"]
    assert values["session_state"] == "ready"
    assert values["Credential store"] == "keyring"


def test_status_of_a_locked_store_exits_69_without_reading_it(
    keyring_presence, monkeypatch, tmp_path: Path, json_output
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("locked")
    monkeypatch.setattr(auth_mod, "_kr_get", lambda _account: pytest.fail("read the store"))
    # The macOS fix names the Keychain dialog instead; this test covers the desktop keyring.
    monkeypatch.setattr(os_keyring, "is_macos", lambda: False)

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 69
    assert _json_lines(result.stdout)[0]["values"]["session_state"] == "store_locked"
    assert "Unlock your keyring" in result.stderr


def test_status_of_a_signed_out_profile_exits_one(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, None)

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 1
    assert "signed_out" in result.output


@posix_only
def test_status_of_a_file_session_says_it_is_obfuscation(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "file")
    file_store.set("default", "access")

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "it is not encryption" in " ".join(result.output.split())


def test_status_of_a_pass_session_recommends_moving_it(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "pass")
    monkeypatch.setattr(
        stores, "pass_status", lambda: stores.StoreStatus("pass", True, "pass", "ready", "")
    )
    monkeypatch.setattr(stores, "pass_get", lambda account: "access")

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "rvs auth storage set keyring" in " ".join(result.stderr.split())


# ── storage set ───────────────────────────────────────────────────────────────


@posix_only
def test_storage_set_moves_the_current_profile(
    monkeypatch, tmp_path: Path, keyring: dict[str, str]
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring.update({"default": "access", "default:refresh": "refresh"})

    result = runner.invoke(auth_cmd.app, ["storage", "set", "file"])

    assert result.exit_code == 0, result.output
    assert "Moved the session of profile 'default' from 'keyring' to 'file'" in result.output
    assert keyring == {}
    assert file_store.get("default:refresh") == "refresh"
    assert cfg_mod.load().profiles["default"].credential_store == "file"
    assert cfg_mod.load().credential_store == "auto"


@posix_only
def test_storage_set_default_changes_only_future_logins(
    monkeypatch, tmp_path: Path, keyring: dict[str, str]
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring["default"] = "access"

    result = runner.invoke(auth_cmd.app, ["storage", "set", "vault", "--default"])

    assert result.exit_code == 0, result.output
    cfg = cfg_mod.load()
    assert cfg.credential_store == "vault"
    assert cfg.profiles["default"].credential_store == "keyring"
    assert keyring == {"default": "access"}


def test_storage_set_refuses_a_missing_keyring(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, "file")
    keyring_presence("absent")

    result = runner.invoke(auth_cmd.app, ["storage", "set", "keyring"])

    assert result.exit_code == 1
    assert "No OS keyring is available" in result.stderr
    assert cfg_mod.load().profiles["default"].credential_store == "file"


@posix_only
def test_storage_set_vault_without_terminal_names_the_command(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "file")
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: False)

    result = runner.invoke(auth_cmd.app, ["storage", "set", "vault"])

    assert result.exit_code == 69
    assert "rvs auth storage unlock" in result.stderr
    assert "rvs auth storage set vault" in result.stderr


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["storage", "set", "auto"], "Credential store must be"),
        (["storage", "set", "pass"], "deprecated"),
    ],
)
def test_storage_set_refuses_invalid_targets(
    monkeypatch, tmp_path: Path, arguments: list[str], message: str
) -> None:
    _isolate(monkeypatch, tmp_path, "file")

    result = runner.invoke(auth_cmd.app, arguments)

    assert result.exit_code == 1
    assert message in result.stderr


# ── logout ────────────────────────────────────────────────────────────────────


def test_logout_from_a_locked_store_stops_and_keeps_the_session(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("locked")

    result = runner.invoke(auth_cmd.app, ["logout"])

    assert result.exit_code == 69
    assert cfg_mod.load().profiles["default"].credential_type == "expiring"


# ── entry point ───────────────────────────────────────────────────────────────


def test_store_state_errors_exit_69_with_the_state_in_json(monkeypatch, capsys) -> None:
    def locked_app() -> None:
        raise auth_mod.StoreStateError(
            auth_mod.STORE_LOCKED, "vault", "The rvs vault is locked", "Run the unlock."
        )

    monkeypatch.setattr(sys, "argv", ["rvs", "pip", "install", "x"])
    monkeypatch.setattr(cli, "app", locked_app)
    output.set_json(True)
    try:
        with pytest.raises(SystemExit) as raised:
            entrypoint.main()
    finally:
        output.set_json(False)

    assert raised.value.code == 69
    error = json.loads(capsys.readouterr().err)
    assert error["session_state"] == "store_locked"
    assert error["credential_store"] == "vault"


@pytest.mark.parametrize(
    "arguments",
    [
        ["auth", "status"],
        ["auth", "storage", "doctor"],
        ["auth", "storage", "set", "vault"],
        ["auth", "storage", "unlock"],
        ["auth", "login", "--credential-store", "vault"],
        ["auth", "logout"],
    ],
)
def test_commands_without_a_terminal_never_wait_for_input(
    tmp_path: Path, arguments: list[str]
) -> None:
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in {"RVS_TOKEN", "RVS_PROFILE", "RVS_CREDENTIAL_STORE"}
    }
    environment["RVS_HOME"] = str(tmp_path / ".rvs")
    environment.pop("DBUS_SESSION_BUS_ADDRESS", None)

    completed = subprocess.run(
        [sys.executable, "-m", "rvs.entrypoint", *arguments],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        env=environment,
        timeout=60,
        check=False,
    )

    assert "Traceback" not in completed.stderr
    assert completed.returncode in {0, 1, 69}


# ── doctor and vault commands ─────────────────────────────────────────────────


def test_doctor_reports_a_locked_store_with_exit_69(
    keyring_presence, monkeypatch, tmp_path: Path, json_output
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("locked")
    monkeypatch.setattr(
        auth_cmd.auth_mod, "preflight_store", lambda store: pytest.fail("probed a locked store")
    )

    result = runner.invoke(auth_cmd.app, ["storage", "doctor"])

    assert result.exit_code == 69
    lines = _json_lines(result.stdout)
    assert {item["store"] for item in lines[0]["items"]} == {"keyring", "file", "vault", "pass"}
    assert lines[1]["values"]["session_state"] == "store_locked"
    assert lines[1]["values"]["credential_store"] == "keyring"


@posix_only
def test_doctor_checks_the_store_a_new_login_would_use(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, None)
    checked: list[str] = []
    monkeypatch.setattr(auth_cmd.auth_mod, "preflight_store", checked.append)

    result = runner.invoke(auth_cmd.app, ["storage", "doctor"])

    assert result.exit_code == 0, result.output
    assert checked == ["file"]
    assert "file (no OS keyring here)" in result.output


@posix_only
def test_deprecated_setup_points_to_storage_set(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, None)
    monkeypatch.setattr(auth_cmd.auth_mod, "preflight_store", lambda store: None)

    result = runner.invoke(
        auth_cmd.app, ["storage", "setup", "--store", "plaintext", "--allow-insecure-storage"]
    )

    assert result.exit_code == 0, result.output
    assert "deprecated" in result.stderr
    assert "Credential storage is ready using 'file'" in result.output


@posix_only
def test_vault_unlock_without_terminal_exits_69(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "vault")
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: False)

    result = runner.invoke(auth_cmd.app, ["storage", "unlock"])

    assert result.exit_code == 69
    assert "needs a terminal" in result.stderr


@posix_only
def test_logout_all_continues_past_a_locked_store(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, "vault")
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: False)
    monkeypatch.setattr(auth_cmd, "_revoke_server_session", lambda profile: None)
    monkeypatch.setattr(stores, "vault_delete", lambda account: None)

    result = runner.invoke(auth_cmd.app, ["logout", "--all"])

    assert result.exit_code == 0, result.output
    assert "may stay in the store" in " ".join(result.stderr.split())


# ── review follow-ups ─────────────────────────────────────────────────────────


def test_status_in_a_terminal_reads_a_locked_store(
    monkeypatch, tmp_path: Path, keyring: dict[str, str], keyring_presence
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    keyring["default"] = "access"

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 0, result.output
    assert "ready" in result.output


def test_logout_in_a_terminal_unlocks_instead_of_stopping(
    monkeypatch, tmp_path: Path, keyring: dict[str, str], keyring_presence
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setattr(auth_cmd, "_revoke_server_session", lambda profile: None)
    keyring.update({"default": "access", "default:refresh": "refresh"})

    result = runner.invoke(auth_cmd.app, ["logout"])

    assert result.exit_code == 0, result.output
    assert keyring == {}


def test_status_reports_the_fix_of_the_error_it_hit(
    monkeypatch, tmp_path: Path, keyring_presence
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    keyring_presence("available")

    def read_only(profile: str) -> str:
        raise auth_mod.StoreStateError(
            auth_mod.STORE_READ_ONLY, "keyring", "cannot write", "Make the keyring writable."
        )

    monkeypatch.setattr(auth_cmd.auth_mod, "get_token", read_only)

    result = runner.invoke(auth_cmd.app, ["status"])

    assert result.exit_code == 69
    assert "store_read_only" in result.output
    assert "Make the keyring writable." in result.stderr


@unless_root
@posix_only
def test_status_of_a_read_only_file_session_still_reads_it(monkeypatch, tmp_path: Path) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, "file")
    file_store.set("default", "access")
    config_dir.chmod(0o500)
    try:
        result = runner.invoke(auth_cmd.app, ["status"])
    finally:
        config_dir.chmod(0o700)

    assert result.exit_code == 69
    assert "Authenticated                 yes" in result.output
    assert "store_read_only" in result.output


def test_rename_removes_the_old_session_from_its_store(
    monkeypatch, tmp_path: Path, keyring: dict[str, str]
) -> None:
    _isolate(monkeypatch, tmp_path, "keyring")
    monkeypatch.setattr(auth_cmd, "_revoke_server_session", lambda profile: None)
    keyring.update({"default": "access", "default:refresh": "refresh"})

    result = runner.invoke(auth_cmd.profile_app, ["rename", "default", "work"])

    assert result.exit_code == 0, result.output
    assert keyring == {}
    renamed = cfg_mod.load().profiles["work"]
    assert renamed.credential_store == "keyring"
    assert renamed.credential_type is None

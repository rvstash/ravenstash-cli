"""Store selection, session states, store moves, refresh safety, and the storage upgrade."""

import json
import os
import stat
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any

import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.auth import credentials as auth_mod
from rvs.auth import file_store, migrations, os_keyring, stores


if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


posix_only = pytest.mark.skipif(os.name == "nt", reason="file store and vault are POSIX-only")

# Permission bits do not restrict root, which runs the musl release build in a container.
unless_root = pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0, reason="root ignores permission bits"
)

FUTURE = "2099-01-01T00:00:00+00:00"
PAST = "2000-01-01T00:00:00+00:00"


def _isolate(monkeypatch, tmp_path: Path, content: str, *, upgraded: bool = True) -> Path:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir(mode=0o700, parents=True)
    config_file = config_dir / "config.toml"
    normalized = content.strip()
    if upgraded:
        # An installation the one-time storage upgrade already ran on.
        (config_dir / "credential-storage-version").write_text("2\n", encoding="utf-8")
    if "schema_version" not in normalized:
        normalized = f"schema_version = 2\n{normalized}"
    config_file.write_text(normalized + "\n", encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    monkeypatch.delenv("RVS_TOKEN", raising=False)
    monkeypatch.delenv("RVS_PROFILE", raising=False)
    return config_dir


def _profile(
    store: str | None, *, refresh_expires_at: str = FUTURE, expires_at: str = FUTURE
) -> str:
    pinned = f'credential_store = "{store}"\n' if store else ""
    return f"""
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
{pinned}credential_type = "expiring"
expires_at = "{expires_at}"
refresh_expires_at = "{refresh_expires_at}"
"""


@pytest.fixture
def keyring(memory_keyring: Any) -> Any:
    return memory_keyring


@pytest.fixture
def vault(monkeypatch, memory_store: Any) -> Any:
    memory = memory_store()
    monkeypatch.setattr(stores, "vault_get", memory.get)
    monkeypatch.setattr(stores, "vault_set", memory.set)
    monkeypatch.setattr(stores, "vault_delete", memory.delete)
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: True)
    return memory


def _seed(store: str, keyring: Any, vault: Any) -> None:
    for account, value in (("default", "access"), ("default:refresh", "refresh")):
        if store == "keyring":
            keyring.values[account] = value
        elif store == "vault":
            vault.values[account] = value
        else:
            file_store.set(account, value)


def _read(store: str, keyring: Any, vault: Any, account: str) -> str | None:
    if store == "keyring":
        return keyring.values.get(account)
    if store == "vault":
        return vault.values.get(account)
    return file_store.get(account)


# ── automatic choice at login ─────────────────────────────────────────────────


def test_auto_login_chooses_an_available_keyring(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("available")

    assert auth_mod.choose_login_store("default") == auth_mod.LoginStore("keyring")


@posix_only
def test_auto_login_without_any_keyring_chooses_the_file(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("absent")

    assert auth_mod.choose_login_store("default") == auth_mod.LoginStore("file", True)


def test_locked_keyring_without_terminal_stops_login_and_never_chooses_the_file(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: False)

    with pytest.raises(auth_mod.NoCredentialStoreError, match="Your keyring is locked") as raised:
        auth_mod.choose_login_store("default")

    assert raised.value.state == auth_mod.STORE_LOCKED


def test_locked_keyring_in_a_terminal_is_still_chosen(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")

    assert auth_mod.choose_login_store("default").store == "keyring"


def test_failing_keyring_probe_stops_login_with_doctor(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("failed")

    with pytest.raises(auth_mod.NoCredentialStoreError, match="rvs auth storage doctor"):
        auth_mod.choose_login_store("default")


@posix_only
@pytest.mark.parametrize("requested", ["file", "plaintext", "FILE"])
def test_explicit_file_store_and_its_plaintext_alias(
    keyring_presence, monkeypatch, tmp_path: Path, requested: str
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("available")

    assert auth_mod.choose_login_store("default", requested) == auth_mod.LoginStore("file")


def test_explicit_keyring_is_refused_where_none_exists(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    keyring_presence("absent")

    with pytest.raises(auth_mod.NoCredentialStoreError, match="No OS keyring is available"):
        auth_mod.choose_login_store("default", "keyring")


@posix_only
def test_relogin_keeps_the_pinned_vault_and_leaves_pass(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("vault"))
    keyring_presence("available")
    assert auth_mod.choose_login_store("default").store == "vault"

    _isolate(monkeypatch, tmp_path / "pass", _profile("pass"))
    assert auth_mod.choose_login_store("default").store == "keyring"


@posix_only
def test_global_default_applies_to_new_logins(
    keyring_presence, monkeypatch, tmp_path: Path
) -> None:
    _isolate(
        monkeypatch,
        tmp_path,
        'credential_store = "vault"\ndefault_profile = "x"',
    )
    keyring_presence("available")

    assert auth_mod.choose_login_store("new").store == "vault"


# ── RVS_CREDENTIAL_STORE ──────────────────────────────────────────────────────


@posix_only
def test_environment_store_is_honored_for_an_unpinned_profile(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile(None))
    monkeypatch.setenv("RVS_CREDENTIAL_STORE", "plaintext")
    file_store.set("default", "access")

    assert auth_mod.profile_store("default") == "file"
    assert auth_mod.get_token("default", refresh=False) == "access"


def test_environment_store_conflicting_with_the_pinned_store_is_an_error(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    monkeypatch.setenv("RVS_CREDENTIAL_STORE", "file")

    with pytest.raises(auth_mod.StoreConflictError) as raised:
        auth_mod.get_token("default")

    assert "'file'" in str(raised.value)
    assert "'keyring'" in str(raised.value)
    assert keyring.log == []
    assert not file_store.exists()


def test_environment_store_matching_the_pinned_store_is_fine(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    monkeypatch.setenv("RVS_CREDENTIAL_STORE", "keyring")
    keyring.values["default"] = "access"

    assert auth_mod.get_token("default", refresh=False) == "access"


# ── session states ────────────────────────────────────────────────────────────


def test_session_state_token_env(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    monkeypatch.setenv("RVS_TOKEN", "rvs_ust" + "A" * 43)

    assert auth_mod.session_state("default") == auth_mod.TOKEN_ENV


@pytest.mark.parametrize(
    "content",
    [
        'default_profile = "default"',
        _profile("keyring", refresh_expires_at=PAST),
        _profile(None),
    ],
)
def test_session_state_signed_out(monkeypatch, tmp_path: Path, content: str) -> None:
    _isolate(monkeypatch, tmp_path, content)

    assert auth_mod.session_state("default") == auth_mod.SIGNED_OUT


@unless_root
@posix_only
def test_session_state_ready_and_read_only_for_the_file(monkeypatch, tmp_path: Path) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, _profile("file"))
    file_store.set("default", "access")

    assert auth_mod.session_state("default") == auth_mod.READY
    config_dir.chmod(0o500)
    try:
        assert auth_mod.session_state("default") == auth_mod.STORE_READ_ONLY
    finally:
        config_dir.chmod(0o700)


@pytest.mark.parametrize(
    ("presence", "state"),
    [
        ("available", auth_mod.READY),
        ("locked", auth_mod.STORE_LOCKED),
        ("absent", auth_mod.STORE_UNREACHABLE),
        ("failed", auth_mod.STORE_UNREACHABLE),
    ],
)
def test_session_state_for_the_keyring(
    keyring_presence, monkeypatch, tmp_path: Path, presence: str, state: str
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    keyring_presence(presence)

    assert auth_mod.session_state("default") == state


@posix_only
def test_session_state_for_a_locked_vault(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("vault"))
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: False)

    assert auth_mod.session_state("default") == auth_mod.STORE_LOCKED


def test_session_state_never_reads_a_secret(keyring_presence, monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    keyring_presence("available")
    monkeypatch.setattr(
        auth_mod, "_store_get", lambda *_args: (_ for _ in ()).throw(AssertionError("read"))
    )

    assert auth_mod.session_state("default") == auth_mod.READY


def test_locked_store_stops_commands_with_a_state_instead_of_another_store(
    monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))

    def locked(_account: str) -> str:
        raise stores.StoreLockedError("Your keyring is locked.")

    monkeypatch.setattr(auth_mod, "_kr_get", locked)
    monkeypatch.setattr(stores, "file_set", lambda *_: pytest.fail("wrote another store"))
    # The macOS fix names the Keychain dialog instead; this test covers the desktop keyring.
    monkeypatch.setattr(os_keyring, "is_macos", lambda: False)

    with pytest.raises(auth_mod.StoreStateError) as raised:
        auth_mod.get_token("default")

    assert raised.value.state == auth_mod.STORE_LOCKED
    assert "Unlock your keyring" in raised.value.fix


def test_preflight_stops_at_a_locked_write_without_cleaning_up(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')

    def locked(_account: str, _value: str) -> None:
        raise stores.StoreLockedError("Your keyring is still locked: its unlock dialog failed")

    monkeypatch.setattr(auth_mod, "_kr_set", locked)
    monkeypatch.setattr(auth_mod, "_kr_delete", lambda *_: pytest.fail("cleaned up"))

    with pytest.raises(auth_mod.NoCredentialStoreError) as raised:
        auth_mod.preflight_store("keyring")

    assert raised.value.state == auth_mod.STORE_LOCKED
    assert "unlock dialog failed" in str(raised.value)
    assert "cleanup" not in str(raised.value)


# ── moving a session ──────────────────────────────────────────────────────────


@posix_only
@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("keyring", "file"),
        ("keyring", "vault"),
        ("file", "keyring"),
        ("file", "vault"),
        ("vault", "keyring"),
        ("vault", "file"),
    ],
)
def test_move_session_between_every_pair_without_a_new_login(
    monkeypatch, tmp_path: Path, keyring: Any, vault: Any, source: str, target: str
) -> None:
    _isolate(monkeypatch, tmp_path, _profile(source))
    _seed(source, keyring, vault)

    result = auth_mod.move_session("default", target)

    assert (result.source, result.target, result.moved) == (source, target, True)
    assert result.leftover_error is None
    assert cfg_mod.load().profiles["default"].credential_store == target
    assert _read(target, keyring, vault, "default") == "access"
    assert _read(target, keyring, vault, "default:refresh") == "refresh"
    assert _read(source, keyring, vault, "default") is None
    assert _read(source, keyring, vault, "default:refresh") is None
    assert auth_mod.get_token("default", refresh=False) == "access"


@posix_only
def test_move_session_holds_the_refresh_lock_throughout(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)
    events: list[str] = []
    original = auth_mod._profile_refresh_lock

    @contextmanager
    def tracked(profile: str) -> Iterator[None]:
        with original(profile):
            events.append("lock")
            yield
            events.append("unlock")

    monkeypatch.setattr(auth_mod, "_profile_refresh_lock", tracked)
    original_pin = cfg_mod.set_profile_metadata

    def tracked_pin(profile: str, **kwargs: Any) -> None:
        events.append(f"pin {kwargs['credential_store']}")
        original_pin(profile, **kwargs)

    monkeypatch.setattr(cfg_mod, "set_profile_metadata", tracked_pin)
    original_get = keyring.get
    monkeypatch.setattr(
        auth_mod, "_kr_get", lambda account: events.append("read") or original_get(account)
    )
    original_delete = keyring.delete
    monkeypatch.setattr(
        auth_mod, "_kr_delete", lambda account: events.append("delete") or original_delete(account)
    )

    auth_mod.move_session("default", "file")

    assert events[0] == "lock"
    assert events[-1] == "unlock"
    assert events.index("pin file") > events.index("read")
    assert events.index("pin file") < events.index("delete")


@posix_only
def test_interrupted_move_before_the_pin_keeps_the_source(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)
    monkeypatch.setattr(stores, "file_get", lambda account: "corrupted")

    with pytest.raises(RuntimeError, match="did not return the moved credential"):
        auth_mod.move_session("default", "file")

    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}


@posix_only
def test_interrupted_move_after_the_pin_points_to_the_new_copy(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)

    def failing_delete(_account: str) -> None:
        raise stores.StoreError("keyring delete failed")

    monkeypatch.setattr(auth_mod, "_kr_delete", failing_delete)

    result = auth_mod.move_session("default", "file")

    assert result.leftover_error is not None
    assert cfg_mod.load().profiles["default"].credential_store == "file"
    assert auth_mod.get_token("default", refresh=False) == "access"


@posix_only
def test_moving_a_signed_out_profile_only_pins_it(monkeypatch, tmp_path: Path) -> None:
    _isolate(
        monkeypatch,
        tmp_path,
        '[profiles.default]\napi_url = "https://api.ravenstash.com"',
    )

    result = auth_mod.move_session("default", "file")

    assert result.moved is False
    assert cfg_mod.load().profiles["default"].credential_store == "file"


def test_moving_an_unknown_profile_is_refused(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')

    with pytest.raises(auth_mod.NoCredentialStoreError, match="--default"):
        auth_mod.move_session("missing", "keyring")


@posix_only
def test_keyring_sessions_leave_no_token_in_rvs_files(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, _profile("file"))
    _seed("file", keyring, keyring)

    auth_mod.move_session("default", "keyring")

    assert file_store.get("default") is None
    assert file_store.get("default:refresh") is None
    for path in config_dir.rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert b"access" not in content
            assert b'refresh"' not in content


# ── refresh safety ────────────────────────────────────────────────────────────


class _NoRefreshClient:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def __enter__(self) -> _NoRefreshClient:
        return self

    def __exit__(self, *_args: Any) -> None:
        return None

    def post(self, *_args: Any, **_kwargs: Any) -> Any:
        pytest.fail("a refresh was sent to a store that cannot keep the rotated token")


def test_read_only_store_uses_the_valid_access_token_without_refreshing(
    monkeypatch, tmp_path: Path, keyring: Any, real_store_writable
) -> None:
    near_expiry = "2099-01-01T00:00:00+00:00"
    _isolate(monkeypatch, tmp_path, _profile("keyring", expires_at=near_expiry))
    _seed("keyring", keyring, keyring)
    monkeypatch.setattr(auth_mod, "_stored_profile_expired", lambda profile: True)

    def read_only(account: str, _value: str) -> None:
        raise stores.StoreError("read-only keyring")

    monkeypatch.setattr(auth_mod, "_kr_set", read_only)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    assert auth_mod.get_token("default") == "access"


def test_read_only_store_stops_with_store_read_only_once_the_token_expires(
    monkeypatch, tmp_path: Path, keyring: Any, real_store_writable
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring", expires_at=PAST))
    _seed("keyring", keyring, keyring)

    def read_only(account: str, _value: str) -> None:
        raise stores.StoreError("read-only keyring")

    monkeypatch.setattr(auth_mod, "_kr_set", read_only)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    with pytest.raises(auth_mod.StoreStateError) as raised:
        auth_mod.get_token("default")

    assert raised.value.state == auth_mod.STORE_READ_ONLY
    assert keyring.values["default:refresh"] == "refresh"


def test_writability_is_checked_once_per_process(
    monkeypatch, keyring: Any, real_store_writable
) -> None:
    assert auth_mod._store_writable("keyring") is True
    assert auth_mod._store_writable("keyring") is True

    assert [operation for operation, _ in keyring.log].count("set") == 1


# ── upgrade ───────────────────────────────────────────────────────────────────


def _legacy_config(default: str, profile_store: str | None) -> str:
    pinned = f'credential_store = "{profile_store}"\n' if profile_store else ""
    return f"""
schema_version = 2
default_profile = "default"
credential_store = "{default}"

[profiles.default]
api_url = "https://api.ravenstash.com"
{pinned}credential_type = "expiring"
refresh_expires_at = "{FUTURE}"

[profiles.idle]
api_url = "https://api.ravenstash.com"
"""


@pytest.fixture
def warnings(monkeypatch) -> list[str]:
    messages: list[str] = []
    monkeypatch.setattr(output, "warn", messages.append)
    return messages


@posix_only
def test_upgrade_pins_profiles_before_resetting_a_vault_default(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", None), upgraded=False)

    migrations.ensure_migrated()
    cfg = cfg_mod.load()

    assert cfg.profiles["default"].credential_store == "vault"
    assert cfg.profiles["idle"].credential_store is None
    assert cfg.credential_store == "auto"
    marker = cfg_mod.CONFIG_DIR / "credential-storage-version"
    assert marker.read_text() == "2\n"
    if os.name != "nt":
        assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    assert any("changed from 'vault' to 'auto'" in message for message in warnings)
    assert any("rvs vault, which gives extra protection" in message for message in warnings)


@posix_only
def test_upgrade_pins_auto_profiles_where_older_releases_found_them(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("auto", None), upgraded=False)
    monkeypatch.setattr(auth_mod, "_keyring_available", lambda: True)

    migrations.ensure_migrated()

    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert warnings == []


@posix_only
def test_upgrade_converts_plaintext_profiles_and_their_file(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    config_dir = _isolate(
        monkeypatch, tmp_path, _legacy_config("plaintext", "plaintext"), upgraded=False
    )
    legacy = config_dir / "credentials.plaintext.json"
    descriptor = os.open(legacy, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump({"version": 1, "credentials": {"default": "access"}}, stream)

    migrations.ensure_migrated()
    cfg = cfg_mod.load()

    assert cfg.credential_store == "file"
    assert cfg.profiles["default"].credential_store == "file"
    assert not legacy.exists()
    assert auth_mod.get_token("default", refresh=False) == "access"


@posix_only
@pytest.mark.parametrize("store", ["keyring", "pass", "vault"])
def test_upgrade_keeps_pinned_stores(
    monkeypatch, tmp_path: Path, warnings: list[str], store: str
) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("auto", store), upgraded=False)

    migrations.ensure_migrated()

    assert cfg_mod.load().profiles["default"].credential_store == store
    if store == "pass":
        assert any("pass, which is deprecated" in message for message in warnings)


@posix_only
def test_upgrade_runs_once(monkeypatch, tmp_path: Path, warnings: list[str]) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", "vault"), upgraded=False)

    migrations.ensure_migrated()
    count = len(warnings)
    migrations.reset()
    migrations.ensure_migrated()

    assert count == 2
    assert len(warnings) == count


def test_windows_upgrade_moves_plaintext_sessions_to_credential_manager(
    monkeypatch, tmp_path: Path, keyring: Any, warnings: list[str]
) -> None:
    config_dir = _isolate(
        monkeypatch, tmp_path, _legacy_config("plaintext", "plaintext"), upgraded=False
    )
    monkeypatch.setattr(file_store, "supported", lambda: False)
    monkeypatch.setattr(
        file_store,
        "read_legacy",
        lambda: {"default": "access", "default:refresh": "refresh"},
    )
    legacy = config_dir / "credentials.plaintext.json"
    legacy.write_text("{}", encoding="utf-8")

    migrations.ensure_migrated()
    cfg = cfg_mod.load()

    assert cfg.credential_store == "auto"
    assert cfg.profiles["default"].credential_store == "keyring"
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}
    assert not legacy.exists()


def test_fresh_installation_needs_no_upgrade(monkeypatch, tmp_path: Path) -> None:
    config_dir = tmp_path / ".rvs"
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")

    migrations.ensure_migrated()
    cfg_mod.set_credential_store("file")

    assert (cfg_mod.CONFIG_DIR / "credential-storage-version").read_text() == "2\n"


@posix_only
def test_pass_sessions_move_automatically_in_the_release_that_retires_pass(
    keyring_presence, monkeypatch, tmp_path: Path, keyring: Any, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("pass"))
    secrets = {"default": "access", "default:refresh": "refresh"}
    monkeypatch.setattr(stores, "pass_get", secrets.get)
    monkeypatch.setattr(stores, "pass_delete", secrets.pop)
    monkeypatch.setattr(migrations, "PASS_AUTO_MOVE", True)
    keyring_presence("available")

    assert auth_mod.get_token("default", refresh=False) == "access"
    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}
    assert secrets == {}


@posix_only
def test_pass_session_stays_in_pass_until_the_retiring_release(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("pass"))
    monkeypatch.setattr(stores, "pass_get", {"default": "access"}.get)

    assert auth_mod.get_token("default", refresh=False) == "access"
    assert cfg_mod.load().profiles["default"].credential_store == "pass"
    assert keyring.values == {}


@posix_only
def test_upgrade_is_postponed_in_a_read_only_home(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", "vault"), upgraded=False)

    @contextmanager
    def read_only(_path: object) -> Iterator[None]:
        raise PermissionError("read-only file system")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(migrations.locks, "exclusive_lock", read_only)
        migrations.ensure_migrated()
        assert not (cfg_mod.CONFIG_DIR / "credential-storage-version").exists()

    migrations.ensure_migrated()

    assert (cfg_mod.CONFIG_DIR / "credential-storage-version").read_text() == "2\n"


def test_windows_upgrade_keeps_an_unreadable_plaintext_file(
    monkeypatch, tmp_path: Path, keyring: Any, warnings: list[str]
) -> None:
    config_dir = _isolate(
        monkeypatch, tmp_path, _legacy_config("plaintext", "plaintext"), upgraded=False
    )
    monkeypatch.setattr(file_store, "supported", lambda: False)

    def unreadable() -> dict[str, str]:
        raise file_store.FileStoreError("unsafe permissions")

    monkeypatch.setattr(file_store, "read_legacy", unreadable)
    legacy = config_dir / "credentials.plaintext.json"
    legacy.write_text("{}", encoding="utf-8")

    migrations.ensure_migrated()
    profile = cfg_mod.load().profiles["default"]

    assert legacy.exists()
    assert profile.credential_store is None
    assert profile.credential_type is None
    assert keyring.values == {}


# ── second review follow-ups ──────────────────────────────────────────────────


def _lock_files_unavailable(monkeypatch) -> None:
    from rvs.auth import locks

    def read_only(_path: object) -> int:
        raise locks.LockUnavailableError(30, "Read-only file system")

    monkeypatch.setattr(locks, "_open_lock_file", read_only)


def test_read_only_home_uses_the_valid_token_instead_of_crashing(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)
    monkeypatch.setattr(auth_mod, "_stored_profile_expired", lambda profile: True)
    _lock_files_unavailable(monkeypatch)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    assert auth_mod.get_token("default") == "access"


def test_read_only_home_stops_with_store_read_only_once_expired(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring", expires_at=PAST))
    _seed("keyring", keyring, keyring)
    _lock_files_unavailable(monkeypatch)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    with pytest.raises(auth_mod.StoreStateError) as raised:
        auth_mod.get_token("default")

    assert raised.value.state == auth_mod.STORE_READ_ONLY
    assert keyring.values["default:refresh"] == "refresh"


def test_unwritable_home_makes_a_keyring_session_read_only(
    monkeypatch, tmp_path: Path, keyring_presence
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    keyring_presence("available")
    monkeypatch.setattr(auth_mod, "_config_writable", lambda: False)

    assert auth_mod.session_state("default") == auth_mod.STORE_READ_ONLY


def test_an_unknown_pinned_store_is_never_replaced(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("agent-vault"))
    monkeypatch.setenv("RVS_CREDENTIAL_STORE", "file")

    with pytest.raises(auth_mod.StoreConflictError, match="does not know"):
        auth_mod.profile_store("default")


@posix_only
def test_login_replaces_an_unknown_pinned_store(
    monkeypatch, tmp_path: Path, keyring_presence
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("agent-vault"))
    keyring_presence("absent")

    assert auth_mod.choose_login_store("default").store == "file"


@posix_only
def test_move_follows_the_pinned_store_whatever_the_environment_says(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)
    monkeypatch.setenv("RVS_CREDENTIAL_STORE", "file")

    result = auth_mod.move_session("default", "file")

    assert (result.source, result.moved) == ("keyring", True)
    assert file_store.get("default") == "access"


@posix_only
def test_move_keeps_the_source_when_a_concurrent_save_drops_the_pin(
    monkeypatch, tmp_path: Path, keyring: Any
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, keyring)
    monkeypatch.setattr(cfg_mod, "set_profile_metadata", lambda profile, **kwargs: None)

    result = auth_mod.move_session("default", "file")

    assert result.leftover_error is not None
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}
    assert cfg_mod.load().profiles["default"].credential_store == "keyring"


def test_a_slow_keyring_gets_more_time_for_a_rotated_token(monkeypatch) -> None:
    import time

    monkeypatch.setattr(os_keyring, "is_linux", lambda: True)
    monkeypatch.setattr(os_keyring, "CALL_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(os_keyring, "PATIENT_TIMEOUT_SECONDS", 2.0)

    with os_keyring.patient():
        assert os_keyring.bounded(lambda: time.sleep(0.2) or "saved", what="a write") == "saved"
    with pytest.raises(os_keyring.KeyringUnreachableError):
        os_keyring.bounded(lambda: time.sleep(0.2), what="a write")


def test_unlock_prompts_need_a_desktop_on_linux(monkeypatch) -> None:
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)
    monkeypatch.setattr(os_keyring, "is_linux", lambda: True)
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    assert os_keyring.can_prompt_unlock() is False

    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    assert os_keyring.can_prompt_unlock() is True


def test_lock_probe_never_creates_a_default_collection(monkeypatch) -> None:
    import sys
    from types import ModuleType, SimpleNamespace

    class ItemNotFoundException(Exception):  # noqa: N818 - secretstorage's name
        pass

    def missing(_connection: object) -> None:
        raise ItemNotFoundException

    closed: list[bool] = []
    secretstorage = ModuleType("secretstorage")
    secretstorage.dbus_init = lambda: SimpleNamespace(close=lambda: closed.append(True))  # type: ignore[attr-defined]
    secretstorage.Collection = missing  # type: ignore[attr-defined]
    secretstorage.get_default_collection = lambda *_: pytest.fail("created a collection")  # type: ignore[attr-defined]
    exceptions = ModuleType("secretstorage.exceptions")
    exceptions.ItemNotFoundException = ItemNotFoundException  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "secretstorage", secretstorage)
    monkeypatch.setitem(sys.modules, "secretstorage.exceptions", exceptions)

    assert os_keyring._secret_service_locked() is True
    assert closed == [True]


@posix_only
def test_default_chosen_before_the_upgrade_survives_it(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    from rvs.auth import commands as auth_cmd
    from typer.testing import CliRunner

    _isolate(monkeypatch, tmp_path, _legacy_config("auto", "keyring"), upgraded=False)

    result = CliRunner().invoke(auth_cmd.app, ["storage", "set", "vault", "--default"])
    migrations.ensure_migrated()

    assert result.exit_code == 0, result.output
    assert cfg_mod.load().credential_store == "vault"


def test_a_default_this_platform_cannot_use_is_refused(monkeypatch, tmp_path: Path) -> None:
    from rvs.auth import commands as auth_cmd
    from typer.testing import CliRunner

    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    monkeypatch.setattr(file_store, "supported", lambda: False)

    result = CliRunner().invoke(auth_cmd.app, ["storage", "set", "file", "--default"])

    assert result.exit_code == 1
    assert cfg_mod.load().credential_store == "auto"


@posix_only
def test_deprecated_setup_still_sets_the_default(monkeypatch, tmp_path: Path) -> None:
    from rvs.auth import commands as auth_cmd
    from typer.testing import CliRunner

    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')

    result = CliRunner().invoke(
        auth_cmd.app, ["storage", "setup", "--store", "plaintext", "--allow-insecure-storage"]
    )

    assert result.exit_code == 0, result.output
    assert cfg_mod.load().credential_store == "file"

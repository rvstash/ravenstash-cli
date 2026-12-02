"""Store selection, session states, store moves, refresh safety, and the storage upgrade."""

import json
import os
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

FUTURE = "2099-01-01T00:00:00+00:00"
PAST = "2000-01-01T00:00:00+00:00"


def _isolate(monkeypatch, tmp_path: Path, content: str) -> Path:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir(mode=0o700, parents=True)
    config_file = config_dir / "config.toml"
    normalized = content.strip()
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
credential_storage_version = 2
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
{pinned}credential_type = "expiring"
expires_at = "{expires_at}"
refresh_expires_at = "{refresh_expires_at}"
"""


class _Memory:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}
        self.log: list[tuple[str, str]] = []

    def get(self, account: str) -> str | None:
        self.log.append(("get", account))
        return self.values.get(account)

    def set(self, account: str, value: str) -> None:
        self.log.append(("set", account))
        self.values[account] = value

    def delete(self, account: str) -> None:
        self.log.append(("delete", account))
        self.values.pop(account, None)


@pytest.fixture
def keyring(monkeypatch) -> _Memory:
    memory = _Memory()
    monkeypatch.setattr(auth_mod, "_kr_get", memory.get)
    monkeypatch.setattr(auth_mod, "_kr_set", memory.set)
    monkeypatch.setattr(auth_mod, "_kr_delete", memory.delete)
    return memory


@pytest.fixture
def vault(monkeypatch) -> _Memory:
    memory = _Memory()
    monkeypatch.setattr(stores, "vault_get", memory.get)
    monkeypatch.setattr(stores, "vault_set", memory.set)
    monkeypatch.setattr(stores, "vault_delete", memory.delete)
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: True)
    return memory


def _keyring_presence(monkeypatch, presence: str) -> None:
    monkeypatch.setattr(
        os_keyring,
        "probe",
        lambda *, for_auto: os_keyring.Probe(presence, "test", f"keyring {presence}"),  # type: ignore[arg-type]
    )


def _seed(store: str, keyring: _Memory, vault: _Memory) -> None:
    for account, value in (("default", "access"), ("default:refresh", "refresh")):
        if store == "keyring":
            keyring.values[account] = value
        elif store == "vault":
            vault.values[account] = value
        else:
            file_store.set(account, value)


def _read(store: str, keyring: _Memory, vault: _Memory, account: str) -> str | None:
    if store == "keyring":
        return keyring.values.get(account)
    if store == "vault":
        return vault.values.get(account)
    return file_store.get(account)


# ── automatic choice at login ─────────────────────────────────────────────────


def test_auto_login_chooses_an_available_keyring(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "available")

    assert auth_mod.choose_login_store("default") == auth_mod.LoginStore("keyring")


@posix_only
def test_auto_login_without_any_keyring_chooses_the_file(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "absent")

    assert auth_mod.choose_login_store("default") == auth_mod.LoginStore("file", True)


def test_locked_keyring_without_terminal_stops_login_and_never_chooses_the_file(
    monkeypatch, tmp_path: Path
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: False)

    with pytest.raises(auth_mod.NoCredentialStoreError, match="Your keyring is locked"):
        auth_mod.choose_login_store("default")


def test_locked_keyring_in_a_terminal_is_still_chosen(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "locked")
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)

    assert auth_mod.choose_login_store("default").store == "keyring"


def test_failing_keyring_probe_stops_login_with_doctor(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "failed")

    with pytest.raises(auth_mod.NoCredentialStoreError, match="rvs auth storage doctor"):
        auth_mod.choose_login_store("default")


@posix_only
@pytest.mark.parametrize("requested", ["file", "plaintext", "FILE"])
def test_explicit_file_store_and_its_plaintext_alias(
    monkeypatch, tmp_path: Path, requested: str
) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "available")

    assert auth_mod.choose_login_store("default", requested) == auth_mod.LoginStore("file")


def test_explicit_keyring_is_refused_where_none_exists(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, 'default_profile = "default"')
    _keyring_presence(monkeypatch, "absent")

    with pytest.raises(auth_mod.NoCredentialStoreError, match="No OS keyring is available"):
        auth_mod.choose_login_store("default", "keyring")


def test_relogin_keeps_the_pinned_vault_and_leaves_pass(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("vault"))
    _keyring_presence(monkeypatch, "available")
    assert auth_mod.choose_login_store("default").store == "vault"

    _isolate(monkeypatch, tmp_path / "pass", _profile("pass"))
    assert auth_mod.choose_login_store("default").store == "keyring"


def test_global_default_applies_to_new_logins(monkeypatch, tmp_path: Path) -> None:
    _isolate(
        monkeypatch,
        tmp_path,
        'credential_storage_version = 2\ncredential_store = "vault"\ndefault_profile = "x"',
    )
    _keyring_presence(monkeypatch, "available")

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
    monkeypatch, tmp_path: Path, keyring: _Memory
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
    monkeypatch, tmp_path: Path, keyring: _Memory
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
    monkeypatch, tmp_path: Path, presence: str, state: str
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _keyring_presence(monkeypatch, presence)

    assert auth_mod.session_state("default") == state


@posix_only
def test_session_state_for_a_locked_vault(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("vault"))
    monkeypatch.setattr(stores.vault, "exists", lambda: True)
    monkeypatch.setattr(stores.vault, "agent_running", lambda: False)

    assert auth_mod.session_state("default") == auth_mod.STORE_LOCKED


def test_session_state_never_reads_a_secret(monkeypatch, tmp_path: Path) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _keyring_presence(monkeypatch, "available")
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

    with pytest.raises(auth_mod.StoreStateError) as raised:
        auth_mod.get_token("default")

    assert raised.value.state == auth_mod.STORE_LOCKED
    assert "Unlock your keyring" in raised.value.fix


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
    monkeypatch, tmp_path: Path, keyring: _Memory, vault: _Memory, source: str, target: str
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
    monkeypatch, tmp_path: Path, keyring: _Memory
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, _Memory())
    events: list[str] = []
    original = auth_mod._profile_refresh_lock

    @contextmanager
    def tracked(profile: str) -> Iterator[None]:
        with original(profile):
            events.append("lock")
            yield
            events.append("unlock")

    monkeypatch.setattr(auth_mod, "_profile_refresh_lock", tracked)
    monkeypatch.setattr(
        cfg_mod,
        "set_profile_metadata",
        lambda profile, **kwargs: events.append(f"pin {kwargs['credential_store']}"),
    )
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
    monkeypatch, tmp_path: Path, keyring: _Memory
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, _Memory())
    monkeypatch.setattr(stores, "file_get", lambda account: "corrupted")

    with pytest.raises(RuntimeError, match="did not return the moved credential"):
        auth_mod.move_session("default", "file")

    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}


@posix_only
def test_interrupted_move_after_the_pin_points_to_the_new_copy(
    monkeypatch, tmp_path: Path, keyring: _Memory
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring"))
    _seed("keyring", keyring, _Memory())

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
        'credential_storage_version = 2\n[profiles.default]\napi_url = "https://api.ravenstash.com"',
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
    monkeypatch, tmp_path: Path, keyring: _Memory
) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, _profile("file"))
    _seed("file", keyring, _Memory())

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
    monkeypatch, tmp_path: Path, keyring: _Memory, real_store_writable
) -> None:
    near_expiry = "2099-01-01T00:00:00+00:00"
    _isolate(monkeypatch, tmp_path, _profile("keyring", expires_at=near_expiry))
    _seed("keyring", keyring, _Memory())
    monkeypatch.setattr(auth_mod, "_stored_profile_expired", lambda profile: True)

    def read_only(account: str, _value: str) -> None:
        raise stores.StoreError("read-only keyring")

    monkeypatch.setattr(auth_mod, "_kr_set", read_only)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    assert auth_mod.get_token("default") == "access"


def test_read_only_store_stops_with_store_read_only_once_the_token_expires(
    monkeypatch, tmp_path: Path, keyring: _Memory, real_store_writable
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("keyring", expires_at=PAST))
    _seed("keyring", keyring, _Memory())

    def read_only(account: str, _value: str) -> None:
        raise stores.StoreError("read-only keyring")

    monkeypatch.setattr(auth_mod, "_kr_set", read_only)
    monkeypatch.setattr(auth_mod.httpx, "Client", _NoRefreshClient)

    with pytest.raises(auth_mod.StoreStateError) as raised:
        auth_mod.get_token("default")

    assert raised.value.state == auth_mod.STORE_READ_ONLY
    assert keyring.values["default:refresh"] == "refresh"


def test_writability_is_checked_once_per_process(
    monkeypatch, keyring: _Memory, real_store_writable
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
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", None))

    migrations.ensure_migrated()
    cfg = cfg_mod.load()

    assert cfg.profiles["default"].credential_store == "vault"
    assert cfg.profiles["idle"].credential_store is None
    assert cfg.credential_store == "auto"
    assert cfg.credential_storage_version == 2
    assert any("changed from 'vault' to 'auto'" in message for message in warnings)
    assert any("rvs vault, which gives extra protection" in message for message in warnings)


@posix_only
def test_upgrade_pins_auto_profiles_where_older_releases_found_them(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("auto", None))
    monkeypatch.setattr(auth_mod, "_keyring_available", lambda: True)

    migrations.ensure_migrated()

    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert warnings == []


@posix_only
def test_upgrade_converts_plaintext_profiles_and_their_file(
    monkeypatch, tmp_path: Path, warnings: list[str]
) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, _legacy_config("plaintext", "plaintext"))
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
    _isolate(monkeypatch, tmp_path, _legacy_config("auto", store))

    migrations.ensure_migrated()

    assert cfg_mod.load().profiles["default"].credential_store == store
    if store == "pass":
        assert any("pass, which is deprecated" in message for message in warnings)


@posix_only
def test_upgrade_runs_once(monkeypatch, tmp_path: Path, warnings: list[str]) -> None:
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", "vault"))

    migrations.ensure_migrated()
    count = len(warnings)
    migrations.reset()
    migrations.ensure_migrated()

    assert count == 2
    assert len(warnings) == count


def test_windows_upgrade_moves_plaintext_sessions_to_credential_manager(
    monkeypatch, tmp_path: Path, keyring: _Memory, warnings: list[str]
) -> None:
    config_dir = _isolate(monkeypatch, tmp_path, _legacy_config("plaintext", "plaintext"))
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

    assert cfg_mod.load().credential_storage_version == 2


@posix_only
def test_pass_sessions_move_automatically_in_the_release_that_retires_pass(
    monkeypatch, tmp_path: Path, keyring: _Memory, warnings: list[str]
) -> None:
    _isolate(monkeypatch, tmp_path, _profile("pass"))
    secrets = {"default": "access", "default:refresh": "refresh"}
    monkeypatch.setattr(stores, "pass_get", secrets.get)
    monkeypatch.setattr(stores, "pass_delete", secrets.pop)
    monkeypatch.setattr(migrations, "PASS_AUTO_MOVE", True)
    _keyring_presence(monkeypatch, "available")

    assert auth_mod.get_token("default", refresh=False) == "access"
    assert cfg_mod.load().profiles["default"].credential_store == "keyring"
    assert keyring.values == {"default": "access", "default:refresh": "refresh"}
    assert secrets == {}


@posix_only
def test_pass_session_stays_in_pass_until_the_retiring_release(
    monkeypatch, tmp_path: Path, keyring: _Memory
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
    _isolate(monkeypatch, tmp_path, _legacy_config("vault", "vault"))

    @contextmanager
    def read_only(_path: object) -> Iterator[None]:
        raise PermissionError("read-only file system")
        yield

    with monkeypatch.context() as patch:
        patch.setattr(migrations.locks, "exclusive_lock", read_only)
        migrations.ensure_migrated()
        assert cfg_mod.load().credential_storage_version == 1

    migrations.ensure_migrated()

    assert cfg_mod.load().credential_storage_version == 2

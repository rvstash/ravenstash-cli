from typing import TYPE_CHECKING

import pytest
from rvs import config as cfg_mod
from rvs.auth import credentials as auth_mod


if TYPE_CHECKING:
    from pathlib import Path


def _isolate_config(monkeypatch, tmp_path: Path, content: str) -> None:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    normalized = content.strip()
    if "schema_version" not in normalized:
        normalized = f"schema_version = 1\n{normalized}"
    config_file.write_text(normalized, encoding="utf-8")
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)


def test_expiring_credential_type_is_refreshable() -> None:
    assert auth_mod.is_refreshable_credential_type("expiring") is True
    assert auth_mod.is_refreshable_credential_type("token") is False
    assert auth_mod.display_credential_type("expiring") == "expiring"


def test_set_token_rejects_unknown_store(monkeypatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path, 'credential_store = "auto"')

    with pytest.raises(ValueError, match="Credential store must be"):
        auth_mod.set_token("default", "token", "gnome")


def test_replaced_session_refresh_token_requires_valid_refresh_token(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _isolate_config(
        monkeypatch,
        tmp_path,
        """
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
credential_type = "expiring"
refresh_expires_at = "2099-01-01T00:00:00+00:00"

[profiles.expired]
api_url = "https://api.ravenstash.com"
credential_type = "expiring"
refresh_expires_at = "2000-01-01T00:00:00+00:00"

[profiles.static]
api_url = "https://api.ravenstash.com"
credential_type = "token"
refresh_expires_at = "2099-01-01T00:00:00+00:00"
""",
    )
    monkeypatch.setattr(auth_mod, "_keyring_available", lambda: True)
    monkeypatch.setattr(
        auth_mod,
        "_kr_get",
        lambda profile: "refresh-token" if profile == "default:refresh" else None,
    )

    assert auth_mod.replaced_session_refresh_token("default") == "refresh-token"
    assert auth_mod.replaced_session_refresh_token("expired") is None
    assert auth_mod.replaced_session_refresh_token("static") is None
    assert auth_mod.replaced_session_refresh_token("missing") is None


def test_delete_token_removes_access_and_refresh_tokens_and_clears_metadata(
    monkeypatch,
    tmp_path: Path,
) -> None:
    _isolate_config(
        monkeypatch,
        tmp_path,
        """
schema_version = 1
default_profile = "default"

[profiles.default]
api_url = "https://api.ravenstash.com"
credential_store = "keyring"
account_ref = "ac_23456789"
credential_type = "expiring"
expires_at = "2099-01-01T00:00:00+00:00"
refresh_expires_at = "2099-01-02T00:00:00+00:00"
""",
    )
    deleted: list[str] = []
    monkeypatch.setattr(auth_mod, "_kr_delete", lambda profile: deleted.append(profile))

    auth_mod.delete_token("default")
    profile = cfg_mod.load().profiles["default"]

    assert deleted == ["default", "default:refresh"]
    assert profile.api_url == "https://api.ravenstash.com"
    assert profile.native_registries.pypi.read_base_url == "https://pypi.rvsta.sh"
    assert profile.native_registries.pypi.push_base_url == "https://push.pypi.rvsta.sh"
    assert profile.account_ref is None
    assert profile.credential_store == "keyring"
    assert profile.credential_type is None
    assert profile.expires_at is None
    assert profile.refresh_expires_at is None


def test_delete_token_from_all_stores_ignores_unavailable_store_os_errors(monkeypatch) -> None:
    deleted: list[tuple[str, str]] = []

    def system_delete(service: str, profile: str) -> None:
        assert service == "rvs"
        deleted.append(("keyring", profile))

    def pass_delete(profile: str) -> None:
        deleted.append(("pass", profile))

    def vault_delete(profile: str) -> None:
        deleted.append(("vault", profile))
        raise OSError("vault socket is unavailable")

    def file_delete(profile: str) -> None:
        deleted.append(("file", profile))

    monkeypatch.setattr(auth_mod.stores, "system_delete", system_delete)
    monkeypatch.setattr(auth_mod.stores, "pass_delete", pass_delete)
    monkeypatch.setattr(auth_mod.stores, "vault_delete", vault_delete)
    monkeypatch.setattr(auth_mod.stores, "file_delete", file_delete)
    monkeypatch.setattr(
        auth_mod.stores,
        "pass_status",
        lambda: auth_mod.stores.StoreStatus("pass", True, "pass", "ready", ""),
    )

    auth_mod.delete_token_from_all_stores("obsolete")

    assert ("keyring", "obsolete") in deleted
    assert ("vault", "obsolete") in deleted
    assert ("file", "obsolete:refresh") in deleted
    assert ("pass", "obsolete") in deleted


def test_unpinned_profile_under_auto_has_no_store(monkeypatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path, 'credential_store = "auto"')

    assert auth_mod.profile_store("default") is None
    assert auth_mod.get_refresh_token("default") is None
    assert auth_mod.get_token("default") is None


def test_profile_store_honors_pinned_pass_profile(monkeypatch, tmp_path: Path) -> None:
    _isolate_config(
        monkeypatch,
        tmp_path,
        """
default_profile = "default"
credential_store = "auto"
credential_storage_version = 2

[profiles.default]
api_url = "https://api.ravenstash.com"
credential_store = "pass"
""",
    )

    assert auth_mod.profile_store("default") == "pass"


def test_preflight_round_trips_disposable_secret(monkeypatch, tmp_path: Path) -> None:
    _isolate_config(monkeypatch, tmp_path, 'credential_store = "auto"')
    values: dict[str, str] = {}
    deleted: list[str] = []
    monkeypatch.setattr(
        auth_mod,
        "_store_set",
        lambda store, account, secret: values.__setitem__(account, secret),
    )
    monkeypatch.setattr(auth_mod, "_store_get", lambda store, account: values.get(account))
    monkeypatch.setattr(
        auth_mod,
        "_store_delete",
        lambda store, account, strict=False: (deleted.append(account), values.pop(account, None)),
    )

    auth_mod.preflight_store("file")

    assert values == {}
    assert len(deleted) == 1
    assert deleted[0].startswith("__probe__:")


def test_preflight_failure_names_the_store(monkeypatch) -> None:
    monkeypatch.setattr(
        auth_mod,
        "_preflight_store",
        lambda store: (_ for _ in ()).throw(RuntimeError("keyring write failed")),
    )

    with pytest.raises(auth_mod.NoCredentialStoreError, match="keyring store failed"):
        auth_mod.preflight_store("keyring")

import sys
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest
from rvs.auth import credentials, os_keyring, stores


class _SecretServiceBackend:
    """Stands in for keyring's Secret Service backend (matched by module name)."""

    priority = 5

    def __init__(self) -> None:
        self.secrets: dict[tuple[str, str], str] = {}


_SecretServiceBackend.__module__ = "keyring.backends.SecretService"


class _KWalletBackend:
    priority = 5


_release = threading.Event()


@pytest.fixture(autouse=True)
def _finish_keyring_threads():
    """Let timed-out keyring threads end, so later tests never fork beside them."""
    _release.clear()
    yield
    _release.set()
    for thread in threading.enumerate():
        if thread.name == "rvs-keyring":
            thread.join(5)


def _use_backend(monkeypatch, backend: Any, *, slow: bool = False) -> list[str]:
    calls: list[str] = []

    def get_password(service: str, account: str) -> str | None:
        calls.append("get")
        if slow:
            _release.wait(5)
        return getattr(backend, "secrets", {}).get((service, account))

    def set_password(service: str, account: str, secret: str) -> None:
        calls.append("set")
        backend.secrets[service, account] = secret

    module = SimpleNamespace(
        get_keyring=lambda: backend,
        get_password=get_password,
        set_password=set_password,
        delete_password=lambda service, account: None,
    )
    monkeypatch.setitem(sys.modules, "keyring", module)
    return calls


@pytest.fixture
def linux(monkeypatch, real_keyring_probe):
    monkeypatch.setattr(os_keyring, "is_linux", lambda: True)
    monkeypatch.setattr(os_keyring, "is_macos", lambda: False)
    monkeypatch.setattr(os_keyring, "is_wsl", lambda: False)
    monkeypatch.setattr(os_keyring, "_session_bus_configured", lambda: True)


def test_probe_reports_an_unlocked_secret_service(monkeypatch, linux) -> None:
    _use_backend(monkeypatch, _SecretServiceBackend())
    monkeypatch.setattr(os_keyring, "_secret_service_locked", lambda: False)

    assert os_keyring.probe(for_auto=True).presence == "available"


def test_probe_reports_a_locked_secret_service_without_unlocking(monkeypatch, linux) -> None:
    calls = _use_backend(monkeypatch, _SecretServiceBackend())
    monkeypatch.setattr(os_keyring, "_secret_service_locked", lambda: True)

    assert os_keyring.probe(for_auto=True).presence == "locked"
    assert calls == []


def test_probe_without_a_session_bus_reports_no_keyring(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "_session_bus_configured", lambda: False)

    assert os_keyring.probe(for_auto=True).presence == "absent"


def test_wsl_never_probes_secret_service_automatically(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "is_wsl", lambda: True)
    monkeypatch.setattr(
        os_keyring, "_backend", lambda: (_ for _ in ()).throw(AssertionError("probed"))
    )

    assert os_keyring.probe(for_auto=True).presence == "absent"


def test_wsl_probes_an_explicitly_chosen_keyring(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "is_wsl", lambda: True)
    _use_backend(monkeypatch, _KWalletBackend())

    assert os_keyring.probe(for_auto=False).presence == "available"


def test_slow_secret_service_is_unreachable_within_the_limit(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "CALL_TIMEOUT_SECONDS", 0.2)
    monkeypatch.setattr(os_keyring, "_backend", lambda: _release.wait(5))

    started = time.monotonic()
    probe = os_keyring.probe(for_auto=True)
    elapsed = time.monotonic() - started

    assert probe.presence == "failed"
    assert "did not answer" in probe.detail
    assert elapsed < 1.0


def test_first_timeout_disables_the_keyring_for_the_process(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "CALL_TIMEOUT_SECONDS", 0.1)
    calls: list[int] = []

    def slow() -> None:
        calls.append(1)
        _release.wait(5)

    with pytest.raises(os_keyring.KeyringUnreachableError):
        os_keyring.bounded(slow, what="a read", timeout=0.1)
    with pytest.raises(os_keyring.KeyringUnreachableError):
        os_keyring.bounded(slow, what="a read", timeout=0.1)

    assert calls == [1]


def test_slow_read_becomes_store_unreachable(monkeypatch, linux) -> None:
    monkeypatch.setattr(os_keyring, "CALL_TIMEOUT_SECONDS", 0.1)
    _use_backend(monkeypatch, _KWalletBackend(), slow=True)

    with pytest.raises(stores.StoreUnreachableError, match="did not answer"):
        stores.system_get("rvs", "default")


def test_locked_collection_without_terminal_is_never_unlocked(monkeypatch, linux) -> None:
    calls = _use_backend(monkeypatch, _SecretServiceBackend())
    monkeypatch.setattr(os_keyring, "_secret_service_locked", lambda: True)
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: False)

    with pytest.raises(stores.StoreLockedError, match="keyring is locked") as raised:
        stores.system_get("rvs", "default")

    assert calls == []
    # The state error adds how to unlock it, once.
    message = str(credentials._state_error(credentials.STORE_LOCKED, "keyring", str(raised.value)))
    assert message.lower().count("unlock") == 1


class _DBusError(Exception):
    """Shaped like jeepney's DBusErrorResponse: ``[name] (args,)`` as its text."""

    def __init__(self, name: str, data: tuple[str, ...]) -> None:
        super().__init__(f"[{name}] {data}")
        self.name = name
        self.data = data


def _locked_in_a_desktop_terminal(monkeypatch, unlock: Any) -> list[float | None]:
    backend = _SecretServiceBackend()
    backend.secrets["rvs", "default"] = "secret"
    _use_backend(monkeypatch, backend)
    monkeypatch.setattr(os_keyring, "_secret_service_locked", lambda: True)
    monkeypatch.setattr(os_keyring, "_unlock_secret_service", unlock)
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    timeouts: list[float | None] = []
    original = os_keyring.bounded

    def tracked(call: Any, *, what: str, timeout: float | None = None) -> Any:
        timeouts.append(timeout)
        return original(call, what=what, timeout=timeout)

    monkeypatch.setattr(os_keyring, "bounded", tracked)
    return timeouts


def test_locked_collection_in_a_terminal_waits_for_the_desktop_dialog(
    monkeypatch, linux, capsys
) -> None:
    unlocks: list[int] = []

    def unlock() -> bool:
        unlocks.append(1)
        return True

    timeouts = _locked_in_a_desktop_terminal(monkeypatch, unlock)

    assert stores.system_get("rvs", "default") == "secret"
    assert stores.system_get("rvs", "default") == "secret"
    assert unlocks == [1]
    assert os_keyring.UNLOCK_TIMEOUT_SECONDS in timeouts
    assert capsys.readouterr().err.count("unlock it in the desktop dialog") == 1


@pytest.mark.parametrize(
    ("unlock_result", "message"),
    [
        (False, "unlock dialog was dismissed"),
        (RuntimeError("CLI prompter failed"), r"unlock dialog failed \(CLI prompter failed\)"),
        (
            _DBusError("org.freedesktop.zbus.Error", ("CLI prompter failed",)),
            r"failed \(CLI prompter failed\)$",
        ),
    ],
)
def test_failed_unlock_dialog_is_store_locked_and_never_shown_again(
    monkeypatch, linux, capsys, unlock_result: Any, message: str
) -> None:
    unlocks: list[int] = []

    def unlock() -> bool:
        unlocks.append(1)
        if isinstance(unlock_result, Exception):
            raise unlock_result
        return unlock_result

    _locked_in_a_desktop_terminal(monkeypatch, unlock)

    with pytest.raises(stores.StoreLockedError, match=message):
        stores.system_set("rvs", "default", "secret")
    with pytest.raises(stores.StoreLockedError, match=message):
        stores.system_delete("rvs", "default")

    assert unlocks == [1]
    assert capsys.readouterr().err.count("unlock it in the desktop dialog") == 1


def test_non_linux_calls_are_not_bounded(monkeypatch, real_keyring_probe) -> None:
    monkeypatch.setattr(os_keyring, "is_linux", lambda: False)
    monkeypatch.setattr(
        os_keyring.threading,
        "Thread",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("bounded")),
    )

    assert os_keyring.bounded(lambda: "value", what="a read") == "value"


# ── macOS Keychain access after an update ─────────────────────────────────────


class _SecurityError(Exception):
    """Shaped like keyring's macOS api.Error: the Security status comes first."""


def _keychain(monkeypatch, outcomes: list[Any], *, terminal: bool) -> list[bool]:
    """Fake macOS: each Keychain call takes the next outcome; return interaction changes."""
    monkeypatch.setattr(os_keyring, "is_linux", lambda: False)
    monkeypatch.setattr(os_keyring, "is_macos", lambda: True)
    monkeypatch.setattr(os_keyring, "terminal_attached", lambda: terminal)
    interaction: list[bool] = []

    def set_interaction(allowed: bool) -> bool:
        interaction.append(allowed)
        return True

    monkeypatch.setattr(os_keyring, "_set_user_interaction", set_interaction)

    def get_password(_service: str, _account: str) -> str | None:
        outcome = outcomes.pop(0)
        if isinstance(outcome, int):
            # keyring wraps the Security error in its own exception.
            try:
                raise _SecurityError(outcome, "Unknown Error")
            except _SecurityError as exc:
                raise RuntimeError("Can't get password from keychain") from exc
        return outcome

    module = SimpleNamespace(get_keyring=lambda: _KWalletBackend(), get_password=get_password)
    monkeypatch.setitem(sys.modules, "keyring", module)
    return interaction


def test_keychain_entry_this_build_may_read_needs_no_dialog(monkeypatch, capsys) -> None:
    interaction = _keychain(monkeypatch, ["secret"], terminal=False)

    assert os_keyring.get_password("rvs", "default") == "secret"
    assert interaction == [False, True]
    assert capsys.readouterr().err == ""


@pytest.mark.parametrize("status", [-25308, -25293])
def test_keychain_approval_without_a_terminal_is_store_locked(monkeypatch, status: int) -> None:
    outcomes: list[Any] = [status]
    _keychain(monkeypatch, outcomes, terminal=False)

    with pytest.raises(stores.StoreLockedError, match="macOS needs your approval"):
        stores.system_get("rvs", "default")

    assert outcomes == []
    fix = credentials._state_fix(credentials.STORE_LOCKED, "keyring")
    assert "Always Allow" in fix


def test_keychain_approval_in_a_terminal_asks_once_and_reads(monkeypatch, capsys) -> None:
    interaction = _keychain(monkeypatch, [-25308, "secret", -25308, "refresh"], terminal=True)

    assert os_keyring.get_password("rvs", "default") == "secret"
    assert os_keyring.get_password("rvs", "default:refresh") == "refresh"
    # The retry runs with dialogs allowed again.
    assert interaction == [False, True, False, True]
    assert capsys.readouterr().err.count("choose Always Allow") == 1


def test_denied_keychain_dialog_is_store_locked(monkeypatch) -> None:
    _keychain(monkeypatch, [-25308, -128], terminal=True)

    with pytest.raises(stores.StoreLockedError, match="did not allow this version of rvs"):
        stores.system_get("rvs", "default")


def test_other_keychain_errors_are_unchanged(monkeypatch) -> None:
    outcomes: list[Any] = [-25291]
    _keychain(monkeypatch, outcomes, terminal=True)

    with pytest.raises(stores.StoreUnreachableError):
        stores.system_get("rvs", "default")

    assert outcomes == []

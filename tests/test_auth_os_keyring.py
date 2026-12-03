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

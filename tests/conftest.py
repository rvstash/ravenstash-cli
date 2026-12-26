"""Shared test isolation."""

import pytest
import typer.rich_utils
from ci_support import CiEnv
from code_support import CodeEnv
from net_support import NetEnv
from rvs import client, output
from rvs.account import commands as account_cmd
from rvs.auth import control, credentials, migrations, os_keyring
from rvs.code import diffs


# Fixtures shared by the `rvs secrets` tests.
pytest_plugins = ("secrets_fakes",)


@pytest.fixture(autouse=True)
def _forget_verified_identities():
    """The CLI verifies an identity once per process; each test is its own process."""
    account_cmd._identities.clear()
    yield
    account_cmd._identities.clear()


@pytest.fixture(autouse=True)
def _no_kubernetes_token(monkeypatch, tmp_path_factory):
    """Keep tests away from a real pod's service-account token and its variables."""
    monkeypatch.delenv(control.ENV_KUBERNETES_TOKEN_FILE, raising=False)
    monkeypatch.delenv(control.KUBERNETES_SERVICE_HOST, raising=False)
    absent = tmp_path_factory.getbasetemp() / "no-kubernetes-token" / "token"
    monkeypatch.setattr(control, "DEFAULT_KUBERNETES_TOKEN_FILE", str(absent))


@pytest.fixture(autouse=True)
def _fresh_http_client():
    """A command's requests share one HTTP client; each test starts without one."""
    client.close_http_client()
    yield
    client.close_http_client()


@pytest.fixture(autouse=True)
def _not_in_a_job(monkeypatch):
    """These tests run in GitHub Actions too, where rvs breaks the commands of the runner."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture(autouse=True)
def _plain_help(monkeypatch):
    """Render help as plain text on every runner.

    Typer forces a terminal, and with it ANSI styles, when GITHUB_ACTIONS,
    FORCE_COLOR or PY_COLORS is set, so help assertions passed locally and
    failed in CI.
    """
    monkeypatch.setattr(typer.rich_utils, "FORCE_TERMINAL", False)


@pytest.fixture(autouse=True)
def _wide_console(monkeypatch):
    """Render at one fixed width so assertions do not depend on the runner.

    The consoles are created at import time and would otherwise size tables
    and wrap messages to the host terminal (narrower on Windows runners).
    """
    for console in (output.console, output.err_console):
        monkeypatch.setattr(console, "width", 200)


@pytest.fixture
def terminal(monkeypatch):
    """Commands of `rvs code` and `rvs ci` print as in a terminal: a listing is a table."""
    monkeypatch.setattr(diffs, "stdout_is_terminal", lambda: True)


_REAL_KEYRING_PROBE = os_keyring.probe
_REAL_KEYRING_BACKEND_AVAILABLE = os_keyring.backend_available
_REAL_STORE_WRITABLE = credentials._store_writable


@pytest.fixture(autouse=True)
def _isolated_credential_stores(monkeypatch):
    """Keep tests away from the host's keyring and per-process store state.

    By default no OS keyring exists and every store can be written; tests that
    exercise those checks use the ``real_keyring_probe`` and
    ``real_store_writable`` fixtures.
    """
    migrations.reset()
    credentials.reset_process_state()
    os_keyring.reset()
    monkeypatch.delenv("RVS_CREDENTIAL_STORE", raising=False)
    # Keyring unlock dialogs need a desktop session; tests opt in explicitly.
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(
        os_keyring,
        "probe",
        lambda *, for_auto: os_keyring.Probe("absent", "none", "No OS keyring in tests."),
    )
    monkeypatch.setattr(os_keyring, "backend_available", lambda: False)
    monkeypatch.setattr(credentials, "_store_writable", lambda store: True)
    yield
    migrations.reset()
    credentials.reset_process_state()
    os_keyring.reset()


@pytest.fixture
def real_keyring_probe(monkeypatch):
    monkeypatch.setattr(os_keyring, "probe", _REAL_KEYRING_PROBE)
    monkeypatch.setattr(os_keyring, "backend_available", _REAL_KEYRING_BACKEND_AVAILABLE)


@pytest.fixture
def real_store_writable(monkeypatch):
    monkeypatch.setattr(credentials, "_store_writable", _REAL_STORE_WRITABLE)


class MemoryStore:
    """An in-memory credential store that records every operation."""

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
def memory_store() -> type[MemoryStore]:
    """Return the in-memory store class, for fakes of stores other than the keyring."""
    return MemoryStore


@pytest.fixture
def memory_keyring(monkeypatch) -> MemoryStore:
    """Replace the OS keyring with an in-memory store."""
    memory = MemoryStore()
    monkeypatch.setattr(credentials, "_kr_get", memory.get)
    monkeypatch.setattr(credentials, "_kr_set", memory.set)
    monkeypatch.setattr(credentials, "_kr_delete", memory.delete)
    return memory


@pytest.fixture
def keyring_presence(monkeypatch):
    """Return a setter for what keyring probes report: available, locked, absent, or failed."""

    def set_presence(presence: str) -> None:
        monkeypatch.setattr(
            os_keyring,
            "probe",
            lambda *, for_auto: os_keyring.Probe(presence, "test", f"keyring {presence}"),  # type: ignore[arg-type]
        )

    return set_presence


@pytest.fixture
def code_env(monkeypatch, tmp_path, httpx2_mock) -> CodeEnv:
    """A signed-in profile with discovered Git hosts, a fake API, and a git sandbox."""
    return CodeEnv(monkeypatch, tmp_path, httpx2_mock)


@pytest.fixture
def ci_env(code_env) -> CiEnv:
    """`code_env` for `rvs ci` commands."""
    return CiEnv(code_env)


@pytest.fixture
def net_env(code_env) -> NetEnv:
    """`code_env` for `rvs net` commands, with an optional fake rvs-net."""
    return NetEnv(code_env)

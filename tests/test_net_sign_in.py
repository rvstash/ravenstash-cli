"""Which private network the device is in, read from the answers of a client."""

import json
import subprocess
from datetime import UTC, datetime
from typing import Any

import pytest
from net_support import CONTROL, CORP_DOMAIN, client_sign_in, client_status
from rvs.net import sign_in
from rvs.net.errors import CodeError
from rvs.net.sign_in import SignIn, State


CORP = client_sign_in("3c4d", CORP_DOMAIN)
OLD_DOMAIN = "old-23456789.net.example"


@pytest.fixture
def client(monkeypatch):
    """Answer the queries of the module: ``client(status=..., current=...)``."""

    def answer(status: Any = None, current: Any = CORP, saved: Any = (), servers: Any = "") -> None:
        answers = {
            sign_in.STATUS_QUERY: client_status() if status is None else status,
            sign_in.CURRENT_QUERY: current,
            sign_in.SAVED_QUERY: saved,
            sign_in.SERVERS_QUERY: servers,
        }

        def run(command, **_options) -> subprocess.CompletedProcess[bytes]:
            value = answers[tuple(command[1:])]
            if isinstance(value, Exception):
                raise value
            if isinstance(value, subprocess.CompletedProcess):
                return value
            text = value if isinstance(value, str) else json.dumps(value)
            return subprocess.CompletedProcess(command, 0, text.encode(), b"")

        monkeypatch.setattr(sign_in.subprocess, "run", run)

    return answer


def _device(**fields: Any) -> dict[str, Any]:
    return client_status(Self=fields)


@pytest.mark.parametrize(
    ("status", "state"),
    [
        pytest.param(client_status(), State.CONNECTED, id="running"),
        pytest.param(client_status("Stopped"), State.READY, id="down"),
        pytest.param(client_status("Starting"), State.READY, id="connecting"),
        # The service started without reaching the control server, as after a boot offline.
        pytest.param(client_status("Stopped", None), State.READY, id="down-offline"),
        pytest.param(client_status("NoState", None), State.READY, id="offline"),
        pytest.param(client_status("NeedsMachineAuth"), State.UNAPPROVED, id="unapproved"),
        pytest.param(client_status("NeedsLogin", None), State.NEEDS_KEY, id="needs-login"),
        pytest.param(client_status(HaveNodeKey=False), State.NEEDS_KEY, id="no-node-key"),
        pytest.param({"BackendState": "Running"}, State.NEEDS_KEY, id="node-key-unknown"),
        # The server refused a registration key, whether the device was connected or not.
        pytest.param(client_status(LoginRefused=True), State.NEEDS_KEY, id="refused-running"),
        pytest.param(
            client_status("NoState", None, LoginRefused=True), State.NEEDS_KEY, id="refused"
        ),
        # The key of a tagged device never expires: the status leaves KeyExpiry out.
        pytest.param(_device(ID="n1"), State.CONNECTED, id="never-expires"),
        pytest.param(client_status(Self=None), State.CONNECTED, id="no-device"),
        pytest.param(_device(Expired=True), State.NEEDS_KEY, id="expired"),
        pytest.param(_device(KeyExpiry="2001-01-01T00:00:00Z"), State.NEEDS_KEY, id="past"),
        pytest.param(_device(KeyExpiry="soon"), State.NEEDS_KEY, id="unreadable-expiry"),
        pytest.param(_device(KeyExpiry="2999-01-01T00:00:00"), State.NEEDS_KEY, id="no-zone"),
        pytest.param(_device(KeyExpiry=7), State.NEEDS_KEY, id="odd-expiry"),
    ],
)
def test_the_state_says_what_it_takes_to_connect(client, status, state) -> None:
    client(status)

    assert sign_in.current("rvs-net") == SignIn("3c4d", CORP_DOMAIN, CONTROL, state)


def test_a_key_expiry_is_compared_with_now() -> None:
    status = _device(KeyExpiry="2027-01-01T00:00:00.123456789+07:00")

    assert sign_in._state(status, datetime(2026, 12, 31, 17, 0, tzinfo=UTC)) is State.CONNECTED
    assert sign_in._state(status, datetime(2026, 12, 31, 17, 1, tzinfo=UTC)) is State.NEEDS_KEY


def test_the_domain_the_network_has_now_wins_over_the_one_of_the_sign_in(client) -> None:
    client(client_status(domain=CORP_DOMAIN.upper() + "."), client_sign_in("3c4d", OLD_DOMAIN))

    found = sign_in.current("rvs-net")

    assert found is not None
    assert found.domain == CORP_DOMAIN


def test_a_sign_in_without_a_name_needs_a_key(client) -> None:
    # As after a registration key that failed, with a client up to 0.1.8.
    client(client_status("NoState", None), client_sign_in("3c4d", ""))

    assert sign_in.current("rvs-net") == SignIn("3c4d", None, CONTROL, State.NEEDS_KEY)


@pytest.mark.parametrize("profile", [client_sign_in("", ""), {"ID": "3c4d"}, None, []])
def test_a_new_device_is_in_no_network(client, profile) -> None:
    client({"BackendState": "NeedsLogin", "HaveNodeKey": False}, profile)

    assert sign_in.current("rvs-net") is None


def _failed(message: str) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], 1, b"", message.encode())


@pytest.mark.parametrize(
    ("answer", "code", "said"),
    [
        pytest.param(
            _failed("# Response status 403 Forbidden\n403 Forbidden\n"),
            "NetOperatorRequired",
            "may not manage",
            id="not-the-operator",
        ),
        pytest.param(
            _failed("rvs-netd is not running\n"),
            "NetServiceUnavailable",
            "rvs-netd is not running",
            id="no-service",
        ),
        pytest.param(_failed(""), "NetServiceUnavailable", "exit status 1", id="silent"),
        pytest.param(
            subprocess.TimeoutExpired("rvs-net", 15), "NetServiceUnavailable", "15 s", id="hangs"
        ),
        pytest.param(OSError("gone"), "NetServiceUnavailable", "could not start", id="no-start"),
        pytest.param("not json", "NetServiceUnavailable", "other than JSON", id="not-json"),
    ],
)
def test_a_client_that_does_not_answer_stops_the_command(client, answer, code, said) -> None:
    client(current=answer)

    with pytest.raises(CodeError) as caught:
        sign_in.current("rvs-net")

    assert caught.value.code == code
    assert said in str(caught.value)


def test_the_saved_sign_ins_are_those_with_an_id_and_a_server(client) -> None:
    client(saved=[CORP, {"ID": "5e6f"}, "odd", client_sign_in("", "")])

    assert sign_in.saved("rvs-net") == [SignIn("3c4d", CORP_DOMAIN, CONTROL)]


@pytest.mark.parametrize(
    ("server", "url"),
    [
        ("https://mine", "https://mine"),
        ("production", CONTROL),
        # Left to rvs-net, which refuses it.
        ("lab", None),
    ],
)
def test_a_control_server_is_named_by_its_url_or_by_the_client(client, server, url) -> None:
    client(servers=f"Server      URL  Login\nproduction  {CONTROL}  ada*\n")

    assert sign_in.server_url("rvs-net", server) == url


def test_a_client_without_names_for_control_servers_knows_none(client) -> None:
    client(servers=_failed("unknown command"))

    assert sign_in.server_url("rvs-net", "production") is None

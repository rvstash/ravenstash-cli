"""Permission in the browser: the request, the wait, and how each answer ends."""

import json
import os
import webbrowser
from datetime import datetime
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import pytest
from rvs import output, permissions
from rvs.client import ApiClient, ApiError
from rvs.permissions import CliPermissionError, PermissionPrompt


if TYPE_CHECKING:
    from collections.abc import Callable


API = "https://api.example.test"
CODE = "K7QF-2M9D"
URL = f"https://app.example.test/allow/{CODE}"
EXPIRES_AT = "2026-12-23T14:42:00+00:00"
ALLOWED_UNTIL = "2026-12-23T15:32:00+00:00"


class Clock:
    """A clock that only moves while something sleeps."""

    def __init__(self) -> None:
        self.now = 1_000.0
        self.waits: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


class Api:
    """The status route: each poll takes the next answer, and the last one stays."""

    def __init__(self, *answers: str | httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.api_url = API

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        found = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(found, Exception):
            raise found
        if isinstance(found, httpx.Response):
            return found
        until = ALLOWED_UNTIL if found == "allowed" else None
        return httpx.Response(
            200,
            json={
                "code": CODE,
                "status": found,
                "expires_at": EXPIRES_AT,
                "allowed_until": until,
            },
        )


def failure(status: int, code: str, **headers: str) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code}}, headers=headers)


def refusal(**details: object) -> ApiError:
    return ApiError(
        403,
        {
            "code": "CliPermissionRequired",
            "message": "protected",
            "permission_code": CODE,
            "permission_url": URL,
            "expires_at": EXPIRES_AT,
            "poll_interval_seconds": 3,
            "window_seconds": 3600,
            "actions": ["read"],
            **details,
        },
    )


@pytest.fixture
def clock(monkeypatch) -> Clock:
    clock = Clock()
    monkeypatch.setattr(permissions, "time", clock)
    return clock


@pytest.fixture
def opened(monkeypatch) -> list[str]:
    pages: list[str] = []
    monkeypatch.setattr(permissions, "_open_browser", pages.append)
    return pages


@pytest.fixture
def terminal(monkeypatch) -> None:
    monkeypatch.setattr(permissions, "_stdin_is_terminal", lambda: True)


@pytest.fixture
def connect(monkeypatch) -> Callable[..., tuple[ApiClient, Api]]:
    def build(*answers: str | httpx.Response | Exception) -> tuple[ApiClient, Api]:
        api = Api(*answers)
        transport = httpx.MockTransport(api.handler)
        monkeypatch.setattr("rvs.client.http_client", lambda: httpx.Client(transport=transport))
        return ApiClient(API, "session"), api

    return build


@pytest.fixture(autouse=True)
def text_output():
    output.set_json(False)
    yield
    output.set_json(False)


class Refused:
    """A request the API refuses *times* times, then answers."""

    def __init__(self, times: int = 1, **details: object) -> None:
        self.times = times
        self.details = details
        self.sent = 0

    def __call__(self) -> str:
        self.sent += 1
        if self.sent <= self.times:
            raise refusal(**self.details)
        return "values"


def describe(_exc: ApiError, _request: permissions.PermissionRequest) -> PermissionPrompt:
    return PermissionPrompt("platform is a protected environment.", "read it")


def local_time(value: str) -> str:
    return f"{datetime.fromisoformat(value).astimezone():%H:%M}"


# ── allowed ───────────────────────────────────────────────────────────────────


def test_a_person_at_a_terminal_allows_it_and_the_request_is_sent_once_more(
    connect, clock: Clock, opened: list[str], terminal, capsys
) -> None:
    client, api = connect("pending", "pending", "allowed")
    send = Refused()

    assert permissions.with_permission(client, send, describe) == "values"

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.splitlines() == [
        "platform is a protected environment.",
        f"Allow this device to read it: {URL}",
        "Waiting…",
        f"Allowed until {local_time(ALLOWED_UNTIL)}.",
    ]
    assert send.sent == 2
    assert opened == [URL]
    assert clock.waits == [3.0, 3.0, 3.0]
    assert {request.url.path for request in api.requests} == {
        f"/v0/platform/auth/cli-permissions/{CODE}"
    }


def test_a_request_that_needs_no_permission_is_sent_once(connect, clock: Clock, capsys) -> None:
    client, api = connect("pending")

    assert permissions.with_permission(client, lambda: "values", describe) == "values"

    assert api.requests == [] and clock.waits == []
    assert capsys.readouterr().err == ""


def test_another_refusal_is_raised_unchanged(connect, clock: Clock) -> None:
    client, api = connect("pending")

    def send() -> str:
        raise ApiError(403, {"code": "Forbidden"})

    with pytest.raises(ApiError) as raised:
        permissions.with_permission(client, send, describe)

    assert raised.value.code == "Forbidden"
    assert api.requests == []


class RefusedFor:
    """A request that needs each of *codes* in turn, then answers."""

    def __init__(self, *codes: str) -> None:
        self.codes = list(codes)
        self.sent = 0

    def __call__(self) -> str:
        self.sent += 1
        if self.codes:
            code = self.codes.pop(0)
            raise refusal(
                permission_code=code, permission_url=f"https://app.example.test/allow/{code}"
            )
        return "values"


def test_a_request_asks_for_each_different_permission_it_needs(
    connect, clock: Clock, terminal, opened: list[str], capsys
) -> None:
    client, api = connect("allowed")
    send = RefusedFor("AAAA-2222", "BBBB-3333", "CCCC-4444")

    assert permissions.with_permission(client, send, describe) == "values"

    pages = [f"https://app.example.test/allow/{c}" for c in ("AAAA-2222", "BBBB-3333", "CCCC-4444")]
    assert opened == pages and send.sent == 4
    assert [request.url.path.rsplit("/", 1)[-1] for request in api.requests] == [
        "AAAA-2222",
        "BBBB-3333",
        "CCCC-4444",
    ]
    assert capsys.readouterr().err.count("Allowed until") == 3


def test_a_fourth_permission_is_not_asked_for(connect, clock: Clock, terminal, opened) -> None:
    client, _api = connect("allowed")
    send = RefusedFor("AAAA-2222", "BBBB-3333", "CCCC-4444", "DDDD-5555")

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, send, describe)

    assert len(opened) == permissions.MAX_QUESTIONS == 3
    assert send.sent == 4
    assert raised.value.exit_code == 75
    assert "https://app.example.test/allow/DDDD-5555" in str(raised.value)


def test_without_a_terminal_every_question_shares_one_wait(connect, clock: Clock, capsys) -> None:
    client, _api = connect("pending", "pending", "allowed", "pending")
    send = RefusedFor("AAAA-2222", "BBBB-3333")

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, send, describe)

    assert sum(clock.waits) == 90
    assert "allow/BBBB-3333" in str(raised.value) and raised.value.exit_code == 75
    assert "Waiting for at most 81 seconds…" in capsys.readouterr().err


def test_a_second_refusal_does_not_ask_again(connect, clock: Clock, terminal, opened) -> None:
    client, _api = connect("allowed")
    send = Refused(times=2)

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, send, describe)

    assert send.sent == 2
    assert opened == [URL]
    assert raised.value.exit_code == 75
    assert str(raised.value) == f"Allow it at {URL}, then run the same command again."


@pytest.mark.parametrize("value", [None, "soon", "2026-12-23T15:32:00", 15])
def test_an_answer_without_a_usable_end_only_says_allowed(value: object) -> None:
    status = permissions.PermissionStatus("allowed", permissions._timestamp(value))

    assert permissions.allowed_message(status) == "Allowed."


# ── not allowed ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        ("denied", "CliPermissionDenied", "The request was denied in the browser."),
        (
            "expired",
            "CliPermissionExpired",
            "The request expired before anyone allowed it. Run the command again to ask for a "
            "new one.",
        ),
        (
            "ended",
            "CliPermissionEnded",
            "The permission was ended in the browser. Run the command again to ask for a new one.",
        ),
    ],
)
def test_a_request_that_is_over_ends_the_command(
    connect, clock: Clock, terminal, opened, status: str, code: str, message: str
) -> None:
    client, _api = connect("pending", status)
    send = Refused()

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, send, describe)

    assert send.sent == 1
    assert raised.value.exit_code == 1
    assert str(raised.value) == message
    assert raised.value.error_fields() == {
        "code": code,
        "permission_code": CODE,
        "permission_url": URL,
        "expires_at": EXPIRES_AT,
    }


def test_a_request_the_api_no_longer_knows_has_expired(connect, clock, terminal, opened) -> None:
    client, _api = connect(failure(404, "NotFound"))

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, Refused(), describe)

    assert raised.value.code == "CliPermissionExpired"


def test_without_a_terminal_the_wait_is_short_and_the_exit_status_is_temporary(
    connect, clock: Clock, opened: list[str], capsys
) -> None:
    client, _api = connect("pending")
    send = Refused()

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, send, describe)

    assert sum(clock.waits) == permissions.UNATTENDED_WAIT_SECONDS == 90
    assert opened == [] and send.sent == 1
    assert raised.value.exit_code == permissions.EXIT_PENDING == 75
    assert raised.value.code == "CliPermissionRequired"
    assert str(raised.value) == f"Allow it at {URL}, then run the same command again."
    assert "Waiting for at most 90 seconds…" in capsys.readouterr().err


def test_a_terminal_waits_past_ninety_seconds_but_not_for_ever(
    connect, clock: Clock, terminal, opened
) -> None:
    client, _api = connect("pending")

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, Refused(), describe)

    assert sum(clock.waits) == 15 * 60
    assert raised.value.code == "CliPermissionExpired"


def test_ctrl_c_says_that_the_request_stays_open(
    connect, clock: Clock, terminal, opened, capsys, monkeypatch
) -> None:
    client, _api = connect("pending")

    def interrupt(_seconds: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(clock, "sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        permissions.with_permission(client, Refused(), describe)

    assert capsys.readouterr().err.splitlines()[-1] == (
        f"Stopped waiting. Allow it at {URL}, then run the same command again."
    )


# ── polling ───────────────────────────────────────────────────────────────────


def test_a_failing_poll_is_tried_again_and_a_rate_limit_is_respected(
    connect, clock: Clock, terminal, opened
) -> None:
    client, api = connect(
        httpx.ConnectError("down"),
        failure(503, "ServiceUnavailable"),
        failure(429, "RateLimited", **{"Retry-After": "12"}),
        "a-later-status",
        "allowed",
    )

    assert permissions.with_permission(client, Refused(), describe) == "values"

    # Each failure is one request: the client does not retry on its own schedule.
    assert len(api.requests) == 5
    assert clock.waits == [3.0, 3.0, 6.0, 12.0, 3.0]


def test_a_refused_poll_ends_the_wait(connect, clock: Clock, terminal, opened) -> None:
    """The person can deny the request and sign this device out."""
    client, _api = connect(failure(401, "Unauthorized"))

    with pytest.raises(ApiError) as raised:
        permissions.with_permission(client, Refused(), describe)

    assert raised.value.status_code == 401


@pytest.mark.parametrize(
    ("interval", "used"), [(0, 2.0), (0.5, 2.0), (5, 5.0), (600, 30.0), (None, 2.0), (True, 2.0)]
)
def test_the_interval_stays_within_bounds(connect, interval: object, used: float) -> None:
    client, _api = connect("pending")

    request = permissions.permission_request(refusal(poll_interval_seconds=interval), client)

    assert request is not None and request.interval == used


# ── JSON output ───────────────────────────────────────────────────────────────


def test_json_output_keeps_stdout_empty_and_opens_no_browser(
    connect, clock: Clock, terminal, opened: list[str], capsys
) -> None:
    output.set_json(True)
    client, _api = connect("allowed")

    assert permissions.with_permission(client, Refused(), describe) == "values"

    captured = capsys.readouterr()
    assert captured.out == "" and opened == []
    asked, allowed = [json.loads(line) for line in captured.err.splitlines()]
    assert asked == {
        "level": "info",
        "message": (f"platform is a protected environment. Allow this device to read it: {URL}"),
        "permission_code": CODE,
        "permission_url": URL,
        "expires_at": EXPIRES_AT,
    }
    assert allowed == {
        "level": "info",
        "message": f"Allowed until {local_time(ALLOWED_UNTIL)}.",
    }


# ── the address ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("api_url", "url"),
    [
        ("https://api.example.test", URL),
        ("https://api-eu.example.test", f"https://app-eu.example.test/allow/{CODE}"),
        ("http://localhost:8000", f"http://localhost:5173/allow/{CODE}"),
        ("http://127.0.0.1:8000", f"http://localhost:5173/allow/{CODE}"),
    ],
)
def test_the_page_of_the_request_beside_the_api_is_accepted(api_url: str, url: str) -> None:
    client = ApiClient(api_url, "session")

    request = permissions.permission_request(refusal(permission_url=url), client)

    assert request is not None and request.url == url


@pytest.mark.parametrize(
    "url",
    [
        None,
        "",
        f"http://app.example.test/allow/{CODE}",
        f"https://app.example.com/allow/{CODE}",
        f"https://app.example.test.evil.test/allow/{CODE}",
        f"https://evil.test/allow/{CODE}",
        f"https://a.b.example.test/allow/{CODE}",
        f"https://user@app.example.test/allow/{CODE}",
        f"https://app.example.test:99999/allow/{CODE}",
        f"https://app.example.test/allow/{CODE}?next=https://evil.test",
        f"https://app.example.test/allow/{CODE}#x",
        "https://app.example.test/allow/AAAA-AAAA",
        f"https://app.example.test/redirect/{CODE}",
        f"https://app\x1b.example.test/allow/{CODE}",
        f"http://localhost:5173/allow/{CODE}",
        f"javascript://app.example.test/allow/{CODE}",
    ],
)
def test_any_other_address_is_neither_printed_nor_opened(
    connect, clock: Clock, terminal, opened: list[str], capsys, url: object
) -> None:
    client, api = connect("allowed")

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, Refused(permission_url=url), describe)

    assert raised.value.code == "InvalidResponse"
    assert raised.value.exit_code == 1
    assert opened == [] and api.requests == []
    assert capsys.readouterr().err == ""
    assert "http" not in str(raised.value)


@pytest.mark.parametrize("code", [None, "", "K7QF", "k7qf-2m9d", "K7QF-2M9D/..", 7])
def test_a_malformed_code_is_never_put_in_an_address(connect, clock: Clock, code: object) -> None:
    client, api = connect("allowed")

    with pytest.raises(CliPermissionError) as raised:
        permissions.with_permission(client, Refused(permission_code=code), describe)

    assert raised.value.code == "InvalidResponse"
    assert api.requests == []


# ── the browser ───────────────────────────────────────────────────────────────


class Browser:
    def __init__(self, name: str = "xdg-open") -> None:
        self.name = name
        self.opened: list[str] = []

    def open(self, url: str) -> bool:
        # What a launcher prints must not reach this command's result.
        os.write(1, b"Opening in existing browser session.\n")
        os.write(2, b"launcher warning\n")
        assert os.read(0, 1) == b""
        self.opened.append(url)
        return True


def test_the_browser_inherits_no_stream_of_this_command(monkeypatch, capfd) -> None:
    browser = Browser()
    monkeypatch.setattr(webbrowser, "get", lambda: browser)

    permissions._open_browser(URL)
    os.write(1, b"result\n")

    assert browser.opened == [URL]
    captured = capfd.readouterr()
    assert captured.out == "result\n" and captured.err == ""


def test_a_browser_that_draws_in_the_terminal_is_not_started(monkeypatch) -> None:
    browser = Browser("/usr/bin/w3m")
    monkeypatch.setattr(webbrowser, "get", lambda: browser)

    permissions._open_browser(URL)

    assert browser.opened == []


@pytest.mark.parametrize("failing", [webbrowser.Error("none"), OSError("denied")])
def test_no_browser_is_not_an_error(monkeypatch, failing: Exception) -> None:
    def get() -> Any:
        raise failing

    monkeypatch.setattr(webbrowser, "get", get)

    permissions._open_browser(URL)

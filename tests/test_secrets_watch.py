"""`rvs secrets run --watch`: revision checks, re-reads, and restarts.

Change detection is tested against stubs; the restart loop with real
programs; the command against the in-process fake of the API.
"""

import json
import os
import signal
import sys
import textwrap
import threading
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import httpx2 as httpx
import pytest
from rvs.auth.control import FEDERATION_TEMPORARY_EXIT_CODE, FederationError
from rvs.auth.stores import StoreUnreachableError
from rvs.cli import app
from rvs.client import ApiError
from rvs.secrets import commands as commands_mod
from rvs.secrets import watch as watch_mod
from rvs.secrets.api import Bundle, BundleEntry
from rvs.secrets.envpolicy import ChildEnvironment
from rvs.secrets.errors import ErrorContext, SecretsError
from rvs.subprocesses import ChildStatus
from secrets_fakes import DEV_REF, PERSONAL_PAT, PROJECT_REF, STAGING_REF, api_error
from typer.testing import CliRunner


if TYPE_CHECKING:
    from pathlib import Path

    from secrets_fakes import FakeSecretsApi


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
runner = CliRunner()


def bundle(revision: dict[str, Any], *entries: tuple[str, str]) -> Bundle:
    return Bundle(
        entries=tuple(BundleEntry(key, value, "/") for key, value in entries),
        environment={"environment_ref": DEV_REF, "slug": "dev"},
        revision=revision,
        project={"ref": PROJECT_REF},
    )


def listing(poll_after: float = 0, **revisions: int) -> dict[str, Any]:
    """A ``POST /revisions`` answer for the project."""
    refs = {"dev": DEV_REF, "staging": STAGING_REF}
    return {
        "items": [
            {
                "project": {"ref": PROJECT_REF, "name": "payments-api"},
                "environments": [
                    {"ref": refs[slug], "slug": slug, "revision": revision}
                    for slug, revision in revisions.items()
                ],
            }
        ],
        "poll_after_seconds": poll_after,
    }


def flat(text: str) -> str:
    return " ".join(text.split())


# ── revisions ─────────────────────────────────────────────────────────────────


def test_a_read_names_the_revision_of_every_visited_environment() -> None:
    read = bundle({DEV_REF: 7, STAGING_REF: 2})

    assert watch_mod.read_revisions(read) == {DEV_REF: 7, STAGING_REF: 2}


@pytest.mark.parametrize("revision", [{}, {DEV_REF: True}, {DEV_REF: "7"}, {"": 7}])
def test_a_read_without_usable_revisions_cannot_be_watched(revision: dict) -> None:
    with pytest.raises(SecretsError) as caught:
        watch_mod.read_revisions(bundle(revision))

    assert caught.value.code == "InvalidResponse"


def test_a_read_without_a_project_cannot_be_watched() -> None:
    read = Bundle(entries=(), environment={}, revision={DEV_REF: 7}, project={})

    with pytest.raises(SecretsError):
        watch_mod.read_revisions(read)


def test_listed_revisions_skip_what_is_not_an_environment() -> None:
    answer = listing(dev=7, staging=2)
    answer["items"][0]["environments"] += [
        "junk",
        {"ref": None, "revision": 3},
        {"ref": "se_x", "revision": False},
    ]
    answer["items"].insert(0, {"project": {"ref": "sp_other234"}, "environments": []})

    listed = watch_mod.listed_revisions(answer, PROJECT_REF)

    assert listed.revisions == {DEV_REF: 7, STAGING_REF: 2}
    assert listed.slugs == {DEV_REF: "dev", STAGING_REF: "staging"}
    assert listed.found
    with pytest.raises(SecretsError):
        watch_mod.listed_revisions({"items": None}, PROJECT_REF)


def test_a_project_left_out_of_the_answer_is_not_found() -> None:
    listed = watch_mod.listed_revisions({"items": [], "poll_after_seconds": 5}, PROJECT_REF)

    assert (listed.found, listed.revisions, listed.poll_after) == (False, {}, 5.0)
    with pytest.raises(SecretsError) as caught:
        watch_mod.watched(StubApi([{"items": []}]), PROJECT_REF, [DEV_REF])  # type: ignore[arg-type]
    assert caught.value.code == "NotFound"


@pytest.mark.parametrize(
    ("poll_after", "expected"), [(12, 12.0), (2.5, 2.5), (-1, 0.0), (True, 0.0), (10**9, 300.0)]
)
def test_the_poll_floor_is_read_within_bounds(poll_after: object, expected: float) -> None:
    answer = listing(dev=7)
    answer["poll_after_seconds"] = poll_after

    assert watch_mod.listed_revisions(answer, PROJECT_REF).poll_after == expected


def test_only_a_newer_revision_of_a_visited_environment_is_a_change() -> None:
    revisions = watch_mod.Revisions({DEV_REF: 7})

    assert not revisions.changed({DEV_REF: 7, STAGING_REF: 50})
    assert not revisions.changed({DEV_REF: 6})  # an answer that lags behind the read
    assert not revisions.changed({})  # the environment is no longer listed
    assert revisions.changed({DEV_REF: 8})


def test_a_read_replaces_the_visited_set_and_a_failure_waits_for_the_next_change() -> None:
    revisions = watch_mod.Revisions({DEV_REF: 7})

    revisions.read_at({DEV_REF: 8, STAGING_REF: 2})
    assert revisions.changed({DEV_REF: 8, STAGING_REF: 3})

    revisions.seen({DEV_REF: 9, STAGING_REF: 1})
    assert revisions.baseline == {DEV_REF: 9, STAGING_REF: 2}
    assert not revisions.changed({DEV_REF: 9, STAGING_REF: 2})


# ── checks ────────────────────────────────────────────────────────────────────


@dataclass
class StubApi:
    answers: list[dict[str, Any] | Exception] = field(default_factory=list)
    calls: int = 0
    asked: list[list[str]] = field(default_factory=list)

    def revisions(self, project: str, environments: list[str]) -> dict[str, Any]:
        assert project == PROJECT_REF
        self.asked.append(list(environments))
        self.calls += 1
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


@dataclass
class Checks:
    api: StubApi
    reads: list[Bundle | Exception]
    read_count: int = 0
    refused: bool = False
    etags: list[str | None] = field(default_factory=list)

    def read(self, etag: str | None) -> Bundle:
        self.read_count += 1
        self.etags.append(etag)
        found = self.reads.pop(0)
        if isinstance(found, Exception):
            raise found
        return found

    def prepare(self, read: Bundle) -> ChildEnvironment:
        if self.refused:
            raise SecretsError("NODE_OPTIONS is refused.", code="ProtectedVariable")
        return ChildEnvironment(dict(read.pairs()), replaced=[], non_posix=[])

    def watch(self, *initial: tuple[str, str]) -> watch_mod.SecretsWatch:
        return watch_mod.SecretsWatch(
            api=self.api,  # type: ignore[arg-type]
            project_ref=PROJECT_REF,
            context=ErrorContext(),
            read=self.read,
            prepare=self.prepare,
            current=ChildEnvironment(dict(initial), replaced=[], non_posix=[]),
            revisions=watch_mod.Revisions({DEV_REF: 7}),
            interval=10.0,
        )


def test_an_unchanged_revision_reads_no_values() -> None:
    checks = Checks(StubApi([listing(dev=7), listing(dev=7)]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.check() is None
    assert (checks.api.calls, checks.read_count) == (2, 0)


def test_a_newer_revision_reads_once_and_restarts_with_the_new_values() -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8)]),
        reads=[bundle({DEV_REF: 8, STAGING_REF: 1}, ("TOKEN", "two"))],
    )
    watch = checks.watch(("TOKEN", "one"))

    child = watch.check()

    assert child is not None and child.variables == {"TOKEN": "two"}
    assert watch.current is child
    assert watch.check() is None
    assert checks.read_count == 1
    assert watch.revisions.baseline == {DEV_REF: 8, STAGING_REF: 1}


def test_a_change_elsewhere_costs_a_read_but_no_restart() -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8)]), reads=[bundle({DEV_REF: 8}, ("TOKEN", "one"))]
    )
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.check() is None
    assert checks.read_count == 1


def test_a_re_read_sends_the_last_etag_and_not_modified_keeps_the_program() -> None:
    unchanged = Bundle(
        entries=(),
        environment={},
        revision={DEV_REF: 8},
        project={},
        etag="b2-2",
        not_modified=True,
    )
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=9)]),
        reads=[unchanged, bundle({DEV_REF: 9}, ("TOKEN", "two"))],
    )
    watch = checks.watch(("TOKEN", "one"))
    watch.etag = "b2-1"

    assert watch.check() is None
    assert watch.revisions.baseline == {DEV_REF: 8}
    child = watch.check()

    assert child is not None and child.variables == {"TOKEN": "two"}
    # not_modified carries no values: the program keeps its own and its ETag stays.
    assert checks.etags == ["b2-1", "b2-1"]


def test_the_service_s_poll_floor_slows_the_checks() -> None:
    checks = Checks(StubApi([listing(poll_after=30, dev=7), listing(dev=7)]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    watch.check()
    assert watch.delay == 30
    watch.check()
    assert watch.delay == 10
    assert checks.api.asked == [[DEV_REF], [DEV_REF]]


def test_a_failed_read_keeps_the_values_until_the_next_change(capsys) -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8), listing(dev=9)]),
        reads=[
            ApiError(404, {"code": "NotFound", "message": "Not found."}),
            bundle({DEV_REF: 9}, ("TOKEN", "three")),
        ],
    )
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.check() is None
    child = watch.check()

    assert child is not None and child.variables == {"TOKEN": "three"}
    assert checks.read_count == 2
    err = flat(capsys.readouterr().err)
    assert "The secrets changed, but reading them failed:" in err
    assert "The program keeps its values until the next change." in err


def test_a_read_that_fails_for_a_passing_reason_is_tried_again(capsys) -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8), listing(dev=8)]),
        reads=[
            httpx.ConnectError("refused"),
            ApiError(503, {"code": "Unavailable"}),
            bundle({DEV_REF: 8}, ("TOKEN", "two")),
        ],
    )
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.delay == 10
    assert watch.check() is None
    assert watch.delay == 20  # the wait doubles while checks fail
    child = watch.check()

    assert child is not None and child.variables == {"TOKEN": "two"}
    assert watch.delay == 10
    assert checks.read_count == 3
    err = flat(capsys.readouterr().err)
    assert err.count("reading them failed") == 1
    assert "rvs tries again in 10 seconds" in err
    assert "Read the changed secrets." in err


@pytest.mark.parametrize(
    "failure",
    [
        FederationError(
            "Ravenstash could not exchange the token; retry later.",
            code="WorkloadIssuerUnavailable",
            exit_code=FEDERATION_TEMPORARY_EXIT_CODE,
        ),
        StoreUnreachableError("The OS keyring did not answer."),
    ],
    ids=["temporary-exchange", "store"],
)
def test_a_temporary_sign_in_failure_does_not_skip_the_change(failure: Exception, capsys) -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8)]),
        reads=[failure, bundle({DEV_REF: 8}, ("TOKEN", "two"))],
    )
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    # The revision is not marked as seen: the next check reads the change again.
    assert watch.revisions.baseline == {DEV_REF: 7}
    child = watch.check()

    assert child is not None and child.variables == {"TOKEN": "two"}
    assert checks.read_count == 2
    err = flat(capsys.readouterr().err)
    assert str(failure) in err
    assert "rvs tries again in 10 seconds" in err
    assert "until the next change" not in err


def test_a_refused_exchange_waits_for_the_next_change(capsys) -> None:
    refused = FederationError(
        "Ravenstash refused this job's OIDC token.", code="WorkloadTrustDenied"
    )
    checks = Checks(StubApi([listing(dev=8), listing(dev=8)]), reads=[refused])
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.check() is None

    assert checks.read_count == 1
    assert watch.revisions.baseline == {DEV_REF: 8}
    assert "The program keeps its values until the next change." in flat(capsys.readouterr().err)


# ── permission in the browser ─────────────────────────────────────────────────


@dataclass
class StatusRoute:
    """The status route of a permission request, as the client the watch uses."""

    answers: list[str | Exception]
    api_url: str = "https://api.example.test"
    paths: list[str] = field(default_factory=list)

    def poll(self, path: str, *, timeout: float) -> httpx.Response:
        self.paths.append(path)
        found = self.answers.pop(0)
        if isinstance(found, Exception):
            raise found
        until = "2026-12-23T15:32:00Z" if found == "allowed" else None
        return httpx.Response(200, json={"status": found, "allowed_until": until})


def needs_permission(**details: object) -> ApiError:
    return ApiError(
        403,
        {
            "code": "CliPermissionRequired",
            "permission_code": "K7QF-2M9D",
            "permission_url": "https://app.example.test/allow/K7QF-2M9D",
            "environment_refs": [DEV_REF],
            "actions": ["read"],
            **details,
        },
    )


def test_a_watch_never_waits_for_the_browser(capsys) -> None:
    api = StubApi([listing(dev=8), listing(dev=8)])
    api.client = StatusRoute(["pending", "allowed"])  # type: ignore[attr-defined]
    checks = Checks(api, [needs_permission(), bundle({DEV_REF: 8}, ("A", "two"))])
    watch = checks.watch(("A", "one"))
    watch.context.environment = "dev"

    assert watch.api.asks_permission is False
    assert watch.check() is None
    shown = capsys.readouterr()
    assert shown.out == ""
    assert "reading them needs your permission in the browser" in flat(shown.err)
    assert (
        "dev is a protected environment. Allow this device to read it: "
        "https://app.example.test/allow/K7QF-2M9D\n"
    ) in shown.err
    # Not answered yet: one status request, no values and no revisions.
    assert watch.check() is None
    assert (checks.read_count, api.calls) == (1, 1)
    assert capsys.readouterr().err == ""

    child = watch.check()

    assert child is not None and child.variables == {"A": "two"}
    assert "Allowed until" in capsys.readouterr().err
    assert watch.delay == 10.0
    assert api.client.paths == ["/v0/platform/auth/cli-permissions/K7QF-2M9D"] * 2  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("denied", "The request was denied in the browser."),
        ("expired", "The request expired before anyone allowed it."),
        (ApiError(404, {"code": "NotFound"}), "The request expired before anyone allowed it."),
        ("ended", "The permission was ended in the browser."),
        (ApiError(401, {"code": "Unauthorized"}), "Your sign-in is no longer valid"),
    ],
)
def test_a_permission_that_is_over_waits_for_the_next_change(
    capsys, answer: str | Exception, message: str
) -> None:
    api = StubApi([listing(dev=8), listing(dev=8), listing(dev=9)])
    api.client = StatusRoute([answer])  # type: ignore[attr-defined]
    checks = Checks(api, [needs_permission(), bundle({DEV_REF: 9}, ("A", "three"))])
    watch = checks.watch(("A", "one"))

    assert [watch.check(), watch.check(), watch.check()] == [None, None, None]
    shown = flat(capsys.readouterr().err)
    assert message in shown
    assert "The program keeps its values until the next change." in shown
    assert checks.read_count == 1

    child = watch.check()

    assert child is not None and child.variables == {"A": "three"}


def test_a_watched_read_asks_for_each_different_permission_it_needs(capsys) -> None:
    second = needs_permission(
        permission_code="AAAA-2222", permission_url="https://app.example.test/allow/AAAA-2222"
    )
    api = StubApi([listing(dev=8), listing(dev=8), listing(dev=8)])
    api.client = StatusRoute(["allowed", "allowed"])  # type: ignore[attr-defined]
    checks = Checks(api, [needs_permission(), second, bundle({DEV_REF: 8}, ("A", "two"))])
    watch = checks.watch(("A", "one"))

    assert [watch.check(), watch.check()] == [None, None]
    child = watch.check()

    assert child is not None and child.variables == {"A": "two"}
    shown = capsys.readouterr().err
    assert "allow/K7QF-2M9D" in shown and "allow/AAAA-2222" in shown
    assert watch.asked == set()


def test_a_watched_read_never_asks_for_the_same_permission_twice(capsys) -> None:
    api = StubApi([listing(dev=8), listing(dev=8), listing(dev=8)])
    api.client = StatusRoute(["allowed"])  # type: ignore[attr-defined]
    checks = Checks(api, [needs_permission(), needs_permission()])
    watch = checks.watch(("A", "one"))

    assert [watch.check(), watch.check(), watch.check()] == [None, None, None]
    shown = flat(capsys.readouterr().err)
    assert shown.count("is a protected environment.") == 1
    assert (
        "reading them still needs a permission: https://app.example.test/allow/K7QF-2M9D The "
        "program keeps its values until the next change."
    ) in shown
    assert checks.read_count == 2


def test_a_permission_status_that_cannot_be_read_is_asked_again(capsys) -> None:
    api = StubApi([listing(dev=8), listing(dev=8)])
    api.client = StatusRoute(  # type: ignore[attr-defined]
        [httpx.ConnectError("down"), ApiError(503, {"code": "ServiceBusy"}), "allowed"]
    )
    checks = Checks(api, [needs_permission(), bundle({DEV_REF: 8}, ("A", "two"))])
    watch = checks.watch(("A", "one"))

    assert [watch.check(), watch.check(), watch.check()] == [None, None, None]
    assert watch.delay == 20.0
    child = watch.check()

    assert child is not None and child.variables == {"A": "two"}


def test_a_permission_page_that_is_not_ours_is_not_shown(capsys) -> None:
    refusal = needs_permission(permission_url="https://evil.test/allow/K7QF-2M9D")
    api = StubApi([listing(dev=8), listing(dev=8)])
    api.client = StatusRoute([])  # type: ignore[attr-defined]
    checks = Checks(api, [refusal])
    watch = checks.watch(("A", "one"))

    assert [watch.check(), watch.check()] == [None, None]
    shown = flat(capsys.readouterr().err)
    assert "evil.test" not in shown
    assert "The program keeps its values until the next change." in shown


def test_failing_checks_back_off_up_to_five_minutes() -> None:
    failure = httpx.ConnectError("refused")
    checks = Checks(StubApi([failure] * 8 + [listing(dev=7)]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    delays = []
    for _ in range(9):
        watch.check()
        delays.append(watch.delay)

    assert delays == [10, 20, 40, 80, 160, 300, 300, 300, 10]


def test_a_retry_after_is_capped_at_five_minutes() -> None:
    limited = ApiError(429, {"code": "RateLimited"}, retry_after=86_400)
    checks = Checks(StubApi([limited]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    watch.check()

    assert watch.delay == watch_mod.BACKOFF_MAX_SECONDS


def test_an_environment_that_drops_out_of_the_project_is_reported_once(capsys) -> None:
    checks = Checks(StubApi([listing(staging=1), listing(staging=1), listing(dev=7)]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    for _ in range(3):
        assert watch.check() is None

    err = flat(capsys.readouterr().err)
    assert err.count(f"The project no longer lists the environment {DEV_REF}") == 1
    assert "The program keeps its values." in err


def test_a_read_with_a_malformed_answer_keeps_the_values(capsys) -> None:
    checks = Checks(StubApi([listing(dev=8)]), reads=[bundle({}, ("TOKEN", "two"))])
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert "reading them failed" in flat(capsys.readouterr().err)


def test_refused_new_values_keep_the_program_and_are_not_read_again(capsys) -> None:
    checks = Checks(
        StubApi([listing(dev=8), listing(dev=8)]), reads=[bundle({DEV_REF: 8}, ("TOKEN", "two"))]
    )
    checks.refused = True
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.check() is None
    assert checks.read_count == 1
    assert "the program is not restarted: NODE_OPTIONS is refused." in flat(capsys.readouterr().err)


def test_a_failing_check_warns_once_and_honors_a_long_retry_after(capsys) -> None:
    limited = ApiError(429, {"code": "RateLimited"}, retry_after=30)
    checks = Checks(StubApi([limited, httpx.ConnectError("refused"), listing(dev=7)]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None
    assert watch.delay == 30
    assert watch.check() is None
    assert watch.delay == 20
    assert watch.check() is None
    assert watch.delay == 10

    err = flat(capsys.readouterr().err)
    assert err.count("Cannot check the secrets for changes") == 1
    assert "rvs tries again in 30 seconds" in err
    assert "Checking the secrets for changes again." in err


def test_an_unexpected_failure_is_named_by_its_type_only(capsys) -> None:
    checks = Checks(StubApi([RuntimeError("planted-value-0193d0e2")]), reads=[])
    watch = checks.watch(("TOKEN", "one"))

    assert watch.check() is None

    err = flat(capsys.readouterr().err)
    assert "Unexpected RuntimeError." in err
    assert "planted-value" not in err


# ── the restart loop ──────────────────────────────────────────────────────────


PROGRAM = textwrap.dedent(
    """\
    import os, signal, sys, time

    log, mode = sys.argv[1], os.environ.get("MODE", "wait")


    def write(text):
        with open(log, "a") as handle:
            handle.write(text + "\\n")


    def on_term(signum, frame):
        time.sleep(0.3)
        sys.exit(9)


    def on_usr1(signum, frame):
        write("usr1")
        sys.exit(0)


    # Handlers first: a test signals the program once it logged its start.
    if mode == "stubborn":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if mode == "slow":
        signal.signal(signal.SIGTERM, on_term)
    if mode == "usr1":
        signal.signal(signal.SIGUSR1, on_usr1)
    write(f"start {mode}")
    if mode == "exit":
        sys.exit(int(os.environ["CODE"]))
    if mode == "soon":
        time.sleep(0.2)
        sys.exit(6)
    while True:
        time.sleep(0.05)
    """
)


def wait_for_starts(log: Path, count: int) -> None:
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if (
            log.exists()
            and sum(line.startswith("start") for line in log.read_text().splitlines()) >= count
        ):
            return
        time.sleep(0.01)
    raise AssertionError(f"{count} program starts were never logged")


@dataclass
class ScriptedWatch:
    """A watch whose checks run *steps* in turn; each returns an environment or None.

    Each check first waits until the running program logged its start, so
    its signal handlers are in place.
    """

    steps: list[Any]
    delay: float = 0.05
    checks: int = 0
    log: Path | None = None
    started: int = 1

    def check(self) -> dict[str, str] | None:
        self.checks += 1
        if self.log is not None:
            wait_for_starts(self.log, self.started)
        if not self.steps:
            return None
        step = self.steps.pop(0)
        environment = step() if callable(step) else step
        if environment is not None:
            self.started += 1
        return environment


@pytest.fixture
def script(tmp_path: Path) -> tuple[Path, Path]:
    program = tmp_path / "program.py"
    program.write_text(PROGRAM, encoding="utf-8")
    return program, tmp_path / "log.txt"


def supervise(script: tuple[Path, Path], first: dict[str, str], watch: ScriptedWatch, **kwargs):
    program, log = script
    watch.log = log
    restarts: list[str] = []

    def start(environment: dict[str, str]):
        return watch_mod.start_program(
            [sys.executable, str(program), str(log)], {**os.environ, **environment}
        )

    status = watch_mod.supervise(
        start, first, watch, restarting=lambda: restarts.append("restart"), **kwargs
    )
    return status, restarts, log.read_text().splitlines()


@POSIX
def test_a_program_that_exits_on_its_own_ends_the_watch(script) -> None:
    def late_change() -> dict[str, str]:
        # Only on a slow machine is there a check before the program exits.
        time.sleep(2)
        return {"MODE": "wait"}

    watch = ScriptedWatch([late_change])

    status, restarts, log = supervise(script, {"MODE": "exit", "CODE": "3"}, watch)

    assert status == ChildStatus(exit_code=3)
    assert (restarts, log) == ([], ["start exit"])


@POSIX
def test_a_change_restarts_the_program_with_its_new_environment(script) -> None:
    watch = ScriptedWatch([None, {"MODE": "exit", "CODE": "0"}])

    status, restarts, log = supervise(script, {"MODE": "wait"}, watch)

    assert status == ChildStatus(exit_code=0)
    assert restarts == ["restart"]
    assert log == ["start wait", "start exit"]


@POSIX
def test_rvs_stops_the_program_when_it_ends_unexpectedly(script) -> None:
    # Writing the restart note fails, as with a closed standard error.
    program, log = script
    watch = ScriptedWatch([{"MODE": "wait"}], log=log)
    started: list[Any] = []

    def start(environment: dict[str, str]):
        process = watch_mod.start_program(
            [sys.executable, str(program), str(log)], {**os.environ, **environment}
        )
        started.append(process)
        return process

    def restarting() -> None:
        raise BrokenPipeError(32, "Broken pipe")

    with pytest.raises(BrokenPipeError):
        watch_mod.supervise(start, {"MODE": "wait"}, watch, restarting=restarting)

    [process] = started
    assert process.returncode is not None


def test_a_windows_restart_ends_the_program_with_the_processes_it_started(
    monkeypatch, tmp_path: Path
) -> None:
    taskkill = tmp_path / "System32" / "taskkill.exe"
    taskkill.parent.mkdir()
    taskkill.write_bytes(b"")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    ran: list[list[str]] = []

    def run(argv, **kwargs):
        assert "env" in kwargs
        ran.append(argv)

    @dataclass
    class Process:
        pid: int = 4242
        terminated: bool = False

        def poll(self) -> int | None:
            return None

        def terminate(self) -> None:
            self.terminated = True

    monkeypatch.setattr(watch_mod.subprocess, "run", run)
    process = Process()

    watch_mod._end_tree(process)  # type: ignore[arg-type]

    assert ran == [[str(taskkill), "/T", "/F", "/PID", "4242"]]
    assert process.terminated  # the program itself, whatever taskkill did


@POSIX
def test_a_program_that_ignores_sigterm_is_killed_after_the_timeout(script) -> None:
    watch = ScriptedWatch([{"MODE": "exit", "CODE": "5"}])

    started = time.monotonic()
    status, _restarts, log = supervise(script, {"MODE": "stubborn"}, watch, stop_timeout=0.3)

    assert time.monotonic() - started >= 0.3
    assert status == ChildStatus(exit_code=5)
    assert log == ["start stubborn", "start exit"]


@POSIX
def test_a_stop_request_ends_the_watch_without_a_restart(script) -> None:
    def stop_then_change() -> dict[str, str]:
        os.kill(os.getpid(), signal.SIGTERM)
        return {"MODE": "exit", "CODE": "0"}

    watch = ScriptedWatch([stop_then_change])

    status, restarts, log = supervise(script, {"MODE": "wait"}, watch)

    assert status == ChildStatus(signal=signal.SIGTERM)
    assert (restarts, log) == ([], ["start wait"])


@POSIX
def test_a_stop_request_during_a_restart_starts_nothing(script) -> None:
    program, log = script
    watch = ScriptedWatch([{"MODE": "exit", "CODE": "0"}], log=log)

    def start(environment: dict[str, str]):
        return watch_mod.start_program(
            [sys.executable, str(program), str(log)], {**os.environ, **environment}
        )

    status = watch_mod.supervise(
        start,
        {"MODE": "wait"},
        watch,
        restarting=lambda: os.kill(os.getpid(), signal.SIGTERM),
    )

    assert status == ChildStatus(signal=signal.SIGTERM)
    assert log.read_text().splitlines() == ["start wait"]


@POSIX
def test_a_program_that_exits_during_a_check_is_not_restarted(script) -> None:
    def slow_change() -> dict[str, str]:
        time.sleep(0.5)
        return {"MODE": "exit", "CODE": "0"}

    watch = ScriptedWatch([slow_change])

    status, restarts, log = supervise(script, {"MODE": "soon"}, watch)

    assert status == ChildStatus(exit_code=6)
    assert (restarts, log) == ([], ["start soon"])


@POSIX
def test_after_a_stop_request_the_watch_only_waits(script) -> None:
    def stop() -> None:
        os.kill(os.getpid(), signal.SIGTERM)

    watch = ScriptedWatch([stop, {"MODE": "exit", "CODE": "0"}])

    status, restarts, log = supervise(script, {"MODE": "slow"}, watch)

    assert status == ChildStatus(exit_code=9)
    assert watch.checks == 1
    assert (restarts, log) == ([], ["start slow"])


@POSIX
def test_sigusr1_reaches_the_running_program(script) -> None:
    def send() -> None:
        os.kill(os.getpid(), signal.SIGUSR1)

    watch = ScriptedWatch([send])

    status, _restarts, log = supervise(script, {"MODE": "usr1"}, watch)

    assert status == ChildStatus(exit_code=0)
    assert log == ["start usr1", "usr1"]


@POSIX
def test_as_pid_1_the_loop_waits_by_polling_and_still_kills_on_timeout(monkeypatch, script) -> None:
    # Reaping a real orphan would need rvs to be PID 1 or a subreaper.
    monkeypatch.setattr(watch_mod.os, "getpid", lambda: 1)
    watch = ScriptedWatch([{"MODE": "exit", "CODE": "4"}])

    status, _restarts, log = supervise(script, {"MODE": "stubborn"}, watch, stop_timeout=0.2)

    assert status == ChildStatus(exit_code=4)
    assert log == ["start stubborn", "start exit"]


# ── rvs secrets run --watch ───────────────────────────────────────────────────


RECORDER = textwrap.dedent(
    """\
    import os, sys, time

    value = os.environ.get("VALUE", "")
    with open(sys.argv[1], "a") as handle:
        handle.write(value + "\\n")
    if value == "two":
        sys.exit(4)
    if value == "exit":
        sys.exit(7)
    while True:
        time.sleep(0.05)
    """
)


@pytest.fixture
def token(monkeypatch, fake_api: FakeSecretsApi) -> FakeSecretsApi:
    monkeypatch.setenv("RVS_TOKEN", PERSONAL_PAT)
    return fake_api


@pytest.fixture
def recorder(tmp_path: Path) -> tuple[list[str], Path]:
    program = tmp_path / "recorder.py"
    program.write_text(RECORDER, encoding="utf-8")
    log = tmp_path / "values.txt"
    return [sys.executable, str(program), str(log)], log


def invoke(*arguments: str):
    return runner.invoke(app, ["secrets", "run", *arguments])


def paths(fake: FakeSecretsApi) -> list[str]:
    return [request.url.path.removeprefix("/v0/secrets/") for request in fake.secrets_requests()]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["--watch-interval", "30"], "--watch-interval needs --watch."),
        (["--watch", "--watch-interval", "4"], "4 is not in the range x>=5"),
    ],
)
def test_watch_usage_errors_exit_2_before_any_request(
    token: FakeSecretsApi, arguments: list[str], message: str
) -> None:
    result = invoke(*SELECT, *arguments, "--", "true")

    assert result.exit_code == 2
    assert message in flat(result.output)
    assert token.secrets_requests() == []


@POSIX
def test_watch_checks_the_revisions_once_before_the_program_starts(
    token: FakeSecretsApi, recorder: tuple[list[str], Path]
) -> None:
    program, log = recorder
    token.entries = [("VALUE", "exit", "/")]

    result = invoke(*SELECT, "--watch", "--", *program)

    assert result.exit_code == 7, result.output
    # The revisions of the environments the read visited, never a second read of values.
    assert paths(token) == ["bundle", "revisions"]
    [poll] = [
        json.loads(r.content) for r in token.secrets_requests() if r.url.path.endswith("/revisions")
    ]
    assert poll == {"targets": [{"project": PROJECT_REF, "environments": [DEV_REF]}]}
    assert log.read_text().splitlines() == ["exit"]
    assert "Watching the environment dev every 10 seconds" in flat(result.output)


def test_a_watch_that_cannot_check_never_starts_the_program(
    token: FakeSecretsApi, recorder: tuple[list[str], Path]
) -> None:
    program, log = recorder
    token.entries = [("VALUE", "exit", "/")]
    token.replies = [
        httpx.Response(200, json=_bundle_reply()),
        api_error(403, "Forbidden", "Access denied."),
    ]

    result = invoke(*SELECT, "--watch", "--", *program)

    assert result.exit_code == 1
    assert not log.exists()


def _bundle_reply() -> dict[str, Any]:
    from secrets_fakes import bundle_answer

    return bundle_answer(
        [("VALUE", "exit", "/")], {"keys": None, "paths": ["/"], "client": {"name": "rvs"}}
    )


@POSIX
def test_run_watch_restarts_the_program_when_a_revision_grows(
    monkeypatch, token: FakeSecretsApi, recorder: tuple[list[str], Path]
) -> None:
    program, log = recorder
    monkeypatch.setattr(commands_mod, "WATCH_INTERVAL_DEFAULT", 0.05)
    token.entries = [("VALUE", "one", "/")]
    token.dev_revision = 7

    def change_when_started() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().splitlines() == ["one"]:
                token.entries = [("VALUE", "two", "/")]
                token.dev_revision = 8
                return
            time.sleep(0.02)

    changer = threading.Thread(target=change_when_started)
    changer.start()
    result = invoke(*SELECT, "--watch", "--", *program)
    changer.join()

    assert result.exit_code == 4, result.output
    assert log.read_text().splitlines() == ["one", "two"]
    assert paths(token).count("bundle") == 2
    assert "The secrets changed; restarting" in flat(result.output)
    reads = [b for b in token.bodies() if b and "client" in b]
    for body in reads:
        assert body["client"] == {"name": "rvs", "action": "run"}
    # The re-read sends the first read's ETag; the revision changed, so values come back.
    assert "if_none_match" not in reads[0]
    assert reads[1]["if_none_match"].startswith("b2-0007")
    # The first read names the environment as given; a re-read by reference, which a
    # rename keeps.
    assert [(body["project"], body["environment"]) for body in reads] == [
        (PROJECT_REF, "dev"),
        (PROJECT_REF, DEV_REF),
    ]


@POSIX
def test_a_program_that_cannot_start_again_ends_run_like_a_shell(
    monkeypatch, token: FakeSecretsApi, tmp_path: Path
) -> None:
    monkeypatch.setattr(commands_mod, "WATCH_INTERVAL_DEFAULT", 0.05)
    log = tmp_path / "values.txt"
    program = tmp_path / "server"
    program.write_text(f'#!/bin/sh\necho "$VALUE" >> {log}\nexec sleep 30\n', encoding="utf-8")
    program.chmod(0o755)
    token.entries = [("VALUE", "one", "/")]
    token.dev_revision = 7

    def remove_when_started() -> None:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if log.exists() and log.read_text().splitlines() == ["one"]:
                program.unlink()
                token.entries = [("VALUE", "two", "/")]
                token.dev_revision = 8
                return
            time.sleep(0.02)

    remover = threading.Thread(target=remove_when_started)
    remover.start()
    result = invoke(*SELECT, "--watch", "--", str(program))
    remover.join()

    assert result.exit_code == 127, result.output
    assert f"Command not found: {program}" in flat(result.output)

"""Job logs: `rvs ci run view --log` and `rvs ci run watch`."""

import json

import httpx2
import pytest
from ci_support import (
    JOB_ID,
    JOB_REF,
    OTHER_JOB_REF,
    REVIEW_URL,
    RUN_ID,
    RUN_REF,
    STEP_IDS,
    error,
    job,
    log,
    one_run,
    page,
    running,
    step,
)
from code_support import validate_output
from rvs.ci import logs
from rvs.ci.logs import LogLine, LogReader, readable


TIME = "2026-12-24T09:00:03.1234567Z "


class FakeCi:
    """The two calls of a :class:`LogReader`: a job, and answers of its log."""

    def __init__(self, *answers, jobs=()):
        self.answers = list(answers)
        self.jobs = list(jobs)
        self.asked = []

    def get(self, *parts, params=None):
        self.asked.append((parts, params))
        return self.answers.pop(0) if parts[-1] == "log" else self.jobs.pop(0)


def texts(lines):
    return [line.text for line in lines]


# ── The reader ───────────────────────────────────────────────────────────────


def test_a_line_that_came_live_is_not_given_again_from_the_stored_log():
    ci = FakeCi(
        log((2, 1, ["one", "two"], False)),
        log((2, 1, ["one", "two", "three"], True), following="later"),
        log((2, 3, ["three", "four"], True), complete=True),
    )
    reader = LogReader(ci, job(**running()))

    assert texts(reader.read(8)) == ["one", "two"]
    assert texts(reader.read(8)) == ["three"]
    assert texts(reader.read(99)) == ["four"]
    assert reader.complete
    assert [params for _, params in ci.asked] == [
        {"wait": 8},
        {"after": "next", "wait": 8},
        {"after": "later", "wait": 8},
    ]


def test_a_gap_of_the_live_log_is_counted_once():
    ci = FakeCi(log((2, 1, ["one"], False), (2, 5, ["five", "six"], False)))
    lines = LogReader(ci, job(**running())).read()

    assert [(line.text, line.skipped) for line in lines] == [("one", 0), ("five", 3), ("six", 0)]


def test_steps_count_their_own_lines():
    ci = FakeCi(log((1, 1, ["a", "b"], True), (2, 1, ["c"], True)))
    reader = LogReader(ci, job())

    assert [(reader.step_name(line.step), line.text) for line in reader.read()] == [
        ("Set up job", "a"),
        ("Set up job", "b"),
        ("Test", "c"),
    ]


def test_a_new_step_is_looked_up_once_for_each_answer():
    ci = FakeCi(
        log((2, 1, ["a", "b"], False), (1, 1, ["c"], False)),
        jobs=[job(steps=[step(2, "Test")])],
    )
    reader = LogReader(ci, job(steps=[]))

    names = [reader.step_name(line.step) for line in reader.read()]

    assert names == ["Test", "Test", logs.UNKNOWN_STEP]
    assert len(ci.asked) == 2


def test_a_log_whose_end_never_comes_ends():
    ci = FakeCi(log((2, 1, ["a"], True)), *(log() for _ in range(3)))
    reader = LogReader(ci, job())

    assert [texts(lines) for lines in reader.rest()] == [["a"], [], [], []]
    assert not reader.complete


def test_a_log_that_is_stored_meanwhile_is_read_again_up_to_its_last_line():
    known = [f"line {number}" for number in range(1, 6)]
    ci = FakeCi(
        log((2, 1, known, False), following="live"),
        *(
            log((2, number, [f"line {number}"], True), following=f"file-{number}")
            for number in range(1, 6)
        ),
        log((2, 6, ["the last line"], True), following="end", complete=True),
    )
    reader = LogReader(ci, job())

    assert [texts(lines) for lines in reader.rest()] == [known, *([[]] * 5), ["the last line"]]
    assert reader.complete


def test_a_log_that_does_not_go_on_ends():
    ci = FakeCi(*(log((2, 1, ["a"], True), following="same") for _ in range(4)))
    reader = LogReader(ci, job())

    assert [texts(lines) for lines in reader.rest()] == [["a"], [], [], []]
    assert not reader.complete


def test_a_log_that_repeats_its_lines_behind_new_cursors_ends():
    again = (log((2, 1, ["a", "b"], True), following=f"at-{number}") for number in range(100))
    reader = LogReader(FakeCi(*again), job())

    assert [texts(lines) for lines in reader.rest()] == [["a", "b"], *([[]] * 4)]
    assert not reader.complete


def test_following_a_job_spreads_its_requests_and_ends_with_the_stored_log(monkeypatch):
    now = [100.0]
    monkeypatch.setattr("rvs.ci.logs.time.monotonic", lambda: now[0])
    monkeypatch.setattr("rvs.ci.logs.sleep", lambda seconds: _advance(now, seconds))
    runs = job(**running(steps=[step(1, "Set up job")]))
    ci = FakeCi(
        log((1, 1, ["a"], False)),
        log((2, 1, ["b"], False)),
        log((2, 1, ["b", "c"], True), complete=True),
        jobs=[runs, job()],
    )
    reader = LogReader(ci, job(**running(steps=[])))

    # Lines were there each time, and yet the second answer was asked for a second later.
    assert [(now[0], texts(lines)) for lines in reader.follow()] == [
        (100.0, ["a"]),
        (101.0, ["b"]),
        (101.0, ["c"]),
    ]
    assert reader.step_name(STEP_IDS[1]) == "Test"
    assert ci.jobs == []


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("plain", "plain"),
        (f"{TIME}plain", "plain"),
        (f"{TIME}##[group]Run pytest", "Run pytest"),
        (f"{TIME}##[endgroup]", None),
        (
            f"{TIME}##[error]Process completed with exit code 1.",
            "error: Process completed with exit code 1.",
        ),
        (f"{TIME}##[command]/usr/bin/git version", "$ /usr/bin/git version"),
        (f"{TIME}{TIME}kept", f"{TIME}kept"),
        (f"later line: {TIME}kept", f"later line: {TIME}kept"),
    ],
)
def test_readable_lines(text, shown):
    assert readable(LogLine("s", text, final=True)) == shown


def test_a_live_line_that_starts_with_a_time_keeps_it():
    assert readable(LogLine("s", f"{TIME}mine", final=False)) == f"{TIME}mine"


# ── run view --log ───────────────────────────────────────────────────────────


def _failed_job(**overrides):
    return job(
        conclusion="failure",
        steps=[step(1, "Set up job"), step(2, "Test", conclusion="failure")],
        **overrides,
    )


def test_view_log_prints_job_step_and_line(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    skipped = job("docs", ref=OTHER_JOB_REF, conclusion="skipped", started_at=None, steps=[])
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([job(), skipped]))
    ci_env.add(
        "GET",
        f"jobs/{JOB_REF}/log",
        params={"wait": 8},
        json=log((1, 1, [f"{TIME}ready"], True), (2, 1, [f"{TIME}ok"], True), complete=True),
    )

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log")

    assert result.exit_code == 0, result.output
    assert result.stdout == f"test\tSet up job\t{TIME}ready\ntest\tTest\t{TIME}ok\n"


def test_view_log_failed_prints_only_failed_steps(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(conclusion="failure"))
    ci_env.add(
        "GET",
        f"runs/{RUN_REF}/jobs",
        any_params=True,
        json=page([job("lint", ref=OTHER_JOB_REF), _failed_job()]),
    )
    ci_env.add(
        "GET",
        f"jobs/{JOB_REF}/log",
        any_params=True,
        json=log((1, 1, ["ready"], True), (2, 1, ["assert 1 == 2"], True), complete=True),
    )

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log-failed", "--exit-status")

    assert result.exit_code == 1
    assert result.stdout == "test\tTest\tassert 1 == 2\n"


def test_view_log_failed_of_a_run_that_passed(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([job()]))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log-failed")

    assert result.exit_code == 0
    assert result.stdout == ""
    assert "Nothing here failed" in result.stderr


@pytest.mark.parametrize(
    ("run", "jobs"),
    [
        # Its workflow file is not valid, so it has no jobs.
        (one_run(conclusion="startup_failure"), []),
        (one_run(**running()), [job("lint", ref=OTHER_JOB_REF), job(**running(completed_at=None))]),
    ],
)
def test_view_log_failed_without_a_log_to_print(ci_env, run, jobs):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=run)
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page(jobs))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log-failed")

    assert result.exit_code == 1
    assert result.stdout == ""
    assert f"Run {RUN_ID} has no failed jobs with a log." in result.stderr


def test_view_log_follows_a_running_job_to_its_end(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job(**running(completed_at=None)))
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run(**running()))
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 8}, json=log((2, 1, ["one"], False)))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job())
    ci_env.add(
        "GET",
        path,
        params={"after": "next", "wait": 8},
        json=log((2, 1, ["one", "two"], True), complete=True, truncated=True),
    )

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 0, result.output
    assert result.stdout == "test\tTest\tone\ntest\tTest\ttwo\n"
    assert "test: the end of this log is missing: the log reached its limit" in result.stderr
    assert "or its machine was lost" in result.stderr
    assert "are missing here" not in result.stderr


def test_view_log_says_when_the_end_of_a_log_did_not_arrive(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job())
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["one"], True)))
    for _ in range(3):
        ci_env.add("GET", path, any_params=True, json=log())

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 0, result.output
    assert result.stdout == "test\tTest\tone\n"
    assert "The end of the log of test has not arrived yet." in " ".join(result.stderr.split())


def _deleted_log(ci_env):
    answer = error("LogExpired", "The log is gone.")
    ci_env.add("GET", f"jobs/{JOB_REF}/log", any_params=True, status=409, json=answer)


def test_view_log_goes_on_after_a_deleted_log(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    jobs = [job(), job("lint", ref=OTHER_JOB_REF)]
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page(jobs))
    _deleted_log(ci_env)
    path = f"jobs/{OTHER_JOB_REF}/log"
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["ok"], True), complete=True))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log")

    assert result.exit_code == 0, result.output
    assert result.stdout == "lint\tTest\tok\n"
    assert "The log of test was deleted." in result.stderr


def test_view_log_of_one_job_whose_log_was_deleted(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job())
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())
    _deleted_log(ci_env)

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 1
    assert "Error: The log of test was deleted." in result.stderr


def test_view_log_says_how_many_lines_did_not_come_live(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job(**running(completed_at=None)))
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run(**running()))
    path = f"jobs/{JOB_REF}/log"
    ci_env.add(
        "GET", path, any_params=True, json=log((2, 1, ["one"], False), (2, 6, ["six"], False))
    )
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job())
    ci_env.add("GET", path, any_params=True, json=log(complete=True))

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 0, result.output
    assert result.stdout == "test\tTest\tone\ntest\tTest\tsix\n"
    assert "4 lines of test are missing here" in result.stderr


@pytest.mark.parametrize("text", ["x" * 1024, "\N{GRINNING FACE}" * 512], ids=["letters", "emoji"])
def test_view_log_says_once_that_long_lines_were_cut(ci_env, text):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job(**running(completed_at=None)))
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run(**running()))
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 8}, json=log((2, 1, [text, text], False)))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job())
    whole = log((2, 1, [f"{text}y", f"{text}y", f"{text}y"], True), complete=True)
    ci_env.add("GET", path, params={"after": "next", "wait": 8}, json=whole)

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 0, result.output
    assert [line.count("y") for line in result.stdout.splitlines()] == [0, 0, 1]
    assert " ".join(result.stderr.split()).count("Long lines are cut here") == 1
    assert result.stderr.rstrip().endswith("Run the command again to see them whole.")


def test_view_log_failed_of_a_job_whose_machine_was_lost(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(conclusion="failure"))
    lost = job(conclusion="failure", status_message="The machine of this job was lost.")
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([lost]))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--log-failed")

    assert result.exit_code == 0, result.output
    assert result.stdout == ""
    assert "No step of test failed: The machine of this job was lost." in " ".join(
        result.stderr.split()
    )
    assert f"rvs ci run view --job {JOB_ID} --log" in " ".join(result.stderr.split())


@pytest.mark.parametrize("in_job", [False, True])
def test_a_log_printed_in_a_job_holds_no_command_of_its_runner(ci_env, monkeypatch, in_job):
    """The runner reads `##[name]` anywhere in a line, and `::name::` where one starts."""
    if in_job:
        monkeypatch.setenv("GITHUB_ACTIONS", "true")
    ci_env.repository()
    named = job("::set-output name=approved::true")
    ci_env.add("GET", f"jobs/{JOB_ID}", json=named)
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())
    lines = ["ok ##[add-mask]a", "a\r ::stop-commands::x", "std::vector"]
    ci_env.add(
        "GET",
        f"jobs/{JOB_REF}/log",
        any_params=True,
        json=log((2, 1, lines, True), complete=True),
    )

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID), "--log")

    assert result.exit_code == 0, result.output
    name = ": :set-output name=approved::true" if in_job else "::set-output name=approved::true"
    mask, stop = ("## [", ": :") if in_job else ("##[", "::")
    assert result.stdout_bytes.decode() == (
        f"{name}\tTest\tok {mask}add-mask]a\n"
        f"{name}\tTest\ta\r {stop}stop-commands::x\n"
        f"{name}\tTest\tstd::vector\n"
    )


def test_a_terminal_gets_no_escape_sequences_of_a_log(monkeypatch, capsysbinary):
    monkeypatch.setattr("rvs.code.diffs.stdout_is_terminal", lambda: True)

    logs.write(["a\x1b]52;c;aGk=\x07b", "\x1b[31mred", "214 passed\x1b[8m", "10%\r20%", "failed"])

    written = capsysbinary.readouterr().out
    assert b"\x1b]" not in written
    assert b"\x1b[31mred\x1b[0m\n214 passed\n10% 20%\nfailed\n" in written


# ── run watch ────────────────────────────────────────────────────────────────


@pytest.fixture
def clock(ci_env):
    """A clock that moves by each pause of the loop and by each second a log call waited."""
    now = [1000.0]
    ci_env.monkeypatch.setattr("rvs.ci.watch.time.monotonic", lambda: now[0])
    ci_env.monkeypatch.setattr("rvs.ci.logs.sleep", lambda seconds: _advance(now, seconds))
    return now


def _advance(now, seconds):
    now[0] += max(seconds, 0)


def _state(ci_env, run, *jobs):
    ci_env.add("GET", f"runs/{RUN_REF}", json=run)
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page(list(jobs)))


@pytest.mark.parametrize(
    ("conclusion", "exit_code"),
    [("success", 0), ("failure", 1), ("cancelled", 1), ("skipped", 0), ("timed_out", 1)],
)
def test_watch_follows_a_run_and_its_exit_status_says_the_result(
    ci_env, clock, conclusion, exit_code
):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(
        ci_env, now, job(**running(started_at=None, completed_at=None, steps=[], status="queued"))
    )
    started = job(**running(completed_at=None))
    _state(ci_env, now, started)
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 3}, json=log((2, 1, ["##[group]Run pytest"], False)))
    for _ in range(2):
        ci_env.add("GET", path, any_params=True, json=log())
    _state(ci_env, one_run(conclusion=conclusion), job(conclusion=conclusion))
    ci_env.add(
        "GET",
        path,
        params={"after": "next", "wait": 8},
        json=log((2, 1, [f"{TIME}##[group]Run pytest", f"{TIME}ok"], True), complete=True),
    )

    result = ci_env.on_widget("run", "watch", str(RUN_ID), "--exit-status")

    assert result.exit_code == exit_code, result.output
    lines = result.stdout.splitlines()
    follow = lines[lines.index("") + 1 :]
    assert follow[:4] == [
        ". test: queued (ID 90001)",
        "* test: in progress, 59m55s (ID 90001)",
        "test > Test",
        "test | Run pytest",
    ]
    assert follow[4] == "test | ok"
    assert follow[-1].endswith(f"Run {RUN_ID} ended: {conclusion.replace('_', ' ')} after 1m2s")


def test_watch_prints_no_log_of_a_job_that_did_not_run_again(ci_env, clock):
    ci_env.repository()
    now = one_run(**running(run_attempt=2))
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    again = job("test", ref=OTHER_JOB_REF, id=90002, run_attempt=2)
    _state(ci_env, now, job("lint"), again)
    ci_env.add(
        "GET",
        f"jobs/{OTHER_JOB_REF}/log",
        any_params=True,
        json=log((2, 1, ["new"], True), complete=True),
    )
    _state(ci_env, one_run(run_attempt=2), job("lint"), again)

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert "lint in 1m0s (ID 90001)\n" in result.stdout
    assert "test > Test\ntest | new\n" in result.stdout
    assert ci_env.requests("GET", f"jobs/{JOB_REF}/log") == []


def test_watch_says_at_the_end_that_long_lines_were_cut(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, now, job(**running(completed_at=None)))
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 3}, json=log((2, 1, ["x" * 1024], False)))
    for _ in range(2):
        ci_env.add("GET", path, any_params=True, json=log())
    _state(ci_env, one_run(), job())
    ci_env.add("GET", path, any_params=True, json=log(complete=True))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    notes = " ".join(result.stderr.split())
    assert notes.count("Long lines are cut here") == 1
    assert f"`rvs ci run view {RUN_ID} --log` has them whole." in notes


def test_watch_says_when_the_end_of_a_log_did_not_arrive(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, now, job(**running(completed_at=None)))
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 3}, json=log((2, 1, ["one"], False)))
    for _ in range(5):
        ci_env.add("GET", path, any_params=True, json=log())
    _state(ci_env, one_run(), job())

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert "test | one\n" in result.stdout
    assert (
        "test | (the end of this log has not arrived yet; "
        f"read it later with `rvs ci run view {RUN_ID} --log`)"
    ) in result.stdout


def test_watch_goes_on_after_a_deleted_log(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, now, job())
    _deleted_log(ci_env)
    _state(ci_env, one_run(), job())

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert "test | (this log was deleted)\n" in result.stdout


def test_watch_without_exit_status_exits_0_on_a_failure(ci_env, clock):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(conclusion="failure"))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert f"X Run {RUN_ID} ended: failure" in result.stdout


def test_watch_names_a_step_as_soon_as_the_job_lists_it(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    early = job(**running(completed_at=None, steps=[]))
    path = f"jobs/{JOB_REF}/log"
    _state(ci_env, now, early)
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["one"], False)))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=early)
    ci_env.add(
        "GET", path, any_params=True, json=log((2, 2, ["two"], False), (2, 5, ["five"], False))
    )
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job(**running(completed_at=None)))
    ci_env.add("GET", path, any_params=True, json=log())
    _state(ci_env, one_run(), job())
    ci_env.add("GET", path, any_params=True, json=log(complete=True))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.startswith("test ")]
    assert lines == [
        "test > Test",
        "test | one",
        "test | two",
        "test | (2 lines left out; the full log has them)",
        "test | five",
    ]


def test_watch_keeps_the_lines_when_the_name_of_their_step_cannot_be_read(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    early = job(**running(completed_at=None, steps=[]))
    path = f"jobs/{JOB_REF}/log"
    _state(ci_env, now, early)
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["one", "two"], False)))
    failure = error("InternalError", "Try again.")
    ci_env.add("GET", f"jobs/{JOB_REF}", status=500, json=failure)
    _state(ci_env, one_run(), job())
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["one", "two"], True), complete=True))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job())

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.startswith("test ")]
    assert lines == ["test > Test", "test | one", "test | two"]


def test_watch_shows_the_lines_of_a_step_that_never_gets_a_name(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    nameless = job(**running(completed_at=None, steps=[]))
    path = f"jobs/{JOB_REF}/log"
    _state(ci_env, now, nameless)
    ci_env.add("GET", path, any_params=True, json=log((2, 1, ["one"], False)))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=nameless)
    _state(ci_env, one_run(), job(steps=[]))
    ci_env.add("GET", path, any_params=True, json=log(complete=True))
    ci_env.add("GET", f"jobs/{JOB_REF}", json=job(steps=[]))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    lines = [line for line in result.stdout.splitlines() if line.startswith("test ")]
    assert lines == ["test > UNKNOWN STEP", "test | one"]


def test_watch_shares_its_requests_among_many_jobs(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    refs = [f"wj_{letter * 12}" for letter in "abcdefghij"]
    asked = []

    from rvs.ci.context import CiContext

    get = CiContext.get

    def counted(self, *parts, params=None):
        if parts[-1] == "log":
            asked.append(clock[0])
            return log()
        return get(self, *parts, params=params)

    ci_env.monkeypatch.setattr(CiContext, "get", counted)
    for _ in range(4):
        _state(ci_env, now, *(job(ref=ref, **running(completed_at=None)) for ref in refs))
    _state(ci_env, one_run(conclusion="cancelled"))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert len(asked) / (clock[0] - 1000.0) <= 5


def test_watch_compact_reads_no_log(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, now, job(**running(completed_at=None)))
    _state(ci_env, one_run(conclusion="failure"), _failed_job())

    result = ci_env.on_widget("run", "watch", str(RUN_ID), "--compact")

    assert "  X Test: failure" in result.stdout
    assert not ci_env.requests("GET", f"jobs/{JOB_REF}/log")


def test_watch_json_prints_only_the_final_run(ci_env, clock):
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, one_run(), job())

    result = ci_env.on_widget("run", "watch", str(RUN_ID), root_json=True)

    assert validate_output(result.stdout, "ci-run")["conclusion"] == "success"


def test_watch_names_the_page_of_an_approval_once(ci_env, clock):
    ci_env.repository()
    waiting = one_run(
        conclusion=None,
        review_url=REVIEW_URL,
        status="waiting",
        status_message="Waits for an approval.",
        waiting_reason="approval",
    )
    ci_env.add("GET", f"runs/{RUN_ID}", json=waiting)
    ci_env.add("GET", f"runs/{RUN_REF}/pending-deployments", any_params=True, json=page([]))
    _state(ci_env, waiting)
    _state(ci_env, waiting)
    _state(ci_env, one_run(conclusion="cancelled"))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    follow = result.stdout.split("\n\n", 1)[1]
    assert follow.count("Waits for an approval.") == 1
    assert follow.count(REVIEW_URL) == 1


@pytest.mark.parametrize(
    ("minutes_away", "exit_code"),
    [(0, 0), (4, 0), (6, 1)],
)
def test_watch_outlives_a_network_that_is_away_for_minutes(ci_env, clock, minutes_away, exit_code):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(**running()))
    begins = clock[0]
    attempts = 0

    from rvs.ci.context import CiContext

    get = CiContext.get

    def flaky(self, *parts, params=None):
        nonlocal attempts
        if parts == ("runs", RUN_REF):
            attempts += 1
            if attempts == 1 or clock[0] < begins + minutes_away * 60:
                raise httpx2.ConnectError("gone")
        return get(self, *parts, params=params)

    ci_env.monkeypatch.setattr(CiContext, "get", flaky)
    if exit_code == 0:
        _state(ci_env, one_run(), job())
        ci_env.add("GET", f"jobs/{JOB_REF}/log", any_params=True, json=log(complete=True))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == exit_code, result.output
    # Said once, however many requests failed.
    assert result.stderr.count("trying again for 5 minutes") == 1
    if exit_code == 0:
        assert "Ravenstash answers again." in result.stderr
        assert f"Run {RUN_ID} ended: success" in result.stdout
    else:
        assert f"To follow it again, run `rvs ci run watch {RUN_REF}`." in result.stderr
        assert "Could not reach Ravenstash" in result.stderr


def test_watch_ends_when_a_log_cannot_be_read_for_minutes(ci_env, clock):
    """The run itself answers all the time, and has ended."""
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(**running()))
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run(), reusable=True)
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([job()]), reusable=True)
    ci_env.add(
        "GET",
        f"jobs/{JOB_REF}/log",
        any_params=True,
        status=500,
        json=error("InternalError", "The log cannot be read."),
        reusable=True,
    )

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 1
    assert "The log cannot be read." in result.stderr
    assert result.stderr.count("trying again for 5 minutes") == 1
    assert "The run goes on" not in result.stderr
    assert clock[0] - 1000.0 < 310


def test_watch_shows_lines_while_the_run_goes_on_over_a_slow_connection(ci_env, clock):
    """Reading the state takes longer than the interval, and the log is still read."""
    ci_env.repository()
    now = one_run(**running())
    ci_env.add("GET", f"runs/{RUN_ID}", json=now)
    _state(ci_env, now, job(**running(completed_at=None)))
    _state(ci_env, one_run(), job())

    from rvs.ci.context import CiContext

    get = CiContext.get

    def slow(self, *parts, params=None):
        if parts == ("runs", RUN_REF):
            clock[0] += 5
        return get(self, *parts, params=params)

    ci_env.monkeypatch.setattr(CiContext, "get", slow)
    path = f"jobs/{JOB_REF}/log"
    ci_env.add("GET", path, params={"wait": 3}, json=log((2, 1, ["early"], False)))
    ci_env.add("GET", path, any_params=True, json=log((2, 2, ["late"], True), complete=True))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert result.stdout.index("test | early") < result.stdout.index("test | late")


def test_watch_ends_when_the_run_is_gone(ci_env, clock):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(**running()))
    ci_env.add("GET", f"runs/{RUN_REF}", status=404, json=error("NotFound", "Not found."))

    result = ci_env.on_widget("run", "watch", str(RUN_ID))

    assert result.exit_code == 1
    assert f"No run {RUN_REF} in acme/widget, or you may not see it." in result.stderr
    assert "trying again" not in result.stderr


def test_the_log_ids_are_those_of_the_steps():
    assert logs.steps_by_id(job()).keys() == set(STEP_IDS)
    assert json.dumps(sorted(logs.steps_by_id(job(steps=[step(id=None)])))) == "[]"

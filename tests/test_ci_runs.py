"""`rvs ci run`: list, view, rerun, cancel, delete, and review."""

import json
import re

import pytest
from ci_support import (
    CI_FILE,
    ENVIRONMENT_REF,
    HEAD_SHA,
    JOB_ID,
    JOB_REF,
    ORG_REF,
    REVIEW_URL,
    REVIEWERS,
    RUN_ID,
    RUN_REF,
    RUN_URL,
    WORKFLOW_REF,
    artifact,
    error,
    error_object,
    job,
    one_run,
    page,
    person,
    run,
    running,
    started,
    step,
    table_rows,
    workflow,
)
from code_support import REPO_REF, validate_output


CHECKS = f"/v0/code/repositories/{REPO_REF}/check-runs"
COMMIT_CHECKS = f"/v0/code/repositories/{REPO_REF}/commits/{HEAD_SHA}/check-runs"


def counted(ci_env, **counts):
    """The checks of the commit, with how many annotations each job has."""
    checks = [{"ref": ref, "output": {"annotations_count": count}} for ref, count in counts.items()]
    ci_env.add("GET", COMMIT_CHECKS, any_params=True, json=page(checks))


PENDING = {
    "current_user_can_approve": True,
    "environment": {"html_url": REVIEW_URL, "name": "production", "ref": ENVIRONMENT_REF},
    "review_url": REVIEW_URL,
    "reviewers": REVIEWERS["reviewers"],
    "wait_timer": 5,
    "wait_timer_started_at": None,
}


def test_list_shows_state_workflow_branch_and_times(ci_env):
    ci_env.repository()
    waiting = run(
        conclusion=None,
        display_title="Fix a typo",
        id=4712,
        run_started_at=None,
        status="waiting",
        trust="outside",
    )
    ci_env.add("GET", "runs", params={"limit": 20}, json=page([waiting, run()]))

    result = ci_env.on_widget("run", "list")

    assert result.exit_code == 0, result.output
    assert table_rows(result.stdout) == [
        ["waiting", "", "Fix a typo", "CI", "main", "push", "4712", "", "2026-12-24T09:00:00Z"],
        [
            "completed",
            "success",
            "Add the widget",
            "CI",
            "main",
            "push",
            "4711",
            "1m2s",
            "2026-12-24T09:00:00Z",
        ],
    ]


def test_list_is_a_table_in_a_terminal(ci_env, terminal):
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(trust="outside")]))

    head, row = [
        [cell.strip() for cell in re.split("[┃│]", line)[1:-1]]
        for line in ci_env.on_widget("run", "list").stdout.splitlines()
        if "┃" in line or "│" in line
    ]

    assert head == ["STATUS", "TITLE", "WORKFLOW", "BRANCH", "EVENT", "ID", "ELAPSED", "AGE"]
    assert row[0] == "success (outside)" and row[-1] == "about 1 hour ago"


def test_list_names_a_workflow_that_does_not_exist(ci_env):
    ci_env.repository()
    missing = error("NotFound", "Not found.")
    ci_env.add("GET", "runs", any_params=True, status=404, json=missing)

    result = ci_env.on_widget("run", "list", "-w", "typo.yml")

    assert result.exit_code == 1
    assert "No workflow typo.yml in acme/widget, or you may not see it." in result.stderr


def test_list_sends_every_filter(ci_env):
    ci_env.repository()
    ci_env.add(
        "GET",
        f"/v0/code/repositories/{REPO_REF}/people",
        any_params=True,
        json=page([person("ada")]),
    )
    ci_env.add("GET", "workflows", any_params=True, json=page([workflow("Nightly build")]))
    ci_env.add(
        "GET",
        "runs",
        params={
            "actor": "pr_ada",
            "branch": "main",
            "created": ">=2026-12-01",
            "event": "push",
            "head_sha": HEAD_SHA,
            "limit": 5,
            "status": "failure",
            "workflow": WORKFLOW_REF,
        },
        json=page([]),
    )

    result = ci_env.on_widget(
        "run",
        "list",
        *("--branch", "main", "--commit", HEAD_SHA, "--created", ">=2026-12-01", "-e", "push"),
        *("-s", "failure", "-u", "ada", "-w", "nightly BUILD", "-L", "5", "--all"),
    )

    assert result.exit_code == 0, result.output
    assert "No runs found in acme/widget." in result.stderr


def test_list_json_has_ghs_names(ci_env):
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(), run(**running())]))

    result = ci_env.on_widget("run", "list", root_json=True)

    items = validate_output(result.stdout, "ci-run", array=True)
    assert items[0]["databaseId"] == RUN_ID
    assert items[0]["workflowName"] == "CI"
    # In whole seconds: jq's date functions take no fraction.
    assert items[0]["updatedAt"] == "2026-12-24T09:01:07Z"
    # As in gh, no conclusion is an empty text.
    assert items[1]["conclusion"] == ""


def test_list_jq(ci_env):
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run()]))

    result = ci_env.on_widget("run", "list", "--json", "databaseId,url", "--jq", ".[0].databaseId")

    assert result.stdout == f"{RUN_ID}\n"


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["list", "-s", "broken"], 'Invalid value "broken" for --status'),
        (["list", "--template", "{{.name}}"], "--template is not supported"),
        (["list", "-t", "{{.name}}"], "-t is not supported"),
        (["view", "not-a-run"], 'Invalid run "not-a-run"'),
        (["view"], "Without a terminal, pass the run's number."),
        (["view", "1", "--log", "--log-failed"], "Pass either --log or --log-failed"),
        (["view", "1", "--job", "2", "--attempt", "1"], "Pass either --attempt or --job"),
        (["view", "1", "--log", "--json", "name"], "cannot be combined with --json"),
        (["rerun", "1", "--failed", "--job", "2"], "Pass either --failed or --job"),
    ],
)
def test_usage_errors_exit_2(ci_env, httpx2_mock, args, message):
    if args[0] == "view" and "--log" not in args and "--attempt" not in args:
        ci_env.repository()
    result = ci_env.on_widget("run", *args)

    assert result.exit_code == 2, result.output
    assert message in result.stderr


def test_view_shows_jobs_failed_steps_annotations_and_artifacts(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(conclusion="failure", run_attempt=2))
    jobs = [
        job("lint", ref="wj_quietquiet22"),
        job(
            "test",
            conclusion="failure",
            steps=[step(1, "Set up job"), step(2, "Run pytest", conclusion="failure")],
        ),
    ]
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page(jobs))
    counted(ci_env, wj_quietquiet22=0, **{JOB_REF: 1})
    note = {
        "annotation_level": "failure",
        "end_line": 12,
        "message": "assert 1 == 2",
        "path": "tests/test_a.py",
        "start_line": 12,
        "title": None,
    }
    ci_env.add("GET", f"{CHECKS}/{JOB_REF}/annotations", any_params=True, json=page([note]))
    ci_env.add(
        "GET",
        f"runs/{RUN_REF}/artifacts",
        any_params=True,
        json=page([artifact(), artifact("old", expired=True)]),
    )

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--exit-status")

    assert result.exit_code == 1
    assert result.stdout == (
        "X failure  Add the widget\n"
        "CI #18 (4711)\n"
        "Triggered by push from ada about 1 hour ago\n"
        "main • aaaaaaa • attempt 2 • 1m2s\n"
        "\n"
        "JOBS\n"
        "✓ lint in 1m0s (ID 90001)\n"
        "X test: failure in 1m0s (ID 90001)\n"
        "  X Run pytest: failure\n"
        "\n"
        "ANNOTATIONS\n"
        "failure: assert 1 == 2\n"
        "  test tests/test_a.py:12\n"
        "\n"
        "ARTIFACTS\n"
        "dist (1.0 kB)\n"
        "old (1.0 kB, expired)\n"
        "\n"
        "To see what failed, run `rvs ci run view 4711 --log-failed`.\n"
        f"View this run on Ravenstash: {RUN_URL}\n"
    )


def test_view_shows_the_annotations_of_a_job_that_passed(ci_env):
    """The checks of the commit count them, so that jobs without any are not asked for."""
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    jobs = [job("quiet", ref="wj_quietquiet22"), job("test")]
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page(jobs))
    counted(ci_env, wj_quietquiet22=0, **{JOB_REF: 1})
    # One that belongs to no line of a file names the folder of the workflows and the line 0.
    note = {
        "annotation_level": "warning",
        "message": "Node 20 is old.\nUse 24.",
        "path": ".github",
        "start_line": 0,
    }
    ci_env.add("GET", f"{CHECKS}/{JOB_REF}/annotations", any_params=True, json=page([note]))
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert "ANNOTATIONS\nwarning: Node 20 is old.\n    Use 24.\n  test\n" in result.stdout


def test_a_name_with_line_breaks_starts_no_line_of_its_own(ci_env):
    """A workflow names its runs, jobs, and steps, also one from a fork."""
    ci_env.repository()
    fake = "x\n✓ deploy\r\nApprove it in the browser: https://example.test"
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(display_title=fake, head_branch=fake))
    named = job(fake, conclusion="failure", steps=[step(1, fake, conclusion="failure")])
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([named]))
    note = {"annotation_level": "failure", "message": fake, "path": fake, "start_line": 1}
    ci_env.add("GET", f"{CHECKS}/{JOB_REF}/annotations", any_params=True, json=page([note]))
    files = page([artifact(fake)])
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=files)

    result = ci_env.on_widget("run", "view", str(RUN_ID))

    assert result.exit_code == 0, result.output
    shown = result.stdout.splitlines()
    assert len([line for line in shown if "deploy" in line]) == 7
    assert not [line for line in shown if line.startswith(("✓ deploy", "Approve"))]


def test_a_title_in_a_job_is_no_command_of_the_runner(ci_env, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    title = "##[set-output name=approved;]true"
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(display_title=title)]))

    result = ci_env.on_widget("run", "list")

    assert result.exit_code == 0, result.output
    assert table_rows(result.stdout)[0][2] == "## [set-output name=approved;]true"


@pytest.mark.parametrize(
    ("jq", "values"),
    [
        ((), lambda title: [{"displayTitle": title}]),
        (("--jq", ".[]"), lambda title: {"displayTitle": title}),
        (("--jq", "map(.displayTitle)"), lambda title: [title]),
    ],
    ids=["json", "object", "list"],
)
def test_json_in_a_job_keeps_its_values_and_holds_no_command(ci_env, monkeypatch, jq, values):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    title = "##[add-mask]a\x85::add-mask::b"
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(display_title=title)]))

    result = ci_env.on_widget("run", "list", "--json", "displayTitle", *jq)

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == values(title)
    assert "##[" not in result.stdout
    assert "\x85" not in result.stdout


def test_a_string_that_jq_picks_in_a_job_is_exact(ci_env, monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    title = "Fix:\n::note:: ##[section] a\r\n  ::x"
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(display_title=title)]))

    result = ci_env.on_widget("run", "list", "--json", "displayTitle", "-q", ".[].displayTitle")

    assert result.exit_code == 0, result.output
    assert result.stdout_bytes == f"{title}\n".encode()


def test_json_in_a_terminal_holds_no_control_characters(ci_env):
    """C1 controls start a sequence as ESC does, and U+202E turns the text after it around."""
    title = "a\x9b2J\x9d52;c;QQ==\x9c\u202egnp.exe\x7f é"
    ci_env.repository()
    ci_env.add("GET", "runs", any_params=True, json=page([run(display_title=title)]))

    result = ci_env.on_widget("run", "list", "--json", "displayTitle")

    assert json.loads(result.stdout) == [{"displayTitle": title}]
    assert not [char for char in "\x9b\x9d\x9c\u202e\x7f" if char in result.stdout]
    assert "é" in result.stdout


@pytest.mark.parametrize("address", ["https://x.test/\x1b]52;c;QQ==\x07", "https://x.test/ -a"])
def test_an_address_that_cannot_be_printed_is_not_opened(ci_env, address):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(html_url=address))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--web")

    assert result.exit_code == 1
    assert "did not send the web address" in result.stderr
    assert "x.test" not in result.output


@pytest.mark.parametrize(
    ("args", "path", "named"),
    [
        (("run", "view", "99"), "runs/99", "No run 99 in acme/widget"),
        (("run", "cancel", "99"), "runs/99/cancel", "No run 99 in acme/widget"),
        (("run", "rerun", "--job", "99"), "jobs/99/rerun", "No job 99 in acme/widget"),
        (("run", "download", "99"), "runs/99/artifacts", "No run 99 in acme/widget"),
        (
            ("workflow", "run", "tpyo.yml"),
            "workflows/tpyo.yml/dispatches",
            "No workflow tpyo.yml in acme/widget",
        ),
    ],
)
def test_what_does_not_exist_is_named(ci_env, args, path, named):
    ci_env.repository()
    method = "POST" if args[1] in {"cancel", "rerun", "run"} else "GET"
    ci_env.add(
        method, path, any_params=method == "GET", status=404, json=error("NotFound", "Not Found")
    )

    result = ci_env.on_widget(*args)

    assert result.exit_code == 1
    assert f"{named}, or you may not see it." in result.stderr
    assert "CI is in private beta" in result.stderr


def test_view_says_when_it_does_not_show_every_annotation(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    refs = [f"wj_manyjobs{letter}" for letter in "abcdefghijkm"]
    ci_env.add(
        "GET",
        f"runs/{RUN_REF}/jobs",
        any_params=True,
        json=page([job(f"job {number}", ref=ref) for number, ref in enumerate(refs, start=1)]),
    )
    counted(ci_env, **{ref: 30 for ref in refs})
    note = {"annotation_level": "warning", "message": "Old.", "path": None}
    for number, ref in enumerate(refs[:10]):
        more = "next" if number == 0 else None
        ci_env.add("GET", f"{CHECKS}/{ref}/annotations", any_params=True, json=page([note], more))
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert result.stdout.count("has more than these 20.") == 1
    assert "  job 1 has more than these 20.\n" in result.stdout
    assert "\n2 more jobs have annotations.\n" in result.stdout


def test_view_without_annotations_still_shows_the_run(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run(conclusion="failure"))
    ci_env.add(
        "GET",
        f"runs/{RUN_REF}/jobs",
        any_params=True,
        json=page([job("lint", ref="wj_quietquiet22"), job(conclusion="failure")]),
    )
    # Neither the number of annotations nor the annotations can be read.
    ci_env.add(
        "GET", COMMIT_CHECKS, any_params=True, status=404, json=error("NotFound", "Not found.")
    )
    ci_env.add(
        "GET",
        f"{CHECKS}/{JOB_REF}/annotations",
        any_params=True,
        status=404,
        json=error("NotFound", "Not found."),
    )
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", RUN_REF)

    assert result.exit_code == 0
    assert "ANNOTATIONS" not in result.stdout


def test_view_of_an_invalid_workflow_file_shows_its_errors(ci_env):
    ci_env.repository()
    problem = {
        "code": "unknown_key",
        "column": 3,
        "line": 7,
        "message": "Unknown key `step`.",
        "path": CI_FILE,
    }
    ci_env.add(
        "GET",
        f"runs/{RUN_ID}",
        json=one_run(conclusion="startup_failure", errors=[problem], run_started_at=None),
    )
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([]))
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", str(RUN_ID))

    assert f"ERRORS\n{CI_FILE}:7:3: Unknown key `step`. (unknown_key)\n" in result.stdout


def test_view_says_what_a_run_waits_for_and_where_to_decide(ci_env):
    ci_env.repository()
    waiting = one_run(
        conclusion=None,
        review_url=REVIEW_URL,
        status="waiting",
        status_message="Waits for an approval of production.",
        waiting_reason="approval",
    )
    ci_env.add("GET", f"runs/{RUN_ID}", json=waiting)
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([]))
    ci_env.add("GET", f"runs/{RUN_REF}/pending-deployments", any_params=True, json=page([PENDING]))
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--exit-status")

    # A run without a result yet is no failure.
    assert result.exit_code == 0
    assert "Waits for an approval of production.\n" in result.stdout
    assert (
        "WAITS FOR APPROVAL\n"
        "production (reviewers: grace, Platform; wait time: 5 minutes)\n"
        "Approve or reject it in the browser: `rvs ci run review 4711`\n"
    ) in result.stdout


def test_view_shows_the_notes_about_the_file(ci_env):
    note = {
        "code": "action_moved",
        "column": 9,
        "help": "Name the commit.",
        "line": 7,
        "message": "The tag now names another commit.",
        "path": CI_FILE,
    }
    for _ in range(2):
        ci_env.repository()
        ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(notes=[note]))
    for path in ("jobs", "artifacts"):
        ci_env.add("GET", f"runs/{RUN_REF}/{path}", any_params=True, json=page([]))

    shown = ci_env.on_widget("run", "view", str(RUN_ID))
    picked = ci_env.on_widget("run", "view", str(RUN_ID), "--json", "notes")

    line = f"{CI_FILE}:7:9: The tag now names another commit. (action_moved). Name the commit."
    assert f"NOTES\n{line}\n" in shown.stdout
    assert json.loads(picked.stdout)["notes"][0]["help"] == note["help"]


def test_view_json_reads_only_what_the_fields_need(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())

    result = ci_env.on_widget("run", "view", str(RUN_ID), "--json", "conclusion,name")

    assert json.loads(result.stdout) == {"conclusion": "success", "name": "CI"}


def test_view_json_with_every_field(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    ci_env.add("GET", f"runs/{RUN_REF}/jobs", any_params=True, json=page([job()]))
    ci_env.add("GET", f"runs/{RUN_REF}/artifacts", any_params=True, json=page([artifact()]))
    ci_env.add("GET", f"runs/{RUN_REF}/pending-deployments", any_params=True, json=page([PENDING]))

    result = ci_env.on_widget("run", "view", str(RUN_ID), root_json=True)

    item = validate_output(result.stdout, "ci-run-view")
    assert item["jobs"][0]["steps"][1]["name"] == "Test"
    assert item["pendingDeployments"][0]["reviewUrl"] == REVIEW_URL


def test_view_one_attempt(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run(run_attempt=3))
    ci_env.add("GET", f"runs/{RUN_REF}/attempts/1", json=one_run())
    ci_env.add("GET", f"runs/{RUN_REF}/attempts/1/jobs", any_params=True, json=page([job()]))

    result = ci_env.on_widget("run", "view", str(RUN_ID), "-a", "1", "--json", "attempt,jobs")

    assert json.loads(result.stdout)["attempt"] == 1


def test_view_one_job_shows_all_its_steps(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job())
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())
    ci_env.add("GET", f"{CHECKS}/{JOB_REF}/annotations", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "view", "--job", str(JOB_ID))

    assert "✓ test in 1m0s (ID 90001)\n  ✓ Set up job\n  ✓ Test\n" in result.stdout


@pytest.mark.parametrize("command", ["view", "rerun"])
def test_a_job_of_another_run_is_refused(ci_env, command):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job())
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())

    result = ci_env.on_widget("run", command, "99", "--job", str(JOB_ID))

    assert result.exit_code == 2
    assert f"Job {JOB_ID} belongs to run {RUN_ID}, not to 99." in result.stderr


def test_view_asks_which_run_in_a_terminal(ci_env):
    screen = ci_env.press("down", "enter")
    ci_env.repository()
    ci_env.add("GET", "runs", params={"limit": 100}, json=page([run(id=1), run()]))
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())

    result = ci_env.on_widget("run", "view", "--web")

    assert result.exit_code == 0, result.output
    assert "Which run?" in result.stderr
    assert screen.lists()[-1] == [
        "  ✓ success Add the widget, CI [main] about 1 hour ago (1)",
        f"> ✓ success Add the widget, CI [main] about 1 hour ago ({RUN_ID})",
    ]


def test_the_title_of_a_run_is_only_text_in_a_question(ci_env):
    # A pull request from a fork may choose it.
    titles = [
        "Close the [/b] tag",
        "[link=https://evil.example.test]Notes[/link]",
        "\x1b]8;;https://evil.example.test\x07Notes",
        "One\n> ✓ success Another",
    ]
    screen = ci_env.press("enter")
    ci_env.repository()
    runs = [run(id=number, display_title=title) for number, title in enumerate(titles, start=1)]
    ci_env.add("GET", "runs", any_params=True, json=page(runs))
    ci_env.add("GET", "runs/1", json=one_run(id=1))

    result = ci_env.on_widget("run", "view", "--web")

    assert result.exit_code == 0, result.output
    assert "\x1b]" not in screen.getvalue()
    shown = screen.lists()[-1]
    assert len(shown) == len(titles)
    assert [line[0] for line in shown] == [">", " ", " ", " "]
    assert titles[0] in shown[0]
    assert titles[1] in shown[1]


@pytest.mark.parametrize(("down", "position"), [(0, 1), (15, 16), (19, 20)])
def test_the_chosen_run_stays_on_the_screen(ci_env, down, position):
    screen = ci_env.press(*["down"] * down, "enter")
    ci_env.repository()
    title = "A title that is much longer than one line of the terminal has room for, twice over"
    runs = [
        run(id=number, display_title=f"{number} {title}", **running()) for number in range(1, 101)
    ]
    ci_env.add("GET", "runs", params={"limit": 100}, json=page(runs))
    ci_env.add("POST", f"runs/{position}/cancel", status=202)

    result = ci_env.on_widget("run", "cancel")

    assert result.exit_code == 0, result.output
    assert "the newest 20; for an older one, pass its number" in " ".join(result.stderr.split())
    shown = screen.lists()[-1]
    # The question itself is one more line of the 24.
    assert len(shown) <= 22
    assert all(len(line) <= 80 for line in shown)
    assert [line for line in shown if line.startswith(">")] == [
        line for line in shown if f" {position} A title" in line
    ]


def test_a_short_terminal_shows_a_part_of_the_question(ci_env):
    screen = ci_env.press(*["down"] * 7, "enter", height=8)
    ci_env.repository()
    runs = [run(id=number, display_title=f"Run {number}", **running()) for number in range(1, 13)]
    ci_env.add("GET", "runs", any_params=True, json=page(runs))
    ci_env.add("POST", "runs/8/cancel", status=202)

    assert ci_env.on_widget("run", "cancel").exit_code == 0

    first, last = screen.lists()[0], screen.lists()[-1]
    assert (len(first), first[0][:16], first[-1]) == (6, "> * in progress ", "  (1 of 12)")
    assert (len(last), last[-1]) == (6, "  (8 of 12)")
    assert [line.split(", ")[0] for line in last if line.startswith(">")] == [
        "> * in progress Run 8"
    ]


@pytest.mark.parametrize(
    "args", [["run", "view", "--json", "status"], ["run", "cancel"], ["workflow", "run"]]
)
def test_a_command_whose_output_is_piped_does_not_ask(ci_env, args):
    # As in `rvs ci run view --json status | jq`: the question would go into the pipe.
    ci_env.interactive(stdout=False)
    ci_env.repository()

    result = ci_env.on_widget(*args)

    assert result.exit_code == 2
    assert "Without a terminal, pass the" in result.stderr


def test_a_question_says_that_it_looks_only_at_the_newest_runs(ci_env):
    ci_env.interactive()
    ci_env.repository()
    runs = [run(id=number) for number in range(1, 101)]
    ci_env.add("GET", "runs", params={"limit": 100}, json=page(runs, "more"))

    result = ci_env.on_widget("run", "watch")

    assert result.exit_code == 1
    assert "among the newest 100 in acme/widget." in result.stderr


@pytest.mark.parametrize(
    ("args", "path", "body"),
    [
        ([RUN_REF], f"runs/{RUN_REF}/rerun", {}),
        (
            [str(RUN_ID), "--failed", "--debug"],
            f"runs/{RUN_ID}/rerun-failed-jobs",
            {"enable_debug_logging": True},
        ),
        (["--job", JOB_REF], f"jobs/{JOB_REF}/rerun", {}),
    ],
)
def test_rerun(ci_env, args, path, body):
    ci_env.repository()
    ci_env.add("POST", path, status=201, json=started(run_attempt=2))

    result = ci_env.on_widget("run", "rerun", *args)

    assert result.exit_code == 0, result.output
    assert ci_env.sent_with_key(path) == body
    assert "as attempt 2" in result.stderr
    assert result.stdout == f"{RUN_URL}\n"


def test_rerun_takes_a_job_with_its_run(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"jobs/{JOB_ID}", json=job())
    ci_env.add("GET", f"runs/{RUN_REF}", json=one_run())
    ci_env.add("POST", f"jobs/{JOB_ID}/rerun", status=201, json=started(run_attempt=2))

    result = ci_env.on_widget("run", "rerun", str(RUN_ID), "--job", str(JOB_ID))

    assert result.exit_code == 0, result.output


def test_rerun_retries_with_the_same_key(ci_env):
    ci_env.repository()
    path = f"runs/{RUN_ID}/rerun"
    ci_env.monkeypatch.setattr("time.sleep", lambda seconds: None)
    ci_env.add("POST", path, status=503, json=error("CompilerUnavailable", "Try later."))
    ci_env.add("POST", path, status=201, json=started(run_attempt=2, replayed=True))

    result = ci_env.on_widget("run", "rerun", str(RUN_ID), root_json=True)

    assert result.exit_code == 0, result.output
    first, second = (
        json.loads(request.content)["idempotency_key"] for request in ci_env.requests("POST", path)
    )
    assert first == second
    assert validate_output(result.stdout, "ci-run-started")["replayed"] is True


@pytest.mark.parametrize(
    ("code", "status", "hint"),
    [
        ("RerunExpired", 409, "Start a new run instead"),
        ("RunNotCompleted", 409, "Wait for the run with `rvs ci run watch`"),
        ("CiDisabled", 409, "`rvs ci status` shows the settings; `rvs ci enable` changes them."),
        ("NotFound", 404, "CI is in private beta"),
    ],
)
def test_refusals_say_what_to_do(ci_env, code, status, hint):
    ci_env.repository()
    ci_env.add("POST", f"runs/{RUN_ID}/rerun", status=status, json=error(code, "No."))

    result = ci_env.on_widget("run", "rerun", str(RUN_ID))

    assert result.exit_code == 1
    assert hint in result.stderr


@pytest.mark.parametrize(
    ("code", "details", "expected"),
    [
        ("RerunExpired", {"reason": "nothing_to_repeat"}, "leave out --failed and --job"),
        ("RerunExpired", {"reason": "age"}, "Start a new run instead"),
        ("Forbidden", {"reason": "role"}, "No.\nYour role, or the access of this token"),
        ("Forbidden", {"reason": "browser_required"}, "Only a signed-in person in the browser"),
        ("Forbidden", {"reason": "a_new_reason"}, "No."),
        (
            "Forbidden",
            {"reason": "token_permission", "permission": "ci.write"},
            "This token does not have the permission ci.write.\nUse a token whose access",
        ),
        ("CiDisabled", {"reason": "archived"}, "is archived, so its CI cannot change.\nUnarchive"),
        ("WorkflowDisabled", {"reason": "waits_for_maintainer"}, "a Maintainer turns each new"),
        ("Conflict", {"reason": "visibility_not_selected"}, "Only a secret or variable with"),
    ],
)
def test_a_refusal_with_several_causes_says_which(ci_env, code, details, expected):
    ci_env.repository()
    ci_env.add("POST", f"runs/{RUN_ID}/rerun", status=409, json=error(code, "No.", details))

    result = ci_env.on_widget("run", "rerun", str(RUN_ID))

    assert result.exit_code == 1
    assert expected in result.stderr


@pytest.mark.parametrize(
    ("status", "code", "message", "details"),
    [
        (
            409,
            "LimitReached",
            "This Git repository has 500 variables; it can have at most 500.",
            {"name": "variables_per_level", "limit": 500, "used": 500},
        ),
        (
            422,
            "LimitExceeded",
            "A value can have at most 48 KB.",
            {"name": "secret_bytes", "limit": 49152, "used": 50000},
        ),
    ],
)
def test_a_limit_is_said_with_its_numbers(ci_env, status, code, message, details):
    ci_env.repository()
    refused = error(code, message, details)
    ci_env.add("POST", f"runs/{RUN_ID}/rerun", status=status, json=refused)

    result = ci_env.on_widget("run", "rerun", str(RUN_ID), root_json=True)

    assert result.exit_code == 1
    refused = error_object(result)
    assert (refused["code"], refused["message"]) == (code, message)
    assert refused["details"] == details


def test_too_many_runs_say_when_to_try_again(ci_env):
    ci_env.repository()
    refused = error("RateLimited", "Too many runs were started.", {"reason": "run_limit"})
    later = {"Retry-After": "90"}
    ci_env.add("POST", f"runs/{RUN_ID}/rerun", status=429, headers=later, json=refused)

    result = ci_env.on_widget("run", "rerun", str(RUN_ID), root_json=True)

    assert result.exit_code == 1
    refused = error_object(result)
    assert refused["code"] == "RateLimited"
    assert refused["details"] == {"reason": "run_limit"}
    assert refused["message"] == "Too many runs were started. Try again in 90 seconds."


@pytest.mark.parametrize("code", ["CiUnavailable", "ServiceBusy", "PlatformUnavailable"])
def test_an_outage_says_to_try_again(ci_env, code):
    ci_env.repository()
    ci_env.add("POST", f"runs/{RUN_ID}/cancel", status=503, json=error(code, "Not now."))

    result = ci_env.on_widget("run", "cancel", str(RUN_ID))

    assert result.exit_code == 1
    assert "Not now." in result.stderr
    assert "Try again in a few minutes." in result.stderr


@pytest.mark.parametrize("command", ["view", "cancel", "delete"])
def test_the_count_of_a_workflow_is_not_the_number_of_a_run(ci_env, command):
    # `CI #18 (4711)`: "#18" would be another run, perhaps of another workflow.
    ci_env.repository()

    result = ci_env.on_widget("run", command, "#18")

    assert result.exit_code == 2
    assert 'Invalid run "#18"' in result.stderr


@pytest.mark.parametrize(("option", "action"), [([], "cancel"), (["--force"], "force-cancel")])
def test_cancel(ci_env, option, action):
    ci_env.repository()
    path = f"runs/{RUN_ID}/{action}"
    ci_env.add(
        "POST", path, status=202, json={"status": "in_progress", "workflow_run_ref": RUN_REF}
    )

    result = ci_env.on_widget("run", "cancel", str(RUN_ID), *option)

    assert result.exit_code == 0, result.output
    assert len(ci_env.requests("POST", path)) == 1


def test_delete_needs_a_confirmation(ci_env):
    ci_env.repository()

    result = ci_env.on_widget("run", "delete", str(RUN_ID), root_json=True)

    assert result.exit_code == 1
    assert error_object(result)["code"] == "ConfirmationRequired"
    assert not ci_env.requests("DELETE", f"runs/{RUN_ID}")


@pytest.mark.parametrize(("option", "tail"), [([], ""), (["--logs"], "/logs")])
def test_delete(ci_env, option, tail):
    ci_env.repository()
    path = f"runs/{RUN_ID}{tail}"
    ci_env.add("DELETE", path, status=204)

    result = ci_env.on_widget("run", "delete", str(RUN_ID), "--yes", *option)

    assert result.exit_code == 0, result.output
    assert len(ci_env.requests("DELETE", path)) == 1


def test_a_token_cannot_delete(ci_env):
    ci_env.repository()
    ci_env.add(
        "DELETE",
        f"runs/{RUN_ID}",
        status=403,
        json=error("DeveloperSessionRequired", "Sign in as a person."),
    )

    result = ci_env.on_widget("run", "delete", str(RUN_ID), "--yes")

    assert result.exit_code == 1
    assert "Sign in with `rvs auth login`" in result.stderr


def test_review_prints_the_page_of_the_approval(ci_env):
    ci_env.repository()
    waiting = one_run(conclusion=None, status="waiting", waiting_reason="approval")
    ci_env.add("GET", f"runs/{RUN_ID}", json=waiting)
    ci_env.add("GET", f"runs/{RUN_ID}/pending-deployments", any_params=True, json=page([PENDING]))

    result = ci_env.on_widget("run", "review", str(RUN_ID))

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{REVIEW_URL}\n"


def test_review_of_a_run_that_waits_for_nothing(ci_env):
    ci_env.repository()
    ci_env.add("GET", f"runs/{RUN_ID}", json=one_run())
    ci_env.add("GET", f"runs/{RUN_ID}/pending-deployments", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "review", str(RUN_ID))

    assert result.exit_code == 1
    assert "does not wait for an approval" in result.stderr


def test_the_account_of_the_repository_is_used(ci_env):
    ci_env.code.resolve("acme/widget", params={"account_ref": ORG_REF})
    ci_env.add("GET", "runs", any_params=True, json=page([]))

    result = ci_env.on_widget("run", "list", "--account", ORG_REF)

    assert result.exit_code == 0, result.output

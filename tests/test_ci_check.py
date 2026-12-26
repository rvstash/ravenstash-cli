"""`rvs ci check`: which files travel, in which requests, and what the answer means."""

import json

import pytest
from ci_support import CI_FILE, page
from code_support import INTERNAL_HOST, validate_output
from rvs.ci import check as check_module


CI = "on: push\njobs:\n  a:\n    uses: ./.github/workflows/build.yml\n"
BUILD = "on: workflow_call\njobs:\n  b:\n    uses: ./.github/workflows/base.yaml\n"
BASE = "on: workflow_call\njobs: {}\n"


@pytest.fixture
def files(ci_env):
    """A checkout of acme/widget; write its files with the returned function."""
    root = ci_env.checkout({"origin": f"{INTERNAL_HOST}/acme/widget.git"})
    ci_env.code.resolve("acme/widget", params={"realm": "internal"})

    def write(contents, folder=".github/workflows"):
        target = root / folder
        target.mkdir(parents=True, exist_ok=True)
        for name, content in contents.items():
            (target / name).write_text(content, encoding="utf-8")
        return root

    return write


def result_of(path, *, errors=(), notes=()):
    return {"errors": list(errors), "notes": list(notes), "path": path, "valid": not errors}


def answer(ci_env, *results):
    ci_env.add("POST", "check", json=page(list(results)))


def sent_paths(ci_env):
    return [
        [entry["path"] for entry in json.loads(request.content)["files"]]
        for request in ci_env.requests("POST", "check")
    ]


def test_check_sends_every_workflow_file(ci_env, files):
    files({"ci.yml": CI, "build.yml": BUILD, "base.yaml": BASE, "README.md": "no"})
    answer(
        ci_env, *(result_of(f".github/workflows/{n}") for n in ("base.yaml", "build.yml", "ci.yml"))
    )

    result = ci_env.invoke("check")

    assert result.exit_code == 0, result.output
    assert "3 workflow files checked: valid" in result.stdout
    assert sorted(sent_paths(ci_env)[0]) == [
        ".github/workflows/base.yaml",
        ".github/workflows/build.yml",
        CI_FILE,
    ]


def test_a_named_file_travels_with_the_workflows_it_calls(ci_env, files):
    files({"ci.yml": CI, "build.yml": BUILD, "base.yaml": BASE, "other.yml": BASE})
    # A finding in a called file belongs to that file, which was not asked for.
    called = result_of(".github/workflows/build.yml", errors=[{"message": "Bad."}])
    answer(ci_env, result_of(CI_FILE), called)

    result = ci_env.invoke("check", "ci.yml")

    assert result.exit_code == 0, result.output
    assert sent_paths(ci_env) == [
        [CI_FILE, ".github/workflows/build.yml", ".github/workflows/base.yaml"]
    ]


def test_errors_name_the_place_and_exit_1(ci_env, files):
    files({"ci.yml": "on: push\n"})
    problem = {"code": "missing_jobs", "column": 1, "line": 1, "message": "No jobs."}
    note = {"code": "label", "column": None, "line": 4, "message": "No machine has gpu."}
    answer(ci_env, result_of(CI_FILE, errors=[problem], notes=[note]))

    result = ci_env.invoke("check", CI_FILE)

    assert result.exit_code == 1
    assert result.stdout == (
        f"{CI_FILE}:1:1: No jobs. (missing_jobs)\nnote: {CI_FILE}:4: No machine has gpu. (label)\n"
    )
    assert "1 of 1 workflow file is not valid." in result.stderr


def test_check_json(ci_env, files):
    files({"ci.yml": "on: push\n"})
    problem = {"code": "missing_jobs", "column": 1, "line": 1, "message": "No jobs."}
    answer(ci_env, result_of(CI_FILE, errors=[problem]))

    result = ci_env.invoke("check", root_json=True)

    assert result.exit_code == 1
    assert validate_output(result.stdout, "ci-check", array=True)[0]["valid"] is False


def test_our_folder_replaces_githubs(ci_env, files):
    files({"ci.yml": BASE})
    files({"ours.yml": BASE}, ".ravenstash/workflows")
    answer(ci_env, result_of(".ravenstash/workflows/ours.yml"))

    assert ci_env.invoke("check").exit_code == 0
    assert sent_paths(ci_env) == [[".ravenstash/workflows/ours.yml"]]


def test_large_checkouts_take_several_requests_and_calls_stay_together(ci_env, files):
    ci_env.monkeypatch.setattr(check_module, "MAX_REQUEST_BYTES", 700)
    padding = "# " + "x" * 200 + "\n"
    files({"a.yml": padding, "b.yml": padding, "ci.yml": CI, "build.yml": BASE + padding})
    names = ("a.yml", "b.yml", "build.yml", "ci.yml")
    paths = [f".github/workflows/{name}" for name in names]
    ci_env.add("POST", "check", json=page([result_of(path) for path in paths]), reusable=True)

    result = ci_env.invoke("check")

    assert result.exit_code == 0, result.output
    assert sent_paths(ci_env) == [paths[:2], paths[2:]]


def test_a_request_holds_at_most_100_files(ci_env, files):
    names = [f"{number:03}.yml" for number in range(101)]
    files(dict.fromkeys(names, "on: push\n"))
    results = [result_of(f".github/workflows/{name}") for name in names]
    ci_env.add("POST", "check", json=page(results), reusable=True)

    result = ci_env.invoke("check")

    assert result.exit_code == 0, result.output
    assert [len(paths) for paths in sent_paths(ci_env)] == [100, 1]


@pytest.mark.parametrize("content", ["jobs: [unclosed\n", 'jobs: !!int ""\n'])
def test_a_file_that_is_no_yaml_still_travels(ci_env, files, content):
    files({"ci.yml": content})
    problem = {"code": "syntax", "column": 7, "line": 1, "message": "Bad YAML."}
    answer(ci_env, result_of(CI_FILE, errors=[problem]))

    assert ci_env.invoke("check").exit_code == 1


@pytest.mark.parametrize(
    "uses", ["./.env", "./.git/config", "./.github/workflows/../../.env", "./secrets.yml"]
)
def test_a_call_sends_no_other_file_of_the_checkout(ci_env, files, uses):
    root = files({"ci.yml": f"jobs:\n  a:\n    uses: {uses}\n"})
    (root / ".env").write_text("TOKEN=private\n")
    (root / "secrets.yml").write_text("private\n")
    answer(ci_env, result_of(CI_FILE))

    ci_env.invoke("check", "ci.yml")

    assert sent_paths(ci_env) == [[CI_FILE]]


@pytest.fixture
def linked(files):
    """A checkout whose `link.yml` leads to another file of it."""
    root = files({"ci.yml": "jobs:\n  a:\n    uses: ./.github/workflows/link.yml\n"})
    (root / ".env").write_text("TOKEN=private\n")
    (root / ".github" / "workflows" / "link.yml").symlink_to("../../.env")
    return root


def test_a_called_link_sends_no_other_file_of_the_checkout(ci_env, linked):
    answer(ci_env, result_of(CI_FILE))

    result = ci_env.invoke("check")

    assert sent_paths(ci_env) == [[CI_FILE]]
    assert result.exit_code == 1
    assert "It calls .github/workflows/link.yml, which is not a file" in result.stdout


def test_a_called_file_that_is_missing_here_is_an_error(ci_env, files):
    """The default branch may still have it, so Ravenstash calls the file valid."""
    files({"ci.yml": CI, "build.yml": BUILD, "other.yml": BASE})
    paths = [f".github/workflows/{name}" for name in ("build.yml", "ci.yml", "other.yml")]
    ci_env.add("POST", "check", json=page([result_of(path) for path in paths]), reusable=True)
    said = (
        ".github/workflows/build.yml: It calls .github/workflows/base.yaml, "
        "which is not a file of this checkout. (called_workflow_missing)\n"
    )

    result = ci_env.invoke("check", "ci.yml", "other.yml")

    assert result.exit_code == 1
    assert result.stdout == said
    assert "1 of 2 workflow files is not valid." in result.stderr

    ci_env.code.resolve("acme/widget", params={"realm": "internal"})
    result = ci_env.invoke("check", root_json=True)

    assert result.exit_code == 1
    found = validate_output(result.stdout, "ci-check", array=True)
    assert [item["valid"] for item in found] == [False, False, True]
    assert found[0]["errors"][0]["code"] == "called_workflow_missing"


def test_a_missing_file_that_ravenstash_names_too_is_one_error(ci_env, files):
    files({"build.yml": BUILD})
    message = "The file .github/workflows/base.yaml does not exist."
    problem = {"code": "called", "column": 11, "line": 4, "message": message}
    answer(ci_env, result_of(".github/workflows/build.yml", errors=[problem]))

    result = ci_env.invoke("check")

    assert result.exit_code == 1
    assert result.stdout.count("base.yaml") == 1


@pytest.mark.parametrize("folder", ["templates", ".github", ".github/workflows/sub"])
def test_a_file_that_ci_never_reads_is_not_called_valid(ci_env, files, folder):
    ci_env.code.mock.reset()
    files({"ci.yml": "this: is no workflow\n"}, folder)

    result = ci_env.invoke("check", f"{folder}/ci.yml")

    assert result.exit_code == 2
    assert (
        f"{folder}/ci.yml is not directly in .ravenstash/workflows or .github/workflows"
        in " ".join(result.stderr.split())
    )
    assert ci_env.code.requests() == []


def test_a_file_that_is_too_large_is_not_read(ci_env, files):
    root = files({"ci.yml": CI, "build.yml": ""})
    with (root / ".github" / "workflows" / "build.yml").open("wb") as handle:
        # It takes no room on the disk.
        handle.truncate(1 << 30)
    read = []
    text = type(root).read_text
    ci_env.monkeypatch.setattr(
        type(root),
        "read_text",
        lambda path, **options: read.append(path.name) or text(path, **options),
    )

    result = ci_env.invoke("check", "ci.yml")

    assert result.exit_code == 1
    assert ".github/workflows/build.yml is too large to check" in result.stderr
    assert "build.yml" not in read


@pytest.mark.parametrize(
    ("argument", "message"),
    [(".github/workflows/link.yml", "is a link"), (".env", "is not a .yml or .yaml file")],
)
def test_only_workflow_files_are_sent(ci_env, linked, argument, message):
    ci_env.code.mock.reset()

    result = ci_env.invoke("check", CI_FILE, argument)

    assert result.exit_code == 2
    assert message in " ".join(result.stderr.split())
    assert ci_env.code.requests() == []


@pytest.mark.parametrize("link", [".github", ".github/workflows"])
def test_a_folder_that_is_a_link_holds_no_workflows(ci_env, files, link):
    root = files({})
    ci_env.code.mock.reset()
    outside = ci_env.code.work / "elsewhere"
    (outside / "workflows").mkdir(parents=True)
    for folder in (outside, outside / "workflows"):
        (folder / "hosts.yml").write_text("token: private\n")
    (root / ".github" / "workflows").rmdir()
    if link == ".github":
        (root / link).rmdir()
    (root / link).symlink_to(outside, target_is_directory=True)

    result = ci_env.invoke("check")

    assert result.exit_code == 1
    assert "No workflow files" in result.stderr


@pytest.mark.parametrize("uses", ["./../../secret.yml", "./.github/workflows/link.yml"])
def test_a_call_never_reads_outside_of_the_checkout(ci_env, files, uses):
    root = files({"ci.yml": f"jobs:\n  a:\n    uses: {uses}\n"})
    outside = ci_env.code.work / "secret.yml"
    outside.write_text("private\n")
    (root / ".github" / "workflows" / "link.yml").symlink_to(outside)
    answer(ci_env, result_of(CI_FILE))

    ci_env.invoke("check", "ci.yml")

    assert sent_paths(ci_env) == [[CI_FILE]]


def test_a_link_is_no_workflow_file(ci_env, files):
    root = files({"ci.yml": BASE})
    outside = ci_env.code.work / "secret.yml"
    outside.write_text("private\n")
    (root / ".github" / "workflows" / "link.yml").symlink_to(outside)
    answer(ci_env, result_of(CI_FILE))

    ci_env.invoke("check")

    assert sent_paths(ci_env) == [[CI_FILE]]


def test_named_files_must_be_in_the_checkout(ci_env):
    ci_env.checkout()
    (ci_env.tmp_path / "x.yml").write_text(BASE)

    assert "is outside of this checkout" in ci_env.invoke("check", "../../x.yml").stderr
    assert "nope.yml is not a file." in ci_env.invoke("check", "nope.yml").stderr


def test_check_outside_of_a_checkout_or_without_files(ci_env):
    assert ci_env.invoke("check").exit_code == 2
    ci_env.checkout()

    result = ci_env.invoke("check")

    assert result.exit_code == 1
    assert "No workflow files in .ravenstash/workflows or .github/workflows." in result.stderr

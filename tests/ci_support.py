"""Shared harness for `rvs ci` tests: CI objects, and `code_env` with short CI paths.

Use the ``ci_env`` fixture (from ``conftest.py``)::

    def test_list(ci_env):
        ci_env.repository()
        ci_env.add("GET", "runs", params={"limit": 20}, json=page([run()]))
        result = ci_env.invoke("run", "list", "-R", "acme/widget")

``repository`` answers the lookup of ``acme/widget``. Paths are relative to
the Git repository's CI routes; one that starts with ``/`` is used as it is.
The objects have the shape of the ``/v0/ci`` contract.
"""

import json
import re
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from code_support import ORG_REF, REPO_REF, WEB_HOST, CodeEnv, error, git_repository, page, runner
from rvs import output
from rvs.code import discussion


if TYPE_CHECKING:
    from pathlib import Path


CI_PATH = f"/v0/ci/repositories/{REPO_REF}"
RUN_REF = "wr_abcdefgh2345"
RUN_ID = 4711
JOB_REF = "wj_abcdefgh2345"
JOB_ID = 90001
OTHER_JOB_REF = "wj_bcdefghi2345"
WORKFLOW_REF = "wf_abcdefgh"
ENVIRONMENT_REF = "we_abcdefgh"
HEAD_SHA = "a" * 40
CI_FILE = ".github/workflows/ci.yml"
RUN_URL = f"{WEB_HOST}/code/in/acme/widget/actions/runs/{RUN_ID}"
REVIEW_URL = f"{WEB_HOST}/ci/orgs/acme/approvals/{RUN_REF}"
SETTINGS_URL = f"{WEB_HOST}/ci/orgs/acme/repositories/{REPO_REF}/settings/environments"
STEP_IDS = ("0b1e0f0a-0000-4000-8000-000000000001", "0b1e0f0a-0000-4000-8000-000000000002")
NOW = datetime(2026, 12, 24, 10, 0, tzinfo=UTC)
STORAGE = "https://storage.example.test"
# CI's grammar of a write's idempotency key.
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{16,128}")

__all__ = ["ORG_REF", "CiEnv", "error", "page"]


def person(handle: str = "ada") -> dict[str, Any]:
    return {"display_label": handle.title(), "handle": handle, "principal_id": f"pr_{handle}"}


def _with(item: dict[str, Any], overrides: dict[str, Any]) -> dict[str, Any]:
    assert not overrides.keys() - item.keys(), "not a field of the contract"
    return item | overrides


def run(**overrides: Any) -> dict[str, Any]:
    """A run as listings answer it."""
    repository = {
        "name": "widget",
        "namespace_name": "acme",
        "realm": "internal",
        "ref": REPO_REF,
        "visibility": "private",
    }
    return _with(
        {
            "actor": person(),
            "conclusion": "success",
            "created_at": "2026-12-24T09:00:00Z",
            "display_title": "Add the widget",
            "event": "push",
            "head_branch": "main",
            "head_commit": None,
            "head_repository": repository,
            "head_sha": HEAD_SHA,
            "html_url": RUN_URL,
            "id": RUN_ID,
            "name": "CI",
            "origin": "code",
            "path": CI_FILE,
            "platform_reason": None,
            "pull_requests": [],
            "ref": RUN_REF,
            "referenced_workflows": [],
            "repository": repository,
            "review_url": None,
            "run_attempt": 1,
            "run_number": 18,
            "run_started_at": "2026-12-24T09:00:05Z",
            "status": "completed",
            "status_message": None,
            "triggering_actor": person(),
            "trust": "trusted",
            "updated_at": "2026-12-24T09:01:07.123456Z",
            "waiting_reason": None,
            "workflow_ref": WORKFLOW_REF,
        },
        overrides,
    )


def one_run(**overrides: Any) -> dict[str, Any]:
    """A run as `GET runs/{run}` answers it."""
    added = {"actions": [], "errors": [], "notes": [], "workflow_files": []}
    return {
        **run(**{key: value for key, value in overrides.items() if key not in added}),
        **{key: overrides.get(key, value) for key, value in added.items()},
    }


def step(number: int = 1, name: str = "Test", **overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "completed_at": "2026-12-24T09:01:00Z",
            "conclusion": "success",
            "id": STEP_IDS[number - 1],
            "name": name,
            "number": number,
            "started_at": "2026-12-24T09:00:10Z",
            "status": "completed",
        },
        overrides,
    )


def job(name: str = "test", *, ref: str = JOB_REF, **overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "completed_at": "2026-12-24T09:01:05Z",
            "conclusion": "success",
            "created_at": "2026-12-24T09:00:01Z",
            "environment": None,
            "head_branch": "main",
            "head_sha": HEAD_SHA,
            "html_url": f"{RUN_URL}/job/{JOB_ID}",
            "id": JOB_ID,
            "labels": ["ubuntu-latest"],
            "name": name,
            "needs": [],
            "platform_reason": None,
            "ref": ref,
            "run_attempt": 1,
            "run_id": RUN_ID,
            "run_ref": RUN_REF,
            "runner_name": "machine-1",
            "started_at": "2026-12-24T09:00:05Z",
            "status": "completed",
            "status_message": None,
            "steps": [step(1, "Set up job"), step(2, "Test")],
            "waiting_reason": None,
            "workflow_name": "CI",
        },
        overrides,
    )


def running(**overrides: Any) -> dict[str, Any]:
    """The fields of a run or a job that runs."""
    return {"conclusion": None, "status": "in_progress", **overrides}


def log(
    *items: tuple[int, int, list[str], bool],
    following: str = "next",
    complete: bool = False,
    truncated: bool = False,
) -> dict[str, Any]:
    """One answer of the log; an item is (step number, first line, lines, final)."""
    return {
        "complete": complete,
        "items": [
            {"final": final, "first_line": first, "lines": lines, "step": STEP_IDS[number - 1]}
            for number, first, lines, final in items
        ],
        "next": following,
        "truncated": truncated,
    }


def started(**overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "html_url": RUN_URL,
            "replayed": False,
            "run_attempt": 1,
            "workflow_run_id": RUN_ID,
            "workflow_run_ref": RUN_REF,
        },
        overrides,
    )


def artifact(name: str = "dist", **overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "created_at": "2026-12-24T09:01:00Z",
            "digest": None,
            "expired": False,
            "expires_at": "2027-03-24T09:01:00Z",
            "id": 501,
            "name": name,
            "run_attempt": 1,
            "size_bytes": 1000,
            "trust": "trusted",
            "updated_at": "2026-12-24T09:01:00Z",
            "workflow_run": {
                "head_branch": "main",
                "head_sha": HEAD_SHA,
                "id": RUN_ID,
                "ref": RUN_REF,
            },
        },
        overrides,
    )


def workflow(name: str = "CI", **overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "created_at": "2026-12-01T09:00:00Z",
            "html_url": f"{WEB_HOST}/code/in/acme/widget/actions/workflows/ci.yml",
            "name": name,
            "path": CI_FILE,
            "ref": WORKFLOW_REF,
            "state": "active",
            "updated_at": "2026-12-02T09:00:00Z",
            "waits_for_maintainer": False,
        },
        overrides,
    )


def one_workflow(**overrides: Any) -> dict[str, Any]:
    added = {"dispatch": None, "events": ["push"]}
    return {
        **workflow(**{key: value for key, value in overrides.items() if key not in added}),
        **{key: overrides.get(key, value) for key, value in added.items()},
    }


def environment(name: str = "production", **overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "can_admins_bypass": False,
            "created_at": "2026-12-01T09:00:00Z",
            "deployment_branch_policy": None,
            "html_url": SETTINGS_URL,
            "latest_deployment": None,
            "name": name,
            "protection_rules": [],
            "ref": ENVIRONMENT_REF,
            "updated_at": "2026-12-02T09:00:00Z",
        },
        overrides,
    )


REVIEWERS = {
    "prevent_self_review": True,
    "reviewers": [
        {"reviewer": person("grace"), "type": "User"},
        {"reviewer": {"name": "Platform", "team_ref": "tm_abcdefgh"}, "type": "Team"},
    ],
    "type": "required_reviewers",
}


def settings(**overrides: Any) -> dict[str, Any]:
    return _with(
        {
            "account_enabled": True,
            "enabled": True,
            "new_workflows": "enabled",
            "run_fork_pull_requests": False,
            "stop": None,
            "updated_at": "2026-12-02T09:00:00Z",
        },
        overrides,
    )


class CiEnv:
    """`code_env` whose commands start with `rvs ci` and whose paths are CI's."""

    def __init__(self, code: CodeEnv) -> None:
        self.code = code
        self.tmp_path: Path = code.tmp_path
        self.monkeypatch = code.monkeypatch
        self.interactive = code.interactive
        self.press = code.press
        self.checkout = code.checkout
        self.monkeypatch.setattr(discussion, "_now", lambda: NOW)

    def repository(self, **overrides: Any) -> dict[str, Any]:
        return self.code.resolve("acme/widget", repository=git_repository(**overrides))

    @staticmethod
    def _path(path: str) -> str:
        return path if path.startswith("/") else f"{CI_PATH}/{path}"

    def add(self, method: str, path: str, **answer: Any) -> None:
        self.code.add(method, self._path(path), **answer)

    def requests(self, method: str, path: str) -> list[Any]:
        return self.code.requests(method, self._path(path))

    def sent(self, method: str, path: str) -> Any:
        """The JSON body of the last request to *path*."""
        return self.code.request_json(method, self._path(path))

    def sent_with_key(self, path: str) -> Any:
        """The body of a write that starts something, without its idempotency key."""
        body = self.sent("POST", path)
        assert IDEMPOTENCY_KEY.fullmatch(body.pop("idempotency_key"))
        return body

    def store(self, name: str, content: bytes) -> str:
        """Serve *content* from storage, to a client without a Ravenstash credential."""
        url = f"{STORAGE}/{name}?signature=secret-signature"
        self.code.mock.add_response(method="GET", url=url, content=content)
        return url

    def invoke(self, *args: str, input: str | bytes | None = None, root_json: bool = False) -> Any:
        from rvs.cli import app

        argv = [*(["--json"] if root_json else []), "ci", *args]
        result = runner.invoke(app, argv, input=input)
        output.set_json(False)
        return result

    def on_widget(self, *args: str, **options: Any) -> Any:
        """Run a command on ``acme/widget``."""
        return self.invoke(*args, "-R", "acme/widget", **options)


def table_rows(text: str) -> list[list[str]]:
    """The cells of a listing that a script reads."""
    return [line.split("\t") for line in text.splitlines()]


def error_object(result: Any) -> dict[str, Any]:
    """The JSON error on stderr of a command that ran with root ``--json``."""
    lines = [json.loads(line) for line in result.stderr.splitlines() if line.startswith("{")]
    return [line for line in lines if line.get("level") == "error"][-1]

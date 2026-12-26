"""``--json FIELDS`` of `rvs ci`: gh's field names, and Ravenstash's own beside them.

``databaseId`` is the number of a run or a job, as in gh, and ``ref`` its
stable reference. A workflow has no number: ``id``, ``workflowDatabaseId``, and
``workflowRef`` are its ``wf_...`` reference. A conclusion is ``""`` until there
is one, as gh writes it. Every field set has a JSON Schema snapshot beside those
of `rvs code`.
"""

from typing import Any

from ..code.fields import Extractor, field_set, key, moment, person


def _objects(value: object) -> list[dict[str, Any]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _conclusion(item: dict[str, Any]) -> str:
    return str(item.get("conclusion") or "")


def _flag(name: str) -> Extractor:
    return lambda item: bool(item.get(name))


def step(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "completedAt": moment(item.get("completed_at")),
        "conclusion": _conclusion(item),
        "name": item.get("name"),
        "number": item.get("number"),
        "startedAt": moment(item.get("started_at")),
        "status": item.get("status"),
    }


def job(item: dict[str, Any]) -> dict[str, Any]:
    environment = item.get("environment")
    return {
        "completedAt": moment(item.get("completed_at")),
        "conclusion": _conclusion(item),
        "databaseId": item.get("id"),
        "environment": environment.get("name") if isinstance(environment, dict) else None,
        "labels": list(item.get("labels") or []),
        "name": item.get("name"),
        "needs": list(item.get("needs") or []),
        "platformReason": item.get("platform_reason"),
        "ref": item.get("ref"),
        "startedAt": moment(item.get("started_at")),
        "status": item.get("status"),
        "statusMessage": item.get("status_message"),
        "steps": [step(entry) for entry in _objects(item.get("steps"))],
        "url": item.get("html_url"),
        "waitingReason": item.get("waiting_reason"),
    }


def artifact(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "createdAt": moment(item.get("created_at")),
        "digest": item.get("digest"),
        "expired": bool(item.get("expired")),
        "expiresAt": moment(item.get("expires_at")),
        "id": item.get("id"),
        "name": item.get("name"),
        "runAttempt": item.get("run_attempt"),
        "sizeInBytes": item.get("size_bytes"),
        "trust": item.get("trust"),
    }


def problem(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": item.get("code"),
        "column": item.get("column"),
        "help": item.get("help"),
        "line": item.get("line"),
        "message": item.get("message"),
        "path": item.get("path"),
    }


def _pending(item: dict[str, Any]) -> dict[str, Any]:
    environment = item.get("environment") or {}
    return {
        "currentUserCanApprove": bool(item.get("current_user_can_approve")),
        "environment": environment.get("name"),
        "reviewUrl": item.get("review_url"),
        "waitTimer": item.get("wait_timer"),
        "waitTimerStartedAt": moment(item.get("wait_timer_started_at")),
    }


_RUN: dict[str, Extractor] = {
    "actor": lambda r: person(r.get("actor")),
    "attempt": key("run_attempt"),
    "conclusion": _conclusion,
    "createdAt": key("created_at"),
    "databaseId": key("id"),
    "displayTitle": key("display_title"),
    "event": key("event"),
    "headBranch": lambda r: r.get("head_branch") or "",
    "headSha": key("head_sha"),
    "name": key("name"),
    "number": key("run_number"),
    "origin": key("origin"),
    "platformReason": key("platform_reason"),
    "ref": key("ref"),
    "reviewUrl": key("review_url"),
    "startedAt": key("run_started_at"),
    "status": key("status"),
    "statusMessage": key("status_message"),
    "triggeringActor": lambda r: person(r.get("triggering_actor")),
    "trust": key("trust"),
    "updatedAt": key("updated_at"),
    "url": key("html_url"),
    "waitingReason": key("waiting_reason"),
    "workflowDatabaseId": key("workflow_ref"),
    "workflowName": key("name"),
    "workflowPath": key("path"),
    "workflowRef": key("workflow_ref"),
}
RUN_FIELDS = field_set("ci-run", _RUN)
RUN_VIEW_FIELDS = field_set(
    "ci-run-view",
    {
        **_RUN,
        "artifacts": lambda r: [artifact(item) for item in _objects(r.get("_artifacts"))],
        "errors": lambda r: [problem(item) for item in _objects(r.get("errors"))],
        "jobs": lambda r: [job(item) for item in _objects(r.get("_jobs"))],
        "notes": lambda r: [problem(item) for item in _objects(r.get("notes"))],
        "pendingDeployments": lambda r: [_pending(item) for item in _objects(r.get("_pending"))],
    },
)
STARTED_FIELDS = field_set(
    "ci-run-started",
    {
        "attempt": key("run_attempt"),
        "databaseId": key("workflow_run_id"),
        "ref": key("workflow_run_ref"),
        "replayed": _flag("replayed"),
        "url": key("html_url"),
    },
)

_WORKFLOW: dict[str, Extractor] = {
    "createdAt": key("created_at"),
    "id": key("ref"),
    "name": key("name"),
    "path": key("path"),
    "state": key("state"),
    "updatedAt": key("updated_at"),
    "url": key("html_url"),
    "waitsForMaintainer": _flag("waits_for_maintainer"),
}
WORKFLOW_FIELDS = field_set("ci-workflow", _WORKFLOW)


def _inputs(workflow: dict[str, Any]) -> list[dict[str, Any]] | None:
    dispatch = workflow.get("dispatch")
    if not isinstance(dispatch, dict):
        return None
    return [
        {
            "default": item.get("default"),
            "description": item.get("description"),
            "name": item.get("name"),
            "options": list(item.get("options") or []),
            "required": bool(item.get("required")),
            "type": item.get("type"),
        }
        for item in _objects(dispatch.get("inputs"))
    ]


WORKFLOW_VIEW_FIELDS = field_set(
    "ci-workflow-view",
    {**_WORKFLOW, "events": lambda r: list(r.get("events") or []), "inputs": _inputs},
)

SECRET_FIELDS = field_set(
    "ci-secret",
    {
        "createdAt": key("created_at"),
        "lastUsedAt": key("last_used_at"),
        "name": key("name"),
        "updatedAt": key("updated_at"),
        "visibility": key("visibility"),
    },
)
VARIABLE_FIELDS = field_set(
    "ci-variable",
    {
        "createdAt": key("created_at"),
        "name": key("name"),
        "updatedAt": key("updated_at"),
        "value": key("value"),
        "visibility": key("visibility"),
    },
)
CACHE_FIELDS = field_set(
    "ci-cache",
    {
        "createdAt": key("created_at"),
        "id": key("id"),
        "key": key("key"),
        "lastAccessedAt": key("last_accessed_at"),
        "ref": key("ref"),
        "sizeInBytes": key("size_bytes"),
        "trust": key("trust"),
        "version": key("version"),
    },
)


def _deployment(environment: dict[str, Any]) -> dict[str, Any] | None:
    found = environment.get("latest_deployment")
    if not isinstance(found, dict):
        return None
    return {
        "createdAt": moment(found.get("created_at")),
        "id": found.get("id"),
        "ref": found.get("ref"),
        "sha": found.get("sha"),
        "state": found.get("state"),
        "url": found.get("html_url"),
    }


ENVIRONMENT_FIELDS = field_set(
    "ci-environment",
    {
        "canAdminsBypass": _flag("can_admins_bypass"),
        "createdAt": key("created_at"),
        "deploymentBranchPolicy": key("deployment_branch_policy"),
        "id": key("ref"),
        "latestDeployment": _deployment,
        "name": key("name"),
        "protectionRules": lambda r: _objects(r.get("protection_rules")),
        "updatedAt": key("updated_at"),
        "url": key("html_url"),
    },
)


def _stop(settings: dict[str, Any]) -> dict[str, Any] | None:
    found = settings.get("stop")
    if not isinstance(found, dict):
        return None
    return {"message": found.get("message"), "scope": found.get("scope")}


_SETTINGS: dict[str, Extractor] = {
    "accountEnabled": lambda r: r.get("account_enabled") is not False,
    "enabled": _flag("enabled"),
    "newWorkflows": key("new_workflows"),
    "runForkPullRequests": _flag("run_fork_pull_requests"),
    "stop": _stop,
    "updatedAt": key("updated_at"),
}
SETTINGS_FIELDS = field_set("ci-settings", _SETTINGS)
STATUS_FIELDS = field_set(
    "ci-status",
    {
        **_SETTINGS,
        "latestRuns": lambda r: [RUN_FIELDS.project(item) for item in _objects(r.get("_runs"))],
        "workflows": lambda r: [
            WORKFLOW_FIELDS.project(item) for item in _objects(r.get("_workflows"))
        ],
    },
)


def _report_workflow(item: dict[str, Any]) -> dict[str, Any]:
    needs = item.get("needs") or {}
    return {
        "deploys": bool(item.get("deploys")),
        "errors": [problem(entry) for entry in _objects(item.get("errors"))],
        "events": list(item.get("events") or []),
        "name": item.get("name"),
        "needs": {
            "actions": list(needs.get("actions") or []),
            "allSecrets": bool(needs.get("all_secrets")),
            "environments": list(needs.get("environments") or []),
            "labels": list(needs.get("labels") or []),
            "missingLabels": list(needs.get("missing_labels") or []),
            "secrets": list(needs.get("secrets") or []),
            "variables": list(needs.get("variables") or []),
        },
        "notes": [problem(entry) for entry in _objects(item.get("notes"))],
        "path": item.get("path"),
        "publishes": bool(item.get("publishes")),
        "scheduled": bool(item.get("scheduled")),
        "usesSecrets": bool(item.get("uses_secrets")),
        "valid": bool(item.get("valid")),
    }


# `rvs --json ci enable --dry-run`.
REPORT_FIELDS = field_set(
    "ci-report",
    {
        "commitSha": key("commit_sha"),
        "workflows": lambda r: [_report_workflow(item) for item in _objects(r.get("workflows"))],
    },
)
CHECK_FIELDS = field_set(
    "ci-check",
    {
        "errors": lambda r: [problem(item) for item in _objects(r.get("errors"))],
        "notes": lambda r: [problem(item) for item in _objects(r.get("notes"))],
        "path": key("path"),
        "valid": _flag("valid"),
    },
)

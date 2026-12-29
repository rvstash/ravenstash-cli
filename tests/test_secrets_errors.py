"""`rvs secrets` copy for API refusals and its own errors."""

import ast
import json
import re
from pathlib import Path

import httpx2 as httpx
import pytest
from rvs import output
from rvs.client import ApiError, ApiRouteRetiredError, RequestTooLargeError
from rvs.secrets.errors import (
    ErrorContext,
    SecretsError,
    describe_api_error,
    fail,
    invalid_response,
    limit_of,
    linked_environment_protected,
    reported,
)


def error(status: int, code: str | None, message: str = "Refused.", **details: object) -> ApiError:
    detail: dict[str, object] = {"code": code, "message": message, **details}
    return ApiError(status, detail, request_id="rvs-req-1")


def describe(exc: ApiError, **context: object) -> str:
    return describe_api_error(exc, ErrorContext(**context))  # type: ignore[arg-type]


@pytest.fixture(autouse=True)
def _text_output():
    output.set_json(False)
    yield
    output.set_json(False)


# ── sign-in and credentials ───────────────────────────────────────────────────


@pytest.mark.parametrize("code", ["InvalidCredential", "Unauthorized", None])
def test_an_invalid_sign_in_names_login_and_the_token(code: str | None) -> None:
    message = describe(error(401, code))

    assert message == (
        "Your sign-in is no longer valid, or the token in RVS_TOKEN expired or was revoked. "
        "Run rvs auth login, or replace the token."
    )


def test_an_invalid_ci_workload_session_points_at_the_workload() -> None:
    message = describe(error(401, "WorkloadSessionExpired"), credential_source="oidc")

    assert message.startswith("The CI workload session is no longer valid.")


def test_a_stale_session_asks_to_run_again_then_sign_in() -> None:
    assert describe(error(401, "CredentialStale")) == (
        "Your access changed after this credential was checked (account, organization or "
        "role). Run the command again; if it repeats, run rvs auth login."
    )


def test_a_stale_token_points_at_its_grant() -> None:
    assert describe(error(401, "CredentialStale"), credential_source="token") == (
        "Your access changed after this credential was checked (account, organization or "
        "role). Run the command again; if it repeats, check the grant of the token in RVS_TOKEN."
    )


def test_a_stale_ci_workload_session_points_at_the_workload() -> None:
    message = describe(error(401, "CredentialStale"), credential_source="oidc")

    assert message.startswith("The CI workload's access changed after its session was checked")
    assert "also after a new exchange. Run the job again" in message
    assert "check the workload, its trust, and its grant" in message
    assert "auth login" not in message and "RVS_TOKEN" not in message


def test_a_stale_kubernetes_workload_session_points_at_its_trust(monkeypatch) -> None:
    monkeypatch.setenv("RVS_AUTH", "kubernetes")

    message = describe(error(401, "CredentialStale"), credential_source="oidc")

    assert message.startswith(
        "The Kubernetes workload's access changed after its session was checked"
    )
    assert "Retry later" in message
    assert "its Kubernetes trust" in message
    assert "job" not in message and "auth login" not in message and "RVS_TOKEN" not in message
    invalid = describe(error(401, "Unauthorized"), credential_source="oidc")
    assert invalid.startswith("The Kubernetes workload session is no longer valid.")


def test_an_environment_that_blocks_the_command_line_gets_the_browser_link() -> None:
    message = describe(
        error(
            403,
            "CliAccessBlocked",
            web_url="https://app.example.test/x",
            environment_refs=["se_8rkw2n4z"],
        ),
        environment="prod",
    )

    assert message.startswith(
        "The project's settings block the command line for the protected environment prod: a "
        "signed-in device never reads or changes its values. Use the browser: "
        "https://app.example.test/x. For a CI job, use a workload whose grant names this "
        "environment;"
    )
    assert "at most 90 days for a personal access token" in message


def test_a_block_names_every_environment_and_drops_a_missing_link() -> None:
    slugs = {"se_8rkw2n4z": "prod", "se_6pjt3v5c": "platform"}
    message = describe(
        error(403, "CliAccessBlocked", environment_refs=["se_8rkw2n4z", "se_6pjt3v5c"]),
        environment="prod",
        environment_slug=slugs.get,
    )

    assert "Use the browser" not in message
    assert "the protected environments prod and platform:" in message


def test_a_block_without_a_known_name_shows_the_reference() -> None:
    message = describe(error(403, "CliAccessBlocked", environment_refs=["se_8rkw2n4z"]))

    assert "the protected environment se_8rkw2n4z:" in message


def test_an_expiry_refusal_names_the_maximum_days() -> None:
    message = describe(error(403, "CredentialExpiryRequired", max_days=90), environment="prod")

    assert message == (
        "This token cannot use values in the protected environment 'prod': it has no expiry, "
        "or it expires more than 90 days from now. Use a token that expires within 90 days."
    )


# ── beta access and key custody ───────────────────────────────────────────────


BETA = {"capability": "secrets.beta_access"}


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        (
            "secrets_beta_access_required",
            "Secrets management is not turned on for org:acme. Contact support@ravenstash.com.",
        ),
        (
            None,
            "Secrets management is not turned on for org:acme. Contact support@ravenstash.com.",
        ),
        (
            "secrets_beta_access_revoked",
            "Secrets management is turned off for org:acme. Its secrets are kept. "
            "Contact support@ravenstash.com.",
        ),
        (
            "billing_suspended",
            "org:acme cannot use secrets management right now (billing_suspended). "
            "Contact support@ravenstash.com.",
        ),
        (
            "decision_missing",
            "org:acme cannot use secrets management right now (decision_missing). "
            "Contact support@ravenstash.com.",
        ),
    ],
)
def test_beta_access_refusals_follow_their_reason(reason: str | None, expected: str) -> None:
    details = {**BETA, **({"reason": reason} if reason else {})}

    message = describe(error(403, "SecretsBetaAccessRequired", **details), account="org:acme")

    assert message == expected
    assert "auth login" not in message
    assert "token" not in message


def test_beta_access_without_an_account_name_says_this_account() -> None:
    assert describe(error(403, "SecretsBetaAccessRequired", **BETA)) == (
        "Secrets management is not turned on for this account. Contact support@ravenstash.com."
    )
    assert describe(
        error(403, "SecretsBetaAccessRequired", reason="operator_blocked", **BETA)
    ).startswith("This account cannot use secrets management right now (operator_blocked).")


def test_beta_access_json_errors_keep_the_capability(capsys) -> None:
    output.set_json(True)
    exc = error(403, "SecretsBetaAccessRequired", reason="secrets_beta_access_revoked", **BETA)

    with pytest.raises(SystemExit) as exited:
        fail(exc, ErrorContext(account="org:acme"))

    assert exited.value.code == 1
    printed = json.loads(capsys.readouterr().err)
    assert printed == {
        "level": "error",
        "message": "Secrets management is turned off for org:acme. Its secrets are kept. "
        "Contact support@ravenstash.com.",
        "http_status": 403,
        "code": "SecretsBetaAccessRequired",
        "details": {"capability": "secrets.beta_access", "reason": "secrets_beta_access_revoked"},
        "request_id": "rvs-req-1",
    }


def test_key_custody_is_not_ready_for_the_account() -> None:
    exc = error(503, "ServiceUnavailable", reason="key_custody_not_ready")

    assert describe(exc, account="org:acme") == (
        "Secrets management is not ready for org:acme yet, although its access is granted. "
        "Retry later; if it lasts, contact support@ravenstash.com."
    )


def test_an_account_still_being_set_up_says_to_retry() -> None:
    exc = error(503, "ServiceUnavailable", reason="platform_projection_pending")

    assert describe(exc) == (
        "Your account's latest changes have not reached secrets management yet; "
        "retry in a few seconds."
    )
    # Another 503 reason, or none, is an outage.
    assert describe(error(503, "ServiceUnavailable", reason="other")).startswith(
        "Secrets management is unavailable"
    )


# ── access, accounts, and selection ───────────────────────────────────────────


def test_inactive_customers_and_namespaces() -> None:
    assert describe(error(403, "CustomerInactive")) == (
        "This account is not active, so its secrets cannot be used."
    )
    assert describe(error(403, "NamespaceInactive"), namespace="platform") == (
        "The namespace platform is not active, so its projects cannot be used."
    )
    assert describe(error(403, "NamespaceInactive")).startswith("The namespace is not active")


def test_access_denied_names_the_missing_capability() -> None:
    message = describe(
        error(403, "Forbidden", required="value.read", environment_refs=["se_4nhx8r2w"]),
        project="payments-api",
        environment="dev",
    )

    assert message == (
        "Your access to payments-api / dev does not allow this (needs value.read). "
        "Ask a project admin."
    )
    assert describe(error(403, "Forbidden")) == (
        "Your access to this project does not allow this. Ask a project admin."
    )


def test_management_by_automation_needs_a_signed_in_session() -> None:
    message = describe(
        error(403, "Forbidden", required="project.create"),
        credential_source="token",
        management=True,
    )

    assert message.startswith("Managing projects needs a signed-in session")


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("token", "RVS_TOKEN acts for one account only; if the account selected with --account"),
        ("oidc", "The CI workload in RVS_WORKLOAD acts for one account only; if the account"),
        ("session", "If the project belongs to another account, pass --account"),
    ],
)
def test_an_account_the_credential_cannot_act_for_explains_the_credential(
    source: str, expected: str
) -> None:
    # The service answers 404, as for a project that does not exist.
    message = describe(
        error(404, "NotFound", "Project not found."),
        credential_source=source,
        account_ref="ac_acme2345",
    )

    assert message.startswith(
        "Project not found. Check --project, --env and --path, or run rvs secrets status. "
        + expected
    )


def test_not_found_adds_the_account_hint_only_for_a_device_session() -> None:
    exc = error(404, "NotFound", "Project not found.")

    session = describe(exc)
    token = describe(exc, credential_source="token")

    assert session == (
        "Project not found. Check --project, --env and --path, or run rvs secrets status. "
        "If the project belongs to another account, pass --account or run rvs account switch; "
        "you must be a member of that account."
    )
    assert token == (
        "Project not found. Check --project, --env and --path, or run rvs secrets status."
    )


def test_not_found_names_renamed_environments_and_missing_keys() -> None:
    message = describe(
        error(404, "NotFound", "Not found.", hint="environment_renamed", keys=["A", "B"]),
        credential_source="token",
    )

    assert "renamed; run rvs secrets environment list, and use the new slug." in message
    assert "Keys: A, B." in message


def test_renames_name_the_current_reference() -> None:
    slugs = {"se_4nhx8r2w": "development"}.get
    environment = describe(
        error(
            404, "NotFound", "Not found.", hint="environment_renamed", environment_ref="se_4nhx8r2w"
        ),
        environment_slug=slugs,
    )
    folder = describe(
        error(404, "NotFound", "Not found.", hint="folder_renamed", folder_ref="sf_23456789")
    )
    project = describe(
        error(404, "NotFound", "Not found.", hint="project_renamed", project_ref="sp_k7qf2m9d")
    )

    assert environment == (
        "Not found. The environment has been renamed (now development); run "
        "rvs secrets environment list, and use the new slug."
    )
    assert folder == (
        "Not found. The folder has been renamed (folder sf_23456789); run "
        "rvs secrets folder list --recursive, and use its new path."
    )
    assert project == (
        "Not found. The project has been renamed; pass --project sp_k7qf2m9d, or run "
        "rvs secrets project list."
    )


def test_an_ambiguous_project_lists_its_matches() -> None:
    message = describe(
        error(
            409,
            "ProjectSelectorAmbiguous",
            matches=[
                {"ref": "sp_k7qf2m9d", "namespace": {"ref": "in_abcdefgh", "name": "platform"}},
                {"ref": "sp_m3nq7r8s", "namespace": "web"},
                "junk",
            ],
        ),
        project="payments-api",
    )

    assert message == (
        "Several projects are named payments-api: platform/payments-api (sp_k7qf2m9d), "
        "web/payments-api (sp_m3nq7r8s). Use NAMESPACE/NAME or the sp_ ref."
    )


def test_a_protected_link_steers_to_the_flag() -> None:
    message = describe(error(409, "LinkedEnvironmentProtected"), environment="prod")

    assert message == linked_environment_protected("prod")
    assert "Pass --env prod on each command" in message


# ── writes and conflicts ──────────────────────────────────────────────────────


def test_conflicts_have_their_own_copy() -> None:
    assert describe(
        error(409, "KeyCaseConflict", conflicts=[{"key": "db_host", "stored_key": "DB_HOST"}]),
        environment="dev",
        path="/",
        key="db_host",
    ) == (
        "A secret named DB_HOST already exists at dev:/ (you typed db_host). "
        "Run again with --yes to update DB_HOST; it keeps its name."
    )
    assert "DB_HOST" in describe(error(409, "KeyCaseConflict", stored_key="DB_HOST"))
    assert describe(error(409, "RevisionConflict", current_revision=4)) == (
        "The environment changed after the preview; run the command again."
    )
    assert describe(error(409, "FolderNotEmpty"), path="/api") == (
        "Folder /api is not empty. Pass --recursive to delete it with its contents."
    )
    assert describe(error(409, "NameConflict", "A folder named api already exists.")) == (
        "A folder named api already exists."
    )
    assert describe(error(409, "DuplicateKey", paths=["/a", "/b"])) == (
        "Two secrets in /a and /b have the same name ignoring case. "
        "Narrow --path or rename one of them."
    )
    assert describe(error(409, "RevisionConflict", reason="version_mismatch")) == (
        "A secret changed after it was read; run the command again."
    )
    assert describe(
        error(409, "RevisionConflict", reason="version_mismatch", ordinals=[1]),
        keys_by_ordinal=lambda ordinals: [["A", "B"][index] for index in ordinals],
    ) == ("A secret changed after it was read: B; run the command again.")
    assert describe(error(409, "NameConflict", reason="former_slug")) == (
        "That slug belonged to another environment of this project before it was renamed, "
        "and stays reserved for it. Choose another slug."
    )
    assert describe(error(409, "SnapshotChanged")) == (
        "The secrets changed while they were read page by page; run the command again."
    )


def test_a_refused_revert_lists_the_changed_keys() -> None:
    exc = error(409, "RevertConflict", ordinals=[2, 0])

    with_keys = describe(
        exc,
        change_set="sc_23456789",
        keys_by_ordinal=lambda ordinals: [["A", "B", "C"][index] for index in ordinals],
    )

    assert with_keys == "These items changed after sc_23456789, so the revert was refused: C, A."
    assert describe(exc) == "Some items changed after that change set, so the revert was refused."


@pytest.mark.parametrize(
    ("details", "expected"),
    [
        ({"name": "listing_keys", "limit": 5000, "used": 5000}, ("listing_keys", 5000)),
        ({"name": "listing_keys"}, ("listing_keys", None)),
        # The earlier form.
        ({"limit": "listing_keys", "maximum": 5000}, ("listing_keys", 5000)),
        ({"limit": "listing_keys"}, ("listing_keys", None)),
        ({"name": 7, "limit": True}, (None, None)),
        ({}, (None, None)),
    ],
)
def test_a_limit_is_read_in_both_forms(details: dict, expected: tuple) -> None:
    assert limit_of(details) == expected


def test_limits_validation_and_reused_keys() -> None:
    assert describe(error(413, "RequestTooLarge")) == (
        "The request is larger than the 1 MiB request limit."
    )
    assert describe(error(422, "LimitExceeded", name="bundle_entries")) == (
        "The request exceeds a server limit (bundle_entries)."
    )
    assert describe(error(422, "LimitExceeded", name="bundle_entries", limit=5000)) == (
        "The request exceeds a server limit (bundle_entries: at most 5,000 secrets in one "
        "read). Narrow --path or --key, or drop --recursive."
    )
    assert describe(error(422, "LimitExceeded", name="new_limit", limit=7)) == (
        "The request exceeds a server limit (new_limit: at most 7)."
    )
    assert describe(
        error(409, "LimitReached", name="secrets_per_folder", limit=2000, used=2000)
    ) == (
        "There is no room for more (secrets_per_folder: at most 2,000, 2,000 now). "
        "Remove something first."
    )
    assert describe(error(409, "LimitReached", name="new_limit")) == (
        "There is no room for more (new_limit). Remove something first."
    )
    assert describe(error(409, "LimitReached")) == (
        "There is no room for more. Remove something first."
    )
    validation = error(
        422,
        "ValidationFailed",
        errors=[
            {"location": ["body", "paths", 0], "message": "x", "type": "string_pattern_mismatch"},
            {"location": ["body", "key"], "message": "x", "type": "missing"},
        ],
    )
    assert describe(validation) == (
        "The server rejected the request: body.paths.0 (string_pattern_mismatch); "
        "body.key (missing)."
    )
    assert describe(error(422, "ValidationFailed")) == "The server rejected the request."
    assert describe(error(422, "ValidationFailed", reason="expand_old_version")) == (
        "The server rejected the request (expand_old_version)."
    )
    assert describe(error(409, "IdempotencyConflict")) == (
        "Internal error: a retry changed its request. Report it with request ID rvs-req-1."
    )
    assert describe(error(400, "InvalidCursor")) == (
        "The service refused a page cursor rvs sent; run the command again (request ID rvs-req-1)."
    )


def test_step_up_rate_limits_and_outages() -> None:
    assert describe(error(428, "RecentAuthenticationRequired")).startswith(
        "This action needs a recent sign-in in the browser"
    )
    limited = ApiError(429, {"code": "RateLimited", "message": "slow"}, retry_after=7)
    assert describe(limited) == "Too many requests; retry after 7 seconds."
    assert describe(error(429, "RateLimited")) == "Too many requests; retry later."
    for code in (
        "SecretsUnavailable",
        "ServiceBusy",
        "KeyServiceUnavailable",
        "PlatformUnavailable",
        "CentralUnavailable",
    ):
        assert describe(error(503, code)) == (
            "Secrets management is unavailable right now (request ID rvs-req-1). "
            "rvs does not fall back to cached values."
        )
    assert describe(ApiError(504, {"code": None, "message": None})).startswith(
        "Secrets management is unavailable right now (no request ID)."
    )


GATEWAY_PAGE = "<html><body><h1>502 Bad Gateway</h1>planted-page</body></html>"


@pytest.mark.parametrize(
    ("status", "retry_after", "expected"),
    [
        (
            502,
            None,
            "Secrets management is unavailable right now (request ID rvs-sent-1). "
            "rvs does not fall back to cached values.",
        ),
        (
            500,
            None,
            "Secrets management is unavailable right now (request ID rvs-sent-1). "
            "rvs does not fall back to cached values.",
        ),
        (429, 3.0, "Too many requests; retry after 3 seconds."),
        (429, None, "Too many requests; retry later."),
        (413, None, "The request is larger than the 1 MiB request limit."),
        (
            404,
            None,
            "The Ravenstash API answered HTTP 404 without an error rvs can read "
            "(request ID rvs-sent-1).",
        ),
    ],
)
def test_a_body_that_is_not_an_api_error_is_mapped_by_status_and_never_shown(
    status: int, retry_after: float | None, expected: str
) -> None:
    exc = ApiError(
        status, GATEWAY_PAGE, retry_after=retry_after, request_id="rvs-sent-1", unreadable=True
    )

    message = describe(exc, not_found="No folder /api in dev.")

    assert message == expected
    assert "planted-page" not in message
    assert "planted-page" not in json.dumps(exc.error_fields())


def test_unmapped_errors_show_the_server_message_and_request_id() -> None:
    assert describe(error(500, "InternalServerError", "Something broke.")) == (
        "Something broke. (request ID rvs-req-1)"
    )
    assert describe(error(400, "Teapot", "")) == "HTTP 400 Teapot (request ID rvs-req-1)"
    assert describe(ApiError(502, "version mismatch")) == (
        "HTTP 502: version mismatch (no request ID)"
    )
    assert describe(ApiRouteRetiredError()).startswith("This rvs release is no longer supported")


# ── reporting ─────────────────────────────────────────────────────────────────


def test_local_errors_exit_with_their_code(capsys) -> None:
    output.set_json(True)

    with pytest.raises(SystemExit) as exited, reported(ErrorContext()):
        raise SecretsError("No project selected.", code="SelectionRequired", exit_code=2)

    assert exited.value.code == 2
    assert json.loads(capsys.readouterr().err) == {
        "level": "error",
        "message": "No project selected.",
        "code": "SelectionRequired",
    }


def test_a_declined_question_prints_cancelled(capsys) -> None:
    with pytest.raises(SystemExit) as exited, reported(ErrorContext()):
        raise SecretsError("Cancelled.", code="Cancelled")

    assert exited.value.code == 1
    assert capsys.readouterr().err.strip() == "Cancelled."


def test_network_failures_and_oversized_requests(capsys) -> None:
    output.set_json(True)

    with pytest.raises(SystemExit), reported(ErrorContext()):
        raise httpx.ConnectError("refused")
    network = json.loads(capsys.readouterr().err)
    with pytest.raises(SystemExit), reported(ErrorContext()):
        raise RequestTooLargeError(2_000_000)
    too_large = json.loads(capsys.readouterr().err)

    assert network["code"] == "NetworkError"
    assert "does not fall back to cached values" in network["message"]
    assert too_large["code"] == "RequestTooLarge"
    assert too_large["details"] == {"size": 2_000_000, "limit_bytes": 1_048_576}


def test_other_exceptions_pass_through() -> None:
    with pytest.raises(KeyError), reported(ErrorContext()):
        raise KeyError("x")
    with pytest.raises(KeyError):
        fail(KeyError("y"))


def test_api_errors_report_their_copy_with_the_json_fields(capsys) -> None:
    output.set_json(True)

    with pytest.raises(SystemExit), reported(ErrorContext(credential_source="token")):
        raise error(404, "NotFound", "Project not found.", hint="environment_renamed")

    printed = json.loads(capsys.readouterr().err)
    assert printed["code"] == "NotFound"
    assert printed["http_status"] == 404
    assert printed["request_id"] == "rvs-req-1"
    assert printed["details"] == {"hint": "environment_renamed"}


def test_a_lookup_404_uses_its_own_copy_unless_the_server_hints() -> None:
    missing = "No secret named DB_HOST at dev:/. It may be in another folder."

    plain = describe(error(404, "NotFound"), not_found=missing, credential_source="token")
    session = describe(error(404, "NotFound"), not_found=missing)
    renamed = describe(
        error(404, "NotFound", "Environment renamed.", hint="environment_renamed"),
        not_found=missing,
    )

    assert plain == missing
    assert session == (
        f"{missing} If the project belongs to another account, pass --account or run rvs "
        "account switch; you must be a member of that account."
    )
    assert renamed.startswith("Environment renamed. The environment has been renamed")


def test_an_unusable_answer_names_what_was_invalid() -> None:
    default = invalid_response()
    bundle = invalid_response("bundle")

    assert str(default) == "Ravenstash returned an invalid secrets management response."
    assert str(bundle) == "Ravenstash returned an invalid bundle."
    assert default.code == bundle.code == "InvalidResponse"
    assert default.exit_code == bundle.exit_code == 1


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (["history", "KEY", "--limit", "500"], "Invalid value for '--limit'"),
        (["frob"], "No such command 'frob'."),
        (["get"], "Missing argument 'KEY'."),
        (["folder", "create"], "Missing argument 'PATH'."),
        (["list", "--bogus"], "No such option: --bogus"),
    ],
)
def test_usage_errors_follow_root_json(arguments: list[str], message: str) -> None:
    from rvs.cli import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, ["--json", "secrets", *arguments])

    assert result.exit_code == 2
    lines = [line for line in result.stderr.splitlines() if line.startswith("{")]
    assert len(lines) == 1, result.stderr
    error = json.loads(lines[0])
    assert error["level"] == "error"
    assert error["code"] == "UsageInvalid"
    assert error["message"].startswith(message)
    # The shared product group ends the message with the next step.
    assert error["message"].endswith(" --help` for usage.")
    assert "Run `rvs secrets" in error["message"]


@pytest.mark.parametrize(
    ("arguments", "listed"),
    [
        (["--json", "secrets", "folder"], "create"),
        (["--json", "secrets"], "folder"),
        (["secrets"], "folder"),
    ],
)
def test_a_group_without_a_command_prints_its_help_and_exits_0(
    arguments: list[str], listed: str
) -> None:
    from rvs.cli import app
    from typer.testing import CliRunner

    result = CliRunner().invoke(app, arguments)

    assert result.exit_code == 0, result.output
    assert "{" not in result.stderr
    assert listed in result.stdout


# ── the command name ──────────────────────────────────────────────────────────


def _docstring(node: ast.AST) -> ast.Constant | None:
    """The docstring node of a module, class, or function, if it has one."""
    if not isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    first = node.body[0] if node.body else None
    if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
        return first.value
    return None


def test_secrets_names_the_cli_command_through_the_identity() -> None:
    # Secrets ships in the insiders channel, whose command is not `rvs`: every message
    # and help text that names the command takes it from rvs.identity.COMMAND.
    # Docstrings of helpers may say rvs; a command's docstring is its help, so it
    # must not name the command. rvs.toml and RVS_* names are the same in every channel,
    # as is the client name rvs declares in audit records (api.CLIENT_NAME).
    named = re.compile(r"\brvs\b(?![-.])")
    root = Path(__file__).resolve().parents[1] / "rvs" / "secrets"
    offenders = []
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        allowed = set()
        for node in ast.walk(tree):
            docstring = _docstring(node)
            is_command = isinstance(node, ast.FunctionDef) and bool(node.decorator_list)
            if docstring is not None and not is_command:
                allowed.add(id(docstring))
            if isinstance(node, ast.Assign) and [
                getattr(target, "id", None) for target in node.targets
            ] == ["CLIENT_NAME"]:
                allowed.add(id(node.value))
        offenders += [
            f"{path.name}:{node.lineno}"
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in allowed
            and named.search(node.value)
        ]

    assert offenders == []

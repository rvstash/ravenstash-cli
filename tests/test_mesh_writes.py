"""The write contract of `rvs mesh`: idempotency keys, replays, the acting account, error names.

Every write sends an ``idempotency_key``, new for each command run and the
same in every retry of its request, so Mesh replays the first answer. A
replayed registration key holds no secret: that key is revoked and another one
created under a new key. The account travels only in the query; one the
credential cannot act for answers 404. Errors arrive under their public names
(``ValidationFailed`` with ``location``, 503 ``ServiceUnavailable``); Mesh's own
names (``ValidationError`` with ``loc``, 409 ``PlatformProjectionPending``) are
read too.
"""

import json
import os

import pytest
from mesh_support import (
    DEVICE_REF,
    IDEMPOTENCY_KEY,
    KEY_REF,
    NAMESPACE_REF,
    NETWORK_REF,
    ORG_REF,
    SECRET,
    device,
    error,
    network,
    page,
    registration_key,
)


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs")
NETWORKS = "/v0/mesh/networks"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
DEVICES = f"{NETWORK}/devices"
KEYS = f"{NETWORK}/registration-keys"
MINT = f"{KEYS}/mint"
OTHER_KEY_REF = "mk_m3n4p5q6"


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """The client's waits between retries, recorded instead of slept."""
    recorded: list[float] = []
    monkeypatch.setattr("rvs.client.time.sleep", recorded.append)
    return recorded


def _envelope(result) -> dict:
    return json.loads(result.stderr.strip().splitlines()[-1])


def _namespace() -> dict:
    return {
        "account": {"handle": "acme", "ref": ORG_REF, "type": "organization"},
        "is_default": True,
        "name": "acme",
        "realm": "internal",
        "ref": NAMESPACE_REF,
    }


# ── Idempotency keys ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("action", ["approve", "expire"])
def test_device_approve_and_expire_send_a_body_with_an_idempotency_key(mesh_env, action) -> None:
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device(approved=False))
    mesh_env.add("POST", f"{DEVICES}/{DEVICE_REF}/{action}", json=device(replayed=False))

    confirm = ["--yes"] if action == "expire" else []
    result = mesh_env.invoke("device", action, DEVICE_REF, "--network", NETWORK_REF, *confirm)

    assert result.exit_code == 0, result.output
    (sent,) = mesh_env.requests("POST", f"{DEVICES}/{DEVICE_REF}/{action}")
    assert sent.headers["Content-Type"] == "application/json"
    assert mesh_env.write_json("POST", f"{DEVICES}/{DEVICE_REF}/{action}") == {}


def test_each_run_sends_a_new_idempotency_key(mesh_env) -> None:
    mesh_env.add("PATCH", NETWORK, json=network("office"), reusable=True)

    for _ in range(2):
        result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office")
        assert result.exit_code == 0, result.output

    first, second = mesh_env.idempotency_keys("PATCH", NETWORK)
    assert IDEMPOTENCY_KEY.fullmatch(first) and IDEMPOTENCY_KEY.fullmatch(second)
    assert first != second


def test_a_write_still_running_is_retried_with_the_same_key(mesh_env, waits) -> None:
    busy = error(
        "ServiceBusy", "The first request is still running.", {"reason": "idempotency_in_progress"}
    )
    mesh_env.add("PATCH", NETWORK, status=503, headers={"Retry-After": "2"}, json=busy)
    mesh_env.add("PATCH", NETWORK, json=network("office", replayed=True))

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office", "--json")

    assert result.exit_code == 0, result.output
    assert waits == [2.0]
    first, second = mesh_env.idempotency_keys("PATCH", NETWORK)
    assert first == second
    # A replay is the server's object, printed unchanged.
    assert json.loads(result.stdout)["replayed"] is True


def test_a_write_still_running_after_the_retries_says_so(mesh_env, waits) -> None:
    busy = error(
        "ServiceBusy", "The first request is still running.", {"reason": "idempotency_in_progress"}
    )
    for _ in range(3):
        mesh_env.add("POST", KEYS, status=503, headers={"Retry-After": "1"}, json=busy)

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "ServiceBusy"
    assert "still running" in envelope["hint"]
    assert len(set(mesh_env.idempotency_keys("POST", KEYS))) == 1


def test_a_lost_answer_is_retried_with_the_same_key(mesh_env, waits) -> None:
    import httpx2 as httpx

    mesh_env.code.mock.add_exception(httpx.ReadTimeout("lost"), method="POST")
    mesh_env.add(
        "POST",
        f"{DEVICES}/{DEVICE_REF}/routes/approve",
        json=device(routes=[], replayed=True),
    )
    mesh_env.add("GET", f"{DEVICES}/{DEVICE_REF}", json=device())

    result = mesh_env.invoke(
        "route", "approve", DEVICE_REF, "10.1.0.0/24", "--network", NETWORK_REF, "--json"
    )

    assert result.exit_code == 0, result.output
    keys = mesh_env.idempotency_keys("POST", f"{DEVICES}/{DEVICE_REF}/routes/approve")
    assert len(keys) == 2 and keys[0] == keys[1]


def test_an_idempotency_conflict_says_to_run_again(mesh_env) -> None:
    mesh_env.add(
        "PATCH",
        NETWORK,
        status=409,
        json=error("IdempotencyConflict", "The idempotency key was used for another request."),
    )

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "IdempotencyConflict"
    assert "again" in envelope["hint"]


def test_policy_checks_send_no_idempotency_key(mesh_env) -> None:
    mesh_env.add(
        "POST",
        f"{NETWORK}/policy/validate",
        json={"valid": True, "problems": [], "tests_run": 0},
    )

    result = mesh_env.invoke(
        "policy", "test", "-", "--network", NETWORK_REF, input='{"grants": []}'
    )

    assert result.exit_code == 0, result.output
    assert mesh_env.request_json("POST", f"{NETWORK}/policy/validate") == {"text": '{"grants": []}'}


# ── Replayed registration keys ───────────────────────────────────────────────


def _replayed(ref: str = KEY_REF) -> dict:
    return {
        "key": registration_key(ref=ref),
        "control_url": "https://control.mesh.example",
        "replayed": True,
    }


def test_a_replayed_key_without_its_secret_is_revoked_and_created_again(mesh_env) -> None:
    mesh_env.add("POST", KEYS, status=201, json=_replayed())
    mesh_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)
    mesh_env.add(
        "POST",
        KEYS,
        status=201,
        json={"key": registration_key(ref=OTHER_KEY_REF), "secret": SECRET, "replayed": False},
    )

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, "--tag", "ci")

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SECRET}\n"
    assert OTHER_KEY_REF in result.stderr
    assert len(mesh_env.requests("DELETE", f"{KEYS}/{KEY_REF}")) == 1
    first, second = mesh_env.idempotency_keys("POST", KEYS)
    assert first != second
    bodies = [json.loads(request.content) for request in mesh_env.requests("POST", KEYS)]
    for body in bodies:
        body.pop("idempotency_key")
    assert bodies[0] == bodies[1]


def test_a_replayed_key_already_gone_is_created_again(mesh_env) -> None:
    mesh_env.add("POST", KEYS, status=201, json=_replayed())
    mesh_env.add(
        "DELETE",
        f"{KEYS}/{KEY_REF}",
        status=404,
        json=error("NotFound", "The registration key was not found."),
    )
    mesh_env.add(
        "POST",
        KEYS,
        status=201,
        json={"key": registration_key(ref=OTHER_KEY_REF), "secret": SECRET},
    )

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert result.stdout == f"{SECRET}\n"


def test_a_key_replayed_twice_is_not_created_a_third_time(mesh_env) -> None:
    mesh_env.add("POST", KEYS, status=201, json=_replayed())
    mesh_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)
    mesh_env.add("POST", KEYS, status=201, json=_replayed(OTHER_KEY_REF))

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert "no secret" in _envelope(result)["message"]
    assert len(mesh_env.requests("POST", KEYS)) == 2


@POSIX
def test_up_mints_again_after_a_replay_without_a_secret(mesh_env) -> None:
    mesh_env.fake_client()
    mesh_env.add("POST", MINT, status=201, json={**_replayed(), "key": {"ref": KEY_REF}})
    mesh_env.add("DELETE", f"{KEYS}/{KEY_REF}", status=204)
    mesh_env.add(
        "POST",
        MINT,
        status=201,
        json={"key": {"ref": OTHER_KEY_REF, "kind": "minted"}, "secret": SECRET},
    )

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert mesh_env.runs()[0]["key"] == SECRET
    first, second = mesh_env.idempotency_keys("POST", MINT)
    assert first != second
    assert [request.url.path for request in mesh_env.requests("DELETE")] == [f"{KEYS}/{KEY_REF}"]


# ── The acting account ───────────────────────────────────────────────────────


def test_an_account_the_credential_cannot_act_for_is_named(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORKS,
        params={"account_ref": ORG_REF, "limit": 100},
        status=404,
        json=error("NotFound", "Not found."),
    )

    result = mesh_env.invoke("network", "list", "--account", ORG_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotFound"
    assert ORG_REF in envelope["message"]
    assert "--account" in envelope["hint"]
    assert envelope["http_status"] == 404


def test_network_create_names_an_account_it_cannot_act_for(mesh_env) -> None:
    mesh_env.add("GET", "/v0/platform/namespaces", any_params=True, json=page([_namespace()]))
    mesh_env.add(
        "POST",
        NETWORKS,
        params={"account_ref": ORG_REF},
        status=404,
        json=error("NotFound", "Not found."),
    )

    result = mesh_env.invoke("network", "create", "corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotFound"
    assert ORG_REF in envelope["message"]
    assert "account_ref" not in mesh_env.write_json("POST", NETWORKS)


def test_a_missing_network_is_not_blamed_on_the_account(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORK,
        status=404,
        json=error("NotFound", "The network was not found."),
    )

    result = mesh_env.invoke("network", "get", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "NotFound"
    assert envelope["message"] == "The network was not found."


# ── Error names, old and new ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("code", "field"),
    [("ValidationError", "loc"), ("ValidationFailed", "location")],
)
def test_validation_errors_in_either_name_name_the_fields(mesh_env, code, field) -> None:
    mesh_env.add(
        "PATCH",
        NETWORK,
        status=422,
        json=error(
            code,
            "The request is not valid.",
            {"errors": [{field: ["body", "name"], "type": "string_pattern_mismatch"}]},
        ),
    )

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "Corp", root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == code
    assert envelope["message"] == "The request is not valid (name: string_pattern_mismatch)."


def test_an_unknown_query_parameter_is_named(mesh_env) -> None:
    mesh_env.add(
        "GET",
        NETWORK,
        status=422,
        json=error(
            "ValidationFailed",
            "The request is not valid.",
            {"errors": [{"location": ["query", "colour"], "type": "extra_forbidden"}]},
        ),
    )

    result = mesh_env.invoke("network", "get", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert "query.colour: extra_forbidden" in _envelope(result)["message"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (409, error("PlatformProjectionPending", "The account is still being set up.")),
        (
            503,
            error(
                "ServiceUnavailable",
                "The account is still being set up; retry shortly",
                {"reason": "platform_projection_pending"},
            ),
        ),
    ],
)
def test_an_account_still_being_set_up_is_asked_again_once(mesh_env, waits, status, body) -> None:
    mesh_env.add("PATCH", NETWORK, status=status, headers={"Retry-After": "1"}, json=body)
    mesh_env.add("PATCH", NETWORK, json=network("office"))

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office")

    assert result.exit_code == 0, result.output
    keys = mesh_env.idempotency_keys("PATCH", NETWORK)
    assert len(keys) == 2 and keys[0] == keys[1]


def test_an_account_still_being_set_up_after_the_resend_says_so(mesh_env, waits) -> None:
    pending = error(
        "PlatformProjectionPending", "The account is still being set up for this product."
    )
    mesh_env.add("POST", KEYS, status=409, json=pending)
    mesh_env.add("POST", KEYS, status=409, json=pending)

    result = mesh_env.invoke("key", "create", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == "PlatformProjectionPending"
    assert "set up for Mesh" in envelope["hint"]


@pytest.mark.parametrize("code", ["InvalidCredential", "Unauthorized"])
def test_a_rejected_credential_in_either_name_says_to_sign_in(mesh_env, code) -> None:
    mesh_env.add("GET", NETWORK, status=401, json=error(code, "The credential is not valid."))

    result = mesh_env.invoke("network", "get", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    assert "auth login" in _envelope(result)["hint"]


@pytest.mark.parametrize(
    ("code", "hint"),
    [
        ("NetworkVersionConflict", "mesh network get"),
        ("DeviceVersionConflict", "mesh device get"),
    ],
)
def test_version_conflicts_say_what_to_check(mesh_env, code, hint) -> None:
    mesh_env.add(
        "PATCH",
        NETWORK,
        status=409,
        json=error(code, "Changed meanwhile.", {"current_version": 4}),
    )

    result = mesh_env.invoke("network", "set", NETWORK_REF, "--name", "office", root_json=True)

    assert result.exit_code == 1
    assert hint in _envelope(result)["hint"]


@pytest.mark.parametrize(
    ("code", "message"),
    [
        ("MeshUnavailable", "Mesh is temporarily unavailable"),
        ("PlatformUnavailable", "Ravenstash is temporarily unavailable"),
        ("CentralUnavailable", "Ravenstash is temporarily unavailable"),
        ("SomethingNew", "Down for maintenance"),
    ],
)
def test_an_outage_after_the_retries_says_to_try_later(mesh_env, waits, code, message) -> None:
    for _ in range(3):
        mesh_env.add("GET", NETWORK, status=503, json=error(code, message))

    result = mesh_env.invoke("network", "get", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == code
    assert envelope["message"] == message
    assert envelope["hint"] == "Try again in a few minutes."


@pytest.mark.parametrize("status", [502, 503, 504])
def test_a_gateway_answer_without_a_code_says_to_try_later(mesh_env, waits, status) -> None:
    mesh_env.add("GET", NETWORK, status=status, json={"detail": "Bad Gateway"}, reusable=True)

    result = mesh_env.invoke("network", "get", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = _envelope(result)
    assert envelope["code"] == f"HTTP{status}"
    assert envelope["message"] == "Ravenstash is temporarily unavailable."
    assert envelope["hint"] == "Try again in a few minutes."


def test_an_answer_of_another_api_version_is_no_outage() -> None:
    from rvs.api import ApiVersionMismatchError
    from rvs.client import ApiError
    from rvs.mesh import errors

    try:
        raise ApiError(502, "This API speaks v1.") from ApiVersionMismatchError("v1")
    except ApiError as exc:
        translated = errors.from_api_error(exc)

    assert translated.hint != "Try again in a few minutes."
    assert "temporarily unavailable" not in translated.message


@pytest.mark.parametrize(
    ("command", "path"),
    [
        (("network", "get", "mn_23456789abcd"), f"{NETWORKS}/mn_23456789abcd"),
        (("device", "get", "md_abcdefgh", "--network", NETWORK_REF), f"{DEVICES}/md_abcdefgh"),
        (
            ("key", "revoke", "mk_k2m3n4p5q6r7", "--network", NETWORK_REF, "--yes"),
            f"{KEYS}/mk_k2m3n4p5q6r7",
        ),
    ],
)
def test_references_of_8_to_12_characters_are_references(mesh_env, command, path) -> None:
    mesh_env.add("GET", path, status=404, json=error("NotFound", "Not found."))

    result = mesh_env.invoke(*command, root_json=True)

    assert result.exit_code == 1
    assert _envelope(result)["code"] == "NotFound"
    assert mesh_env.requests("GET", path)
    assert not mesh_env.requests("GET", DEVICES)


# ── Open values ──────────────────────────────────────────────────────────────


def test_unknown_fields_and_values_are_shown_as_they_are(mesh_env) -> None:
    mesh_env.add(
        "GET",
        f"{DEVICES}/{DEVICE_REF}",
        json=device(
            state="quarantined",
            version=3,
            registration_key_ref=KEY_REF,
            future_field={"nested": True},
        ),
    )
    mesh_env.add(
        "GET",
        NETWORK,
        json=network(state="archived", role="auditor", version=9, future_field=1),
        reusable=True,
    )

    shown = mesh_env.invoke("device", "get", DEVICE_REF, "--network", NETWORK_REF)
    as_json = mesh_env.invoke("network", "get", NETWORK_REF, "--json")
    plain = mesh_env.invoke("network", "get", NETWORK_REF)

    assert shown.exit_code == 0, shown.output
    assert as_json.exit_code == 0, as_json.output
    assert json.loads(as_json.stdout)["future_field"] == 1
    assert plain.exit_code == 0, plain.output

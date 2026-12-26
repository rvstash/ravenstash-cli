"""`rvs code api PATH`: raw, signed requests to the Ravenstash API, as `gh api` sends them."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from code_support import REPO_REF, error, git_repository, page
from rvs.code import rawapi
from rvs.code.errors import UsageError


if TYPE_CHECKING:
    from code_support import CodeEnv


LABELS = f"/v0/code/repositories/{REPO_REF}/labels"
PULLS = f"/v0/code/repositories/{REPO_REF}/pulls"
TOKEN = "rvs_test_session"


def _no_token(result: Any) -> None:
    assert TOKEN not in result.stdout
    assert TOKEN not in result.stderr


def test_relative_path_is_below_code_and_prints_the_body_as_received(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, json=page([{"name": "bug"}]))

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == page([{"name": "bug"}])
    assert result.stdout.endswith("\n")
    (request,) = code_env.requests("GET", LABELS)
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    _no_token(result)


def test_repo_placeholder_is_the_reference_of_the_selected_repository(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("GET", PULLS, json=page([]))

    result = code_env.invoke("api", "repositories/{repo}/pulls", "-R", "acme/widget")

    assert result.exit_code == 0, result.output
    assert len(code_env.requests("GET", PULLS)) == 1


def test_repo_placeholder_comes_from_the_checkout(code_env: CodeEnv) -> None:
    code_env.git("init", "-q")
    code_env.git("remote", "add", "origin", "https://git.rvsta.sh/acme/widget.git")
    code_env.resolve("acme/widget", params={"realm": "internal"})
    code_env.add("GET", PULLS, json=page([]))

    result = code_env.invoke("api", "/repositories/{repo}/pulls")

    assert result.exit_code == 0, result.output
    assert len(code_env.requests("GET", PULLS)) == 1


def test_absolute_path_and_its_query_string_are_used_as_they_are(code_env: CodeEnv) -> None:
    code_env.add(
        "GET", "/v0/platform/namespaces", params={"limit": "5"}, json=page([{"name": "acme"}])
    )

    result = code_env.invoke("api", "/v0/platform/namespaces?limit=5")

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["items"] == [{"name": "acme"}]


@pytest.mark.parametrize(
    "path",
    [
        "/v0/secrets/projects",
        f"repositories/{REPO_REF}/../../secrets/projects",
        "repositories/%2e%2e/x",
        "repositories/",
        "/v1/code/repositories",
        "/v0/nothing/here",
        f"repositories/{REPO_REF}/mint-token",
        "mint-token",
        "/v0/artifacts/repositories/ar_1/mint-token",
        "/v0/platform/auth/device/refresh",
        f"repositories/{REPO_REF}/mint%2Dtoken",
        "repositories/..%2F..%2Fsecrets/projects",
        "/v0/platform/%61uth/device/token",
        # What follows "#" is not sent, so it must not change what the checks see.
        f"repositories/{REPO_REF}/mint-token#a/b",
        f"/v0/ci/repositories/{REPO_REF}/secrets/TOKEN#x/y",
    ],
)
def test_refused_paths_send_nothing(code_env: CodeEnv, path: str) -> None:
    result = code_env.invoke("api", path)

    assert result.exit_code == 2, result.output
    assert code_env.requests() == []


def test_secrets_routes_point_to_rvs_secrets(code_env: CodeEnv) -> None:
    result = code_env.invoke("api", "/v0/secrets/projects")

    assert "`rvs code api` does not call Secrets routes." in result.stderr
    assert "Use `rvs secrets`." in result.stderr


@pytest.mark.parametrize(
    "path",
    [
        "/v0/ci/secrets/TOKEN?account_ref=org_abcdefgh",
        "/v0/ci/repositories/{repo}/secrets/TOKEN",
        f"/v0/ci/repositories/{REPO_REF}/environments/we_abcdefgh/secrets/TOKEN",
        f"/v0/ci/repositories/{REPO_REF}/%73ecrets/TOKEN",
    ],
)
def test_the_value_of_a_ci_secret_is_not_sent(code_env: CodeEnv, path: str) -> None:
    result = code_env.invoke("api", path, "-X", "put", "-f", "value=s3cr3t-value")

    assert result.exit_code == 2, result.output
    assert "Use `rvs ci secret set`" in " ".join(result.stderr.split())
    assert "s3cr3t-value" not in result.output
    assert code_env.requests() == []


def test_the_names_of_ci_secrets_can_be_read(code_env: CodeEnv) -> None:
    path = f"/v0/ci/repositories/{REPO_REF}/secrets"
    code_env.add("GET", path, json=page([{"name": "TOKEN"}]))

    result = code_env.invoke("api", path)

    assert result.exit_code == 0, result.output


def test_credential_routes_are_refused(code_env: CodeEnv) -> None:
    result = code_env.invoke("api", "repositories/{repo}/mint-token", "-X", "POST")

    assert result.exit_code == 2
    assert "does not call routes that issue credentials" in result.stderr
    assert code_env.requests() == []


def test_fields_make_a_post_with_a_typed_nested_json_body(code_env: CodeEnv) -> None:
    code_env.add("POST", PULLS, status=201, json={"number": 7})

    result = code_env.invoke(
        "api",
        f"repositories/{REPO_REF}/pulls",
        "-f",
        "title=Fix it",
        "-f",
        "count=3",
        "-F",
        "draft=true",
        "-F",
        "number=-12",
        "-F",
        "milestone=null",
        "-F",
        "labels[]=bug",
        "-F",
        "labels[]=ui",
        "-F",
        "head[ref]=feature",
        "-F",
        "head[repo][name]=widget",
        "-F",
        "assignees[]",
        "--jq",
        ".number",
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "7\n"
    assert code_env.request_json("POST", PULLS) == {
        "title": "Fix it",
        "count": "3",
        "draft": True,
        "number": -12,
        "milestone": None,
        "labels": ["bug", "ui"],
        "head": {"ref": "feature", "repo": {"name": "widget"}},
        "assignees": [],
    }
    (request,) = code_env.requests("POST", PULLS)
    assert request.headers["Content-Type"] == "application/json"


def test_typed_fields_read_files_and_standard_input(code_env: CodeEnv) -> None:
    (code_env.work / "body.md").write_text("Long *body*\n", encoding="utf-8")
    code_env.add("PATCH", f"{PULLS}/7", json={})

    result = code_env.invoke(
        "api",
        f"repositories/{REPO_REF}/pulls/7",
        "-X",
        "patch",
        "-F",
        "body=@body.md",
        "-F",
        "title=@-",
        input="From stdin",
    )

    assert result.exit_code == 0, result.output
    assert code_env.request_json("PATCH", f"{PULLS}/7") == {
        "body": "Long *body*\n",
        "title": "From stdin",
    }


def test_typed_fields_replace_the_repo_placeholder(code_env: CodeEnv) -> None:
    code_env.resolve("acme/widget")
    code_env.add("POST", "/v0/code/repositories", status=201, json={})

    result = code_env.invoke(
        "api", "repositories", "-F", "source={repo}", "-f", "raw={repo}", "-R", "acme/widget"
    )

    assert result.exit_code == 0, result.output
    assert code_env.request_json("POST", "/v0/code/repositories") == {
        "raw": "{repo}",
        "source": REPO_REF,
    }


def test_get_fields_go_to_the_query_string(code_env: CodeEnv) -> None:
    code_env.add("GET", PULLS, any_params=True, json=page([]))

    result = code_env.invoke(
        "api", f"{PULLS}?state=open", "-X", "GET", "-F", "limit=5", "-f", "label[]=bug"
    )

    assert result.exit_code == 0, result.output
    (request,) = code_env.requests("GET", PULLS)
    assert list(request.url.params.multi_items()) == [
        ("state", "open"),
        ("label[]", "bug"),
        ("limit", "5"),
    ]
    assert request.content == b""


def test_input_is_the_body_and_fields_go_to_the_query_string(code_env: CodeEnv) -> None:
    (code_env.work / "payload.json").write_bytes(b'{"title": "From a file"}')
    code_env.add("POST", PULLS, any_params=True, status=201, json={})

    result = code_env.invoke(
        "api", f"repositories/{REPO_REF}/pulls", "--input", "payload.json", "-f", "dry=1"
    )

    assert result.exit_code == 0, result.output
    (request,) = code_env.requests("POST", PULLS)
    assert request.content == b'{"title": "From a file"}'
    assert request.headers["Content-Type"] == "application/json"
    assert dict(request.url.params) == {"dry": "1"}


def test_headers_are_added_but_never_the_credential(code_env: CodeEnv) -> None:
    code_env.add("POST", PULLS, status=201, json={})
    (code_env.work / "body.txt").write_bytes(b"plain")

    result = code_env.invoke(
        "api",
        f"repositories/{REPO_REF}/pulls",
        "--input",
        "body.txt",
        "-H",
        "Content-Type: text/plain",
        "-H",
        "X-Trace:  abc ",
    )
    refused = code_env.invoke("api", "repositories", "-H", "authorization: Bearer other")

    assert result.exit_code == 0, result.output
    (request,) = code_env.requests("POST", PULLS)
    assert request.headers["Content-Type"] == "text/plain"
    assert request.headers["X-Trace"] == "abc"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert refused.exit_code == 2
    assert "-H cannot set Authorization" in refused.stderr
    assert len(code_env.requests()) == 1


def test_paginate_follows_next_cursor_and_prints_each_page(code_env: CodeEnv) -> None:
    code_env.add(
        "GET", LABELS, params={"limit": "1"}, json=page([{"name": "bug"}], next_cursor="c2")
    )
    code_env.add(
        "GET",
        LABELS,
        params={"limit": "1", "cursor": "c2"},
        json=page([{"name": "ui"}], next_cursor="c3"),
    )
    code_env.add("GET", LABELS, params={"limit": "1", "cursor": "c3"}, json=page([]))

    result = code_env.invoke(
        "api", f"repositories/{REPO_REF}/labels?limit=1", "--paginate", "-q", ".items[].name"
    )

    assert result.exit_code == 0, result.output
    assert result.stdout == "bug\nui\n"


def test_paginate_prints_every_page_body(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, json=page([{"name": "bug"}], next_cursor="c2"))
    code_env.add("GET", LABELS, params={"cursor": "c2"}, json=page([{"name": "ui"}]))

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--paginate")

    assert result.exit_code == 0, result.output
    pages = [json.loads(line) for line in result.stdout.splitlines()]
    assert [item["name"] for body in pages for item in body["items"]] == ["bug", "ui"]


def test_paginate_stops_on_a_repeated_cursor(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, json=page([], next_cursor="c2"))
    code_env.add("GET", LABELS, params={"cursor": "c2"}, json=page([], next_cursor="c2"))

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--paginate")

    assert result.exit_code == 1
    assert "repeated a cursor" in result.stderr


@pytest.mark.parametrize(
    "args",
    [
        ["--paginate", "-X", "POST"],
        ["--paginate", "-f", "a=b"],
        ["--paginate", "--input", "-"],
    ],
)
def test_paginate_needs_a_plain_get(code_env: CodeEnv, args: list[str]) -> None:
    result = code_env.invoke("api", "repositories", *args)

    assert result.exit_code == 2
    assert "--paginate works only with GET requests without --input." in result.stderr
    assert code_env.requests() == []


def test_include_prints_the_status_line_and_headers(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, json={"ok": True}, headers={"X-Request-Id": "req_1"})

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "-i")

    assert result.exit_code == 0, result.output
    head, _, body = result.stdout.partition("\n\n")
    assert head.splitlines()[0] == "HTTP/1.1 200 OK"
    assert "X-Request-Id: req_1" in head.splitlines()
    assert json.loads(body) == {"ok": True}
    _no_token(result)


def test_an_error_status_prints_the_body_then_fails(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, status=404, json=error("NotFound", "No such Git repository"))

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--jq", ".items")

    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"]["code"] == "NotFound"
    assert "No such Git repository" in result.stderr
    _no_token(result)


def test_not_modified_fails_as_with_gh_api(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, status=304)

    result = code_env.invoke(
        "api", f"repositories/{REPO_REF}/labels", "-H", 'If-None-Match: "v1"', "-i"
    )

    assert result.exit_code == 1
    assert result.stdout.splitlines()[0] == "HTTP/1.1 304 Not Modified"
    _no_token(result)


def test_an_error_status_under_root_json_is_one_envelope(code_env: CodeEnv) -> None:
    code_env.add("DELETE", f"{PULLS}/7", status=403, json=error("PermissionDenied", "Not allowed"))

    result = code_env.invoke(
        "api", f"repositories/{REPO_REF}/pulls/7", "-X", "DELETE", root_json=True
    )

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "PermissionDenied"


def test_jq_on_a_body_that_is_not_json(code_env: CodeEnv) -> None:
    code_env.mock.add_response(
        method="GET", url=f"https://api.example.test{LABELS}", content=b"not json"
    )

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--jq", ".")

    assert result.exit_code == 1
    assert "jq: the response is not JSON." in result.stderr


def test_an_empty_body_prints_nothing(code_env: CodeEnv) -> None:
    code_env.add("DELETE", f"{LABELS}/bug", status=204)
    code_env.add("DELETE", f"{LABELS}/ui", status=204)

    plain = code_env.invoke("api", f"repositories/{REPO_REF}/labels/bug", "-X", "DELETE")
    filtered = code_env.invoke(
        "api", f"repositories/{REPO_REF}/labels/ui", "-X", "DELETE", "--jq", "."
    )

    assert (plain.exit_code, plain.stdout) == (0, "")
    assert (filtered.exit_code, filtered.stdout) == (0, "")


def test_a_terminal_gets_indented_json_without_control_characters(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rawapi, "_terminal", lambda: True)
    code_env.add("GET", LABELS, json={"name": "bad\x1b[31m"})
    code_env.mock.add_response(
        method="GET", url=f"https://api.example.test{LABELS}/x", content=b"text \x1b[2J"
    )

    indented = code_env.invoke("api", f"repositories/{REPO_REF}/labels")
    text = code_env.invoke("api", f"repositories/{REPO_REF}/labels/x")

    assert indented.stdout == '{\n  "name": "bad\\u001b[31m"\n}\n'
    assert text.stdout == "text �[2J\n"


def test_invalid_method_and_field_values_are_usage_errors(code_env: CodeEnv) -> None:
    method = code_env.invoke("api", "repositories", "-X", "GET /x")
    field = code_env.invoke("api", "repositories", "-f", "novalue")
    header = code_env.invoke("api", "repositories", "-H", "no-colon")
    missing = code_env.invoke("api", "repositories", "-F", "body=@missing.md")

    assert [r.exit_code for r in (method, field, header, missing)] == [2, 2, 2, 2]
    assert 'Invalid value "GET /x" for --method' in method.stderr
    assert 'Invalid value "novalue" for -f: use KEY=VALUE' in field.stderr
    assert 'Invalid value "no-colon" for -H' in header.stderr
    assert "Could not read the field file missing.md" in missing.stderr
    assert code_env.requests() == []


def test_help_names_the_gh_flags(code_env: CodeEnv) -> None:
    result = code_env.invoke("api", "--help")

    assert result.exit_code == 0
    for flag in ("--method", "--raw-field", "--field", "--input", "--header", "--paginate"):
        assert flag in result.stdout
    assert "--jq" in result.stdout
    assert "--include" in result.stdout


# ── Units ────────────────────────────────────────────────────────────────────


def test_api_path_forms() -> None:
    assert rawapi.api_path("repositories") == ("/v0/code/repositories", [])
    assert rawapi.api_path("/repositories/x/pulls?state=all&q=") == (
        "/v0/code/repositories/x/pulls",
        [("state", "all"), ("q", "")],
    )
    assert rawapi.api_path("v0/platform/namespaces") == ("/v0/platform/namespaces", [])
    assert rawapi.api_path("/v0/meta") == ("/v0/meta", [])


def test_json_body_refuses_conflicting_and_repeated_fields() -> None:
    with pytest.raises(UsageError, match="conflicts"):
        rawapi.json_body([("a", "1"), ("a[b]", "2")])
    with pytest.raises(UsageError, match="conflicts"):
        rawapi.json_body([("a", "1"), ("a[]", "2")])
    with pytest.raises(UsageError, match="given twice"):
        rawapi.json_body([("a", "1"), ("a", "2")])
    with pytest.raises(UsageError, match='"\\[\\]" can only end a name'):
        rawapi.json_body([("a[][b]", "1")])


def test_parse_fields_refuses_bad_names() -> None:
    with pytest.raises(UsageError, match='Invalid field name "a\\]" for -F'):
        rawapi.parse_fields([], ["a]=1"], None)
    with pytest.raises(UsageError, match='Invalid field name "" for -f'):
        rawapi.parse_fields(["=1"], [], None)


def test_query_parameters_write_typed_values_as_text() -> None:
    pairs = rawapi.parse_fields([], ["a=true", "b=null", "c=7", "d[]"], None)

    assert rawapi.query_parameters(pairs) == [("a", "true"), ("b", "null"), ("c", "7")]


def test_raw_requests_refuse_secrets_routes_and_the_credential_header() -> None:
    from rvs.client import ApiClient

    client = ApiClient("https://api.example.test", "token")
    with pytest.raises(ValueError, match="Secrets"):
        client.raw("GET", "/v0/secrets/projects")
    with pytest.raises(ValueError, match="Authorization"):
        client.raw("GET", "/v0/code/repositories", headers=[("Authorization", "x")])


def test_repository_placeholder_needs_a_repository(code_env: CodeEnv) -> None:
    result = code_env.invoke("api", "repositories/{repo}")

    assert result.exit_code != 0
    assert code_env.requests() == []
    assert git_repository()["ref"] == REPO_REF


def test_input_from_standard_input_and_a_missing_input_file(code_env: CodeEnv) -> None:
    code_env.add("POST", PULLS, status=201, json={})

    sent = code_env.invoke("api", f"repositories/{REPO_REF}/pulls", "--input", "-", input="{}")
    missing = code_env.invoke("api", f"repositories/{REPO_REF}/pulls", "--input", "nope.json")

    assert sent.exit_code == 0, sent.output
    assert code_env.requests("POST", PULLS)[0].content == b"{}"
    assert missing.exit_code == 2
    assert "Could not read the input file nope.json" in missing.stderr


def test_paginate_refuses_a_cursor_that_is_not_text(code_env: CodeEnv) -> None:
    code_env.add("GET", LABELS, json={"items": [], "next_cursor": 2})

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--paginate")

    assert result.exit_code == 1
    assert "next_cursor is not a string" in result.stderr


def test_paginate_ends_on_a_body_that_is_not_json(code_env: CodeEnv) -> None:
    code_env.mock.add_response(
        method="GET", url=f"https://api.example.test{LABELS}", content=b"plain text"
    )

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels", "--paginate")

    assert (result.exit_code, result.stdout) == (0, "plain text\n")


def test_a_terminal_gets_a_broken_json_body_as_text(
    code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rawapi, "_terminal", lambda: True)
    code_env.mock.add_response(
        method="GET",
        url=f"https://api.example.test{LABELS}",
        content=b"{broken",
        headers={"Content-Type": "application/problem+json"},
    )

    result = code_env.invoke("api", f"repositories/{REPO_REF}/labels")

    assert (result.exit_code, result.stdout) == (0, "{broken\n")


def test_bytes_go_through_a_text_stream_without_a_buffer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import sys

    stream = io.StringIO()
    monkeypatch.setattr(sys, "stdout", stream)

    rawapi._write_bytes(b"caf\xc3\xa9 \xff")

    assert stream.getvalue() == "café �"

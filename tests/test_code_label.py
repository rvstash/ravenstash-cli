"""`rvs code label`: list, create, edit, delete, and clone, as `gh label`."""

import json
from typing import Any

import pytest
from code_support import REPO_REF, WEB_HOST, CodeEnv, error, git_repository, page, validate_output
from rvs.code import label as label_mod


BASE = f"/v0/code/repositories/{REPO_REF}"
OTHER_REF = "cr_8kq2m9xd"
OTHER = f"/v0/code/repositories/{OTHER_REF}"


def label(name: str, color: str = "d73a4a", created: str = "2026-12-01", **overrides: Any) -> dict:
    item = {
        "id": f"lb_{name}",
        "name": name,
        "color": color,
        "description": f"{name} things",
        "created_at": f"{created}T10:00:00Z",
        "updated_at": f"{created}T10:00:00Z",
    }
    item.update(overrides)
    return item


def resolved(env: CodeEnv) -> None:
    env.resolve("acme/widget", repository=git_repository())


def all_labels(env: CodeEnv, items: list[dict], base: str = BASE) -> None:
    env.add("GET", f"{base}/labels", params={"limit": 100}, json=page(items))


def by_name(env: CodeEnv, name: str, items: list[dict]) -> None:
    env.add("GET", f"{BASE}/labels", params={"name": name}, json=page(items))


# ── list ─────────────────────────────────────────────────────────────────────


def test_list_sorts_by_creation_and_prints_a_table(code_env: CodeEnv, terminal) -> None:
    resolved(code_env)
    all_labels(code_env, [label("bug", created="2026-12-02"), label("docs", "0075ca")])

    result = code_env.invoke("label", "list", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert "Showing 2 of 2 labels in acme/widget" in result.stdout
    assert result.stdout.index("docs") < result.stdout.index("bug")
    assert "#0075ca" in result.stdout


def test_list_search_sort_order_and_limit(code_env: CodeEnv) -> None:
    resolved(code_env)
    all_labels(
        code_env,
        [label("alpha"), label("beta", description="Search me"), label("Gamma search")],
    )

    result = code_env.invoke(
        "label", "ls", "-R", "acme/widget", "-S", "SEARCH", "--sort", "name", "--order", "desc",
        "-L", "1", "--json", "name,description",
    )  # fmt: skip

    assert result.exit_code == 0, result.stderr
    assert json.loads(result.stdout) == [
        {"name": "Gamma search", "description": "Gamma search things"}
    ]


def test_list_root_json_matches_the_snapshot(code_env: CodeEnv) -> None:
    resolved(code_env)
    all_labels(code_env, [label("bug", description="")])

    result = code_env.invoke("label", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 0, result.stderr
    data = validate_output(result.stdout, "label", array=True)
    assert data[0]["description"] == ""
    assert data[0]["color"] == "d73a4a"


def test_list_without_labels(code_env: CodeEnv) -> None:
    resolved(code_env)
    all_labels(code_env, [])

    result = code_env.invoke("label", "list", "-R", "acme/widget")

    assert result.exit_code == 0
    assert "No labels found in acme/widget." in result.stderr


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--sort", "color"], 'Invalid value "color" for --sort: use created or name.'),
        (["--order", "up"], 'Invalid value "up" for --order: use asc or desc.'),
    ],
)
def test_list_usage_errors(code_env: CodeEnv, args: list[str], message: str) -> None:
    result = code_env.invoke("label", "list", *args)

    assert result.exit_code == 2
    assert message in result.stderr


def test_list_web_opens_the_labels_page(code_env: CodeEnv) -> None:
    resolved(code_env)

    result = code_env.invoke("label", "list", "-R", "acme/widget", "--web")

    assert result.exit_code == 0
    assert result.stdout.strip() == f"{WEB_HOST}/code/in/acme/widget/labels"


def test_labels_need_the_server_feature(code_env: CodeEnv) -> None:
    from code_support import CODE_META

    code_env.write_profile(code_meta={**CODE_META, "features": ["repositories"]})

    result = code_env.invoke("label", "list", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "FeatureNotEnabled"


# ── create ───────────────────────────────────────────────────────────────────


def test_create_with_color_and_description(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/labels",
        status=201,
        match_json={"name": "bug", "color": "d73a4a", "description": "Broken"},
        json=label("bug"),
    )

    result = code_env.invoke(
        "label", "create", "bug", "-R", "acme/widget", "-c", "#D73A4A", "-d", "Broken"
    )

    assert result.exit_code == 0, result.stderr
    assert 'Label "bug" created in acme/widget' in result.stdout


def test_create_picks_a_palette_color_and_prints_json(code_env: CodeEnv, monkeypatch) -> None:
    monkeypatch.setattr(label_mod.random, "choice", lambda palette: palette[3])
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/labels",
        status=201,
        match_json={"name": "ui", "color": "0e8a16"},
        json=label("ui", "0e8a16"),
    )

    result = code_env.invoke("label", "create", "ui", "-R", "acme/widget", root_json=True)

    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "label")["color"] == "0e8a16"


def test_create_of_a_taken_name_suggests_force(code_env: CodeEnv) -> None:
    resolved(code_env)
    code_env.add(
        "POST",
        f"{BASE}/labels",
        status=422,
        json=error(
            "ValidationFailed",
            "Validation failed",
            {
                "errors": [
                    {"location": ["body", "name"], "message": "taken", "type": "label_name_taken"}
                ]
            },
        ),
    )

    result = code_env.invoke("label", "create", "bug", "-R", "acme/widget", "-c", "ffffff")

    assert result.exit_code == 1
    assert "Pass --force" in result.stderr


def test_create_force_updates_an_existing_label(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "Bug", [label("bug")])
    code_env.add(
        "PATCH",
        f"{BASE}/labels/lb_bug",
        match_json={"color": "d73a4a", "description": "new"},
        json=label("bug"),
    )

    result = code_env.invoke("label", "create", "Bug", "-R", "acme/widget", "-f", "-d", "new")

    assert result.exit_code == 0, result.stderr
    assert 'Label "bug" updated in acme/widget' in result.stdout


def test_create_force_creates_a_missing_label(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "new", [label("newer")])
    code_env.add(
        "POST",
        f"{BASE}/labels",
        status=201,
        match_json={"name": "new", "color": "aaaaaa"},
        json=label("new"),
    )

    result = code_env.invoke("label", "create", "new", "-R", "acme/widget", "-f", "-c", "aaaaaa")

    assert result.exit_code == 0, result.stderr


def test_create_refuses_a_bad_color(code_env: CodeEnv) -> None:
    result = code_env.invoke("label", "create", "x", "-c", "red")

    assert result.exit_code == 2
    assert 'Invalid value "red" for --color' in result.stderr


# ── edit / delete ────────────────────────────────────────────────────────────


def test_edit_renames_and_recolors(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    code_env.add(
        "PATCH",
        f"{BASE}/labels/lb_bug",
        match_json={"name": "defect", "color": "000000"},
        json=label("defect", "000000"),
    )

    result = code_env.invoke(
        "label", "edit", "bug", "-R", "acme/widget", "-n", "defect", "-c", "000000"
    )

    assert result.exit_code == 0, result.stderr
    assert 'Label "bug" updated in acme/widget' in result.stdout


def test_edit_root_json_and_missing_label(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    code_env.add(
        "PATCH", f"{BASE}/labels/lb_bug", match_json={"description": ""}, json=label("bug")
    )
    result = code_env.invoke("label", "edit", "bug", "-R", "acme/widget", "-d", "", root_json=True)
    assert result.exit_code == 0, result.stderr
    assert validate_output(result.stdout, "label")["name"] == "bug"

    resolved(code_env)
    by_name(code_env, "nope", [])
    result = code_env.invoke(
        "label", "edit", "nope", "-R", "acme/widget", "-d", "x", root_json=True
    )
    assert result.exit_code == 1
    envelope = json.loads(result.stderr)
    assert envelope["code"] == "NotFound"
    assert envelope["message"] == 'Label "nope" not found in acme/widget.'


def test_edit_needs_a_change(code_env: CodeEnv) -> None:
    result = code_env.invoke("label", "edit", "bug")

    assert result.exit_code == 2
    assert "at least one of --color, --description, or --name" in result.stderr


def test_delete_asks_in_a_terminal_and_needs_yes_without_one(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    refused = code_env.invoke("label", "delete", "bug", "-R", "acme/widget")
    assert refused.exit_code == 1
    assert "--yes" in refused.stderr

    code_env.interactive()
    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    declined = code_env.invoke("label", "delete", "bug", "-R", "acme/widget", input="n\n")
    assert declined.exit_code == 1

    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    code_env.add("DELETE", f"{BASE}/labels/lb_bug", status=204)
    accepted = code_env.invoke("label", "delete", "bug", "-R", "acme/widget", input="y\n")
    assert accepted.exit_code == 0, accepted.stderr
    assert 'Delete label "bug" in acme/widget?' in accepted.stderr
    assert 'Label "bug" deleted from acme/widget' in accepted.stdout


def test_delete_with_yes(code_env: CodeEnv) -> None:
    resolved(code_env)
    by_name(code_env, "bug", [label("bug")])
    code_env.add("DELETE", f"{BASE}/labels/lb_bug", status=204)

    result = code_env.invoke("label", "delete", "bug", "-R", "acme/widget", "--yes")

    assert result.exit_code == 0, result.stderr


# ── clone ────────────────────────────────────────────────────────────────────


def _clone_setup(env: CodeEnv) -> None:
    resolved(env)
    env.resolve("acme/source", repository=git_repository("source", ref=OTHER_REF))
    all_labels(env, [label("bug", "ffffff")])
    all_labels(env, [label("Bug"), label("docs", "0075ca")], base=OTHER)
    env.add(
        "POST",
        f"{BASE}/labels",
        status=201,
        match_json={"name": "docs", "color": "0075ca", "description": "docs things"},
        json=label("docs"),
    )


def test_clone_skips_existing_labels(code_env: CodeEnv) -> None:
    _clone_setup(code_env)

    result = code_env.invoke("label", "clone", "acme/source", "-R", "acme/widget")

    assert result.exit_code == 0, result.stderr
    assert "Cloned 1 labels of 2 from acme/source to acme/widget" in result.stderr
    assert "--force" in result.stderr


def test_clone_force_overwrites_existing_labels(code_env: CodeEnv) -> None:
    _clone_setup(code_env)
    code_env.add(
        "PATCH",
        f"{BASE}/labels/lb_bug",
        match_json={"color": "d73a4a", "description": "Bug things"},
        json=label("bug"),
    )

    result = code_env.invoke("label", "clone", "acme/source", "-R", "acme/widget", "--force")

    assert result.exit_code == 0, result.stderr
    assert "Cloned 2 labels from acme/source to acme/widget" in result.stdout

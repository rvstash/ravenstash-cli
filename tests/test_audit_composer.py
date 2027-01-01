"""`rvs art audit` for Composer: the lock file, installed packages, and accounts without it."""

import json
from pathlib import Path
from typing import Any

import pytest
from rvs.artifacts.audit import composer, inputs, sbom
from rvs.artifacts.audit.model import Package, ReaderError
from rvs.artifacts.audit.service import merge_packages
from rvs.client import ApiError
from test_audit_command import (
    _NPM_SELECTION,
    _PYPI_MIRROR_SELECTION,
    _configure,
    _FakeClient,
    _flat,
    _invoke,
    _use,
    project,  # noqa: F401
)


_SELECTION = _NPM_SELECTION.replace("npm", "composer")
_REPOSITORIES = "/v0/artifacts/repositories"
_MIRRORS = "/v0/artifacts/private-mirrors"
_BACKEND = {
    "ref": "ar_backend1",
    "name": "backend",
    "formats": ["composer"],
    "namespace": {"name": "test-account"},
    "account": {"ref": "ac_23456789"},
}
_PACKAGIST = {
    "ref": "pm_packagist",
    "official_source_ref": "packagist-org",
    "name": "Packagist",
    "source_type": "official",
    "account": {"ref": "ac_23456789"},
}


def _write(path: Path, content: dict[str, Any] | list[Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content), encoding="utf-8")
    return path


def _entry(name: str, version: object = "1.0.0", dist: str = "zip") -> dict[str, Any]:
    return {"name": name, "version": version, "dist": {"type": dist, "url": "https://x.test"}}


_LOCK = {
    "packages": [
        _entry("acme/lib", "v1.2.0"),
        _entry("psr/log", "3.0.2"),
        _entry("Acme/Upper"),
        _entry("acme/branch", "dev-main"),
        _entry("acme/line", "2.x-dev"),
        _entry("acme/local", dist="path"),
        # A package without files has no archive.
        {"name": "acme/meta", "version": "1.0.0", "type": "metapackage"},
        "x",
        {"version": "1.0.0"},
        _entry("acme/odd", None),
    ],
    "packages-dev": [_entry("phpunit/phpunit", "11.0.0")],
}
_MANIFEST = {
    "require": {"php": "^8.3", "Acme/Lib": "^1.0", "acme/upper": "*"},
    "require-dev": {"phpunit/phpunit": "^11"},
    "config": {"vendor-dir": "libraries"},
}


def _found(packages: list[Package]) -> dict[str, tuple[str, bool, bool]]:
    return {item.name: (item.version, item.direct, item.dev) for item in packages}


# ── the readers ───────────────────────────────────────────────────────────────


def test_a_lock_file_has_the_versions_of_the_project(tmp_path) -> None:
    lock = _write(tmp_path / "composer.lock", _LOCK)
    _write(tmp_path / "composer.json", _MANIFEST)

    result = composer.read_lock(lock)

    assert _found(result.packages) == {
        "acme/lib": ("v1.2.0", True, False),
        "psr/log": ("3.0.2", False, False),
        "Acme/Upper": ("1.0.0", True, False),
        "acme/meta": ("1.0.0", False, False),
        "phpunit/phpunit": ("11.0.0", True, True),
    }
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("acme/branch", "branch dev-main"),
        ("acme/line", "branch 2.x-dev"),
        ("acme/local", "local path"),
    ]
    assert [item.name for item in result.not_pinned] == ["acme/odd"]
    # Older packages have names with capitals, and the registry has none.
    assert "acme/upper" in {item.name for item in merge_packages("composer", result.packages)}


def test_a_lock_file_alone_is_enough(tmp_path) -> None:
    packages = composer.read_lock(_write(tmp_path / "composer.lock", _LOCK)).packages
    assert len(packages) == 5
    assert not any(item.direct for item in packages)


@pytest.mark.parametrize(
    ("text", "message"),
    [("{", "Cannot read"), ("[]", "is not a JSON object"), ("{}", "is not a Composer lockfile")],
)
def test_another_file_is_refused(tmp_path, text: str, message: str) -> None:
    (tmp_path / "composer.lock").write_text(text, encoding="utf-8")
    with pytest.raises(ReaderError, match=message):
        composer.read_lock(tmp_path / "composer.lock")


def _collect(
    root: Path, *, lockfiles: tuple[Path, ...] = (), **options: Any
) -> inputs.FormatInputs:
    return inputs.collect([root], lockfiles, inputs.Options(formats=("composer",), **options))[
        "composer"
    ]


def test_installed_packages_are_read_without_a_lock_file(tmp_path) -> None:
    installed = {
        "packages": [_entry("acme/lib", "1.1.0"), _entry("phpunit/phpunit", "11.0.0")],
        "dev-package-names": ["phpunit/phpunit"],
    }
    file = _write(tmp_path / "libraries" / "composer" / "installed.json", installed)
    assert not _collect(tmp_path).found
    _write(tmp_path / "composer.json", _MANIFEST)

    [result] = _collect(tmp_path).results
    assert result.source == str(file)
    assert _found(result.packages) == {
        "acme/lib": ("1.1.0", True, False),
        "phpunit/phpunit": ("11.0.0", True, True),
    }

    _write(tmp_path / "composer.lock", _LOCK)
    assert _collect(tmp_path).results[0].source.endswith("composer.lock")
    assert _collect(tmp_path, env=True).results[0].source == str(file)
    # The file alone does not say where its project is.
    [named] = _collect(tmp_path, lockfiles=(file,)).results
    assert not any(item.direct for item in named.packages)


def test_the_list_of_an_older_composer_is_refused(tmp_path) -> None:
    file = tmp_path / "vendor" / "composer" / "installed.json"
    _write(file, {"packages": None})
    [message] = _collect(tmp_path).errors
    assert "was not written by Composer 2" in message


def test_a_missing_lock_file_is_an_error_only_when_it_is_asked_for(tmp_path) -> None:
    _write(tmp_path / "composer.json", {})
    assert not _collect(tmp_path).found
    [message] = _collect(tmp_path, explicit_formats=True).errors
    assert "composer update --no-install" in message
    [message] = _collect(tmp_path, explicit_formats=True, env=True).errors
    assert "Install the project first" in message


def test_subfolders_are_read_but_never_those_of_an_installed_package(tmp_path) -> None:
    _write(tmp_path / "composer.lock", _LOCK)
    _write(tmp_path / "tools" / "composer.lock", {"packages": [_entry("acme/tool")]})
    _write(tmp_path / "vendor" / "composer" / "installed.json", {"packages": []})
    _write(tmp_path / "vendor" / "acme" / "lib" / "demo" / "composer.lock", _LOCK)

    assert len(_collect(tmp_path).results) == 1
    sources = [result.source for result in _collect(tmp_path, recursive=True).results]
    assert sources == [
        str(tmp_path / "composer.lock"),
        str(tmp_path / "tools" / "composer.lock"),
    ]
    assert tmp_path / "tools" / "composer.lock" in inputs.lockfiles_below(tmp_path)


def test_the_components_of_an_sbom(tmp_path) -> None:
    development = {"name": "cdx:composer:package:isDevRequirement", "value": "true"}
    components = [
        {"purl": "pkg:composer/acme/lib@v1.2.0", "bom-ref": "lib"},
        {"purl": "pkg:composer/phpunit/phpunit@11.0.0", "properties": [development]},
        {"purl": "pkg:composer/acme/branch@dev-main"},
    ]
    file = _write(
        tmp_path / "bom.json",
        {
            "bomFormat": "CycloneDX",
            "metadata": {"component": {"bom-ref": "app"}},
            "dependencies": [{"ref": "app", "dependsOn": ["lib"]}],
            "components": components,
        },
    )
    result = sbom.read_cyclonedx(file).results["composer"]
    assert _found(result.packages) == {
        "acme/lib": ("v1.2.0", True, False),
        "phpunit/phpunit": ("11.0.0", False, True),
    }
    assert [item.name for item in result.not_from_registry] == ["acme/branch"]


# ── the command ───────────────────────────────────────────────────────────────


def _formats(client: _FakeClient) -> list[str]:
    return [lane["format"] for body in client.posts for lane in body["lanes"]]


def _lock(root: Path) -> None:
    _write(root / "composer.lock", {"packages": [_entry("acme/lib"), _entry("a/b", "dev-x")]})


class _WithoutComposer(_FakeClient):
    """The API for an account without the format, or one that does not know the format yet."""

    unknown = False

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        if params is not None and params.get("format") == "composer":
            if self.unknown:
                raise ApiError(422, {"code": "ValidationFailed", "message": "Not valid"})
            return _FakeClient(gets={path: []}).get(path)
        return super().get(path, params)


_LISTED = {"packages": [_entry("acme/lib"), _entry("a/b", "dev-x")]}
_COMPOSER_FILES: tuple[dict[str, Any], ...] = (
    {"composer.lock": _LISTED},
    {"composer.lock": {"packages": [_entry("a/b", "dev-x")]}},
    # Not a lock file, and the list of Composer 1.
    {"composer.lock": ["x"]},
    {"composer.json": {}, "vendor/composer/installed.json": [_entry("a/b")]},
)


@pytest.mark.parametrize("unknown", [False, True])
@pytest.mark.parametrize("project_kind", ["npm and pypi", "nothing in npm", "broken npm", "none"])
@pytest.mark.parametrize(
    "arguments", [[], ["--json"], ["--target", "mirror:other"], ["--recursive", "--omit", "dev"]]
)
def test_an_account_without_the_format_gets_the_answer_of_a_project_without_it(
    project,  # noqa: F811
    monkeypatch,
    arguments: list[str],
    project_kind: str,
    unknown: bool,
) -> None:
    monkeypatch.setattr(_WithoutComposer, "unknown", unknown)
    if project_kind != "npm and pypi":
        (project / "requirements.txt").unlink()
        lock = {"lockfileVersion": 3, "packages": {}} if project_kind == "nothing in npm" else []
        _write(project / "package-lock.json", lock)
    if project_kind == "none":
        (project / "package-lock.json").unlink()
        (project / "package.json").unlink()

    def run() -> tuple[Any, ...]:
        # The time of the sync is in the output.
        synced = {"advisories_synced_at": "2026-01-01T00:00:00+00:00"}
        client = _use(monkeypatch, _WithoutComposer(gets={_MIRRORS: []}, lane_extra=synced))
        options = [item for item in arguments if item != "--json"]
        result = _invoke(*(["--json"] if "--json" in arguments else []), "art", "audit", *options)
        return result.exit_code, result.stdout, result.stderr, client.posts

    expected = run()
    for files in _COMPOSER_FILES:
        for name, content in files.items():
            _write(project / name, content)
        assert run() == expected
        for name in files:
            (project / name).unlink()
    assert "omposer" not in expected[1] + expected[2]


@pytest.mark.usefixtures("project")
def test_an_sbom_of_an_account_without_the_format_counts_its_components(
    tmp_path, monkeypatch
) -> None:
    _use(monkeypatch, _WithoutComposer())
    purls = ["acme/lib@1.0.0", "acme/lib@1.0.0", "a/b@dev-x", "c/d"]
    components = [{"purl": f"pkg:composer/{purl}"} for purl in purls]
    npm = {"purl": "pkg:npm/lodash@4.17.21"}
    bom = tmp_path / "bom.json"

    _write(bom, {"bomFormat": "CycloneDX", "components": [npm, *components]})
    result = _invoke("--json", "art", "audit", "--sbom", str(bom), "--omit", "dev")
    assert result.exit_code == 0, result.output
    values = json.loads(result.stdout)["values"]
    assert [report["format"] for report in values["results"]] == ["npm"]
    assert values["not_audited"] == {"composer": 4}

    _write(bom, {"bomFormat": "CycloneDX", "components": components})
    result = _invoke("art", "audit", "--sbom", str(bom))
    assert result.exit_code == 2
    assert "has no npm or pypi components (it has: composer 4)" in _flat(result.output)


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize("mirrors", [[_PACKAGIST], None])
def test_an_account_without_a_composer_repository_hears_what_was_not_audited(
    tmp_path, monkeypatch, mirrors
) -> None:
    """The mirror says that the account has the format. So does an answer nobody can read."""
    _lock(tmp_path / "project")
    client = _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [], _MIRRORS: mirrors}))

    result = _invoke("--json", "art", "audit")

    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)["values"]
    assert [report["format"] for report in payload["results"]] == ["npm", "pypi"]
    assert payload["not_audited"] == {"composer": 2}
    assert _formats(client) == ["npm", "pypi"]

    (tmp_path / "project" / "composer.lock").write_text("{", encoding="utf-8")
    result = _invoke("art", "audit")
    assert result.exit_code == 0, result.output
    assert "composer was not audited: Cannot read composer.lock" in _flat(result.stderr)
    assert "Not audited" not in result.stdout


@pytest.mark.usefixtures("project")
def test_a_file_that_cannot_be_read_fails_the_audit_of_an_account_with_composer(
    tmp_path, monkeypatch
) -> None:
    (tmp_path / "project" / "composer.lock").write_text("{", encoding="utf-8")
    _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [_BACKEND]}))
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert "composer: Cannot read composer.lock" in _flat(result.output)


@pytest.mark.usefixtures("project")
def test_an_account_with_composer_has_to_choose_a_repository(tmp_path, monkeypatch) -> None:
    _lock(tmp_path / "project")
    client = _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [_BACKEND]}))
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert "No composer repository or mirror is selected" in _flat(result.output)
    assert _formats(client) == ["npm", "pypi"]


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    "arguments", [["--format", "composer,npm"], [".", "--lockfile", "composer.lock"]]
)
def test_composer_that_is_asked_for_is_never_left_out(tmp_path, monkeypatch, arguments) -> None:
    _lock(tmp_path / "project")
    _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: []}))
    result = _invoke("art", "audit", *arguments)
    assert result.exit_code == 2
    assert "No composer repository or mirror is selected" in _flat(result.output)


def test_a_folder_with_nothing_to_audit_names_composer_only_for_its_projects(
    project,  # noqa: F811
    monkeypatch,
) -> None:
    for name in ("package.json", "package-lock.json", "requirements.txt"):
        (project / name).unlink()
    _use(monkeypatch, _FakeClient())
    _write(project / "web" / "package-lock.json", {})

    assert "no npm or pypi lockfile" in _flat(_invoke("art", "audit").stderr)

    _write(project / "api" / "composer.lock", {})
    message = _flat(_invoke("art", "audit").stderr)
    assert "no npm, pypi, or composer lockfile" in message
    below = (Path("api", "composer.lock"), Path("web", "package-lock.json"))
    assert ", ".join(map(str, below)) in message
    message = _flat(_invoke("art", "audit", "--format", "npm").stderr)
    assert "no npm lockfile" in message
    assert "composer" not in message

    (project / "api" / "composer.lock").unlink()
    _write(project / "composer.json", {})
    assert "no npm, pypi, or composer lockfile" in _flat(_invoke("art", "audit").stderr)


@pytest.mark.usefixtures("project")
def test_a_target_that_is_no_mirror_names_the_formats_of_the_account(tmp_path, monkeypatch) -> None:
    _lock(tmp_path / "project")
    _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [_BACKEND], _MIRRORS: [_PACKAGIST]}))
    result = _invoke("art", "audit", "--target", "mirror:other")
    assert result.exit_code == 2
    assert "is not a mirror of this account for npm, pypi, or composer." in _flat(result.output)


@pytest.mark.usefixtures("project")
def test_the_packages_go_to_the_selected_repository(tmp_path, monkeypatch) -> None:
    _lock(tmp_path / "project")
    _configure(tmp_path, _NPM_SELECTION + _PYPI_MIRROR_SELECTION + _SELECTION)
    client = _use(monkeypatch, _FakeClient())

    result = _invoke("art", "audit", "--format", "composer")

    assert result.exit_code == 0, result.output
    assert client.posts[0]["lanes"] == [
        {
            "format": "composer",
            "repository": "in/ar_xyzabcde",
            "packages": [{"name": "acme/lib", "version": "1.0.0", "direct": False}],
        }
    ]


@pytest.mark.usefixtures("project")
def test_a_project_with_nothing_else_says_what_is_missing(tmp_path, monkeypatch) -> None:
    root = tmp_path / "project"
    for name in ("package.json", "package-lock.json", "requirements.txt"):
        (root / name).unlink()
    _lock(root)
    _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [], _MIRRORS: [_PACKAGIST]}))
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert "No composer repository or mirror is selected" in _flat(result.output)

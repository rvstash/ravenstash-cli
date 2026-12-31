"""`rvs art audit` in projects that pin their target."""

import json
from typing import TYPE_CHECKING, Any

import pytest
from rvs import config as cfg_mod
from rvs.client import ApiError
from test_audit_command import (
    _ACCOUNT,
    _NPM_SELECTION,
    _configure,
    _FakeClient,
    _flat,
    _invoke,
    _package_result,
    _Response,
    _use,
    project,  # noqa: F401
)


if TYPE_CHECKING:
    from pathlib import Path


pytestmark = pytest.mark.usefixtures("project")
FORMATS = ("npm", "pypi", "cargo", "nuget", "composer")


def _repository(ref: str, name: str, *formats: str) -> dict[str, Any]:
    return {
        "ref": ref,
        "name": name,
        "namespace": {"ref": "in_abcdefgh", "name": "test-account", "realm": "internal"},
        "account": _ACCOUNT,
        "formats": [{"format": item} for item in formats or FORMATS],
    }


_REPOSITORIES = {
    "in/ar_xyzabcde": _repository("ar_xyzabcde", "web"),
    "in/ar_pinpinpa": _repository("ar_pinpinpa", "pinned"),
    "in/ar_pinpinpb": _repository("ar_pinpinpb", "other"),
    "in/ar_pinpinpc": _repository("ar_pinpinpc", "java", "maven"),
    "test-account/all": _repository("ar_qqqqqqqq", "all"),
}
_NPMJS = {
    "ref": "rc_npmnpmnp",
    "source_type": "official",
    "official_source_ref": "npmjs",
    "format": "npm",
    "account": _ACCOUNT,
}


class _Client(_FakeClient):
    """A client whose account can read `_REPOSITORIES` and the npm mirror."""

    def get(self, path: str, params: dict[str, Any] | None = None) -> _Response:
        self.get_calls.append((path, params))
        params = params or {}
        if path == "/v0/artifacts/repositories/resolve":
            if params["selector"] not in _REPOSITORIES:
                raise ApiError(404, "Repository not found.")
            return _Response(_REPOSITORIES[params["selector"]])
        items = [_NPMJS] if path.endswith("remote-caches") and params["format"] == "npm" else []
        return _Response({"items": items, "next_cursor": None})

    def lanes(self) -> list[tuple[str, str, list[str]]]:
        return [
            (
                lane["format"],
                lane.get("repository") or lane["remote_repository"],
                [item["name"] for item in lane["packages"]],
            )
            for body in self.posts
            for lane in body["lanes"]
        ]


@pytest.fixture
def client(monkeypatch) -> _Client:
    client = _Client()
    _use(monkeypatch, client)
    return client


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "project"


def _address(kind: str, ref: str) -> str:
    base = cfg_mod.load().active_profile("default").native_registries.package(kind).read_base_url
    return f"{base.rstrip('/')}/in/{ref}"


def _pin_npm(folder: Path, ref: str) -> None:
    (folder / ".npmrc").write_text(f"registry={_address('npm', ref)}/\n", encoding="utf-8")


def _npm_project(folder: Path, package: str, ref: str | None = None, *, dev: bool = False) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "package.json").write_text("{}", encoding="utf-8")
    lock = {"lockfileVersion": 3, "packages": {f"node_modules/{package}": {"version": "1.0.0"}}}
    if dev:
        lock["packages"][f"node_modules/{package}"]["dev"] = True
    (folder / "package-lock.json").write_text(json.dumps(lock), encoding="utf-8")
    if ref:
        _pin_npm(folder, ref)


def test_the_pin_comes_before_the_selection(root, client):
    _pin_npm(root, "ar_pinpinpa")
    result = _invoke("--json", "art", "audit")
    assert result.exit_code == 0, result.output
    assert client.lanes() == [
        ("npm", "in/ar_pinpinpa", ["jest", "lodash"]),
        # requirements.txt has no pin: the selection.
        ("pypi", "rc_23456789", ["django"]),
    ]
    npm_result, pypi_result = json.loads(result.stdout)["values"]["results"]
    assert npm_result["target"]["display"] == "repo:test-account/pinned"
    assert (npm_result["target_source"], pypi_result["target_source"]) == ("pin", "selection")
    assert (
        "npm: using repo:test-account/pinned, the target this project pins in .npmrc, instead of "
        "your selection repo:test-account/web." in _flat(result.stderr)
    )


def test_a_pinned_project_needs_no_selection(root, client, tmp_path):
    _configure(tmp_path, "")
    _pin_npm(root, "ar_pinpinpa")
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 0, result.output
    assert client.lanes() == [("npm", "in/ar_pinpinpa", ["jest", "lodash"])]
    assert "instead of your selection" not in _flat(result.stderr)


def test_the_target_option_comes_before_the_pin(root, client):
    _pin_npm(root, "ar_pinpinpa")
    result = _invoke("--json", "art", "audit", "--format", "npm", "--target", "test-account/all")
    assert result.exit_code == 0, result.output
    assert client.lanes() == [("npm", "in/ar_qqqqqqqq", ["jest", "lodash"])]
    assert json.loads(result.stdout)["values"]["results"][0]["target_source"] == "option"


def test_the_other_formats_keep_their_pin_with_a_mirror_as_target(root, client):
    (root / "uv.toml").write_text(
        f'[[index]]\nurl = "{_address("pypi", "ar_pinpinpa")}/simple/"\ndefault = true\n',
        encoding="utf-8",
    )
    result = _invoke("art", "audit", "--target", "mirror:npmjs")
    assert result.exit_code == 0, result.output
    assert [lane[:2] for lane in client.lanes()] == [
        ("npm", "rc_npmnpmnp"),
        ("pypi", "in/ar_pinpinpa"),
    ]


def test_nothing_takes_the_place_of_a_pin_that_cannot_be_read(root, client):
    _pin_npm(root, "ar_hiddenhi")
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 2
    assert client.posts == []
    text = _flat(result.output)
    assert "This project pins in/ar_hiddenhi in .npmrc, which cannot be read" in text
    assert "Ask for read access, or pass --target." in text


def test_a_pinned_repository_without_the_format(root, client):
    _pin_npm(root, "ar_pinpinpc")
    result = _invoke("art", "audit", "--format", "npm")
    assert result.exit_code == 2
    assert "in .npmrc, but repo:test-account/java has no npm format." in _flat(result.output)


@pytest.mark.parametrize(("source", "served"), [("npmjs", True), ("elsewhere", False)])
def test_a_pinned_mirror_is_the_one_of_the_account(root, client, source, served):
    registries = cfg_mod.load().active_profile("default").native_registries
    mirror = registries.package("npm").mirror_base_url.rstrip("/")
    (root / ".npmrc").write_text(f"registry={mirror}/o/{source}/\n", encoding="utf-8")
    result = _invoke("art", "audit", "--format", "npm")
    if served:
        assert result.exit_code == 0, result.output
        assert client.lanes()[0][:2] == ("npm", "rc_npmnpmnp")
    else:
        assert result.exit_code == 2
        assert "but ac_23456789 has no such npm mirror" in _flat(result.output)


def test_each_project_is_audited_against_its_own_target(root, client):
    _npm_project(root / "a", "left", "ar_pinpinpa")
    _npm_project(root / "b", "right", "ar_pinpinpb")
    result = _invoke("--json", "art", "audit", "--recursive", "--format", "npm")
    assert result.exit_code == 0, result.output
    assert client.lanes() == [
        ("npm", "in/ar_xyzabcde", ["jest", "lodash"]),
        ("npm", "in/ar_pinpinpa", ["left"]),
        ("npm", "in/ar_pinpinpb", ["right"]),
    ]
    results = json.loads(result.stdout)["values"]["results"]
    assert [item["packages"][0]["name"] for item in results] == ["jest", "left", "right"]
    assert [item["target"]["ref"] for item in results] == [lane[1] for lane in client.lanes()]


def test_projects_with_one_target_share_a_result(root, client):
    # The root has the repository as its selection, `a` pins it, and `b` pins it too.
    _npm_project(root / "a", "left", "ar_xyzabcde")
    _npm_project(root / "b", "right", "ar_xyzabcde")
    result = _invoke("--json", "art", "audit", "--recursive", "--format", "npm")
    assert result.exit_code == 0, result.output
    assert client.lanes() == [("npm", "in/ar_xyzabcde", ["jest", "left", "lodash", "right"])]
    (report,) = json.loads(result.stdout)["values"]["results"]
    assert report["target_source"] == "pin" and len(report["inputs"]) == 3


def test_a_lockfile_that_cannot_be_read_belongs_to_its_own_target(root, client):
    _npm_project(root / "a", "left", "ar_pinpinpa")
    (root / "a" / "deep").mkdir()
    (root / "a" / "deep" / "package-lock.json").write_text("{", encoding="utf-8")
    result = _invoke("--json", "art", "audit", "--recursive", "--format", "npm")
    assert result.exit_code == 2
    results = json.loads(result.stdout)["values"]["results"]
    assert [(item["target"]["ref"], item["status"]) for item in results] == [
        ("in/ar_xyzabcde", "ok"),
        ("in/ar_pinpinpa", "error"),
    ]


def test_the_pin_is_read_where_the_project_is(root, client, tmp_path):
    _pin_npm(root, "ar_pinpinpa")
    _npm_project(tmp_path / "elsewhere", "left", "ar_pinpinpb")
    lockfile = tmp_path / "elsewhere" / "package-lock.json"
    for args in ([str(lockfile.parent)], ["--lockfile", str(lockfile)]):
        client.posts.clear()
        result = _invoke("art", "audit", "--format", "npm", *args)
        assert result.exit_code == 0, result.output
        assert client.lanes() == [("npm", "in/ar_pinpinpb", ["left"])]


def test_an_sbom_belongs_to_no_project(root, client, tmp_path):
    _pin_npm(root, "ar_pinpinpa")
    sbom = root / "bom.json"
    component = {
        "type": "library",
        "name": "left",
        "version": "1.0.0",
        "purl": "pkg:npm/left@1.0.0",
    }
    sbom.write_text(json.dumps({"bomFormat": "CycloneDX", "components": [component]}))
    result = _invoke("art", "audit", "--sbom", str(sbom))
    assert result.exit_code == 0, result.output
    assert client.lanes() == [("npm", "in/ar_xyzabcde", ["left"])]

    _configure(tmp_path, "")
    result = _invoke("art", "audit", "--sbom", str(sbom))
    assert result.exit_code == 2
    assert "No npm repository or mirror is selected" in _flat(result.output)
    assert "native init" not in result.output


def _cargo(folder: Path) -> None:
    (folder / "Cargo.toml").write_text('[package]\nname = "app"\nversion = "0.1.0"\n')
    (folder / "Cargo.lock").write_text(
        'version = 4\n[[package]]\nname = "app"\nversion = "0.1.0"\ndependencies = ["left"]\n'
        '[[package]]\nname = "left"\nversion = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
    )
    (folder / ".cargo").mkdir()
    (folder / ".cargo" / "config.toml").write_text(
        '[source.crates-io]\nreplace-with = "ravenstash"\n[source.ravenstash]\n'
        f'registry = "sparse+{_address("cargo", "ar_pinpinpa")}/"\n'
    )


def _nuget(folder: Path) -> None:
    dependency = {"type": "Direct", "resolved": "1.0.0"}
    (folder / "packages.lock.json").write_text(
        json.dumps({"version": 1, "dependencies": {"net9.0": {"left": dependency}}})
    )
    (folder / "nuget.config").write_text(
        '<configuration><packageSources><clear /><add key="ravenstash" '
        f'value="{_address("nuget", "ar_pinpinpa")}/index.json" /></packageSources></configuration>'
    )


def _composer(folder: Path) -> None:
    repository = {"type": "composer", "url": _address("composer", "ar_pinpinpa")}
    (folder / "composer.json").write_text(json.dumps({"repositories": [repository]}))
    package = {
        "name": "acme/left",
        "version": "1.0.0",
        "dist": {"type": "zip", "url": "https://example.test/left.zip"},
        "notification-url": "https://packagist.org/downloads/",
    }
    (folder / "composer.lock").write_text(json.dumps({"packages": [package], "packages-dev": []}))


@pytest.mark.parametrize(
    ("kind", "write"), [("cargo", _cargo), ("nuget", _nuget), ("composer", _composer)]
)
def test_every_format_with_a_pin(client, tmp_path, monkeypatch, kind, write):
    for name in ("CARGO_HOME", "COMPOSER", "COMPOSER_HOME"):
        monkeypatch.delenv(name, raising=False)
    folder = tmp_path / "app"
    folder.mkdir()
    write(folder)
    result = _invoke("art", "audit", str(folder))
    assert result.exit_code == 0, result.output
    assert [lane[:2] for lane in client.lanes()] == [(kind, "in/ar_pinpinpa")]

    # The account has no repository of the format, and still the audit does not leave it out.
    monkeypatch.delitem(_REPOSITORIES, "in/ar_pinpinpa")
    client.posts.clear()
    _npm_project(folder, "right")
    result = _invoke("art", "audit", str(folder))
    assert result.exit_code == 2, result.output
    assert [lane[0] for lane in client.lanes()] == ["npm"]
    assert f"{kind}: This project pins in/ar_pinpinpa in" in _flat(result.output)


def test_most_packages_not_served_by_the_pin(root, client):
    client.finder = lambda fmt, entry: _package_result(fmt, entry, source="not_served")
    _pin_npm(root, "ar_pinpinpa")
    result = _invoke("art", "audit", "--format", "npm")
    text = _flat(result.stderr)
    assert "2 of 2 npm packages are not served by repo:test-account/pinned" in text
    assert "run `rvs art native init` again" in text
    assert "rvs art select" not in text


def test_the_message_without_a_target_names_the_pin(client, tmp_path):
    _configure(tmp_path, _NPM_SELECTION)
    result = _invoke("art", "audit", "--format", "pypi")
    assert result.exit_code == 2
    assert "`rvs art native init` pins the project to a target instead." in _flat(result.output)

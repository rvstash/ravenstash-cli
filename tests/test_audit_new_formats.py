"""`rvs art audit` for Cargo, NuGet, and Go: what each lockfile says, and where it is found."""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from rvs.artifacts.audit import cargo, go, inputs, nuget, sbom
from rvs.artifacts.audit.model import Package, ReaderError
from rvs.artifacts.audit.service import merge_packages
from test_audit_command import (
    _NPM_SELECTION,
    _configure,
    _FakeClient,
    _flat,
    _invoke,
    _use,
    project,  # noqa: F401
)


if TYPE_CHECKING:
    from rvs.artifacts.audit.model import AuditFormat


_CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"
_REPOSITORIES = "/v0/artifacts/repositories"
_MIRRORS = "/v0/artifacts/private-mirrors"


def _write(path: Path, content: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text, encoding="utf-8")
    return path


def _values(stdout: str) -> dict[str, Any]:
    values = json.loads(stdout)["values"]
    for report in values["results"]:
        # The fake answers with the time of the request.
        report.pop("advisories_synced_at")
    return values


def _found(packages: list[Package]) -> dict[tuple[str, str], tuple[bool, bool]]:
    return {(item.name, item.version): (item.direct, item.dev) for item in packages}


# ── Cargo ─────────────────────────────────────────────────────────────────────


def _crate(name: str, version: str, *needs: str, source: str = _CRATES_IO) -> str:
    lines = ["[[package]]", f'name = "{name}"', f'version = "{version}"']
    if source:
        lines.append(f'source = "{source}"')
    if needs:
        lines.append(f"dependencies = {json.dumps(needs)}")
    return "\n".join(lines) + "\n\n"


_CARGO_LOCK = "version = 4\n\n" + "".join(
    [
        _crate("app", "0.1.0", "helper", "local", "serde", "rand 0.8.5", "tester", source=""),
        _crate("helper", "0.1.0", "rand 0.9.0", "forked", "own", source=""),
        _crate("local", "0.1.0", source=""),
        _crate("serde", "1.0.200", "shared"),
        _crate("shared", "1.0.0"),
        _crate("rand", "0.8.5"),
        _crate("rand", "0.9.0"),
        _crate("tester", "2.0.0", "shared", "only-tests"),
        _crate("only-tests", "3.0.0+meta"),
        _crate("forked", "1.0.0", source="git+https://git.test/forked?rev=1#1"),
        _crate("own", "1.0.0", source="sparse+https://cargo.example.test/in/ar_x/"),
    ]
)
_CARGO_TOML = """
[package]
name = "app"
[workspace]
members = ["crates/*", "/absolute"]
[workspace.dependencies]
renamed = { package = "tester", version = "2" }
[dependencies]
serde = "1"
local = { path = "../local" }
[target.'cfg(unix)'.dependencies]
rand = "0.8"
[dev-dependencies]
renamed = { workspace = true }
serde = "1"
"""


def _cargo_project(root: Path) -> Path:
    _write(root / "Cargo.toml", _CARGO_TOML)
    _write(root / "crates" / "helper" / "Cargo.toml", '[package]\nname = "helper"\n')
    _write(root.parent / "local" / "Cargo.toml", '[package]\nname = "local"\n')
    return _write(root / "Cargo.lock", _CARGO_LOCK)


def test_a_cargo_lock_has_the_crates_of_the_workspace(tmp_path) -> None:
    result = cargo.read_lock(_cargo_project(tmp_path / "app"))

    assert _found(result.packages) == {
        ("serde", "1.0.200"): (True, False),
        ("shared", "1.0.0"): (False, False),
        ("rand", "0.8.5"): (True, False),
        ("rand", "0.9.0"): (True, False),
        # `Cargo.toml` has it for development, under another name.
        ("tester", "2.0.0"): (True, True),
        ("only-tests", "3.0.0+meta"): (False, True),
        ("own", "1.0.0"): (True, False),
    }
    # The members of the workspace are the project itself.
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("local", "local path"),
        ("forked", "Git"),
    ]


def test_what_a_crate_from_git_needs_is_not_for_development(tmp_path) -> None:
    # Cargo names the commit in the package alone, and the sources only where a name is ambiguous.
    git = "git+https://git.test/forked"
    _write(
        tmp_path / "Cargo.toml",
        '[package]\nname = "app"\n[dependencies]\nforked = "1"\n[dev-dependencies]\ntool = "1"\n',
    )
    lock = "".join(
        [
            _crate("app", "0.1.0", f"forked 1.0.0 ({git})", "tool", source=""),
            _crate("forked", "1.0.0", "openssl", source=f"{git}#1a2b"),
            _crate("tool", "1.0.0", "openssl"),
            _crate("openssl", "0.10.0"),
        ]
    )
    result = cargo.read_lock(_write(tmp_path / "Cargo.lock", lock))
    assert _found(result.packages) == {
        ("tool", "1.0.0"): (True, True),
        ("openssl", "0.10.0"): (False, False),
    }


def test_a_cargo_lock_alone_hides_nothing_as_development(tmp_path) -> None:
    result = cargo.read_lock(_write(tmp_path / "Cargo.lock", _CARGO_LOCK))
    assert len(result.packages) == 7
    assert not any(item.dev for item in result.packages)
    assert [item.name for item in result.not_from_registry] == ["forked"]


def test_a_lock_of_a_project_without_dependencies_is_read(tmp_path) -> None:
    assert cargo.read_lock(_write(tmp_path / "Cargo.lock", "version = 4\n")).packages == []


@pytest.mark.parametrize("text", ["{", 'name = "x"\n', 'package = "x"\n'])
def test_another_file_is_no_cargo_lock(tmp_path, text: str) -> None:
    with pytest.raises(ReaderError, match=r"Cargo\.lock"):
        cargo.read_lock(_write(tmp_path / "Cargo.lock", text))


# ── NuGet ─────────────────────────────────────────────────────────────────────

_NUGET_LOCK = {
    "version": 1,
    "dependencies": {
        ".NETStandard,Version=v2.0": {
            "Newtonsoft.Json": {"type": "Direct", "requested": "[13.0.1, )", "resolved": "13.0.1"},
            "System.Memory": {"type": "Transitive", "resolved": "4.5.5"},
            "lib": {"type": "Project"},
            "Odd": {"type": "Direct"},
        },
        "net10.0": {
            "newtonsoft.json": {"type": "Transitive", "resolved": "13.0.1"},
            "Serilog": {"type": "CentralTransitive", "resolved": "4.0.0"},
        },
        "net10.0/linux-x64": {},
    },
}
_ASSETS = {
    "version": 4,
    "libraries": {
        "Serilog/4.0.0": {"type": "package", "path": "serilog/4.0.0"},
        "System.Memory/4.5.5": {"type": "package"},
        "Lib/1.0.0": {"type": "project", "path": "../Lib/Lib.csproj"},
    },
    "project": {"frameworks": {"net10.0": {"dependencies": {"serilog": {"target": "Package"}}}}},
}


def test_a_nuget_lock_has_the_packages_of_every_framework(tmp_path) -> None:
    result = nuget.read(_write(tmp_path / "packages.lock.json", _NUGET_LOCK))

    merged = merge_packages("nuget", result.packages)
    # One package, though the frameworks write its name differently.
    assert _found(merged) == {
        ("Newtonsoft.Json", "13.0.1"): (True, False),
        ("Serilog", "4.0.0"): (False, False),
        ("System.Memory", "4.5.5"): (False, False),
    }
    assert [item.name for item in result.not_pinned] == ["Odd"]
    assert result.not_from_registry == []


def test_restored_packages_are_read_without_a_lock(tmp_path) -> None:
    result = nuget.read(_write(tmp_path / "obj" / "project.assets.json", _ASSETS))
    assert _found(result.packages) == {
        ("Serilog", "4.0.0"): (True, False),
        ("System.Memory", "4.5.5"): (False, False),
    }


def test_a_packages_config_is_read(tmp_path) -> None:
    text = (
        '\ufeff<?xml version="1.0"?><packages><package id="NUnit" version="4.0.0" '
        'developmentDependency="true" /><package id="Acme.Core" version="1.2" /></packages>'
    )
    result = nuget.read(_write(tmp_path / "Packages.config", text))
    assert _found(result.packages) == {
        ("NUnit", "4.0.0"): (False, True),
        ("Acme.Core", "1.2"): (False, False),
    }


@pytest.mark.parametrize(
    ("name", "text"),
    [
        *(("packages.lock.json", text) for text in ("{", "[]", "{}")),
        *(("project.assets.json", text) for text in ("{", "{}")),
        ("packages.config", "<packages>"),
    ],
)
def test_another_file_is_no_nuget_lock(tmp_path, name: str, text: str) -> None:
    with pytest.raises(ReaderError, match=name.replace(".", r"\.")):
        nuget.read(_write(tmp_path / name, text))


# ── Go ────────────────────────────────────────────────────────────────────────

_GO_MOD = """
module acme.test/app // indirect

go 1.26.0
toolchain go1.26.8

require github.com/BurntSushi/toml v1.4.0
require (
\t"github.com/acme/lib" v1.2.0
\tgithub.com/acme/lib v1.3.0-rc.1
\tgithub.com/acme/old v2.0.0+incompatible // indirect; a reason
\tgithub.com/acme/sdk v0.0.0
\tgithub.com/acme/forked v1.0.0
\tgithub.com/acme/pinned v1.0.0 // for v1.1.0, see https://acme.test
)

exclude github.com/acme/lib v1.9.0
replace (
\tgithub.com/acme/sdk => ../sdk
\tgithub.com/acme/forked => github.com/fork/forked v1.0.1
\tgithub.com/acme/pinned v0.9.0 => ./never
)
tool github.com/BurntSushi/toml/cmd/tomlv
"""


def test_a_go_mod_has_the_modules_of_the_build(tmp_path) -> None:
    _write(tmp_path / "go.sum", "github.com/acme/unused v9.0.0 h1:x=\n")
    result = go.read_mod(_write(tmp_path / "go.mod", _GO_MOD))

    assert _found(result.packages) == {
        ("github.com/BurntSushi/toml", "v1.4.0"): (True, False),
        ("github.com/acme/lib", "v1.3.0-rc.1"): (True, False),
        ("github.com/acme/old", "v2.0.0+incompatible"): (False, False),
        ("github.com/fork/forked", "v1.0.1"): (True, False),
        ("github.com/acme/pinned", "v1.0.0"): (True, False),
    }
    assert [(item.name, item.detail) for item in result.not_from_registry] == [
        ("github.com/acme/sdk", "local path")
    ]
    assert result.notes == []


def test_an_older_go_mod_is_completed_from_go_sum(tmp_path) -> None:
    text = """module acme.test/app
go 1.16
require acme.test/a v1.0.0
replace acme.test/x => acme.test/y v1.0.0
"""
    versions = ["v1.9.0", "v1.10.0", "v1.10.0-rc.2", "v1.10.0-rc.10", "v1.11.0/go.mod", "odd"]
    lines = [f"acme.test/b {version} h1:x=" for version in versions]
    lines += ["acme.test/a v2.0.0 h1:x=", "acme.test/y v1.0.0 h1:x=", ""]
    _write(tmp_path / "go.sum", "\n".join(lines))
    mod = _write(tmp_path / "go.mod", text)

    result = go.read_mod(mod)

    assert _found(result.packages) == {
        ("acme.test/a", "v1.0.0"): (True, False),
        ("acme.test/b", "v1.10.0"): (False, False),
    }
    assert "older than 1.17" in result.notes[0]
    (tmp_path / "go.sum").unlink()
    assert [item.name for item in go.read_mod(mod).packages] == ["acme.test/a"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "names no module"),
        ("module a.test\nrequire secret-value\n", "Cannot read line 2"),
        ("module a.test\ngo x\n", "Cannot read line 2"),
        ("module a.test\nreplace a.test/x v1\n", "Cannot read line 2"),
        ("module a.test\nreplace a.test/x =>\n", "Cannot read line 2"),
    ],
)
def test_another_file_is_no_go_mod(tmp_path, text: str, message: str) -> None:
    with pytest.raises(ReaderError, match=message) as error:
        go.read_mod(_write(tmp_path / "go.mod", text))
    assert "secret-value" not in str(error.value)


# ── where the files are ───────────────────────────────────────────────────────


def _collect(root: Path, *formats: AuditFormat, **options: bool) -> inputs.FormatInputs:
    given = inputs.Options(formats=formats, explicit_formats=True, **options)
    return inputs.collect([root], [], given)[formats[0]]


def _sources(found: inputs.FormatInputs, root: Path) -> list[str]:
    return [Path(item.source).relative_to(root).as_posix() for item in found.results]


def test_copies_of_crates_are_not_the_project(tmp_path) -> None:
    lock = "version = 4\n"
    for folder in ("", "tools", "target/package/app", "vendor/serde"):
        _write(tmp_path / folder / "Cargo.lock", lock)
    _write(tmp_path / "target" / "CACHEDIR.TAG", "")
    _write(tmp_path / "vendor" / "serde" / ".cargo-checksum.json", "{}")
    assert _sources(_collect(tmp_path, "cargo", recursive=True), tmp_path) == [
        "Cargo.lock",
        "tools/Cargo.lock",
    ]


def test_every_project_of_a_solution_is_read(tmp_path) -> None:
    _write(tmp_path / "All.slnx", "")
    _write(tmp_path / "src" / "App" / "packages.lock.json", _NUGET_LOCK)
    _write(tmp_path / "src" / "App" / "obj" / "project.assets.json", _ASSETS)
    _write(tmp_path / "src" / "Lib" / "obj" / "project.assets.json", _ASSETS)
    _write(tmp_path / "src" / "Old" / "packages.config", "<packages />")
    _write(tmp_path / "src" / "Two" / "packages.One.lock.json", _NUGET_LOCK)
    _write(tmp_path / "src" / "Two" / "packages.Two.lock.json", _NUGET_LOCK)
    _write(tmp_path / "artifacts" / "obj" / "App" / "project.assets.json", _ASSETS)

    assert _sources(_collect(tmp_path, "nuget", recursive=True), tmp_path) == [
        "artifacts/obj/App/project.assets.json",
        "src/App/packages.lock.json",
        "src/Lib/obj/project.assets.json",
        "src/Old/packages.config",
        "src/Two/packages.One.lock.json",
        "src/Two/packages.Two.lock.json",
    ]
    assert _sources(_collect(tmp_path, "nuget", recursive=True, env=True), tmp_path) == [
        "artifacts/obj/App/project.assets.json",
        "src/App/obj/project.assets.json",
        "src/Lib/obj/project.assets.json",
    ]
    assert "add --recursive" in _collect(tmp_path, "nuget").errors[0]


def test_every_module_below_is_read(tmp_path) -> None:
    for folder in ("a", "b"):
        _write(tmp_path / folder / "go.mod", f"module acme.test/{folder}\ngo 1.26\n")
    assert _sources(_collect(tmp_path, "go", recursive=True), tmp_path) == ["a/go.mod", "b/go.mod"]


@pytest.mark.parametrize("env", [False, True])
@pytest.mark.parametrize("kind", ["cargo", "nuget", "go"])
def test_a_named_format_without_files_says_what_to_do(tmp_path, kind, env: bool) -> None:
    found = _collect(tmp_path, kind, env=env)
    assert len(found.errors) == 1
    assert ("--env" in found.errors[0]) is (env and kind != "nuget")
    unnamed = inputs.Options(formats=(kind,), env=env)
    assert not inputs.collect([tmp_path], [], unnamed)[kind].found


@pytest.mark.parametrize(
    ("name", "kind"),
    [
        ("Cargo.lock", "cargo"),
        ("go.mod", "go"),
        ("packages.lock.json", "nuget"),
        ("packages.App.lock.json", "nuget"),
        ("packages.config", "nuget"),
        ("project.assets.json", "nuget"),
    ],
)
def test_a_named_lockfile_has_its_format(name: str, kind: str) -> None:
    assert inputs.lockfile_reader(Path(name))[0] == kind


def test_an_sbom_has_the_components_of_the_new_formats(tmp_path) -> None:
    purls = [
        "pkg:cargo/serde_json@1.0.0",
        "pkg:cargo/app@0.1.0?download_url=file://.",
        "pkg:nuget/Newtonsoft.Json@13.0.1",
        "pkg:golang/github.com/BurntSushi/toml@v1.4.0",
        "pkg:golang/github.com/acme/old@v2.0.0%2Bincompatible#cmd/x",
        "pkg:golang/std@go1.26.8",
    ]
    bom = {"bomFormat": "CycloneDX", "components": [{"purl": purl} for purl in purls]}
    results = sbom.read_cyclonedx(_write(tmp_path / "bom.json", bom)).results

    assert list(_found(results["cargo"].packages)) == [("serde_json", "1.0.0")]
    assert list(_found(results["nuget"].packages)) == [("Newtonsoft.Json", "13.0.1")]
    assert list(_found(results["go"].packages)) == [
        ("github.com/BurntSushi/toml", "v1.4.0"),
        ("github.com/acme/old", "v2.0.0+incompatible"),
    ]
    assert results["cargo"].not_from_registry[0].detail == "local path"
    assert results["go"].not_from_registry[0].detail == "standard library"


# ── the command ───────────────────────────────────────────────────────────────


@pytest.mark.usefixtures("project")
def test_a_format_is_audited_against_its_selection(tmp_path, monkeypatch) -> None:
    root = tmp_path / "project"
    _write(root / "packages.lock.json", _NUGET_LOCK)
    _configure(tmp_path, _NPM_SELECTION.replace("npm", "nuget"))
    client = _use(monkeypatch, _FakeClient())

    result = _invoke("--json", "art", "audit", "--format", "nuget")

    assert result.exit_code == 0, result.output
    lane = client.posts[0]["lanes"][0]
    assert lane["format"] == "nuget"
    assert {"name": "Newtonsoft.Json", "version": "13.0.1", "direct": True} in lane["packages"]


@pytest.mark.usefixtures("project")
@pytest.mark.parametrize(
    ("name", "text"),
    [("Cargo.lock", _CARGO_LOCK), ("go.mod", _GO_MOD), ("packages.lock.json", _NUGET_LOCK)],
)
def test_an_account_without_the_format_has_the_same_audit(
    tmp_path, monkeypatch, name: str, text: object
) -> None:
    before = _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [], _MIRRORS: []}))
    expected = _invoke("--json", "art", "audit")
    _write(tmp_path / "project" / name, text)
    after = _use(monkeypatch, _FakeClient(gets={_REPOSITORIES: [], _MIRRORS: []}))
    result = _invoke("--json", "art", "audit")
    assert (result.exit_code, _values(result.stdout)) == (0, _values(expected.stdout))
    assert after.posts == before.posts


@pytest.mark.parametrize(
    ("name", "kind"),
    [("Cargo.toml", "cargo"), ("App.csproj", "nuget"), ("All.sln", "nuget"), ("x/go.mod", "go")],
)
def test_a_folder_with_nothing_to_audit_names_the_format_of_the_project(
    tmp_path, monkeypatch, name: str, kind: str
) -> None:
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    monkeypatch.chdir(tmp_path)
    _use(monkeypatch, _FakeClient())
    _write(tmp_path / name, "")
    result = _invoke("art", "audit")
    assert result.exit_code == 2
    assert f"no npm, pypi, or {kind} lockfile" in _flat(result.stderr)


def test_the_test_data_of_a_go_module_is_left_out(tmp_path) -> None:
    _write(tmp_path / "go.mod", "module a.test/x\n\ngo 1.24\n")
    _write(tmp_path / "testdata" / "broken" / "go.mod", "nothing\n")
    found = inputs.collect([tmp_path], [], inputs.Options(formats=("go",), recursive=True))["go"]
    assert (len(found.results), found.errors) == (1, [])
    asked = inputs.collect([tmp_path / "testdata" / "broken"], [], inputs.Options(formats=("go",)))
    assert asked["go"].errors


def test_a_native_addon_is_no_dotnet_project(tmp_path) -> None:
    _write(tmp_path / "addon.vcxproj", "<Project />")
    assert not nuget.has_project(tmp_path)
    _write(tmp_path / "App.fsproj", "<Project />")
    assert nuget.has_project(tmp_path)

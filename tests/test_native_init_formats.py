"""`rvs art native init` in Cargo, .NET, and Composer projects, and their wrappers after it."""

import json
import os
import tomllib
from pathlib import Path
from xml.etree import ElementTree as ET

import pytest
from rvs import config as cfg_mod
from rvs import output
from rvs.artifacts import native_init
from rvs.artifacts.discovery import Discovery
from rvs.cli import app
from rvs.client import ApiError
from rvs.native import runner as native_runner
from rvs.native.adapters import adapter_for
from rvs.native.pin_edit import PinEditError
from rvs.native.pin_edit_formats import edit_cargo_config, edit_composer_json, edit_nuget_config
from rvs.subprocesses import ChildStatus
from test_native_init import _config, _mirror, _other_repository, _repository
from typer.testing import CliRunner


runner = CliRunner()
COMMENT = "# Ravenstash repository staging/repo: said by rvs."
KINDS = ("cargo", "nuget", "composer")


def _hosts(kind: str) -> tuple[str, str, str]:
    return (
        f"https://{kind}.example.test",
        f"https://push.{kind}.example.test",
        f"https://mirror.{kind}.example.test",
    )


CARGO = f"sparse+{_hosts('cargo')[0]}/in/ar_xyzabcde/"
CARGO_OTHER = f"sparse+{_hosts('cargo')[0]}/in/ar_bcdefghi/"
NUGET = f"{_hosts('nuget')[0]}/in/ar_xyzabcde/index.json"
NUGET_OTHER = f"{_hosts('nuget')[0]}/in/ar_bcdefghi/index.json"
COMPOSER = f"{_hosts('composer')[0]}/in/ar_xyzabcde"
COMPOSER_OTHER = f"{_hosts('composer')[0]}/in/ar_bcdefghi"
NUGET_ORG = "https://api.nuget.org/v3/index.json"


@pytest.fixture
def project(monkeypatch, tmp_path):
    folder = _config(monkeypatch, tmp_path)
    tables = []
    for kind in KINDS:
        read, push, mirror = _hosts(kind)
        tables.append(
            f'\n[profiles.staging.native_registries.{kind}]\nread_base_url = "{read}"\n'
            f'push_base_url = "{push}"\nmirror_base_url = "{mirror}"\n'
        )
    with cfg_mod.CONFIG_FILE.open("a", encoding="utf-8") as stream:
        stream.write("\n" + "".join(tables))
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: home))
    for name in ("CARGO_HOME", "COMPOSER", "COMPOSER_HOME"):
        monkeypatch.delenv(name, raising=False)
    yield folder
    output.set_json(False)


@pytest.fixture
def formats(monkeypatch):
    """The formats of every target; a test takes some away."""
    served = {"pypi", "npm", *KINDS}

    def fake_discover(target, profile, account, kind=None, selection_formats=()):
        if target in {None, "staging/repo", "in/ar_xyzabcde"}:
            found, path = _repository(), "in/ar_xyzabcde"
        elif target in {"staging/other", "in/ar_bcdefghi"}:
            found, path = _other_repository(), "in/ar_bcdefghi"
        else:
            return Discovery("staging", _mirror(), ("npm",), "o/npmjs")
        return Discovery("staging", found, tuple(sorted(served)), path)

    monkeypatch.setattr(native_init, "discover", fake_discover)
    monkeypatch.setattr(native_init, "_account_has", lambda *_: True)
    return served


def _init(*args: str, code: int = 0) -> str:
    result = runner.invoke(app, ["art", "native", "init", *args])
    assert result.exit_code == code, result.output
    return " ".join(result.output.split())


# Cargo ------------------------------------------------------------------------


def _cargo_project(project: Path) -> None:
    (project / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "1.0.0"\n')


def test_cargo_gets_a_configuration_of_the_project(project, formats):
    _cargo_project(project)
    said = _init("--target", "staging/repo", "--yes")
    text = (project / ".cargo" / "config.toml").read_text()
    assert text.startswith("# Ravenstash repository staging/repo: ")
    assert tomllib.loads(text) == {
        "registries": {"ravenstash": {"index": CARGO, "credential-provider": "cargo:token"}},
        "source": {"crates-io": {"replace-with": "ravenstash"}},
    }
    assert f"Commit {os.path.join('.cargo', 'config.toml')} so everyone" in said
    assert "already pinned" in _init("--yes")

    pin = adapter_for("cargo", None).pin_source([])
    assert pin is not None
    assert pin.address == CARGO


def test_cargo_moves_a_pin_and_keeps_everything_else(project, formats):
    _cargo_project(project)
    _init("--target", "staging/repo", "--yes")
    config = project / ".cargo" / "config.toml"
    config.write_text(
        "[build]\njobs = 4 # few\n\n" + config.read_text() + "\n[term]\nquiet = true\n"
    )
    said = _init("cargo", "--target", "staging/other", "--yes")
    assert "(now " in said
    text = config.read_text()
    assert text.startswith("[build]\njobs = 4 # few\n\n# Ravenstash repository staging/other: ")
    assert text.endswith("\n[term]\nquiet = true\n")
    assert text.count("# Ravenstash ") == 1
    data = tomllib.loads(text)
    assert data["registries"]["ravenstash"]["index"] == CARGO_OTHER


@pytest.mark.parametrize(
    ("crate", "shares"), [("crates/app", True), ("crates/old", False), ("dep", True)]
)
def test_cargo_pins_where_the_crate_has_its_lockfile(project, formats, monkeypatch, crate, shares):
    (project / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/old"]\n'
        '[package]\nname = "top"\n[dependencies]\ndep = { path = "dep" }\n'
    )
    for name in ("crates/app", "crates/old", "dep"):
        (project / name).mkdir(parents=True)
        (project / name / "Cargo.toml").write_text(f'[package]\nname = "{Path(name).name}"\n')
    monkeypatch.chdir(project / crate)
    _init("cargo", "--target", "staging/repo", "--yes")
    assert (project / ".cargo" / "config.toml").is_file() is shares
    assert (project / crate / ".cargo" / "config.toml").is_file() is not shares


def test_cargo_pins_the_workspace_and_not_its_member(project, formats, monkeypatch):
    (project / "Cargo.toml").write_text('[workspace]\nmembers = ["crates/*"]\n')
    member = project / "crates" / "one"
    member.mkdir(parents=True)
    _cargo_project(member)
    monkeypatch.chdir(member)
    _init("--target", "staging/repo", "--yes")
    assert (project / ".cargo" / "config.toml").is_file()
    assert not (member / ".cargo").exists()


def test_cargo_edits_the_older_file_name_when_it_is_there(project, formats):
    _cargo_project(project)
    (project / ".cargo").mkdir()
    (project / ".cargo" / "config").write_text("[build]\njobs = 4\n")
    _init("--target", "staging/repo", "--yes")
    assert not (project / ".cargo" / "config.toml").exists()
    assert "ravenstash" in (project / ".cargo" / "config").read_text()


def test_a_pin_in_the_home_of_cargo_is_not_one_of_the_project(project, formats, monkeypatch):
    _cargo_project(project)
    home = project.parent / ".cargo"
    home.mkdir()
    monkeypatch.setenv("CARGO_HOME", str(home))
    (home / "config.toml").write_text(edit_cargo_text("", url=CARGO_OTHER))
    assert adapter_for("cargo", None).pin_source([]) is None
    _init("--target", "staging/repo", "--yes")
    assert (project / ".cargo" / "config.toml").is_file()
    assert CARGO_OTHER in (home / "config.toml").read_text()


def test_a_home_of_cargo_in_the_project_has_the_pin_of_the_project(project, formats, monkeypatch):
    _cargo_project(project)
    monkeypatch.setenv("CARGO_HOME", str(project / ".cargo"))
    _init("--target", "staging/repo", "--yes")
    pin = adapter_for("cargo", None).pin_source([])
    assert pin is not None
    assert pin.address == CARGO
    assert "already pinned" in _init("--yes")


@pytest.mark.parametrize("nearer", ['directory = "vendor"', None])
def test_the_nearest_replacement_of_crates_io_counts(project, nearer, monkeypatch):
    (project / ".cargo").mkdir()
    (project / ".cargo" / "config.toml").write_text(edit_cargo_text("", url=CARGO))
    below = project / "app"
    (below / ".cargo").mkdir(parents=True)
    # The nearer file may also name a registry of the one above.
    name, table = ("vendored", f"[source.vendored]\n{nearer}\n") if nearer else ("ravenstash", "")
    (below / ".cargo" / "config.toml").write_text(
        f'[source.crates-io]\nreplace-with = "{name}"\n{table}'
    )
    monkeypatch.chdir(below)
    pin = adapter_for("cargo", None).pin_source([])
    assert (pin and pin.address) == (None if nearer else CARGO)


def test_cargo_leaves_the_pin_of_a_folder_above_to_the_others(project, formats, monkeypatch):
    _cargo_project(project)
    _init("--target", "staging/repo", "--yes")
    above = (project / ".cargo" / "config.toml").read_bytes()
    app = project / "app"
    app.mkdir()
    _cargo_project(app)
    monkeypatch.chdir(app)
    assert "already pinned" in _init("--yes")
    assert not (app / ".cargo").exists()
    _init("--target", "staging/other", "--yes")
    assert (project / ".cargo" / "config.toml").read_bytes() == above
    assert CARGO_OTHER in (app / ".cargo" / "config.toml").read_text()


def test_cargo_keeps_a_comment_behind_the_address():
    text = edit_cargo_text("", url=CARGO_OTHER).replace(
        f'"{CARGO_OTHER}"', f'"{CARGO_OTHER}" # ask Kim'
    )
    assert f'index = "{CARGO}" # ask Kim' in edit_cargo_text(text, url=CARGO, ours="ravenstash")


def edit_cargo_text(
    text: str, *, ours: str | None = None, url: str = CARGO, replace: bool = False
) -> str:
    return edit_cargo_config(
        Path("config.toml"), text, ours=ours, url=url, comment=COMMENT, replace_foreign=replace
    ).text


def test_cargo_replaces_vendored_crates_only_when_told():
    text = (
        '[source.crates-io]\nreplace-with = "vendored-sources"\n\n'
        '[source.vendored-sources]\ndirectory = "vendor"\n'
    )
    with pytest.raises(PinEditError, match=r"'vendored-sources'.*--replace"):
        edit_cargo_text(text)
    data = tomllib.loads(edit_cargo_text(text, replace=True))
    assert data["source"] == {
        "crates-io": {"replace-with": "ravenstash"},
        "vendored-sources": {"directory": "vendor"},
    }


def test_cargo_uses_the_registry_that_is_there():
    text = f'[registries.ravenstash]\nindex = "{CARGO}"\n'
    edited = edit_cargo_text(text)
    assert edited.startswith(text)
    assert tomllib.loads(edited)["registries"] == {"ravenstash": {"index": CARGO}}
    with pytest.raises(PinEditError, match="another address"):
        edit_cargo_text(text, url=CARGO_OTHER)


@pytest.mark.parametrize(
    "text",
    [
        f'registries = {{ ours = {{ index = "{CARGO}" }} }}\n',
        f'registries.ours.index = "{CARGO}"\n',
    ],
)
def test_cargo_leaves_a_form_it_cannot_edit(text):
    with pytest.raises(PinEditError, match="by hand"):
        edit_cargo_text(text, ours="ours", url=CARGO_OTHER)


def test_cargo_names_the_other_repositories_of_its_lockfile(project, formats):
    _cargo_project(project)
    (project / "Cargo.lock").write_text(
        'version = 4\n[[package]]\nname = "serde"\nversion = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'[[package]]\nname = "mine"\nversion = "1.0.0"\nsource = "{CARGO_OTHER}"\n'
    )
    before = (project / "Cargo.lock").read_text()
    said = _init("--target", "staging/repo", "--yes")
    assert "crates of in/ar_bcdefghi stay on their own registry" in said
    assert (project / "Cargo.lock").read_text() == before


# .NET -------------------------------------------------------------------------


def _dotnet_project(project: Path) -> None:
    (project / "Demo.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk" />\n')


def _sources(path: Path) -> list[str | None]:
    return [item.get("value") for item in ET.parse(path).iterfind("packageSources/add")]


def test_dotnet_gets_one_source(project, formats):
    _dotnet_project(project)
    _init("--target", "staging/repo", "--yes")
    config = project / "nuget.config"
    assert _sources(config) == [NUGET]
    root = ET.parse(config).getroot()
    assert root.find("packageSources/clear") is not None
    assert [item.get("value") for item in root.iterfind("auditSources/add")] == [NUGET_ORG]
    pin = adapter_for("dotnet", None).pin_source(["restore"])
    assert pin is not None
    assert pin.address == NUGET
    assert "already pinned" in _init("--yes")

    _init("dotnet", "--target", "staging/other", "--yes")
    assert _sources(config) == [NUGET_OTHER]
    text = config.read_text()
    assert text.count("<!-- Ravenstash ") == 1
    assert "repository staging/other" in text


def edit_nuget_text(text: str, *, ours: str | None = None, replace: bool = False) -> str:
    return edit_nuget_config(
        Path("nuget.config"), text, ours=ours, url=NUGET, comment=COMMENT, replace_foreign=replace
    ).text


def test_dotnet_replaces_nuget_org_and_asks_for_others():
    text = (
        '\ufeff<?xml version="1.0" encoding="utf-8"?>\r\n<configuration>\r\n'
        "  <!-- ours -->\r\n  <packageSources>\r\n    <clear />\r\n"
        '    <add key="nuget" value="https://api.nuget.org/v3/index.json" />\r\n'
        "  </packageSources>\r\n"
        '  <config><add key="signatureValidationMode" value="require" /></config>\r\n'
        "</configuration>\r\n"
    )
    edited = edit_nuget_text(text)
    assert edited.startswith("\ufeff<?xml")
    assert "<!-- ours -->" in edited
    assert "signatureValidationMode" in edited
    assert "\n" not in edited.replace("\r\n", "")
    assert f'value="{NUGET}"' in edited

    other = text.replace("api.nuget.org/v3", "user:secret@feed.example.org/v3")
    with pytest.raises(PinEditError, match=r"on feed\.example\.org\. Pass --replace") as caught:
        edit_nuget_text(other)
    assert "secret" not in str(caught.value)
    assert "feed.example.org" not in edit_nuget_text(other, replace=True)


def test_dotnet_adds_sources_to_a_file_without_them():
    edited = edit_nuget_text("<configuration>\n  <config />\n</configuration>\n")
    root = ET.fromstring(edited)
    assert [item.tag for item in root] == ["packageSources", "auditSources", "config"]


@pytest.mark.parametrize("section", ["packageSourceMapping", "packageSourceCredentials"])
def test_dotnet_keeps_settings_about_its_sources(section):
    with pytest.raises(PinEditError, match=section):
        edit_nuget_text(f"<configuration><{section} /></configuration>", replace=True)


@pytest.mark.parametrize("text", ["<configuration>", "<project />"])
def test_dotnet_leaves_a_file_it_cannot_read(text):
    with pytest.raises(PinEditError, match=r"nuget\.config is not"):
        edit_nuget_text(text)


def test_dotnet_names_the_sources_of_a_file_above(project, formats, monkeypatch):
    (project / "nuget.config").write_text(
        '<configuration><packageSources><add key="feed" value="https://feed.example.org/v3" />'
        "</packageSources></configuration>"
    )
    below = project / "src"
    below.mkdir()
    _dotnet_project(below)
    monkeypatch.chdir(below)
    assert "on feed.example.org. Pass --replace" in _init(
        "--target", "staging/repo", "--yes", code=1
    )
    assert not (below / "nuget.config").exists()
    _init("--target", "staging/repo", "--yes", "--replace")
    assert _sources(below / "nuget.config") == [NUGET]


def _nuget(*sources: str, clear: bool = True, more: str = "") -> str:
    adds = "".join(f'<add key="s{at}" value="{url}" />' for at, url in enumerate(sources))
    return (
        f"<configuration><packageSources>{'<clear />' if clear else ''}{adds}</packageSources>"
        f"{more}</configuration>\n"
    )


def test_dotnet_stops_at_a_file_that_clears_the_sources(project, formats, monkeypatch):
    (project / "nuget.config").write_text(_nuget(NUGET))
    below = project / "src"
    below.mkdir()
    _dotnet_project(below)
    monkeypatch.chdir(below)
    pin = adapter_for("dotnet", None).pin_source(["restore"])
    assert pin is not None
    assert "already pinned" in _init("--yes")

    (below / "nuget.config").write_text(_nuget(NUGET_ORG))
    assert adapter_for("dotnet", None).pin_source(["restore"]) is None
    _init("--target", "staging/other", "--yes")
    assert _sources(project / "nuget.config") == [NUGET]
    assert _sources(below / "nuget.config") == [NUGET_OTHER]


@pytest.mark.parametrize(
    ("text", "left"),
    [
        (_nuget(NUGET_ORG, NUGET), [NUGET]),
        (_nuget(NUGET, clear=False), [NUGET]),
        # Somebody chose these by hand.
        (_nuget("https://feed.example.org/v3", NUGET), ["https://feed.example.org/v3", NUGET]),
        (
            _nuget(NUGET_ORG, NUGET, more="<packageSourceMapping><clear /></packageSourceMapping>"),
            [NUGET_ORG, NUGET],
        ),
    ],
)
def test_dotnet_finishes_a_pin_that_is_not_alone(project, formats, text, left):
    config = project / "nuget.config"
    config.write_text(text)
    _init("dotnet", "--yes", "--target", "staging/repo")
    assert _sources(config) == left
    assert (config.read_text() == text) is (len(left) == 2)
    assert "already pinned" in _init("dotnet", "--yes")


def test_dotnet_switches_off_the_mapping_of_a_file_above(project, formats, monkeypatch):
    (project / "nuget.config").write_text(
        _nuget(
            NUGET_ORG,
            more='<packageSourceMapping><packageSource key="s0"><package pattern="*" />'
            "</packageSource></packageSourceMapping>",
        )
    )
    for name, text in (("new", None), ("old", _nuget(NUGET_ORG))):
        below = project / name
        below.mkdir()
        if text:
            (below / "nuget.config").write_text(text)
        monkeypatch.chdir(below)
        _init("dotnet", "--target", "staging/repo", "--yes")
        root = ET.parse(below / "nuget.config").getroot()
        assert root.find("packageSourceMapping/clear") is not None
        assert _sources(below / "nuget.config") == [NUGET]


def test_dotnet_keeps_a_comment_of_another_person():
    said = "<!-- Ravenstash token: ask Kim -->"
    text = f"<configuration>\n  {said}\n  <config />\n  <packageSources />\n</configuration>\n"
    assert said in edit_nuget_text(text)


@pytest.mark.parametrize("tool", ["cargo", "dotnet"])
def test_a_project_may_be_the_home_directory(project, formats, monkeypatch, tool):
    _cargo_project(project)
    monkeypatch.setattr(Path, "home", staticmethod(lambda: project))
    _init(tool, "--target", "staging/repo", "--yes")
    assert "already pinned" in _init(tool, "--yes")


@pytest.mark.parametrize("tool", ["dotnet", "composer"])
def test_the_target_of_another_server_does_not_hide_the_pin(project, formats, tool):
    foreign = "https://feeds.example.org/c/main"
    if tool == "dotnet":
        (project / "nuget.config").write_text(_nuget(f"{foreign}/index.json", NUGET))
    else:
        repositories = [{"type": "composer", "url": url} for url in (foreign, COMPOSER)]
        _composer_project(project, repositories=[*repositories, {"packagist.org": False}])
    assert "already pinned" in _init(tool, "--yes")


# Composer ---------------------------------------------------------------------


def _package(name: str, url: str, version: str = "1.0.0", *, public: bool = False) -> dict:
    package: dict = {"name": name, "version": version, "dist": {"type": "zip", "url": url}}
    if public:
        package["notification-url"] = "https://packagist.org/downloads/"
    return package


def _composer_project(project: Path, *packages: dict, **manifest: object) -> None:
    (project / "composer.json").write_text(json.dumps({"name": "a/b", **manifest}, indent=4) + "\n")
    if packages:
        (project / "composer.lock").write_text(
            json.dumps({"packages": list(packages), "packages-dev": []})
        )


def _fake_composer(monkeypatch, project: Path, *, version: str = "1.0.0", code: int = 0):
    runs: list[list[str]] = []

    def run_status(tool, argv, options, **_kwargs):
        runs.append([tool, *argv])
        assert options.announce is False
        url = json.loads((project / "composer.json").read_text())["repositories"][0]["url"]
        lock = {"packages": [_package("psr/log", f"{url}/dist/x.zip", version)], "packages-dev": []}
        (project / "composer.lock").write_text(json.dumps(lock))
        return ChildStatus(code)

    monkeypatch.setattr(native_runner, "run_status", run_status)
    return runs


def test_composer_gets_a_repository_and_new_addresses(project, formats, monkeypatch):
    zip_url = "https://api.github.com/repos/php-fig/log/zipball/abc"
    _composer_project(project, _package("psr/log", zip_url, public=True), require={"psr/log": "^1"})
    runs = _fake_composer(monkeypatch, project)
    said = _init("--target", "staging/repo", "--yes")
    data = json.loads((project / "composer.json").read_text())
    assert data == {
        "name": "a/b",
        "require": {"psr/log": "^1"},
        "repositories": [{"type": "composer", "url": COMPOSER}, {"packagist.org": False}],
    }
    assert runs == [
        ["composer", "update", "--lock", "--no-install", "--no-scripts", "--no-plugins"]
    ]
    assert "Commit composer.json, composer.lock" in said
    assert "already pinned" in _init("--yes")
    assert len(runs) == 1


def test_composer_reports_a_version_that_changed(project, formats, monkeypatch):
    _composer_project(project, _package("psr/log", "https://x.example/1.zip", public=True))
    _fake_composer(monkeypatch, project, version="1.0.1")
    assert "psr/log: 1.0.0 -> 1.0.1" in _init("--target", "staging/repo", "--yes")


def test_every_file_is_back_when_composer_fails(project, formats, monkeypatch):
    _cargo_project(project)
    _composer_project(project, _package("psr/log", "https://x.example/1.zip", public=True))
    before = {path: path.read_bytes() for path in project.iterdir()}
    _fake_composer(monkeypatch, project, code=2)
    assert "The project files are unchanged" in _init("--target", "staging/repo", "--yes", code=1)
    assert {path: path.read_bytes() for path in project.iterdir()} == before


def edit_composer(text: str, *, ours: str | None = None, replace: bool = False) -> str:
    return edit_composer_json(
        Path("composer.json"), text, ours=ours, url=COMPOSER, replace_foreign=replace
    ).text


def test_composer_keeps_the_format_of_the_file():
    text = '{\n  "name": "a/b",\n  "extra": {"x": [1,2]},\n  "description": "é \\u00e9"\n}\n'
    edited = edit_composer(text)
    assert edited.startswith(text.removesuffix("\n}\n") + ',\n  "repositories": [\n    {')
    assert edited.endswith("  ]\n}\n")
    for short in ("{}", '{"a":1}', '{ "a": {} }', '\r\n{\r\n\t"a": 1\r\n}'):
        assert json.loads(edit_composer(short))["repositories"][0]["url"] == COMPOSER


def test_composer_moves_a_pin_and_keeps_other_repositories():
    git = {"type": "vcs", "url": "https://git.example.org/x.git"}
    present = {"ours": {"type": "composer", "url": COMPOSER_OTHER, "canonical": True}, "git": git}
    data = json.loads(edit_composer(json.dumps({"repositories": present}), ours=COMPOSER_OTHER))
    assert data["repositories"] == {
        "ours": {"type": "composer", "url": COMPOSER, "canonical": True},
        "git": git,
        "packagist.org": False,
    }


def test_composer_replaces_another_registry_only_when_told():
    path = {"type": "path", "url": "../lib"}
    text = json.dumps(
        {
            "repositories": [
                {"type": "composer", "url": "https://satis.example.org"},
                path,
                {"packagist.org": False},
            ]
        }
    )
    with pytest.raises(PinEditError, match=r"with satis\.example\.org\. Pass --replace"):
        edit_composer(text)
    data = json.loads(edit_composer(text, replace=True))
    assert data["repositories"] == [
        {"type": "composer", "url": COMPOSER},
        path,
        {"packagist.org": False},
    ]


PACKAGIST = {"type": "composer", "url": "https://repo.packagist.org"}


@pytest.mark.parametrize("repositories", [[PACKAGIST], {"packagist": PACKAGIST}])
def test_composer_replaces_packagist_where_the_file_names_it(repositories):
    data = json.loads(edit_composer(json.dumps({"repositories": repositories})))
    found = data["repositories"]
    urls = [
        item["url"]
        for item in (found.values() if isinstance(found, dict) else found)
        if item and "url" in item
    ]
    assert urls == [COMPOSER]


@pytest.mark.parametrize("named", [True, False])
def test_composer_asks_before_it_replaces_a_mirror_of_packagist(named):
    mirror = {"type": "composer", "url": "https://mirror.example.org"}
    repositories = {"packagist.org": mirror} if named else [{"name": "packagist.org", **mirror}]
    text = json.dumps({"repositories": repositories})
    with pytest.raises(PinEditError, match=r"with mirror\.example\.org\. Pass --replace"):
        edit_composer(text)
    assert "mirror.example.org" not in edit_composer(text, replace=True)


def test_composer_switches_packagist_off_beside_a_pin(project, formats, monkeypatch):
    _composer_project(project, repositories=[{"type": "composer", "url": COMPOSER}])
    assert "switch packagist.org off" in _init("--yes", "--target", "staging/repo")
    data = json.loads((project / "composer.json").read_text())
    assert data["repositories"][-1] == {"packagist.org": False}
    assert "already pinned" in _init("--yes")


def test_composer_writes_the_checksum_of_the_lock_file_again(project, formats, monkeypatch):
    _composer_project(project, _package("psr/log", f"{COMPOSER}/dist/x.zip", public=True))
    runs = _fake_composer(monkeypatch, project)
    _init("--target", "staging/repo", "--yes")
    assert len(runs) == 1


@pytest.mark.parametrize("text", ["[]", "{", '{"repositories": 3}'])
def test_composer_leaves_a_file_it_cannot_read(text):
    with pytest.raises(PinEditError):
        edit_composer(text)


# Several formats --------------------------------------------------------------


@pytest.mark.parametrize("name", ["go", None])
def test_go_says_why_it_has_no_pin(project, formats, name):
    (project / "go.mod").write_text("module example.org/x\n")
    said = _init(*([name] if name else []), code=1)
    assert "Go has no project file that names a module proxy" in said
    assert "--format go" in said


@pytest.mark.parametrize("known", [True, False])
def test_a_format_without_a_target_does_not_stop_the_others(project, formats, monkeypatch, known):
    _cargo_project(project)
    _dotnet_project(project)
    formats.remove("cargo")
    monkeypatch.setattr(native_init, "_account_has", lambda *_: known)
    said = _init("--target", "staging/repo", "--yes")
    assert (project / "nuget.config").is_file()
    assert not (project / ".cargo").exists()
    assert ("cargo is not pinned" in said) is known
    assert "has no cargo format" in _init("cargo", "--target", "staging/repo", "--yes", code=1)


@pytest.mark.parametrize(("status", "code"), [(422, 0), (503, 1)])
def test_a_server_without_the_format_does_not_stop_the_others(
    project, formats, monkeypatch, status, code
):
    _cargo_project(project)
    _dotnet_project(project)
    choose = native_init.choose

    def refuse(state, **options):
        if state.kind == "cargo":
            raise ApiError(status, {"code": "Refused", "message": "Refused."})
        return choose(state, **options)

    monkeypatch.setattr(native_init, "choose", refuse)
    _init("--target", "staging/repo", "--yes", code=code)
    assert (project / "nuget.config").is_file() is (code == 0)


def test_only_a_format_without_a_target_is_an_error(project, formats):
    _cargo_project(project)
    formats.remove("cargo")
    assert "has no cargo format" in _init("--target", "staging/repo", "--yes", code=1)


def test_a_configuration_in_the_way_says_how_to_leave_the_tool_out(project, formats):
    _cargo_project(project)
    _dotnet_project(project)
    (project / "nuget.config").write_text(
        '<configuration><packageSources><add key="feed" value="https://feed.example.org/v3" />'
        "</packageSources></configuration>"
    )
    said = _init("--target", "staging/repo", "--yes", code=1)
    assert "To leave dotnet as it is, name the tools to pin" in said
    assert not (project / ".cargo").exists()


def test_a_broken_file_says_how_to_leave_the_tool_out(project, formats):
    _cargo_project(project)
    _composer_project(project)
    (project / "composer.lock").write_text("<<<<<<< ours\n")
    said = _init("--target", "staging/repo", "--yes", code=1)
    assert "To leave composer as it is, name the tools to pin" in said


@pytest.mark.parametrize("tool", ["cargo", "composer"])
def test_a_named_tool_needs_its_project(project, formats, tool):
    assert f"{tool} init" in _init(tool, "--target", "staging/repo", "--yes", code=1)


def test_json_says_what_was_written(project, formats):
    _cargo_project(project)
    result = runner.invoke(
        app, ["--json", "art", "native", "init", "--target", "staging/repo", "--yes"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["written"] == [os.path.join(".cargo", "config.toml")]
    assert data["formats"][0]["format"] == "cargo"
    assert data["formats"][0]["address"] == CARGO


LOCK = {
    "lockfileVersion": 3,
    "packages": {"node_modules/a": {"resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz"}},
}


@pytest.mark.parametrize(
    ("tool", "files"),
    [
        ("uv", {"pyproject.toml": '[project]\nname = "a"\nversion = "1"\n'}),
        (
            "npm",
            {
                "package.json": "{}\n",
                ".npmrc": "save-exact=true\n",
                "package-lock.json": json.dumps(LOCK, indent=2) + "\n",
            },
        ),
        ("cargo", {"Cargo.toml": "[package]\n", ".cargo/config.toml": "[build]\njobs = 4\n"}),
        ("dotnet", {"nuget.config": "<configuration>\n</configuration>\n"}),
        ("composer", {"composer.json": '{\n  "name": "a/b"\n}\n'}),
    ],
)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_every_file_keeps_its_line_endings(project, formats, tool, files, newline):
    for name, text in files.items():
        (project / name).parent.mkdir(exist_ok=True)
        (project / name).write_text(text, newline=newline)
    before = {name: (project / name).read_bytes() for name in files}
    _init(tool, "--target", "staging/repo", "--yes")
    after = {name: (project / name).read_bytes() for name in files}
    assert after != before
    for content in after.values():
        assert content.count(b"\n") == content.count(newline.encode())


def test_a_file_that_is_not_utf_8_is_left_alone(project, formats):
    text = '<?xml version="1.0" encoding="utf-16"?>\n<configuration />\n'
    (project / "nuget.config").write_bytes(text.encode("utf-16"))
    said = _init("dotnet", "--target", "staging/repo", "--yes", code=1)
    assert "nuget.config is not a UTF-8 file" in said
    assert (project / "nuget.config").read_bytes() == text.encode("utf-16")

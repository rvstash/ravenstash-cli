"""Cargo, NuGet, Go, and Composer: optional addresses, setup recipes, and commands."""

import json
import netrc
import tomllib
import xml.etree.ElementTree as ET
from dataclasses import replace
from unittest.mock import Mock

import pytest
import test_artifacts_commands as art
from rvs import config as cfg_mod
from rvs import output, tool_advisories
from rvs.artifacts.discovery import Discovery
from rvs.artifacts.formats import FORMATS, OPTIONAL_FORMATS, PACKAGE_FORMATS
from rvs.artifacts.native_config import render
from rvs.artifacts.targets import DEFAULT_OFFICIAL_SOURCES
from rvs.cli import app
from rvs.native import runner as native_runner
from rvs.native.adapters import adapter_for
from rvs.native.common import RegistryRoute, write_netrc
from rvs.native.pin import classify_address
from test_format_selection import (
    PERSONAL,
    FakeApi,
    isolate,
    official,
    repository,
    runner,
    selected,
    serve,
    text,
)


NEW = ("cargo", "nuget", "go", "composer")
TOOLS = {"cargo": "cargo", "nuget": "dotnet", "go": "go", "composer": "composer"}


def _addresses(kind: str, domain: str = "example.test") -> dict[str, str]:
    return {
        "read_base_url": f"https://{kind}.{domain}",
        "push_base_url": f"https://push.{kind}.{domain}",
        "mirror_base_url": f"https://mirror.{kind}.{domain}",
    }


def _meta(*optional: str) -> dict[str, dict[str, str | None]]:
    return {
        **{kind: dict(_addresses(kind)) for kind in ("pypi", "npm", "maven", *optional)},
        "oci": {"registry_base_url": "https://oci.example.test"},
    }


# ── addresses ─────────────────────────────────────────────────────────────────


def test_the_formats_are_known_and_only_the_new_ones_are_optional() -> None:
    assert FORMATS == ("pypi", "npm", "maven", *NEW, "oci")
    assert PACKAGE_FORMATS == ("pypi", "npm", "maven", *NEW)
    assert set(OPTIONAL_FORMATS) == set(NEW)
    assert set(DEFAULT_OFFICIAL_SOURCES) == set(PACKAGE_FORMATS)


def test_a_profile_saved_before_the_formats_loads_and_saves_unchanged(
    monkeypatch, tmp_path
) -> None:
    isolate(monkeypatch, tmp_path)
    cfg_mod.set_profile_metadata("alice", native_registries=_meta())
    saved = cfg_mod.CONFIG_FILE.read_text(encoding="utf-8")
    assert not any(f"registries.{kind}" in saved for kind in NEW)

    config = cfg_mod.load()
    cfg_mod.save(config)

    assert cfg_mod.CONFIG_FILE.read_text(encoding="utf-8") == saved
    registries = cfg_mod.load().active_profile("alice").native_registries
    assert all(registries.named(kind) is None for kind in cfg_mod.OPTIONAL_PACKAGE_FORMATS)
    # The address follows the rule that npm's confirms.
    assert registries.package("cargo").read_base_url == "https://cargo.example.test"
    assert registries.package("go").push_base_url == "https://push.go.example.test"


def test_addresses_the_server_names_are_stored_and_win(monkeypatch, tmp_path) -> None:
    isolate(monkeypatch, tmp_path)
    meta = _meta("cargo")
    meta["cargo"]["read_base_url"] = "https://crates.elsewhere.test"
    # A format that is announced but not open yet has null addresses.
    meta["nuget"] = {"read_base_url": None, "push_base_url": None, "mirror_base_url": None}
    parsed = cfg_mod.parse_native_registries(meta, profile_name="alice")
    cfg_mod.set_profile_metadata("alice", native_registries=meta)

    registries = cfg_mod.load().active_profile("alice").native_registries

    assert registries == parsed
    assert registries.package("cargo").read_base_url == "https://crates.elsewhere.test"
    assert registries.nuget is None


@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("https://{kind}-test-a1.example.test", "https://cargo-test-a1.example.test"),
        ("http://localhost:8788/native/{kind}", "http://localhost:8788/native/cargo"),
        ("https://push.{kind}.example.test", "https://push.cargo.example.test"),
    ],
)
def test_an_address_the_server_leaves_out_is_derived(template: str, expected: str) -> None:
    def endpoints(kind: str) -> cfg_mod.PackageRegistryEndpoints:
        url = template.format(kind=kind)
        return cfg_mod.PackageRegistryEndpoints(url, url, url)

    registries = cfg_mod.NativeRegistryEndpoints(
        pypi=endpoints("pypi"),
        npm=endpoints("npm"),
        maven=endpoints("maven"),
        oci_registry_base_url="https://oci.example.test",
    )
    assert registries.package("cargo").read_base_url == expected


def test_an_address_is_never_guessed_on_a_server_with_other_names() -> None:
    def endpoints(url: str) -> cfg_mod.PackageRegistryEndpoints:
        return cfg_mod.PackageRegistryEndpoints(url, url, url)

    for pypi, npm in (
        ("https://python.example.test", "https://javascript.example.test"),
        ("https://pypi.example.test", "https://javascript.example.test"),
    ):
        registries = cfg_mod.NativeRegistryEndpoints(
            pypi=endpoints(pypi),
            npm=endpoints(npm),
            maven=endpoints("https://java.example.test"),
            oci_registry_base_url="https://oci.example.test",
        )
        with pytest.raises(ValueError, match="no cargo address"):
            registries.package("cargo")


# ── selection and status ──────────────────────────────────────────────────────


def test_selecting_a_repository_selects_its_new_formats(monkeypatch, tmp_path) -> None:
    isolate(monkeypatch, tmp_path)
    serve(monkeypatch, FakeApi([PERSONAL], repo=repository(PERSONAL, "pypi", *NEW)))

    result = runner.invoke(app, ["art", "select", "engineering/packages"])

    assert result.exit_code == 0, result.output
    assert set(selected()) == {"pypi", *NEW}


def test_status_lists_a_new_format_only_when_the_account_has_a_target(
    monkeypatch, tmp_path
) -> None:
    isolate(monkeypatch, tmp_path)
    fake = serve(monkeypatch, FakeApi([PERSONAL], repo=repository(PERSONAL, "pypi", "go")))
    status = json.loads(runner.invoke(app, ["--json", "status"]).stdout)
    assert not set(NEW).intersection(status["values"]["targets"]["artifacts_by_format"])

    fake.remotes = [official(PERSONAL, "cargo", "crates-io")]
    status = json.loads(runner.invoke(app, ["--json", "status"]).stdout)
    assert "cargo" in status["values"]["targets"]["artifacts_by_format"]
    assert "go" not in status["values"]["targets"]["artifacts_by_format"]

    assert runner.invoke(app, ["art", "select", "engineering/packages"]).exit_code == 0
    status = json.loads(runner.invoke(app, ["--json", "status"]).stdout)
    output.set_json(False)
    assert {"cargo", "go"} <= set(status["values"]["targets"]["artifacts_by_format"])
    assert not {"nuget", "composer"}.intersection(
        status["values"]["targets"]["artifacts_by_format"]
    )


# ── endpoints and recipes ─────────────────────────────────────────────────────


@pytest.fixture
def found(monkeypatch) -> Discovery:
    profile = cfg_mod.ProfileConfig()
    monkeypatch.setattr(cfg_mod, "load", lambda: Mock(active_profile=lambda *_: profile))
    target = cfg_mod.ArtifactTarget(
        target_type="repository",
        account_ref="ac_23456789",
        stable_selector="in/ar_abcdefgh",
        display_selector="space/packages",
        repository_ref="ar_abcdefgh",
    )
    return Discovery("default", target, NEW, "in/ar_abcdefgh")


@pytest.mark.parametrize(
    ("kind", "read", "publish"),
    [
        ("cargo", "sparse+https://cargo.rvsta.sh/in/ar_abcdefgh/", "https://push.cargo.rvsta.sh"),
        ("nuget", "https://nuget.rvsta.sh/in/ar_abcdefgh/index.json", None),
        ("go", "https://go.rvsta.sh/in/ar_abcdefgh", None),
        ("composer", "https://composer.rvsta.sh/in/ar_abcdefgh", None),
    ],
)
def test_endpoints_have_the_form_each_tool_reads(found, kind, read, publish) -> None:
    base = publish or f"https://push.{kind}.rvsta.sh"
    assert found.endpoint(kind) == read
    assert found.endpoint(kind, "publish") == f"{base}/in/ar_abcdefgh"
    route = RegistryRoute(
        kind, f"https://{kind}.rvsta.sh", f"https://push.{kind}.rvsta.sh", "in/ar_abcdefgh", "t"
    )
    assert (route.read_url, route.publish_url) == (read, f"{base}/in/ar_abcdefgh")
    endpoints = cfg_mod.ProfileConfig().native_registries.package(kind)
    classified = classify_address(read, endpoints, kind)
    assert classified is not None
    assert classified.selector == "in/ar_abcdefgh"


@pytest.mark.parametrize("tool", TOOLS.values())
def test_recipes_name_the_target_and_hold_no_secret(found, tool: str) -> None:
    result = render(found, tool, None, None)
    whole = "\n".join(item["text"] for item in result["snippets"])

    assert result["access"] == "publish"
    assert "rvs art token mint" in whole
    assert "publish" in whole.split("rvs art endpoint", 1)[1] or "nuget push" in whole
    read = "\n".join(item["text"] for item in render(found, tool, None, "read")["snippets"])
    assert "--access read" in read
    assert not any(word in read for word in ("cargo publish", "nuget push", "package publish"))


def _file(found, tool: str, name: str) -> str:
    return next(
        item["text"]
        for item in render(found, tool, None, None)["snippets"]
        if item.get("filename") == name
    )


def test_recipe_files_parse(found) -> None:
    cargo = tomllib.loads(_file(found, "cargo", ".cargo/config.toml"))
    assert cargo["registries"]["ravenstash"]["index"] == found.endpoint("cargo")
    assert cargo["source"]["crates-io"]["replace-with"] == "ravenstash"
    nuget = ET.fromstring(_file(found, "dotnet", "nuget.config"))
    assert [item.tag for item in nuget.findall("packageSources/*")] == ["clear", "add"]
    assert nuget.find("packageSources/add").attrib["value"] == found.endpoint("nuget")
    composer = json.loads(_file(found, "composer", "composer.json"))
    assert composer["repositories"] == [
        {"type": "composer", "url": found.endpoint("composer")},
        {"packagist.org": False},
    ]


# ── commands ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("tool", sorted(set(TOOLS.values()) - {"cargo", "dotnet", "go"}))
def test_a_tool_without_an_adapter_stops_before_a_credential_exists(
    monkeypatch, tmp_path, tool: str
) -> None:
    isolate(monkeypatch, tmp_path)
    fake = serve(monkeypatch, FakeApi([PERSONAL]))
    monkeypatch.setattr(
        native_runner, "spawn_and_wait", lambda *_: pytest.fail(f"{tool} must not run")
    )

    result = runner.invoke(app, [tool, "build"])

    assert result.exit_code == 1
    assert f"`rvs {tool}` does not work yet" in text(result)
    assert fake.calls == []


def test_the_new_commands_are_not_listed_and_have_help() -> None:
    listed = {
        line.split()[1]
        for line in runner.invoke(app, ["--help"]).output.splitlines()
        if line.startswith("│ ") and len(line.split()) > 1
    }
    assert "mvn" in listed
    assert not set(TOOLS.values()).intersection(listed)
    for tool in TOOLS.values():
        assert adapter_for(tool).kind in NEW
        assert "--rvs-target" in runner.invoke(app, [tool, "--help"]).output
    assert "publish " not in runner.invoke(app, ["art", "package", "--help"]).output
    assert runner.invoke(app, ["art", "package", "publish", "--help"]).exit_code == 0


@pytest.mark.parametrize(
    ("tool", "printed", "old"),
    [
        ("cargo", "cargo 1.73.0 (9c4383fb5 2023-08-26)", True),
        ("cargo", "cargo 1.74.0 (ecb9851af 2023-10-18)", False),
        ("dotnet", "7.0.410", True),
        ("dotnet", "10.0.100", False),
        ("go", "go version go1.20.14 linux/amd64", True),
        ("go", "go version go1.25.4 linux/amd64", False),
        ("composer", "Composer 2.1.14 2021-11-30 10:51:43", True),
        ("composer", "Composer version 2.9.2 2025-11-19 21:57:25", False),
    ],
)
def test_advisories_read_the_versions_the_tools_print(
    monkeypatch, capsys, tool: str, printed: str, old: bool
) -> None:
    tool_advisories._advisory_message.cache_clear()
    tool_advisories._version_output.cache_clear()
    monkeypatch.setattr(tool_advisories, "_read_version", lambda command: printed)
    tool_advisories.warn_if_old(tool, [f"/bin/{tool}"])
    assert ("Detected" in capsys.readouterr().err) is old


# ── netrc for go ──────────────────────────────────────────────────────────────


def test_netrc_has_the_port_for_go_and_no_quotes_it_would_read(tmp_path) -> None:
    original = tmp_path / "original"
    original.write_text(
        'machine other.test login me password "with space"\nmachine plain.test login a password b\n',
        encoding="utf-8",
    )
    env = {"NETRC": str(original)}

    write_netrc(env, ["http://localhost:8788/native/go/in/ar_x"], "secret", tmp_path, ports=True)

    written = (tmp_path / "netrc").read_text(encoding="utf-8")
    assert "machine localhost login __token__ password secret\n" in written
    assert "machine localhost:8788 login __token__ password secret\n" in written
    assert "machine plain.test login a password b\n" in written
    parsed = netrc.netrc(env["NETRC"])
    assert parsed.authenticators("other.test") == ("me", "", "with space")


# ── package commands ──────────────────────────────────────────────────────────


def _package(monkeypatch, tmp_path, argv: list[str], *formats: str, responses=(), **kwargs):
    art._isolate_config(monkeypatch, tmp_path, art._SELECTED_REPOSITORY_CONFIG)
    entry = art._repository_entry(formats=art._formats(*formats))
    fake = art._FakeApiClient([entry, *responses])
    art._use_fake_client(monkeypatch, fake)
    result = runner.invoke(art.artifacts_cmd.app, ["package", *argv], **kwargs)
    return result, fake


@pytest.mark.parametrize(
    ("kind", "command", "message"),
    [
        ("cargo", "yank", "Yanked demo@1.0.0"),
        ("cargo", "unyank", "Unyanked demo@1.0.0"),
        ("nuget", "yank", "Unlisted demo@1.0.0"),
        ("nuget", "unyank", "Listed demo@1.0.0"),
    ],
)
def test_yank_works_for_the_formats_that_have_it(
    monkeypatch, tmp_path, kind: str, command: str, message: str
) -> None:
    # The one format of the repository that can be yanked needs no --format.
    result, fake = _package(
        monkeypatch, tmp_path, [command, "demo", "1.0.0"], kind, "npm", responses=[{}]
    )
    assert result.exit_code == 0, result.output
    assert message in text(result)
    method, path, body = fake.calls[-1]
    assert (method, path) == (
        "PATCH",
        f"/v0/artifacts/repositories/ar_xyzabcde/formats/{kind}/package/version",
    )
    assert body["json"] == {"yanked": command == "yank"}


@pytest.mark.parametrize(
    ("argv", "formats", "message"),
    [
        (["yank", "a", "1", "--reason", "x"], ("cargo",), "--reason is supported only for pypi"),
        (["yank", "a", "1", "--target", "test-account/repo"], ("pypi", "cargo"), "--format"),
        (["yank", "a", "1", "--format", "go"], (), "`retract` line"),
        (["yank", "a", "1"], ("composer",), "sets `abandoned`"),
        (["deprecate", "a", "1", "-m", "x", "--format", "go"], (), "`// Deprecated:` comment"),
        (["tag", "list", "a", "--format", "composer"], (), "sets `abandoned`"),
    ],
)
def test_a_lifecycle_change_a_format_lacks_says_what_to_do(
    monkeypatch, tmp_path, argv, formats, message: str
) -> None:
    result, fake = _package(monkeypatch, tmp_path, argv, *formats)
    assert result.exit_code == 1
    assert message in text(result)
    assert all(method == "GET" for method, _path, _params in fake.calls)


@pytest.mark.parametrize(
    ("kind", "warning"),
    [("go", "names this version in its go.mod"), ("composer", "every lock file"), ("cargo", None)],
)
def test_deleting_a_version_warns_where_builds_break(
    monkeypatch, tmp_path, kind: str, warning: str | None
) -> None:
    result, _fake = _package(
        monkeypatch, tmp_path, ["delete-version", "demo", "1.0.0"], kind, input="n\n"
    )
    assert result.exit_code == 1
    assert "to trash?" in text(result)
    if warning is None:
        assert "will fail" not in text(result) and "A build fails" not in text(result)
    else:
        assert warning in text(result)


def test_declared_lifecycle_shows_what_the_author_says() -> None:
    declared = art.artifacts_cmd._declared_lifecycle
    assert declared(None) == {}
    assert declared({"retracted": True, "retract_rationale": "broken", "deprecated": "use b"}) == {
        "Retracted": "yes",
        "Retraction reason": "broken",
        "Module deprecated": "use b",
    }
    assert declared({"abandoned": "acme/new"}) == {"Abandoned": "yes, use acme/new"}
    assert declared({"abandoned": False}) == {"Abandoned": "no"}


def test_a_profile_without_an_address_explains_it(monkeypatch, found) -> None:
    other = cfg_mod.PackageRegistryEndpoints(*(["https://python.example.test"] * 3))
    registries = replace(cfg_mod.ProfileConfig().native_registries, pypi=other)
    monkeypatch.setattr(
        cfg_mod, "load", lambda: Mock(active_profile=lambda *_: Mock(native_registries=registries))
    )
    with pytest.raises(ValueError, match="no go address"):
        found.endpoint("go")

"""`rvs dotnet`: what NuGet gets for one run, and what a person is asked before a change."""

import re
import subprocess
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from rvs.cli import app
from rvs.native import dotnet as dotnet_module
from rvs.native import runner as native_runner
from rvs.native import sources
from rvs.native.common import RegistryRoute
from rvs.native.dotnet import Dotnet
from rvs.runtime import tools
from rvs.subprocesses import ChildStatus
from test_format_selection import isolate, runner


READ = "https://nuget.example.test"
PUBLISH = "https://push.nuget.example.test"
INDEX = f"{READ}/in/ar_abcdefgh/index.json"
TOKEN = "rvs_slt" + "A" * 43
NUGET_ORG = "https://api.nuget.org/v3/index.json"
CREDENTIAL = f"Username=__token__;Password={TOKEN}"


def _route(read: str = READ, push: str | None = PUBLISH) -> RegistryRoute:
    return RegistryRoute("nuget", read, push, "in/ar_abcdefgh", TOKEN)


class Run:
    """One command after the adapter has changed it."""

    def __init__(
        self,
        tmp_path: Path,
        *argv: str,
        route: RegistryRoute | None = None,
        isolate: bool = False,
        **environment: str,
    ) -> None:
        self.env = {"DOTNET_CLI_HOME": str(tmp_path / "home"), **environment}
        self.temp_dir = tmp_path / "run"
        self.temp_dir.mkdir()
        self.command = ["/bin/dotnet", *argv]
        Dotnet().inject(
            self.command, 1, self.env, route or _route(), self.temp_dir, isolate=isolate
        )
        self.file = self.temp_dir / "nuget.config"
        self.argv = [arg.replace(str(self.file), "FILE") for arg in self.command[1:]]
        self.configuration = ET.parse(self.file).getroot()
        [self.source] = self.section("packageSources")

    @property
    def credentials(self) -> dict[str, str]:
        """The credentials in the environment, by the name of the source that gets them."""
        prefix = "NuGetPackageSourceCredentials_"
        return {
            key.removeprefix(prefix): value
            for key, value in self.env.items()
            if key.startswith(prefix)
        }

    def section(self, name: str) -> dict[str, str]:
        """The settings of a section, by key."""
        return {
            item.attrib["key"]: item.attrib["value"]
            for item in self.configuration.findall(f"{name}/add")
        }


@pytest.fixture(autouse=True)
def project(monkeypatch, tmp_path) -> Path:
    folder = tmp_path / "work" / "project"
    folder.mkdir(parents=True)
    monkeypatch.chdir(folder)
    # The machine that runs the tests may have a configuration for everybody.
    monkeypatch.setattr(dotnet_module.sys, "platform", "linux")
    return folder


def _configure(folder: Path, sections: str, name: str = "nuget.config") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(
        f'<?xml version="1.0"?>\n<configuration>{sections}</configuration>', encoding="utf-8"
    )
    return folder / name


def _sources(**items: str) -> str:
    added = "".join(f'<add key="{key}" value="{value}" />' for key, value in items.items())
    return f"<packageSources>{added}</packageSources>"


def _package(path: Path, package_id: str = "Acme.Core", version: str = "1.2.3") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            f"{package_id}.nuspec",
            '<package xmlns="http://schemas.microsoft.com/packaging/2013/05/nuspec.xsd"><metadata>'
            f"<id>{package_id}</id><version>{version}</version></metadata></package>",
        )
    return path


def _said(capsys) -> str:
    return " ".join(capsys.readouterr().err.split())


# ── what NuGet gets ───────────────────────────────────────────────────────────


def test_the_target_is_the_only_source(tmp_path) -> None:
    run = Run(tmp_path, "build", "-c", "Release")

    assert run.argv == ["build", "-c", "Release", "-p:RestoreConfigFile=FILE"]
    assert run.section("packageSources") == {run.source: INDEX}
    # Nothing can name it beforehand, so no other source gets the credential.
    assert re.fullmatch(r"ravenstash_[0-9a-f]{8}", run.source)
    assert run.credentials == {run.source: CREDENTIAL}
    for section in ("packageSources", "disabledPackageSources", "packageSourceMapping"):
        assert run.configuration.findall(f"{section}/clear")
    # The target has no list of vulnerable packages.
    assert run.section("auditSources") == {"nuget.org": NUGET_ORG}
    assert run.env["RestoreConfigFile"] == str(run.file)
    assert "NUGET_API_KEY" not in run.env
    # Another person of this computer can read the arguments, and a crash may leave the file.
    assert TOKEN not in " ".join(run.command) + run.file.read_text(encoding="utf-8")


def test_plain_http_has_to_be_allowed(tmp_path) -> None:
    run = Run(tmp_path, "restore", route=_route("http://localhost:8788/native/nuget"))
    [source] = run.configuration.findall("packageSources/add")
    assert source.attrib["allowInsecureConnections"] == "true"


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        # What only reads RestoreConfigFile keeps its arguments.
        ("add package Serilog -v 4.0.0", "add package Serilog -v 4.0.0"),
        ("list app.csproj package", "list app.csproj package"),
        # A property of the command counts more than one of the project, and the last one most.
        ("run -- --source x", "run -p:RestoreConfigFile=FILE -- --source x"),
        ("test /p:RestoreConfigFile=x", "test /p:RestoreConfigFile=x -p:RestoreConfigFile=FILE"),
        ("msbuild -t:Restore", "msbuild -t:Restore -p:RestoreConfigFile=FILE"),
        ("app.cs one", "app.cs one -p:RestoreConfigFile=FILE"),
        # The others have an option.
        (
            "list app.csproj package --outdated",
            "list app.csproj package --configfile FILE --outdated",
        ),
        ("package list --vulnerable --config x", "package list --configfile FILE --vulnerable"),
        ("package search log --take 1", "package search --configfile FILE log --take 1"),
        ("tool install -g dotnet-ef", "tool install --configfile FILE -g dotnet-ef"),
        ("-d tool restore --configfile=x", "-d tool restore --configfile FILE"),
        ("workload update", "workload update --configfile FILE"),
        ("tool exec dotnetsay hi", "tool exec --configfile FILE dotnetsay hi"),
        # Another source of the command line would take the place of the target.
        ("restore -s https://a.test --no-cache", "restore --no-cache -p:RestoreConfigFile=FILE"),
        ("build --source https://a.test", "build -p:RestoreConfigFile=FILE"),
        ("package add Serilog --source=https://a.test", "package add Serilog"),
        ("workload install maui -s https://a.test", "workload install --configfile FILE maui"),
        ("restore -s:https://a.test -v:q", "restore -v:q -p:RestoreConfigFile=FILE"),
        ("tool install a --source:https://a.test", "tool install --configfile FILE a"),
        ("tool update a --configfile:x", "tool update --configfile FILE a"),
        ("build -s:x --source:y", "build -s:x -p:RestoreConfigFile=FILE"),
        # `dnx` reads its options also behind the name of the tool, up to `--`.
        (
            "dnx dotnetsay --source x --configfile y -- --source z",
            "dnx --configfile FILE dotnetsay -- --source z",
        ),
        # These have no such options, and give them to the program, the tests, or the template.
        (
            "run import --source data.csv --configfile settings.json",
            "run import --source data.csv --configfile settings.json -p:RestoreConfigFile=FILE",
        ),
        (
            "app.cs --source data.csv -s x",
            "app.cs --source data.csv -s x -p:RestoreConfigFile=FILE",
        ),
        ("test --source x", "test --source x -p:RestoreConfigFile=FILE"),
        ("new acme-app --source x", "new acme-app --source x"),
        # `-s` is `--settings` here.
        ("test -s ci.runsettings", "test -s ci.runsettings -p:RestoreConfigFile=FILE"),
    ],
)
def test_where_the_options_go(tmp_path, argv: str, expected: str) -> None:
    assert Run(tmp_path, *argv.split()).argv == expected.split()


def test_a_source_that_is_left_out_is_named(tmp_path, project, capsys) -> None:
    _configure(
        project,
        _sources(**{"nuget.org": NUGET_ORG, "Our feed": "https://feed.test/v3/index.json"})
        + '<disabledPackageSources><add key="old" value="true" /></disabledPackageSources>',
    )
    _configure(tmp_path / "work", _sources(old="https://old.test", mine=INDEX), "NuGet.Config")

    Run(tmp_path, "restore", "--source", "x")

    said = _said(capsys)
    assert "`--source` has no effect" in said
    assert "Left out: Our feed." in said


def test_the_other_settings_of_the_person_stay(tmp_path, project) -> None:
    home = tmp_path / "home" / ".nuget"
    _configure(
        home / "NuGet",
        _sources(**{"nuget.org": NUGET_ORG})
        + '<config><add key="http_proxy" value="http://proxy.test" />'
        '<add key="globalPackagesFolder" value="packages" /></config>'
        '<packageRestore><add key="enabled" value="True" /></packageRestore>',
        "NuGet.Config",
    )
    _configure(
        home / "config",
        '<config><add key="http_proxy" value="http://a.test" /><add key="x" value="1" /></config>',
        "team.Config",
    )
    _configure(
        project.parent,
        '<config><add key="GLOBALPACKAGESFOLDER" value="../cache" /></config>'
        "<fallbackPackageFolders><clear />"
        '<add key="a" value="offline" /><add key="b" value="%SHARED%/x" /></fallbackPackageFolders>'
        '<trustedSigners><author name="Acme"><certificate /></author></trustedSigners>',
    )

    run = Run(tmp_path, "restore")

    assert run.section("config") == {
        "x": "1",
        "http_proxy": "http://proxy.test",
        # The nearest file wins, and its paths start at its own directory.
        "GLOBALPACKAGESFOLDER": str(project.parent / "../cache"),
    }
    assert run.section("packageRestore") == {"enabled": "True"}
    assert run.section("fallbackPackageFolders") == {
        "a": str(project.parent / "offline"),
        "b": "%SHARED%/x",
    }
    assert run.configuration.find("trustedSigners/author/certificate") is not None
    assert run.section("auditSources") == {"nuget.org": NUGET_ORG}


def test_an_audit_keeps_its_own_sources_and_their_credentials(tmp_path, project) -> None:
    _configure(
        project,
        _sources(feed="https://feed.test")
        + '<auditSources><clear /><add key="Our audit" value="https://audit.test" />'
        '<add key="ravenstash" value="https://other.test" /></auditSources>'
        '<packageSourceCredentials><Our_x0020_audit><add key="Username" value="me" />'
        '</Our_x0020_audit><feed><add key="Username" value="x" /></feed></packageSourceCredentials>',
    )

    run = Run(tmp_path, "restore")

    assert run.section("auditSources") == {
        "Our audit": "https://audit.test",
        "ravenstash": "https://other.test",
    }
    assert [item.tag for item in run.configuration.findall("packageSourceCredentials/*")] == [
        "Our_x0020_audit"
    ]
    # The credential goes by the name.
    assert set(run.credentials) == {run.source}


def test_the_sources_of_the_person_get_the_credential_of_the_target_only(tmp_path, project) -> None:
    # NuGet takes the SDK of a project from them, whatever `RestoreConfigFile` says.
    _configure(
        project,
        _sources(
            **{"Our feed": INDEX, "ravenstash": "https://other.test", "Two": INDEX, "a=b": INDEX}
        )
        + '<auditSources><add key="two" value="https://audit.test" /></auditSources>',
    )
    run = Run(tmp_path, "restore")
    assert run.credentials == {run.source: CREDENTIAL, "Our feed": CREDENTIAL}

    folder = tmp_path / "second"
    folder.mkdir()
    isolated = Run(folder, "restore", isolate=True)
    assert set(isolated.credentials) == {isolated.source}


def test_nuget_org_is_not_asked_where_it_was_no_source(tmp_path, project) -> None:
    _configure(project, "<packageSources><clear /></packageSources>" + _sources(a="https://a.test"))
    assert Run(tmp_path, "restore").section("auditSources") == {}


def test_a_named_configuration_is_the_only_one(tmp_path, project) -> None:
    _configure(project, '<config><add key="a" value="project" /></config>')
    _configure(project, '<config><add key="b" value="named" /></config>', "other.config")

    run = Run(tmp_path, "restore", "--configfile", "other.config")
    assert "--configfile" not in run.argv
    assert run.section("config") == {"b": "named"}

    folder = tmp_path / "second"
    folder.mkdir()
    named = str(project / "other.config")
    assert Run(folder, "build", RestoreConfigFile=named).section("config") == {"b": "named"}

    folder = tmp_path / "third"
    folder.mkdir()
    run = Run(folder, "build", "--property:Z=1;restoreconfigfile=other.config;Y=2")
    assert run.section("config") == {"b": "named"}

    folder = tmp_path / "fourth"
    folder.mkdir()
    assert Run(folder, "restore", "--configfile:other.config").section("config") == {"b": "named"}


def test_a_file_of_the_program_is_not_the_configuration(tmp_path, project, capsys) -> None:
    (project / "settings.json").write_text("{}", encoding="utf-8")
    run = Run(tmp_path, "run", "import", "--source", "x", "--configfile", "settings.json")
    assert run.section("config") == {}
    assert _said(capsys) == ""


def test_an_isolated_run_reads_no_configuration(tmp_path, project, capsys) -> None:
    _configure(project, "not even XML <")
    run = Run(tmp_path, "restore", isolate=True)
    assert [section.tag for section in run.configuration if len(section)] == [
        "packageSources",
        "disabledPackageSources",
        "packageSourceMapping",
        "auditSources",
    ]
    assert _said(capsys) == ""


def test_a_configuration_that_is_no_xml_stops_the_run(tmp_path, project, capsys) -> None:
    file = _configure(project, "<config>")
    with pytest.raises(SystemExit):
        Run(tmp_path, "restore")
    said = "".join(_said(capsys).split()).lower()
    # Where letter case does not matter, the file is found by another of its names.
    assert f"{file}isnotvalidxml".lower() in said


@pytest.mark.parametrize(
    ("argv", "folder"),
    [
        (["restore"], "."),
        (["build", "src/app/app.csproj"], "src/app"),
        (["build", "src/app"], "src/app"),
        (["run", "--project", "src/app"], "src/app"),
        (["add", "src/app/app.csproj", "package", "x"], "src/app"),
        (["restore", "src/all.slnx"], "src"),
        # The name of a template, not the directory.
        (["new", "src"], "."),
        (["run", "--", "src/app"], "."),
        # The program gets this word.
        (["run", "src/app"], "."),
        (["app.cs", "src/app"], "."),
        (["build", "missing.csproj"], "."),
    ],
)
def test_the_configuration_starts_at_the_project(project, argv: list[str], folder: str) -> None:
    (project / "src" / "app").mkdir(parents=True)
    (project / "src" / "app" / "app.csproj").write_text("<Project />", encoding="utf-8")
    (project / "src" / "all.slnx").write_text("<Solution />", encoding="utf-8")
    assert Dotnet().project_dir(argv).resolve() == (project / folder).resolve()


# ── push and delete ───────────────────────────────────────────────────────────


def test_a_push_has_its_own_address_and_directory(tmp_path, project) -> None:
    _configure(project, '<config><add key="http_proxy" value="http://proxy.test" /></config>')
    one, two = _package(project / "out" / "a.nupkg"), _package(project / "out" / "b.nupkg")
    argv = "nuget push out/*.nupkg --source x -k secret --timeout 60 --skip-duplicate".split()

    run = Run(tmp_path, *argv)

    assert run.argv == [
        *("nuget", "push", "--source", run.source, str(one), str(two)),
        *("--timeout", "60", "--skip-duplicate"),
    ]
    assert run.section("packageSources") == {run.source: f"{PUBLISH}/in/ar_abcdefgh"}
    assert run.section("config") == {"http_proxy": "http://proxy.test"}
    # NuGet 7.6 reads the key, and an older one takes the credential of the source.
    assert run.env["NUGET_API_KEY"] == TOKEN
    assert run.credentials == {run.source: CREDENTIAL}
    # NuGet finds the file there, and nothing else has a way to name it for every version.
    assert Dotnet().run_directory(argv, run.temp_dir) == run.temp_dir
    assert Dotnet().run_directory(["restore"], run.temp_dir) is None


def test_a_push_starts_in_the_directory_of_its_configuration(
    monkeypatch, tmp_path, project
) -> None:
    isolate(monkeypatch, tmp_path)
    file = _package(project / "a.nupkg")
    route = Mock(return_value=_route())
    monkeypatch.setattr(native_runner, "_resolve_route", route)
    monkeypatch.setattr(tools, "require", lambda name, *, install_kind: f"/bin/{name}")
    calls: list[tuple[list[str], bool]] = []

    def spawn(cmd: list[str], env: dict[str, str], *, directory: Path | None) -> ChildStatus:
        assert directory is not None
        calls.append((cmd, env["RestoreConfigFile"] == str(directory / "nuget.config")))
        return ChildStatus(exit_code=0)

    monkeypatch.setattr(native_runner, "spawn_and_wait", spawn)
    argv = ["dotnet", "--rvs-target", "in/ar_abcdefgh", "nuget", "push", "a.nupkg"]
    result = runner.invoke(app, argv)

    assert result.exit_code == 0, result.output
    [(command, named)] = calls
    source = command.pop(4)
    assert source.startswith("ravenstash_")
    assert (command, named) == (["/bin/dotnet", "nuget", "push", "--source", str(file)], True)
    [item] = route.call_args.kwargs["artifacts"]
    assert item.identity == "NuGet Acme.Core 1.2.3"


def test_a_delete_is_not_asked_about_twice(tmp_path) -> None:
    run = Run(tmp_path, "nuget", "delete", "Acme.Core", "1.2.3", "--api-key=secret")
    assert run.argv == [
        *("nuget", "delete", "--source", run.source, "--non-interactive"),
        *("Acme.Core", "1.2.3"),
    ]
    assert Run(_folder(tmp_path), *run.argv).argv.count("--non-interactive") == 1


def _folder(tmp_path: Path) -> Path:
    (tmp_path / "again").mkdir()
    return tmp_path / "again"


@pytest.mark.parametrize("command", ["push", "delete"])
def test_a_mirror_takes_no_change(tmp_path, capsys, command: str) -> None:
    with pytest.raises(SystemExit):
        Run(tmp_path, "nuget", command, "a", route=_route(push=None))
    assert "read-only" in _said(capsys)


def test_templates_are_installed_from_a_name_or_a_file(tmp_path, project) -> None:
    (project / "templates").mkdir()
    argv = ["new", "install", "Acme.Templates", "./templates"]
    run = Run(tmp_path, *argv)
    assert run.argv == ["new", "install", "Acme.Templates", str(project / "templates")]
    assert Dotnet().run_directory(argv, run.temp_dir) == run.temp_dir


def test_the_question_before_a_push_names_each_package(project) -> None:
    _package(project / "a b[1]" / "one.nupkg")
    _package(project / "a b[1]" / "deep" / "two.nupkg", "Acme.Two", "2.0.0-rc.1")
    (project / "a b[1]" / "one.snupkg").write_bytes(b"")
    (project / "bad.nupkg").write_bytes(b"no package")

    def items(*arguments: str) -> list[tuple[str, str]]:
        found = Dotnet().publish_items(["nuget", "push", *arguments])
        assert all(item.file_count == 1 for item in found)
        return [(item.identity, Path(item.details[0]).name) for item in found]

    assert items("a b[1]/one.nupkg", "-k", "bad.nupkg") == [("NuGet Acme.Core 1.2.3", "one.nupkg")]
    # NuGet reads `*` without an ending as packages, and `**` as every directory below.
    assert items("a b[1]/*") == [("NuGet Acme.Core 1.2.3", "one.nupkg")]
    assert items("a b[1]/**/*.nupkg") == [
        ("NuGet Acme.Two 2.0.0-rc.1", "two.nupkg"),
        ("NuGet Acme.Core 1.2.3", "one.nupkg"),
    ]
    assert items("a b[1]/*.snupkg") == [("NuGet (ID and version unavailable)", "one.snupkg")]
    assert items("bad.nupkg") == [("NuGet (ID and version unavailable)", "bad.nupkg")]


def test_a_push_without_a_package_stops_before_a_credential(capsys) -> None:
    with pytest.raises(SystemExit):
        Dotnet().preflight(["nuget", "push", "out/*.nupkg"], ["/bin/dotnet"])
    assert "no package to push" in _said(capsys)


@pytest.mark.parametrize(
    ("options", "environment", "stops"),
    [
        ("--symbol-source https://symbols.test", {}, True),
        ("--symbol-source=https://symbols.test --skip-duplicate", {}, True),
        ("-ss:https://symbols.test", {}, True),
        ("-ss https://symbols.test -sk secret", {}, False),
        # NuGet takes these as no key at all, and an argument that is empty as a key.
        ("-ss https://symbols.test --symbol-api-key=", {}, True),
        ("-ss https://symbols.test -sk:", {}, True),
        ("-ss https://symbols.test -sk=a=", {}, False),
        ("-ss https://symbols.test --symbol-api-key EMPTY", {}, False),
        ("-ss https://symbols.test", {"NUGET_SYMBOL_API_KEY": "secret"}, False),
        ("--skip-duplicate", {}, False),
    ],
)
def test_a_symbol_server_never_gets_the_key_of_the_target(
    monkeypatch, project, capsys, options: str, environment: dict[str, str], stops: bool
) -> None:
    # Without a key for it, NuGet sends the one of the package.
    _package(project / "a.nupkg")
    monkeypatch.delenv("NUGET_SYMBOL_API_KEY", raising=False)
    for name, value in environment.items():
        monkeypatch.setenv(name, value)
    argv = ["nuget", "push", "a.nupkg", *("" if o == "EMPTY" else o for o in options.split())]
    if stops:
        with pytest.raises(SystemExit):
            Dotnet().preflight(argv, ["/bin/dotnet"])
        assert "`--symbol-source` is another server" in _said(capsys)
    else:
        Dotnet().preflight(argv, ["/bin/dotnet"])


@pytest.mark.parametrize(
    ("printed", "size", "stops"),
    [
        ("NuGet Command Line\n6.11.2.1", 16 * 1024 * 1024 + 1, True),
        ("NuGet Command Line\n7.9.1-rc.30504", 16 * 1024 * 1024 + 1, False),
        ("7.6.0.0", 16 * 1024 * 1024 + 1, False),
        ("nothing", 16 * 1024 * 1024 + 1, True),
        # Not even asked.
        (None, 16 * 1024 * 1024, False),
    ],
)
def test_an_older_nuget_cannot_push_a_large_package(
    monkeypatch, project, capsys, printed: str | None, size: int, stops: bool
) -> None:
    with (project / "large.nupkg").open("wb") as file:
        file.truncate(size)

    def version(command: list[str], **_options) -> SimpleNamespace:
        assert printed is not None, "a small package needs no question"
        assert command == ["/bin/dotnet", "nuget", "--version"]
        return SimpleNamespace(stdout=printed)

    monkeypatch.setattr(subprocess, "run", version)
    argv = ["nuget", "push", "large.nupkg"]
    if stops:
        with pytest.raises(SystemExit):
            Dotnet().preflight(argv, ["/bin/dotnet"])
        assert "large.nupkg is larger than 16 MiB" in _said(capsys)
    else:
        Dotnet().preflight(argv, ["/bin/dotnet"])


# ── commands ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "needed"),
    [
        ("", False),
        ("--info", False),
        ("--fx-version 8.0.0 app.dll", False),
        ("app.dll restore", False),
        ("build --help", False),
        ("tool install -h", False),
        ("clean", False),
        ("sln add app.csproj", False),
        ("add app.csproj reference lib.csproj", False),
        ("remove package Serilog", False),
        ("list", False),
        ("new", False),
        ("new list", False),
        ("nuget locals all --clear", False),
        ("nuget verify a.nupkg", False),
        ("tool run dotnet-ef", False),
        ("workload list", False),
        ("build --no-restore", False),
        ("test --no-build", False),
        # `dotnet vstest` runs an assembly, and knows no `-p:`.
        ("test bin/app.dll --logger trx", False),
        ("test --logger trx bin/App.EXE", False),
        ("test app.csproj --property Name=app.dll", True),
        ("test -p:Name=app.dll", True),
        ("test -- app.dll", True),
        ("build app.dll", True),
        ("restore", True),
        ("-d build", True),
        # A new project is restored too.
        ("new console", True),
        ("format", True),
        ("run app -- --no-restore", True),
        ("run app -- --help", True),
        ("run app.cs", True),
        ("list package", True),
        ("package add Serilog", True),
        ("tool restore", True),
        ("nuget push a.nupkg", True),
        ("nuget delete a 1.0.0", True),
        ("ef migrations add First", True),
    ],
)
def test_only_a_command_that_may_fetch_needs_a_target(command: str, needed: bool) -> None:
    assert Dotnet().needs_target(command.split()) is needed


@pytest.mark.parametrize(
    ("command", "operations", "publishing"),
    [
        ("restore", ("read",), False),
        ("publish -c Release", ("read",), False),
        ("nuget push a.nupkg", ("publish",), True),
        ("nuget delete a 1.0.0", ("publish",), False),
    ],
)
def test_a_command_gets_the_access_it_needs(command: str, operations, publishing: bool) -> None:
    assert Dotnet().operations(command.split()) == operations
    assert Dotnet().is_publishing(command.split()) is publishing


@pytest.mark.parametrize(
    ("command", "runs"),
    [
        ("build", True),
        ("run", True),
        ("test", True),
        ("app.cs", True),
        ("dnx dotnetsay", True),
        ("tool exec dotnetsay", True),
        ("restore", False),
        ("add package Serilog", False),
        ("package search log", False),
        ("tool restore", False),
        ("new console", False),
        ("workload install maui", False),
        ("nuget push a.nupkg", False),
    ],
)
def test_a_command_that_runs_code_gets_the_shortest_credential(command: str, runs: bool) -> None:
    assert Dotnet().runs_code(command.split()) is runs


@pytest.mark.parametrize(
    ("command", "package"),
    [
        ("nuget delete Acme.Core 1.2.3", "Acme.Core 1.2.3"),
        ("nuget delete -s x Acme.Core 1.2.3 --non-interactive", "Acme.Core 1.2.3"),
        ("nuget delete", "this version"),
        ("nuget push Acme.Core.nupkg", None),
        ("restore", None),
    ],
)
def test_a_delete_is_asked_about_as_what_it_is(command: str, package: str | None) -> None:
    question = Dotnet().confirmation(command.split(), {})
    if package is None:
        assert question is None
    else:
        assert question is not None
        assert question.startswith(f"Unlist {package}? ")


@pytest.mark.parametrize("command", ["package update", "package update Serilog --project a"])
def test_a_command_that_cannot_use_the_target_stops(capsys, command: str) -> None:
    with pytest.raises(SystemExit):
        Dotnet().preflight(command.split(), ["/bin/dotnet"])
    assert "`rvs dotnet add package NAME`" in _said(capsys)


@pytest.mark.parametrize(
    ("command", "said"),
    [
        ("restore", True),
        ("add package Serilog", True),
        ("tool install -g x", True),
        ("build", False),
        ("nuget push a.nupkg", False),
        ("tool exec x", False),
    ],
)
def test_a_failed_restore_says_what_nuget_hides(capsys, command: str, said: bool) -> None:
    Dotnet().after_failure(command.split())
    assert ("withholds" in _said(capsys)) is said


# ── other sources ─────────────────────────────────────────────────────────────


def _warned(run: Run, argv: list[str], capsys) -> bool:
    sources.warn_additional_sources(Dotnet(), argv, run.command[1:], run.env, _route())
    return "Additional native sources" in _said(capsys)


def test_only_sources_that_nuget_still_asks_are_warned_about(tmp_path, project, capsys) -> None:
    _configure(project, _sources(feed="https://feed.test"))
    (project / "app.csproj").write_text(
        '<Project xmlns="http://schemas.microsoft.com/developer/msbuild/2003"><PropertyGroup>'
        "<PackageProjectUrl>https://acme.test</PackageProjectUrl></PropertyGroup></Project>",
        encoding="utf-8",
    )
    run = Run(tmp_path, "restore")
    capsys.readouterr()
    # The target has taken the place of the sources in the configuration.
    assert not _warned(run, ["restore"], capsys)

    run.env["RestoreSources"] = "https://a.test"
    assert _warned(run, ["restore"], capsys)
    del run.env["RestoreSources"]
    (project.parent / "Directory.Build.props").write_text(
        "<Project><PropertyGroup><RestoreAdditionalProjectSources>$(RestoreAdditionalProjectSources);"
        "https://a.test/v3/index.json</RestoreAdditionalProjectSources></PropertyGroup></Project>",
        encoding="utf-8",
    )
    assert _warned(run, ["restore"], capsys)


@pytest.mark.parametrize(
    ("argv", "warned"),
    [
        ("add package Serilog", True),
        ("list package --outdated", True),
        ("format", True),
        # These take the file of the run as a property, or as an option.
        ("restore", False),
        ("build", False),
        ("tool restore", False),
        ("nuget push a.nupkg", False),
    ],
)
@pytest.mark.parametrize("file", ["app.csproj", "../Directory.Build.props"])
def test_a_project_with_a_configuration_of_its_own_is_named(
    tmp_path, project, capsys, file: str, argv: str, warned: bool
) -> None:
    text = "<Project><PropertyGroup><RestoreConfigFile{}>x</RestoreConfigFile></PropertyGroup></Project>"
    (project / file).write_text(text.format(""), encoding="utf-8")
    Run(tmp_path, *argv.split())
    assert ("sets RestoreConfigFile, so this command" in _said(capsys)) is warned

    # The environment counts more than a default.
    condition = " Condition=\"'$(RestoreConfigFile)' == ''\""
    (project / file).write_text(text.format(condition), encoding="utf-8")
    folder = tmp_path / "second"
    folder.mkdir()
    Run(folder, *argv.split())
    assert "RestoreConfigFile" not in _said(capsys)


@pytest.mark.parametrize(("argv", "named"), [("restore", True), ("add package Serilog", False)])
def test_a_source_of_the_file_of_the_project_never_gets_the_credential(
    tmp_path, project, argv: str, named: bool
) -> None:
    # `add package` reads that file, in which `company` may be another server.
    _configure(project, _sources(company=INDEX))
    text = (
        "<Project><PropertyGroup><RestoreConfigFile>x</RestoreConfigFile></PropertyGroup></Project>"
    )
    (project / "app.csproj").write_text(text, encoding="utf-8")
    run = Run(tmp_path, *argv.split())
    assert ("company" in run.credentials) is named
    assert run.credentials[run.source] == CREDENTIAL


def test_a_project_file_that_is_no_xml_is_left_to_the_tool(tmp_path, project, capsys) -> None:
    (project / "app.csproj").write_text("<Project", encoding="utf-8")
    run = Run(tmp_path, "restore")
    sources.warn_additional_sources(Dotnet(), ["restore"], run.command[1:], run.env, _route())
    assert "Could not inspect" in _said(capsys)


def test_the_settings_of_windows_are_in_another_place(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(dotnet_module.sys, "platform", "win32")
    value = '<config><add key="{}" value="1" /></config>'
    _configure(tmp_path / "roaming" / "NuGet", value.format("user"), "NuGet.Config")
    _configure(tmp_path / "x86" / "NuGet" / "Config", value.format("machine"), "a.config")
    folders = {"APPDATA": str(tmp_path / "roaming"), "ProgramFiles(x86)": str(tmp_path / "x86")}
    assert Run(tmp_path, "restore", **folders).section("config") == {"machine": "1", "user": "1"}

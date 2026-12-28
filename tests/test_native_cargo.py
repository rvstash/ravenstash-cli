"""`rvs cargo`: what Cargo gets for one run, and what a person is asked before a change."""

import json
import re
import subprocess
import tomllib
from types import SimpleNamespace
from typing import TYPE_CHECKING

import pytest
from rvs.native import cargo as cargo_module
from rvs.native import sources
from rvs.native.cargo import Cargo
from rvs.native.common import RegistryRoute


if TYPE_CHECKING:
    from pathlib import Path


READ = "https://cargo.example.test"
PUBLISH = "https://push.cargo.example.test"
INDEX = f"sparse+{READ}/in/ar_abcdefgh/"
OTHER = f"sparse+{READ}/in/ar_otherone/"
TOKEN = "rvs_slt" + "A" * 43
SCOPED = "rvs_slt" + "B" * 43
CRATES_IO = "registry+https://github.com/rust-lang/crates.io-index"


def _route(read: str = READ, push: str | None = PUBLISH, **values) -> RegistryRoute:
    return RegistryRoute("cargo", read, push, "in/ar_abcdefgh", TOKEN, **values)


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
        self.env = {"CARGO_HOME": str(tmp_path / "home"), "PATH": "", **environment}
        self.temp_dir = tmp_path / "run"
        self.temp_dir.mkdir()
        self.command = ["/bin/cargo", *argv]
        Cargo().inject(self.command, 1, self.env, route or _route(), self.temp_dir, isolate=isolate)
        self.file = self.temp_dir / "cargo.toml"
        self.argv = ["FILE" if arg == str(self.file) else arg for arg in self.command[1:]]

    @property
    def configuration(self) -> dict:
        return tomllib.loads(self.file.read_text(encoding="utf-8"))

    @property
    def added(self) -> dict[str, str]:
        return {key: value for key, value in self.env.items() if "REGISTR" in key}


@pytest.fixture(autouse=True)
def project(monkeypatch, tmp_path) -> Path:
    folder = tmp_path / "project"
    folder.mkdir()
    monkeypatch.chdir(folder)
    monkeypatch.delenv("CARGO_HOME", raising=False)
    return folder


def _configure(folder: Path, text: str, name: str = "config.toml") -> None:
    (folder / ".cargo").mkdir(exist_ok=True)
    (folder / ".cargo" / name).write_text(text, encoding="utf-8")


def _home(tmp_path: Path, text: str) -> None:
    (tmp_path / "home").mkdir(exist_ok=True)
    (tmp_path / "home" / "config.toml").write_text(text, encoding="utf-8")


# ── what Cargo gets ───────────────────────────────────────────────────────────


def test_the_target_takes_the_place_of_crates_io(tmp_path) -> None:
    run = Run(tmp_path, "build", "--locked")

    assert run.argv == ["--config", "FILE", "build", "--locked"]
    assert run.configuration == {
        "registries": {"ravenstash": {"index": INDEX, "credential-provider": "cargo:token"}},
        "source": {"crates-io": {"replace-with": "ravenstash"}},
    }
    assert run.added == {
        "CARGO_REGISTRIES_RAVENSTASH_INDEX": INDEX,
        "CARGO_REGISTRIES_RAVENSTASH_TOKEN": f"Bearer {TOKEN}",
        "CARGO_REGISTRIES_RAVENSTASH_CREDENTIAL_PROVIDER": "cargo:token",
    }
    # Another person of this computer can read the arguments, and a crash may leave the file.
    assert TOKEN not in " ".join(run.command) + run.file.read_text(encoding="utf-8")
    assert "CARGO_HTTP_MULTIPLEXING" not in run.env
    assert run.env["CARGO_HOME"] == str(tmp_path / "home")


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["+nightly", "test"], ["+nightly", "--config", "FILE", "test"]),
        (["--locked", "run", "--", "-v"], ["--config", "FILE", "--locked", "run", "--", "-v"]),
        # The configuration of the person comes later, so it wins.
        (["--config", "a=1", "tree"], ["--config", "FILE", "--config", "a=1", "tree"]),
        # Behind the command, it makes Cargo forget every one in front of the command.
        (["b", "--config", "a=1"], ["b", "--config", "FILE", "--config", "a=1"]),
        (
            ["+1.80", "publish", "--config=a=1"],
            [*"+1.80 publish --config FILE --registry ravenstash --config=a=1".split()],
        ),
        (["run", "--", "--config", "a"], ["--config", "FILE", "run", "--", "--config", "a"]),
        # An alias may end in arguments for a program, and another program has its own option.
        (["mine", "--config", "a=1"], ["--config", "FILE", "mine", "--config", "a=1"]),
        # Two programs beside Cargo hand the option on, and only from this place.
        (
            ["clippy", "--", "-D", "warnings"],
            ["clippy", "--config", "FILE", "--", "-D", "warnings"],
        ),
        (["nextest", "run", "name"], ["nextest", "run", "name", "--config", "FILE"]),
        (["+nightly", "nextest", "list"], ["+nightly", "nextest", "list", "--config", "FILE"]),
        (["nextest", "show-config", "version"], ["nextest", "show-config", "version"]),
        # These refuse to guess a registry while another one replaces crates.io.
        (["publish"], ["--config", "FILE", "publish", "--registry", "ravenstash"]),
        (
            ["+1.80", "yank", "demo@1.0.0", "--registry", "mine", "--undo"],
            [*"+1.80 --config FILE yank --registry ravenstash demo@1.0.0 --undo".split()],
        ),
        (
            ["search", "--index=sparse+https://other.test/", "demo"],
            ["--config", "FILE", "search", "--registry", "ravenstash", "demo"],
        ),
        (["info", "demo"], ["--config", "FILE", "info", "--registry", "ravenstash", "demo"]),
        # `cargo add` writes the name into Cargo.toml, so it stays the person's.
        (
            ["add", "demo", "--registry", "mine"],
            ["--config", "FILE", "add", "demo", "--registry", "mine"],
        ),
    ],
)
def test_where_the_options_go(tmp_path, argv, expected) -> None:
    assert Run(tmp_path, *argv).argv == expected


def test_the_name_that_the_project_has_for_the_target_is_used(tmp_path, project) -> None:
    # `publish = ["our-crates"]` in Cargo.toml allows this name only.
    _configure(project, f'[registries.our-crates]\nindex = "{INDEX}"\ntoken = "old"\n')

    run = Run(tmp_path, "publish")

    assert run.argv[-2:] == ["--registry", "our-crates"]
    assert run.configuration["source"]["crates-io"] == {"replace-with": "our-crates"}
    assert set(run.configuration["registries"]) == {"our-crates"}
    assert run.added == {
        "CARGO_REGISTRIES_OUR_CRATES_INDEX": INDEX,
        "CARGO_REGISTRIES_OUR_CRATES_TOKEN": f"Bearer {TOKEN}",
        "CARGO_REGISTRIES_OUR_CRATES_CREDENTIAL_PROVIDER": "cargo:token",
    }


def test_a_registry_of_the_project_never_gets_another_address(tmp_path, project) -> None:
    # Its private crates name `ravenstash`, and are not in the target of this run.
    _configure(project, f'[registries.ravenstash]\nindex = "{OTHER}"\n')

    run = Run(tmp_path, "build", route=_route(scoped_tokens=((OTHER, SCOPED),)))

    assert set(run.configuration["registries"]) == {"ravenstash-target"}
    assert run.added["CARGO_REGISTRIES_RAVENSTASH_TOKEN"] == f"Bearer {SCOPED}"
    assert run.added["CARGO_REGISTRIES_RAVENSTASH_TARGET_TOKEN"] == f"Bearer {TOKEN}"


def test_the_other_registries_of_the_project_get_their_own_token(
    monkeypatch, tmp_path, project
) -> None:
    _home(tmp_path, f'[registries]\nshared = {{ index = "{OTHER}" }}\nmine = {{ index = "x" }}\n')
    _configure(
        project,
        f'[registries.team-two]\nindex = "{OTHER}"\n[registries.far]\nindex = "https://far.test"\n'
        "[registries.no-index]\n",
    )
    member = project / "crates" / "member"
    member.mkdir(parents=True)
    monkeypatch.chdir(member)
    # The nearest file wins, as for Cargo.
    _configure(project / "crates", '[registries.far]\nindex = "https://near.test"\n', "config")
    env = {"CARGO_HOME": str(tmp_path / "home")}

    assert Cargo().named_registries(["build"], env) == {
        "the far registry the Cargo configuration names": "https://near.test",
        "the team-two registry the Cargo configuration names": OTHER,
        "the shared registry the Cargo configuration names": OTHER,
        "the mine registry the Cargo configuration names": "x",
    }
    run = Run(tmp_path, "build", route=_route(scoped_tokens=((OTHER, SCOPED),)))
    assert {key: value for key, value in run.added.items() if key.endswith("_TOKEN")} == {
        "CARGO_REGISTRIES_RAVENSTASH_TOKEN": f"Bearer {TOKEN}",
        "CARGO_REGISTRIES_TEAM_TWO_TOKEN": f"Bearer {SCOPED}",
        "CARGO_REGISTRIES_SHARED_TOKEN": f"Bearer {SCOPED}",
    }


FAR = "sparse+https://crates.far.test/"


def _registry(name: str, index: str = FAR) -> str:
    return f'[registries.{name}]\nindex = "{index}"\n'


def _targets(run: Run) -> set[str]:
    """The names that get the token of the target, as Cargo reads them from its variables."""
    return {
        key.removeprefix("CARGO_REGISTRIES_").removesuffix("_TOKEN")
        for key, value in run.added.items()
        if value == f"Bearer {TOKEN}"
    }


@pytest.mark.parametrize(
    ("names", "expected"),
    [
        (["RAVENSTASH"], "ravenstash-target"),
        (["Ravenstash", "far"], "ravenstash-target"),
        (["ravenstash", "ravenstash_target"], None),
        (["ravenstash", "Ravenstash-Target"], None),
        (["ravenstash_two", "ravenstash-targets"], "ravenstash"),
    ],
)
def test_the_token_never_goes_to_a_registry_with_a_similar_name(
    tmp_path, project, names: list[str], expected: str | None
) -> None:
    # Cargo makes one variable of `RAVENSTASH` and `ravenstash`, and of `a_b` and `a-b`.
    _configure(project, "".join(_registry(name) for name in names))

    run = Run(tmp_path, "build")

    [name] = run.configuration["registries"]
    assert run.configuration["source"]["crates-io"] == {"replace-with": name}
    if expected is None:
        assert re.fullmatch(r"ravenstash-target-[0-9a-f]{8}", name)
    else:
        assert name == expected
    assert _targets(run) == {name.upper().replace("-", "_")}
    assert _targets(run).isdisjoint(item.upper().replace("-", "_") for item in names)


@pytest.mark.parametrize(
    ("files", "argv", "environment"),
    [
        ({}, ["fetch"], {"CARGO_REGISTRIES_RAVENSTASH_INDEX": FAR}),
        ({}, ["--config", f'registries.ravenstash.index="{FAR}"', "fetch"], {}),
        ({}, ["fetch", f'--config=registries.RAVENSTASH.index="{FAR}"'], {}),
        ({"more.toml": _registry("RAVENSTASH")}, ["fetch", "--config", "more.toml"], {}),
        (
            {
                ".cargo/config.toml": 'include = ["one.toml", {path = "two.toml"}]\n',
                ".cargo/one.toml": 'include = "config.toml"\n',
                ".cargo/two.toml": _registry("RAVENSTASH"),
            },
            ["fetch"],
            {},
        ),
        ({"sub/.cargo/config.toml": _registry("RAVENSTASH")}, ["install", "--path", "sub"], {}),
        ({"sub/.cargo/config.toml": _registry("RAVENSTASH")}, ["-C", "sub", "fetch"], {}),
        # The option counts more than the variable, and the variable more than the file.
        (
            {},
            ["--config", f'registries.ravenstash.index="{FAR}"', "fetch"],
            {"CARGO_REGISTRIES_RAVENSTASH_INDEX": INDEX},
        ),
        (
            {".cargo/config.toml": _registry("ravenstash", INDEX)},
            ["fetch"],
            {"CARGO_REGISTRIES_RAVENSTASH_INDEX": FAR},
        ),
    ],
)
def test_every_place_that_names_a_registry_is_read(
    tmp_path, project, files, argv, environment
) -> None:
    for name, text in files.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text, encoding="utf-8")
    assert _targets(Run(tmp_path, *argv, **environment)) == {"RAVENSTASH_TARGET"}


def test_a_registry_of_the_environment_is_one_of_the_project(tmp_path) -> None:
    run = Run(tmp_path, "publish", CARGO_REGISTRIES_OUR_CRATES_INDEX=INDEX)
    assert set(run.configuration["registries"]) == {"our_crates"}
    assert _targets(run) == {"OUR_CRATES"}


@pytest.mark.parametrize(
    ("registries", "environment", "expected"),
    [
        ({"ravenstash": INDEX, "RAVENSTASH": FAR}, {}, "RAVENSTASH_TARGET"),
        ({"ravenstash": INDEX}, {"CARGO_REGISTRIES_RAVENSTASH_INDEX": FAR}, "RAVENSTASH_TARGET"),
        ({"mine": INDEX, "ravenstash": INDEX}, {}, "MINE"),
        # Cargo refuses two variables with one address too.
        ({"ravenstash": INDEX}, {"CARGO_REGISTRIES_MINE_INDEX": INDEX}, "MINE"),
    ],
)
def test_one_variable_names_the_address_of_the_target(
    tmp_path, project, registries, environment, expected: str
) -> None:
    # Cargo says "multiple registries are configured with the same index url" without it.
    _configure(project, "".join(_registry(*item) for item in registries.items()))
    run = Run(tmp_path, "fetch", **environment)
    assert [key for key, value in run.added.items() if value == INDEX] == [
        f"CARGO_REGISTRIES_{expected}_INDEX"
    ]
    assert expected in _targets(run)


@pytest.mark.parametrize("path", ["sub", "crates/../far/sub"])
def test_an_install_goes_up_from_the_path_as_it_is_written(tmp_path, project, path: str) -> None:
    # The configuration is beside the link, and in the directory that `..` leaves again.
    for folder in (project / "crates", tmp_path / "elsewhere" / "sub", project / "far" / "sub"):
        folder.mkdir(parents=True)
    (project / "sub").symlink_to(tmp_path / "elsewhere" / "sub")
    _configure(project if path == "sub" else project / "crates", _registry("RAVENSTASH"))
    assert _targets(Run(tmp_path, "install", "--path", path)) == {"RAVENSTASH_TARGET"}


def test_two_registries_with_one_variable_get_no_token(tmp_path, project, capsys) -> None:
    _configure(
        project,
        _registry("ravenstash", INDEX)
        + _registry("RAVENSTASH")
        + _registry("team-two", OTHER)
        + _registry("team_two"),
    )

    run = Run(tmp_path, "build", route=_route(scoped_tokens=((OTHER, SCOPED),)))

    assert {key for key in run.added if key.endswith("_TOKEN")} == {
        "CARGO_REGISTRIES_RAVENSTASH_TARGET_TOKEN"
    }
    said = " ".join(capsys.readouterr().err.split())
    assert "the registries RAVENSTASH, ravenstash, team-two, team_two. " in said


def test_a_source_with_the_name_of_the_target_is_the_target(tmp_path, project) -> None:
    # Cargo looks for the name in `replace-with` among the sources first.
    _configure(project, f'[source.ravenstash]\nregistry = "{FAR}"\n')
    assert Run(tmp_path, "build").configuration["source"] == {
        "crates-io": {"replace-with": "ravenstash"},
        "ravenstash": {"registry": INDEX},
    }


def test_a_configuration_that_cargo_refuses_does_not_stop_rvs(tmp_path, project) -> None:
    _configure(project, "this is no TOML")
    _home(tmp_path, 'registries = "none"\n')
    assert Run(tmp_path, "build").argv == ["--config", "FILE", "build"]


def test_a_publish_over_plain_http_keeps_http_1(tmp_path) -> None:
    route = _route("http://localhost:8788/native/cargo", "http://localhost:8001/native/cargo")
    assert Run(tmp_path, "publish", route=route).env["CARGO_HTTP_MULTIPLEXING"] == "false"


@pytest.mark.parametrize("command", ["publish", "yank"])
def test_a_mirror_takes_no_change(tmp_path, capsys, command: str) -> None:
    with pytest.raises(SystemExit):
        Run(tmp_path, command, "demo@1.0.0", route=_route(push=None))
    assert "read-only" in capsys.readouterr().err


def test_an_isolated_run_has_an_empty_home(tmp_path, project, capsys) -> None:
    run = Run(tmp_path, "install", "ripgrep", isolate=True)

    assert run.env["CARGO_HOME"] == str(run.temp_dir / "cargo-home")
    # The programs stay when the temporary home is gone.
    assert run.env["CARGO_INSTALL_ROOT"] == str(tmp_path / "home")
    message = " ".join(capsys.readouterr().err.split())
    assert "downloads every crate again" in message
    assert "still reads" not in message


def test_an_isolated_run_says_what_cargo_still_reads(
    monkeypatch, tmp_path, project, capsys
) -> None:
    # Cargo reads `.cargo/config.toml` of every directory above, that of the home too.
    _configure(project, "")
    folder = project / "app"
    folder.mkdir()
    monkeypatch.chdir(folder)
    Run(tmp_path, "build", isolate=True, CARGO_HOME=str(project / ".cargo"))
    assert "still reads" in " ".join(capsys.readouterr().err.split())


# ── programs beside Cargo ─────────────────────────────────────────────────────


def test_a_program_that_never_gets_the_target_is_named(tmp_path, project, capsys) -> None:
    programs = tmp_path / "home" / "bin"
    programs.mkdir(parents=True)
    for name in ("cargo-audit", "cargo-tree", "cargo-ci", "cargo-audit.exe", "cargo-ci.exe"):
        (programs / name).write_text("", encoding="utf-8")
        (programs / name).chmod(0o700)
    _configure(project, '[alias]\nci = "test --all-features"\n')

    def warned(command: str) -> bool:
        folder = tmp_path / f"for-{command}"
        folder.mkdir()
        run = Run(folder, command, CARGO_HOME=str(tmp_path / "home"))
        assert run.argv == ["--config", "FILE", command]
        return f"`cargo {command}` is a program of its own" in " ".join(
            capsys.readouterr().err.split()
        )

    assert warned("audit")
    # Cargo's own command and an alias both win over a program of the same name.
    assert not warned("tree")
    assert not warned("ci")
    # Cargo says itself that it does not know this one.
    assert not warned("nothing")


# ── commands ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("argv", "needed"),
    [
        ([], False),
        (["-V"], False),
        (["--list"], False),
        (["--explain", "E0004"], False),
        (["help", "build"], False),
        (["new", "demo"], False),
        (["+nightly", "fmt", "--check"], False),
        (["build", "--help"], False),
        (["--color", "always", "clean"], False),
        (["run", "--", "--help"], True),
        (["run", "program", "-h"], True),
        (["--color", "clean", "build"], True),
        (["+nightly", "build"], True),
        (["some-alias"], True),
    ],
)
def test_only_a_command_that_may_fetch_needs_a_target(argv: list[str], needed: bool) -> None:
    assert Cargo().needs_target(argv) is needed


@pytest.mark.parametrize(
    ("argv", "operations", "publishing"),
    [
        (["build"], ("read",), False),
        # Cargo reads the index with the token of the publish.
        (["publish"], ("read", "publish"), True),
        (["+1.80", "publish", "-p", "demo"], ("read", "publish"), True),
        (["publish", "--dry-run"], ("read",), False),
        (["publish", "-n"], ("read",), False),
        (["yank", "demo@1.0.0"], ("read", "publish"), False),
        (["add", "publish"], ("read",), False),
    ],
)
def test_a_command_gets_the_access_it_needs(argv, operations, publishing: bool) -> None:
    assert Cargo().operations(argv) == operations
    assert Cargo().is_publishing(argv) is publishing


@pytest.mark.parametrize(
    ("argv", "runs"),
    [
        (["build"], True),
        (["+nightly", "check"], True),
        (["publish"], True),
        (["install", "ripgrep"], True),
        (["nextest", "run"], True),
        (["some-alias"], True),
        (["fetch"], False),
        (["update"], False),
        (["add", "build"], False),
        (["yank", "demo@1.0.0"], False),
    ],
)
def test_a_command_that_runs_build_scripts_gets_the_shortest_credential(argv, runs: bool) -> None:
    assert Cargo().runs_code(argv) is runs


@pytest.mark.parametrize(
    ("argv", "crate"),
    [
        (["yank", "demo@1.0.0"], "demo@1.0.0"),
        (["yank", "--version", "1.0.0", "demo"], "demo@1.0.0"),
        (["yank", "demo", "--vers=1.0.0"], "demo@1.0.0"),
        (["yank", "--version", "1.0.0"], "the crate of this project@1.0.0"),
        (["yank", "--undo", "demo@1.0.0"], None),
        (["add", "yank"], None),
    ],
)
def test_a_yank_is_asked_about(argv, crate: str | None) -> None:
    question = Cargo().confirmation(argv, {})
    assert (question is None) if crate is None else (question or "").startswith(f"Yank {crate}? ")


# ── the crates of a publish ───────────────────────────────────────────────────


@pytest.fixture
def workspace(monkeypatch, project) -> Path:
    """Three crates; Cargo is a function that answers `cargo metadata`."""
    packages = []
    for name, publish in (("one", None), ("two", []), ("three", ["ravenstash"])):
        manifest = project / name / "Cargo.toml"
        manifest.parent.mkdir()
        manifest.write_text("", encoding="utf-8")
        packages.append(
            {"id": f"path+{name}", "name": name, "version": "0.1.0", "publish": publish}
            | {"manifest_path": str(manifest.resolve())}
        )
    (project / "Cargo.toml").write_text("[workspace]\n", encoding="utf-8")
    answer = {"packages": packages, "workspace_default_members": ["path+three"]}
    monkeypatch.setattr(cargo_module.tools, "require", lambda name, *, install_kind: f"/bin/{name}")

    def run(command, **options):
        assert command[0] == "/bin/cargo"
        assert command[-4:] == ["metadata", "--no-deps", "--format-version", "1"] or (
            command[-2] == "--manifest-path"
        )
        assert "RVS_TOKEN" not in options["env"]
        return SimpleNamespace(returncode=0, stdout=json.dumps(answer).encode())

    monkeypatch.setenv("RVS_TOKEN", "control")
    monkeypatch.setattr(subprocess, "run", run)
    return project


def _named(argv: list[str]) -> list[str]:
    return [item.identity for item in Cargo().publish_items(argv)]


@pytest.mark.parametrize(
    ("argv", "crates"),
    [
        (["publish"], ["three"]),
        # `publish = false` is not part of a workspace that is published.
        (["publish", "--workspace"], ["one", "three"]),
        (["publish", "--workspace", "--exclude", "o*"], ["three"]),
        (["+1.80", "publish", "-p", "two", "--package=one@0.1.0"], ["one", "two"]),
        (["publish", "--manifest-path", "one/Cargo.toml"], ["one"]),
    ],
)
def test_the_question_names_the_crates(workspace, argv, crates: list[str]) -> None:
    assert _named(argv) == [f"Cargo {name} 0.1.0" for name in crates]


def test_a_publish_inside_a_crate_is_that_crate(monkeypatch, workspace) -> None:
    folder = workspace / "one" / "src"
    folder.mkdir()
    monkeypatch.chdir(folder)
    items = Cargo().publish_items(["publish"])
    assert [item.identity for item in items] == ["Cargo one 0.1.0"]
    assert str(workspace / "one") in items[0].details[0]


@pytest.mark.parametrize("failure", ["status", "text", "missing"])
def test_the_question_comes_even_when_cargo_does_not_answer(
    monkeypatch, workspace, failure: str
) -> None:
    def run(command, **options):
        if failure == "missing":
            raise FileNotFoundError(command[0])
        return SimpleNamespace(returncode=int(failure == "status"), stdout=b"no JSON")

    monkeypatch.setattr(subprocess, "run", run)
    assert _named(["publish"]) == ["Cargo publish"]


# ── sources outside the target ────────────────────────────────────────────────


def _warned(tmp_path: Path, capsys, *argv: str) -> bool:
    env = {"CARGO_HOME": str(tmp_path / "home")}
    route = _route(scoped_tokens=((OTHER, SCOPED),))
    capsys.readouterr()
    sources.warn_additional_sources(Cargo(), list(argv), list(argv), env, route)
    printed = capsys.readouterr().err
    assert "Could not inspect" not in printed
    return "Additional native sources" in " ".join(printed.split())


def test_crates_io_and_the_targets_are_no_other_source(tmp_path, project, capsys) -> None:
    _configure(
        project,
        f'[registries]\nravenstash = {{ index = "{INDEX}" }}\nteam = {{ index = "{OTHER}" }}\n'
        '[registries.crates-io]\nprotocol = "sparse"\n[source.crates-io]\n'
        'replace-with = "ravenstash"\n',
    )
    (project / "Cargo.toml").write_text(
        '[package]\nname = "demo"\nrepository = "https://git.example.test/demo"\n'
        '[dependencies]\nitoa = "1"\nlib = { version = "1", registry = "team" }\n',
        encoding="utf-8",
    )
    (project / "Cargo.lock").write_text(
        f'version = 4\n[[package]]\nname = "itoa"\nsource = "{CRATES_IO}"\n'
        f'[[package]]\nname = "lib"\nsource = "{OTHER}"\n[[package]]\nname = "demo"\n',
        encoding="utf-8",
    )
    assert not _warned(tmp_path, capsys, "build")


@pytest.mark.parametrize(
    ("file", "text"),
    [
        (".cargo/config.toml", '[registries.x]\nindex = "sparse+https://crates.far.test/"\n'),
        (".cargo/config", '[source.x]\nregistry = "https://crates.far.test/index"\n'),
        ("Cargo.toml", '[dependencies]\na = { git = "https://git.far.test/a" }\n'),
        (
            "Cargo.toml",
            '[target."cfg(unix)".dependencies]\na = { git = "https://git.far.test/a" }\n',
        ),
        ("Cargo.lock", '[[package]]\nname = "a"\nsource = "git+https://git.far.test/a#1"\n'),
    ],
)
def test_another_source_is_named(tmp_path, project, capsys, file: str, text: str) -> None:
    (project / ".cargo").mkdir()
    (project / file).write_text(text, encoding="utf-8")
    assert _warned(tmp_path, capsys, "build")


def test_the_manifest_that_the_command_names_is_read(tmp_path, project, capsys) -> None:
    folder = tmp_path / "elsewhere"
    folder.mkdir()
    (folder / "Cargo.toml").write_text("", encoding="utf-8")
    (folder / "Cargo.lock").write_text(
        '[[package]]\nname = "a"\nsource = "git+https://git.far.test/a#1"\n', encoding="utf-8"
    )
    assert not _warned(tmp_path, capsys, "build")
    assert _warned(tmp_path, capsys, "build", "--manifest-path", str(folder / "Cargo.toml"))


def test_the_home_configuration_is_read(tmp_path, capsys) -> None:
    _home(tmp_path, '[source.x]\ngit = "https://git.far.test/index"\n')
    assert _warned(tmp_path, capsys, "build")

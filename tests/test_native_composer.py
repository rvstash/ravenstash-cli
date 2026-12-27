"""`rvs composer`: what Composer gets for one run, and what stays as it was."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from rvs.cli import app
from rvs.native import composer as composer_module
from rvs.native import runner as native_runner
from rvs.native import sources
from rvs.native.common import RegistryRoute
from rvs.native.composer import Composer
from rvs.runtime import tools
from rvs.subprocesses import ChildStatus
from test_format_selection import isolate, runner


HOST = "composer.example.test"
READ = f"https://{HOST}"
TARGET = f"{READ}/in/ar_abcdefgh"
TOKEN = "rvs_slt" + "A" * 43
OTHER_TOKEN = "rvs_slt" + "B" * 43
NO_PACKAGIST = {"packagist.org": False}
OWN = {"type": "vcs", "url": "https://git.example.test/lib"}


def _route(read: str = READ, **values: Any) -> RegistryRoute:
    return RegistryRoute("composer", read, None, "in/ar_abcdefgh", TOKEN, **values)


@pytest.fixture(autouse=True)
def project(monkeypatch, tmp_path) -> Path:
    folder = tmp_path / "work" / "project"
    folder.mkdir(parents=True)
    monkeypatch.chdir(folder)
    monkeypatch.setenv("COMPOSER_HOME", str(tmp_path / "home"))
    for name in ("COMPOSER", "COMPOSER_AUTH"):
        monkeypatch.delenv(name, raising=False)
    (tmp_path / "home").mkdir()
    return folder


def _write(path: Path, value: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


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
        self.env = {"COMPOSER_HOME": str(tmp_path / "home"), **environment}
        temp_dir = tmp_path / "run"
        temp_dir.mkdir()
        self.command = ["/bin/composer", *argv]
        Composer().inject(self.command, 1, self.env, route or _route(), temp_dir, isolate=isolate)
        self.home = Path(self.env["COMPOSER_HOME"])
        self.settings = json.loads((self.home / "config.json").read_text(encoding="utf-8"))
        self.auth = json.loads(self.env["COMPOSER_AUTH"])


def _said(capsys) -> str:
    return " ".join(capsys.readouterr().err.split())


# ── the home directory ────────────────────────────────────────────────────────


def test_the_target_takes_the_place_of_packagist(tmp_path) -> None:
    run = Run(tmp_path, "require", "acme/lib:^1.2")

    assert run.command[1:] == ["require", "acme/lib:^1.2"]
    assert run.settings == {
        "config": {"cache-dir": (tmp_path / "home" / "cache").as_posix()},
        "repositories": [{"type": "composer", "url": TARGET}, NO_PACKAGIST],
    }
    assert run.auth == {"http-basic": {HOST: {"username": "__token__", "password": TOKEN}}}
    assert run.home.parent == tmp_path / "run"
    # Another person of this computer can read the arguments, and a crash may leave the file.
    assert TOKEN not in " ".join(run.command) + json.dumps(run.settings)


@pytest.mark.parametrize(
    ("own", "expected"),
    [
        (
            [OWN, NO_PACKAGIST],
            [{"type": "composer", "url": TARGET}, OWN, NO_PACKAGIST, NO_PACKAGIST],
        ),
        (
            {"mine": OWN, "packagist.org": {"type": "composer", "url": "https://mirror.test"}},
            {
                "target-of-this-run": {"type": "composer", "url": TARGET},
                "mine": OWN,
                **NO_PACKAGIST,
            },
        ),
    ],
)
def test_the_settings_of_the_person_stay(tmp_path, own: object, expected: object) -> None:
    config = {"cache-dir": "{$home}/files", "sort-packages": True}
    _write(tmp_path / "home" / "config.json", {"config": config, "repositories": own})
    _write(tmp_path / "home" / "auth.json", {"http-basic": {}})
    _write(tmp_path / "home" / "composer.json", {"require": {"acme/plugin": "*"}})
    (tmp_path / "home" / "vendor" / "acme").mkdir(parents=True)

    run = Run(tmp_path, "install")

    assert run.settings == {
        "config": {
            "cache-dir": f"{(tmp_path / 'home').as_posix()}/files",
            "sort-packages": True,
        },
        "repositories": expected,
    }
    assert {file.name for file in run.home.iterdir()} == {
        *("config.json", "auth.json", "composer.json", "vendor"),
    }
    assert (run.home / "vendor" / "acme").is_dir()


def test_a_credential_that_composer_saves_goes_to_its_own_file(tmp_path) -> None:
    run = Run(tmp_path, "install")
    try:
        assert (run.home / "auth.json").is_symlink()
    except AssertionError:
        pytest.skip("this account of the computer cannot create links")
    (run.home / "auth.json").write_text('{"github-oauth": {}}', encoding="utf-8")
    assert (tmp_path / "home" / "auth.json").read_text(encoding="utf-8") == '{"github-oauth": {}}'


def test_an_isolated_run_reads_no_configuration(tmp_path) -> None:
    (tmp_path / "home" / "config.json").write_text("not JSON", encoding="utf-8")
    _write(tmp_path / "home" / "auth.json", {})
    run = Run(tmp_path, "install", isolate=True)
    assert run.settings["repositories"] == [{"type": "composer", "url": TARGET}, NO_PACKAGIST]
    assert [file.name for file in run.home.iterdir()] == ["config.json"]


@pytest.mark.parametrize(("text", "message"), [("{", "Cannot read"), ("[]", "is not a JSON")])
def test_a_configuration_that_nobody_can_read_stops_the_run(
    tmp_path, capsys, text: str, message: str
) -> None:
    (tmp_path / "home" / "config.json").write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit):
        Run(tmp_path, "install")
    assert message in _said(capsys)


def test_plain_http_has_to_be_allowed(tmp_path) -> None:
    run = Run(tmp_path, "install", route=_route("http://localhost:8788/native/composer"))
    assert run.settings["config"]["secure-http"] is False
    assert "localhost:8788" in run.auth["http-basic"]


@pytest.mark.parametrize(
    ("platform", "environment", "existing", "home", "cache"),
    [
        ("linux", {"XDG_CONFIG_HOME": "{h}/c"}, "c/composer", "c/composer", ".cache/composer"),
        ("linux", {"XDG_CACHE_HOME": "{h}/x"}, ".composer", ".composer", "x/composer"),
        # An older cache stays in use.
        ("linux", {"XDG_X": ""}, ".composer/cache", ".composer", ".composer/cache"),
        ("linux", {"XDG_X": ""}, None, ".config/composer", ".cache/composer"),
        ("darwin", {"XDG_X": ""}, None, ".config/composer", "Library/Caches/composer"),
        ("win32", {"APPDATA": "{h}/r", "LOCALAPPDATA": "{h}/l"}, None, "r/Composer", "l/Composer"),
        ("win32", {"APPDATA": "{h}/r"}, None, "r/Composer", "r/Composer/cache"),
    ],
)
def test_the_directories_are_found_as_composer_finds_them(
    monkeypatch, tmp_path, platform: str, environment, existing: str | None, home: str, cache: str
) -> None:
    person = tmp_path / "person"
    (person / (existing or ".")).mkdir(parents=True)
    monkeypatch.setattr(composer_module.sys, "platform", platform)
    monkeypatch.setattr(composer_module.Path, "home", lambda: person)
    env = {name: value.format(h=person) for name, value in environment.items()}

    found = composer_module._home(env)

    assert found == person / home
    assert composer_module._cache(env, found) == person / cache


# ── the credentials ───────────────────────────────────────────────────────────


def test_the_credentials_of_the_person_stay(tmp_path, project) -> None:
    own = {
        "github-oauth": {"github.com": "g"},
        "http-basic": {"a.test": {"username": "u", "password": "p"}, HOST: {"username": "x"}},
        "bearer": {HOST: "old"},
    }
    run = Run(tmp_path, "install", COMPOSER_AUTH=json.dumps(own))

    assert run.auth == {
        "github-oauth": {"github.com": "g"},
        "http-basic": {
            "a.test": {"username": "u", "password": "p"},
            HOST: {"username": "__token__", "password": TOKEN},
        },
    }


@pytest.mark.parametrize("place", ["home/auth.json", "work/project/auth.json"])
def test_a_saved_bearer_token_for_the_host_is_replaced_too(tmp_path, place: str) -> None:
    _write(tmp_path / place, {"bearer": {HOST: "old"}})
    # Composer takes a bearer token before a user name and a password.
    assert Run(tmp_path, "install").auth == {"bearer": {HOST: TOKEN}}


@pytest.mark.parametrize("value", ["{", "[]"])
def test_credentials_that_composer_could_not_read_stop_the_run(tmp_path, capsys, value) -> None:
    with pytest.raises(SystemExit):
        Run(tmp_path, "install", COMPOSER_AUTH=value)
    assert "COMPOSER_AUTH is not a JSON object" in _said(capsys)


def test_another_repository_of_the_host_cannot_be_read(tmp_path, capsys) -> None:
    second = f"{READ}/in/ar_zyxwvuts"
    mirror = "https://mirror.example.test/o/packagist-org/"
    tokens = ((f"{second}/", OTHER_TOKEN), (second, OTHER_TOKEN), (mirror, OTHER_TOKEN))

    run = Run(tmp_path, "install", route=_route(scoped_tokens=tokens))

    assert {host: item["password"] for host, item in run.auth["http-basic"].items()} == {
        HOST: TOKEN,
        "mirror.example.test": OTHER_TOKEN,
    }
    said = _said(capsys)
    assert said.count("in/ar_zyxwvuts") == 1
    assert "packagist-org" not in said


# ── the arguments ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("command", "needed"),
    [
        ("", False),
        ("--version", False),
        ("-V", False),
        ("list", False),
        ("help require", False),
        ("require --help", False),
        ("validate --strict", False),
        ("config --list", False),
        ("-d require validate", False),
        ("global config --list", False),
        ("dump-autoload -o", False),
        # They ask packagist.org by its own protocol, or nobody.
        ("search monolog", False),
        ("init", False),
        ("archive --format=zip", False),
        ("archive acme/lib 1.0.0", True),
        ("install", True),
        ("-d validate install", True),
        ("global require acme/tool", True),
        ("create-project acme/app", True),
        ("outdated", True),
        ("audit", True),
        # A plugin may have added it.
        ("acme:deploy", True),
    ],
)
def test_only_a_command_that_may_fetch_needs_a_target(command: str, needed: bool) -> None:
    assert Composer().needs_target(command.split()) is needed


@pytest.mark.parametrize(
    ("command", "runs"),
    [
        ("install", True),
        ("run-script test", True),
        ("exec phpunit", True),
        ("global update", True),
        ("show -a acme/lib", False),
        ("audit", False),
        ("-d install outdated", False),
        ("global outdated", False),
    ],
)
def test_a_command_that_runs_code_gets_the_shortest_credential(command: str, runs: bool) -> None:
    assert Composer().runs_code(command.split()) is runs


@pytest.mark.parametrize("word", ["global", "glo"])
def test_a_global_command_runs_in_the_home_directory(
    tmp_path, project, monkeypatch, word: str
) -> None:
    home = tmp_path / "home"
    _write(home / "composer.json", {"repositories": [{"type": "composer", "url": TARGET}]})
    (home / "vendor").mkdir()
    monkeypatch.setenv("COMPOSER", "other.json")
    argv = ["-d", "sub", word, "require", "acme/tool"]

    run = Run(tmp_path, *argv, COMPOSER="other.json")

    assert run.command[1:] == ["require", "acme/tool"]
    assert Composer().run_directory(argv, tmp_path) == home
    assert Composer().run_directory(["require", "global"], tmp_path) is None
    # `--working-dir` and `COMPOSER` name the project, and it is another one here.
    assert "COMPOSER" not in run.env
    assert not (run.home / "vendor").exists()
    pin = Composer().pin_source(argv)
    assert pin is not None and pin.path == home / "composer.json"


@pytest.mark.parametrize(
    ("program", "archive", "command"),
    [
        ("composer", True, ["{0}/composer"]),
        ("composer.bat", True, ["{0}/php", "{0}/composer.phar"]),
        ("composer.bat", False, ["{0}/composer.bat"]),
    ],
)
def test_a_batch_file_never_sees_the_arguments(
    monkeypatch, tmp_path, program: str, archive: bool, command: list[str]
) -> None:
    if archive:
        (tmp_path / "composer.phar").touch()
    names = {"composer": program, "php": "php"}
    monkeypatch.setattr(
        composer_module.tools, "require", lambda name, *, install_kind: f"{tmp_path}/{names[name]}"
    )
    found = Composer().command_prefix()
    assert [Path(part) for part in found] == [Path(part.format(tmp_path)) for part in command]


# ── what the project names ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("repositories", "address"),
    [
        ([OWN, {"type": "composer", "url": TARGET}], TARGET),
        ({"a": {"type": "composer", "url": f"{TARGET}/"}}, f"{TARGET}/"),
        (
            [
                {"type": "composer", "url": "https://satis.example.test/in/x"},
                {"type": "composer", "url": f"{READ}/o/packagist-org"},
                {"type": "composer", "url": TARGET},
            ],
            f"{READ}/o/packagist-org",
        ),
        ([{"type": "path", "url": TARGET}, NO_PACKAGIST, "x"], None),
        ("x", None),
        (None, None),
    ],
)
def test_the_project_pins_its_first_target(project, repositories, address: str | None) -> None:
    manifest = _write(project / "composer.json", {"repositories": repositories})
    pin = Composer().pin_source(["install"])
    if address is None:
        assert pin is None
    else:
        assert pin is not None
        assert (pin.family, pin.path, pin.address) == ("composer", manifest, address)


def test_the_file_of_the_project_may_have_another_name(project, monkeypatch) -> None:
    _write(project / "app" / "other.json", {"repositories": [{"type": "composer", "url": TARGET}]})
    assert Composer().pin_source(["-d", "app", "install"]) is None
    monkeypatch.setenv("COMPOSER", "other.json")
    assert Composer().pin_source(["-d", "app", "install"]) is not None
    assert Composer().named_registries(["install", "--working-dir=app"], {}) == {
        "the repository in/ar_abcdefgh that other.json names": TARGET
    }
    assert [
        file.name for file in Composer().extra_source_files(["-d", "app", "install"], project)
    ] == ["other.json", "other.lock"]


def _lock(project: Path, *addresses: str) -> None:
    packages = [{"name": "a/b", "dist": {"type": "zip", "url": url}} for url in addresses]
    _write(project / "composer.lock", {"packages": packages[:1], "packages-dev": packages[1:]})


@pytest.mark.parametrize(
    ("command", "warned"),
    [
        ("install", True),
        ("require acme/lib", True),
        ("update acme/lib", True),
        ("global install", False),
        # Composer writes every address again.
        ("update", False),
        ("update --lock", False),
        ("upgrade nothing", False),
    ],
)
def test_a_lock_file_that_names_other_addresses_is_explained(
    project, capsys, command: str, warned: bool
) -> None:
    _write(project / "composer.json", {"homepage": "https://elsewhere.test"})
    _lock(project, f"{TARGET}/dist/a/b/1.0.0/x.zip", "https://api.github.com/repos/a/b/zipball/x")

    argv = command.split()
    sources.warn_additional_sources(Composer(), argv, argv, {"COMPOSER_HOME": "none"}, _route())

    said = _said(capsys)
    assert ("Additional native sources" in said) is warned
    assert ("`rvs composer update --lock` replaces the addresses" in said) is warned


def test_other_repositories_of_the_project_are_named_without_that_advice(project, capsys) -> None:
    _write(project / "composer.json", {"repositories": [OWN]})
    _lock(project, f"{TARGET}/dist/a/b/1.0.0/x.zip")
    sources.warn_additional_sources(
        Composer(), ["install"], ["install"], {"COMPOSER_HOME": "none"}, _route()
    )
    said = _said(capsys)
    assert "Additional native sources" in said
    assert "--lock" not in said


# ── a whole run ───────────────────────────────────────────────────────────────


def test_nothing_stays_after_a_run(monkeypatch, tmp_path, project) -> None:
    isolate(monkeypatch, tmp_path)
    monkeypatch.setattr(native_runner, "_resolve_route", Mock(return_value=_route()))
    monkeypatch.setattr(tools, "require", lambda name, *, install_kind: f"/bin/{name}")
    homes: list[Path] = []

    def spawn(cmd: list[str], env: dict[str, str], *, directory: Path | None) -> ChildStatus:
        assert (Path(cmd[0]).name, cmd[1:], directory) == ("composer", ["install"], None)
        homes.append(Path(env["COMPOSER_HOME"]))
        assert (homes[0] / "config.json").is_file()
        return ChildStatus(exit_code=0)

    monkeypatch.setattr(native_runner, "spawn_and_wait", spawn)
    result = runner.invoke(app, ["composer", "--rvs-target", "in/ar_abcdefgh", "install"])

    assert result.exit_code == 0, result.output
    assert not homes[0].parent.exists()
    assert list(project.iterdir()) == []
    assert list((tmp_path / "home").iterdir()) == []

"""The Claude Code hook with Cargo, .NET, Go, and Composer: only where a format is in use."""

import io
import json
from dataclasses import replace

import pytest
from rvs import config as cfg_mod
from rvs.artifacts import targets
from rvs.integrations import claude_code, session
from rvs.integrations.detect import analyze
from rvs.integrations.shell import split
from test_format_selection import PERSONAL, isolate, repository
from test_integration_claude_code import _decision, _hook


ALL = ("cargo", "nuget", "go", "composer")

REDIRECTED = [
    ("cargo build", "rvs cargo build"),
    ("cargo +nightly test --workspace", "rvs cargo +nightly test --workspace"),
    ("cargo --config net.retry=1 add serde", "rvs cargo --config net.retry=1 add serde"),
    ("CI=1 cargo fetch", "CI=1 rvs cargo fetch"),
    ("dotnet restore", "rvs dotnet restore"),
    ("dotnet build -c Release", "rvs dotnet build -c Release"),
    ("dotnet add package Serilog", "rvs dotnet add package Serilog"),
    ("dotnet add src/App.csproj package Serilog", "rvs dotnet add src/App.csproj package Serilog"),
    ("dotnet package add Serilog", "rvs dotnet package add Serilog"),
    ("dotnet tool install -g x", "rvs dotnet tool install -g x"),
    ("go get example.test/a@v1.2.3", "rvs go get example.test/a@v1.2.3"),
    ("go mod tidy", "rvs go mod tidy"),
    ("go -C sub build ./...", "rvs go -C sub build ./..."),
    ("cd x && go test ./...", "rvs go test ./..."),
    ("composer install --no-dev", "rvs composer install --no-dev"),
    ("composer -d app require acme/lib", "rvs composer -d app require acme/lib"),
    ("composer global require acme/tool", "rvs composer global require acme/tool"),
]
LEFT_ALONE = [
    "cargo build --offline",
    "cargo test --frozen",
    "CARGO_NET_OFFLINE=true cargo build",
    "cargo metadata --no-deps",
    "cargo fmt",
    "cargo build --help",
    "cargo publish",
    "dotnet test --no-restore",
    "dotnet run --no-build",
    "dotnet add reference ../Lib",
    "dotnet app.dll",
    "dotnet nuget push a.nupkg",
    "dotnet --info",
    "go build -mod=vendor ./...",
    "GOFLAGS=-mod=vendor go build ./...",
    "GOPROXY=off go build",
    "go fmt ./...",
    "go mod init example.test/a",
    "go env",
    "composer dump-autoload",
    "composer validate",
    "COMPOSER_DISABLE_NETWORK=1 composer install",
    "php artisan migrate",
    "command -v cargo",
    "rvs cargo build",
    "echo cargo build",
]


@pytest.mark.parametrize(("command", "suggestion"), REDIRECTED)
def test_an_install_goes_through_rvs_only_for_a_format_in_use(
    command: str, suggestion: str
) -> None:
    [found] = analyze(command, formats=ALL).invocations
    assert found.action == "redirect"
    assert found.suggestion == suggestion
    assert analyze(command).invocations == ()
    kind = "nuget" if found.tool == "dotnet" else found.tool
    assert analyze(command, formats=[other for other in ALL if other != kind]).invocations == ()


@pytest.mark.parametrize("command", LEFT_ALONE)
def test_commands_that_fetch_nothing_are_left_alone(command: str) -> None:
    found = analyze(command, formats=ALL)
    assert found.invocations == ()
    assert not found.uncertain


@pytest.mark.parametrize(
    ("command", "suggestion"),
    [
        ("php composer.phar install", "rvs composer install"),
        ("php -d memory_limit=-1 /usr/local/bin/composer update", "rvs composer update"),
        ("./composer.phar require acme/lib", "rvs composer require acme/lib"),
    ],
)
def test_a_composer_file_is_only_advised(command: str, suggestion: str) -> None:
    [found] = analyze(command, formats=ALL).invocations
    assert (found.action, found.suggestion, found.exact) == ("advise", suggestion, False)
    assert suggestion in found.note


def test_nuget_itself_has_no_wrapper() -> None:
    [found] = analyze("nuget restore App.sln", formats=ALL).invocations
    assert found.action == "advise"
    assert "no rvs wrapper" in found.note


@pytest.mark.parametrize(
    ("command", "uncertain"),
    [
        ('bash "$X" && $CARGO cargo', True),
        ("source env.sh; $TOOL go get x", True),
        # `go` is a common word: it counts only before one of its commands.
        ('git commit -m "go on" && $NEXT', False),
    ],
)
def test_an_unreadable_command_is_uncertain_only_for_a_format_in_use(
    command: str, uncertain: bool
) -> None:
    assert analyze(command, formats=ALL).uncertain is uncertain
    assert not analyze(command).uncertain


# ── the hook ──────────────────────────────────────────────────────────────────


def _select(*kinds: str) -> None:
    target = targets._repository_target(repository(PERSONAL, *kinds))
    cfg_mod.update_selected_artifact_targets(
        select={kind: replace(target, format=kind) for kind in kinds},
        profile="alice",
        account_ref=PERSONAL["ref"],
    )


@pytest.fixture
def configured(monkeypatch, tmp_path) -> None:
    isolate(monkeypatch, tmp_path)
    (cfg_mod.CONFIG_DIR / "credential-storage-version").write_text("2\n", encoding="utf-8")


@pytest.mark.usefixtures("configured")
def test_the_hook_changes_nothing_without_a_target_for_the_format() -> None:
    _select("pypi", "npm")
    assert session.formats_in_use() == frozenset()
    for command in ("cargo build", "go get x", "composer install", "dotnet restore"):
        assert _hook(command) is None


@pytest.mark.usefixtures("configured")
def test_the_hook_reroutes_a_selected_format() -> None:
    _select("pypi", "cargo")
    assert session.formats_in_use() == {"cargo"}
    denied = _hook("cargo build")
    assert _decision(denied) == "deny"
    assert "run `rvs cargo build`" in json.dumps(denied)
    assert _hook("go get x") is None


@pytest.mark.usefixtures("configured")
def test_a_format_counts_when_the_server_names_its_addresses() -> None:
    urls = {
        f"{role}_base_url": f"https://{role}.example.test" for role in ("read", "push", "mirror")
    }
    cfg_mod.set_profile_metadata(
        "alice",
        native_registries={
            **{kind: urls for kind in ("pypi", "npm", "maven", "go")},
            "oci": {"registry_base_url": "https://oci.example.test"},
        },
    )
    assert session.formats_in_use() == {"go"}


@pytest.mark.usefixtures("configured")
def test_the_session_names_the_wrappers_of_the_formats_in_use(monkeypatch) -> None:
    monkeypatch.setattr(session, "probe", lambda: session.SessionProbe("ready", "alice", "file"))

    def start() -> str:
        result = claude_code.session_start({}, io.StringIO())
        return json.dumps(result)

    before = start()
    assert "rvs cargo" not in before
    _select("cargo", "nuget")
    assert "The same holds for `rvs cargo`, `rvs dotnet`." in start()


def test_a_broken_configuration_leaves_the_hook_as_it_was(monkeypatch) -> None:
    def broken() -> None:
        raise cfg_mod.ConfigError("broken", "fix it")

    monkeypatch.setattr(cfg_mod, "load", broken)
    assert session.formats_in_use() == frozenset()


@pytest.mark.parametrize(
    ("formats", "expected"),
    [
        ((), "PyPI, npm, or Maven packages"),
        (("go", "cargo"), "PyPI, npm, Maven, Cargo, or Go packages"),
    ],
)
def test_the_uncertain_advice_names_the_formats_in_use(formats, expected: str) -> None:
    line = claude_code._uncertain_line("a script", formats)
    assert expected in line
    assert ("`rvs go`" in line) is bool(formats)


# ── credential guard ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "command",
    [
        "rvs composer exec env",
        "rvs composer run-script print-env",
        "rvs dotnet run -- NUGET_API_KEY",
        "rvs cargo run -- CARGO_REGISTRIES_RAVENSTASH_TOKEN",
        "rvs go run dump.go COMPOSER_AUTH",
    ],
)
def test_the_guard_covers_the_new_wrappers(command: str) -> None:
    from rvs.integrations import guard

    assert guard.check(split(command).commands, command)
    assert not guard.check(split("rvs cargo --version").commands, "rvs cargo --version")

"""`rvs art native init` and the wrappers in a pinned project."""

import json
from pathlib import Path
from typing import Any

import pytest
from rich.text import Text
from rvs import config as cfg_mod
from rvs import output
from rvs.artifacts import native_init
from rvs.artifacts.discovery import Discovery
from rvs.artifacts.targets import RegistryContext
from rvs.cli import app
from rvs.client import ApiClient, ApiError
from rvs.native import runner as native_runner
from rvs.native.pin import PinAddress, PinSource, ProjectPin
from rvs.runtime import tools as runtime_tools
from rvs.subprocesses import ChildStatus
from typer.testing import CliRunner


runner = CliRunner()
PYPI_READ = "https://pypi.example.test"
PYPI_PUSH = "https://push.pypi.example.test"
PYPI_MIRROR = "https://mirror.pypi.example.test"
NPM_READ = "https://npm.example.test"
NPM_PUSH = "https://push.npm.example.test"
NPM_MIRROR = "https://mirror.npm.example.test"
REPO_REGISTRY = f"{NPM_READ}/in/ar_xyzabcde/"
MIRROR_REGISTRY = f"{NPM_MIRROR}/o/npmjs/"
OTHER_REGISTRY = f"{NPM_READ}/in/ar_bcdefghi/"
REPO_INDEX = f"{PYPI_READ}/in/ar_xyzabcde/simple/"
TOKEN = "rvs_sltAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
SELECTION = """
[profiles.staging.accounts.ac_23456789.selected_target]
target_type = "repository"
account_ref = "ac_23456789"
stable_selector = "in/ar_xyzabcde"
display_selector = "repo:staging/repo"
namespace_realm = "internal"
namespace_ref = "in_abcdefgh"
namespace_name_cache = "staging"
repository_ref = "ar_xyzabcde"
repository_name_cache = "repo"
"""


def _config(monkeypatch: Any, tmp_path: Path, *, selected: bool = True) -> Path:
    config_dir = tmp_path / ".rvs"
    config_dir.mkdir()
    config_file = config_dir / "config.toml"
    config_file.write_text(
        f"""
schema_version = 1
default_profile = "staging"

[profiles.staging]
api_url = "https://control.example.test"
account_ref = "ac_23456789"
active_account_ref = "ac_23456789"

[profiles.staging.accounts.ac_23456789]
account_type = "personal"
account_handle = "staging"
{SELECTION if selected else ""}
[profiles.staging.native_registries.pypi]
read_base_url = "{PYPI_READ}"
push_base_url = "{PYPI_PUSH}"
mirror_base_url = "{PYPI_MIRROR}"

[profiles.staging.native_registries.npm]
read_base_url = "{NPM_READ}"
push_base_url = "{NPM_PUSH}"
mirror_base_url = "{NPM_MIRROR}"

[profiles.staging.native_registries.maven]
read_base_url = "https://maven.example.test"
push_base_url = "https://push.maven.example.test"
mirror_base_url = "https://mirror.maven.example.test"

[profiles.staging.native_registries.oci]
registry_base_url = "https://images.example.test"
""".strip(),
        encoding="utf-8",
    )
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_file)
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    monkeypatch.setenv("RVS_TOKEN", "raw-control-token")
    monkeypatch.setattr(
        ApiClient,
        "from_profile",
        staticmethod(lambda profile=None: pytest.fail("no API call expected")),
    )
    project = tmp_path / "project"
    project.mkdir()
    monkeypatch.chdir(project)
    return project


def _repository() -> cfg_mod.ArtifactTarget:
    return cfg_mod.ArtifactTarget(
        target_type="repository",
        account_ref="ac_23456789",
        stable_selector="in/ar_xyzabcde",
        display_selector="repo:staging/repo",
        namespace_realm="internal",
        namespace_ref="in_abcdefgh",
        namespace_name_cache="staging",
        repository_ref="ar_xyzabcde",
        repository_name_cache="repo",
    )


def _other_repository() -> cfg_mod.ArtifactTarget:
    return cfg_mod.ArtifactTarget(
        target_type="repository",
        account_ref="ac_23456789",
        stable_selector="in/ar_bcdefghi",
        display_selector="repo:staging/other",
        repository_ref="ar_bcdefghi",
    )


def _mirror(kind: str = "npm") -> cfg_mod.ArtifactTarget:
    source = "npmjs" if kind == "npm" else "pypiorg"
    return cfg_mod.ArtifactTarget(
        target_type="official_mirror",
        account_ref="ac_23456789",
        stable_selector=f"mirror:pm_{source}",
        display_selector=f"mirror:{source}",
        format=kind,  # type: ignore[arg-type]
        private_mirror_ref=f"pm_{source}",
        mirror_name_cache=source,
    )


# Every selector a test uses, as `discover` would resolve it.
def _target_for(value: str | None, kind: str | None) -> tuple[cfg_mod.ArtifactTarget, str]:
    if value in {None, "staging/repo", "in/ar_xyzabcde"}:
        return _repository(), "in/ar_xyzabcde"
    if value in {"staging/other", "in/ar_bcdefghi"}:
        return _other_repository(), "in/ar_bcdefghi"
    if value in {"mirror:npmjs", "mirror:pypiorg"}:
        source = value.split(":", 1)[1]
        return _mirror("npm" if source == "npmjs" else "pypi"), f"o/{source}"
    raise ValueError(f"Package target '{value}' was not found in this account")


@pytest.fixture
def discovered(monkeypatch):
    calls: list[str | None] = []

    def fake_discover(target, profile, account, kind=None, selection_formats=()):
        calls.append(target)
        if target is None and "selected" not in cfg_mod.CONFIG_FILE.read_text():
            raise ValueError("No npm target is selected.")
        found, path = _target_for(target, kind)
        formats = ("pypi", "npm") if found.target_type == "repository" else (found.format,)
        return Discovery("staging", found, formats, path)

    monkeypatch.setattr(native_init, "discover", fake_discover)
    yield calls
    output.set_json(False)


def _forbid_writes_after(monkeypatch):
    monkeypatch.setattr(
        native_init, "_write_atomic", lambda *_: pytest.fail("init wrote without consent")
    )


def _npm_project(project: Path, *, npmrc: str | None = None, lock: bool = True) -> None:
    (project / "package.json").write_text(json.dumps({"name": "demo", "version": "1.0.0"}))
    if npmrc is not None:
        (project / ".npmrc").write_text(npmrc)
    if lock:
        (project / "package-lock.json").write_text(
            json.dumps(
                {
                    "name": "demo",
                    "lockfileVersion": 3,
                    "packages": {
                        "": {"name": "demo"},
                        "node_modules/a": {
                            "version": "1.0.0",
                            "resolved": "https://registry.npmjs.org/a/-/a-1.0.0.tgz",
                            "integrity": "sha512-a",
                        },
                    },
                },
                indent=2,
            )
            + "\n"
        )


# Consent ----------------------------------------------------------------------


def test_init_without_a_terminal_or_yes_writes_nothing(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init", "--target", "staging/repo"])
    assert result.exit_code == 1, result.output
    assert "only after confirmation" in result.output
    assert not (project / ".npmrc").exists()


def test_only_a_run_that_pins_the_selection_warns_about_the_lockfile(
    monkeypatch, tmp_path, discovered
):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    lock = project / "package-lock.json"
    lock.write_text(lock.read_text().replace("https://registry.npmjs.org/", OTHER_REGISTRY))
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init"])
    assert result.exit_code == 1
    assert "pins your selection" not in result.output
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--dry-run"])
    assert result.exit_code == 0, result.output
    warning = " ".join(result.output.split())
    assert (
        "The project already uses in/ar_bcdefghi (used by 1 entry of package-lock.json); "
        "init pins your selection staging/repo instead." in warning
    )


def test_yes_without_target_or_selection_writes_nothing(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path, selected=False)
    _npm_project(project)
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init", "--yes"])
    assert result.exit_code == 1
    assert "pass --target, or select one" in result.output
    assert not (project / ".npmrc").exists()


def test_yes_never_uses_the_list_or_the_default_mirror(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path, selected=False)
    _npm_project(project)
    monkeypatch.setattr("rvs.interactive.terminal_available", lambda: True)
    monkeypatch.setattr(
        native_init, "_candidates", lambda *_: pytest.fail("--yes must not offer a list")
    )
    result = runner.invoke(app, ["art", "native", "init", "--yes"])
    assert result.exit_code == 1
    assert not (project / ".npmrc").exists()


def test_json_output_needs_yes(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["--json", "art", "native", "init", "--target", "staging/repo"])
    assert result.exit_code == 1
    assert not (project / ".npmrc").exists()


def test_interactive_run_shows_the_list_and_writes_nothing_when_declined(
    monkeypatch, tmp_path, discovered
):
    project = _config(monkeypatch, tmp_path, selected=False)
    _npm_project(project)
    monkeypatch.setattr("rvs.interactive.terminal_available", lambda: True)
    offered: list[list[str]] = []

    def candidates(state, profile, account):
        mirror = Discovery("staging", _mirror(), ("npm",), "o/npmjs")
        repo = Discovery("staging", _repository(), ("npm",), "in/ar_xyzabcde")
        return [native_init.Candidate(mirror, "your default mirror"), native_init.Candidate(repo)]

    def pick(state, items):
        offered.append([item.found.target.display_selector for item in items])
        return items[0].found

    monkeypatch.setattr(native_init, "_candidates", candidates)
    monkeypatch.setattr(native_init, "_pick", pick)
    result = runner.invoke(app, ["art", "native", "init"], input="n\n")
    assert result.exit_code == 1
    assert offered == [["mirror:npmjs", "repo:staging/repo"]]
    assert "Write these changes?" in result.output
    assert "their own account's npmjs mirror" in result.output
    assert not (project / ".npmrc").exists()
    lock = json.loads((project / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/a"]["resolved"].startswith("https://registry.npmjs.org")


def test_interactive_run_writes_after_confirmation(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path, selected=False)
    _npm_project(project)
    monkeypatch.setattr("rvs.interactive.terminal_available", lambda: True)
    mirror = Discovery("staging", _mirror(), ("npm",), "o/npmjs")
    monkeypatch.setattr(native_init, "_candidates", lambda *_: [native_init.Candidate(mirror)])
    monkeypatch.setattr(native_init, "_pick", lambda state, items: items[0].found)
    result = runner.invoke(app, ["art", "native", "init"], input="y\n")
    assert result.exit_code == 0, result.output
    npmrc = (project / ".npmrc").read_text()
    assert npmrc.splitlines()[-1] == f"registry={MIRROR_REGISTRY}"
    assert npmrc.startswith("# Ravenstash mirror of npmjs")
    lock = json.loads((project / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/a"] == {
        "version": "1.0.0",
        "resolved": f"{MIRROR_REGISTRY}a/-/a-1.0.0.tgz",
        "integrity": "sha512-a",
    }
    assert "Commit .npmrc, package-lock.json" in result.output


def test_dry_run_writes_nothing_and_needs_no_answer(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init", "--dry-run", "--target", "staging/repo"])
    assert result.exit_code == 0, result.output
    assert f"add registry={REPO_REGISTRY}" in result.output
    assert "package-lock.json: 1 package address moves to this target" in result.output
    assert "Dry run: nothing was written." in result.output
    assert not (project / ".npmrc").exists()


# Writing --------------------------------------------------------------------------


def test_yes_with_target_pins_npm_and_moves_the_lockfile(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc="fund=false\n")
    result = runner.invoke(
        app, ["art", "native", "init", "npm", "--yes", "--target", "staging/repo"]
    )
    assert result.exit_code == 0, result.output
    npmrc = (project / ".npmrc").read_text()
    assert npmrc.startswith("fund=false\n\n# Ravenstash repository staging/repo")
    assert npmrc.endswith(f"\nregistry={REPO_REGISTRY}\n")
    assert "_authToken" not in npmrc
    lock = json.loads((project / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/a"]["resolved"] == f"{REPO_REGISTRY}a/-/a-1.0.0.tgz"


def test_yes_with_a_saved_selection_pins_it(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, lock=False)
    result = runner.invoke(app, ["art", "native", "init", "--yes"])
    assert result.exit_code == 0, result.output
    assert discovered == [None]
    assert f"registry={REPO_REGISTRY}" in (project / ".npmrc").read_text()


def test_running_init_again_keeps_the_pin_and_changes_nothing(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n", lock=False)
    _forbid_writes_after(monkeypatch)
    # No --yes and no terminal: nothing to write, so nothing to confirm.
    result = runner.invoke(app, ["art", "native", "init"])
    assert result.exit_code == 0, result.output
    assert "already pinned" in result.output
    # The saved selection (a repository) never moves the project.
    assert discovered == ["mirror:npmjs"]


def test_running_init_again_offers_to_move_leftover_lockfile_entries(
    monkeypatch, tmp_path, discovered
):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={REPO_REGISTRY}\n")
    result = runner.invoke(app, ["art", "native", "init", "--yes"])
    assert result.exit_code == 0, result.output
    assert (project / ".npmrc").read_text() == f"registry={REPO_REGISTRY}\n"
    lock = json.loads((project / "package-lock.json").read_text())
    assert lock["packages"]["node_modules/a"]["resolved"] == f"{REPO_REGISTRY}a/-/a-1.0.0.tgz"


def test_switching_needs_target_and_rewrites_the_pin(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"# Ravenstash old comment\nregistry={REPO_REGISTRY}\n", lock=False)
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "mirror:npmjs"])
    assert result.exit_code == 0, result.output
    assert f"(now {REPO_REGISTRY})" in result.output
    text = (project / ".npmrc").read_text()
    assert "old comment" not in text
    assert text.endswith(f"registry={MIRROR_REGISTRY}\n")


def test_a_foreign_registry_needs_replace(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc="registry=https://corp.test/npm/\n", lock=False)
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "staging/repo"])
    assert result.exit_code == 1
    assert "--replace" in result.output
    assert (project / ".npmrc").read_text() == "registry=https://corp.test/npm/\n"
    result = runner.invoke(
        app, ["art", "native", "init", "--yes", "--target", "staging/repo", "--replace"]
    )
    assert result.exit_code == 0, result.output
    assert "corp.test" not in (project / ".npmrc").read_text()


def test_detection_lists_the_choices_when_nothing_is_found(monkeypatch, tmp_path, discovered):
    _config(monkeypatch, tmp_path)
    result = runner.invoke(app, ["art", "native", "init", "--yes"])
    assert result.exit_code == 1
    assert "uv|npm|pnpm" in result.output


def test_detection_finds_each_tool(tmp_path):
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n")
    (tmp_path / "package.json").write_text(json.dumps({"packageManager": "pnpm@10.0.0"}))
    assert native_init.detect_tools(tmp_path, []) == ["uv", "pnpm"]
    (tmp_path / "package-lock.json").write_text("{}")
    assert native_init.detect_tools(tmp_path, []) == ["uv", "pnpm", "npm"]
    with pytest.raises(native_init.InitError):
        native_init.detect_tools(tmp_path, ["yarn"])


@pytest.mark.parametrize(
    ("pyproject", "extra"),
    [
        ("[tool.poetry]\nname = 'x'\n", None),
        ("[project]\nname = 'x'\n", "poetry.lock"),
        ("[project]\nname = 'x'\n[tool.pdm]\n", None),
        # Settings for other tools only: no Python project at all.
        ("[tool.ruff]\nline-length = 100\n", None),
    ],
)
def test_detection_skips_a_pyproject_that_is_no_uv_project(tmp_path, pyproject, extra):
    (tmp_path / "pyproject.toml").write_text(pyproject)
    if extra:
        (tmp_path / extra).write_text("")
    (tmp_path / "package.json").write_text("{}")
    assert native_init.detect_tools(tmp_path, []) == ["npm"]
    # A uv.lock or a [tool.uv] table makes it one.
    (tmp_path / "uv.lock").write_text("version = 1\n")
    assert native_init.detect_tools(tmp_path, []) == ["uv", "npm"]


def _uv_project(project: Path) -> None:
    (project / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "1.0"\n')
    (project / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    )


def test_uv_pin_relocks_through_the_target_and_reports_versions(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _uv_project(project)
    runs: list[list[str]] = []

    def fake_run(tool, argv, options, **_):
        runs.append([tool, *argv])
        # init's own relock prints no notes about the pin it is writing.
        assert options.announce is False
        # The pin is written before uv relocks through it.
        assert REPO_INDEX in (project / "pyproject.toml").read_text()
        (project / "uv.lock").write_text(
            'version = 1\n[[package]]\nname = "a"\nversion = "1.1"\n'
            f'source = {{ registry = "{REPO_INDEX.rstrip("/")}" }}\n'
        )
        return ChildStatus(exit_code=0)

    monkeypatch.setattr(native_runner, "run_status", fake_run)
    result = runner.invoke(
        app, ["art", "native", "init", "uv", "--yes", "--target", "staging/repo"]
    )
    assert result.exit_code == 0, result.output
    assert runs == [["uv", "lock"]]
    assert "a: 1.0 -> 1.1" in result.output
    text = (project / "pyproject.toml").read_text()
    assert f'url = "{REPO_INDEX}"' in text
    assert f'publish-url = "{PYPI_PUSH}/in/ar_xyzabcde/"' in text


def test_a_failed_relock_restores_every_file(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _uv_project(project)
    before = {name: (project / name).read_text() for name in ("pyproject.toml", "uv.lock")}

    def failing_run(tool, argv, options, **_):
        (project / "uv.lock").write_text("partial")
        return ChildStatus(exit_code=1)

    monkeypatch.setattr(native_runner, "run_status", failing_run)
    result = runner.invoke(
        app, ["art", "native", "init", "uv", "--yes", "--target", "mirror:pypiorg"]
    )
    assert result.exit_code == 1
    assert "The project files are unchanged" in result.output
    assert {name: (project / name).read_text() for name in before} == before


def test_a_rerun_with_other_uv_indexes_changes_nothing(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    torch = "https://download.pytorch.example/whl/cpu"
    (project / "pyproject.toml").write_text(
        '[project]\nname = "demo"\nversion = "1.0"\n\n'
        f'[[tool.uv.index]]\nname = "torch"\nurl = "{torch}"\nexplicit = true\n\n'
        f'[[tool.uv.index]]\nname = "ravenstash"\nurl = "{REPO_INDEX}"\ndefault = true\n\n'
        '[tool.uv.sources]\ntorch = { index = "torch" }\n'
    )
    (project / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        f'source = {{ registry = "{REPO_INDEX.rstrip("/")}" }}\n'
        '[[package]]\nname = "torch"\nversion = "2.0"\n'
        f'source = {{ registry = "{torch}" }}\n'
    )
    monkeypatch.setattr(
        native_runner, "run_status", lambda *a, **k: pytest.fail("nothing to relock")
    )
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init", "uv", "--yes"])
    assert result.exit_code == 0, result.output
    assert "already pinned; nothing to change" in result.output


def test_init_in_a_workspace_member_pins_the_workspace(monkeypatch, tmp_path, discovered):
    root = _config(monkeypatch, tmp_path)
    (root / "pyproject.toml").write_text(
        '[project]\nname = "root"\nversion = "1.0"\n\n'
        '[tool.uv.workspace]\nmembers = ["packages/*"]\n'
    )
    (root / "uv.lock").write_text(
        'version = 1\n[[package]]\nname = "a"\nversion = "1.0"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    )
    member = root / "packages" / "lib"
    member.mkdir(parents=True)
    member_text = '[project]\nname = "lib"\n\n[tool.uv.sources]\nroot = { workspace = true }\n'
    (member / "pyproject.toml").write_text(member_text)
    monkeypatch.chdir(member)
    relocks: list[str] = []
    monkeypatch.setattr(
        native_runner,
        "run_status",
        lambda tool, argv, options, **_: relocks.append(tool) or ChildStatus(exit_code=0),
    )
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "staging/repo"])
    assert result.exit_code == 0, result.output
    # uv reads a workspace's settings and lock at its root only.
    assert f'url = "{REPO_INDEX}"' in (root / "pyproject.toml").read_text()
    assert (member / "pyproject.toml").read_text() == member_text
    assert relocks == ["uv"]


def test_a_target_without_a_detected_tool_format_names_the_tools(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _uv_project(project)
    _npm_project(project)
    _forbid_writes_after(monkeypatch)
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "mirror:npmjs"])
    assert result.exit_code == 1
    message = " ".join(result.output.split())
    assert "mirror:npmjs has no pypi format for uv." in message
    assert "rvs art native init TOOL --target mirror:npmjs" in message


def test_a_failed_write_restores_files_and_explains(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    lock = project / "package-lock.json"
    before = lock.read_text()
    real_write = native_init._write_atomic

    def write(path, text):
        if path.name == "package-lock.json":
            raise PermissionError(13, "Permission denied", str(path))
        real_write(path, text)

    monkeypatch.setattr(native_init, "_write_atomic", write)
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "staging/repo"])
    assert result.exit_code == 1
    message = " ".join(result.output.split())
    assert "Cannot write" in message and "Permission denied" in message
    assert "The project files are unchanged" in message
    assert not (project / ".npmrc").exists()
    assert lock.read_text() == before


def test_a_symlinked_config_file_keeps_its_link(tmp_path):
    real = tmp_path / "shared.npmrc"
    real.write_text("fund=false\n")
    link = tmp_path / ".npmrc"
    link.symlink_to(real)
    native_init._write_atomic(link, "registry=x\n")
    assert link.is_symlink()
    assert real.read_text() == "registry=x\n"


def test_scoped_packages_keep_their_registry(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"@acme:registry={OTHER_REGISTRY}\n")
    lock = project / "package-lock.json"
    data = json.loads(lock.read_text())
    data["packages"]["node_modules/@acme/ui"] = {
        "version": "1.0.0",
        "resolved": f"{OTHER_REGISTRY}@acme/ui/-/ui-1.0.0.tgz",
    }
    lock.write_text(json.dumps(data, indent=2) + "\n")
    result = runner.invoke(app, ["art", "native", "init", "--yes", "--target", "mirror:npmjs"])
    assert result.exit_code == 0, result.output
    packages = json.loads(lock.read_text())["packages"]
    assert packages["node_modules/a"]["resolved"] == f"{MIRROR_REGISTRY}a/-/a-1.0.0.tgz"
    assert packages["node_modules/@acme/ui"]["resolved"].startswith(OTHER_REGISTRY)
    assert "packages of a scope with its own registry in an .npmrc keep their addresses (1)" in (
        " ".join(result.output.split())
    )


def test_json_output_is_one_document_on_stdout(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project)
    result = runner.invoke(
        app, ["--json", "art", "native", "init", "--yes", "--target", "staging/repo"]
    )
    assert result.exit_code == 0, result.output
    document = json.loads(result.stdout)
    assert document["written"] == [".npmrc", "package-lock.json"]
    assert (project / ".npmrc").exists()


# Wrappers in a pinned project --------------------------------------------------------


def _wrapper_setup(monkeypatch, tmp_path, *, selected: bool = True) -> tuple[Path, list, list]:
    project = _config(monkeypatch, tmp_path, selected=selected)
    monkeypatch.setattr(runtime_tools, "npm", lambda: "/bin/npm")
    monkeypatch.setattr(runtime_tools, "require", lambda name, *, install_kind: f"/bin/{name}")
    targets: list[str | None] = []

    def fake_context(**kwargs):
        targets.append(kwargs["target"])
        kind = kwargs["kind"]
        target, path = _target_for(kwargs["target"], kind)
        endpoints = {
            "pypi": (PYPI_READ, PYPI_PUSH, PYPI_MIRROR),
            "npm": (NPM_READ, NPM_PUSH, NPM_MIRROR),
        }[kind]
        mirror = target.target_type != "repository"
        return RegistryContext(
            profile_name="staging",
            account_ref="ac_23456789",
            kind=kind,
            target=target,
            read_base_url=endpoints[2] if mirror else endpoints[0],
            push_base_url=None if mirror else endpoints[1],
            native_path=path,
            token=TOKEN,
        )

    monkeypatch.setattr(native_runner, "registry_context", fake_context)
    calls: list[dict] = []

    def fake_spawn(cmd, env, **_):
        calls.append({"cmd": cmd, "env": dict(env)})
        return ChildStatus(exit_code=0)

    monkeypatch.setattr(native_runner, "spawn_and_wait", fake_spawn)
    return project, targets, calls


def test_choose_target_order():
    pin = ProjectPin(
        PinSource("npm", Path(".npmrc"), MIRROR_REGISTRY),
        PinAddress("official_mirror", "mirror:npmjs", "o/npmjs"),
    )
    options = native_runner.NativeOptions()
    saved = _repository()
    choose = native_runner.choose_target
    assert choose(options, pin, saved, ("read",)) == native_runner.TargetChoice(
        "mirror:npmjs", "pin", pin
    )
    flagged = native_runner.NativeOptions(target="staging/repo")
    assert choose(flagged, pin, saved, ("read",)).source == "flag"
    # A pinned mirror cannot take a publish: the selection does.
    assert choose(options, pin, saved, ("publish",)).target is None
    override = native_runner.NativeOptions(native_config="override")
    assert choose(override, pin, saved, ("read",)).source == "selection"
    assert choose(override, pin, None, ("read",)).source == "pin"
    assert choose(options, None, saved, ("read",)) == native_runner.TargetChoice(None, "selection")


def test_npm_install_in_a_pinned_project_uses_the_pin_over_the_selection(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n")
    result = runner.invoke(app, ["npm", "ci"])
    assert result.exit_code == 0, result.output
    assert targets == ["mirror:npmjs"]
    cmd = calls[0]["cmd"]
    # npm itself moves registry.npmjs.org addresses to the registry; rvs adds
    # no option (another target's path would survive npm's host replacement).
    assert cmd == ["/bin/npm", "ci", "--registry", MIRROR_REGISTRY]
    assert "instead of your npm selection repo:staging/repo" in result.output
    # The leftover npmjs entry is named once, with the remedy.
    assert "rvs art native init npm" in result.output


def test_npm_publish_in_a_mirror_pinned_project_goes_to_the_selection(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n", lock=False)
    monkeypatch.setattr(native_runner, "confirm_context", lambda *a, **k: None)
    monkeypatch.setattr(
        native_runner.adapter_for("npm").__class__, "publish_items", lambda self, argv: []
    )
    result = runner.invoke(app, ["npm", "publish", "--rvs-yes"])
    assert result.exit_code == 0, result.output
    assert targets == [None]
    assert calls[0]["cmd"][:2] == ["/bin/npm", "publish"]


def test_explicit_target_in_a_pinned_project_warns_for_reads(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n")
    result = runner.invoke(app, ["npm", "--rvs-target", "staging/repo", "install", "a"])
    assert result.exit_code == 0, result.output
    # The lockfile names the pin, so npm gets the pin's credential too.
    assert targets == ["staging/repo", "mirror:npmjs"]
    env = calls[0]["env"]
    assert env["NPM_CONFIG_//npm.example.test/in/ar_xyzabcde/:_authToken"] == TOKEN
    assert env["NPM_CONFIG_//mirror.npm.example.test/o/npmjs/:_authToken"] == TOKEN
    assert "used for this command only" in result.output
    # The pin is the project's own source, not an additional one; the
    # registry.npmjs.org lockfile entry is one init would move.
    assert "outside the selected Ravenstash target" not in " ".join(result.output.split())
    assert "`rvs art native init npm` moves them" in " ".join(result.output.split())


def test_the_pin_is_not_an_additional_source(monkeypatch, tmp_path):
    project, _targets, _calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n", lock=False)
    result = runner.invoke(app, ["npm", "--rvs-target", "staging/repo", "install", "a"])
    assert result.exit_code == 0, result.output
    assert "outside the selected Ravenstash target" not in " ".join(result.output.split())


def test_override_uses_the_selection_and_says_so(monkeypatch, tmp_path):
    project, targets, _calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n", lock=False)
    result = runner.invoke(app, ["npm", "--rvs-native-config", "override", "ci"])
    assert result.exit_code == 0, result.output
    assert targets == [None, "mirror:npmjs"]
    assert "--rvs-native-config override" in result.output


def test_a_pin_on_another_environment_is_not_a_pin(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc="registry=https://npm.other.test/in/ar_xyzabcde/\n", lock=False)
    result = runner.invoke(app, ["npm", "ci"])
    assert result.exit_code == 0, result.output
    assert targets == [None]
    assert calls[0]["cmd"] == ["/bin/npm", "ci", "--registry", REPO_REGISTRY]
    assert "instead of your" not in result.output


def test_uv_keeps_the_pinned_address_exactly_as_written(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path, selected=False)
    written = REPO_INDEX.rstrip("/")
    (project / "pyproject.toml").write_text(
        f'[project]\nname = "demo"\n[[tool.uv.index]]\nname = "ravenstash"\nurl = "{written}"\ndefault = true\n'
    )
    result = runner.invoke(app, ["uv", "lock"])
    assert result.exit_code == 0, result.output
    assert targets == ["in/ar_xyzabcde"]
    env = calls[0]["env"]
    assert env["UV_DEFAULT_INDEX"] == written
    assert env["UV_INDEX_URL"] == written
    # A pin is enough without any selection, and says nothing about owners.
    assert "belongs to another account" not in result.output


def test_scoped_ravenstash_registries_get_their_own_token(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(
        project,
        npmrc=f"registry={REPO_REGISTRY}\n@acme:registry={OTHER_REGISTRY}\n@pub:registry=https://registry.npmjs.org/\n",
        lock=False,
    )
    result = runner.invoke(app, ["npm", "ci"])
    assert result.exit_code == 0, result.output
    assert targets == ["in/ar_xyzabcde", "in/ar_bcdefghi"]
    env = calls[0]["env"]
    assert env["NPM_CONFIG_//npm.example.test/in/ar_xyzabcde/:_authToken"] == TOKEN
    assert env["NPM_CONFIG_//npm.example.test/in/ar_bcdefghi/:_authToken"] == TOKEN


def test_an_unreadable_pin_does_not_stop_another_target(monkeypatch, tmp_path):
    project, targets, calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={MIRROR_REGISTRY}\n")
    resolve = native_runner.registry_context

    def context(**kwargs):
        if kwargs["target"] == "mirror:npmjs":
            targets.append(kwargs["target"])
            output.fatal("Mirror was not found or is ambiguous.")
        return resolve(**kwargs)

    monkeypatch.setattr(native_runner, "registry_context", context)
    result = runner.invoke(app, ["npm", "--rvs-target", "staging/repo", "ci"])
    assert result.exit_code == 0, result.output
    assert targets == ["staging/repo", "mirror:npmjs"]
    assert len(calls) == 1
    message = " ".join(result.output.split())
    assert "Error:" not in message
    assert (
        "This account cannot read the target this project pins (Mirror was not found or is "
        "ambiguous). Packages npm downloads from it will fail." in message
    )


def test_lockfile_addresses_init_cannot_move_get_the_general_warning(monkeypatch, tmp_path):
    project, _targets, _calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"registry={REPO_REGISTRY}\n")
    lock = project / "package-lock.json"
    data = json.loads(lock.read_text())
    data["packages"]["node_modules/a"]["resolved"] = f"{REPO_REGISTRY}a/-/a-1.0.0.tgz"
    data["packages"]["node_modules/g"] = {
        "version": "1.0.0",
        "resolved": "git+https://github.com/acme/g.git#abc",
    }
    lock.write_text(json.dumps(data))
    result = runner.invoke(app, ["npm", "ci"])
    assert result.exit_code == 0, result.output
    message = " ".join(result.output.split())
    assert "outside the selected Ravenstash target" in message
    assert "rvs art native init" not in message


def test_a_scoped_ravenstash_registry_is_no_additional_source(monkeypatch, tmp_path):
    project, _targets, _calls = _wrapper_setup(monkeypatch, tmp_path)
    _npm_project(
        project, npmrc=f"registry={REPO_REGISTRY}\n@acme:registry={OTHER_REGISTRY}\n", lock=False
    )
    result = runner.invoke(app, ["npm", "ci"])
    assert result.exit_code == 0, result.output
    assert "outside the selected Ravenstash target" not in " ".join(result.output.split())


# The list ------------------------------------------------------------------------


def _remote(ref: str, name: str, *, official: bool = True, default: bool | None = None) -> dict:
    item = {
        "ref": ref,
        "format": "npm",
        "source_type": "official" if official else "custom",
        "account": {"ref": "ac_23456789"},
    }
    if official:
        item["official_source_ref"] = name
        item["is_default"] = default
    else:
        item["name"] = name
    return item


def _repo_entry(ref: str, name: str, realm: str = "internal") -> dict:
    return {
        "ref": ref,
        "name": name,
        "formats": [{"format": "npm"}],
        "namespace": {"realm": realm, "ref": "in_abcdefgh", "name": "staging"},
        "account": {"ref": "ac_23456789"},
    }


def test_the_list_puts_hints_then_selection_then_default_mirror_first(
    monkeypatch, tmp_path, discovered
):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, npmrc=f"@acme:registry={OTHER_REGISTRY}\n")
    state = native_init._npm_state(project, ["npm"], "staging")
    assert state.hints == {"in/ar_bcdefghi": "the project .npmrc uses it for @acme"}
    monkeypatch.setattr(
        native_init,
        "_account",
        lambda profile, account: cfg_mod.AccountContext("ac_23456789", "personal"),
    )
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: object()))
    collections = {
        "private-mirrors": [
            _remote("pm_yarn", "yarnpkg", default=False),
            _remote("pm_npmjs", "npmjs", default=True),
            _remote("pm_corp", "corp", official=False),
        ],
        "repositories": [
            _repo_entry("ar_xyzabcde", "repo"),
            _repo_entry("ar_cdefghij", "web"),
            _repo_entry("ar_defghijk", "later", realm="future"),
        ],
    }
    monkeypatch.setattr(
        native_init,
        "collection_all",
        lambda client, path, params: collections[path.rsplit("/", 1)[-1]],
    )
    found = native_init._candidates(state, "staging", None)
    assert [(item.found.native_path, item.reason) for item in found] == [
        ("in/ar_bcdefghi", "the project .npmrc uses it for @acme"),
        ("in/ar_xyzabcde", "your current selection"),
        ("o/npmjs", "your default mirror"),
        ("in/ar_cdefghij", ""),
        ("o/yarnpkg", ""),
        ("c/corp", ""),
    ]

    rendered: list[str] = []

    def fake_select(*, item_count, initial_index, render, unavailable_message):
        rendered.append(Text.from_markup(render(1)).plain)
        return 1

    monkeypatch.setattr("rvs.interactive.select_index", fake_select)
    assert native_init._pick(state, found).native_path == "in/ar_xyzabcde"
    lines = rendered[0].splitlines()
    assert lines[0] == "Where should this project's npm packages come from?"
    assert lines[3].startswith("  staging/other  private repository")
    assert lines[3].endswith("the project .npmrc uses it for @acme (recommended)")
    assert lines[4].startswith("> staging/repo  private repository")
    assert lines[5].startswith("  mirror:npmjs  the npmjs mirror of whoever runs rvs")


def test_an_organization_gets_no_default_mirror_entry(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path, selected=False)
    _npm_project(project, lock=False)
    state = native_init._npm_state(project, ["npm"], "staging")
    monkeypatch.setattr(
        native_init,
        "_account",
        lambda profile, account: cfg_mod.AccountContext("ac_23456789", "organization"),
    )
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: object()))
    monkeypatch.setattr(
        native_init,
        "collection_all",
        lambda client, path, params: (
            [_remote("pm_npmjs", "npmjs", default=True)] if path.endswith("private-mirrors") else []
        ),
    )
    found = native_init._candidates(state, "staging", None)
    assert [(item.found.native_path, item.reason) for item in found] == [("o/npmjs", "")]


def test_a_selection_that_cannot_be_read_is_left_out_of_the_list(monkeypatch, tmp_path, discovered):
    project = _config(monkeypatch, tmp_path)
    _npm_project(project, lock=False)
    state = native_init._npm_state(project, ["npm"], "staging")
    resolve = native_init.discover

    def discover(target, profile, account, kind=None, selection_formats=()):
        if target is None:
            raise ApiError(404, {"code": "RepositoryNotFound", "message": "Not found"})
        return resolve(target, profile, account, kind, selection_formats)

    monkeypatch.setattr(native_init, "discover", discover)
    monkeypatch.setattr(
        native_init,
        "_account",
        lambda profile, account: cfg_mod.AccountContext("ac_23456789", "personal"),
    )
    monkeypatch.setattr(ApiClient, "from_profile", staticmethod(lambda profile=None: object()))
    monkeypatch.setattr(
        native_init,
        "collection_all",
        lambda client, path, params: (
            [_remote("pm_npmjs", "npmjs", default=True)] if path.endswith("private-mirrors") else []
        ),
    )
    warnings: list[str] = []
    monkeypatch.setattr(output, "warn", warnings.append)
    found = native_init._candidates(state, "staging", None)
    assert [(item.found.native_path, item.reason) for item in found] == [
        ("o/npmjs", "your default mirror")
    ]
    assert warnings == ["Your npm selection cannot be read; choose another target."]

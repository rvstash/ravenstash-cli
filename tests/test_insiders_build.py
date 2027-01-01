"""Insiders dev builds: rvs-insiders built from the insiders branch, never over rvs.

The insiders-build workflow builds a commit of the insiders branch with the
insiders identity, attests the archives, and keeps them as an expiring Actions
artifact. These tests hold the workflow, the shared target builder, the build
scripts, and the two install scripts to that contract.
"""

import hashlib
import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml
from rvs import identity
from rvs.installations import platform_target


ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SCRIPTS = ROOT / "packaging" / "scripts"
INSIDERS = identity.CHANNELS["insiders"]
TARGETS = {
    "linux-amd64": ("ubuntu-24.04", "glibc", "amd64", "linux-amd64.tar.gz"),
    "linux-arm64": ("ubuntu-24.04-arm", "glibc", "arm64", "linux-arm64.tar.gz"),
    "macos-arm64": ("macos-15", "portable", "arm64", "macos-arm64.tar.gz"),
    "macos-amd64": ("macos-15-intel", "portable", "amd64", "macos-amd64.tar.gz"),
    "windows-amd64": ("windows-2022", "portable", "amd64", "windows-amd64.zip"),
}
VERSION = "${{ needs.prepare.outputs.version }}"

_spec = importlib.util.spec_from_file_location(
    "prepare_test_build", SCRIPTS / "prepare_test_build.py"
)
assert _spec is not None and _spec.loader is not None
prepare_test_build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(prepare_test_build)


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _read(relative: str) -> str:
    return (ROOT / relative).read_text(encoding="utf-8")


# ── Version ───────────────────────────────────────────────────────────────────


def test_insiders_builds_order_after_the_stable_release_they_build_on() -> None:
    base = prepare_test_build.next_minor("0.24.0")
    version = prepare_test_build.derive_version(base, "0" * 40, "7")

    assert base == "0.25.0"
    assert version == "0.25.0.dev7+g00000000"
    assert prepare_test_build.next_minor("1.9.3") == "1.10.0"
    # main can carry a release candidate between releases.
    assert prepare_test_build.next_minor("0.25.0rc2") == "0.26.0"


@pytest.mark.parametrize("version", ["0.24", "0.24.0rc0", "0.25.0.dev1+g00000000", "v0.24.0"])
def test_next_minor_requires_a_release_version(version: str) -> None:
    with pytest.raises(ValueError):
        prepare_test_build.next_minor(version)


# ── Workflow ──────────────────────────────────────────────────────────────────


def test_insiders_build_is_dispatched_from_main_for_an_insiders_commit() -> None:
    workflow = _workflow("insiders-build.yml")
    triggers = workflow[True]
    prepare = workflow["jobs"]["prepare"]
    script = prepare["steps"][1]["run"]

    assert list(triggers) == ["workflow_dispatch"]
    assert workflow["permissions"] == {"contents": "read"}
    # The workflow's own commit, with every branch, and no stored credentials.
    assert "ref" not in prepare["steps"][0]["with"]
    assert prepare["steps"][0]["with"] == {"persist-credentials": False, "fetch-depth": 0}
    assert 'test "$GITHUB_REF" = refs/heads/main' in script
    assert 'tip="$(git rev-parse refs/remotes/origin/insiders)"' in script
    assert 'git merge-base --is-ancestor "$source_sha" "$tip"' in script
    assert "prepare_test_build.py next-minor" in script
    assert "prepare_test_build.py derive" in script
    # Re-running every job would resolve the insiders tip again.
    assert 'if [[ "$GITHUB_RUN_ATTEMPT" != 1 ]]; then' in script


def test_insiders_build_builds_five_portable_targets_with_the_insiders_identity() -> None:
    jobs = _workflow("insiders-build.yml")["jobs"]
    builds = {name: job for name, job in jobs.items() if "uses" in job}

    assert set(builds) == set(TARGETS)
    for name, job in builds.items():
        runner, kind, architecture, archive = TARGETS[name]
        assert job["uses"] == "./.github/workflows/_build-release-target.yml"
        assert job["needs"] == "prepare"
        assert "if" not in job
        assert job["with"] == {
            "source_sha": "${{ needs.prepare.outputs.source_sha }}",
            "version": VERSION,
            "version_override": VERSION,
            "channel": "insiders",
            "artifact_prefix": f"{INSIDERS.asset_stem}-target",
            "target": name,
            "runner": runner,
            "kind": kind,
            "architecture": architecture,
            "artifact_paths": f"dist/release/{INSIDERS.asset_stem}-v{VERSION}-{archive}",
        }


def test_insiders_build_attests_without_running_source_code() -> None:
    jobs = _workflow("insiders-build.yml")["jobs"]
    attest = jobs["attest"]
    uses = [step.get("uses", "") for step in attest["steps"]]

    assert set(attest["needs"]) == {"prepare", *TARGETS}
    assert attest["permissions"] == {
        "contents": "read",
        "id-token": "write",
        "attestations": "write",
    }
    assert not any(action.startswith("actions/checkout@") for action in uses)
    assert all(re.fullmatch(r"[\w-]+/[\w-]+@[0-9a-f]{40}", action) for action in uses if action)
    (attestation,) = [
        step for step in attest["steps"] if "attest-build-provenance" in step.get("uses", "")
    ]
    assert attestation["with"]["subject-path"].split() == [
        "build/insiders/*.tar.gz",
        "build/insiders/*.zip",
        "build/insiders/*-checksums.txt",
        "build/insiders/source-identity.txt",
    ]
    names = [step.get("name") for step in attest["steps"]]
    assert names.index("Check the archives hold only insiders commands") < names.index(
        "Attest build provenance"
    )
    (check,) = [
        step for step in attest["steps"] if step.get("name", "").startswith("Check the archives")
    ]
    assert "grep -qv '^[-d]' <<<\"$listing\"" in check["run"]
    (upload,) = [step for step in attest["steps"] if "upload-artifact" in step.get("uses", "")]
    assert upload["with"]["name"] == f"{INSIDERS.asset_stem}-build-{VERSION}"
    assert upload["with"]["retention-days"] == 30
    # Only the attest job holds more than read access.
    for name, job in jobs.items():
        if name != "attest":
            assert "permissions" not in job


def test_the_workflow_not_the_source_selects_the_channel() -> None:
    builder = _workflow("_build-release-target.yml")
    steps = builder["jobs"]["build"]["steps"]
    names = [step["name"] for step in steps]
    select = steps[names.index("Select the insiders release channel")]

    assert builder[True]["workflow_call"]["inputs"]["channel"]["default"] == "stable"
    assert select["if"] == "inputs.channel == 'insiders'"
    assert "packaging/scripts/apply_channel.py insiders" in select["run"]
    # Every later step reads the identity the channel selected.
    assert names.index("Select the insiders release channel") < names.index("Load release identity")
    assert "Refuse an unknown release channel" in names
    glibc = steps[names.index("Build and exercise glibc package")]
    # The trusted input, not the source's identity, decides the package check.
    assert glibc["env"]["CHANNEL"] == "${{ inputs.channel }}"
    assert 'test "$CHANNEL" = stable || exit 0' in glibc["run"]


def test_release_and_test_builds_start_from_an_empty_dependency_cache() -> None:
    steps = _workflow("_build-release-target.yml")["jobs"]["build"]["steps"]
    (uv,) = [step for step in steps if step.get("uses", "").startswith("astral-sh/setup-uv@")]

    assert uv["with"]["enable-cache"] is False
    assert "cache-dependency-glob" not in uv["with"]


def test_only_the_stable_channel_builds_a_debian_package() -> None:
    artifacts = _read("packaging/scripts/build-release-artifacts.sh")
    deb = _read("packaging/scripts/build-deb.sh")

    assert (
        'if [[ "$RAVENSTASH_CLI_CHANNEL" == stable ]]; then\n  RAVENSTASH_CLI_VERSION' in artifacts
    )
    assert artifacts.index('if [[ "$RAVENSTASH_CLI_CHANNEL" != stable ]]; then\n  exit 0') < (
        artifacts.index('cp "dist/packages/')
    )
    assert 'if [[ "$RAVENSTASH_CLI_CHANNEL" != stable ]]; then' in deb


# ── Build scripts with the insiders profile ───────────────────────────────────


def _insiders_tree(tmp_path: Path) -> Path:
    """A source tree switched to the insiders channel, as the workflow switches it."""
    source = tmp_path / "source"
    shutil.copytree(ROOT / "rvs", source / "rvs", ignore=shutil.ignore_patterns("__pycache__"))
    (source / "packaging").mkdir()
    shutil.copytree(
        SCRIPTS, source / "packaging" / "scripts", ignore=shutil.ignore_patterns("__pycache__")
    )
    for profile in ("identity.env", "identity-insiders.env"):
        shutil.copy2(ROOT / "packaging" / profile, source / "packaging" / profile)
    (source / "pyproject.toml").write_text('[project]\nversion = "0.15.4"\n', encoding="utf-8")
    for document in ("README.md", "LICENSE", "NOTICE"):
        (source / document).write_text("document\n", encoding="utf-8")
    subprocess.run(
        [sys.executable, str(SCRIPTS / "apply_channel.py"), "insiders", "--root", str(source)],
        check=True,
    )
    return source


_FAKE_PYINSTALLER = """\
import sys
from pathlib import Path

identity = dict(
    line.split("=", 1)
    for line in Path("packaging/identity.env").read_text(encoding="utf-8").splitlines()
    if line and not line.startswith("#")
)
command = identity["RAVENSTASH_CLI_COMMAND"]
bundle = Path(sys.argv[sys.argv.index("--distpath") + 1]) / command
(bundle / "_internal" / "cryptography").mkdir(parents=True)
launcher = bundle / command
launcher.write_text(
    "#!/bin/sh\\n"
    'case "$1" in\\n'
    "  --version) printf 'Ravenstash CLI Insiders 0.15.4\\\\n' ;;\\n"
    "  auth) exit 1 ;;\\n"
    "esac\\n",
    encoding="utf-8",
)
launcher.chmod(0o755)
"""


@pytest.mark.skipif(os.name == "nt", reason="the stand-in launcher is a POSIX shell script")
def test_portable_insiders_build_ships_only_insiders_commands(tmp_path: Path) -> None:
    source = _insiders_tree(tmp_path)
    freezer = tmp_path / "freezer" / "PyInstaller"
    freezer.mkdir(parents=True)
    (freezer / "__init__.py").write_text("", encoding="utf-8")
    (freezer / "__main__.py").write_text(_FAKE_PYINSTALLER, encoding="utf-8")
    environment = os.environ | {
        "PYTHONPATH": os.pathsep.join([str(tmp_path / "freezer"), str(source)]),
        "SOURCE_DATE_EPOCH": "0",
    }
    scripts = source / "packaging" / "scripts"
    target = platform_target()
    root = f"{INSIDERS.asset_stem}-v0.15.4-{target}"

    built = subprocess.run(
        [sys.executable, str(scripts / "build_portable.py")],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        cwd=source,
    )

    assert built.returncode == 0, built.stderr
    archive = source / "dist" / "release" / f"{root}.tar.gz"
    with tarfile.open(archive, "r:gz") as bundle:
        executables = sorted(
            Path(member.name).name
            for member in bundle.getmembers()
            if member.isreg() and member.mode & 0o111 and Path(member.name).parent == Path(root)
        )
    assert executables == sorted(INSIDERS.executables)
    assert not set(executables) & set(identity.CHANNELS["stable"].executables)

    smoked = subprocess.run(
        [
            sys.executable,
            str(scripts / "smoke_portable.py"),
            str(source / "build" / "release" / root),
        ],
        check=False,
        capture_output=True,
        text=True,
        env=environment,
        cwd=source,
    )
    assert smoked.returncode == 0, smoked.stderr
    assert "Ravenstash CLI Insiders 0.15.4" in smoked.stdout


def test_smoke_test_refuses_a_bundle_whose_cli_has_another_channel(tmp_path: Path) -> None:
    source = _insiders_tree(tmp_path)
    # The packaging profile says insiders, the CLI module still says stable.
    shutil.copy2(ROOT / "rvs" / "identity.py", source / "rvs" / "identity.py")

    refused = subprocess.run(
        [sys.executable, str(source / "packaging" / "scripts" / "smoke_portable.py"), "unused"],
        check=False,
        capture_output=True,
        text=True,
        env=os.environ | {"PYTHONPATH": str(source)},
        cwd=source,
    )

    assert refused.returncode == 1
    assert "name different executables" in refused.stderr


# ── Install scripts ───────────────────────────────────────────────────────────


def test_install_scripts_pin_the_insiders_identity() -> None:
    shell = _read("packaging/install-insiders.sh")
    windows = _read("packaging/install-insiders.ps1")
    repository = "rvstash/ravenstash-cli"

    assert f'readonly repository="{repository}"' in shell
    assert 'readonly workflow_path=".github/workflows/insiders-build.yml"' in shell
    assert f'readonly asset_stem="{INSIDERS.asset_stem}"' in shell
    assert f'readonly command_name="{INSIDERS.command}"' in shell
    assert f'$Repository = "{repository}"' in windows
    assert '$WorkflowPath = ".github/workflows/insiders-build.yml"' in windows
    assert f'$AssetStem = "{INSIDERS.asset_stem}"' in windows
    assert f'$CommandName = "{INSIDERS.command}"' in windows


def test_install_scripts_accept_only_successful_main_runs_and_matching_archives() -> None:
    shell = _read("packaging/install-insiders.sh")
    windows = _read("packaging/install-insiders.ps1")

    assert '"${workflow_path} main workflow_dispatch success"' in shell
    assert '$run.head_branch -cne "main"' in windows
    # A tag named main must not pass for the branch.
    assert "compare/refs/heads/main...${run_sha}" in shell
    assert "compare/refs/heads/main...$($run.head_sha)" in windows
    assert "sha256_check" in shell
    assert "Get-FileHash -Algorithm SHA256" in windows
    # The attestation is mandatory and bound to the workflow on main.
    assert (
        '--cert-identity "https://github.com/${repository}/${workflow_path}@refs/heads/main"'
        in (shell)
    )
    assert (
        '--cert-identity "https://github.com/$Repository/$WorkflowPath@refs/heads/main"' in windows
    )
    for script in (shell, windows):
        assert "--source-ref refs/heads/main" in script
        assert "--deny-self-hosted-runners" in script
        assert "--signer-workflow" not in script
    # A failed check stops the install; it never only warns.
    assert "cannot verify attestations" not in windows
    assert "Verifying an insiders build needs GitHub CLI 2.68 or later" in windows


def test_test_builds_refuse_commits_outside_the_repository() -> None:
    prepare = _workflow("test-build.yml")["jobs"]["prepare"]["steps"][1]["run"]

    assert 'git branch --remotes --contains "$SOURCE_SHA"' in prepare


def test_shell_installer_links_only_insiders_commands() -> None:
    shell = _read("packaging/install-insiders.sh")

    assert 'for executable in "$archive_root"/*rvs-insiders; do' in shell
    # Old builds are removed only by version name, never by directory listing alone.
    assert '"$name" =~ $version_pattern' in shell
    assert (
        'fail "${link} exists and was not installed by this script; inspect it and remove it"'
        in shell
    )
    for name in identity.CHANNELS["stable"].executables:
        assert f'/{name}"' not in shell
        assert f"{name}.exe" not in _read("packaging/install-insiders.ps1")


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")
def test_shell_installer_passes_shellcheck() -> None:
    subprocess.run(["shellcheck", str(ROOT / "packaging" / "install-insiders.sh")], check=True)


# ── Shell installer behaviour ─────────────────────────────────────────────────

# The shebang names bash itself: a build sandbox, such as Nix's, has no /usr/bin/env.
_FAKE_GH = """\
#!{bash}
set -euo pipefail
printf '%s\\n' "$*" >> "$FAKE_GH_LOG"
case "$1 ${2:-}" in
  "api repos/rvstash/ravenstash-cli/actions/workflows/"*) echo 42 ;;
  "api repos/rvstash/ravenstash-cli/actions/runs/42") echo "$FAKE_GH_RUN" ;;
  "api repos/rvstash/ravenstash-cli/compare/"*) echo "$FAKE_GH_COMPARE" ;;
  "run download") cp -R "$FAKE_GH_ARTIFACTS"/. "${@: -1}/" ;;
  "attestation verify")
    if [[ "${3:-}" == --help ]]; then echo "${FAKE_GH_HELP:---source-ref string}"; exit 0; fi
    exit "$FAKE_GH_ATTESTATION" ;;
  *) echo "unexpected gh $*" >&2; exit 2 ;;
esac
"""
VERSION_UNDER_TEST = "0.25.0.dev42+g0123abcd"
GOOD_RUN = ".github/workflows/insiders-build.yml main workflow_dispatch success " + "a" * 40


def _installer_platform() -> str | None:
    if os.name == "nt" or shutil.which("bash") is None:
        return None
    target = platform_target()
    supported = {"linux-amd64", "linux-arm64", "macos-amd64", "macos-arm64"}
    return target if target in supported else None


def _installer_fixture(tmp_path: Path, version: str = VERSION_UNDER_TEST) -> dict[str, str]:
    """A stand-in gh that serves one insiders build of ``version`` for this platform."""
    target = _installer_platform()
    assert target is not None
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    gh = tools / "gh"
    gh.write_text(_FAKE_GH.replace("{bash}", str(shutil.which("bash")), 1), encoding="utf-8")
    gh.chmod(0o755)
    artifacts = tmp_path / "artifacts"
    shutil.rmtree(artifacts, ignore_errors=True)
    build = artifacts / f"{INSIDERS.asset_stem}-build-{version}"
    build.mkdir(parents=True)
    root = f"{INSIDERS.asset_stem}-v{version}-{target}"
    bundle = tmp_path / "bundle" / root
    shutil.rmtree(bundle.parent, ignore_errors=True)
    bundle.mkdir(parents=True)
    for name in INSIDERS.executables:
        launcher = bundle / name
        launcher.write_text(
            f"#!/bin/sh\necho 'Ravenstash CLI Insiders {version}'\n", encoding="utf-8"
        )
        launcher.chmod(0o755)
    archive = build / f"{root}.tar.gz"
    with tarfile.open(archive, "w:gz") as output:
        output.add(bundle, arcname=root)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (build / f"{INSIDERS.asset_stem}-v{version}-checksums.txt").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8"
    )
    return {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "FAKE_GH_LOG": str(tmp_path / "gh.log"),
        "FAKE_GH_RUN": GOOD_RUN,
        "FAKE_GH_COMPARE": "behind",
        "FAKE_GH_ARTIFACTS": str(artifacts),
        "FAKE_GH_ATTESTATION": "0",
        "RVS_INSIDERS_INSTALL_ROOT": str(tmp_path / "root"),
        "RVS_INSIDERS_INSTALL_BIN_DIR": str(tmp_path / "links"),
    }


def _install(environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
    inherited = {key: value for key, value in os.environ.items() if not key.startswith("RVS_")}
    return subprocess.run(
        ["bash", str(ROOT / "packaging" / "install-insiders.sh")],
        check=False,
        capture_output=True,
        text=True,
        env=inherited | environment,
    )


installer = pytest.mark.skipif(
    _installer_platform() is None, reason="the shell installer runs on glibc Linux and macOS"
)


@installer
def test_shell_installer_installs_verified_builds_beside_stable(tmp_path: Path) -> None:
    environment = _installer_fixture(tmp_path)
    links = tmp_path / "links"
    links.mkdir()
    (links / "rvs").write_text("stable", encoding="utf-8")

    installed = _install(environment)

    assert installed.returncode == 0, installed.stderr
    assert f"Ravenstash CLI Insiders {VERSION_UNDER_TEST}" in installed.stdout
    assert sorted(path.name for path in links.iterdir()) == sorted(("rvs", *INSIDERS.executables))
    assert (links / "rvs").read_text(encoding="utf-8") == "stable"
    root = tmp_path / "root"
    assert (root / "current").resolve() == (root / VERSION_UNDER_TEST).resolve()
    calls = Path(environment["FAKE_GH_LOG"]).read_text(encoding="utf-8").splitlines()
    (verify,) = [
        call for call in calls if call.startswith("attestation verify") and "--help" not in call
    ]
    assert "/.github/workflows/insiders-build.yml@refs/heads/main" in verify
    assert "--source-ref refs/heads/main" in verify

    # A newer build keeps the one it replaced for rollback and drops older ones.
    for version in ("0.25.0.dev43+g0123abce", "0.25.0.dev44+g0123abcf"):
        assert _install(_installer_fixture(tmp_path, version)).returncode == 0
    assert sorted(path.name for path in root.iterdir() if not path.name.startswith(".")) == [
        "0.25.0.dev43+g0123abce",
        "0.25.0.dev44+g0123abcf",
        "current",
    ]


@installer
@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"FAKE_GH_RUN": GOOD_RUN.replace(" main ", " insiders ")},
            "is not a successful insiders build on main",
        ),
        ({"FAKE_GH_COMPARE": "diverged"}, "which is not on main"),
        ({"FAKE_GH_ATTESTATION": "1"}, "attestation"),
    ],
)
def test_shell_installer_refuses_unverified_builds(
    tmp_path: Path, change: dict[str, str], message: str
) -> None:
    refused = _install(_installer_fixture(tmp_path) | change)

    assert refused.returncode == 1
    assert message in refused.stderr
    assert not (tmp_path / "root").exists()


@installer
def test_shell_installer_needs_a_gh_that_pins_the_source_ref(tmp_path: Path) -> None:
    refused = _install(_installer_fixture(tmp_path) | {"FAKE_GH_HELP": "--signer-workflow string"})

    assert refused.returncode == 1
    assert "GitHub CLI 2.68 or later" in refused.stderr


@installer
def test_shell_installer_refuses_a_launcher_that_is_a_link(tmp_path: Path) -> None:
    environment = _installer_fixture(tmp_path)
    (archive,) = Path(environment["FAKE_GH_ARTIFACTS"]).glob("*/*.tar.gz")
    bundle = next((tmp_path / "bundle").iterdir())
    (bundle / INSIDERS.command).unlink()
    (bundle / INSIDERS.command).symlink_to("/bin/sh")
    with tarfile.open(archive, "w:gz") as output:
        output.add(bundle, arcname=bundle.name)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (checksums,) = archive.parent.glob("*-checksums.txt")
    checksums.write_text(f"{digest}  {archive.name}\n", encoding="utf-8")

    refused = _install(environment)

    assert refused.returncode == 1
    assert f"the archive's {INSIDERS.command} is a link" in refused.stderr
    assert not (tmp_path / "links").exists() or not list((tmp_path / "links").iterdir())


@installer
def test_reinstalling_the_current_build_keeps_the_rollback_build(tmp_path: Path) -> None:
    root = tmp_path / "root"
    for version in ("0.25.0.dev43+g0123abce", "0.25.0.dev44+g0123abcf", "0.25.0.dev44+g0123abcf"):
        assert _install(_installer_fixture(tmp_path, version)).returncode == 0

    assert sorted(path.name for path in root.iterdir() if not path.name.startswith(".")) == [
        "0.25.0.dev43+g0123abce",
        "0.25.0.dev44+g0123abcf",
        "current",
    ]


@installer
def test_shell_installer_refuses_a_tampered_archive(tmp_path: Path) -> None:
    environment = _installer_fixture(tmp_path)
    (archive,) = Path(environment["FAKE_GH_ARTIFACTS"]).glob("*/*.tar.gz")
    archive.write_bytes(archive.read_bytes() + b"tampered")

    refused = _install(environment)

    assert refused.returncode == 1
    assert "SHA-256 mismatch" in refused.stderr


@installer
def test_shell_installer_never_writes_into_a_foreign_root(tmp_path: Path) -> None:
    environment = _installer_fixture(tmp_path)
    foreign = tmp_path / "root"
    (foreign / "0.24.0").mkdir(parents=True)
    (foreign / "keep").write_text("keep", encoding="utf-8")

    refused = _install(environment)

    assert refused.returncode == 1
    assert "was not created by this script" in refused.stderr
    assert sorted(path.name for path in foreign.iterdir()) == ["0.24.0", "keep"]


@installer
def test_shell_installer_links_and_switches_nothing_when_a_command_is_taken(tmp_path: Path) -> None:
    environment = _installer_fixture(tmp_path)
    links = tmp_path / "links"
    links.mkdir()
    taken = links / INSIDERS.executables[-1]
    taken.write_text("someone else's", encoding="utf-8")

    refused = _install(environment)

    assert refused.returncode == 1
    assert "was not installed by this script" in refused.stderr
    assert [path.name for path in links.iterdir()] == [taken.name]
    root = tmp_path / "root"
    assert not (root / "current").exists()
    assert not [path for path in root.iterdir() if path.name.startswith(".staging-")]

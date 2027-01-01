"""The Composer part of `rvs art package publish`: the files, the rules, and the version."""

import json
import os
import subprocess
import sys
import zipfile
from typing import TYPE_CHECKING

import pytest
from code_support import needs_git
from rvs.artifacts.package_publish import composer as composer_module
from rvs.artifacts.package_publish.composer import ComposerPublisher
from rvs.artifacts.package_publish.model import PackageError


if TYPE_CHECKING:
    from pathlib import Path

    from rvs.artifacts.package_publish.model import PreparedPackage


# What `composer archive --format=zip` does with the directory it runs in, without the rules
# of `.gitattributes` and `archive.exclude`. It writes its arguments and environment down.
PROGRAM = """
import json, os, sys, zipfile
from pathlib import Path
options = dict(arg.lstrip("-").split("=", 1) for arg in sys.argv[2:] if "=" in arg)
record = {"arguments": [arg for arg in sys.argv[1:] if not arg.startswith("--dir=")]}
record["version"] = os.environ.get("COMPOSER_ROOT_VERSION")
record["manifest"] = os.environ.get("COMPOSER")
Path(__file__).with_name("record.json").write_text(json.dumps(record))
if Path("fails").exists():
    sys.exit("No archiver found to support zip format")
with zipfile.ZipFile(Path(options["dir"], options["file"] + ".zip"), "w") as archive:
    archive.mkdir("empty")
    for file in sorted(Path().rglob("*")):
        if file.is_file() and ".git" not in file.parts:
            archive.write(file)
"""
MANIFEST = {"name": "acme/lib", "autoload": {"psr-4": {"Acme\\Lib\\": "src/"}}}


def _write(directory: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        file = directory / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content, encoding="utf-8", newline="")
    return directory


def _git(directory: Path, *arguments: str) -> None:
    subprocess.run(
        [
            *("git", "-c", "user.name=T", "-c", "user.email=t@example.test"),
            *("-c", "commit.gpgsign=false", "-c", "core.hooksPath=", *arguments),
        ],
        cwd=directory,
        check=True,
        capture_output=True,
        env={**os.environ, "GIT_COMMITTER_DATE": "2026-12-01T10:20:30Z"},
    )


@pytest.fixture
def program(monkeypatch, tmp_path) -> Path:
    if os.name == "nt":
        pytest.skip("the composer of the test is a shell script")
    folder = tmp_path / "bin"
    _write(folder, {"composer.py": PROGRAM})
    file = folder / "composer"
    file.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{folder}/composer.py" "$@"\n')
    file.chmod(0o700)
    monkeypatch.setattr(composer_module, "find_program", lambda name: str(file))
    monkeypatch.setenv("COMPOSER", "other.json")
    return folder


@pytest.fixture
def package(tmp_path, monkeypatch) -> Path:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    return _write(
        tmp_path / "source",
        {"composer.json": json.dumps(MANIFEST), "src/A.php": "<?php\n", "src/é.txt": "x"},
    )


def _prepare(source: Path, version: str | None = "1.2.0") -> PreparedPackage:
    temp_dir = source.parent / "packed"
    temp_dir.mkdir(exist_ok=True)
    return ComposerPublisher().prepare(source, version, temp_dir)


def _names(archive: Path) -> list[str]:
    with zipfile.ZipFile(archive) as packed:
        return sorted(packed.namelist())


# ── a directory ───────────────────────────────────────────────────────────────


def test_composer_packs_a_directory(program, package) -> None:
    prepared = _prepare(package)

    assert (prepared.name, prepared.version) == ("acme/lib", "1.2.0")
    assert prepared.upload_path == "acme/lib/1.2.0.zip"
    assert prepared.notes == ()
    assert _names(prepared.archive) == ["composer.json", "empty/", "src/A.php", "src/é.txt"]
    # An empty directory is no file.
    assert prepared.file_count == 3
    assert json.loads((program / "record.json").read_text(encoding="utf-8")) == {
        "arguments": ["archive", "--no-interaction", "--format=zip", "--file=package"],
        # Composer does not have to guess it, and the archive has composer.json.
        "version": "1.2.0",
        "manifest": None,
    }


@needs_git
def test_what_git_does_not_track_is_never_published(program, package) -> None:
    _write(package, {".gitignore": ".env\nvendor\n"})
    (package / "bin").mkdir()
    (package / "bin" / "tool").symlink_to("../src/A.php")
    _git(package, "init", "--quiet", "--initial-branch=main")
    _git(package, "add", "--all")
    _git(package, "commit", "--quiet", "--message", "one")
    _write(package, {".env": "PASSWORD=x", "vendor/composer/installed.json": "[]"})
    (package / "src" / "A.php").chmod(0o755)
    _git(package, "config", "core.fileMode", "false")

    prepared = _prepare(package)

    tracked = [".gitignore", "bin/tool", "composer.json", "src/A.php", "src/é.txt"]
    assert _names(prepared.archive) == tracked
    assert prepared.notes == ("left out, because Git does not track it: 2 files, such as .env",)
    with zipfile.ZipFile(prepared.archive) as packed:
        members = {member.filename: member for member in packed.infolist()}
    # The time of the commit, as in the packages of Packagist.
    assert {member.date_time for member in members.values()} == {(2026, 12, 1, 10, 20, 30)}
    assert members["src/A.php"].external_attr >> 16 & 0o777 == 0o755
    assert members["composer.json"].external_attr >> 16 & 0o777 == 0o644

    first = prepared.archive.read_bytes()
    os.utime(package / "src" / "A.php", (1_700_000_000, 1_700_000_000))
    # The same files are the same archive, so a repeated command does no harm.
    assert _prepare(package).archive.read_bytes() == first


@needs_git
def test_a_changed_directory_keeps_the_times_of_its_files(program, package) -> None:
    _git(package, "init", "--quiet", "--initial-branch=main")
    _git(package, "add", "--all")
    # Before the first commit too.
    assert _prepare(package).notes == ("the directory has uncommitted changes",)
    _git(package, "commit", "--quiet", "--message", "one")
    _write(package, {"src/A.php": "<?php // changed\n", "new.php": "<?php\n"})

    prepared = _prepare(package)

    assert prepared.notes == (
        "the directory has uncommitted changes",
        "left out, because Git does not track it: 1 file, such as new.php",
    )
    with zipfile.ZipFile(prepared.archive) as packed:
        assert packed.read("src/A.php") == b"<?php // changed\n"
        assert packed.getinfo("src/A.php").date_time > (2026, 12, 1, 10, 20, 30)


@needs_git
def test_a_manifest_that_git_does_not_track_is_refused(program, package) -> None:
    _git(package, "init", "--quiet", "--initial-branch=main")
    _git(package, "add", "src")
    with pytest.raises(PackageError, match=r"Git does not track composer\.json"):
        _prepare(package)
    assert not (program / "record.json").exists()


def test_installed_packages_in_the_archive_are_named(program, package) -> None:
    _write(package, {"vendor/composer/installed.json": "[]"})
    [note] = _prepare(package).notes
    assert "`archive.exclude`" in note


def test_a_failure_shows_what_composer_said(program, package) -> None:
    _write(package, {"fails": ""})
    with pytest.raises(PackageError, match="No archiver found to support zip format"):
        _prepare(package)


def test_without_composer_a_zip_file_is_asked_for(monkeypatch, package) -> None:
    monkeypatch.setattr(composer_module, "find_program", lambda name: None)
    with pytest.raises(PackageError, match="git archive --format=zip"):
        _prepare(package)
    with pytest.raises(PackageError, match=r"has no composer\.json"):
        _prepare(package / "src")


# ── a ZIP file ────────────────────────────────────────────────────────────────


def _zip(directory: Path, files: dict[str, str]) -> Path:
    path = directory / "lib.zip"
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return path


@pytest.mark.parametrize(
    "files",
    [
        {"composer.json": json.dumps(MANIFEST), "deep/composer.json": "{}"},
        {"lib-1f2e/composer.json": json.dumps(MANIFEST), "lib-1f2e/src/": ""},
        {
            "lib-1f2e/composer.json": json.dumps(MANIFEST),
            "__MACOSX/._lib-1f2e": "",
            ".DS_Store": "",
        },
    ],
)
def test_a_zip_file_is_published_as_it_is(tmp_path, files: dict[str, str]) -> None:
    source = _zip(tmp_path, files)
    assert ComposerPublisher().recognizes_archive(list(files))
    prepared = _prepare(source, "v1.2.0")
    assert prepared.archive == source
    assert (prepared.name, prepared.version) == ("acme/lib", "v1.2.0")
    assert prepared.file_count == sum(not name.endswith("/") for name in files)


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"src/A.php": ""}, r"has no composer\.json, neither"),
        ({"a/composer.json": "{}", "b/x": ""}, r"has no composer\.json, neither"),
        ({"composer.json": "{"}, "is not valid JSON"),
        ({"composer.json": "[]"}, "is not a JSON object"),
        ({"composer.json": "{}"}, "has no `name`"),
        ({"composer.json": '{"name": "Acme/Lib"}'}, "lower-case letters"),
        ({"composer.json": '{"name": "lib"}'}, "vendor/package"),
        ({"composer.json": " " * (1024 * 1024 + 1)}, "larger than 1 MiB"),
    ],
)
def test_a_zip_file_that_is_no_package_is_refused(tmp_path, files, message: str) -> None:
    with pytest.raises(PackageError, match=message):
        _prepare(_zip(tmp_path, files))


def test_a_file_that_nobody_can_read_is_refused(tmp_path) -> None:
    (tmp_path / "lib.zip").write_text("no archive", encoding="utf-8")
    with pytest.raises(PackageError, match="not a ZIP file"):
        _prepare(tmp_path / "lib.zip")


# ── the version ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("written", "given", "version"),
    [
        (None, "1.2.0", "1.2.0"),
        ("1.2.0", None, "1.2.0"),
        ("1.2", "v1.2.0", "v1.2.0"),
        ("1.2.0", "1.2.0.0", "1.2.0.0"),
        # The registry knows that these are the same.
        ("1.2.0-beta1", "1.2.0-b1", "1.2.0-b1"),
        ("1.2.0", "1.2.0+7", "1.2.0+7"),
    ],
)
def test_the_version_is_given_or_written(tmp_path, written, given, version: str) -> None:
    manifest = MANIFEST if written is None else {**MANIFEST, "version": written}
    prepared = _prepare(_zip(tmp_path, {"composer.json": json.dumps(manifest)}), given)
    assert prepared.version == version
    assert prepared.upload_path == f"acme/lib/{version.replace('+', '%2B')}.zip"


@pytest.mark.parametrize(
    ("written", "given", "message"),
    [
        (None, None, "Pass the version"),
        ("", None, "Pass the version"),
        ("1.2.0", "1.3.0", r"is version 1\.2\.0, and not 1\.3\.0"),
        ("1.0", "1.0.0.1", "is version"),
        (None, "dev-main", "development version"),
        ("1.x-dev", None, "development version"),
    ],
)
def test_a_version_that_cannot_be_published_stops_the_command(
    tmp_path, written, given, message: str
) -> None:
    manifest = MANIFEST if written is None else {**MANIFEST, "version": written}
    with pytest.raises(PackageError, match=message):
        _prepare(_zip(tmp_path, {"composer.json": json.dumps(manifest)}), given)

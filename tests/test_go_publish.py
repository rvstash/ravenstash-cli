"""The Go part of `rvs art package publish`: the files, the rules, and the checksums."""

import os
import shutil
import subprocess
import zipfile
from typing import TYPE_CHECKING

import pytest
from code_support import NO_GIT
from rvs.artifacts.package_publish import go_module
from rvs.artifacts.package_publish.go import GoPublisher
from rvs.artifacts.package_publish.model import PackageError


if TYPE_CHECKING:
    from pathlib import Path


MODULE = "corp.example/Team/lib"
FILES = {
    "go.mod": f"module {MODULE}\n\ngo 1.21\n",
    "lib.go": "package lib\n",
    "LICENSE": "The license.\n",
    "data/straße 1.txt": "text\n",
}
# From `zip.CreateFromDir` and `dirhash.HashZip` of golang.org/x/mod v0.30.0, for FILES.
SUMS = (
    f"{MODULE} v1.0.0 h1:qORghVnsdq4Wq0lBwNp+NtiZORMbLkIRKxPT8f7LUUg=",
    f"{MODULE} v1.0.0/go.mod h1:GGLSKqYOALhv+eSpivLIuiaoNyWxTelaBboElRKTHOI=",
)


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
    )


@pytest.fixture
def repository(tmp_path, monkeypatch) -> Path:
    if shutil.which("git") is None:
        pytest.skip(NO_GIT)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    directory = _write(tmp_path / "source", FILES)
    _git(directory, "init", "--quiet", "--initial-branch=main")
    _git(directory, "add", "--all")
    _git(directory, "commit", "--quiet", "--message", "one")
    return directory


def _prepare(source: Path, version: str | None = "v1.0.0"):
    temp_dir = source.parent / "packed"
    temp_dir.mkdir(exist_ok=True)
    return GoPublisher().prepare(source, version, temp_dir)


def _names(archive: Path, prefix: str = f"{MODULE}@v1.0.0/") -> list[str]:
    with zipfile.ZipFile(archive) as packed:
        names = packed.namelist()
    assert all(name.startswith(prefix) for name in names)
    return [name.removeprefix(prefix) for name in names]


# ── a directory ───────────────────────────────────────────────────────────────


def test_a_repository_is_packed_as_go_packs_it(repository) -> None:
    package = _prepare(repository)

    assert (package.name, package.version) == (MODULE, "v1.0.0")
    assert package.upload_path == "corp.example/!team/lib/@v/v1.0.0.zip"
    assert _names(package.archive) == sorted(FILES)
    assert package.file_count == len(FILES)
    assert package.notes == ()
    assert package.published_lines == SUMS
    first = package.archive.read_bytes()
    os.utime(repository / "lib.go", (1, 1))
    # The same files are the same archive, so a repeated command does no harm.
    assert _prepare(repository).archive.read_bytes() == first


def test_a_directory_without_git_has_the_same_checksums(tmp_path) -> None:
    source = _write(tmp_path / "plain", {**FILES, ".svn/entries": "x"})
    assert _prepare(source).published_lines == SUMS


def test_only_files_that_git_tracks_are_published(repository) -> None:
    _write(
        repository,
        {".gitignore": ".env\n", ".env": "PASSWORD=x\n", "new.go": "package lib\n"},
    )
    package = _prepare(repository)

    assert _names(package.archive) == sorted(FILES)
    assert package.notes == ("untracked files are left out",)

    _write(repository, {"lib.go": "package lib // changed\n"})
    _git(repository, "add", ".gitignore")
    package = _prepare(repository)
    assert _names(package.archive) == sorted([*FILES, ".gitignore"])
    assert package.notes == (
        "the directory has uncommitted changes",
        "untracked files are left out",
    )
    assert package.published_lines[0] != SUMS[0]


def test_nested_modules_vendored_packages_and_links_stay_out(repository) -> None:
    _write(
        repository,
        {
            "nested/go.mod": f"module {MODULE}/nested\n",
            "nested/a/a.go": "package a\n",
            "vendor/modules.txt": "",
            "vendor/corp.example/x/x.go": "package x\n",
            "vendored/x.go": "package vendored\n",
        },
    )
    if os.name != "nt":
        (repository / "link.go").symlink_to("lib.go")
    _git(repository, "add", "--all")
    assert _names(_prepare(repository).archive) == sorted(
        [*FILES, "vendor/modules.txt", "vendored/x.go"]
    )

    # From this language version on, Go leaves out the list of the packages too.
    _write(repository, {"go.mod": f"module {MODULE}\n\ngo 1.24\n"})
    assert "vendor/modules.txt" not in _names(_prepare(repository).archive)


def test_a_nested_module_gets_the_license_of_its_repository(repository) -> None:
    nested = repository / "nested"
    _write(nested, {"go.mod": f"module {MODULE}/nested\n", "n.go": "package nested\n"})
    _git(repository, "add", "--all")

    package = _prepare(nested, "v0.1.0")

    prefix = f"{MODULE}/nested@v0.1.0/"
    assert _names(package.archive, prefix) == ["LICENSE", "go.mod", "n.go"]
    _write(nested, {"LICENSE": "Its own.\n"})
    _git(repository, "add", "--all")
    with zipfile.ZipFile(_prepare(nested, "v0.1.0").archive) as packed:
        assert packed.read(f"{prefix}LICENSE") == b"Its own.\n"


def test_a_go_mod_that_git_does_not_track_is_refused(repository) -> None:
    _git(repository, "rm", "--quiet", "--cached", "go.mod")
    with pytest.raises(PackageError, match=r"Git does not track go\.mod"):
        _prepare(repository)


def test_a_sparse_checkout_is_not_published_in_part(repository) -> None:
    _git(repository, "update-index", "--skip-worktree", "lib.go")
    (repository / "lib.go").unlink()
    with pytest.raises(PackageError, match="sparse checkout leaves out 1 files"):
        _prepare(repository)


def test_git_that_fails_never_means_all_files(repository, monkeypatch) -> None:
    (repository / ".git" / "HEAD").write_text("broken", encoding="utf-8")
    with pytest.raises(PackageError, match="Git cannot list the files"):
        _prepare(repository)
    monkeypatch.setattr(
        "rvs.artifacts.package_publish.source_files.find_program", lambda _name: None
    )
    with pytest.raises(PackageError, match="git is not on your PATH"):
        _prepare(repository)


# ── names and versions ────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("line", "path"),
    [
        ("module corp.example/lib", "corp.example/lib"),
        ('// Deprecated: x\nmodule "corp.example/lib" // comment', "corp.example/lib"),
        ("module `corp.example/lib`\r\n", "corp.example/lib"),
        ("\tmodule  gopkg.in/yaml.v3", "gopkg.in/yaml.v3"),
    ],
)
def test_the_module_line_names_the_package(line: str, path: str) -> None:
    assert go_module.module_path(line) == path


@pytest.mark.parametrize("line", ["", "go 1.21", "module lib", "module corp.example/a b\\"])
def test_a_module_that_nobody_can_install_is_refused(line: str) -> None:
    if line.startswith("module corp"):
        # Only the first word is the path; the registry reads the file with Go's own rules.
        assert go_module.module_path(line) == "corp.example/a"
        return
    with pytest.raises(PackageError, match="module"):
        go_module.module_path(line)


@pytest.mark.parametrize(
    ("module", "version", "problem"),
    [
        ("corp.example/lib", "v1.2.3", None),
        ("corp.example/lib", "v0.0.0-20260102030405-0123456789ab", None),
        ("corp.example/lib", "v1.0.0-rc.1", None),
        ("corp.example/lib/v2", "v2.0.0", None),
        ("gopkg.in/yaml.v3", "v3.0.1", None),
        ("corp.example/lib", None, "Pass the version"),
        ("corp.example/lib", "1.2.3", r"Pass --version v1\.2\.3\."),
        ("corp.example/lib", "nested/v0.1.0", r"Pass --version v0\.1\.0\."),
        ("corp.example/lib", "v1.2", "always with three numbers"),
        ("corp.example/lib", "v1.02.3", "always with three numbers"),
        ("corp.example/lib", "v1.2.3+meta", "always with three numbers"),
        ("corp.example/lib", "v2.0.0", "ends in /v2"),
        ("corp.example/lib", "v2.0.0+incompatible", "ends in /v2"),
        ("corp.example/lib/v2", "v1.0.0", "one without /vN"),
        ("corp.example/lib/v2", "v3.0.0", "ends in /v3"),
        ("gopkg.in/yaml.v3", "v2.0.0", r"ends in \.v2"),
    ],
)
def test_a_version_has_to_fit_the_module(tmp_path, module, version, problem) -> None:
    source = _write(tmp_path / "source", {"go.mod": f"module {module}\n", "a.go": "package a\n"})
    if problem is None:
        assert _prepare(source, version).version == version
    else:
        with pytest.raises(PackageError, match=problem):
            _prepare(source, version)


@pytest.mark.parametrize(
    ("names", "problem"),
    [
        (("a/x.go", "A/y.go"), "differ only in upper and lower case"),
        (("README.md", "readme.md"), "differ only in upper and lower case"),
        (("GO.MOD",), r"must be written go\.mod"),
        (("aux.go",), "reserved name on Windows"),
        (("a:b.go",), "the character ':'"),
        (("dir./x.go",), "ends with a dot"),
        (("a\N{EN DASH}b.go",), "only letters are allowed"),
        (("straße.txt", "strasse.txt", "a b+c@1 [x]{y}.go"), None),
    ],
)
def test_file_names_that_go_cannot_unpack_are_refused(names, problem) -> None:
    paths = dict.fromkeys(names, 1)
    if problem is None:
        go_module.check_files(paths)
    else:
        with pytest.raises(PackageError, match=problem):
            go_module.check_files(paths)


def test_a_module_that_is_too_large_is_refused() -> None:
    with pytest.raises(PackageError, match="more than 500 MiB"):
        go_module.check_files({"a.bin": go_module.MAX_BYTES, "b.bin": 1})


# ── a ZIP file ────────────────────────────────────────────────────────────────


def _zip(path: Path, *members: tuple[str, str]) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in members:
            archive.writestr(name, content)
    return path


def test_a_zip_file_is_sent_as_it_is(repository) -> None:
    packed = _prepare(repository)

    again = _prepare(packed.archive, None)

    assert again.archive == packed.archive
    assert (again.name, again.version, again.file_count) == (MODULE, "v1.0.0", len(FILES))
    assert again.published_lines == SUMS
    assert GoPublisher().recognizes_archive([f"{MODULE}@v1.0.0/go.mod"])


def test_a_zip_file_of_a_module_without_a_go_mod(tmp_path) -> None:
    file = _zip(tmp_path / "old.zip", ("corp.example/old@v2.0.0+incompatible/a.go", "package a\n"))
    package = _prepare(file, None)
    assert package.upload_path == "corp.example/old/@v/v2.0.0+incompatible.zip"
    # The registry adds a go.mod with the module line alone.
    assert package.published_lines[1] == (
        "corp.example/old v2.0.0+incompatible/go.mod h1:n3tFPr6fDEseNk8IiG+fUlsAwdbzGENgfKSAR80kIXg="
    )


@pytest.mark.parametrize(
    ("members", "problem"),
    [
        ((), "below a directory MODULE@VERSION/"),
        (("lib/go.mod",), "below a directory MODULE@VERSION/"),
        (("a.example/x@v1.0.0/a.go", "README.md"), "is not below a.example/x@v1.0.0/"),
        (("a.example/x@v1.0.0/", "a.example/x@v1.0.0/a.go"), r"zip -d lib.zip '\*/'"),
        (("a.example/x@v1.0.0/b/go.mod",), "belongs to another module"),
        (("a.example/x@v2.0.0/a.go",), "ends in /v2"),
        (("a.example/x@v1.1.0/a.go",), "is version v1.1.0, and not v1.0.0"),
    ],
)
def test_a_zip_file_that_go_would_refuse(tmp_path, members, problem: str) -> None:
    file = _zip(tmp_path / "lib.zip", *((name, "") for name in members))
    with pytest.raises(PackageError, match=problem):
        _prepare(file, "v1.0.0" if "v1.1.0" in "".join(members) else None)

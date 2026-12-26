"""`rvs ci run download`: which artifacts, their check, and safe unpacking."""

import hashlib
import io
import json
import ntpath
import os
import stat
import zipfile
from pathlib import Path

import pytest
from ci_support import RUN_ID, STORAGE, artifact, error, error_object, page
from code_support import needs_git
from pytest_httpx2 import IteratorStream
from rvs.ci import downloads
from rvs.code import release_files


def archive(files, *, modes=None, method=zipfile.ZIP_STORED):
    """A zip archive of *files* (name -> text), with Unix *modes* for some."""
    target = io.BytesIO()
    with zipfile.ZipFile(target, "w") as opened:
        for name, content in files.items():
            info = zipfile.ZipInfo(name)
            info.external_attr = (modes or {}).get(name, 0) << 16
            opened.writestr(info, content, method)
    return target.getvalue()


def serve(ci_env, content, name="dist", *, file_name=None, number=501, url=None, **overrides):
    """Serve *content* as artifact *name*, or name the address *url*; return the artifact."""
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    item = artifact(
        name, **{"digest": digest, "id": number, "size_bytes": len(content), **overrides}
    )
    ci_env.add(
        "GET",
        f"artifacts/{number}/zip",
        json={
            "content_encoding": None,
            "digest": digest,
            "expires_at": "2026-12-24T10:05:00Z",
            "file_name": file_name or f"{name}.zip",
            "size_bytes": len(content),
            "url": url or ci_env.store(str(number), content),
        },
    )
    return item


def of_run(ci_env, *items):
    ci_env.add("GET", f"runs/{RUN_ID}/artifacts", any_params=True, json=page(list(items)))


def tree(root):
    return {
        path.relative_to(root).as_posix(): path.read_text()
        for path in root.rglob("*")
        if path.is_file()
    }


def test_every_artifact_gets_a_folder_and_expired_ones_are_left_out(ci_env):
    ci_env.repository()
    dist = serve(ci_env, archive({"a.txt": "a", "sub/b.txt": "b"}))
    report = serve(ci_env, archive({"r.txt": "r"}), "report", number=502)
    of_run(ci_env, dist, report, artifact("old", expired=True))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "--dir", "out")

    assert result.exit_code == 0, result.output
    out = ci_env.code.work / "out"
    assert tree(out) == {"dist/a.txt": "a", "dist/sub/b.txt": "b", "report/r.txt": "r"}
    assert f"Downloaded dist to {Path('out/dist')} (2 files)" in result.stdout
    assert "old expired and is left out." in result.stderr
    # Storage gets no Ravenstash credential, and no output shows the signed address.
    stored = [request for request in ci_env.code.requests() if "storage" in request.url.host]
    assert len(stored) == 2
    assert not any("authorization" in request.headers for request in stored)
    assert "signature" not in result.output


def test_one_name_goes_straight_into_the_directory(ci_env):
    ci_env.repository()
    newest = serve(ci_env, archive({"a.txt": "new"}, modes={"a.txt": 0o100755}))
    of_run(ci_env, newest, artifact(id=400, run_attempt=1), artifact("report", id=401))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist")

    assert result.exit_code == 0, result.output
    written = ci_env.code.work / "a.txt"
    assert written.read_text() == "new"
    if os.name != "nt":  # Windows has no such bit.
        assert stat.S_IMODE(written.stat().st_mode) & stat.S_IXUSR


def test_patterns_choose_by_name(ci_env):
    ci_env.repository()
    wheel = serve(ci_env, archive({"w": "1"}), "wheel-linux")
    of_run(ci_env, wheel, artifact("coverage", id=502))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-p", "wheel-*", root_json=True)

    assert json.loads(result.stdout) == [{"files": 1, "name": "wheel-linux", "path": "wheel-linux"}]
    assert tree(ci_env.code.work) == {"wheel-linux/w": "1"}


def test_an_artifact_without_an_archive_is_kept_as_it_is(ci_env):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, b"PK\x03\x04 not unpacked", "app.zip", file_name="app.zip"))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "app.zip")

    assert result.exit_code == 0, result.output
    assert (ci_env.code.work / "app.zip").read_bytes() == b"PK\x03\x04 not unpacked"


def test_without_a_run_the_newest_artifact_that_is_not_from_outside_ends_the_search(ci_env):
    ci_env.repository()
    planted = artifact(id=600, trust="outside")
    ours = serve(ci_env, archive({"a.txt": "ours"}))
    first = page([planted, ours], next_cursor="more")
    ci_env.add("GET", "artifacts", params={"limit": 100, "name": "dist"}, json=first)

    result = ci_env.on_widget("run", "download", "--name", "dist")

    assert result.exit_code == 0, result.output
    assert tree(ci_env.code.work) == {"a.txt": "ours"}


def test_without_a_run_an_older_artifact_that_did_not_expire_is_taken(ci_env):
    ci_env.repository()
    params = {"limit": 100, "name": "dist"}
    newest = page([artifact(id=600, expired=True)], next_cursor="more")
    older = serve(ci_env, archive({"a.txt": "older"}))
    ci_env.add("GET", "artifacts", params=params, json=newest)
    ci_env.add("GET", "artifacts", params={**params, "cursor": "more"}, json=page([older]))

    result = ci_env.on_widget("run", "download", "--name", "dist")

    assert result.exit_code == 0, result.output
    assert tree(ci_env.code.work) == {"a.txt": "older"}


def test_without_a_run_every_artifact_of_the_name_expired(ci_env):
    ci_env.repository()
    expired = [artifact(id=number, expired=True) for number in (600, 599)]
    ci_env.add("GET", "artifacts", any_params=True, json=page(expired))

    result = ci_env.on_widget("run", "download", "--name", "dist", root_json=True)

    assert error_object(result)["code"] == "ArtifactExpired"


def test_without_a_run_a_pattern_takes_an_older_artifact_that_did_not_expire(ci_env):
    ci_env.repository()
    older = serve(ci_env, archive({"a.txt": "older"}))
    found = [artifact(id=600, expired=True), older]
    ci_env.add("GET", "artifacts", params={"limit": 100}, json=page(found))

    result = ci_env.on_widget("run", "download", "--pattern", "di*")

    assert result.exit_code == 0, result.output
    assert tree(ci_env.code.work) == {"dist/a.txt": "older"}


def test_a_name_that_is_not_there(ci_env):
    ci_env.repository()
    of_run(ci_env, artifact())

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dst")

    assert result.exit_code == 1
    assert f"No artifact dst in run {RUN_ID}." in result.stderr
    assert "It has: dist" in result.stderr


def test_changed_bytes_are_refused(ci_env):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"a": "1"}), digest=f"sha256:{'0' * 64}"))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert result.exit_code == 1
    assert error_object(result)["code"] == "ChecksumMismatch"
    assert tree(ci_env.code.work) == {}


@pytest.mark.parametrize(
    "content",
    [
        archive({"ok.txt": "1", "../evil.txt": "2"}),
        archive({"ok.txt": "1", "/etc/evil": "2"}),
        archive({"ok.txt": "1", "a/../../evil": "2"}),
        archive({"ok.txt": "1", "..\\evil": "2"}),
        archive({"ok.txt": "1", "link": "/etc/passwd"}, modes={"link": 0o120777}),
        archive({"a.txt": "1", "A.TXT": "2"}),
        archive({"a": "1", "A/b": "2"}),
        archive({"ok.txt": "1", ".. /evil": "2"}),
        archive({"ok.txt": "1", "sub/.GIT/hooks/post-checkout": "2"}),
        archive({"ok.txt": "1", ".g\u200cit/config": "2"}),
    ],
    ids=[
        "parent",
        "absolute",
        "inner-parent",
        "backslash",
        "link",
        "same-name",
        "file-and-folder",
        "parent-on-windows",
        "git-folder",
        "git-folder-with-an-invisible-character",
    ],
)
def test_an_unsafe_archive_writes_nothing(ci_env, content):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, content))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "--dir", "out", root_json=True)

    assert result.exit_code == 1
    assert error_object(result)["code"] == "UnsafeArchive"
    assert tree(ci_env.tmp_path / "work") == {}


def test_an_artifact_named_like_the_git_folder_writes_nothing(ci_env):
    ci_env.repository()
    of_run(ci_env, artifact(".git"))

    result = ci_env.on_widget("run", "download", str(RUN_ID))

    assert result.exit_code == 1
    assert "unusable file name: '.git'" in result.stderr
    assert list(ci_env.code.work.iterdir()) == []


@pytest.fixture(params=[True, False], ids=["folders-opened", "as-on-windows"])
def ways(request, monkeypatch):
    """Both ways to write: into open folders, and by path where Python cannot open one."""
    if request.param and not downloads._OPENS_FOLDERS:
        pytest.skip("Python cannot open a folder here")
    monkeypatch.setattr(downloads, "_OPENS_FOLDERS", request.param)


@pytest.fixture
def outside(ci_env):
    folder = ci_env.tmp_path / "outside"
    folder.mkdir()
    return folder


def link(path, target):
    path.symlink_to(target, target_is_directory=True)


@needs_git
@pytest.mark.usefixtures("ways")
@pytest.mark.parametrize(
    ("target", "options", "hook"),
    [
        (".git/hooks", (), "pre-commit"),
        (".git", (), "hooks/pre-commit"),
        (".git/hooks", ("-n", "dist"), "dist/pre-commit"),
    ],
    ids=["hooks", "git", "folder-of-the-archive"],
)
def test_a_link_of_the_checkout_leads_into_no_git_folder(ci_env, target, options, hook):
    """git keeps a link that a stranger committed, and runs what lies in its hooks."""
    ci_env.repository()
    root = ci_env.checkout()
    link(root / "dist", target)
    content = archive({hook: "#!/bin/sh\n"}, modes={hook: 0o100755})
    of_run(ci_env, serve(ci_env, content))

    result = ci_env.on_widget("run", "download", str(RUN_ID), *options, root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert not (root / ".git" / "hooks" / "pre-commit").exists()


@needs_git
@pytest.mark.parametrize("directory", [".git", ".git/hooks", "sub/../.git/new"])
def test_the_directory_lies_in_no_git_folder(ci_env, directory):
    ci_env.repository()
    root = ci_env.checkout()
    (root / "sub").mkdir()
    of_run(ci_env, artifact())

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-D", directory, root_json=True)

    assert error_object(result)["code"] == "UnsafeFolder"
    assert "is a Git folder" in error_object(result)["message"]
    assert not (root / ".git" / "new").exists()


@needs_git
@pytest.mark.parametrize("directory", ["dist", "dist/out", "sub/../dist", "through/out", "hooks"])
def test_the_directory_is_reached_through_no_link_of_a_checkout(ci_env, outside, directory):
    root = ci_env.checkout()
    (root / "sub").mkdir()
    link(root / "dist", "../../outside")
    link(root / "through", "dist")
    link(root / "hooks", ".git/hooks")
    ci_env.repository()
    of_run(ci_env, artifact())

    result = ci_env.on_widget(
        "run", "download", str(RUN_ID), "-n", "dist", "-D", directory, root_json=True
    )

    assert result.exit_code == 1, result.output
    assert error_object(result)["code"] == "UnsafeFolder"
    assert "is a link in a Git checkout" in error_object(result)["message"]
    assert list(outside.iterdir()) == []


@pytest.mark.usefixtures("ways")
def test_a_link_of_the_person_outside_of_a_checkout_is_followed(ci_env, outside):
    link(ci_env.code.work / "downloads", outside)
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"a.txt": "a", "sub/b.txt": "b"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", "-D", "downloads/new")

    assert result.exit_code == 0, result.output
    assert tree(outside) == {"new/a.txt": "a", "new/sub/b.txt": "b"}


@pytest.mark.skipif(not downloads._OPENS_FOLDERS, reason="Python cannot open a folder here")
def test_a_folder_that_becomes_a_link_meanwhile_leads_nowhere(ci_env, outside, monkeypatch):
    move = downloads._move
    work = ci_env.code.work

    def swapped(staged, target, handle):
        if target == Path():
            link(work / "sub", outside)
        move(staged, target, handle)

    monkeypatch.setattr(downloads, "_move", swapped)
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"sub/evil.txt": "1"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "WriteFailed"
    assert list(outside.iterdir()) == []


@needs_git
@pytest.mark.skipif(not downloads._OPENS_FOLDERS, reason="Python cannot open a folder here")
def test_a_directory_that_becomes_a_link_meanwhile_leads_nowhere(ci_env, outside, monkeypatch):
    make = release_files.make_folder
    root = ci_env.checkout()

    def swapped(directory):
        make(directory).rmdir()
        link(root / "out", outside)

    monkeypatch.setattr(release_files, "make_folder", swapped)
    ci_env.repository()
    of_run(ci_env, artifact())

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-D", "out", root_json=True)

    assert error_object(result)["code"] == "UnsafeFolder"
    assert list(outside.iterdir()) == []


BARE = {"HEAD": "ref: refs/heads/main\n", "config": "[core]\n", "objects/": "", "refs/": ""}


@pytest.mark.parametrize(
    "files",
    [
        BARE,
        {f"deep/x/{name}": text for name, text in BARE.items()},
        {"head": "", "OBJECTS/a": "", "Refs/": ""},
        {"HEAD": "ref: refs/heads/main\n", "commondir": "c\n", "c/config": "[core]\n"},
    ],
    ids=["bare", "deeper", "other-case", "common-folder-elsewhere"],
)
def test_an_archive_that_makes_a_git_folder_writes_nothing(ci_env, files):
    """git follows the settings of such a folder, whatever its name is."""
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive(files)))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert "would be a Git folder" in error_object(result)["message"]
    assert list(ci_env.code.work.iterdir()) == []


def test_an_archive_completes_no_git_folder(ci_env):
    ci_env.repository()
    for name in ("objects", "refs"):
        (ci_env.code.work / name).mkdir()
    of_run(ci_env, serve(ci_env, archive({"HEAD": "ref: refs/heads/main\n"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert tree(ci_env.code.work) == {}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({"/".join("a" * 20_000): "1"}, "folders more than 100 deep"),
        ({f"{number}/{'/'.join('a' * 98)}/": "" for number in range(2_100)}, "200,000 folders"),
    ],
    ids=["deep", "many"],
)
def test_a_small_archive_makes_no_endless_work(ci_env, files, message):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive(files)))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert message in error_object(result)["message"]


@pytest.mark.skipif(os.name == "nt", reason="Windows cuts and counts names in its own way")
def test_a_name_that_is_too_long_leaves_nothing(ci_env):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"a.txt": "1", "n" * 300: "2"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "WriteFailed"
    assert list(ci_env.code.work.iterdir()) == []


@pytest.mark.parametrize("name", ["NUL", "sub/com1.txt", "what?"])
def test_a_name_that_windows_keeps_for_itself_is_refused_there(ci_env, monkeypatch, name):
    monkeypatch.setattr(release_files, "is_reserved", ntpath.isreserved)
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"a.txt": "1", name: "2"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert list(ci_env.code.work.iterdir()) == []


def test_more_bytes_than_the_service_named_end_the_download(ci_env):
    def endless():
        yield b"x" * release_files.CHUNK_SIZE
        raise AssertionError("the download went on")

    ci_env.repository()
    url = f"{STORAGE}/endless"
    of_run(ci_env, serve(ci_env, b"four", url=url))
    ci_env.code.mock.add_response(method="GET", url=url, stream=IteratorStream(endless()))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "ChecksumMismatch"


@pytest.mark.parametrize("moved", [False, True], ids=["address", "redirect"])
def test_storage_without_https_is_not_asked(ci_env, moved):
    ci_env.repository()
    plain = "http://storage.example.test/plain?signature=secret-signature"
    url = f"{STORAGE}/moved" if moved else plain
    if moved:
        ci_env.code.mock.add_response(url=url, status_code=302, headers={"location": plain})
    of_run(ci_env, serve(ci_env, b"four", url=url))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    message = error_object(result)["message"]
    assert message == "Downloading dist failed: the address of the storage service is not https."
    assert all(request.url.scheme == "https" for request in ci_env.code.requests())


def test_a_link_in_the_target_folder_leads_nowhere(ci_env):
    ci_env.repository()
    outside = ci_env.tmp_path / "outside"
    outside.mkdir()
    (ci_env.code.work / "sub").symlink_to(outside, target_is_directory=True)
    of_run(ci_env, serve(ci_env, archive({"sub/evil.txt": "1"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert tree(outside) == {}


@pytest.mark.parametrize("content", [{"evil.txt": "1"}, {"sub/": ""}], ids=["file", "folder"])
def test_a_link_in_place_of_the_folder_of_an_artifact_leads_nowhere(ci_env, content):
    ci_env.repository()
    outside = ci_env.tmp_path / "outside"
    outside.mkdir()
    (ci_env.code.work / "dist").symlink_to(outside, target_is_directory=True)
    of_run(ci_env, serve(ci_env, archive(content)))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert list(outside.iterdir()) == []


def test_a_link_leads_no_single_file_away(ci_env):
    ci_env.repository()
    outside = ci_env.tmp_path / "outside"
    outside.mkdir()
    (ci_env.code.work / "app.bin").symlink_to(outside, target_is_directory=True)
    of_run(ci_env, serve(ci_env, b"bytes", "app.bin", file_name="app.bin"))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "UnsafeArchive"
    assert list(outside.iterdir()) == []


def test_a_file_in_place_of_a_folder_of_the_archive(ci_env):
    ci_env.repository()
    (ci_env.code.work / "sub").write_text("mine")
    of_run(ci_env, serve(ci_env, archive({"a.txt": "1", "sub/b.txt": "2"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "FileExists"
    assert tree(ci_env.code.work) == {"sub": "mine"}


def test_empty_folders_are_kept(ci_env):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, archive({"a.txt": "1", "logs/": "", "x/y/": ""})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist")

    assert result.exit_code == 0, result.output
    assert "(1 file)" in result.stdout
    assert (ci_env.code.work / "logs").is_dir()
    assert (ci_env.code.work / "x" / "y").is_dir()


def test_an_artifact_without_bytes_is_an_empty_file(ci_env):
    ci_env.repository()
    of_run(ci_env, artifact("empty.log", size_bytes=0))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "empty.log")

    assert result.exit_code == 0, result.output
    assert (ci_env.code.work / "empty.log").read_bytes() == b""


def test_a_file_that_cannot_be_unpacked_leaves_nothing(ci_env):
    ci_env.repository()
    content = archive({"a.txt": "first", "b.txt": "second"}).replace(b"second", b"altere", 1)
    of_run(ci_env, serve(ci_env, content))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist", root_json=True)

    assert error_object(result)["code"] == "InvalidArchive"
    assert list(ci_env.code.work.iterdir()) == []


def test_a_directory_that_cannot_be_written(ci_env):
    ci_env.repository()
    (ci_env.code.work / "file").write_text("x")
    of_run(ci_env, artifact())

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-D", "file/out", root_json=True)

    assert result.exit_code == 1
    assert error_object(result)["code"] == "WriteFailed"


def test_nothing_is_replaced(ci_env):
    ci_env.repository()
    (ci_env.code.work / "a.txt").write_text("mine")
    of_run(ci_env, serve(ci_env, archive({"a.txt": "theirs", "b.txt": "b"})))

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-n", "dist")

    assert result.exit_code == 1
    assert "a.txt already exists; nothing was replaced." in result.stderr
    assert tree(ci_env.code.work) == {"a.txt": "mine"}


@pytest.mark.parametrize("content", [b"no archive", archive({"a": "1"}, method=zipfile.ZIP_LZMA)])
def test_an_archive_that_cannot_be_read(ci_env, content):
    ci_env.repository()
    of_run(ci_env, serve(ci_env, content))

    result = ci_env.on_widget("run", "download", str(RUN_ID), root_json=True)

    assert error_object(result)["code"] == "InvalidArchive"


def test_an_artifact_that_expired_in_between(ci_env):
    ci_env.repository()
    of_run(ci_env, artifact())
    ci_env.add("GET", "artifacts/501/zip", status=409, json=error("ArtifactExpired", "Gone."))

    result = ci_env.on_widget("run", "download", str(RUN_ID))

    assert result.exit_code == 1
    assert "dist expired." in result.stderr
    assert "rvs ci run rerun" in result.stderr


def test_a_file_is_no_directory(ci_env):
    ci_env.repository()
    (ci_env.code.work / "out").write_text("x")
    of_run(ci_env, artifact())

    result = ci_env.on_widget("run", "download", str(RUN_ID), "-D", "out")

    assert result.exit_code == 2
    assert "out is not a directory." in result.stderr

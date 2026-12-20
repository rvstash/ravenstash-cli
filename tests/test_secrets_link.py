"""The ``[secrets]`` table of ``rvs.toml``: discovery, file safety, parsing, and writing."""

import os
import stat
from pathlib import Path

import pytest
from rvs.secrets import link as link_mod
from rvs.secrets.errors import SecretsError
from secrets_fakes import DEV_REF, PROJECT_REF


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and modes")

TABLE = f'[secrets]\nproject = "{PROJECT_REF}"\nenvironment = "{DEV_REF}"\n'


def write(directory: Path, text: str | bytes, *, mode: int = 0o644) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "rvs.toml"
    if isinstance(text, str):
        path.write_text(text, encoding="utf-8")
    else:
        path.write_bytes(text)
    path.chmod(mode)
    return path


def invalid(directory: Path) -> str:
    with pytest.raises(SecretsError) as failure:
        link_mod.discover(directory)
    assert failure.value.code == "LinkInvalid"
    assert failure.value.exit_code == 1
    return str(failure.value)


# ── parsing ───────────────────────────────────────────────────────────────────


def test_a_minimal_link_defaults_to_the_root_path(tmp_path: Path) -> None:
    file = write(tmp_path, TABLE)

    link = link_mod.discover(tmp_path)

    assert link is not None
    assert (link.project, link.environment, link.path) == (PROJECT_REF, DEV_REF, "/")
    assert link.file == file
    assert link.directory == tmp_path
    assert link.project_name is None
    assert link.only_secrets


def test_render_and_parse_round_trip(tmp_path: Path) -> None:
    content = link_mod.render(
        project=PROJECT_REF,
        project_name="platform/payments-api",
        environment=DEV_REF,
        environment_slug="dev",
        path="/api",
    )
    write(tmp_path, content)

    link = link_mod.discover(tmp_path)

    assert content.decode().splitlines() == [
        "# Ravenstash Secrets link. Safe to commit: it holds no secrets.",
        "[secrets]",
        f'project = "{PROJECT_REF}"',
        'project_name = "platform/payments-api"   # display only',
        f'environment = "{DEV_REF}"',
        'environment_slug = "dev"                 # display only',
        'path = "/api"',
    ]
    assert link is not None
    assert (link.project_name, link.environment_slug, link.path) == (
        "platform/payments-api",
        "dev",
        "/api",
    )


def test_render_without_display_caches() -> None:
    content = link_mod.render(project=PROJECT_REF, environment=DEV_REF, path="/")

    assert "display only" not in content.decode()


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[secrets\n", "is not valid TOML (line 1)"),
        ("secrets = 3\n", "not a [secrets] table"),
        (TABLE + 'token = "x"\n', "keys that [secrets] does not allow"),
        (TABLE.replace(DEV_REF, "dev"), "names its environment by slug"),
        (TABLE.replace(DEV_REF, "Not A Slug"), 'needs environment = "se_..."'),
        (TABLE.replace(PROJECT_REF, "payments-api"), 'needs project = "sp_..."'),
        (f'[secrets]\nenvironment = "{DEV_REF}"\n', 'needs project = "sp_..."'),
        (TABLE + 'path = "/../x"\n', "has an invalid path"),
        (TABLE + "path = 3\n", "has an invalid path"),
        (TABLE + 'project_name = "' + "p" * 130 + '"\n', "invalid project_name"),
        (TABLE + "environment_slug = 1\n", "invalid environment_slug"),
    ],
)
def test_malformed_links_are_refused(tmp_path: Path, text: str, problem: str) -> None:
    write(tmp_path, text)

    message = invalid(tmp_path)

    assert message.startswith(f"rvs.toml in {tmp_path} ")
    assert problem in message
    # The file's own content is never quoted back.
    assert "Not A Slug" not in message
    assert '"x"' not in message


def test_a_byte_order_mark_is_refused(tmp_path: Path) -> None:
    write(tmp_path, b"\xef\xbb\xbf" + TABLE.encode())

    assert "byte order mark" in invalid(tmp_path)


def test_non_utf8_bytes_are_refused(tmp_path: Path) -> None:
    write(tmp_path, TABLE.encode() + b"# \xff\n")

    assert "is not UTF-8 text" in invalid(tmp_path)


def test_files_over_64_kib_are_refused(tmp_path: Path) -> None:
    # Bytes: written as text on Windows, each newline would gain a CR.
    write(tmp_path, (TABLE + "#" * (link_mod.MAX_LINK_BYTES - len(TABLE))).encode())
    assert link_mod.discover(tmp_path) is not None

    write(tmp_path, (TABLE + "#" * (link_mod.MAX_LINK_BYTES - len(TABLE) + 1)).encode())
    assert "larger than 64 KiB" in invalid(tmp_path)


def test_other_tables_are_ignored_but_mark_the_file_as_shared(tmp_path: Path) -> None:
    write(tmp_path, TABLE + '[tool]\nname = "x"\n')

    link = link_mod.discover(tmp_path)

    assert link is not None
    assert not link.only_secrets


# ── discovery ─────────────────────────────────────────────────────────────────


def test_discovery_walks_up_to_the_nearest_link(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    nested = tmp_path / "a" / "b"
    nested.mkdir(parents=True)

    link = link_mod.discover(nested)

    assert link is not None
    assert link.file == tmp_path / "rvs.toml"


def test_the_first_file_with_a_secrets_table_wins(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    write(tmp_path / "child", '[tool]\nname = "x"\n')

    link = link_mod.discover(tmp_path / "child")

    assert link is not None
    assert link.file == tmp_path / "rvs.toml"


def test_discovery_stops_after_the_repository_root(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    repository = tmp_path / "repo"
    (repository / ".git").mkdir(parents=True)
    (repository / "src").mkdir()

    assert link_mod.discover(repository / "src") is None


def test_a_git_file_also_marks_the_repository_root(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    worktree = tmp_path / "worktree"
    worktree.mkdir()
    (worktree / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")

    assert link_mod.discover(worktree) is None


def test_discovery_stops_after_64_levels(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    deep = tmp_path.joinpath(*["d"] * link_mod.MAX_LEVELS)
    deep.mkdir(parents=True)

    assert link_mod.discover(deep) is None
    assert link_mod.discover(deep.parent) is not None


def test_discovery_without_any_file_reaches_the_root() -> None:
    assert link_mod.discover(Path("/")) is None


def test_discovery_starts_from_the_physical_working_directory(monkeypatch, tmp_path: Path) -> None:
    real = tmp_path / "real"
    write(real, TABLE)
    alias = tmp_path / "alias"
    alias.symlink_to(real, target_is_directory=True)
    monkeypatch.chdir(alias)

    link = link_mod.discover()

    assert link is not None
    assert link.file == real.resolve() / "rvs.toml"


# ── file safety ───────────────────────────────────────────────────────────────


def test_a_symbolic_link_is_refused(tmp_path: Path) -> None:
    target = write(tmp_path / "elsewhere", TABLE)
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "rvs.toml").symlink_to(target)

    message = invalid(tmp_path / "repo")

    assert message == (
        f"rvs.toml in {tmp_path / 'repo'} is a symbolic link; rvs reads only regular files."
    )


def test_a_directory_named_rvs_toml_is_refused(tmp_path: Path) -> None:
    (tmp_path / "rvs.toml").mkdir()

    assert "is not a regular file" in invalid(tmp_path)


@POSIX
def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "rvs.toml")

    assert "is not a regular file" in invalid(tmp_path)


def own_group(monkeypatch, path: Path, *, name: str = "alice", members=()) -> None:
    """Make *path*'s group the user's effective group, named *name* with *members*."""
    import grp
    import pwd
    from types import SimpleNamespace

    gid = path.stat().st_gid
    monkeypatch.setattr(os, "getegid", lambda: gid)
    monkeypatch.setattr(pwd, "getpwuid", lambda _uid: SimpleNamespace(pw_name="alice"))
    monkeypatch.setattr(
        grp, "getgrgid", lambda _gid: SimpleNamespace(gr_name=name, gr_mem=list(members))
    )


@POSIX
@pytest.mark.parametrize("mode", [0o646, 0o666, 0o602])
def test_files_writable_by_others_are_refused(monkeypatch, tmp_path: Path, mode: int) -> None:
    own_group(monkeypatch, write(tmp_path, TABLE, mode=mode))

    assert "writable by group or others" in invalid(tmp_path)


@POSIX
@pytest.mark.parametrize("members", [(), ("alice",)], ids=["no-members", "only-the-user"])
def test_a_group_writable_file_of_the_users_private_group_is_read(
    monkeypatch, tmp_path: Path, members: tuple[str, ...]
) -> None:
    # umask 002 with user private groups: a fresh clone writes rvs.toml as 0664.
    own_group(monkeypatch, write(tmp_path, TABLE, mode=0o664), members=members)

    link = link_mod.discover(tmp_path)

    assert link is not None and link.project == PROJECT_REF


@POSIX
@pytest.mark.parametrize(
    ("name", "members"),
    [("users", ()), ("alice", ("bob",)), ("staff", ("alice", "bob"))],
    ids=["shared-primary-group", "another-member", "named-group"],
)
def test_a_file_writable_by_a_shared_group_is_refused(
    monkeypatch, tmp_path: Path, name: str, members: tuple[str, ...]
) -> None:
    own_group(monkeypatch, write(tmp_path, TABLE, mode=0o664), name=name, members=members)

    assert "writable by group or others" in invalid(tmp_path)


@POSIX
def test_a_group_other_than_the_users_own_is_refused(monkeypatch, tmp_path: Path) -> None:
    path = write(tmp_path, TABLE, mode=0o664)
    own_group(monkeypatch, path)
    monkeypatch.setattr(os, "getegid", lambda: path.stat().st_gid + 1)

    assert "writable by group or others" in invalid(tmp_path)


@POSIX
def test_a_group_that_cannot_be_looked_up_counts_as_shared(monkeypatch, tmp_path: Path) -> None:
    import grp

    own_group(monkeypatch, write(tmp_path, TABLE, mode=0o664))

    def missing(gid: int):
        raise KeyError(gid)

    monkeypatch.setattr(grp, "getgrgid", missing)

    assert "writable by group or others" in invalid(tmp_path)


@POSIX
def test_files_of_another_user_are_refused(monkeypatch, tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    monkeypatch.setattr(os, "geteuid", lambda: os.stat(tmp_path).st_uid + 1)

    assert "is not owned by you" in invalid(tmp_path)


@POSIX
def test_a_link_swapped_for_a_symlink_after_lstat_is_refused(monkeypatch, tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    target = write(tmp_path / "other", TABLE)
    real_lstat = os.lstat

    def swap(path: object, *args: object, **kwargs: object) -> os.stat_result:
        status = real_lstat(path)  # type: ignore[arg-type]
        if str(path).endswith(f"{os.sep}rvs.toml") and Path(str(path)).parent == tmp_path:
            (tmp_path / "rvs.toml").unlink()
            (tmp_path / "rvs.toml").symlink_to(target)
        return status

    monkeypatch.setattr(link_mod.os, "lstat", swap)

    assert "is a symbolic link" in invalid(tmp_path)


def test_an_unreadable_location_is_reported(monkeypatch, tmp_path: Path) -> None:
    def refuse(_path: object) -> os.stat_result:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(link_mod.os, "lstat", refuse)

    assert "cannot be read (Permission denied)" in invalid(tmp_path)


def test_a_file_under_a_non_directory_is_absent(tmp_path: Path) -> None:
    (tmp_path / "file").write_text("x", encoding="utf-8")

    assert link_mod.read_link_file(tmp_path / "file" / "rvs.toml") is None


# ── writing ───────────────────────────────────────────────────────────────────


def test_write_link_replaces_atomically_with_mode_0644(tmp_path: Path) -> None:
    write(tmp_path, "# old\n", mode=0o600)
    content = link_mod.render(project=PROJECT_REF, environment=DEV_REF, path="/")

    path = link_mod.write_link(tmp_path, content)

    assert path.read_bytes() == content
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
    assert sorted(item.name for item in tmp_path.iterdir()) == ["rvs.toml"]


def test_write_link_removes_its_temporary_file_on_failure(monkeypatch, tmp_path: Path) -> None:
    def refuse(_source: object, _target: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(link_mod.os, "replace", refuse)

    with pytest.raises(OSError, match="No space"):
        link_mod.write_link(tmp_path, b"x")

    assert list(tmp_path.iterdir()) == []


def test_a_link_file_hash_covers_every_byte(tmp_path: Path) -> None:
    write(tmp_path, TABLE)
    first = link_mod.discover(tmp_path)
    write(tmp_path, TABLE + "\n")
    second = link_mod.discover(tmp_path)

    assert first is not None and second is not None
    assert first.sha256 != second.sha256

import os
from types import SimpleNamespace

import pytest
from rvs import paths


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and modes")


def test_rvs_home_defaults_to_home_rvs(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("RVS_HOME", raising=False)
    monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)

    assert paths.rvs_home() == tmp_path / ".rvs"


def test_rvs_home_uses_environment_override(monkeypatch, tmp_path) -> None:
    configured = tmp_path / "custom-rvs"
    monkeypatch.setenv("RVS_HOME", str(configured))

    assert paths.rvs_home() == configured
    assert paths.rvs_path("runtimes", "python") == configured / "runtimes" / "python"


def status(mode: int, *, uid: int | None = None, gid: int = 1000) -> os.stat_result:
    owner = os.geteuid() if uid is None else uid
    return SimpleNamespace(st_mode=0o100000 | mode, st_uid=owner, st_gid=gid)  # type: ignore[return-value]


@POSIX
@pytest.mark.parametrize(
    ("mode", "private", "expected"),
    [
        (0o600, False, None),
        (0o644, False, None),
        (0o664, False, paths.SHARED_WRITE),
        (0o664, True, None),
        (0o646, True, paths.SHARED_WRITE),
        (0o666, True, paths.SHARED_WRITE),
    ],
    ids=["private", "readable", "group-writable", "private-group", "others", "both"],
)
def test_write_access_problem_reads_the_owner_and_the_write_bits(
    mode: int, private: bool, expected: str | None
) -> None:
    def private_group(gid: int) -> bool:
        return private and gid == 1000

    assert paths.write_access_problem(status(mode), private_group=private_group) == expected


@POSIX
def test_write_access_problem_without_a_private_group_refuses_any_group_write() -> None:
    assert paths.write_access_problem(status(0o620)) == paths.SHARED_WRITE


@POSIX
def test_write_access_problem_refuses_another_owner_first() -> None:
    other = os.geteuid() + 1

    assert paths.write_access_problem(status(0o600, uid=other)) == paths.NOT_OWNED
    assert paths.write_access_problem(status(0o666, uid=other)) == paths.NOT_OWNED


def test_write_access_problem_leaves_windows_to_its_access_lists(monkeypatch) -> None:
    monkeypatch.delattr(os, "geteuid", raising=False)

    assert paths.write_access_problem(status(0o666, uid=0)) is None


def test_insiders_build_keeps_its_own_home(monkeypatch, tmp_path) -> None:
    # An insiders build reads only its own directory and override variable, so
    # it never sees, migrates, or replaces the stable channel's state.
    monkeypatch.setattr(paths, "HOME_DIRECTORY", ".rvs-insiders")
    monkeypatch.setattr(paths, "HOME_ENVIRONMENT", "RVS_INSIDERS_HOME")
    monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)
    monkeypatch.setenv("RVS_HOME", str(tmp_path / "stable"))
    monkeypatch.delenv("RVS_INSIDERS_HOME", raising=False)

    assert paths.rvs_home() == tmp_path / ".rvs-insiders"

    monkeypatch.setenv("RVS_INSIDERS_HOME", str(tmp_path / "insiders"))
    assert paths.rvs_home() == tmp_path / "insiders"

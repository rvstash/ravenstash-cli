from rvs import paths


def test_rvs_home_defaults_to_home_rvs(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("RVS_HOME", raising=False)
    monkeypatch.setattr(paths.Path, "home", lambda: tmp_path)

    assert paths.rvs_home() == tmp_path / ".rvs"


def test_rvs_home_uses_environment_override(monkeypatch, tmp_path) -> None:
    configured = tmp_path / "custom-rvs"
    monkeypatch.setenv("RVS_HOME", str(configured))

    assert paths.rvs_home() == configured
    assert paths.rvs_path("runtimes", "python") == configured / "runtimes" / "python"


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

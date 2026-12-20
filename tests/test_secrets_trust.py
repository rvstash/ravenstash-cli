"""Local trust in ``rvs.toml`` links."""

import os
import stat
from pathlib import Path

import pytest
import tomli_w
from rvs.secrets import link as link_mod
from rvs.secrets import trust, writers
from rvs.secrets.errors import SecretsError
from secrets_fakes import DEV_REF, PROJECT_REF


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership and modes")
TABLE = f'[secrets]\nproject = "{PROJECT_REF}"\nenvironment = "{DEV_REF}"\n'


@pytest.fixture
def home(monkeypatch, tmp_path: Path) -> Path:
    rvs_home = tmp_path / "rvs-home"
    monkeypatch.setenv("RVS_HOME", str(rvs_home))
    monkeypatch.delenv("RVS_SECRETS_TRUST_LINK", raising=False)
    trust.reset_process_state()
    return rvs_home


def flat(text: str) -> str:
    """*text* on one line: a warning wraps at the console width, and macOS's
    temporary directories under /private/var/folders are long enough to wrap it."""
    return " ".join(text.split())


def make_link(directory: Path, text: str = TABLE) -> link_mod.Link:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "rvs.toml"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o644)
    link = link_mod.discover(directory)
    assert link is not None
    return link


def test_a_recorded_link_is_trusted_until_one_byte_changes(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    assert trust.lookup(link) is None
    entry = trust.record(link, profile="default", account="ac_acme2345")

    assert trust.lookup(link) == entry
    assert entry.file == str(link.file)
    assert entry.trusted_at.endswith("Z")
    changed = make_link(tmp_path / "repo", TABLE + " ")
    assert trust.lookup(changed) is None


@POSIX
def test_the_store_is_private_and_written_atomically(home: Path, tmp_path: Path) -> None:
    trust.record(make_link(tmp_path / "repo"), profile="default", account=None)

    assert stat.S_IMODE(home.stat().st_mode) == 0o700
    assert stat.S_IMODE(trust.store_path().stat().st_mode) == 0o600
    assert sorted(item.name for item in home.iterdir()) == ["trusted-links.toml"]
    document = trust.store_path().read_text(encoding="utf-8")
    assert document.startswith("schema = 1\n")
    assert "account" not in document


def test_the_store_follows_rvs_home(monkeypatch, home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")
    trust.record(link, profile="default", account=None)
    monkeypatch.setenv("RVS_HOME", str(tmp_path / "another-home"))

    assert trust.lookup(link) is None
    assert trust.store_path() == tmp_path / "another-home" / "trusted-links.toml"


def test_trusting_again_replaces_the_entry_for_the_file(home: Path, tmp_path: Path) -> None:
    trust.record(make_link(tmp_path / "repo"), profile="default", account=None)
    link = make_link(tmp_path / "repo", TABLE + "# changed\n")

    trust.record(link, profile="work", account="ac_acme2345")

    entries = trust.load()
    assert len(entries) == 1
    assert (entries[0].sha256, entries[0].profile) == (link.sha256, "work")


@pytest.mark.parametrize(
    "content",
    [
        b"not toml [",
        b"\xff\xfe",
        b"schema = 2\nlink = []\n",
        b'schema = 1\nlink = "x"\n',
        b"schema = 1\n[[link]]\nfile = 3\n",
    ],
)
def test_a_corrupt_store_counts_as_empty(home: Path, tmp_path: Path, content: bytes) -> None:
    home.mkdir(mode=0o700)
    trust.store_path().write_bytes(content)
    trust.store_path().chmod(0o600)
    link = make_link(tmp_path / "repo")

    assert trust.load() == []
    trust.record(link, profile=None, account=None)
    assert trust.lookup(link) is not None


def test_an_oversized_store_counts_as_empty(monkeypatch, home: Path) -> None:
    home.mkdir(mode=0o700)
    trust.store_path().write_bytes(b"#" * 64)
    monkeypatch.setattr(trust, "MAX_STORE_BYTES", 32)

    assert trust.load() == []


def test_at_most_1000_entries_are_kept_oldest_first_out(home: Path, tmp_path: Path) -> None:
    home.mkdir(mode=0o700)
    old = [
        {
            "file": f"/old/{index}/rvs.toml",
            "sha256": "0" * 64,
            "trusted_at": f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}Z",
        }
        for index in range(trust.MAX_ENTRIES)
    ]
    trust.store_path().write_text(tomli_w.dumps({"schema": 1, "link": old}), encoding="utf-8")
    trust.store_path().chmod(0o600)

    trust.record(make_link(tmp_path / "repo"), profile=None, account=None)

    files = [entry.file for entry in trust.load()]
    assert len(files) == trust.MAX_ENTRIES
    assert "/old/0/rvs.toml" not in files
    assert "/old/1/rvs.toml" in files
    assert files[-1] == str(tmp_path / "repo" / "rvs.toml")


def test_forget_drops_every_entry_for_a_file(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")
    trust.record(link, profile=None, account=None)

    assert trust.forget(link.file) is True
    assert trust.forget(link.file) is False
    assert trust.lookup(link) is None


@POSIX
@pytest.mark.parametrize("target", ["file", "directory"])
def test_a_store_writable_by_others_is_ignored_with_a_warning(
    capsys, home: Path, tmp_path: Path, target: str
) -> None:
    link = make_link(tmp_path / "repo")
    trust.record(link, profile=None, account=None)
    (trust.store_path() if target == "file" else home).chmod(0o622 if target == "file" else 0o777)

    assert trust.lookup(link) is None
    assert trust.lookup(link) is None
    warnings = flat(capsys.readouterr().err)
    assert warnings.count("Ignoring the trusted links of rvs secrets") == 1
    assert "group or others can write it" in warnings
    with pytest.raises(trust.TrustStoreError):
        trust.record(link, profile=None, account=None)


@POSIX
def test_a_store_of_another_user_is_ignored(
    monkeypatch, capsys, home: Path, tmp_path: Path
) -> None:
    link = make_link(tmp_path / "repo")
    trust.record(link, profile=None, account=None)
    owner = os.stat(home).st_uid
    monkeypatch.setattr(trust.os, "geteuid", lambda: owner + 1)

    assert trust.load() == []
    assert "owned by another user" in flat(capsys.readouterr().err)


@POSIX
def test_a_symlinked_store_is_ignored(capsys, home: Path, tmp_path: Path) -> None:
    home.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere.toml"
    elsewhere.write_text("schema = 1\nlink = []\n", encoding="utf-8")
    trust.store_path().symlink_to(elsewhere)

    assert trust.load() == []
    assert "is not a regular file" in flat(capsys.readouterr().err)


@POSIX
def test_a_read_only_rvs_home_cannot_record(home: Path, tmp_path: Path) -> None:
    home.mkdir(mode=0o500)
    try:
        with pytest.raises(trust.TrustStoreError):
            trust.record(make_link(tmp_path / "repo"), profile=None, account=None)
    finally:
        home.chmod(0o700)


@POSIX
def test_a_failed_replace_leaves_no_temporary_file(monkeypatch, home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    def refuse(_source: object, _target: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(trust.os, "replace", refuse)

    with pytest.raises(trust.TrustStoreError, match="No space"):
        trust.record(link, profile=None, account=None)
    assert list(home.iterdir()) == []


def test_recording_makes_the_store_durable(monkeypatch, home: Path, tmp_path: Path) -> None:
    synced: list[Path] = []
    monkeypatch.setattr(writers, "fsync_directory", synced.append)

    trust.record(make_link(tmp_path / "repo"), profile=None, account=None)

    assert synced == [home]
    assert [path.name for path in home.iterdir()] == [trust.STORE_FILE_NAME]
    if os.name != "nt":
        assert stat.S_IMODE(trust.store_path().stat().st_mode) == 0o600


def test_the_sibling_symlink_attack_never_borrows_trust(home: Path, tmp_path: Path) -> None:
    trusted = make_link(tmp_path / "B")
    trust.record(trusted, profile=None, account=None)
    attacker = tmp_path / "A"
    attacker.mkdir()
    (attacker / "rvs.toml").symlink_to(Path("..") / "B" / "rvs.toml")

    with pytest.raises(SecretsError) as failure:
        link_mod.discover(attacker)

    assert failure.value.code == "LinkInvalid"
    assert "symbolic link" in str(failure.value)


# ── the gate ──────────────────────────────────────────────────────────────────


def gate(link: link_mod.Link, *, interactive: bool, can_record: bool = True, answer: bool = True):
    asked: list[str] = []

    def confirm(question: str) -> bool:
        asked.append(question)
        return answer

    decision = trust.require_trust(
        link,
        interactive=interactive,
        can_record=can_record,
        describe=lambda: ("SUMMARY", "ac_acme2345"),
        confirm=confirm,
        profile="default",
    )
    return decision, asked


def test_a_trusted_link_passes_without_a_question(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")
    entry = trust.record(link, profile="default", account=None)

    assert gate(link, interactive=False) == ((trust.STORE, entry), [])


def test_the_environment_variable_skips_the_check_with_a_warning_each_time(
    monkeypatch, capsys, home: Path, tmp_path: Path
) -> None:
    link = make_link(tmp_path / "repo")
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", "1")

    assert gate(link, interactive=False) == ((trust.ENVIRONMENT_VARIABLE, None), [])
    assert gate(link, interactive=False) == ((trust.ENVIRONMENT_VARIABLE, None), [])
    assert (
        capsys.readouterr().err.count(
            f"Using rvs.toml in {link.directory} without a trust check (RVS_SECRETS_TRUST_LINK=1)."
        )
        == 2
    )
    assert trust.load() == []


@pytest.mark.parametrize("value", ["true", "0", "", "yes", " 1"])
def test_other_values_of_the_variable_warn_and_are_ignored(
    monkeypatch, capsys, home: Path, tmp_path: Path, value: str
) -> None:
    link = make_link(tmp_path / "repo")
    monkeypatch.setenv("RVS_SECRETS_TRUST_LINK", value)

    with pytest.raises(SecretsError) as failure:
        gate(link, interactive=False)

    assert failure.value.code == "LinkNotTrusted"
    assert "only the value 1 skips the trust check" in capsys.readouterr().err


def test_an_untrusted_link_without_a_terminal_stops(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    with pytest.raises(SecretsError) as failure:
        gate(link, interactive=False)

    assert failure.value.exit_code == 1
    assert str(failure.value) == (
        f"rvs.toml in {link.directory} is not trusted. Check its [secrets] table, then run "
        "rvs secrets init --trust. In CI, pass --project and --env, or set "
        "RVS_SECRETS_TRUST_LINK=1 for the job."
    )


def test_automation_is_never_asked_and_never_implies_trust(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    with pytest.raises(SecretsError) as failure:
        gate(link, interactive=True, can_record=False)

    assert failure.value.code == "LinkNotTrusted"


def test_a_person_on_a_terminal_is_asked_with_the_server_names(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    (source, entry), asked = gate(link, interactive=True)

    assert asked == ["SUMMARY\nTrust this file for `rvs secrets` commands?"]
    assert source == trust.STORE
    assert entry is not None and entry.account == "ac_acme2345"
    assert trust.lookup(link) == entry


def test_declining_the_question_cancels(home: Path, tmp_path: Path) -> None:
    link = make_link(tmp_path / "repo")

    with pytest.raises(SecretsError) as failure:
        gate(link, interactive=True, answer=False)

    assert (failure.value.code, str(failure.value)) == ("Cancelled", "Cancelled.")
    assert trust.lookup(link) is None


def test_a_store_that_cannot_record_still_allows_this_run(
    monkeypatch, capsys, home: Path, tmp_path: Path
) -> None:
    link = make_link(tmp_path / "repo")

    def refuse(*_args: object, **_kwargs: object) -> trust.TrustEntry:
        raise trust.TrustStoreError("read-only")

    monkeypatch.setattr(trust, "record", refuse)

    assert gate(link, interactive=True)[0] == (trust.STORE, None)
    assert "could not record trust (read-only)" in capsys.readouterr().err

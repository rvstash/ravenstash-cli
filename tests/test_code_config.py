"""`git_protocol`, the stored ``code`` table, and `rvs code config`."""

import json
import tomllib
from typing import TYPE_CHECKING

import pytest
from code_support import CODE_META
from rvs import config as cfg_mod
from rvs import entrypoint


if TYPE_CHECKING:
    from code_support import CodeEnv


def _raw(code_env: CodeEnv) -> dict:
    return tomllib.loads(cfg_mod.CONFIG_FILE.read_text(encoding="utf-8"))


def test_git_protocol_is_https_when_unset(code_env: CodeEnv) -> None:
    assert cfg_mod.load().git_protocol is None
    assert cfg_mod.git_protocol() == "https"
    assert "git_protocol" not in _raw(code_env)

    result = code_env.invoke("config", "get", "git_protocol")

    assert result.exit_code == 0
    assert result.stdout == "https\n"


def test_config_set_get_and_list(code_env: CodeEnv) -> None:
    assert code_env.invoke("config", "set", "git_protocol", "ssh").exit_code == 0
    assert _raw(code_env)["git_protocol"] == "ssh"

    assert code_env.invoke("config", "get", "git_protocol").stdout == "ssh\n"
    assert code_env.invoke("config", "list").stdout == "git_protocol=ssh\n"
    listed = code_env.invoke("config", "list", root_json=True)
    assert json.loads(listed.stdout) == {"git_protocol": "ssh"}
    got = code_env.invoke("config", "get", "git_protocol", root_json=True)
    assert json.loads(got.stdout) == {"git_protocol": "ssh"}
    set_json = code_env.invoke("config", "set", "git_protocol", "https", root_json=True)
    assert json.loads(set_json.stdout) == {"git_protocol": "https"}
    assert cfg_mod.git_protocol() == "https"


def test_git_protocol_survives_other_saves(code_env: CodeEnv) -> None:
    cfg_mod.set_git_protocol("ssh")
    cfg_mod.set_profile_metadata("default", account_ref="ac_23456789")
    cfg_mod.set_credential_store("file")

    assert cfg_mod.load().git_protocol == "ssh"


def test_a_release_without_the_key_falls_back_to_https(code_env: CodeEnv) -> None:
    # An older rvs rebuilds the file from the fields it knows and drops the key.
    cfg_mod.set_git_protocol("ssh")
    raw = _raw(code_env)
    del raw["git_protocol"]
    del raw["profiles"]["default"]["code"]
    import tomli_w

    cfg_mod.CONFIG_FILE.write_text(tomli_w.dumps(raw), encoding="utf-8")

    cfg = cfg_mod.load()
    assert cfg_mod.git_protocol(cfg) == "https"
    assert cfg.profiles["default"].code is None


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("get", "editor"), 'Unknown configuration key "editor".'),
        (("set", "editor", "vim"), 'Unknown configuration key "editor".'),
        (("set", "git_protocol", "ftp"), 'Invalid value "ftp" for git_protocol: use https or ssh.'),
    ],
)
def test_unknown_keys_and_values_are_usage_errors(
    code_env: CodeEnv, args: tuple[str, ...], message: str
) -> None:
    result = code_env.invoke("config", *args)

    assert result.exit_code == 2
    assert message in result.stderr
    assert cfg_mod.load().git_protocol is None

    as_json = code_env.invoke("config", *args, root_json=True)
    envelope = json.loads(as_json.stderr)
    assert as_json.exit_code == 2
    assert envelope["code"] == "UsageInvalid"
    assert envelope["level"] == "error"
    assert envelope["message"] == message


def test_hand_edited_invalid_git_protocol_is_a_config_error(
    code_env: CodeEnv, monkeypatch, capsys
) -> None:
    text = cfg_mod.CONFIG_FILE.read_text(encoding="utf-8")
    cfg_mod.CONFIG_FILE.write_text(f'git_protocol = "gopher"\n{text}', encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["rvs", "code", "config", "get", "git_protocol"])

    with pytest.raises(SystemExit) as raised:
        entrypoint.main()

    assert raised.value.code == 1
    err = " ".join(capsys.readouterr().err.split())
    assert "git_protocol must be one of: https, ssh" in err
    assert "rvs profile delete --all" in err


def test_code_table_round_trips_and_omits_nulls(code_env: CodeEnv) -> None:
    stored = cfg_mod.load().profiles["default"].code
    assert stored == cfg_mod.parse_code_endpoints(CODE_META, profile_name="default")
    assert _raw(code_env)["profiles"]["default"]["code"] == {
        "git_hosts": CODE_META["git_hosts"],
        "ssh": CODE_META["ssh"],
        "features": CODE_META["features"],
        "minimum_git_version": "2.30.0",
    }

    without = {**CODE_META, "git_hosts": {"internal": "https://git.rvsta.sh", "global": None}}
    without["ssh"] = None
    without.pop("minimum_git_version")
    code_env.write_profile(code_meta=without)

    raw_code = _raw(code_env)["profiles"]["default"]["code"]
    assert raw_code == {
        "git_hosts": {"internal": "https://git.rvsta.sh"},
        "features": CODE_META["features"],
    }
    loaded = cfg_mod.load().profiles["default"].code
    assert loaded is not None
    assert loaded.global_git_host is None
    assert loaded.ssh is None
    assert loaded.minimum_git_version is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"git_hosts": None}, "Git hosts are missing"),
        ({"git_hosts": {"internal": "http://git.example.test"}}, "must use HTTPS"),
        ({"git_hosts": {"internal": "https://git.example.test/base"}}, "must not contain a path"),
        ({"git_hosts": {"internal": 7}}, "internal Git host is missing"),
        ({"ssh": {"port": 0}}, "SSH port is invalid"),
        ({"ssh": {"port": True}}, "SSH port is invalid"),
        ({"ssh": []}, "SSH settings must be a table"),
        ({"ssh": {"port": 22, "host_key_fingerprints": "SHA256:x"}}, "fingerprints are invalid"),
        ({"features": "repositories"}, "features must be a list"),
        ({"minimum_git_version": "two"}, "minimum Git version is invalid"),
    ],
)
def test_invalid_code_discovery_is_refused(change: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        cfg_mod.parse_code_endpoints({**CODE_META, **change}, profile_name="default")

    with pytest.raises(ValueError, match="must be a table"):
        cfg_mod.parse_code_endpoints([], profile_name="default")


def test_code_discovery_accepts_loopback_http_and_ignores_unknown_keys() -> None:
    endpoints = cfg_mod.parse_code_endpoints(
        {
            "git_hosts": {"internal": "http://localhost:6021", "global": "http://127.0.0.1:6022"},
            "ssh": None,
            "features": ["repositories", "Not A Feature", 3, "repositories"],
            "minimum_git_version": None,
            "something_new": {"x": 1},
        },
        profile_name="dev",
    )

    assert endpoints.internal_git_host == "http://localhost:6021"
    assert endpoints.global_git_host == "http://127.0.0.1:6022"
    assert endpoints.features == ("repositories",)
    assert endpoints.ssh is None


WEB_GIT_BASES = [
    {"realm": "internal", "base": "https://app.example.test/code/in"},
    {"realm": "global", "base": "https://APP.example.test/code/"},
    {"realm": "global", "base": "https://code.example.test"},
]


def test_web_git_bases_round_trip_normalized(code_env: CodeEnv) -> None:
    code_env.write_profile(code_meta={**CODE_META, "web_git_bases": WEB_GIT_BASES})

    stored = _raw(code_env)["profiles"]["default"]["code"]["web_git_bases"]
    assert stored == [
        {"realm": "internal", "base": "https://app.example.test/code/in"},
        {"realm": "global", "base": "https://app.example.test/code"},
        {"realm": "global", "base": "https://code.example.test"},
    ]
    loaded = cfg_mod.load().profiles["default"].code
    assert loaded is not None
    assert loaded.web_git_bases == tuple(
        cfg_mod.CodeWebGitBase(item["realm"], item["base"]) for item in stored
    )
    # A server or profile from before web address bases has none, and stores no key.
    assert cfg_mod.parse_code_endpoints(CODE_META, profile_name="default").web_git_bases == ()
    code_env.write_profile()
    assert "web_git_bases" not in _raw(code_env)["profiles"]["default"]["code"]


def test_web_git_bases_skip_unknown_realms_and_refuse_bad_entries() -> None:
    endpoints = cfg_mod.parse_code_endpoints(
        {**CODE_META, "web_git_bases": [{"realm": "elsewhere", "base": "https://x.test"}]},
        profile_name="default",
    )
    assert endpoints.web_git_bases == ()

    for value, message in (
        ({"realm": "internal"}, "web address bases must be a list"),
        ([{"realm": "internal", "base": 3}], "web address bases are invalid"),
        ([{"realm": "internal", "base": "http://app.example.test/code"}], "must use HTTPS"),
        ([{"realm": "internal", "base": "https://app.example.test/code?x=1"}], "query string"),
        ([{"realm": "internal", "base": "https://a.test"}] * 21, "must be a list"),
    ):
        with pytest.raises(ValueError, match=message):
            cfg_mod.parse_code_endpoints(
                {**CODE_META, "web_git_bases": value}, profile_name="default"
            )


def test_unsaved_profile_uses_production_git_hosts(code_env: CodeEnv) -> None:
    assert cfg_mod.load().active_profile("other").code is None
    assert cfg_mod.DEFAULT_CODE_ENDPOINTS.internal_git_host == "https://git.rvsta.sh"
    assert cfg_mod.DEFAULT_CODE_ENDPOINTS.global_git_host == "https://git.ravenstash.com"
    assert cfg_mod.DEFAULT_CODE_ENDPOINTS.features is None

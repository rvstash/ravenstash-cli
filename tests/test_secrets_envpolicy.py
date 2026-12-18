"""The child-environment policy of `rvs secrets run`: names, environment, and sizes."""

import json
import os
import sys
from pathlib import Path

import pytest
from rvs import subprocesses
from rvs.auth.control import CHILD_EXCLUDED_VARIABLES
from rvs.secrets import envpolicy
from rvs.secrets.errors import SecretsError


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX byte environments")
FIXTURE = Path(__file__).parent / "fixtures" / "run-refused-names.json"

# One name per entry of the list, spelled as a secret could be: exact names as
# written and lower case, prefixes with a suffix.
REFUSED_EXAMPLES = sorted(
    {
        spelled
        for _category, names in envpolicy.REFUSED_NAMES
        for name in names
        for spelled in (
            (f"{name[:-1]}X", f"{name[:-1].lower()}x")
            if name.endswith("*")
            else (name, name.lower(), name.title())
        )
    }
)
ADMITTED_EXAMPLES = [
    "DATABASE_URL",
    "API_KEY",
    "ENV",
    "NETRC",
    "CARGO_HOME",
    "YARN_CACHE_FOLDER",
    "GOPATH",
    "GOPROXY",
    "LDAP_URL",
    "LCD",
    "XDG",
    "RVS",
    "PATH_PREFIX",
    "MY_HOME",
    "HOMEBREW_PREFIX",
    "CCACHE_DIR",
    "PIP_TIMEOUT",
    "GIT_AUTHOR_NAME",
    "NODE_ENV",
    "COR_PROFILER_PATH_64",
    "a.b",
    "x-y",
]


def refused(call, *args, **kwargs) -> SecretsError:
    with pytest.raises(SecretsError) as raised:
        call(*args, **kwargs)
    return raised.value


# ── the list ──────────────────────────────────────────────────────────────────


def test_the_published_fixture_equals_the_module() -> None:
    published = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert [(item["name"], tuple(item["names"])) for item in published["categories"]] == list(
        envpolicy.REFUSED_NAMES
    )


def test_every_entry_appears_once() -> None:
    names = [name.upper() for _category, items in envpolicy.REFUSED_NAMES for name in items]

    assert len(names) == len(set(names))
    assert "ENV" not in names


@pytest.mark.parametrize("key", REFUSED_EXAMPLES)
def test_every_category_is_refused_ignoring_case(key: str) -> None:
    assert envpolicy.refused_entry(key) is not None


@pytest.mark.parametrize("key", ADMITTED_EXAMPLES)
def test_other_names_are_admitted(key: str) -> None:
    assert envpolicy.refused_entry(key) is None


@pytest.mark.parametrize("key", ["ACTIONS_ID_TOKEN_REQUEST_URL", "actions_id_token_request_token"])
def test_the_github_oidc_request_variables_need_allow_env(key: str) -> None:
    # A nested `rvs` or another tool would send its OIDC token request there.
    error = refused(envpolicy.check_names, [key], allowed=[])

    assert error.code == "ProtectedVariable"
    assert error.details == {"keys": [key]}
    envpolicy.check_names([key], allowed=[key.upper()])


def test_prefixes_match_only_their_prefix() -> None:
    assert envpolicy.refused_entry("LD_PRELOAD") == "LD_*"
    assert envpolicy.refused_entry("ld") == "LD"
    assert envpolicy.refused_entry("GIT_CONFIG_GLOBAL") == "GIT_CONFIG*"
    assert envpolicy.refused_entry("git_config") == "GIT_CONFIG*"
    assert envpolicy.refused_entry("CORECLR_PROFILER_PATH_64") == "CORECLR_PROFILER_PATH*"
    assert envpolicy.refused_entry("bash_func_x%%") == "BASH_FUNC_*"
    assert envpolicy.refused_entry("Rvs_Anything") == "RVS_*"


# ── checking a bundle ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("key", ["RVS_TOKEN", "rvs_x", "Rvs_Native_Token", "RVS_"])
def test_rvs_names_are_never_injected_even_when_allowed(key: str) -> None:
    error = refused(envpolicy.check_names, ["DB_HOST", key], allowed=[key, key.upper()])

    assert (error.code, error.exit_code) == ("ProtectedVariable", 1)
    assert str(error) == (
        f"Secrets named RVS_* are reserved for rvs and are never injected: {key}. Rename them."
    )
    assert error.details == {"keys": [key]}


def test_refused_names_need_allow_env_and_are_listed_sorted() -> None:
    error = refused(envpolicy.check_names, ["NODE_OPTIONS", "DB_HOST", "ld_preload"], allowed=[])

    assert error.code == "ProtectedVariable"
    assert str(error) == (
        "Secrets named ld_preload, NODE_OPTIONS can load code into the program or redirect "
        "its tools. Pass --allow-env NAME for each one you expect."
    )


def test_allow_env_admits_exact_names_ignoring_case() -> None:
    envpolicy.check_names(["NODE_OPTIONS", "ld_preload"], allowed=["node_options", "LD_PRELOAD"])

    error = refused(envpolicy.check_names, ["LD_PRELOAD", "LD_AUDIT"], allowed=["LD_PRELOAD"])
    assert error.details == {"keys": ["LD_AUDIT"]}
    # A pattern is not a name: it admits nothing.
    error = refused(envpolicy.check_names, ["LD_PRELOAD"], allowed=["LD_*"])
    assert error.details == {"keys": ["LD_PRELOAD"]}


def test_reserved_names_are_refused_before_other_names() -> None:
    error = refused(envpolicy.check_names, ["NODE_OPTIONS", "RVS_TOKEN"], allowed=[])

    assert "reserved for rvs" in str(error)


def test_the_check_does_not_depend_on_the_inherited_environment(monkeypatch) -> None:
    monkeypatch.setenv("NODE_OPTIONS", "--inspect")
    for variable in ("LD_PRELOAD", "PATH"):
        monkeypatch.delenv(variable, raising=False)

    for preserve in (False, True):
        error = refused(
            envpolicy.prepare, [("NODE_OPTIONS", "x")], ["true"], allowed=[], preserve=preserve
        )
        assert error.details == {"keys": ["NODE_OPTIONS"]}
        error = refused(envpolicy.prepare, [("PATH", "x")], ["true"], allowed=[], preserve=preserve)
        assert error.details == {"keys": ["PATH"]}


def test_long_lists_name_twenty_keys_then_a_count() -> None:
    keys = [f"LD_K{index:02d}" for index in range(25)]

    error = refused(envpolicy.check_names, keys, allowed=[])

    assert ", +5 more can load code" in str(error)
    assert error.details == {"keys": keys}


# ── the child environment ─────────────────────────────────────────────────────


@POSIX
def test_the_posix_environment_drops_credentials_and_keeps_the_rest(monkeypatch) -> None:
    removed = (*CHILD_EXCLUDED_VARIABLES, *envpolicy.RUN_REMOVED_VARIABLES)
    for name in removed:
        monkeypatch.setenv(name, "credential")
    kept = {
        "RVS_AUTH": "oidc",
        "RVS_WORKLOAD": "wk_23456789",
        "RVS_NATIVE_TOKEN": "short-lived",
        "RVS_NETRC": "/tmp/netrc",
        "RVS_PROFILE": "work",
        "UNRELATED": "yes",
    }
    for name, value in kept.items():
        monkeypatch.setenv(name, value)

    child = envpolicy.posix_environment([("DB_HOST", "db")], preserve=False)

    assert isinstance(child.variables, dict)
    for name in removed:
        assert name.encode() not in child.variables
    for name, value in kept.items():
        assert child.variables[name.encode()] == value.encode()
    assert child.variables[b"DB_HOST"] == b"db"
    assert set(envpolicy.RUN_REMOVED_VARIABLES) == {
        "RVS_GITHUB_TOKEN",
        "RVS_OCI_CREDENTIAL_FILE",
        "RVS_SECRETS_TRUST_LINK",
    }


@POSIX
def test_inherited_bytes_and_secret_values_reach_the_child_unchanged(monkeypatch) -> None:
    monkeypatch.setattr(os, "environb", {b"LATIN1": b"caf\xe9", b"PATH": b"/usr/bin"})

    child = envpolicy.posix_environment(
        [("GREETING", "h\u00e9llo\r\n\u2028:ok:"), ("EMPTY", "")], preserve=False
    )

    assert child.variables[b"LATIN1"] == b"caf\xe9"
    assert child.variables[b"GREETING"] == "h\u00e9llo\r\n\u2028:ok:".encode()
    assert child.variables[b"EMPTY"] == b""


@POSIX
def test_secrets_replace_inherited_variables_unless_preserved(monkeypatch) -> None:
    monkeypatch.setattr(os, "environb", {b"DB_HOST": b"inherited", b"db_host": b"lower"})
    secrets = [("DB_HOST", "secret"), ("API_KEY", "key")]

    replaced = envpolicy.posix_environment(secrets, preserve=False)
    preserved = envpolicy.posix_environment(secrets, preserve=True)

    assert replaced.variables[b"DB_HOST"] == b"secret"
    assert replaced.variables[b"db_host"] == b"lower"  # POSIX names are case-sensitive
    assert replaced.replaced == ["DB_HOST"]
    assert preserved.variables[b"DB_HOST"] == b"inherited"
    assert preserved.variables[b"API_KEY"] == b"key"
    assert preserved.replaced == []


@POSIX
@pytest.mark.parametrize(
    ("original", "expected"),
    [(b"/opt/lib", b"/opt/lib"), (None, None)],
    ids=["caller-had-one", "caller-had-none"],
)
def test_the_frozen_library_path_is_undone_in_bytes(monkeypatch, original, expected) -> None:
    environment = {b"LD_LIBRARY_PATH": b"/tmp/_MEIbundle"}
    if original is not None:
        environment[b"LD_LIBRARY_PATH_ORIG"] = original
    monkeypatch.setattr(os, "environb", environment)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")

    child = envpolicy.posix_environment([], preserve=False)

    assert child.variables.get(b"LD_LIBRARY_PATH") == expected
    assert b"LD_LIBRARY_PATH_ORIG" not in child.variables


def test_a_simulated_windows_merge_ignores_case() -> None:
    inherited = {
        "Path": r"C:\Windows",
        "DB_HOST": "inherited",
        "RVS_TOKEN": "not here: child_environment removes it",
        "rvs_secrets_trust_link": "1",
        "Rvs_Oci_Credential_File": "x",
        "RVS_AUTH": "token",
    }
    inherited.pop("RVS_TOKEN")

    child = envpolicy.windows_environment(
        [("db_host", "secret"), ("New", "n")], preserve=False, inherited=inherited
    )

    assert child.variables == {
        "Path": r"C:\Windows",
        "db_host": "secret",
        "New": "n",
        "RVS_AUTH": "token",
    }
    assert child.replaced == ["db_host"]

    kept = envpolicy.windows_environment(
        [("db_host", "secret")], preserve=True, inherited={"DB_HOST": "inherited"}
    )
    assert kept.variables == {"DB_HOST": "inherited"}


def test_merge_reports_every_inherited_name_a_secret_meets() -> None:
    environment = {"A": "1", "b": "2"}

    met = envpolicy.merge(environment, [("A", "x"), ("B", "y")], preserve=False, ignore_case=True)

    assert met == ["A", "B"]
    assert environment == {"A": "x", "B": "y"}


def test_notes_name_keys_only_at_most_ten() -> None:
    names = [f"K{index:02d}" for index in range(12)]
    child = envpolicy.ChildEnvironment({}, replaced=names, non_posix=["a.b", "c-d"])

    lines = envpolicy.notes(child)

    assert lines == [
        "Replaced 12 inherited variables: K00, K01, K02, K03, K04, K05, K06, K07, K08, K09, "
        "+2 more (use --preserve-env to keep them).",
        "2 secrets have names that are not POSIX variable names (contain . or -): a.b, c-d. "
        "They are set anyway.",
    ]
    single = envpolicy.ChildEnvironment({}, replaced=["A"], non_posix=["a.b"])
    assert envpolicy.notes(single) == [
        "Replaced 1 inherited variable: A (use --preserve-env to keep them).",
        "1 secret has a name that is not a POSIX variable name (it contains . or -): a.b. "
        "It is set anyway.",
    ]
    assert envpolicy.notes(envpolicy.ChildEnvironment({}, replaced=[], non_posix=[])) == []


# ── sizes ─────────────────────────────────────────────────────────────────────


def _variable(total: int) -> dict[bytes, bytes]:
    """One variable whose ``KEY=VALUE\\0`` string is *total* bytes."""
    return {b"K": b"v" * (total - 3)}


def test_linux_accepts_a_variable_of_exactly_128_kib() -> None:
    envpolicy.check_posix_size(_variable(131_072), ["true"], linux=True, maximum=2_097_152)


def test_linux_refuses_a_variable_one_byte_over_128_kib() -> None:
    error = refused(
        envpolicy.check_posix_size,
        _variable(131_073),
        ["true"],
        linux=True,
        maximum=2_097_152,
    )

    assert (error.code, error.exit_code) == ("EnvironmentTooLarge", 1)
    assert str(error) == (
        "K is too large for a process environment variable (129 KiB; the limit here is 128 KiB). "
        "Use rvs secrets export --format json -o FILE and read the file in the program."
    )


def test_other_posix_systems_check_only_the_total() -> None:
    envpolicy.check_posix_size(_variable(131_073), ["true"], linux=False, maximum=1_048_576)


def test_the_total_counts_strings_and_pointers_against_arg_max() -> None:
    variables = {b"A": b"1", b"BB": b"22"}
    argv = ["prog", "x"]
    # "A=1\0" + "BB=22\0" + "prog\0" + "x\0" and 8 bytes per pointer with two NULLs.
    expected = 4 + 6 + 5 + 2 + 8 * (2 + 2 + 2)
    assert envpolicy.posix_size(variables, argv) == expected

    envpolicy.check_posix_size(variables, argv, linux=True, maximum=expected + 4_096)
    error = refused(
        envpolicy.check_posix_size, variables, argv, linux=True, maximum=expected + 4_095
    )
    assert str(error) == (
        "The selected secrets are too large for a process environment (1 KiB in total; the "
        "limit here is 0 KiB). Use rvs secrets export --format json -o FILE and read the file "
        "in the program."
    )


def test_a_mocked_arg_max_sets_the_limit(monkeypatch) -> None:
    monkeypatch.setattr(os, "sysconf", lambda name: 2_097_152, raising=False)
    assert envpolicy.arg_max() == 2_097_152
    assert envpolicy.argument_limit(envpolicy.arg_max()) == 2_093_056

    def unavailable(_name: str) -> int:
        raise ValueError("unknown")

    monkeypatch.setattr(os, "sysconf", unavailable, raising=False)
    assert envpolicy.arg_max() is None
    assert envpolicy.argument_limit(None) == 131_072


def test_four_mebibytes_of_values_exceed_an_eight_mebibyte_stack() -> None:
    # Linux gives arguments a quarter of the stack limit: 2 MiB of 8 MiB.
    variables = {f"V{index:02d}".encode(): b"x" * 65_536 for index in range(64)}

    error = refused(envpolicy.check_posix_size, variables, ["true"], linux=True, maximum=2_097_152)

    assert "(4,097 KiB in total; the limit here is 2,044 KiB)" in str(error)


def test_windows_accepts_32767_utf16_units_and_refuses_one_more() -> None:
    envpolicy.check_windows_size({"K": "v" * 32_765})
    # A character outside the BMP is two UTF-16 units.
    envpolicy.check_windows_size({"K": "v" * 32_763 + "\U0001f600"})

    error = refused(envpolicy.check_windows_size, {"OK": "x", "K": "v" * 32_766})

    assert (error.code, error.exit_code) == ("EnvironmentTooLarge", 1)
    assert str(error) == (
        "K is too long for a Windows environment variable (32,768 UTF-16 units; the limit is "
        "32,767). Use rvs secrets export --format json -o FILE and read the file in the program."
    )
    error = refused(envpolicy.check_windows_size, {"K": "v" * 32_764 + "\U0001f600"})
    assert "(32,768 UTF-16 units" in str(error)


@POSIX
def test_prepare_checks_the_size_of_the_final_environment(monkeypatch) -> None:
    monkeypatch.setattr(os, "environb", {b"PATH": b"/usr/bin"})
    monkeypatch.setattr(envpolicy, "arg_max", lambda: 8_192)

    error = refused(envpolicy.prepare, [("BIG", "x" * 5_000)], ["true"], allowed=[], preserve=False)

    assert error.code == "EnvironmentTooLarge"


def test_the_child_environment_never_holds_control_credentials(monkeypatch) -> None:
    for name in CHILD_EXCLUDED_VARIABLES:
        monkeypatch.setenv(name, "credential")

    text = subprocesses.child_environment()

    assert not set(CHILD_EXCLUDED_VARIABLES) & set(text)

"""``git-credential-rvs``: git's credential protocol, the fast path, and the minted Git token.

git runs ``git-credential-rvs [--profile NAME] get|store|erase`` with
``key=value`` lines on stdin. For ``get`` on a Git host of the profile the
helper prints ``username``, ``password``, and ``password_expiry_utc``; every
failure is one stderr line starting with "Ravenstash: " and ``quit=1``.
"""

import hashlib
import io
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import NamedTuple

import httpx2 as httpx
import pytest
import rvs
from code_support import API_URL, CODE_META, CodeEnv, error, needs_git
from rvs import config as cfg_mod
from rvs import output
from rvs.auth import credentials
from rvs.code import credential_helper, git_credential, hostconfig


MINT = "/v0/code/mint-token"
USER_TOKEN = "rvs_ust" + "A" * 43
GIT_TOKEN = "rvs_cgt_" + "G" * 40
EXPIRES_AT = "2026-12-17T15:04:05Z"
EXPIRY_UTC = 1797519845
MINTED = {
    "username": "__token__",
    "password": GIT_TOKEN,
    "expires_at": EXPIRES_AT,
    "repository_ref": "cr_7kq2m9xd",
    "access": "write",
    "actions": ["content.read", "content.write"],
    "git_url": "https://git.rvsta.sh/acme/widget.git",
}
REQUEST = "protocol=https\nhost=git.rvsta.sh\npath=acme/widget.git\n\n"
ANSWER = f"username=__token__\npassword={GIT_TOKEN}\npassword_expiry_utc={EXPIRY_UTC}\n"


class Result(NamedTuple):
    exit_code: int | str | None
    stdout: str
    stderr: str


class _Stdin:
    def __init__(self, text: str, *, terminal: bool = False) -> None:
        self.buffer = io.BytesIO(text.encode("utf-8"))
        self._terminal = terminal

    def isatty(self) -> bool:
        return self._terminal


@pytest.fixture
def helper(code_env: CodeEnv, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]):
    """Run ``git-credential-rvs`` in-process against the fake API of ``code_env``."""
    monkeypatch.setenv("RVS_HOME", str(code_env.tmp_path / ".rvs"))
    monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)

    def run(*arguments: str, stdin: str = REQUEST, terminal: bool = False) -> Result:
        monkeypatch.setattr(sys, "argv", ["git-credential-rvs", *arguments])
        monkeypatch.setattr(sys, "stdin", _Stdin(stdin, terminal=terminal))
        try:
            credential_helper.main()
        except SystemExit as exc:
            code = exc.code
        else:
            code = 0
        output.set_json(False)
        captured = capsys.readouterr()
        return Result(code, captured.out, captured.err)

    return run


def _signed_in_with_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RVS_TOKEN", USER_TOKEN)


def _failed(result: Result, line: str) -> None:
    assert result == Result(1, "quit=1\n", f"Ravenstash: {line}\n")


# ── Arguments and the protocol ───────────────────────────────────────────────


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["get"], (None, "get")),
        (["--profile", "staging", "get"], ("staging", "get")),
        (["--profile=staging", "store"], ("staging", "store")),
        (["erase"], (None, "erase")),
    ],
)
def test_arguments_name_a_profile_and_an_operation(arguments, expected) -> None:
    assert credential_helper.parse_arguments(arguments) == expected


@pytest.mark.parametrize(
    "arguments",
    [
        [],
        ["--profile"],
        ["--profile", "x"],
        ["--profile=", "get"],
        ["--verbose", "get"],
        ["a", "b"],
    ],
)
def test_bad_arguments_are_one_failure_line(helper, arguments: list[str]) -> None:
    result = helper(*arguments)

    _failed(result, credential_helper.USAGE)


def test_bad_arguments_in_a_terminal_do_not_wait_for_input(helper) -> None:
    result = helper(stdin="", terminal=True)

    _failed(result, credential_helper.USAGE)


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_explains_that_git_runs_the_helper(helper, flag: str) -> None:
    result = helper(flag)

    assert result.exit_code == 0
    assert result.stdout.startswith(credential_helper.USAGE)
    assert "rvs auth setup-git" in result.stdout


def test_request_lines_are_read_up_to_the_blank_line() -> None:
    stream = io.BytesIO(
        b"protocol=https\r\nhost=git.rvsta.sh\nwwwauth[]=Basic realm=x\nwwwauth[]=Bearer\n"
        b"capability[]=authtype\nnot a pair\n\nhost=ignored\n"
    )

    assert credential_helper.read_request(stream) == {
        "protocol": ["https"],
        "host": ["git.rvsta.sh"],
        "wwwauth[]": ["Basic realm=x", "Bearer"],
        "capability[]": ["authtype"],
    }


# ── The fast path ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("operation", ["store", "erase", "capability", "future-operation"])
def test_operations_other_than_get_print_nothing(helper, operation: str) -> None:
    stdin = f"protocol=https\nhost=git.rvsta.sh\nusername=__token__\npassword={GIT_TOKEN}\n\n"

    assert helper(operation, stdin=stdin) == Result(0, "", "")


@pytest.mark.parametrize(
    "stdin",
    [
        "protocol=https\nhost=github.com\npath=acme/widget.git\n\n",
        "protocol=https\nhost=git.rvsta.sh.example.com\npath=acme/widget.git\n\n",
        "protocol=http\nhost=git.rvsta.sh\npath=acme/widget.git\n\n",
        "protocol=ssh\nhost=git.rvsta.sh\npath=acme/widget.git\n\n",
        "protocol=https\nhost=git.rvsta.sh:8443\npath=acme/widget.git\n\n",
        "protocol=https\npath=acme/widget.git\n\n",
        "host=git.rvsta.sh\n\n",
        "",
    ],
    ids=[
        "another host",
        "a lookalike host",
        "plain http",
        "ssh",
        "another port",
        "no host",
        "no protocol",
        "no request",
    ],
)
def test_get_for_anything_but_a_git_host_prints_nothing(helper, stdin: str) -> None:
    assert helper("get", stdin=stdin) == Result(0, "", "")


_STAGING_REQUEST = "protocol=https\nhost=git.staging.example.test\npath=acme/widget.git\n\n"


def _helper_for(code_env: CodeEnv, key: str) -> None:
    with code_env.git_config.open("a", encoding="utf-8") as config:
        config.write(
            f"[{key}]\n\thelper =\n\thelper = !'/home/ann/.local/bin/git-credential-rvs'\n"
        )


@needs_git
def test_a_profile_without_git_hosts_says_why_it_cannot_answer(helper, code_env) -> None:
    code_env.write_profile(code_meta=None)
    _helper_for(code_env, 'credential "https://git.staging.example.test"')

    result = helper("get", stdin=_STAGING_REQUEST)

    _failed(
        result,
        "profile default has no Code Git hosts yet, so it cannot sign in to "
        "git.staging.example.test; run `rvs auth login` to discover them",
    )


@needs_git
def test_a_named_profile_without_git_hosts_is_named_in_the_command(helper, code_env) -> None:
    code_env.write_profile(code_meta=None)
    _helper_for(code_env, 'credential "https://git.staging.example.test"')

    result = helper("--profile", "staging", "get", stdin=_STAGING_REQUEST)

    assert result.exit_code == 1
    assert "profile staging has no Code Git hosts yet" in result.stderr
    assert "run `rvs auth login --profile staging` to discover them" in result.stderr


def test_a_helper_for_every_host_stays_silent_for_other_hosts(helper, code_env) -> None:
    code_env.write_profile(code_meta=None)
    _helper_for(code_env, "credential")

    assert helper("get", stdin=_STAGING_REQUEST) == Result(0, "", "")


def test_a_profile_with_git_hosts_stays_silent_for_other_hosts(helper, code_env) -> None:
    _helper_for(code_env, 'credential "https://git.staging.example.test"')

    assert helper("get", stdin=_STAGING_REQUEST) == Result(0, "", "")


_WEB_META = {
    **CODE_META,
    "web_git_bases": [
        {"realm": "internal", "base": "https://app.example.test/code/in"},
        {"realm": "global", "base": "https://app.example.test/code"},
        {"realm": "global", "base": "https://code.example.test"},
    ],
}


@pytest.mark.parametrize(
    ("host", "path"),
    [
        ("app.example.test", "code/in/acme/widget"),
        ("app.example.test", "code/in/cr_7kq2m9xd.git/info/lfs"),
        ("app.example.test", "code/alice/widget"),
        ("code.example.test", "alice/widget"),
        ("APP.example.test:443", "code/in/acme/widget.git"),
    ],
)
def test_get_mints_for_a_web_address_of_a_git_repository(
    helper, code_env, monkeypatch, host: str, path: str
) -> None:
    code_env.write_profile(code_meta=_WEB_META)
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, json=MINTED)

    result = helper("get", stdin=f"protocol=https\nhost={host}\npath={path}\n\n")

    assert result == Result(0, ANSWER, "")
    (request,) = code_env.requests("POST", MINT)
    # Code maps the web address to its Git repository; the helper sends it as git gave it.
    assert json.loads(request.content) == {"host": host, "path": path}


@pytest.mark.parametrize(
    "stdin",
    [
        "protocol=https\nhost=app.example.test\npath=settings/profile\n\n",
        "protocol=https\nhost=app.example.test\npath=codex/acme/widget\n\n",
        "protocol=https\nhost=app.example.test\n\n",
        "protocol=http\nhost=app.example.test\npath=code/in/acme/widget\n\n",
        "protocol=https\nhost=other.example.test\npath=code/in/acme/widget\n\n",
    ],
    ids=["another path", "a longer first segment", "no path", "plain HTTP", "another host"],
)
def test_other_addresses_of_a_web_host_print_nothing(helper, code_env, stdin: str) -> None:
    code_env.write_profile(code_meta=_WEB_META)

    assert helper("get", stdin=stdin) == Result(0, "", "")
    assert code_env.requests("POST", MINT) == []


def test_web_git_bases_are_read_from_the_selected_profile(rvs_home: Path) -> None:
    _write_config(
        rvs_home,
        _TWO_PROFILES + '[[profiles.solo.code.web_git_bases]]\nrealm = "internal"\n'
        'base = "https://App.example.test:443/code/in/"\n'
        '[[profiles.solo.code.web_git_bases]]\nrealm = "global"\nbase = 7\n'
        '[[profiles.solo.code.web_git_bases]]\nrealm = "global"\nbase = "ftp://x.test"\n',
    )

    assert hostconfig.web_git_bases() == ()
    assert hostconfig.web_git_bases("solo") == (("https://app.example.test", "code/in"),)
    assert hostconfig.known_git_host_origins() == (
        *hostconfig.DEFAULT_GIT_HOSTS,
        "http://localhost:6021",
        "http://localhost:6022",
        "https://git.example.test",
    )
    assert hostconfig.known_git_host_origins(web=True)[-1] == "https://app.example.test"


@pytest.mark.parametrize(
    ("origin", "path", "expected"),
    [
        ("https://a.test", "code/in/acme/widget", True),
        ("https://a.test", "/code/in/acme/widget.git/info/lfs/", True),
        ("https://a.test", "code/in", True),
        ("https://a.test", "code/inside/widget", False),
        ("https://a.test", None, False),
        ("https://b.test", "code/in/acme/widget", False),
        ("https://root.test", "acme/widget", True),
    ],
)
def test_web_git_addresses(origin: str, path: str | None, expected: bool) -> None:
    bases = (("https://a.test", "code/in"), ("https://root.test", ""))
    assert hostconfig.is_web_git_address(origin, path, bases) is expected


def test_without_git_the_helper_is_not_configured_for_the_host(monkeypatch) -> None:
    from rvs.code import credential_config

    monkeypatch.setattr(credential_config, "helper_entries", lambda cwd=None: None)

    assert not credential_helper.configured_for("https://git.staging.example.test")


def test_without_git_an_undiscovered_profile_stays_silent_for_other_hosts(
    helper, code_env, monkeypatch
) -> None:
    # The portable bundle's smoke test runs the helper where no git is installed.
    from rvs.code import credential_config

    code_env.write_profile(code_meta=None)
    monkeypatch.setattr(credential_config, "find_program", lambda _name: None)

    assert helper("get", stdin="protocol=https\nhost=example.com\n\n") == Result(0, "", "")


def test_undiscovered_profiles(rvs_home: Path) -> None:
    assert hostconfig.undiscovered_profile() == ("default", True)
    _write_config(rvs_home, _TWO_PROFILES)

    assert hostconfig.undiscovered_profile() == ("work", True)
    assert hostconfig.undiscovered_profile("unsaved") == ("unsaved", False)
    assert hostconfig.undiscovered_profile("dev") is None
    _write_config(rvs_home, "not = [toml")
    assert hostconfig.undiscovered_profile() is None
    _write_config(rvs_home, "[profiles]\ndefault = 1\n")
    assert hostconfig.undiscovered_profile() is None


def _modules_loaded_by_the_helper(tmp_path: Path, *arguments: str, stdin: str) -> list[str]:
    script = textwrap.dedent(
        """
        import sys
        sys.argv = ["git-credential-rvs", *sys.argv[1:]]
        from rvs.code import credential_helper
        try:
            credential_helper.main()
        finally:
            sys.stderr.write("\\n".join(sorted(sys.modules)))
        """
    )
    home = tmp_path / ".rvs"
    home.mkdir(exist_ok=True)
    (home / "config.toml").write_text(
        'schema_version = 2\n[profiles.default]\napi_url = "https://api.example.test"\n'
        "[profiles.default.code]\nfeatures = []\n"
        '[profiles.default.code.git_hosts]\ninternal = "https://git.rvsta.sh"\n'
        '[[profiles.default.code.web_git_bases]]\nrealm = "internal"\n'
        'base = "https://app.example.test/code/in"\n',
        encoding="utf-8",
    )
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("RVS_")
    } | {"PYTHONPATH": str(Path(rvs.__file__).resolve().parents[1]), "RVS_HOME": str(home)}
    # -S: no site-packages, so only what the helper imports itself can load.
    result = subprocess.run(
        [sys.executable, "-S", "-c", script, *arguments],
        input=stdin.encode(),
        capture_output=True,
        check=False,
        env=environment,
    )
    assert (result.returncode, result.stdout) == (0, b"")
    return result.stderr.decode().splitlines()


@pytest.mark.parametrize(
    ("operation", "stdin"),
    [
        ("store", f"protocol=https\nhost=git.rvsta.sh\npassword={GIT_TOKEN}\n\n"),
        ("erase", "protocol=https\nhost=git.rvsta.sh\n\n"),
        ("get", "protocol=https\nhost=github.com\npath=acme/widget.git\n\n"),
        ("get", "protocol=https\nhost=git.ravenstash.com\npath=acme/widget.git\n\n"),
        ("get", "protocol=https\nhost=app.example.test\npath=settings\n\n"),
    ],
    ids=[
        "store",
        "erase",
        "another host",
        "a host the profile does not have",
        "a web host outside its bases",
    ],
)
def test_the_fast_path_imports_only_the_standard_library(
    tmp_path: Path, operation: str, stdin: str
) -> None:
    modules = _modules_loaded_by_the_helper(tmp_path, operation, stdin=stdin)

    top_level = {name.split(".")[0] for name in modules}
    assert top_level - set(sys.stdlib_module_names) - {"__main__"} == {"rvs"}
    assert {name for name in modules if name.split(".")[0] == "rvs"} == {
        "rvs",
        "rvs.code",
        "rvs.code.credential_helper",
        "rvs.code.hostconfig",
        "rvs.identity",
        "rvs.paths",
    }
    assert not {"typer", "rich", "click", "httpx2"} & top_level


def test_a_refused_git_token_is_explained_without_loading_terminal_output() -> None:
    script = textwrap.dedent(
        """
        import sys
        from rvs.client import ApiError
        from rvs.code import git_credential
        refusal = ApiError(
            403,
            {
                "code": "CodeBetaAccessRequired",
                "message": "No access.",
                "request_access_url": "https://ravenstash.com/code/",
            },
        )
        print(git_credential._api_failure(refusal, "default", "default"))
        print(" ".join(sorted({name.split(".")[0] for name in sys.modules})))
        """
    )
    environment = {name: value for name, value in os.environ.items() if not name.startswith("RVS_")}
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, check=True, env=environment
    )

    line, modules = result.stdout.decode().splitlines()
    assert line == "No access. Request access: https://ravenstash.com/code/"
    assert not {"typer", "rich", "click"} & set(modules.split())


# ── Git hosts of the profile ─────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("protocol", "host", "expected"),
    [
        ("https", "git.rvsta.sh", "https://git.rvsta.sh"),
        ("HTTPS", "Git.RVSTA.sh", "https://git.rvsta.sh"),
        ("https", "git.rvsta.sh:443", "https://git.rvsta.sh"),
        ("https", "git.rvsta.sh.", "https://git.rvsta.sh"),
        ("http", "localhost:6021", "http://localhost:6021"),
        ("http", "localhost:80", "http://localhost"),
        ("http", "[::1]:6021", "http://[::1]:6021"),
        ("ssh", "git.rvsta.sh", None),
        ("https", "", None),
        ("https", "git.rvsta.sh:port", None),
        ("https", "user@git.rvsta.sh", None),
        ("https", "git.rvsta.sh/path", None),
    ],
)
def test_git_sends_hosts_that_compare_with_the_stored_origins(protocol, host, expected) -> None:
    assert hostconfig.origin(protocol, host) == expected


def test_default_git_hosts_are_the_production_hosts() -> None:
    assert hostconfig.DEFAULT_GIT_HOSTS == (
        cfg_mod.DEFAULT_INTERNAL_GIT_HOST,
        cfg_mod.DEFAULT_GLOBAL_GIT_HOST,
    )


def _write_config(home: Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(text, encoding="utf-8")


_TWO_PROFILES = """schema_version = 2
default_profile = "work"
[profiles.work]
api_url = "https://api.example.test"
[profiles.dev]
api_url = "http://localhost:6010"
[profiles.dev.code]
features = []
[profiles.dev.code.git_hosts]
internal = "http://localhost:6021"
global = "http://localhost:6022"
[profiles.solo.code]
features = []
[profiles.solo.code.git_hosts]
internal = "https://git.example.test"
"""


@pytest.fixture
def rvs_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    home = tmp_path / ".rvs"
    monkeypatch.setenv("RVS_HOME", str(home))
    for variable in ("RVS_PROFILE", "RVS_SESSION_ID"):
        monkeypatch.delenv(variable, raising=False)
    return home


def test_profiles_use_their_discovered_hosts_or_the_production_ones(rvs_home: Path) -> None:
    _write_config(rvs_home, _TWO_PROFILES)

    assert hostconfig.git_host_origins() == hostconfig.DEFAULT_GIT_HOSTS
    assert hostconfig.git_host_origins("dev") == ("http://localhost:6021", "http://localhost:6022")
    assert hostconfig.git_host_origins("solo") == ("https://git.example.test",)
    assert hostconfig.git_host_origins("unsaved") == hostconfig.DEFAULT_GIT_HOSTS


def test_without_a_configuration_the_production_hosts_apply(rvs_home: Path) -> None:
    assert hostconfig.git_host_origins() == hostconfig.DEFAULT_GIT_HOSTS


def test_the_profile_is_selected_as_rvs_selects_it(
    rvs_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_config(rvs_home, _TWO_PROFILES)
    raw = hostconfig.read_config()
    assert raw is not None

    assert hostconfig.selected_profile(raw) == "work"
    assert hostconfig.selected_profile({}) == "default"
    monkeypatch.setenv("RVS_SESSION_ID", "shell-1")
    cfg_mod.CONFIG_DIR = rvs_home
    try:
        assert cfg_mod.save_session(cfg_mod.SessionContext(profile="solo"))
    finally:
        cfg_mod.CONFIG_DIR = cfg_mod.rvs_home()
    assert hostconfig.selected_profile(raw) == "solo"
    monkeypatch.setenv("RVS_PROFILE", "dev")
    assert hostconfig.selected_profile(raw) == "dev"
    assert hostconfig.selected_profile(raw, "explicit") == "explicit"


@pytest.mark.parametrize(
    "text",
    [
        "not = [toml",
        "profiles = 1\n",
        "[profiles]\ndefault = 1\n",
        "[profiles.default]\ncode = 1\n",
        "[profiles.default.code]\ngit_hosts = 1\n",
        '[profiles.default.code.git_hosts]\nglobal = "https://git.ravenstash.com"\n',
        '[profiles.default.code.git_hosts]\ninternal = "https://git.rvsta.sh/path"\n',
        '[profiles.default.code.git_hosts]\ninternal = "https://git.rvsta.sh"\nglobal = 1\n',
    ],
)
def test_an_unreadable_configuration_is_unknown(rvs_home: Path, text: str) -> None:
    _write_config(rvs_home, text)

    assert hostconfig.git_host_origins() is None


def test_an_unreadable_session_file_is_ignored(rvs_home: Path, monkeypatch) -> None:
    monkeypatch.setenv("RVS_SESSION_ID", "shell-1")
    sessions = rvs_home / "sessions"
    sessions.mkdir(parents=True)
    digest = hashlib.sha256(b"shell-1").hexdigest()[:32]
    (sessions / f"{digest}.toml").write_text("not toml [", encoding="utf-8")

    assert hostconfig.selected_profile({}) == "default"


def test_a_configuration_that_cannot_be_opened_is_unknown(rvs_home: Path) -> None:
    (rvs_home / "config.toml").mkdir(parents=True)

    assert hostconfig.git_host_origins() is None


# ── Minting ───────────────────────────────────────────────────────────────────


def test_get_mints_a_git_token_for_the_path_git_sent(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, json=MINTED)

    result = helper("get")

    assert result == Result(0, ANSWER, "")
    (request,) = code_env.requests("POST", MINT)
    # Exactly the host and path git gave; never an account.
    assert json.loads(request.content) == {"host": "git.rvsta.sh", "path": "acme/widget.git"}
    assert request.headers["Authorization"] == f"Bearer {USER_TOKEN}"


def test_get_forwards_the_challenge_and_the_host_port_as_git_sent_them(
    helper, code_env, monkeypatch
) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.write_profile(
        code_meta={
            **CODE_META,
            "git_hosts": {"internal": "http://localhost:6021", "global": "http://localhost:6022"},
        }
    )
    code_env.add("POST", MINT, json=MINTED)

    result = helper(
        "get",
        stdin=(
            "protocol=http\nhost=localhost:6022\npath=/in/cr_7kq2m9xd\n"
            f'wwwauth[]={"x" * 5000}\nwwwauth[]=Basic realm="Ravenstash"\n\n'
        ),
    )

    assert result == Result(0, ANSWER, "")
    assert code_env.request_json("POST", MINT) == {
        "host": "localhost:6022",
        "path": "/in/cr_7kq2m9xd",
        "challenge": 'Basic realm="Ravenstash"',
    }


def test_a_profile_named_by_the_helper_entry_is_used(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    cfg = cfg_mod.load()
    cfg.profiles["staging"] = cfg_mod.ProfileConfig(
        api_url="https://staging-api.example.test",
        code=cfg_mod.parse_code_endpoints(
            {**CODE_META, "git_hosts": {"internal": "https://git.example.test"}},
            profile_name="staging",
        ),
    )
    cfg_mod.save(cfg)
    code_env.mock.add_response(
        method="POST", url="https://staging-api.example.test/v0/code/mint-token", json=MINTED
    )
    stdin = "protocol=https\nhost=git.example.test\npath=acme/widget.git\n\n"

    assert helper("--profile", "staging", "get", stdin=stdin) == Result(0, ANSWER, "")
    # The default profile does not have this Git host.
    assert helper("get", stdin=stdin) == Result(0, "", "")


def test_nothing_the_helper_answers_is_written_to_disk(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, json=MINTED)

    assert helper("get").exit_code == 0
    assert helper("store", stdin=REQUEST.replace("\n\n", f"\npassword={GIT_TOKEN}\n\n")) == (
        Result(0, "", "")
    )

    for path in code_env.tmp_path.rglob("*"):
        if path.is_file():
            assert GIT_TOKEN.encode() not in path.read_bytes(), path


def test_an_expiry_the_helper_cannot_read_is_left_out(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, json={**MINTED, "expires_at": "2026-12-17T15:04:05"})

    result = helper("get")

    assert result == Result(0, f"username=__token__\npassword={GIT_TOKEN}\n", "")


def test_an_api_deprecation_warning_reaches_stderr(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    monkeypatch.setattr("rvs.client._deprecation_warned", False)
    code_env.add(
        "POST",
        MINT,
        json=MINTED,
        headers={"Deprecation": "true", "Sunset": "Fri, 01 Jan 2027 00:00:00 GMT"},
    )

    result = helper("get")

    assert result.stdout == ANSWER
    assert result.stderr.startswith("Ravenstash: This rvs release uses an API that Ravenstash ")
    assert "2027-01-01" in result.stderr
    assert len(result.stderr.splitlines()) == 1


# ── Failures: one line and quit=1 ─────────────────────────────────────────────


def test_without_a_sign_in_git_is_told_to_sign_in(helper) -> None:
    _failed(helper("get"), "sign in with `rvs auth login`")


def test_a_named_profile_without_a_sign_in_names_the_profile(helper, code_env) -> None:
    cfg = cfg_mod.load()
    cfg.profiles["staging"] = cfg_mod.ProfileConfig(api_url=API_URL)
    cfg_mod.save(cfg)

    _failed(
        helper("--profile", "staging", "get"), "sign in with `rvs auth login --profile staging`"
    )


def test_a_rejected_sign_in_is_the_sign_in_line(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, status=401, json=error("Unauthorized", "Authentication required"))

    _failed(helper("get"), "sign in with `rvs auth login`")


def test_a_missing_path_names_setup_git(helper, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)

    _failed(helper("get", stdin="protocol=https\nhost=git.rvsta.sh\n\n"), git_credential.NO_PATH)


def test_a_missing_or_unreadable_git_repository_has_one_answer(
    helper, code_env, monkeypatch
) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, status=404, json=error("NotFound", "Not found"))

    _failed(helper("get"), "Git repository not found or no access")


def test_an_ambiguous_path_prints_the_servers_stable_urls(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    message = (
        "acme/widget matches several Git repositories you can read; use one of: "
        "https://git.rvsta.sh/in/cr_7kq2m9xd.git, https://git.rvsta.sh/in/cr_8kq2m9xd.git"
    )
    matches = [
        {"git_url": "https://git.rvsta.sh/in/cr_7kq2m9xd.git"},
        {"git_url": "https://git.rvsta.sh/in/cr_8kq2m9xd.git"},
    ]
    code_env.add(
        "POST",
        MINT,
        status=409,
        json=error("RepositoryTargetAmbiguous", message, {"matches": matches}),
    )

    _failed(helper("get"), message)


def test_an_ambiguous_path_without_urls_in_the_message_lists_them(
    helper, code_env, monkeypatch
) -> None:
    _signed_in_with_token(monkeypatch)
    matches = [{"git_url": "https://git.rvsta.sh/in/cr_7kq2m9xd.git"}, {"ref": "x"}]
    code_env.add(
        "POST",
        MINT,
        status=409,
        json=error("RepositoryTargetAmbiguous", "Ambiguous", {"matches": matches}),
    )

    _failed(helper("get"), "Ambiguous; use one of: https://git.rvsta.sh/in/cr_7kq2m9xd.git")


def test_beta_access_required_prints_the_servers_message_and_link(
    helper, code_env, monkeypatch
) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add(
        "POST",
        MINT,
        status=403,
        json=error(
            "CodeBetaAccessRequired",
            "Ravenstash Code is in private beta.\nAsk for access.",
            {"request_access_url": "https://ravenstash.com/code/"},
        ),
    )

    _failed(
        helper("get"),
        "Ravenstash Code is in private beta. Ask for access. "
        "Request access: https://ravenstash.com/code/",
    )


def test_other_refusals_print_the_servers_message(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add(
        "POST", MINT, status=403, json=error("Forbidden", "A Git token cannot mint a Git token.")
    )

    _failed(helper("get"), "A Git token cannot mint a Git token.")


def test_rate_limits_are_retried_then_reported(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add(
        "POST",
        MINT,
        status=429,
        json=error("RateLimited", "Too many requests."),
        headers={"Retry-After": "1"},
        reusable=True,
    )

    _failed(helper("get"), "Too many requests. Try again in 1 seconds.")
    assert len(code_env.requests("POST", MINT)) == 3


def test_a_retired_route_asks_for_an_update(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, status=410, json=error("ApiRouteRetired", "Retired"))

    result = helper("get")

    assert result.exit_code == 1
    assert result.stderr.startswith("Ravenstash: This rvs release is no longer supported")
    assert "rvs update" in result.stderr


def test_an_unreachable_api_is_one_line(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.mock.add_exception(httpx.ConnectError("refused"), is_reusable=True)

    _failed(helper("get"), f"could not reach {API_URL}: refused")


@pytest.mark.parametrize(
    "body",
    [
        {**MINTED, "password": "two\nlines"},
        {**MINTED, "username": ""},
        {key: value for key, value in MINTED.items() if key != "password"},
        ["not", "an", "object"],
    ],
)
def test_an_unexpected_answer_is_never_passed_to_git(helper, code_env, monkeypatch, body) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.add("POST", MINT, json=body)

    _failed(helper("get"), git_credential.INVALID_ANSWER)


def test_an_answer_that_is_not_json_is_one_line(helper, code_env, monkeypatch) -> None:
    _signed_in_with_token(monkeypatch)
    code_env.mock.add_response(method="POST", url=f"{API_URL}{MINT}", content=b"<html>")

    _failed(helper("get"), git_credential.INVALID_ANSWER)


def test_an_invalid_rvs_token_is_one_line(helper, monkeypatch) -> None:
    monkeypatch.setenv("RVS_TOKEN", "not-a-token")

    _failed(
        helper("get"),
        "RVS_TOKEN does not hold a current rvs_ust, rvs_uot, or rvs_oat token; unset it to use "
        "your sign-in",
    )


def test_a_conflicting_ci_environment_is_one_line(helper, monkeypatch) -> None:
    monkeypatch.setenv("RVS_AUTH", "sometimes")

    result = helper("get")

    assert result.exit_code == 1
    assert result.stderr.startswith("Ravenstash: RVS_AUTH must be `token`, `oidc`, or `kubernetes`")
    assert result.stdout == "quit=1\n"


def test_a_locked_store_prints_the_store_state_line(helper, monkeypatch) -> None:
    def locked(profile: str, *, refresh: bool = True) -> str:
        raise credentials._state_error(
            credentials.STORE_LOCKED, "vault", "The vault store is locked."
        )

    monkeypatch.setattr("rvs.auth.get_token", locked)

    _failed(
        helper("get"),
        "The vault store is locked. Run `rvs auth storage unlock` in a terminal, then run the "
        "command again.",
    )


def test_a_login_issued_by_another_api_is_never_sent(helper, code_env) -> None:
    cfg = cfg_mod.load()
    cfg.profiles["default"].credential_api_url = "https://other-api.example.test"
    cfg_mod.save(cfg)

    result = helper("get")

    assert result.exit_code == 1
    assert result.stderr.startswith(
        "Ravenstash: The stored login for profile 'default' was issued by "
        "https://other-api.example.test"
    )


def test_a_configuration_the_cli_refuses_is_one_line(helper, code_env) -> None:
    (code_env.tmp_path / ".rvs" / "config.toml").write_text("schema_version = 99\n")

    result = helper("get")

    assert result.exit_code == 1
    assert result.stdout == "quit=1\n"
    assert len(result.stderr.splitlines()) == 1
    assert "schema 99" in result.stderr
    assert result.stderr.rstrip().endswith("reinstall rvs to use a release that supports it.")


def test_an_unparsable_configuration_reaches_the_cli_error(helper, code_env) -> None:
    (code_env.tmp_path / ".rvs" / "config.toml").write_text("not = [toml")

    result = helper("get", stdin="protocol=https\nhost=github.com\npath=a/b.git\n\n")

    assert result.exit_code == 1
    assert result.stderr.startswith("Ravenstash: could not read ")


def test_shared_code_that_prints_and_exits_becomes_one_line(helper, monkeypatch) -> None:
    def fatal(profile: str, *, refresh: bool = True) -> str:
        output.fatal("first part\nsecond part")

    monkeypatch.setattr("rvs.auth.get_token", fatal)

    _failed(helper("get"), "first part second part")


def test_an_unexpected_error_is_one_line(helper, monkeypatch) -> None:
    def broken(profile: str, *, refresh: bool = True) -> str:
        raise RuntimeError("broken")

    monkeypatch.setattr("rvs.auth.get_token", broken)

    _failed(helper("get"), "could not get a Git token: broken")


# ── Sessions and CI federation ────────────────────────────────────────────────


def _session_profile(*, expires_at: str) -> None:
    cfg = cfg_mod.load()
    profile = cfg.profiles["default"]
    profile.credential_store = "keyring"
    profile.credential_type = "expiring"
    profile.credential_api_url = API_URL
    profile.expires_at = expires_at
    profile.refresh_expires_at = "2099-01-02T00:00:00+00:00"
    cfg_mod.save(cfg)


def test_the_profiles_session_signs_the_request(helper, code_env, memory_keyring) -> None:
    _session_profile(expires_at="2099-01-01T00:00:00+00:00")
    memory_keyring.values["default"] = "session-access-token"
    code_env.add("POST", MINT, json=MINTED)

    assert helper("get") == Result(0, ANSWER, "")
    (request,) = code_env.requests("POST", MINT)
    assert request.headers["Authorization"] == "Bearer session-access-token"


def test_an_expired_session_is_refreshed_first(helper, code_env, memory_keyring) -> None:
    _session_profile(expires_at="2000-01-01T00:00:00+00:00")
    memory_keyring.values["default"] = "old-access-token"
    memory_keyring.values["default:refresh"] = "refresh-token"
    code_env.add(
        "POST",
        "/v0/platform/auth/device/refresh",
        json={
            "access_token": "new-access-token",
            "refresh_token": "new-refresh-token",
            "expires_in": 900,
            "refresh_expires_in": 86400,
        },
    )
    code_env.add("GET", "/v0/artifacts/meta", status=404, json=error("NotFound", "Not found"))
    code_env.add("GET", "/v0/code/meta", json=CODE_META)
    code_env.add("POST", MINT, json=MINTED)

    assert helper("get") == Result(0, ANSWER, "")
    (request,) = code_env.requests("POST", MINT)
    assert request.headers["Authorization"] == "Bearer new-access-token"
    # The rotated session is kept as by every command; the Git token is not.
    assert memory_keyring.values["default"] == "new-access-token"
    assert GIT_TOKEN not in memory_keyring.values.values()


class _Workload:
    def __init__(self, api_origin: str) -> None:
        self.api_origin = api_origin
        self.session = "rvs_wis" + "W" * 43


def test_ci_federation_signs_with_the_workload_session(helper, code_env, monkeypatch) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", "wk_23456789")
    monkeypatch.setattr("rvs.auth.workload_session", lambda profile: _Workload(API_URL))
    code_env.add("POST", MINT, json=MINTED)

    assert helper("get") == Result(0, ANSWER, "")
    (request,) = code_env.requests("POST", MINT)
    assert request.headers["Authorization"] == f"Bearer {'rvs_wis' + 'W' * 43}"


def test_a_workload_session_for_another_api_is_never_sent(helper, monkeypatch) -> None:
    monkeypatch.setenv("RVS_WORKLOAD", "wk_23456789")
    monkeypatch.setattr(
        "rvs.auth.workload_session", lambda profile: _Workload("https://other.example.test")
    )

    _failed(helper("get"), "the CI workload session was issued for another Ravenstash API")


def test_answer_streams_are_explicit() -> None:
    stdout, stderr = io.StringIO(), io.StringIO()

    status = git_credential.answer(
        {"protocol": ["https"], "host": ["git.rvsta.sh"]},
        profile=None,
        stdout=stdout,
        stderr=stderr,
    )

    assert status == 1
    assert stdout.getvalue() == "quit=1\n"
    assert stderr.getvalue() == f"Ravenstash: {git_credential.NO_PATH}\n"

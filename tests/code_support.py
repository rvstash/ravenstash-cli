"""Shared harness for `rvs code` tests: an isolated profile, a fake API, and git.

Use the ``code_env`` fixture (from ``conftest.py``)::

    def test_view(code_env):
        code_env.resolve("acme/widget", repository=git_repository())
        result = code_env.invoke("repo", "view", "-R", "acme/widget", "--json", "name")
        assert json.loads(result.stdout) == {"name": "widget"}

The fake API is ``httpx2_mock`` behind a real :class:`rvs.client.ApiClient`, so
requests, error envelopes, and paging go through the production code.
"""

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
from rich.console import Console
from rvs import config as cfg_mod
from rvs import interactive, output
from rvs.client import ApiClient
from rvs.code import meta
from typer.testing import CliRunner


API_URL = "https://api.example.test"
INTERNAL_HOST = "https://git.rvsta.sh"
GLOBAL_HOST = "https://git.ravenstash.com"
WEB_HOST = "https://app.ravenstash.com"
PERSONAL_REF = "ac_23456789"
ORG_REF = "ac_3456789a"
REPO_REF = "cr_7kq2m9xd"
NAMESPACE_REF = "in_abcdefgh"
ALL_FEATURES = [
    "repositories",
    "pulls",
    "issues",
    "labels",
    "milestones",
    "statuses",
    "webhooks",
    "imports",
    "releases",
    "forks",
    "deploy_keys",
    "browse",
    "review_comments",
]
CODE_META: dict[str, Any] = {
    "git_hosts": {"internal": INTERNAL_HOST, "global": GLOBAL_HOST},
    "ssh": {"port": 22, "host_key_fingerprints": ["SHA256:testfingerprint"]},
    "features": ALL_FEATURES,
    "minimum_git_version": "2.30.0",
}
SCHEMA_DIR = Path(__file__).parent / "code_schemas"
# A build sandbox, such as Nix's, has no git; tests that run it are skipped there.
NO_GIT = "needs git, which is not on PATH"
needs_git = pytest.mark.skipif(shutil.which("git") is None, reason=NO_GIT)

runner = CliRunner()


# Fields of a Git repository that `resolve` and listings send as null; only the
# Git repository's own route fills them.
RESOLVE_NULLS = frozenset({"parent", "forks_count"})


def git_repository(
    name: str = "widget",
    namespace: str = "acme",
    *,
    realm: str = "internal",
    ref: str = REPO_REF,
    account_ref: str = ORG_REF,
    account_handle: str = "acme",
    **overrides: Any,
) -> dict[str, Any]:
    """A Git repository object, as the API would send it."""
    host = INTERNAL_HOST if realm == "internal" else GLOBAL_HOST
    prefix = "in" if realm == "internal" else "gn"
    web = (
        f"{WEB_HOST}/code/in/{namespace}/{name}"
        if realm == "internal"
        else f"{WEB_HOST}/code/{namespace}/{name}"
    )
    ssh_host = host.removeprefix("https://")
    repository: dict[str, Any] = {
        "account": {"handle": account_handle, "ref": account_ref},
        "allow_fast_forward": True,
        "allow_merge_commit": True,
        "allow_rebase_merge": False,
        "allow_squash_merge": True,
        "archived_at": None,
        "birds_count": 3,
        "capabilities": [
            "code.content.read",
            "code.content.write",
            "code.repository.settings.manage",
        ],
        "clone_https_url": f"{host}/{namespace}/{name}.git",
        "clone_ssh_url": f"git@{ssh_host}:{namespace}/{name}.git",
        "created_at": "2026-12-01T10:00:00Z",
        "default_branch": "main",
        "default_branch_renamed": None,
        "deleted_at": None,
        "description": "A widget",
        "fork_state": None,
        "forks_count": 0,
        "html_url": web,
        "import_state": None,
        "is_fork": False,
        "name": name,
        "namespace": {
            "name": namespace,
            "realm": realm,
            "ref": NAMESPACE_REF if realm == "internal" else "gn_abcdefgh",
        },
        "parent": None,
        "participation": "signed_in",
        "pushed_at": "2026-12-02T10:00:00Z",
        "ref": ref,
        "restore_until": None,
        "revision": 4,
        "stable_url": f"{host}/{prefix}/{ref}.git",
        "state": "active",
        "storage_location": None,
        "topics": ["cli"],
        "updated_at": "2026-12-03T10:00:00Z",
        "visibility": "private",
        "website": None,
    }
    repository.update(overrides)
    return repository


def namespace(
    name: str = "acme",
    *,
    ref: str = NAMESPACE_REF,
    realm: str = "internal",
    account_ref: str = ORG_REF,
    account_handle: str = "acme",
    account_type: str = "organization",
    is_default: bool = True,
) -> dict[str, Any]:
    return {
        "account": {"handle": account_handle, "ref": account_ref, "type": account_type},
        "created_at": "2026-12-01T10:00:00Z",
        "is_default": is_default,
        "name": name,
        "realm": realm,
        "ref": ref,
        "storage_location": None,
        "updated_at": "2026-12-01T10:00:00Z",
    }


def page(items: list[Any], next_cursor: str | None = None) -> dict[str, Any]:
    return {"items": items, "next_cursor": next_cursor}


def error(code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}, "request_id": None}


class Screen(io.StringIO):
    """What a terminal got, with the escape sequences."""

    def lists(self) -> list[list[str]]:
        """The lines of each list to choose from, as it was drawn and drawn again."""
        frames = re.split(r"\r?(?:\x1b\[1A|\x1b\[2K|\x1b\[\?25[lh]|\r)+", self.getvalue())
        return [frame.splitlines() for frame in frames if re.search(r"^>", frame, re.M)]


class CodeEnv:
    """An isolated rvs home with a signed-in profile, a fake API, and a git sandbox."""

    def __init__(self, monkeypatch: Any, tmp_path: Path, httpx2_mock: Any) -> None:
        self.monkeypatch = monkeypatch
        self.tmp_path = tmp_path
        self.mock = httpx2_mock
        config_dir = tmp_path / ".rvs"
        monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
        monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")
        monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
        for variable in (
            "RVS_ACCOUNT_REF",
            "RVS_API_URL",
            "RVS_AUTH",
            "RVS_ENV_FILE",
            "RVS_PROFILE",
            "RVS_SESSION_ID",
            "RVS_TOKEN",
            "RVS_WORKLOAD",
            "GIT_EDITOR",
            "VISUAL",
            "EDITOR",
        ):
            monkeypatch.delenv(variable, raising=False)
        home = tmp_path / "home"
        home.mkdir()
        self.git_config = home / ".gitconfig"
        self.git_config.write_text(
            "[user]\n\tname = Test\n\temail = test@example.test\n"
            '[init]\n\tdefaultBranch = main\n[protocol "file"]\n\tallow = always\n',
            encoding="utf-8",
        )
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(self.git_config))
        monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
        monkeypatch.setenv("GIT_TERMINAL_PROMPT", "0")
        self.work = tmp_path / "work"
        self.work.mkdir()
        monkeypatch.chdir(self.work)
        meta._attempted.clear()
        monkeypatch.setattr(
            ApiClient,
            "from_profile",
            classmethod(
                lambda cls, profile=None: cls(
                    api_url=API_URL,
                    token="rvs_test_session",
                    profile=profile or "default",
                    allow_refresh=False,
                )
            ),
        )
        self.write_profile()

    # ── Profile ──────────────────────────────────────────────────────────────

    def write_profile(
        self,
        *,
        code_meta: dict[str, Any] | None = CODE_META,
        git_protocol: str | None = None,
        active_account_ref: str | None = None,
        accounts: dict[str, cfg_mod.AccountContext] | None = None,
    ) -> None:
        cfg = cfg_mod.RvsConfig(git_protocol=git_protocol)
        cfg.profiles["default"] = cfg_mod.ProfileConfig(
            api_url=API_URL,
            account_ref=PERSONAL_REF,
            active_account_ref=active_account_ref,
            accounts=accounts or {},
            code=(
                cfg_mod.parse_code_endpoints(code_meta, profile_name="default")
                if code_meta is not None
                else None
            ),
        )
        cfg_mod.save(cfg)

    # ── Fake API ─────────────────────────────────────────────────────────────

    def add(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        status: int = 200,
        params: dict[str, Any] | None = None,
        any_params: bool = False,
        match_json: Any = None,
        headers: dict[str, str] | None = None,
        reusable: bool = False,
    ) -> None:
        """Answer one request to the API path *path* (``/v0/...``)."""
        url: Any = f"{API_URL}{path}"
        if any_params:
            url = re.compile(re.escape(url) + r"(\?.*)?$")
        kwargs: dict[str, Any] = {
            "method": method,
            "url": url,
            "status_code": status,
            "is_reusable": reusable,
        }
        if json is not None:
            kwargs["json"] = json
        if params is not None:
            kwargs["match_params"] = {key: str(value) for key, value in params.items()}
        if match_json is not None:
            kwargs["match_json"] = match_json
        if headers is not None:
            kwargs["headers"] = headers
        self.mock.add_response(**kwargs)

    def resolve(
        self,
        path: str,
        *,
        repository: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        redirected: bool = False,
        canonical_path: str | None = None,
        status: int = 200,
        json: Any = None,
    ) -> dict[str, Any]:
        """Answer ``GET /v0/code/repositories/resolve?path=...`` with *repository*.

        Like the server, the answer sends ``parent`` and ``forks_count`` as
        ``null`` (when *repository* has them), which only the Git repository's
        own route fills.
        """
        repo = repository if repository is not None else git_repository()
        body = json
        if body is None:
            sent = {key: None if key in RESOLVE_NULLS else value for key, value in repo.items()}
            body = {
                "canonical_path": canonical_path or f"{repo['namespace']['name']}/{repo['name']}",
                "redirected": redirected,
                "repository": sent,
            }
        self.add(
            "GET",
            "/v0/code/repositories/resolve",
            params={"path": path, **(params or {})},
            json=body,
            status=status,
        )
        return repo

    def detail(self, repository: dict[str, Any]) -> None:
        """Answer ``GET /v0/code/repositories/<ref>`` with the whole *repository*."""
        self.add("GET", f"/v0/code/repositories/{repository['ref']}", json=repository)

    def requests(self, method: str | None = None, path: str | None = None) -> list[Any]:
        found = self.mock.get_requests()
        return [
            request
            for request in found
            if (method is None or request.method == method)
            and (path is None or request.url.path == path)
        ]

    def request_json(self, method: str, path: str) -> Any:
        matches = self.requests(method, path)
        assert matches, f"no {method} {path}"
        return json.loads(matches[-1].content or b"null")

    # ── CLI ──────────────────────────────────────────────────────────────────

    def invoke(self, *args: str, input: str | None = None, root_json: bool = False) -> Any:
        from rvs.cli import app

        argv = ["--json"] if root_json else []
        result = runner.invoke(app, [*argv, "code", *args], input=input)
        output.set_json(False)
        return result

    def interactive(self, enabled: bool = True, *, stdout: bool = True) -> None:
        """Make the code commands see a terminal, so that they may ask; *stdout* off is a pipe."""
        from rvs.code import cli as code_cli

        self.monkeypatch.setattr(code_cli, "stdin_is_terminal", lambda: enabled)
        self.monkeypatch.setattr(code_cli, "stdout_is_terminal", lambda: enabled and stdout)

    def press(self, *keys: str, width: int = 80, height: int = 24) -> Screen:
        """Answer the questions of a command with *keys*, in a terminal with the real selector."""
        screen = Screen()
        pressed = iter(keys)
        console = Console(file=screen, force_terminal=True, width=width, height=height, emoji=False)
        self.interactive()
        self.monkeypatch.setattr(output, "console", console)
        self.monkeypatch.setattr(interactive, "terminal_available", lambda: True)
        self.monkeypatch.setattr(interactive, "_raw_terminal", contextlib.nullcontext)
        self.monkeypatch.setattr(interactive, "_read_selector_key", lambda: next(pressed))
        return screen

    # ── git ──────────────────────────────────────────────────────────────────

    def git(self, *args: str, cwd: Path | None = None) -> str:
        if shutil.which("git") is None:
            pytest.skip(NO_GIT)
        completed = subprocess.run(
            ["git", *args],
            cwd=cwd or self.work,
            capture_output=True,
            text=True,
            check=True,
            env=os.environ.copy(),
        )
        return completed.stdout.strip()

    def checkout(self, remotes: dict[str, str] | None = None, name: str = "checkout") -> Path:
        """Create a checkout with one commit and *remotes*, and make it the working directory."""
        path = self.work / name
        path.mkdir()
        self.git("init", "-q", str(path))
        (path / "README.md").write_text("hello\n", encoding="utf-8")
        self.git("add", "README.md", cwd=path)
        self.git("commit", "-q", "-m", "first", cwd=path)
        for remote, url in (remotes or {}).items():
            self.git("remote", "add", remote, url, cwd=path)
        self.monkeypatch.chdir(path)
        return path

    def bare_repository(self, name: str = "origin.git") -> Path:
        """A bare repository with one commit on main, usable as a file:// clone source."""
        source = self.work / f"{name}-source"
        source.mkdir()
        self.git("init", "-q", str(source))
        (source / "README.md").write_text("hello\n", encoding="utf-8")
        self.git("add", "README.md", cwd=source)
        self.git("commit", "-q", "-m", "first", cwd=source)
        bare = self.work / name
        self.git("clone", "-q", "--bare", str(source), str(bare))
        return bare


def load_schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMA_DIR / f"{name}.schema.json").read_text(encoding="utf-8"))


def validate(instance: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Validate *instance* against the JSON Schema subset the snapshots use.

    Supported: ``type`` (string or list), ``properties``, ``required``,
    ``additionalProperties: false``, ``items``, ``enum``, and ``anyOf``.
    """
    if "anyOf" in schema:
        failures = []
        for option in schema["anyOf"]:
            try:
                validate(instance, option, path)
                return
            except AssertionError as exc:
                failures.append(str(exc))
        raise AssertionError(f"{path}: matches no anyOf option: {failures}")
    expected = schema.get("type")
    if expected is not None:
        types = expected if isinstance(expected, list) else [expected]
        checks = {
            "object": lambda v: isinstance(v, dict),
            "array": lambda v: isinstance(v, list),
            "string": lambda v: isinstance(v, str),
            "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
            "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
            "boolean": lambda v: isinstance(v, bool),
            "null": lambda v: v is None,
        }
        assert any(checks[kind](instance) for kind in types), (
            f"{path}: {instance!r} is not of type {expected}"
        )
    if "enum" in schema:
        assert instance in schema["enum"], f"{path}: {instance!r} not in {schema['enum']}"
    if isinstance(instance, dict):
        properties = schema.get("properties", {})
        for name in schema.get("required", []):
            assert name in instance, f"{path}: missing {name}"
        if schema.get("additionalProperties") is False:
            extra = set(instance) - set(properties)
            assert not extra, f"{path}: unexpected {sorted(extra)}"
        for name, value in instance.items():
            if name in properties:
                validate(value, properties[name], f"{path}.{name}")
    if isinstance(instance, list) and "items" in schema:
        for index, value in enumerate(instance):
            validate(value, schema["items"], f"{path}[{index}]")


def validate_output(stdout: str, name: str, *, array: bool = False, partial: bool = False) -> Any:
    """Parse a command's JSON stdout and validate it against the schema snapshot *name*.

    With *partial* (``--json FIELDS``), fields the snapshot requires may be absent.
    """
    data = json.loads(stdout)
    schema = load_schema(name)
    if partial:
        schema = {key: value for key, value in schema.items() if key != "required"}
    if array:
        assert isinstance(data, list)
        for item in data:
            validate(item, schema)
    else:
        validate(data, schema)
    return data

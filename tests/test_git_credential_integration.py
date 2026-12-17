"""Real git clones, fetches, and pushes through `rvs auth setup-git` and `git-credential-rvs`.

A local smart-HTTP Git host runs ``git http-backend`` behind a small Basic
authentication wrapper that accepts only the Git tokens a fake mint endpoint
issued, each for its own Git repository. git runs with an isolated home in
which `rvs auth setup-git` configured the helper; afterwards no token may be
found in any file git or rvs could have written.
"""

import base64
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from rvs import config as cfg_mod


RVS_TOKEN = "rvs_ust" + "A" * 43
REPOSITORY = "acme/widget.git"
_REPOSITORY_IN_PATH = re.compile(r"^/(?P<repository>.+?\.git)(?P<rest>/.*)$")


def _git() -> str | None:
    return shutil.which("git")


def _http_backend() -> str | None:
    git = _git()
    if git is None:
        return None
    completed = subprocess.run(
        [git, "--exec-path"], capture_output=True, text=True, check=False, env=dict(os.environ)
    )
    backend = Path(completed.stdout.strip()) / "git-http-backend"
    return str(backend) if completed.returncode == 0 and backend.is_file() else None


def _launchers() -> Path | None:
    """The scripts directory of this environment, when it has both launchers."""
    directory = Path(sys.executable).parent
    if (directory / "rvs").is_file() and (directory / "git-credential-rvs").is_file():
        return directory
    return None


pytestmark = [
    pytest.mark.skipif(os.name == "nt", reason="the smart-HTTP test host runs git as a POSIX CGI"),
    pytest.mark.skipif(_http_backend() is None, reason="git and git-http-backend are required"),
    pytest.mark.skipif(_launchers() is None, reason="rvs and git-credential-rvs are not installed"),
]


class CodeHost:
    """A fake mint endpoint and a smart-HTTP Git host that accepts only minted tokens."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.backend = _http_backend() or ""
        self.tokens: dict[str, str] = {}
        self.mint_requests: list[dict[str, Any]] = []
        self.authenticated: list[str] = []
        self.refused = 0
        self._lock = threading.Lock()
        self.api = ThreadingHTTPServer(("127.0.0.1", 0), self._api_handler())
        self.git = ThreadingHTTPServer(("127.0.0.1", 0), self._git_handler())
        for server in (self.api, self.git):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    @property
    def api_url(self) -> str:
        return f"http://127.0.0.1:{self.api.server_address[1]}"

    @property
    def git_host(self) -> str:
        return f"http://127.0.0.1:{self.git.server_address[1]}"

    def close(self) -> None:
        for server in (self.api, self.git):
            server.shutdown()
            server.server_close()

    def _mint(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        with self._lock:
            self.mint_requests.append(request)
        repository = request.get("path")
        if repository != REPOSITORY:
            return 404, {"error": {"code": "NotFound", "message": "Git repository not found"}}
        token = "rvs_cgt_" + secrets.token_urlsafe(30)[:40]
        with self._lock:
            self.tokens[token] = repository
        expires = datetime.now(UTC) + timedelta(minutes=15)
        return 200, {
            "username": "__token__",
            "password": token,
            "expires_at": expires.isoformat().replace("+00:00", "Z"),
            "repository_ref": "cr_7kq2m9xd",
            "access": "write",
            "actions": ["content.read", "content.write"],
            "git_url": f"{self.git_host}/{REPOSITORY}",
        }

    def _api_handler(self) -> type[BaseHTTPRequestHandler]:
        host = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                status, payload = (404, {"error": {"code": "NotFound", "message": "no route"}})
                if self.path == "/v0/code/mint-token":
                    status, payload = host._mint(json.loads(body))
                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        return Handler

    def _authorized(self, header: str, repository: str) -> bool:
        scheme, _, encoded = header.partition(" ")
        if scheme.lower() != "basic":
            return False
        username, _, password = base64.b64decode(encoded).decode().partition(":")
        with self._lock:
            return username == "__token__" and self.tokens.get(password) == repository

    def _git_handler(self) -> type[BaseHTTPRequestHandler]:
        host = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self._serve()

            def do_POST(self) -> None:
                self._serve()

            def _body(self) -> bytes:
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    chunks = []
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip(), 16)
                        if size == 0:
                            self.rfile.readline()
                            return b"".join(chunks)
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                return self.rfile.read(int(self.headers.get("Content-Length") or 0))

            def _serve(self) -> None:
                url = urlsplit(self.path)
                match = _REPOSITORY_IN_PATH.match(url.path)
                body = self._body()
                if match is None or not host._authorized(
                    self.headers.get("Authorization", ""), match["repository"]
                ):
                    with host._lock:
                        host.refused += 1
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", 'Basic realm="Ravenstash Code"')
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                with host._lock:
                    host.authenticated.append(f"{self.command} {url.path}")
                env = {
                    "PATH": os.environ.get("PATH", ""),
                    "HOME": str(host.root),
                    "GIT_CONFIG_NOSYSTEM": "1",
                    "GIT_PROJECT_ROOT": str(host.root),
                    "GIT_HTTP_EXPORT_ALL": "1",
                    "REQUEST_METHOD": self.command,
                    "PATH_INFO": url.path,
                    "QUERY_STRING": url.query,
                    "CONTENT_TYPE": self.headers.get("Content-Type", ""),
                    "CONTENT_LENGTH": str(len(body)),
                    "REMOTE_USER": "__token__",
                    "REMOTE_ADDR": "127.0.0.1",
                }
                if encoding := self.headers.get("Content-Encoding"):
                    env["HTTP_CONTENT_ENCODING"] = encoding
                if protocol := self.headers.get("Git-Protocol"):
                    env["GIT_PROTOCOL"] = protocol
                completed = subprocess.run(
                    [host.backend], input=body, capture_output=True, env=env, check=False
                )
                head, separator, payload = completed.stdout.partition(b"\r\n\r\n")
                if not separator:
                    head, _, payload = completed.stdout.partition(b"\n\n")
                headers = [line.split(":", 1) for line in head.decode().splitlines() if ":" in line]
                status = 200
                for name, value in headers:
                    if name.lower() == "status":
                        status = int(value.split()[0])
                self.send_response(status)
                for name, value in headers:
                    if name.lower() not in {"status", "content-length"}:
                        self.send_header(name, value.strip())
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: Any) -> None:
                pass

        return Handler


@pytest.fixture
def code_host(tmp_path: Path):
    root = tmp_path / "server"
    root.mkdir()
    host = CodeHost(root)
    yield host
    host.close()


def _run(args: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        args, capture_output=True, text=True, check=False, env=env, cwd=cwd, timeout=120
    )
    assert completed.returncode == 0, f"{args}: {completed.stdout}\n{completed.stderr}"
    return completed


def _files_with(roots: list[Path], secrets_found: list[str]) -> list[str]:
    """Files under *roots* that contain any of *secrets_found*."""
    hits = []
    for root in roots:
        for path in root.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            data = path.read_bytes()
            hits.extend(str(path) for secret in secrets_found if secret.encode() in data)
    return hits


def _isolated_env(home: Path, **extra: str) -> dict[str, str]:
    """This process's environment without rvs, git, and XDG settings, with *home* as HOME."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RVS_", "GIT_", "XDG_")) and key != "SSH_ASKPASS"
    }
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        GIT_CONFIG_NOSYSTEM="1",
        GIT_TERMINAL_PROMPT="0",
        **extra,
    )
    return env


def _save_profile(home: Path, code_host: CodeHost, monkeypatch) -> None:
    """Save the default profile in *home*: the fake API and its one Git host."""
    config_dir = home / ".rvs"
    monkeypatch.setattr(cfg_mod, "CONFIG_DIR", config_dir)
    monkeypatch.setattr(cfg_mod, "CONFIG_FILE", config_dir / "config.toml")
    monkeypatch.setattr(cfg_mod, "PROFILE_ENV_FILE", config_dir / "profiles.env")
    cfg = cfg_mod.RvsConfig()
    cfg.profiles["default"] = cfg_mod.ProfileConfig(
        api_url=code_host.api_url,
        code=cfg_mod.parse_code_endpoints(
            {"git_hosts": {"internal": code_host.git_host, "global": None}, "features": []},
            profile_name="default",
        ),
    )
    cfg_mod.save(cfg)


def _setup_git(env: dict[str, str], cwd: Path) -> dict[str, Any]:
    launchers = _launchers()
    assert launchers is not None
    completed = _run([str(launchers / "rvs"), "auth", "setup-git", "--json"], env=env, cwd=cwd)
    return json.loads(completed.stdout)


def test_git_clone_fetch_and_push_through_the_helper(
    code_host: CodeHost, tmp_path: Path, monkeypatch
) -> None:
    git = _git() or "git"
    home = tmp_path / "home"
    temporary = tmp_path / "tmp"
    work = tmp_path / "work"
    for directory in (home, temporary, work):
        directory.mkdir()
    env = _isolated_env(home, TMPDIR=str(temporary))
    (home / ".gitconfig").write_text(
        "[user]\n\tname = Test\n\temail = test@example.test\n"
        "[init]\n\tdefaultBranch = main\n"
        # A helper configured before rvs's entries, as Git for Windows, Apple Git, or a
        # distribution sets one up: the empty entry keeps it away from Code tokens.
        "[credential]\n\thelper = store\n",
        encoding="utf-8",
    )
    _save_profile(home, code_host, monkeypatch)

    # The Git repository on the host, with one commit.
    seed = tmp_path / "seed"
    _run([git, "init", "-q", str(seed)], env=env, cwd=tmp_path)
    (seed / "README.md").write_text("widget\n", encoding="utf-8")
    _run([git, "add", "README.md"], env=env, cwd=seed)
    _run([git, "commit", "-q", "-m", "first"], env=env, cwd=seed)
    bare = code_host.root / REPOSITORY
    _run([git, "clone", "-q", "--bare", str(seed), str(bare)], env=env, cwd=tmp_path)

    setup = _setup_git(env, work)
    assert setup["hosts"] == [code_host.git_host]
    assert setup["warnings"] == []

    # Without the helper's token, the host refuses; with it, git works.
    env["RVS_TOKEN"] = RVS_TOKEN
    url = f"{code_host.git_host}/{REPOSITORY}"
    _run([git, "clone", "-q", url, "widget"], env=env, cwd=work)
    clone = work / "widget"
    (clone / "CHANGES.md").write_text("pushed\n", encoding="utf-8")
    _run([git, "add", "CHANGES.md"], env=env, cwd=clone)
    _run([git, "commit", "-q", "-m", "second"], env=env, cwd=clone)
    _run([git, "push", "-q", "origin", "main"], env=env, cwd=clone)
    _run([git, "fetch", "-q", "origin"], env=env, cwd=clone)

    pushed = _run([git, "log", "--format=%s", "main"], env=env, cwd=bare)
    assert pushed.stdout.split() == ["second", "first"]
    assert code_host.refused >= 1
    assert any("git-receive-pack" in request for request in code_host.authenticated)
    assert len(code_host.mint_requests) >= 3
    for request in code_host.mint_requests:
        assert request["host"] == code_host.git_host.removeprefix("http://")
        assert request["path"] == REPOSITORY
        assert "account_ref" not in request
        assert set(request) <= {"host", "path", "challenge"}

    # No token in git's or rvs's files, the clone, or the temporary directory.
    assert code_host.tokens
    secrets_to_find = [*code_host.tokens, RVS_TOKEN]
    assert _files_with([home, work, temporary], secrets_to_find) == []
    assert not (home / ".git-credentials").exists()
    remote = _run([git, "config", "--get", "remote.origin.url"], env=env, cwd=clone)
    assert remote.stdout.strip() == url


def test_unknown_git_repository_fails_with_one_line(
    code_host: CodeHost, tmp_path: Path, monkeypatch
) -> None:
    git = _git() or "git"
    home = tmp_path / "home"
    home.mkdir()
    env = _isolated_env(home, RVS_TOKEN=RVS_TOKEN)
    _save_profile(home, code_host, monkeypatch)
    _setup_git(env, tmp_path)

    completed = subprocess.run(
        [git, "clone", "-q", f"{code_host.git_host}/acme/missing.git"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        cwd=tmp_path,
        timeout=120,
    )

    assert completed.returncode != 0
    assert "Ravenstash: Git repository not found or no access" in completed.stderr
    assert code_host.mint_requests[-1]["path"] == "acme/missing.git"
    assert not (tmp_path / "missing").exists()

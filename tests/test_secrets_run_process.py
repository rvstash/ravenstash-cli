"""`rvs secrets run` and `get --plain` as real processes against a local API stub.

The runner's own signal tests are in ``test_subprocesses.py``; these check what
`rvs secrets` adds: exit statuses 126 and 127, an environment that reaches the
program byte for byte, Ctrl-C while the bundle is read, the kernel's size
limit, and the `get --plain` newline rule on a terminal.
"""

import hashlib
import http.server
import json
import os
import select
import signal
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from rvs import identity
from secrets_fakes import PERSONAL_PAT, PROJECT_REF, bundle_answer


pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX processes and terminals")
ROOT = Path(__file__).resolve().parents[1]
SELECT = ["--project", PROJECT_REF, "--env", "dev"]
PLANTED = "planted-value-0193d0e2"
CHILD = """\
import hashlib, json, os, sys
report = {
    name: hashlib.sha256(os.environb[name.encode()]).hexdigest()
    if name.encode() in os.environb else None
    for name in sys.argv[2:]
}
with open(sys.argv[1], "w") as handle:
    json.dump(report, handle)
"""


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.entries: list[tuple[str, str, str]] = []
        self.received = threading.Event()
        self.release = threading.Event()
        self.hold = False


class _Handler(http.server.BaseHTTPRequestHandler):
    server: _Server

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))))
        self.server.received.set()
        if self.server.hold:
            self.server.release.wait(30)
        payload = json.dumps(bundle_answer(self.server.entries, body)).encode()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except OSError:
            pass  # rvs went away while the answer was held

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def api():
    server = _Server()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.release.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def rvs_env(api: _Server, tmp_path: Path) -> dict[str | bytes, str | bytes]:
    env: dict[str | bytes, str | bytes] = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RVS_", "COV_", "COVERAGE_", "GITHUB_"))
        and key not in {"ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_ID_TOKEN_REQUEST_TOKEN"}
    }
    home = tmp_path / "home"
    (home / ".rvs").mkdir(parents=True)
    env |= {
        "HOME": str(home),
        identity.HOME_ENVIRONMENT: str(home / ".rvs"),
        "PYTHONPATH": str(ROOT),
        "RVS_API_URL": f"http://127.0.0.1:{api.server_address[1]}",
        "RVS_TOKEN": PERSONAL_PAT,
    }
    return env


def rvs(*arguments: str) -> list[str]:
    return [sys.executable, "-m", "rvs.entrypoint", *arguments]


def program(tmp_path: Path, *names: str) -> tuple[list[str], Path]:
    script = tmp_path / "child.py"
    script.write_text(CHILD, encoding="utf-8")
    report = tmp_path / "report.json"
    return [sys.executable, str(script), str(report), *names], report


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def test_bytes_reach_the_program_unchanged(api: _Server, rvs_env, tmp_path: Path) -> None:
    api.entries = [("GREETING", "héllo\r\n:ok:\x1b[0m", "/"), ("EMPTY", "", "/")]
    rvs_env[b"LATIN1"] = b"caf\xe9"
    argv, report = program(tmp_path, "GREETING", "EMPTY", "LATIN1", "RVS_TOKEN")

    result = subprocess.run(
        rvs("secrets", "run", *SELECT, "--", *argv),
        env=rvs_env,
        capture_output=True,
        check=False,
        cwd=tmp_path,
    )

    assert result.returncode == 0, result.stderr
    assert json.loads(report.read_text()) == {
        "GREETING": digest("héllo\r\n:ok:\x1b[0m".encode()),
        "EMPTY": digest(b""),
        "LATIN1": digest(b"caf\xe9"),
        "RVS_TOKEN": None,
    }


@pytest.mark.parametrize(
    ("command", "status", "message"),
    [
        (["rvs-no-such-program-0193"], 127, "Command not found: rvs-no-such-program-0193"),
        (["./not-executable"], 126, "Command not executable: ./not-executable (permission denied)"),
        (["./no-format"], 126, "Command not executable: ./no-format (not an executable format)"),
    ],
)
def test_programs_that_cannot_start_exit_like_a_shell(
    api: _Server, rvs_env, tmp_path: Path, command, status, message
) -> None:
    (tmp_path / "not-executable").write_text("echo\n", encoding="utf-8")
    no_format = tmp_path / "no-format"
    no_format.write_bytes(b"\x7fELF\x00garbage")
    no_format.chmod(0o755)

    result = subprocess.run(
        rvs("secrets", "run", *SELECT, "--", *command),
        env=rvs_env,
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
    )

    assert result.returncode == status
    assert message in result.stderr


def test_ctrl_c_during_the_bundle_read_ends_rvs_by_sigint(
    api: _Server, rvs_env, tmp_path: Path
) -> None:
    api.hold = True
    argv, report = program(tmp_path)

    process = subprocess.Popen(
        rvs("secrets", "run", *SELECT, "--", *argv),
        env=rvs_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
    )
    try:
        assert api.received.wait(30), "the bundle request never arrived"
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    assert process.returncode == -signal.SIGINT
    assert not report.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux stack-sized ARG_MAX")
def test_a_four_mebibyte_bundle_is_too_large_with_an_eight_mebibyte_stack(
    api: _Server, rvs_env, tmp_path: Path
) -> None:
    import resource

    value = ("line\nwin\r\ncafé " * 4_000)[:65_000] + "x" * 536
    api.entries = [(f"BIG_{index:02d}", value, "/") for index in range(64)]
    argv, report = program(tmp_path)
    eight_mebibytes = 8 * 1_048_576

    def limit_stack() -> None:
        _soft, hard = resource.getrlimit(resource.RLIMIT_STACK)
        bounded = eight_mebibytes if hard == resource.RLIM_INFINITY else min(eight_mebibytes, hard)
        resource.setrlimit(resource.RLIMIT_STACK, (bounded, hard))

    result = subprocess.run(
        rvs("secrets", "run", *SELECT, "--", *argv),
        env=rvs_env,
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp_path,
        preexec_fn=limit_stack,
    )

    assert result.returncode == 1
    assert "The selected secrets are too large for a process environment" in result.stderr
    assert not report.exists()


def test_get_plain_adds_a_newline_on_a_terminal_only(api: _Server, rvs_env, tmp_path: Path) -> None:
    import pty

    api.entries = [("DB_HOST", PLANTED, "/")]
    command = rvs("secrets", "get", "DB_HOST", *SELECT, "--plain")

    piped = subprocess.run(command, env=rvs_env, capture_output=True, check=False, cwd=tmp_path)
    controller, terminal = pty.openpty()
    try:
        on_terminal = subprocess.run(
            command,
            env=rvs_env,
            stdout=terminal,
            stderr=subprocess.PIPE,
            check=False,
            cwd=tmp_path,
        )
        # Read while the terminal is still open: on macOS, once its last
        # descriptor closes, the controller reads end of file and what the
        # program wrote is lost.
        received = b""
        while select.select([controller], [], [], 0.5)[0]:
            try:
                chunk = os.read(controller, 4096)
            except OSError:
                break
            if not chunk:
                break
            received += chunk
    finally:
        os.close(terminal)
        os.close(controller)

    assert piped.returncode == 0, piped.stderr
    assert piped.stdout == PLANTED.encode()
    assert on_terminal.returncode == 0, on_terminal.stderr
    # The terminal turns the newline into CR LF.
    assert received == PLANTED.encode() + b"\r\n"

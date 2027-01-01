"""The process runner every wrapper shares: environment, signals, exit status."""

import ast
import os
import select
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from rvs import subprocesses
from rvs.subprocesses import ChildStatus, SignalExit, child_environment, exit_like


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and terminals")
ROOT = Path(__file__).resolve().parents[1]

# A stand-in for pip and oras, driven by STUB_MODE.
STUB = """\
import os, resource, signal, sys, time

resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
mode = os.environ["STUB_MODE"]


def say(text):
    # Not `print`: a signal handler calls this too, and may interrupt another call.
    os.write(1, (text + "\\n").encode())


if mode == "exit":
    sys.exit(int(os.environ["STUB_CODE"]))
if mode == "signal":
    os.kill(os.getpid(), int(os.environ["STUB_SIGNAL"]))
    time.sleep(5)
if mode == "interrupt":
    # Needs longer than rvs used to wait (0.25 s) before killing a tool.
    received = []
    signal.signal(signal.SIGINT, lambda signum, frame: received.append(signum))
    say("ready")
    while not received:
        time.sleep(0.01)
    time.sleep(0.6)
    say(f"cleaned up after {len(received)} SIGINT")
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    os.kill(os.getpid(), signal.SIGINT)
if mode == "term":
    signal.signal(signal.SIGTERM, lambda signum, frame: (say("got SIGTERM"), sys.exit(7)))
    say("ready")
    # In short steps: a signal just before a sleep does not end that sleep.
    for _ in range(2000):
        time.sleep(0.01)
if mode == "dispositions":
    hup = "ignored" if signal.getsignal(signal.SIGHUP) == signal.SIG_IGN else "default"
    say(f"SIGHUP {hup}")
if mode == "hangup":
    received = []
    signal.signal(signal.SIGHUP, lambda signum, frame: received.append(signum))
    say("ready")
    while not received:
        time.sleep(0.01)
    time.sleep(0.5)
    with open(os.environ["STUB_LOG"], "w") as log:
        log.write(f"{len(received)} SIGHUP")
"""

# (wrapper arguments, stub name): one native wrapper and one OCI wrapper,
# neither of which needs a target or a session for these arguments.
WRAPPERS = [
    pytest.param(["pip", "--version"], "pip", id="native"),
    pytest.param(["oras", "version"], "oras", id="oci"),
]


@pytest.fixture
def cli_env(tmp_path: Path) -> dict[str, str]:
    tools = tmp_path / "bin"
    tools.mkdir()
    for name in ("pip", "oras"):
        stub = tools / name
        stub.write_text(f"#!{sys.executable}\n{STUB}", encoding="utf-8")
        stub.chmod(0o755)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RVS_", "COV_", "COVERAGE_"))
    }
    env["PATH"] = f"{tools}{os.pathsep}{env.get('PATH', '')}"
    env["RVS_HOME"] = str(tmp_path / "home")
    env["PYTHONPATH"] = str(ROOT)
    return env


def _rvs(*args: str) -> list[str]:
    return [sys.executable, "-m", "rvs.entrypoint", *args]


def _run_in_terminal(
    argv: list[str],
    env: dict[str, str],
    *,
    marker: bytes,
    hang_up: bool = False,
    timeout: float = 30,
) -> tuple[str, int]:
    """Run *argv* in a new terminal; at *marker*, press Ctrl-C or hang the terminal up."""
    import pty

    pid, terminal = pty.fork()
    if pid == 0:  # pragma: no cover - replaced by exec
        try:
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)
    received = b""
    open_terminal: int | None = terminal
    status = None
    deadline = time.monotonic() + timeout
    try:
        while status is None:
            if time.monotonic() > deadline:
                os.kill(pid, signal.SIGKILL)
                os.waitpid(pid, 0)
                pytest.fail(f"timed out; terminal output: {received!r}")
            if open_terminal is not None and select.select([open_terminal], [], [], 0.02)[0]:
                try:
                    received += os.read(open_terminal, 4096)
                except OSError:
                    pass
                if marker in received and not hang_up:
                    os.write(open_terminal, b"\x03")
                    marker = b"\0never"
                elif marker in received:
                    os.close(open_terminal)
                    open_terminal = None
            elif open_terminal is None:
                time.sleep(0.02)
            done, wait_status = os.waitpid(pid, os.WNOHANG)
            if done:
                status = wait_status
        while open_terminal is not None and select.select([open_terminal], [], [], 0.2)[0]:
            try:
                chunk = os.read(open_terminal, 4096)
            except OSError:
                break
            if not chunk:
                break
            received += chunk
    finally:
        if open_terminal is not None:
            os.close(open_terminal)
    return received.decode(errors="replace").replace("\r", ""), status


# ── Unit ─────────────────────────────────────────────────────────────────────


def test_status_from_returncode() -> None:
    assert ChildStatus.from_returncode(0).succeeded
    assert ChildStatus.from_returncode(3) == ChildStatus(exit_code=3)
    if os.name != "nt":
        assert ChildStatus.from_returncode(-15) == ChildStatus(signal=15)


def test_exit_like_keeps_exit_codes_and_carries_signals() -> None:
    with pytest.raises(SystemExit) as exited:
        exit_like(ChildStatus(exit_code=42))
    assert exited.value.code == 42
    assert not isinstance(exited.value, SignalExit)

    with pytest.raises(SignalExit) as killed:
        exit_like(ChildStatus(signal=15))
    assert killed.value.signum == 15
    assert killed.value.code == 143


def test_stopped_by_signal_includes_ctrl_c_on_windows(monkeypatch) -> None:
    monkeypatch.setattr(subprocesses, "_WINDOWS", False)
    assert ChildStatus(signal=2).stopped_by_signal
    assert not ChildStatus(exit_code=130).stopped_by_signal
    assert not ChildStatus(exit_code=0xC000013A).stopped_by_signal

    monkeypatch.setattr(subprocesses, "_WINDOWS", True)

    assert ChildStatus(exit_code=0xC000013A).stopped_by_signal
    assert not ChildStatus(exit_code=1).stopped_by_signal


def test_exit_like_keeps_windows_status_codes(monkeypatch) -> None:
    monkeypatch.setattr(subprocesses, "_WINDOWS", True)

    with pytest.raises(SystemExit) as exited:
        exit_like(ChildStatus(exit_code=0xC000013A))

    assert exited.value.code == 0xC000013A - 2**32


def test_ctrl_c_on_windows_exits_with_the_console_status(monkeypatch) -> None:
    monkeypatch.setattr(subprocesses, "_WINDOWS", True)

    with pytest.raises(SystemExit) as exited:
        subprocesses.die_from_signal(signal.SIGINT)

    assert exited.value.code == 0xC000013A - 2**32


def test_child_environment_drops_control_credentials(monkeypatch) -> None:
    monkeypatch.setenv("RVS_TOKEN", "secret")

    env = child_environment({"EXTRA": "1"})

    assert "RVS_TOKEN" not in env
    assert env["EXTRA"] == "1"


@pytest.mark.parametrize(
    ("frozen", "platform", "caller", "expected"),
    [
        (False, "linux", {"LD_LIBRARY_PATH": "/opt/lib"}, "/opt/lib"),
        (True, "linux", {"LD_LIBRARY_PATH": "/bundle"}, None),
        (
            True,
            "linux",
            {"LD_LIBRARY_PATH": "/bundle:/opt/lib", "LD_LIBRARY_PATH_ORIG": "/opt/lib"},
            "/opt/lib",
        ),
        (True, "linux", {"LD_LIBRARY_PATH": "/bundle", "LD_LIBRARY_PATH_ORIG": ""}, None),
        (True, "darwin", {"LD_LIBRARY_PATH": "/opt/lib"}, "/opt/lib"),
    ],
)
def test_child_environment_undoes_the_frozen_library_path(
    monkeypatch, frozen, platform, caller, expected
) -> None:
    monkeypatch.delenv("LD_LIBRARY_PATH", raising=False)
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    for key, value in caller.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(sys, "frozen", frozen, raising=False)
    monkeypatch.setattr(sys, "platform", platform)

    env = child_environment()

    assert env.get("LD_LIBRARY_PATH") == expected
    if frozen and platform == "linux":
        assert "LD_LIBRARY_PATH_ORIG" not in env


def test_interrupted_by_keyboard_follows_the_exception_chain() -> None:
    try:
        try:
            raise KeyboardInterrupt
        except KeyboardInterrupt as interrupt:
            raise RuntimeError("Exit(130)") from interrupt
    except RuntimeError as wrapped:
        assert subprocesses.interrupted_by_keyboard(wrapped)
    assert not subprocesses.interrupted_by_keyboard(SystemExit(130))


def test_every_launch_passes_an_explicit_environment() -> None:
    """Inherited environments leak RVS_TOKEN and the frozen build's library path."""
    launchers = {"run", "Popen", "call", "check_call", "check_output", "getoutput"}
    missing = []
    for path in sorted((ROOT / "rvs").rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        imported = {
            alias.asname or alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom) and node.module == "subprocess"
            for alias in node.names
            if alias.name in launchers
        }
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = node.func
            launch = (
                isinstance(function, ast.Attribute)
                and isinstance(function.value, ast.Name)
                and function.value.id == "subprocess"
                and function.attr in launchers
            ) or (isinstance(function, ast.Name) and function.id in imported)
            if launch and not any(keyword.arg == "env" for keyword in node.keywords):
                missing.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert missing == []


def test_no_other_process_launchers() -> None:
    """Every child process goes through `subprocess`, which the test above checks."""
    forbidden = {
        ("os", "system"),
        ("os", "popen"),
        ("os", "spawnv"),
        ("os", "spawnve"),
        ("os", "posix_spawn"),
        ("os", "execv"),
        ("os", "execve"),
        ("os", "execvp"),
        ("os", "execvpe"),
        ("pty", "spawn"),
    }
    found = []
    for path in sorted((ROOT / "rvs").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Attribute)
                and isinstance(node.value, ast.Name)
                and (node.value.id, node.attr) in forbidden
            ):
                found.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert found == []


@POSIX
def test_termination_raises_only_inside_the_cleanup_scope() -> None:
    previous_term = signal.getsignal(signal.SIGTERM)
    previous_hup = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        with subprocesses.terminate_after_cleanup():
            assert signal.getsignal(signal.SIGTERM) not in {signal.SIG_DFL, signal.SIG_IGN}
            # nohup's ignored hangup stays ignored for rvs and its tools.
            assert signal.getsignal(signal.SIGHUP) == signal.SIG_IGN
            with pytest.raises(SignalExit) as raised:
                signal.raise_signal(signal.SIGTERM)
            assert raised.value.signum == signal.SIGTERM
            # A repeated SIGTERM while cleanup runs is absorbed, not raised again.
            signal.raise_signal(signal.SIGTERM)
        assert signal.getsignal(signal.SIGTERM) == previous_term
    finally:
        signal.signal(signal.SIGHUP, previous_hup)


# ── Real processes ───────────────────────────────────────────────────────────


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
def test_ctrl_c_reaches_the_tool_once_and_rvs_dies_from_sigint(cli_env, wrapper, _stub) -> None:
    cli_env["STUB_MODE"] = "interrupt"

    text, status = _run_in_terminal(_rvs(*wrapper), cli_env, marker=b"ready")

    assert "cleaned up after 1 SIGINT" in text
    assert os.WIFSIGNALED(status), text
    assert os.WTERMSIG(status) == signal.SIGINT


@POSIX
def test_ctrl_c_stops_a_shell_loop(cli_env) -> None:
    cli_env["STUB_MODE"] = "interrupt"
    command = " ".join(_rvs("pip", "--version"))
    script = f'for i in 1 2; do echo "round $i"; {command}; echo "status $?"; done'

    text, status = _run_in_terminal(["/bin/sh", "-c", script], cli_env, marker=b"ready")

    assert "round 1" in text
    assert "round 2" not in text
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGINT, text


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
@pytest.mark.parametrize("leader", ["shell", "rvs"])
def test_a_terminal_hangup_reaches_the_tool_once(cli_env, tmp_path, wrapper, _stub, leader) -> None:
    log = tmp_path / "hangup.log"
    cli_env |= {"STUB_MODE": "hangup", "STUB_LOG": str(log)}
    # On hangup the kernel signals only the session leader. A shell that leads
    # the session, as in a terminal window, either signals its jobs or exits,
    # and the kernel then signals the foreground job: rvs must not add a second
    # SIGHUP. When rvs itself leads the session, as after `exec`, it must pass
    # the SIGHUP on, or the tool never learns of the hangup.
    argv = _rvs(*wrapper)
    if leader == "shell":
        # `; true` keeps a shell that would otherwise exec the last command.
        argv = ["/bin/sh", "-c", f"{' '.join(argv)}; true"]

    _run_in_terminal(argv, cli_env, marker=b"ready", hang_up=True)

    for _ in range(100):
        if log.exists():
            break
        time.sleep(0.05)
    assert log.read_text() == "1 SIGHUP"


@POSIX
def test_ctrl_c_before_a_tool_starts_dies_from_sigint(cli_env) -> None:
    code = textwrap.dedent(
        """
        import sys
        import typer
        import rvs.cli

        app = typer.Typer()

        @app.command()
        def interrupted() -> None:
            raise KeyboardInterrupt

        rvs.cli.app = app
        sys.argv = ["rvs"]
        from rvs.entrypoint import main
        main()
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", code], env=cli_env, capture_output=True, text=True, check=False
    )

    assert result.returncode == -signal.SIGINT, result.stderr


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
@pytest.mark.parametrize("code", [0, 1, 42, 255])
def test_tool_exit_codes_pass_through(cli_env, wrapper, _stub, code) -> None:
    cli_env |= {"STUB_MODE": "exit", "STUB_CODE": str(code)}

    result = subprocess.run(_rvs(*wrapper), env=cli_env, check=False, capture_output=True)

    assert result.returncode == code, result.stderr


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
@pytest.mark.parametrize(
    ("signum", "returncode"),
    [
        (15, -15),  # SIGTERM; numbers, because Windows has no SIGKILL
        (9, -9),  # SIGKILL
        # SIGSEGV: rvs writes no core file of its own next to the tool's.
        (11, 128 + 11),
    ],
)
def test_tool_killed_by_a_signal_ends_rvs_the_same_way(
    cli_env, wrapper, _stub, signum, returncode
) -> None:
    cli_env |= {"STUB_MODE": "signal", "STUB_SIGNAL": str(int(signum))}

    result = subprocess.run(_rvs(*wrapper), env=cli_env, check=False, capture_output=True)

    assert result.returncode == returncode, result.stderr


def _start_detached(argv: list[str], env: dict[str, str], **kwargs) -> subprocess.Popen[str]:
    """Start rvs without a controlling terminal, as in CI or a container, and wait for the tool."""
    process = subprocess.Popen(
        argv,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        **kwargs,
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready", process.stderr
    return process


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
def test_sigterm_to_rvs_is_forwarded_to_the_tool(cli_env, wrapper, _stub) -> None:
    cli_env["STUB_MODE"] = "term"
    process = _start_detached(_rvs(*wrapper), cli_env)

    process.send_signal(signal.SIGTERM)
    stdout, stderr = process.communicate(timeout=20)

    assert "got SIGTERM" in stdout
    assert process.returncode == 7, stderr


@POSIX
@pytest.mark.parametrize(("wrapper", "_stub"), WRAPPERS)
def test_sigint_outside_a_terminal_is_forwarded_once(cli_env, wrapper, _stub) -> None:
    cli_env["STUB_MODE"] = "interrupt"
    process = _start_detached(_rvs(*wrapper), cli_env)

    process.send_signal(signal.SIGINT)
    stdout, stderr = process.communicate(timeout=20)

    assert "cleaned up after 1 SIGINT" in stdout
    assert process.returncode == -signal.SIGINT, stderr


@POSIX
def test_ignored_sighup_stays_ignored_for_the_tool(cli_env) -> None:
    cli_env["STUB_MODE"] = "dispositions"

    result = subprocess.run(
        _rvs("pip", "--version"),
        env=cli_env,
        capture_output=True,
        text=True,
        check=False,
        preexec_fn=lambda: signal.signal(signal.SIGHUP, signal.SIG_IGN),
    )

    assert result.stdout.strip() == "SIGHUP ignored", result.stderr


@POSIX
def test_sigterm_before_a_tool_starts_cleans_up_and_dies_from_sigterm(cli_env, tmp_path) -> None:
    # The native wrapper receives SIGTERM while it prepares the tool, the moment
    # its temporary credentials are on disk and no child exists yet.
    record = tmp_path / "temporary-directory"
    code = textwrap.dedent(
        f"""
        import os, signal, sys, time
        from pathlib import Path
        from rvs.native import runner

        def preparing(adapter, argv, options, temp_dir):
            Path({str(record)!r}).write_text(str(temp_dir))
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(10)

        runner._build_plan = preparing
        sys.argv = ["rvs", "pip", "install", "demo"]
        from rvs.entrypoint import main
        main()
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", code], env=cli_env, capture_output=True, text=True, check=False
    )

    assert result.returncode == -signal.SIGTERM, result.stderr
    assert not Path(record.read_text()).exists()


@POSIX
def test_sigterm_outside_a_wrapper_keeps_its_default_action(cli_env) -> None:
    # A plain subprocess.run would SIGKILL its child if SIGTERM raised inside it.
    code = textwrap.dedent(
        """
        import signal, sys
        import typer
        import rvs.cli

        app = typer.Typer()

        @app.command()
        def report() -> None:
            print(signal.getsignal(signal.SIGTERM) == signal.SIG_DFL)

        rvs.cli.app = app
        sys.argv = ["rvs"]
        from rvs.entrypoint import main
        main()
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", code], env=cli_env, capture_output=True, text=True, check=False
    )

    assert result.stdout.strip() == "True", result.stderr


@POSIX
def test_ctrl_c_during_an_update_install_still_restores_the_previous_release(
    cli_env, tmp_path
) -> None:
    # A Nix series update removes the profile element, then installs the target.
    # Ctrl-C during that install must let it finish its own cleanup and still
    # run the rollback, or no rvs is left installed.
    log = tmp_path / "nix.log"
    nix = tmp_path / "bin" / "nix"
    nix.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent(
            f"""
            import os, signal, sys, time

            def record(text):
                with open({str(log)!r}, "a") as handle:
                    handle.write(text + "\\n")

            if sys.argv[-1].endswith("/v0.16.4"):
                received = []
                signal.signal(signal.SIGINT, lambda signum, frame: received.append(signum))
                print("ready", flush=True)
                while not received:
                    time.sleep(0.01)
                time.sleep(0.6)
                record(f"install stopped after {{len(received)}} SIGINT")
                signal.signal(signal.SIGINT, signal.SIG_DFL)
                os.kill(os.getpid(), signal.SIGINT)
            record(" ".join(sys.argv[1:]))
            """
        ),
        encoding="utf-8",
    )
    nix.chmod(0o755)
    code = textwrap.dedent(
        """
        import sys
        import typer
        import rvs.cli
        from rvs import update

        app = typer.Typer()

        @app.command()
        def replace() -> None:
            update._replace_nix_profile("0.16.3", "0.16.4")

        rvs.cli.app = app
        sys.argv = ["rvs"]
        from rvs.entrypoint import main
        main()
        """
    )

    text, status = _run_in_terminal([sys.executable, "-c", code], cli_env, marker=b"ready")

    assert log.read_text().splitlines() == [
        "profile remove ravenstash-cli",
        "install stopped after 1 SIGINT",
        "profile install github:rvstash/ravenstash-cli/v0.16.3",
    ]
    assert "rvs 0.16.3 was restored" in " ".join(text.split())
    assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGINT, text


@POSIX
def test_pid_1_waits_for_its_own_child_and_exits_128_plus_n(tmp_path: Path) -> None:
    code = textwrap.dedent(
        """
        import os, signal, sys
        from rvs import subprocesses

        os.getpid = lambda: 1
        status = subprocesses.spawn_and_wait(
            [sys.executable, "-c", "import sys; sys.exit(3)"], dict(os.environ)
        )
        print(status.exit_code, flush=True)
        subprocesses.die_from_signal(signal.SIGTERM)
        """
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env=os.environ | {"PYTHONPATH": str(ROOT)},
    )

    assert result.stdout.strip() == "3", result.stderr
    assert result.returncode == 128 + signal.SIGTERM


def test_the_runner_imports_no_other_rvs_module() -> None:
    # The entry point loads the runner before the CLI, and the auth package
    # launches programs through it, so an rvs import here would be circular.
    code = (
        "import sys, rvs.subprocesses; print(sorted(m for m in sys.modules if m.startswith('rvs')))"
    )
    env = {**os.environ, "PYTHONPATH": str(ROOT)}

    result = subprocess.run(
        [sys.executable, "-c", code], env=env, capture_output=True, text=True, check=False
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "['rvs', 'rvs.subprocesses']"

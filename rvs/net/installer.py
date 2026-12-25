"""How `rvs net install` installs the Private Networks client on this Linux device.

It detects the distribution and architecture, picks an install method, and
plans the steps (:mod:`.install_plan`); ``--dry-run`` shows that plan and stops.
Otherwise it checks that this rvs pins the keys the method needs
(:mod:`.install_trust`), downloads the repository key or the signed release
manifest into a private staging directory and checks them, shows the plan with
what it found, asks, and runs the privileged steps: as root, through ``sudo``
when rvs is not root. Each step is one command, never a downloaded script, and a file written as
root is copied from the staging directory with ``install -m``. A step that fails
stops the install; the steps before it stay done, and running the command again
finishes it: from the start, or, once the client is installed, with the steps
that start its service and name its operator.

On Windows and macOS the command says how to install the client there and exits 1.
"""

import os
import re
import shutil
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

import typer

from .. import identity, output
from ..code.cli import choice, should_ask
from ..subprocesses import ChildStatus, child_environment, exit_like, spawn_and_wait
from . import install_plan, install_trust, render
from .errors import CodeError, UsageError
from .install_plan import (
    METHODS,
    SYSTEM_PATH,
    TRACKS,
    AddLine,
    MethodChoice,
    Plan,
    Run,
    Staged,
    Step,
    System,
    Write,
)


if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from .install_trust import ChannelManifest


DOWNLOAD_FAILED = "NetDownloadFailed"
INSTALL_FAILED = "NetInstallFailed"
ROOT_REQUIRED = "RootRequired"
PACKAGES_URL_VARIABLE = "RVS_NET_PACKAGES_URL"

_KEY_LIMIT = 1024 * 1024
_MANIFEST_LIMIT = 1024 * 1024
_SIGNATURE_LIMIT = 1024
_ARCHIVE_LIMIT = 1024 * 1024 * 1024
_URL_RE = re.compile(r"https://[A-Za-z0-9.\-]+(?::[0-9]{1,5})?(?:/[A-Za-z0-9._~\-/]*)?", re.ASCII)


def packages_url() -> str:
    """The base URL of the client's repositories and releases: the variable's, or the default."""
    value = os.environ.get(PACKAGES_URL_VARIABLE, "").strip()
    if not value:
        return identity.NET_PACKAGES_URL
    if _URL_RE.fullmatch(value) is None:
        raise UsageError(
            f"{PACKAGES_URL_VARIABLE} must be an https:// URL without a query or fragment."
        )
    return value.rstrip("/")


# ── Downloads ────────────────────────────────────────────────────────────────


def _download_error(url: str, exc: Exception) -> CodeError:
    import httpx2

    if isinstance(exc, httpx2.HTTPStatusError):
        reason = f"HTTP {exc.response.status_code}"
    else:
        reason = str(exc) or type(exc).__name__
    return CodeError(
        f"Could not download {url}: {reason}. Nothing was installed.",
        code=DOWNLOAD_FAILED,
        hint=f"Check the network connection, and {PACKAGES_URL_VARIABLE} if you set it.",
    )


def _stream(url: str, destination: Path | None, limit: int) -> bytes:
    """Download *url*: into *destination*, or into memory and return it."""
    import httpx2

    from ..client import http_client, rvs_user_agent

    chunks: list[bytes] = []
    size = 0
    try:
        with http_client().stream(
            "GET",
            url,
            headers={"User-Agent": rvs_user_agent()},
            follow_redirects=True,
            timeout=120.0,
        ) as response:
            response.raise_for_status()
            with destination.open("wb") if destination else nullcontext() as handle:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise CodeError(
                            f"{url} is larger than expected. Nothing was installed.",
                            code=DOWNLOAD_FAILED,
                        )
                    if handle is None:
                        chunks.append(chunk)
                    else:
                        handle.write(chunk)
    except (httpx2.HTTPError, OSError) as exc:
        raise _download_error(url, exc) from exc
    return b"".join(chunks)


def download(url: str, limit: int) -> bytes:
    return _stream(url, None, limit)


def download_to(url: str, destination: Path, limit: int) -> None:
    _stream(url, destination, limit)


@dataclass
class Found:
    """What the checked downloads told: the version and the keys in the key file."""

    version: str | None = None
    fingerprints: list[str] | None = None
    manifest: ChannelManifest | None = None


def _manifest(base: str, track: str) -> ChannelManifest:
    keys = install_trust.signing_keys(
        download(f"{base}/distsign.pub", _KEY_LIMIT),
        download(f"{base}/distsign.pub.sig", _SIGNATURE_LIMIT),
    )
    url = f"{base}/{track}/manifest.json"
    data = download(url, _MANIFEST_LIMIT)
    install_trust.check_signed(data, download(f"{url}.sig", _SIGNATURE_LIMIT), keys, url)
    return install_trust.parse_manifest(data, track)


def check_downloads(plan: Plan, staging: Path) -> Found:
    """Download and check the keys and the manifest; stage the keys. The archive waits."""
    found = Found()
    for fetch in plan.fetches:
        if fetch.kind == "manifest":
            found.manifest = _manifest(plan.base, plan.track)
            found.version = found.manifest.version
        elif fetch.kind == "openpgp-key":
            data = download(fetch.url, _KEY_LIMIT)
            found.fingerprints = install_trust.check_openpgp_key(data, fetch.url)
            (staging / fetch.name).write_bytes(data)
        elif fetch.kind == "apk-key":
            data = download(fetch.url, _KEY_LIMIT)
            install_trust.check_apk_key(data, fetch.url)
            (staging / fetch.name).write_bytes(data)
    return found


def fetch_archive(plan: Plan, found: Found, staging: Path, service_files: str) -> None:
    """Download the release archive, check it against the manifest, and extract it."""
    fetch = next(item for item in plan.fetches if item.kind == "archive")
    platform = f"linux/{plan.system.arch}"
    expected = found.manifest.files.get(platform) if found.manifest else None
    if expected is None or expected.name != fetch.name:
        raise CodeError(
            f"The {plan.track} release has no archive for {platform}. Nothing was installed.",
            code=install_plan.INSTALL_UNSUPPORTED,
        )
    archive = staging / expected.name
    output.note(f"Downloading {fetch.url}")
    download_to(fetch.url, archive, min(expected.size, _ARCHIVE_LIMIT))
    install_trust.check_archive(archive, expected)
    install_trust.extract_archive(
        archive, staging / "archive", install_plan.archive_files(service_files)
    )


# ── Privileged steps ─────────────────────────────────────────────────────────


def _environment() -> dict[str, str]:
    return child_environment({"PATH": SYSTEM_PATH})


def _sudo(system: System) -> str | None:
    """``sudo``'s path, or ``None`` when rvs runs as root."""
    if system.root:
        return None
    sudo = install_plan.system_program("sudo")
    if sudo is None:
        raise CodeError(
            "Installing Private Networks needs root, and sudo is not installed.",
            code=ROOT_REQUIRED,
            hint=f"Run {identity.COMMAND} net install as root.",
        )
    return sudo


def _argv(step: Run | Write | AddLine, staging: Path, number: int) -> list[str]:
    """The command of a step, with staged files as paths; a write stages its content first."""
    if isinstance(step, Run):
        return [
            str(staging / part.name) if isinstance(part, Staged) else part for part in step.argv
        ]
    if isinstance(step, Write):
        content, path = step.content, step.path
    else:
        current = _read(step.path)
        kept = [line for line in current.splitlines() if not line.strip().startswith(step.replaces)]
        content, path = "\n".join([*kept, step.line]) + "\n", step.path
    staged = staging / f"write-{number}"
    # Linux files: no newline translation on any platform.
    staged.write_bytes(content.encode("utf-8"))
    return ["install", "-D", "-m", "0644", str(staged), path]


def _exists(path: str) -> bool:
    return os.path.exists(path)


def _read(path: str) -> str:
    """A system file's text; empty when it does not exist."""
    try:
        return Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _failed(number: int, text: str, status: ChildStatus) -> NoReturn:
    message = f"Step {number} failed: {text}"
    if status.stopped_by_signal:
        output.error(message)
        exit_like(status)
    raise CodeError(
        f"{message} (exit status {status.exit_code}).",
        code=INSTALL_FAILED,
        hint=(
            "The steps before it are done. Fix the problem, "
            f"then run {identity.COMMAND} net install again."
        ),
    )


def run_steps(system: System, steps: Sequence[Step], staging: Path) -> None:
    """Run privileged steps in order; stop at the first that fails."""
    sudo = _sudo(system)
    environment = _environment()
    # With --json, standard output holds the plan alone: the steps write to standard error.
    stdout = 2 if output.is_json() else None
    for number, step in enumerate(steps, start=1):
        text = install_plan.step_lines(step, sudo=sudo is not None)[0]
        if isinstance(step, Run) and step.unless_exists and _exists(step.unless_exists):
            output.note(f"Step {number}: {step.unless_exists} exists; keeping it.")
            continue
        if isinstance(step, Run) and step.unless_operator and (user := install_plan.operator()):
            output.note(f"Step {number}: {user} is the operator already; keeping it.")
            continue
        argv = _argv(step, staging, number)
        program = install_plan.system_program(argv[0])
        if program is None:
            raise CodeError(
                f"Step {number} needs {argv[0]}, which is not installed.",
                code=INSTALL_FAILED,
                hint=(
                    "The steps before it are done. Install it, "
                    f"then run {identity.COMMAND} net install again."
                ),
            )
        command = [program, *argv[1:]]
        output.note(f"Step {number}: {text}")
        status = spawn_and_wait([sudo, *command] if sudo else command, environment, stdout=stdout)
        if not status.succeeded:
            _failed(number, text, status)


# ── The command ──────────────────────────────────────────────────────────────


@contextmanager
def staging_directory() -> Iterator[Path]:
    """A private directory for the checked downloads, removed afterwards."""
    directory = Path(tempfile.mkdtemp(prefix="rvs-net-install-"))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def show(plan: Plan, missing_keys: list[str] | None = None, *, dry_run: bool = False) -> None:
    """Print the plan; a dry run also shows the next steps, which an install prints last."""
    if output.is_json():
        render.print_json(install_plan.plan_json(plan, missing_keys or []))
        return
    for line in install_plan.plan_lines(plan, next_steps=dry_run):
        output.console.print(line, markup=False, highlight=False, soft_wrap=True)


def _report_installed(
    system: System,
    found: install_plan.Installed,
    missing: Sequence[Step],
    *,
    base: str,
    track: str,
    tray: bool,
) -> None:
    lines = install_plan.upgrade_lines(system, found, base=base, track=track, tray=tray)
    if output.is_json():
        installed = {"method": found.method, "version": found.version, "tray": found.tray}
        steps = install_plan.steps_json(system, missing)
        render.print_json({"installed": installed, "upgrade": lines, "steps": steps})
        return
    how = "the release archive" if found.method == "archive" else found.method
    version = f" {found.version}" if found.version else ""
    output.success(f"The Private Networks client{version} is already installed, with {how}.")
    for line in lines:
        output.info(line)
    if missing:
        for line in install_plan.missing_lines(system, missing):
            output.console.print(line, markup=False, highlight=False, soft_wrap=True)


def _report_done(message: str, notes: Sequence[str]) -> None:
    if output.is_json():
        # Standard output holds one JSON object, printed before the steps.
        for line in (message, *notes):
            output.note(line)
        return
    output.success(message)
    for note in notes:
        output.info(note)


def _finish(system: System, steps: Sequence[Step], *, yes: bool) -> None:
    """Run the steps an installed client still needs, once confirmed."""
    _sudo(system)
    ask = should_ask(
        yes=yes,
        refusal=(
            "Finishing the installation of the Private Networks client needs confirmation; "
            "pass --yes to confirm without a terminal."
        ),
    )
    if ask and not typer.confirm("Run these steps?", default=False, err=True):
        output.note("Nothing was changed.")
        raise typer.Exit(1)
    with staging_directory() as staging:
        run_steps(system, steps, staging)
    _report_done(
        "The installation of the Private Networks client is finished.",
        [f"Then join a private network: {identity.COMMAND} net up"],
    )


def install(*, track: str, tray: bool, method: str, dry_run: bool, yes: bool) -> None:
    """Run `rvs net install` with its options."""
    track = choice(track, "--track", TRACKS)
    method = choice(method, "--method", METHODS)
    base = packages_url()
    system = install_plan.detect_system()
    install_plan.check_platform(system)
    found_install = install_plan.installed(system)
    if found_install is not None:
        steps = install_plan.missing_steps(system)
        _report_installed(system, found_install, steps, base=base, track=track, tray=tray)
        if steps and not dry_run:
            _finish(system, steps, yes=yes)
        return
    selected: MethodChoice = install_plan.choose_method(system, method)
    plan = install_plan.build_plan(system, selected, track=track, tray=tray, base=base)
    missing = install_trust.missing(plan.trust)
    if dry_run:
        show(plan, missing, dry_run=True)
        if missing:
            output.warn(
                f"This {identity.COMMAND} pins no {' and no '.join(missing)} yet, so the install would "
                "stop before it downloads anything."
            )
        if not system.root and install_plan.system_program("sudo") is None:
            output.warn("sudo is not installed: run the install as root.")
        return
    install_trust.require(plan.trust)
    _sudo(system)
    ask = should_ask(
        yes=yes,
        refusal=(
            "Installing the Private Networks client needs confirmation; "
            "pass --yes to confirm without a terminal."
        ),
    )
    with staging_directory() as staging:
        found = check_downloads(plan, staging)
        plan = install_plan.build_plan(
            system,
            selected,
            track=track,
            tray=tray,
            base=base,
            version=found.version,
            fingerprints=found.fingerprints,
        )
        show(plan)
        if ask and not typer.confirm("Run these steps?", default=False, err=True):
            output.note("Nothing was installed.")
            raise typer.Exit(1)
        if plan.service_files is not None:
            fetch_archive(plan, found, staging, plan.service_files)
        run_steps(system, plan.steps, staging)
    _report_done("Installed the Private Networks client.", plan.notes)


__all__ = [
    "DOWNLOAD_FAILED",
    "INSTALL_FAILED",
    "PACKAGES_URL_VARIABLE",
    "ROOT_REQUIRED",
    "check_downloads",
    "fetch_archive",
    "install",
    "packages_url",
    "run_steps",
]

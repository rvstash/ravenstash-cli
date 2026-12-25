"""How `rvs net install` sees this system, picks an install method, and plans its steps.

A plan has three parts, shown in this order before anything runs:

- downloads that rvs makes and checks itself, without privileges, into a
  private staging directory: the repository key, or the signed release
  manifest and archive (see :mod:`.install_trust`);
- the privileged steps, each one command run as root (through ``sudo`` when
  rvs is not root) or one file written as root from a staged copy;
- the next steps for the person.

Methods: ``apt`` (Debian, Ubuntu, and derivatives), ``dnf`` (Fedora,
Enterprise Linux), ``zypper`` (openSUSE, SLES), ``apk`` (Alpine), ``pacman``
(Arch; signed packages without a repository database), and ``archive`` (the
signed release archive, for every other distribution). ``auto`` picks the
distribution's method from ``/etc/os-release`` when its package manager is
there and supports the architecture, and the archive otherwise.
"""

import getpass
import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .. import identity
from . import install_trust
from .client_program import CLIENT_PROGRAM as CLIENT
from .client_program import CLIENT_SERVICE as DAEMON
from .client_program import INSTALL_BY_HAND
from .errors import CodeError
from .install_trust import APK, OPENPGP, RELEASE_ROOTS, format_fingerprint


if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence


INSTALL_UNSUPPORTED = "NetInstallUnsupported"

TRACKS = ("stable", "unstable")
METHODS = ("auto", "apt", "dnf", "zypper", "apk", "pacman", "archive")
# Programs run as root are looked up here only, never in the caller's PATH.
SYSTEM_DIRECTORIES = ("/usr/local/sbin", "/usr/local/bin", "/usr/sbin", "/usr/bin", "/sbin", "/bin")
# The PATH of every program the install runs: Linux's separator, whatever
# platform builds the plan.
SYSTEM_PATH = ":".join(SYSTEM_DIRECTORIES)
_TOOLS = (
    "apt-get",
    "dpkg-query",
    "dnf",
    "zypper",
    "rpm",
    "apk",
    "pacman",
    "pacman-key",
    "sudo",
)
_ARCHES = {
    "x86_64": "amd64",
    "amd64": "amd64",
    "aarch64": "arm64",
    "arm64": "arm64",
    "armv6l": "arm",
    "armv7l": "arm",
    "armv8l": "arm",
    "armhf": "arm",
}
_ARCH_PACKAGE_ARCHES = {"amd64": "x86_64", "arm64": "aarch64"}
_OS_NAMES = {"darwin": "macOS", "windows": "Windows"}
_FAMILIES = (
    ("apt", frozenset({"debian", "ubuntu", "raspbian"})),
    ("dnf", frozenset({"fedora", "rhel", "centos", "rocky", "almalinux", "ol", "amzn"})),
    ("zypper", frozenset({"suse", "opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles"})),
    ("apk", frozenset({"alpine"})),
    ("pacman", frozenset({"arch", "archarm", "manjaro"})),
)
_USER_RE = re.compile(r"[a-z_][a-z0-9_.-]{0,31}", re.ASCII)
_ARCHIVE_SYSTEMD_UNITS = (
    "rvs-netd.service",
    "rvs-net-wait-online.service",
    "rvs-net-online.target",
)
_FOREGROUND = (
    "rvs-netd --state=/var/lib/rvs-net/rvs-netd.state "
    "--socket=/run/rvs-net/rvs-netd.sock --port=41653"
)
# Where an install from the release archive, or by hand, puts the daemon.
DAEMON_PATHS = (f"/usr/sbin/{DAEMON}", f"/usr/bin/{DAEMON}", f"/usr/local/sbin/{DAEMON}")
# Where the daemon's service file may be, by service manager.
SERVICE_PATHS = {
    "systemd": tuple(
        f"{directory}/{DAEMON}.service"
        for directory in ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system")
    ),
    "openrc": (f"/etc/init.d/{DAEMON}",),
}
# The program that tells whether a method's package is installed.
_QUERY_TOOL = {"apt": "dpkg-query", "dnf": "rpm", "zypper": "rpm", "apk": "apk", "pacman": "pacman"}


@dataclass(frozen=True)
class MethodInfo:
    """What an install method needs, and what it offers."""

    tools: tuple[str, ...]
    arches: frozenset[str]
    trust: tuple[str, ...]
    tray: bool


_ALL_ARCHES = frozenset({"amd64", "arm64", "arm"})
_64_BIT = frozenset({"amd64", "arm64"})
METHOD_INFO = {
    "apt": MethodInfo(("apt-get", "dpkg-query"), _ALL_ARCHES, (OPENPGP,), True),
    "dnf": MethodInfo(("dnf", "rpm"), _64_BIT, (OPENPGP,), True),
    "zypper": MethodInfo(("zypper", "rpm"), _64_BIT, (OPENPGP,), True),
    "apk": MethodInfo(("apk",), _64_BIT, (APK,), False),
    "pacman": MethodInfo(("pacman", "pacman-key"), _64_BIT, (OPENPGP, RELEASE_ROOTS), True),
    "archive": MethodInfo((), _ALL_ARCHES, (RELEASE_ROOTS,), False),
}


# ── This system ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class System:
    """What `rvs net install` knows about this device."""

    kernel: str
    machine: str
    os_release: Mapping[str, str] = field(default_factory=dict)
    service: str | None = None
    root: bool = False
    tools: frozenset[str] = frozenset()
    user: str | None = None

    @property
    def arch(self) -> str | None:
        """``amd64``, ``arm64``, ``arm``, or ``None`` for another architecture."""
        return _ARCHES.get(self.machine.lower())

    @property
    def ids(self) -> tuple[str, ...]:
        """The distribution's ``ID``, then its ``ID_LIKE`` words."""
        words = [self.os_release.get("ID", ""), *self.os_release.get("ID_LIKE", "").split()]
        return tuple(word.lower() for word in words if word)

    @property
    def name(self) -> str:
        release = self.os_release
        return release.get("PRETTY_NAME") or release.get("NAME") or release.get("ID") or "Linux"

    @property
    def family(self) -> str | None:
        """The install method of the distribution, or ``None`` when it has none."""
        for word in self.ids:
            for method, ids in _FAMILIES:
                if word in ids or (method == "zypper" and word.startswith("opensuse")):
                    return method
        return None


def system_program(name: str) -> str | None:
    """The absolute path of *name* in the system directories, or ``None``."""
    for directory in SYSTEM_DIRECTORIES:
        candidate = os.path.join(directory, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def read_os_release(
    paths: Sequence[Path] = (Path("/etc/os-release"), Path("/usr/lib/os-release")),
) -> dict[str, str]:
    """The fields of the first readable os-release file."""
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fields: dict[str, str] = {}
        for line in text.splitlines():
            key, separator, value = line.strip().partition("=")
            if not separator or not re.fullmatch(r"[A-Z0-9_]+", key):
                continue
            try:
                words = shlex.split(value)
            except ValueError:
                continue
            fields[key] = " ".join(words)
        return fields
    return {}


def service_manager(root: Path = Path("/")) -> str | None:
    """``systemd`` or ``OpenRC`` when it runs this system, else ``None`` (a container)."""
    if (root / "run/systemd/system").is_dir():
        return "systemd"
    if (root / "run/openrc/softlevel").exists():
        return "openrc"
    return None


def _desktop_user(root: bool) -> str | None:
    try:
        name = os.environ.get("SUDO_USER") if root else getpass.getuser()
    except OSError:
        return None
    if not name or name == "root" or _USER_RE.fullmatch(name) is None:
        return None
    return name


def detect_system() -> System:
    """This device's kernel, architecture, distribution, service manager, and tools."""
    import platform

    kernel = platform.system().lower()
    if kernel != "linux":
        return System(kernel=kernel, machine=platform.machine())
    geteuid = getattr(os, "geteuid", None)
    root = geteuid is not None and geteuid() == 0
    return System(
        kernel=kernel,
        machine=platform.machine(),
        os_release=read_os_release(),
        service=service_manager(),
        root=root,
        tools=frozenset(tool for tool in _TOOLS if system_program(tool)),
        user=_desktop_user(root),
    )


# ── The method ───────────────────────────────────────────────────────────────


def unsupported(message: str, hint: str | None = None) -> CodeError:
    return CodeError(message, code=INSTALL_UNSUPPORTED, hint=hint)


def check_platform(system: System) -> None:
    """Stop unless this is Linux on a supported architecture."""
    if system.kernel != "linux":
        name = _OS_NAMES.get(system.kernel, system.kernel or "this operating system")
        raise unsupported(
            f"{identity.COMMAND} net install installs the Private Networks client on Linux, "
            f"not on {name}.",
            hint=INSTALL_BY_HAND.get(system.kernel),
        )
    if system.arch is None:
        raise unsupported(
            f"Private Networks has no client for the {system.machine} architecture; "
            "it supports x86-64, 64-bit Arm, and 32-bit Arm (ARMv6 and later)."
        )


def _problem(system: System, method: str) -> str | None:
    """Why *method* cannot install here, or ``None``."""
    info = METHOD_INFO[method]
    absent = [tool for tool in info.tools if tool not in system.tools]
    if absent:
        return f"{absent[0]} is not installed"
    if system.arch not in info.arches:
        return f"the {method} packages are not built for {system.machine}"
    return None


@dataclass(frozen=True)
class MethodChoice:
    method: str
    # Why `auto` took the release archive instead of a package manager.
    reason: str | None = None


def choose_method(system: System, requested: str) -> MethodChoice:
    """The method to install with: *requested*, or for ``auto`` the system's own."""
    check_platform(system)
    if requested != "auto":
        problem = _problem(system, requested)
        if problem is not None:
            raise unsupported(
                f"{identity.COMMAND} net install cannot use --method {requested} here: {problem}.",
                hint="Pass --method auto to pick the method that fits this system.",
            )
        return MethodChoice(requested)
    family = system.family
    if family is not None:
        problem = _problem(system, family)
        if problem is None:
            return MethodChoice(family)
        reason = f"{problem}, so {identity.COMMAND} installs the release archive instead"
    else:
        reason = (
            f"{system.name} has no Private Networks package repository, "
            f"so {identity.COMMAND} installs the release archive"
        )
    problem = _problem(system, "archive")
    if problem is not None:  # pragma: no cover - check_platform already refused it
        raise unsupported(
            f"{identity.COMMAND} net install cannot install Private Networks here: {problem}."
        )
    return MethodChoice("archive", reason)


# ── Steps ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Staged:
    """A file in the private staging directory: downloaded and checked, or extracted."""

    name: str

    def __str__(self) -> str:
        return f"<{self.name}>"


@dataclass(frozen=True)
class Fetch:
    """A download that rvs checks itself, without privileges, before it is used."""

    url: str
    kind: str  # "openpgp-key", "apk-key", "manifest", or "archive"
    check: str
    name: str = ""


@dataclass(frozen=True)
class Run:
    """A command run as root.

    ``unless_exists`` skips it when that path exists, and ``unless_operator``
    when the client has an operator already.
    """

    argv: tuple[str | Staged, ...]
    unless_exists: str | None = None
    unless_operator: bool = False


@dataclass(frozen=True)
class Write:
    """A file written as root, mode 0644, from a staged copy of *content*."""

    path: str
    content: str


@dataclass(frozen=True)
class AddLine:
    """*line* added to the file at *path* as root, in place of lines that start with *replaces*."""

    path: str
    line: str
    replaces: str


Step = Run | Write | AddLine


@dataclass
class Plan:
    system: System
    method: str
    track: str
    tray: bool
    base: str
    reason: str | None = None
    version: str | None = None
    # The archive's service files that the install uses: "systemd" or "openrc".
    service_files: str | None = None
    fetches: list[Fetch] = field(default_factory=list)
    steps: list[Step] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def trust(self) -> tuple[str, ...]:
        return METHOD_INFO[self.method].trust

    @property
    def packages(self) -> list[str]:
        return [identity.NET_PACKAGE, *([identity.NET_TRAY_PACKAGE] if self.tray else [])]


def _install_file(staged: str, path: str, mode: str = "0644") -> Run:
    return Run(("install", "-D", "-m", mode, Staged(staged), path))


def _install_new(staged: str, path: str) -> Run:
    """Install a settings file only when there is none: an earlier one keeps its settings."""
    return Run(("install", "-D", "-m", "0644", Staged(staged), path), unless_exists=path)


def _repo_file(base: str, track: str, *, zypper: bool) -> str:
    lines = [
        "[rvs-net]",
        "name=Ravenstash Private Networks",
        f"baseurl={base}/rpm/{track}/$basearch",
        "enabled=1",
        *(["autorefresh=1", "type=rpm-md"] if zypper else []),
        "gpgcheck=1",
        "repo_gpgcheck=1",
        f"gpgkey=file://{identity.NET_RPM_KEY_PATH}",
    ]
    return "\n".join(lines) + "\n"


def arch_package_url(
    base: str, track: str, package: str, arch: str | None, version: str | None
) -> str:
    """The URL of an Arch package; ``VERSION`` stands for a version not read yet."""
    machine = _ARCH_PACKAGE_ARCHES.get(arch or "", arch or "x86_64")
    return f"{base}/arch/{track}/{package}-{version or 'VERSION'}-1-{machine}.pkg.tar.zst"


def _arch_package(plan: Plan, package: str) -> str:
    return arch_package_url(plan.base, plan.track, package, plan.system.arch, plan.version)


def _manifest_fetch(plan: Plan) -> Fetch:
    return Fetch(
        f"{plan.base}/{plan.track}/manifest.json",
        "manifest",
        f"signed with a release key that a pinned release root key signed ({plan.base}/distsign.pub)",
    )


def _key_check() -> str:
    if not install_trust.OPENPGP_FINGERPRINTS:
        return "must hold only the pinned OpenPGP key (none pinned yet)"
    keys = ", ".join(
        format_fingerprint(item) for item in sorted(install_trust.OPENPGP_FINGERPRINTS)
    )
    return f"must hold only the pinned OpenPGP key {keys}"


def _package_steps(plan: Plan, fingerprints: Sequence[str] | None) -> None:
    base, track = plan.base, plan.track
    if plan.method == "apt":
        keyring = identity.NET_APT_KEYRING_NAME
        plan.fetches.append(Fetch(f"{base}/apt/{keyring}", "openpgp-key", _key_check(), keyring))
        plan.steps += [
            _install_file(keyring, identity.NET_APT_KEYRING_PATH),
            Write(
                identity.NET_APT_SOURCE_PATH,
                f"deb [signed-by={identity.NET_APT_KEYRING_PATH}] {base}/apt {track} main\n",
            ),
            Run(("apt-get", "update")),
            Run(("apt-get", "install", "--yes", *plan.packages)),
        ]
    elif plan.method in {"dnf", "zypper"}:
        key = identity.NET_RPM_KEY_NAME
        plan.fetches.append(Fetch(f"{base}/rpm/{key}", "openpgp-key", _key_check(), key))
        plan.steps += [
            _install_file(key, identity.NET_RPM_KEY_PATH),
            Run(("rpm", "--import", identity.NET_RPM_KEY_PATH)),
        ]
        if plan.method == "dnf":
            plan.steps += [
                Write(identity.NET_DNF_REPO_PATH, _repo_file(base, track, zypper=False)),
                Run(("dnf", "install", "--assumeyes", *plan.packages)),
            ]
        else:
            plan.steps += [
                Write(identity.NET_ZYPPER_REPO_PATH, _repo_file(base, track, zypper=True)),
                Run(("zypper", "--non-interactive", "refresh", "rvs-net")),
                Run(("zypper", "--non-interactive", "install", *plan.packages)),
            ]
    elif plan.method == "apk":
        key = identity.NET_APK_KEY_NAME
        plan.fetches.append(
            Fetch(f"{base}/apk/{key}", "apk-key", "its SHA-256 must be a pinned one", key)
        )
        plan.steps += [
            _install_file(key, identity.NET_APK_KEY_PATH),
            AddLine("/etc/apk/repositories", f"{base}/apk/{track}", f"{base}/apk/"),
            Run(("apk", "add", "--update-cache", *plan.packages)),
        ]
    else:  # pacman
        key = identity.NET_RPM_KEY_NAME
        plan.fetches += [
            _manifest_fetch(plan),
            Fetch(f"{base}/rpm/{key}", "openpgp-key", _key_check(), key),
        ]
        keys = list(fingerprints or sorted(install_trust.OPENPGP_FINGERPRINTS) or ["FINGERPRINT"])
        plan.steps += [
            Run(("pacman-key", "--add", Staged(key))),
            *(Run(("pacman-key", "--lsign-key", item)) for item in keys),
            Run(("pacman", "-U", "--noconfirm", *(_arch_package(plan, p) for p in plan.packages))),
        ]


def _archive_steps(plan: Plan) -> None:
    """Add the release archive's steps, with the systemd or the OpenRC service files."""
    goarch = plan.system.arch or "amd64"
    version = plan.version or "VERSION"
    name = f"rvs-net_{version}_linux_{goarch}.tgz"
    plan.fetches += [
        _manifest_fetch(plan),
        Fetch(
            f"{plan.base}/{plan.track}/{name}",
            "archive",
            "its size and SHA-256 must match the signed manifest",
            name,
        ),
    ]
    plan.steps += [
        _install_file(f"archive/{DAEMON}", f"/usr/sbin/{DAEMON}", "0755"),
        _install_file(f"archive/{CLIENT}", f"/usr/bin/{CLIENT}", "0755"),
    ]
    alpine = "alpine" in plan.system.ids
    service = plan.system.service
    plan.service_files = "openrc" if service == "openrc" or (not service and alpine) else "systemd"
    if plan.service_files == "systemd":
        plan.steps += [
            _install_file(f"archive/systemd/{unit}", f"/etc/systemd/system/{unit}")
            for unit in _ARCHIVE_SYSTEMD_UNITS
        ]
        plan.steps.append(
            _install_new(f"archive/systemd/{DAEMON}.defaults", f"/etc/default/{DAEMON}")
        )
        if service == "systemd":
            plan.steps.append(Run(("systemctl", "daemon-reload")))
    else:
        plan.steps += [
            _install_file(f"archive/openrc/{DAEMON}", f"/etc/init.d/{DAEMON}", "0755"),
            _install_new(f"archive/openrc/{DAEMON}.confd", f"/etc/conf.d/{DAEMON}"),
        ]


def archive_files(kind: str) -> list[str]:
    """The archive files an install of *kind* (systemd or OpenRC) uses."""
    if kind == "openrc":
        return [CLIENT, DAEMON, f"openrc/{DAEMON}", f"openrc/{DAEMON}.confd"]
    units = [f"systemd/{unit}" for unit in _ARCHIVE_SYSTEMD_UNITS]
    return [CLIENT, DAEMON, *units, f"systemd/{DAEMON}.defaults"]


def _service_steps(system: System) -> list[Step]:
    """The steps that start the daemon, now and with the system."""
    if system.service == "systemd":
        return [Run(("systemctl", "enable", "--now", DAEMON))]
    if system.service == "openrc":
        return [
            Run(("rc-update", "add", DAEMON, "default")),
            Run(("rc-service", DAEMON, "start")),
        ]
    return []


def _operator_steps(system: System, *, unless_operator: bool = False) -> list[Step]:
    """The step that lets the person who installs the client manage it, when there is one."""
    if not system.service or not system.user:
        return []
    command = (CLIENT, "set", f"--operator={system.user}")
    return [Run(command, unless_operator=unless_operator)]


def _start_steps(plan: Plan) -> None:
    sudo = "" if plan.system.root else "sudo "
    plan.steps += _service_steps(plan.system)
    if not plan.system.service:
        plan.notes.append(
            f"No running systemd or OpenRC was found, so {DAEMON} was not started. Start it "
            f"with the service manager when it runs, or in the foreground: {sudo}{_FOREGROUND}"
        )
    # Without an operator only root may change the device: `net up` run by the
    # person who installed the client would fail, and so would the tray.
    operator = _operator_steps(plan.system)
    plan.steps += operator
    if not operator:
        plan.notes.append(
            f"Let a user other than root manage Private Networks: {sudo}rvs-net set --operator=USER"
        )
    if not plan.tray:
        return
    plan.notes.append(
        "Start the tray from the application menu, or: systemctl --user enable --now rvs-net-tray"
    )


def build_plan(
    system: System,
    choice: MethodChoice,
    *,
    track: str,
    tray: bool,
    base: str,
    version: str | None = None,
    fingerprints: Sequence[str] | None = None,
) -> Plan:
    """The plan for installing Private Networks with *choice*.

    *version* is the track's latest release and *fingerprints* the keys found in
    the downloaded key file; without them, the plan shows placeholders.
    """
    plan = Plan(system, choice.method, track, tray, base, choice.reason, version)
    if tray and not METHOD_INFO[choice.method].tray:
        what = "Alpine" if choice.method == "apk" else "the release archive"
        raise unsupported(
            f"The Private Networks tray comes as a deb, rpm, or Arch package; {what} has none.",
            hint="Install without --tray.",
        )
    if choice.method == "archive":
        _archive_steps(plan)
    else:
        _package_steps(plan, fingerprints)
    _start_steps(plan)
    plan.notes.append(f"Then join a private network: {identity.COMMAND} net up")
    return plan


# ── Showing the plan ─────────────────────────────────────────────────────────


def command_text(argv: Sequence[str | Staged]) -> str:
    """A command as a shell line; staged files appear as ``<name>``."""
    return " ".join(str(part) if isinstance(part, Staged) else shlex.quote(part) for part in argv)


def step_lines(step: Step, *, sudo: bool) -> list[str]:
    """How a privileged step reads in the plan."""
    prefix = "sudo " if sudo else ""
    if isinstance(step, Run):
        line = prefix + command_text(step.argv)
        if step.unless_exists:
            line += f"   (only if {step.unless_exists} does not exist)"
        if step.unless_operator:
            line += "   (only if no operator is set)"
        return [line]
    if isinstance(step, Write):
        return [f"Write {step.path}:", *(f"  {line}" for line in step.content.splitlines())]
    return [f"Add to {step.path} (in place of an earlier Private Networks line):", f"  {step.line}"]


def _numbered(steps: Sequence[Step], *, sudo: bool) -> list[str]:
    lines = []
    for number, step in enumerate(steps, start=1):
        first, *rest = step_lines(step, sudo=sudo)
        lines.append(f"  {number}. {first}")
        lines += [f"     {line}" for line in rest]
    return lines


def missing_lines(system: System, steps: Sequence[Step]) -> list[str]:
    """The steps an installed client still needs, as text."""
    who = "as root" if system.root else "as root, through sudo"
    return [
        f"Its installation is not finished. To finish it, {identity.COMMAND} runs, {who}:",
        *_numbered(steps, sudo=not system.root),
    ]


def steps_json(system: System, steps: Sequence[Step]) -> list[dict[str, Any]]:
    """Privileged steps as JSON objects."""
    return [_step_json(step, sudo=not system.root) for step in steps]


def plan_lines(plan: Plan, *, next_steps: bool = False) -> list[str]:
    """The plan as text, for people; with *next_steps*, also what comes after it."""
    system = plan.system
    service = {"systemd": "systemd", "openrc": "OpenRC"}.get(
        system.service or "", "no service manager running"
    )
    lines = [
        "Ravenstash Private Networks install",
        f"  System:   {system.name}, {system.arch}, {service}",
        f"  Method:   {plan.method}, {plan.track} track",
        f"  Packages: {', '.join(plan.packages)}",
    ]
    if plan.version:
        lines.append(f"  Version:  {plan.version}")
    if plan.reason:
        lines.append(f"  Note:     {plan.reason}.")
    lines += ["", f"{identity.COMMAND} downloads and checks, without privileges:"]
    for number, fetch in enumerate(plan.fetches, start=1):
        lines += [f"  {number}. {fetch.url}", f"     {fetch.check}"]
    who = "as root" if system.root else "as root, through sudo"
    lines += ["", f"Then it runs, {who}:", *_numbered(plan.steps, sudo=not system.root)]
    if plan.version is None and plan.method in {"pacman", "archive"}:
        lines += [
            "",
            f"VERSION is the latest release of the {plan.track} track, read from its signed manifest.",
        ]
    if next_steps:
        lines += ["", "Afterwards:", *(f"  {note}" for note in plan.notes)]
    return lines


def _step_json(step: Step, *, sudo: bool) -> dict[str, Any]:
    if isinstance(step, Run):
        command = [str(part) for part in step.argv]
        item: dict[str, Any] = {"run": ["sudo", *command] if sudo else command}
        if step.unless_exists:
            item["unless_exists"] = step.unless_exists
        if step.unless_operator:
            item["unless_operator"] = True
        return item
    if isinstance(step, Write):
        return {"write": step.path, "content": step.content}
    return {"add_line": step.path, "line": step.line, "replaces": step.replaces}


def plan_json(plan: Plan, missing_keys: Sequence[str] = ()) -> dict[str, Any]:
    """The plan as one JSON object."""
    system = plan.system
    return {
        "system": {
            "name": system.name,
            "id": system.os_release.get("ID"),
            "arch": system.arch,
            "service": system.service,
            "root": system.root,
        },
        "method": plan.method,
        "track": plan.track,
        "packages": plan.packages,
        "version": plan.version,
        "packages_url": plan.base,
        "reason": plan.reason,
        "downloads": [{"url": fetch.url, "check": fetch.check} for fetch in plan.fetches],
        "steps": steps_json(system, plan.steps),
        "next": plan.notes,
        "missing_keys": list(missing_keys),
    }


# ── An installed client ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class Installed:
    """The Private Networks client on this device: how it was installed, and its version."""

    method: str
    version: str | None
    tray: bool


def _query(argv: Sequence[str]) -> tuple[int, str]:
    """Run a read-only query; its exit status and standard output."""
    program = system_program(argv[0])
    if program is None:
        return 127, ""
    try:
        completed = subprocess.run(
            [program, *argv[1:]],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
            env={
                "LANG": "C.UTF-8",
                "LC_ALL": "C.UTF-8",
                "PATH": SYSTEM_PATH,
            },
        )
    except OSError, subprocess.SubprocessError:
        return 1, ""
    return completed.returncode, completed.stdout


def _package_version(method: str, package: str) -> tuple[bool, str | None]:
    if method == "apt":
        status, output = _query(
            ["dpkg-query", "--show", "--showformat=${db:Status-Abbrev} ${Version}\\n", package]
        )
        state, _, version = output.strip().partition(" ")
        return status == 0 and state == "ii", version.strip() or None
    if method in {"dnf", "zypper"}:
        status, output = _query(["rpm", "-q", "--queryformat", "%{VERSION}-%{RELEASE}", package])
        return status == 0, output.strip() or None
    if method == "apk":
        status, output = _query(["apk", "info", "-e", package])
        return status == 0 and output.strip() == package, None
    status, output = _query(["pacman", "-Q", package])
    words = output.split()
    return status == 0, words[1] if len(words) == 2 else None


def _files_installed(system: System) -> bool:
    """Whether the client is here without a package, with every file it needs to run.

    An install from the archive that stopped partway does not count: installing
    again copies every file.
    """
    services = SERVICE_PATHS.get(system.service or "", ())
    return (
        any(os.path.exists(path) for path in DAEMON_PATHS)
        and system_program(CLIENT) is not None
        and (not services or any(os.path.exists(path) for path in services))
    )


def operator() -> str | None:
    """The user other than root who may manage the client: ``""`` for none, ``None`` if unknown."""
    status, answer = _query([CLIENT, "debug", "prefs"])
    try:
        prefs = json.loads(answer) if status == 0 else None
    except ValueError:
        return None
    # The client leaves an empty name out.
    return str(prefs.get("OperatorUser") or "") if isinstance(prefs, dict) else None


def _service_runs(system: System) -> bool:
    """Whether the daemon runs, and starts with the system."""
    if system.service == "systemd":
        checks = [["systemctl", "is-enabled", DAEMON], ["systemctl", "is-active", DAEMON]]
        return all(_query(check)[0] == 0 for check in checks)
    status, services = _query(["rc-update", "show", "default"])
    enabled = status == 0 and any(
        line.partition("|")[0].strip() == DAEMON for line in services.splitlines()
    )
    return enabled and _query(["rc-service", DAEMON, "status"])[0] == 0


def missing_steps(system: System) -> list[Step]:
    """The steps after the installation itself that an installed client still needs."""
    if not system.service:
        return []
    if not _service_runs(system):
        # Without its service the client cannot say whether it has an operator:
        # that step checks once the service runs.
        return [*_service_steps(system), *_operator_steps(system, unless_operator=True)]
    return _operator_steps(system) if operator() == "" else []


def installed(system: System) -> Installed | None:
    """The installed Private Networks client, if any: by package, else by its files."""
    for method, tool in _QUERY_TOOL.items():
        if tool not in system.tools or (tool == "rpm" and method not in system.tools):
            continue
        found, version = _package_version(method, identity.NET_PACKAGE)
        if found:
            tray, _ = _package_version(method, identity.NET_TRAY_PACKAGE)
            return Installed(method, version, tray)
    return Installed("archive", None, False) if _files_installed(system) else None


def upgrade_lines(
    system: System, found: Installed, *, base: str, track: str, tray: bool
) -> list[str]:
    """How to upgrade an installed client, and how to add the tray when asked for."""
    sudo = "" if system.root else "sudo "
    packages = " ".join(
        [identity.NET_PACKAGE, *([identity.NET_TRAY_PACKAGE] if found.tray else [])]
    )

    def arch_url(package: str) -> str:
        return arch_package_url(base, track, package, system.arch, None)

    commands = {
        "apt": f"{sudo}apt-get update && {sudo}apt-get install --only-upgrade {packages}",
        "dnf": f"{sudo}dnf upgrade --refresh {packages}",
        "zypper": f"{sudo}zypper refresh && {sudo}zypper update {packages}",
        "apk": f"{sudo}apk upgrade --update-cache {packages}",
        "pacman": f"{sudo}pacman -U {arch_url(identity.NET_PACKAGE)}",
        "archive": f"{sudo}rvs-net update",
    }
    lines = [f"Upgrade it with: {commands[found.method]}"]
    if found.method == "pacman":
        lines.append(
            f"VERSION is the latest release in {base}/{track}/manifest.json "
            "(Arch packages come without a repository database)."
        )
    if tray and not found.tray and METHOD_INFO[found.method].tray:
        name = identity.NET_TRAY_PACKAGE
        add = {
            "apt": f"{sudo}apt-get install {name}",
            "dnf": f"{sudo}dnf install {name}",
            "zypper": f"{sudo}zypper install {name}",
            "pacman": f"{sudo}pacman -U {arch_url(name)}",
        }
        lines.append(f"Add the tray with: {add[found.method]}")
    return lines


__all__ = [
    "INSTALL_UNSUPPORTED",
    "METHODS",
    "METHOD_INFO",
    "SYSTEM_DIRECTORIES",
    "SYSTEM_PATH",
    "TRACKS",
    "AddLine",
    "Fetch",
    "Installed",
    "MethodChoice",
    "Plan",
    "Run",
    "Staged",
    "Step",
    "System",
    "Write",
    "arch_package_url",
    "archive_files",
    "build_plan",
    "check_platform",
    "choose_method",
    "command_text",
    "detect_system",
    "installed",
    "missing_lines",
    "missing_steps",
    "operator",
    "plan_json",
    "plan_lines",
    "read_os_release",
    "service_manager",
    "step_lines",
    "steps_json",
    "system_program",
    "upgrade_lines",
]

"""Shared harness for `rvs net` tests: Private Networks objects, a fake API, and a fake rvs-net.

Use the ``net_env`` fixture (from ``conftest.py``)::

    def test_list(net_env):
        net_env.add("GET", "/v0/net/networks", params={"limit": 100}, json=page([network()]))
        result = net_env.invoke("list", "--json")
        assert json.loads(result.stdout) == [network()]

It is ``code_env``'s isolated profile and fake API (a real
:class:`rvs.client.ApiClient` behind ``httpx2_mock``). ``fake_client`` puts an
``rvs-net`` on ``PATH`` that logs its arguments, the registration key it was
given and that file's mode, then exits with ``FAKE_NET_EXIT``. It answers the
read-only queries of ``rvs net up`` (``status --json --peers=false``, ``debug
prefs``, and ``server list``) with what ``daemon`` set, logged apart in
``queries``; without an answer, it fails as when its service is not running.
``sign_ins`` gives it sign-ins to several networks, which ``switch`` moves
between.

``up`` refuses what the real one refuses on a device whose preferences
``daemon`` set: options that leave out a setting other than the default, and
another control server while it is connected. Only a bare ``up`` keeps every
setting; from the client release after 0.1.6 (``keeps_settings``), so does one
whose options only say how to sign in.
"""

import json
import os
import re
import stat
import sys
from typing import TYPE_CHECKING, Any

from code_support import API_URL, ORG_REF, PERSONAL_REF, CodeEnv, error, page, runner
from rvs import output


if TYPE_CHECKING:
    from pathlib import Path


NETWORK_REF = "nw_23456789"
OTHER_NETWORK_REF = "nw_3456789a"
DEVICE_REF = "nd_abcdefgh2345"
OTHER_DEVICE_REF = "nd_bcdefghi2345"
KEY_REF = "nk_k2m3n4p5"
NAMESPACE_REF = "in_abcdefgh"
# Made up: the registration key prefix and the 34 characters of its alphabet.
SECRET_PREFIX = "rvs-net-key-"
SECRET = SECRET_PREFIX + "0123456789abcdefghijkmnpqrstuvwxyz"
# Private Networks' grammar of a write's idempotency key.
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{16,128}")

__all__ = [
    "API_URL",
    "DEVICE_REF",
    "KEY_REF",
    "NAMESPACE_REF",
    "NETWORK_REF",
    "ORG_REF",
    "OTHER_DEVICE_REF",
    "OTHER_NETWORK_REF",
    "PERSONAL_REF",
    "SECRET",
    "NetEnv",
    "device",
    "error",
    "network",
    "page",
    "registration_key",
]


def network(name: str = "corp", *, ref: str = NETWORK_REF, **overrides: Any) -> dict[str, Any]:
    """A network as Private Networks answers it."""
    item: dict[str, Any] = {
        "ref": ref,
        "name": name,
        "dns_label": f"{name}-{ref.removeprefix('nw_')}",
        "dns_domain": f"{name}-{ref.removeprefix('nw_')}.net.example",
        "account": {"ref": ORG_REF, "handle": "acme", "type": "organization"},
        "namespace": {"ref": NAMESPACE_REF, "name": "acme", "realm": "internal"},
        "state": "active",
        "state_reason": None,
        "role": "admin",
        "settings": {"device_approval": True, "key_expiry_days": 180, "member_role": "user"},
        "ipv4_pool": ["100.64.0.0/10"],
        "ipv6_prefix": "fd7a:115c:a1e0:ab12::/64",
        "device_count": 2,
        "policy_version": 1,
        "revision": 7,
        "version": 3,
        "registrations_open": True,
        "created_at": "2026-12-01T10:00:00Z",
        "updated_at": "2026-12-02T10:00:00Z",
    }
    item.update(overrides)
    return item


def device(
    name: str = "laptop", *, ref: str = DEVICE_REF, ipv4: str = "100.64.1.2", **overrides: Any
) -> dict[str, Any]:
    """A device as Private Networks answers it."""
    item: dict[str, Any] = {
        "ref": ref,
        "network_ref": NETWORK_REF,
        "given_name": name,
        "dns_name": f"{name}.corp-23456789.net.example",
        "host_name": name.upper(),
        "os": "linux",
        "client_version": "1.92.0",
        "owner": {"type": "user", "principal_id": "u-1", "handle": "ada", "display_label": "Ada"},
        "tags": [],
        "ipv4": ipv4,
        "ipv6": "fd7a:115c:a1e0:ab12::2",
        "created_at": "2026-12-01T10:00:00Z",
        "last_seen_at": "2026-12-03T10:00:00Z",
        "connected": False,
        "online": False,
        "viewer_is_owner": True,
        "key_expires_at": "2027-06-01T10:00:00Z",
        "key_expiry_disabled": False,
        "expired": False,
        "approved": True,
        "ephemeral": False,
        "state": "active",
        "version": 2,
        "registration_key_ref": None,
    }
    item.update(overrides)
    return item


def registration_key(*, ref: str = KEY_REF, **overrides: Any) -> dict[str, Any]:
    """A registration key as Private Networks answers it (never with its secret)."""
    item: dict[str, Any] = {
        "ref": ref,
        "network_ref": NETWORK_REF,
        "kind": "admin",
        "description": "ci runners",
        "reusable": True,
        "ephemeral": True,
        "pre_approved": False,
        "tags": ["tag:ci"],
        "uses": 3,
        "state": "active",
        "created_at": "2026-12-01T10:00:00Z",
        "expires_at": "2026-12-08T10:00:00Z",
        "last_used_at": None,
        "revoked_at": None,
    }
    item.update(overrides)
    return item


FAKE_CLIENT = """\
import json, os, stat, sys

arguments = sys.argv[1:]
sign_ins = json.loads(os.environ.get("FAKE_NET_SIGN_INS", "[]"))
moved = os.environ["FAKE_NET_LOG"] + ".current"
current = os.environ.get("FAKE_NET_CURRENT", "")
if os.path.exists(moved):
    with open(moved, encoding="utf-8") as handle:
        current = handle.read()
answers = {
    "status --json --peers=false": os.environ.get("FAKE_NET_STATUS"),
    "debug prefs": os.environ.get("FAKE_NET_PREFS"),
    "server list": os.environ.get("FAKE_NET_SERVERS"),
    "debug localapi /localapi/v0/profiles/": json.dumps(sign_ins) if sign_ins else None,
    "debug localapi /localapi/v0/profiles/current": json.dumps(
        next((item for item in sign_ins if item["ID"] == current), {"ID": ""})
    ),
}
if os.path.exists(moved):
    answers["status --json --peers=false"] = os.environ["FAKE_NET_STATUS_THERE"]
query = " ".join(arguments)
if query in answers:
    with open(os.environ["FAKE_NET_LOG"] + ".queries", "a", encoding="utf-8") as log:
        log.write(json.dumps(arguments) + "\\n")
    if answers[query] is None:
        print("failed to connect to the local Private Networks service", file=sys.stderr)
        sys.exit(1)
    print(answers[query])
    sys.exit(0)
record = {"arguments": arguments}
if arguments[0] == "switch" and "FAKE_NET_SWITCH_REFUSED" not in os.environ:
    with open(moved, "w", encoding="utf-8") as handle:
        handle.write(arguments[1])
for argument in arguments:
    if argument.startswith("--auth-key=file:"):
        path = argument.removeprefix("--auth-key=file:")
        record["key_file"] = path
        record["key_mode"] = stat.S_IMODE(os.stat(path).st_mode)
        with open(path, encoding="utf-8") as handle:
            record["key"] = handle.read()
with open(os.environ["FAKE_NET_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(record) + "\\n")


def answer(name):
    try:
        value = json.loads(os.environ.get(name, "{}"))
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def refusal():
    # cmd/tailscale/cli/up.go: checkForAccidentalSettingReverts and updatePrefs.
    default_server = "https://default.net.example"
    status = answer("FAKE_NET_STATUS_THERE" if os.path.exists(moved) else "FAKE_NET_STATUS")
    state, prefs = status.get("BackendState"), answer("FAKE_NET_PREFS")
    held = prefs.get("ControlURL")
    if not held:
        return None
    given, value_of = {}, None
    for argument in arguments[1:]:
        if argument == "--":
            break
        if argument.startswith("-"):
            name, separator, value = argument.lstrip("-").partition("=")
            given[name] = value
            value_of = None if separator else name
        elif value_of:
            given[value_of], value_of = argument, None
    server = given.get("login-server", default_server)
    for line in os.environ.get("FAKE_NET_SERVERS", "").splitlines():
        if line.split()[:1] == [server]:
            server = line.split()[1]
    changed = server.rstrip("/").lower() != held.rstrip("/").lower()
    bare = not given and state != "NeedsLogin"
    how_to_sign_in = {"auth-key", "login-server", "qr", "json", "timeout"}
    keeps = "FAKE_NET_KEEPS" in os.environ and not changed and set(given) <= how_to_sign_in
    if changed and state == "Running" and "force-reauth" not in given and not (
        bare and "FAKE_NET_KEEPS" in os.environ
    ):
        return "can't change --login-server without --force-reauth"
    if bare or keeps:
        return None
    settings = [
        ("accept-dns", prefs.get("CorpDNS", True), True, "=false"),
        ("accept-routes", prefs.get("RouteAll", False), False, ""),
        ("exit-node", prefs.get("ExitNodeIP", ""), "", None),
        ("hostname", prefs.get("Hostname", ""), "", None),
        ("login-server", held, default_server, None),
        ("ssh", prefs.get("RunSSH", False), False, ""),
    ]
    missing = [
        f"--{name}={value}" if shown is None else f"--{name}{shown}"
        for name, value, default, shown in settings
        if name not in given and value != default
    ]
    if not missing:
        return None
    command = " ".join(["rvs-net", *arguments, *missing])
    return (
        "Error: changing settings via 'rvs-net up' requires mentioning all\\n"
        "non-default flags. To proceed, either re-run your command with --reset or\\n"
        "use the command below to explicitly mention the current value of\\n"
        f"all non-default settings:\\n\\n\\t{command}\\n"
    )


refused = refusal() if arguments[:1] == ["up"] else None
if refused:
    print(refused, file=sys.stderr, flush=True)
    sys.exit(1)
print("rvs-net ran", flush=True)
sys.exit(int(os.environ.get("FAKE_NET_EXIT", "0")))
"""


class NetEnv:
    """`code_env` with `rvs net` commands and an optional fake ``rvs-net``."""

    def __init__(self, code_env: CodeEnv) -> None:
        self.code = code_env
        self.monkeypatch = code_env.monkeypatch
        self.tmp_path = code_env.tmp_path
        self.log = code_env.tmp_path / "rvs-net.log"

    def add(self, method: str, path: str, **kwargs: Any) -> None:
        self.code.add(method, path, **kwargs)

    def requests(self, method: str | None = None, path: str | None = None) -> list[Any]:
        return self.code.requests(method, path)

    def request_json(self, method: str, path: str) -> Any:
        return self.code.request_json(method, path)

    def write_json(self, method: str, path: str) -> Any:
        """The body of the last write to *path*, without its idempotency key, once checked."""
        body = self.request_json(method, path)
        assert IDEMPOTENCY_KEY.fullmatch(body.pop("idempotency_key")), body
        return body

    def idempotency_keys(self, method: str, path: str) -> list[str]:
        """The idempotency key of each write to *path*, in order."""
        return [
            json.loads(request.content)["idempotency_key"]
            for request in self.requests(method, path)
        ]

    def interactive(self, enabled: bool = True) -> None:
        self.code.interactive(enabled)

    def write_profile(self, **kwargs: Any) -> None:
        self.code.write_profile(**kwargs)

    def invoke(self, *args: str, input: str | None = None, root_json: bool = False) -> Any:
        from rvs.cli import app

        argv = ["--json"] if root_json else []
        result = runner.invoke(app, [*argv, "net", *args], input=input)
        output.set_json(False)
        return result

    def fake_client(self, exit_code: int = 0, *, keeps_settings: bool = False) -> Path:
        """Put a fake ``rvs-net`` first on ``PATH``; return its directory.

        *keeps_settings* makes it a release after 0.1.6 (see the module's text).
        """
        directory = self.tmp_path / "net-bin"
        directory.mkdir(exist_ok=True)
        program = directory / "rvs-net"
        program.write_text(f"#!{sys.executable}\n{FAKE_CLIENT}", encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        self.monkeypatch.setenv("PATH", f"{directory}{os.pathsep}/usr/bin{os.pathsep}/bin")
        self.monkeypatch.setenv("FAKE_NET_LOG", str(self.log))
        self.monkeypatch.setenv("FAKE_NET_EXIT", str(exit_code))
        if keeps_settings:
            self.monkeypatch.setenv("FAKE_NET_KEEPS", "1")
        return directory

    def daemon(self, status: Any = None, prefs: Any = None, servers: str | None = None) -> None:
        """What the fake ``rvs-net`` prints for ``status --json``, ``debug prefs``, ``server list``.

        An object is printed as JSON and a string as it is; ``None`` makes the
        query fail, as when the service is not running.
        """
        for name, answer in (
            ("FAKE_NET_STATUS", status),
            ("FAKE_NET_PREFS", prefs),
            ("FAKE_NET_SERVERS", servers),
        ):
            if answer is None:
                self.monkeypatch.delenv(name, raising=False)
            else:
                text = answer if isinstance(answer, str) else json.dumps(answer)
                self.monkeypatch.setenv(name, text)

    def sign_ins(
        self,
        *sign_ins: dict[str, Any],
        current: str,
        status_there: Any = None,
        switches: bool = True,
    ) -> None:
        """The sign-ins the fake ``rvs-net`` keeps, and the ID of the one it uses.

        After a ``switch``, its status is *status_there*; without *switches*, a
        ``switch`` changes nothing.
        """
        self.monkeypatch.setenv("FAKE_NET_SIGN_INS", json.dumps(sign_ins))
        self.monkeypatch.setenv("FAKE_NET_CURRENT", current)
        self.monkeypatch.setenv("FAKE_NET_STATUS_THERE", json.dumps(status_there))
        if not switches:
            self.monkeypatch.setenv("FAKE_NET_SWITCH_REFUSED", "1")

    def queries(self) -> list[list[str]]:
        """The read-only queries the fake ``rvs-net`` answered or refused, in order."""
        path = self.log.with_name(self.log.name + ".queries")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def no_client(self) -> None:
        empty = self.tmp_path / "empty-bin"
        empty.mkdir(exist_ok=True)
        self.monkeypatch.setenv("PATH", str(empty))

    def runs(self) -> list[dict[str, Any]]:
        """What the fake ``rvs-net`` recorded, one entry per run."""
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines()]

"""Shared harness for `rvs net` tests: Private Networks objects, a fake API, and a fake rvs-net.

Use the ``net_env`` fixture (from ``conftest.py``)::

    def test_list(net_env):
        net_env.add("GET", "/v0/net/networks", params={"limit": 100}, json=page([network()]))
        result = net_env.invoke("list", "--json")
        assert json.loads(result.stdout) == [network()]

It is ``code_env``'s isolated profile and fake API (a real
:class:`rvs.client.ApiClient` behind ``httpx2_mock``). ``fake_client`` puts an
``rvs-net`` on ``PATH`` that logs its arguments, the registration key it was
given and that file's mode, then exits with the given status. Its device is new
until ``signed_in`` (one network) or ``sign_ins`` (several, which ``switch``
moves between) says otherwise.

It refuses what the real one refuses: a registration key for another network
while the device has a sign-in, options that leave out a setting other than the
default, another control server while the device is connected, any change by a
user who may not manage it (``client(operator=False)``), and everything while
its service is down (``client(running=False)``).
"""

import json
import os
import re
import stat
import sys
from typing import Any

from code_support import API_URL, ORG_REF, PERSONAL_REF, CodeEnv, error, page, runner
from rvs import output


NETWORK_REF = "nw_23456789"
OTHER_NETWORK_REF = "nw_3456789a"
DEVICE_REF = "nd_abcdefgh2345"
OTHER_DEVICE_REF = "nd_bcdefghi2345"
KEY_REF = "nk_k2m3n4p5"
NAMESPACE_REF = "in_abcdefgh"
# The control server, and the DNS domain of `network()`.
CONTROL = "https://control.net.example"
CORP_DOMAIN = "corp-23456789.net.example"
# Made up: the registration key prefix and the 34 characters of its alphabet.
SECRET_PREFIX = "rvs-net-key-"
SECRET = SECRET_PREFIX + "0123456789abcdefghijkmnpqrstuvwxyz"
# Private Networks' grammar of a write's idempotency key.
IDEMPOTENCY_KEY = re.compile(r"[A-Za-z0-9._:-]{16,128}")

__all__ = [
    "API_URL",
    "CONTROL",
    "CORP_DOMAIN",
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
    "client_sign_in",
    "client_status",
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
        "revision": 3,
        "snapshot_revision": 7,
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
        "revision": 2,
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


def client_status(state: str = "Running", domain: str | None = CORP_DOMAIN, **fields: Any) -> Any:
    """``rvs-net status --json --peers=false`` of a device signed in to *domain*."""
    answer = {
        "Version": "0.1.8",
        "BackendState": state,
        "HaveNodeKey": True,
        "Self": {"ID": DEVICE_REF, "KeyExpiry": "2999-01-01T00:00:00.123456789Z"},
        "Health": [],
    }
    if domain is not None:
        # The client leaves it out while it has not reached the control server.
        answer["CurrentTailnet"] = {"Name": domain, "MagicDNSSuffix": domain}
    return {**answer, **fields}


def client_sign_in(ref: str, domain: str, control: str = CONTROL) -> dict[str, Any]:
    """A sign-in as the client's service lists it."""
    return {
        "ID": ref,
        "Name": "ada",
        "ControlURL": control,
        "NetworkProfile": {"DomainName": domain, "MagicDNSName": domain, "DisplayName": domain},
        "NodeID": DEVICE_REF,
    }


FAKE_CLIENT = """\
import json, os, stat, sys

arguments = sys.argv[1:]
with open(os.environ["FAKE_NET"], encoding="utf-8") as handle:
    fake = json.load(handle)


def log(name, entry):
    with open(os.environ["FAKE_NET"] + name, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry) + "\\n")


def move(ref):
    fake["current"] = ref
    fake["status"], fake["status_there"] = fake["status_there"], fake["status"]
    with open(os.environ["FAKE_NET"], "w", encoding="utf-8") as handle:
        json.dump(fake, handle)


def fail(message):
    print(message, file=sys.stderr, flush=True)
    sys.exit(1)


empty = {"ID": "", "ControlURL": "", "NetworkProfile": {"DomainName": ""}}
current = next((item for item in fake["sign_ins"] if item["ID"] == fake["current"]), empty)
queries = {
    "status --json --peers=false": fake["status"],
    "debug localapi /localapi/v0/profiles/": fake["sign_ins"],
    "debug localapi /localapi/v0/profiles/current": current,
    "server list": fake["servers"],
}
query = " ".join(arguments)
if query in queries:
    log(".queries", arguments)
    if not fake["running"]:
        fail("failed to connect to rvs-netd; is it running?")
    if "profiles" in query and not fake["operator"]:
        print("profiles access denied")
        fail("# Response status 403 Forbidden\\n403 Forbidden")
    answer = queries[query]
    print(answer if isinstance(answer, str) else json.dumps(answer))
    sys.exit(0)
record = {"arguments": arguments}
for argument in arguments:
    if argument.startswith("--auth-key=file:"):
        path = argument.removeprefix("--auth-key=file:")
        record["key_file"] = path
        record["key_mode"] = stat.S_IMODE(os.stat(path).st_mode)
        with open(path, encoding="utf-8") as handle:
            record["key"] = handle.read()
log(".runs", record)
if arguments[0] in {"up", "login", "switch"} and not (fake["running"] and fake["operator"]):
    fail("Access denied: prefs write access denied")
if arguments[0] == "switch" and arguments[1] in [item["ID"] for item in fake["sign_ins"]]:
    if fake["switches"]:
        move(arguments[1])
    sys.exit(0)


def refusal():
    # cmd/tailscale/cli/up.go: checkForAccidentalSettingReverts and updatePrefs.
    default_server = "https://default.net.example"
    state, prefs = fake["status"]["BackendState"], fake["prefs"]
    held = current["ControlURL"]
    if not held:
        return None
    network = current["NetworkProfile"]["DomainName"]
    if "key" in record and "--force-reauth" not in arguments and network != fake["key_network"]:
        return "backend error: This node key belongs to another device."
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
    for line in fake["servers"].splitlines():
        if line.split()[:1] == [server]:
            server = line.split()[1]
    changed = server.rstrip("/").lower() != held.rstrip("/").lower()
    bare = not given and state != "NeedsLogin"
    how_to_sign_in = {"auth-key", "login-server", "qr", "json", "timeout"}
    keeps = not changed and set(given) <= how_to_sign_in
    if changed and state == "Running" and "force-reauth" not in given and not bare:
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


refused = refusal() if arguments[0] == "up" else None
if refused:
    fail(refused)
if "key" in record and fake["joins"]:
    fake["sign_ins"].append(fake["joins"])
    move(fake["joins"]["ID"])
elif arguments[0] == "login":
    # The device leaves its network before it signs in to the other one.
    move("")
print("rvs-net ran", flush=True)
sys.exit(fake["exit"])
"""


class NetEnv:
    """`code_env` with `rvs net` commands and an optional fake ``rvs-net``."""

    def __init__(self, code_env: CodeEnv) -> None:
        self.code = code_env
        self.monkeypatch = code_env.monkeypatch
        self.tmp_path = code_env.tmp_path
        self.fake = code_env.tmp_path / "rvs-net.json"
        self._client: dict[str, Any] = {}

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

    def fake_client(self, exit_code: int = 0) -> None:
        """Put a fake ``rvs-net`` first on ``PATH``, on a device that is in no network."""
        directory = self.tmp_path / "net-bin"
        directory.mkdir(exist_ok=True)
        program = directory / "rvs-net"
        program.write_text(f"#!{sys.executable}\n{FAKE_CLIENT}", encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        self.monkeypatch.setenv("PATH", f"{directory}{os.pathsep}/usr/bin{os.pathsep}/bin")
        self.monkeypatch.setenv("FAKE_NET", str(self.fake))
        self._client = {
            "running": True,
            "operator": True,
            "exit": exit_code,
            "status": {"BackendState": "NeedsLogin", "HaveNodeKey": False},
            "status_there": {"BackendState": "NeedsLogin", "HaveNodeKey": False},
            "sign_ins": [],
            "current": "",
            "prefs": {},
            "servers": "",
            # The sign-in a registration key adds: with one, the device registered.
            "joins": None,
            "switches": True,
            "key_network": CORP_DOMAIN,
        }
        self.client()

    def client(self, **changes: Any) -> None:
        """Change how the fake ``rvs-net`` answers (see ``fake_client`` for the names)."""
        assert changes.keys() <= self._client.keys()
        self._client |= changes
        self.fake.write_text(json.dumps(self._client), encoding="utf-8")

    def signed_in(self, status: Any = None, *, control: str = CONTROL, **prefs: Any) -> None:
        """A fake ``rvs-net`` whose device is signed in to the network of *status*.

        *prefs* are the device's settings, by their names in ``rvs-net debug prefs``.
        """
        status = client_status() if status is None else status
        domain = status.get("CurrentTailnet", {}).get("Name", CORP_DOMAIN)
        self.fake_client()
        self.client(
            status=status,
            sign_ins=[client_sign_in("3c4d", domain, control)],
            current="3c4d",
            prefs=prefs,
        )

    def sign_ins(self, *sign_ins: dict[str, Any], current: str, there: Any = None) -> None:
        """The sign-ins the fake ``rvs-net`` keeps, and the ID of the one it uses.

        *there* is its status in another one, once the device moved there.
        """
        self.client(sign_ins=sign_ins, current=current, status_there=there or client_status())

    def queries(self) -> list[list[str]]:
        """The read-only queries the fake ``rvs-net`` answered or refused, in order."""
        return self._logged(".queries")

    def no_client(self) -> None:
        empty = self.tmp_path / "empty-bin"
        empty.mkdir(exist_ok=True)
        self.monkeypatch.setenv("PATH", str(empty))

    def runs(self) -> list[dict[str, Any]]:
        """What the fake ``rvs-net`` recorded, one entry per run."""
        return self._logged(".runs")

    def _logged(self, name: str) -> list[Any]:
        path = self.fake.with_name(self.fake.name + name)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

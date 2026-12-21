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
two read-only queries of ``rvs net up`` (``status --json --peers=false`` and
``debug prefs``) with what ``daemon`` set, logged apart in ``queries``; without
an answer, it fails as when its service is not running.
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
        "settings": {"device_approval": True, "key_expiry_days": 180},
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
query = {"status --json --peers=false": "FAKE_NET_STATUS", "debug prefs": "FAKE_NET_PREFS"}.get(
    " ".join(arguments)
)
if query is not None:
    with open(os.environ["FAKE_NET_LOG"] + ".queries", "a", encoding="utf-8") as log:
        log.write(json.dumps(arguments) + "\\n")
    if query not in os.environ:
        print("failed to connect to the local Private Networks service", file=sys.stderr)
        sys.exit(1)
    print(os.environ[query])
    sys.exit(0)
record = {"arguments": arguments}
for argument in arguments:
    if argument.startswith("--auth-key=file:"):
        path = argument.removeprefix("--auth-key=file:")
        record["key_file"] = path
        record["key_mode"] = stat.S_IMODE(os.stat(path).st_mode)
        with open(path, encoding="utf-8") as handle:
            record["key"] = handle.read()
with open(os.environ["FAKE_NET_LOG"], "a", encoding="utf-8") as log:
    log.write(json.dumps(record) + "\\n")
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

    def fake_client(self, exit_code: int = 0) -> Path:
        """Put a fake ``rvs-net`` first on ``PATH``; return its directory."""
        directory = self.tmp_path / "net-bin"
        directory.mkdir(exist_ok=True)
        program = directory / "rvs-net"
        program.write_text(f"#!{sys.executable}\n{FAKE_CLIENT}", encoding="utf-8")
        program.chmod(program.stat().st_mode | stat.S_IXUSR)
        self.monkeypatch.setenv("PATH", f"{directory}{os.pathsep}/usr/bin{os.pathsep}/bin")
        self.monkeypatch.setenv("FAKE_NET_LOG", str(self.log))
        self.monkeypatch.setenv("FAKE_NET_EXIT", str(exit_code))
        return directory

    def daemon(self, status: Any = None, prefs: Any = None) -> None:
        """What the fake ``rvs-net`` prints for ``status --json`` and ``debug prefs``.

        An object is printed as JSON and a string as it is; ``None`` makes the
        query fail, as when the service is not running.
        """
        for name, answer in (("FAKE_NET_STATUS", status), ("FAKE_NET_PREFS", prefs)):
            if answer is None:
                self.monkeypatch.delenv(name, raising=False)
            else:
                text = answer if isinstance(answer, str) else json.dumps(answer)
                self.monkeypatch.setenv(name, text)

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

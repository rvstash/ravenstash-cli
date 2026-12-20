"""`rvs mesh up` and the commands that run `rvs-mesh`, with a fake `rvs-mesh`."""

import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mesh_support import NETWORK_REF, OTHER_NETWORK_REF, SECRET, error, network, page
from rvs import identity
from rvs.mesh import client_program
from rvs.mesh.commands import command_names, split_up_arguments


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs and signals")
ROOT = Path(__file__).resolve().parents[1]
NETWORKS = "/v0/mesh/networks"
MINT = f"{NETWORKS}/{NETWORK_REF}/registration-keys/mint"
MINTED_KEY = f"{NETWORKS}/{NETWORK_REF}/registration-keys/mk_k2m3n4p5"
FORWARDED = ["down", "status", "ping", "netcheck", "ip", "logout"]


CONTROL = "https://control.mesh.example"


def _minted(**fields) -> dict:
    return {"key": {"ref": "mk_k2m3n4p5", "kind": "minted"}, "secret": SECRET, **fields}


# ── Arguments ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("arguments", "own", "rest"),
    [
        ([], [], []),
        (["--hostname", "box", "--ssh"], [], ["--hostname", "box", "--ssh"]),
        (
            ["--ssh", "--network", "corp", "--hostname=box", "--ephemeral"],
            ["--network", "corp", "--ephemeral"],
            ["--ssh", "--hostname=box"],
        ),
        (["--network=corp", "--profile", "work"], ["--network=corp", "--profile", "work"], []),
        (["--account", "org:acme", "--qr"], ["--account", "org:acme"], ["--qr"]),
        (["--help"], ["--help"], []),
        (["--ssh", "--", "--network", "x"], [], ["--ssh", "--", "--network", "x"]),
        # A value left out reaches the option parser, which refuses it.
        (["--network"], ["--network"], []),
    ],
)
def test_up_splits_its_own_options_from_rvs_mesh_up(arguments, own, rest) -> None:
    assert split_up_arguments(arguments) == (own, rest)


@pytest.mark.parametrize(
    "arguments",
    [["--auth-key", "x"], ["--auth-key=file:/k"], ["-auth-key=x"], ["--authkey", "x"]],
)
def test_a_key_of_ones_own_is_noticed(arguments) -> None:
    assert client_program.passes_a_key(["--ssh", *arguments])
    assert not client_program.passes_a_key(["--ssh", "--", *arguments])


@pytest.mark.parametrize(
    "arguments",
    [["--login-server", "https://x"], ["--login-server=https://x"], ["-login-server=x"]],
)
def test_a_login_server_of_ones_own_is_noticed(arguments) -> None:
    assert client_program.passes_a_login_server(["--ssh", *arguments])
    assert not client_program.passes_a_login_server(["--ssh", "--", *arguments])
    assert not client_program.passes_a_login_server(["--ssh"])


def test_the_group_lists_every_command(mesh_env) -> None:
    result = mesh_env.invoke("--help")

    assert result.exit_code == 0
    for name in command_names():
        assert f" {name} " in result.stdout


# ── rvs mesh up ──────────────────────────────────────────────────────────────


@POSIX
def test_up_runs_rvs_mesh_up_with_a_minted_key_in_a_private_file(mesh_env) -> None:
    mesh_env.fake_client()
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--hostname", "box", "--ssh")

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", MINT) == {"ephemeral": False}
    (run,) = mesh_env.runs()
    key_argument = f"--auth-key=file:{run['key_file']}"
    assert run["arguments"] == [
        "up",
        key_argument,
        f"--login-server={CONTROL}",
        "--hostname",
        "box",
        "--ssh",
    ]
    assert run["key"] == SECRET
    assert run["key_mode"] == 0o600
    # Removed once rvs-mesh ended; the key never reached a command line or rvs's output.
    assert not Path(run["key_file"]).exists()
    assert not Path(run["key_file"]).parent.exists()
    assert SECRET not in " ".join(run["arguments"])
    assert SECRET not in result.output
    assert f"Joining Mesh network corp ({NETWORK_REF})" in result.stderr
    # The key joined the device: nothing to revoke.
    assert not mesh_env.requests("DELETE")


@POSIX
def test_up_takes_a_network_reference_without_a_lookup(mesh_env) -> None:
    mesh_env.fake_client()
    mint = f"{NETWORKS}/{OTHER_NETWORK_REF}/registration-keys/mint"
    mesh_env.add("POST", mint, status=201, json=_minted())

    result = mesh_env.invoke("up", "--network", OTHER_NETWORK_REF, "--ephemeral")

    assert result.exit_code == 0, result.output
    assert mesh_env.write_json("POST", mint) == {"ephemeral": True}
    assert not mesh_env.requests("GET")
    assert mesh_env.runs()[0]["arguments"][2:] == []


@POSIX
def test_up_keeps_a_login_server_of_ones_own(mesh_env) -> None:
    mesh_env.fake_client()
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF, "--login-server", "https://mine")

    assert result.exit_code == 0, result.output
    assert mesh_env.runs()[0]["arguments"][2:] == ["--login-server", "https://mine"]


@POSIX
@pytest.mark.parametrize("value", ["javascript:alert(1)", "https://x/path", "", 7])
def test_up_refuses_an_odd_control_server(mesh_env, value) -> None:
    mesh_env.fake_client()
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=value))
    mesh_env.add("DELETE", MINTED_KEY, status=204)

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert not mesh_env.runs()
    # rvs-mesh up never ran, so the minted key is revoked.
    assert len(mesh_env.requests("DELETE", MINTED_KEY)) == 1


@POSIX
def test_up_ends_with_rvs_mesh_status_and_still_removes_the_key(mesh_env) -> None:
    mesh_env.fake_client(exit_code=5)
    mesh_env.add("POST", MINT, status=201, json=_minted())
    mesh_env.add("DELETE", MINTED_KEY, status=204)

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 5
    (run,) = mesh_env.runs()
    assert not Path(run["key_file"]).exists()
    # A failed rvs-mesh up revokes the one-use key it was given.
    assert len(mesh_env.requests("DELETE", MINTED_KEY)) == 1
    assert "could not be revoked" not in result.stderr


@POSIX
def test_a_failed_revoke_is_only_noted(mesh_env) -> None:
    mesh_env.fake_client(exit_code=5)
    mesh_env.add("POST", MINT, status=201, json=_minted())
    mesh_env.add(
        "DELETE",
        MINTED_KEY,
        status=403,
        json=error("AdminRequired", "Only a Mesh Admin of this network can make this change."),
    )

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    # rvs-mesh's status stays the command's, with one short note about the key.
    assert result.exit_code == 5
    assert "The one-use registration key mk_k2m3n4p5 could not be revoked" in result.stderr
    assert "Mesh Admin" not in result.stderr


@POSIX
def test_up_interrupted_by_a_signal_revokes_the_key(mesh_env, monkeypatch) -> None:
    from rvs import subprocesses

    mesh_env.fake_client()
    mesh_env.add("POST", MINT, status=201, json=_minted())
    mesh_env.add("DELETE", MINTED_KEY, status=204)
    monkeypatch.setattr(
        client_program,
        "spawn_and_wait",
        lambda *_args: subprocesses.ChildStatus(signal=signal.SIGINT),
    )

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 128 + signal.SIGINT
    assert len(mesh_env.requests("DELETE", MINTED_KEY)) == 1


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("linux", "sudo systemctl enable --now rvs-meshd"),
        ("win32", r"%LOCALAPPDATA%\Ravenstash\Mesh"),
        ("darwin", "not available for macOS yet"),
    ],
)
def test_a_missing_client_hint_fits_the_operating_system(platform, expected, monkeypatch) -> None:
    from rvs.mesh import install_trust

    for name, empty in (
        ("OPENPGP_FINGERPRINTS", frozenset()),
        ("APK_KEY_SHA256", frozenset()),
        ("RELEASE_ROOT_KEYS", ""),
    ):
        monkeypatch.setattr(install_trust, name, empty)

    hint = client_program.install_hint(platform)

    assert expected in hint
    # Until this build pins the Mesh keys, `mesh install` cannot work anywhere.
    assert "mesh install" not in hint


def test_a_missing_client_points_to_the_installer_once_keys_are_pinned(monkeypatch) -> None:
    from rvs.mesh import install_trust

    monkeypatch.setattr(install_trust, "OPENPGP_FINGERPRINTS", frozenset({"A" * 40}))

    assert f"`{identity.COMMAND} mesh install`" in client_program.install_hint("linux")
    assert "mesh install" not in client_program.install_hint("win32")


def test_up_without_rvs_mesh_mints_nothing(mesh_env) -> None:
    mesh_env.no_client()

    result = mesh_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "MeshClientNotFound"
    # The hint for this operating system: macOS has no client yet.
    assert envelope["hint"] == client_program.install_hint()
    assert not mesh_env.requests()


def test_up_refuses_a_key_of_ones_own(mesh_env) -> None:
    mesh_env.fake_client()

    result = mesh_env.invoke("up", "--auth-key=tskey-own")

    assert result.exit_code == 2
    assert "rvs-mesh up --auth-key" in result.stderr
    assert not mesh_env.requests()
    assert not mesh_env.runs()


@POSIX
def test_up_without_beta_access_starts_nothing(mesh_env) -> None:
    mesh_env.fake_client()
    mesh_env.add(
        "POST",
        MINT,
        status=403,
        json=error(
            "MeshBetaAccessRequired",
            "Mesh is not turned on for this account. Contact support@ravenstash.com.",
            {"capability": "mesh.beta_access", "reason": "mesh_beta_access_required"},
        ),
    )

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "Mesh is not turned on for this account" in result.stderr
    assert not mesh_env.runs()


def test_up_help_is_rvs_help(mesh_env) -> None:
    result = mesh_env.invoke("up", "--help")

    assert result.exit_code == 0
    assert "one-use registration key" in result.stdout
    assert not mesh_env.requests()


# ── rvs mesh up on a device that is signed in already ───────────────────────

META = "/v0/mesh/meta"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
DOMAIN = network()["dns_domain"]
QUERIES = [list(client_program.STATUS_QUERY), list(client_program.PREFS_QUERY)]


def _status(state: str = "Running", domain: str = DOMAIN, **fields) -> dict:
    """``rvs-mesh status --json --peers=false`` of a device signed in to *domain*."""
    answer = {
        "Version": "1.106.7",
        "BackendState": state,
        "HaveNodeKey": True,
        "TailscaleIPs": ["100.112.0.9"],
        "Self": {
            "ID": "n1",
            "DNSName": f"box.{domain}.",
            "KeyExpiry": "2999-01-01T00:00:00.123456789Z",
        },
        "CurrentTailnet": {"Name": domain, "MagicDNSSuffix": domain, "MagicDNSEnabled": True},
        "Health": [],
    }
    answer.update(fields)
    return answer


def _prefs(control: str = CONTROL, **fields) -> dict:
    """``rvs-mesh debug prefs`` of a device signed in to *control*."""
    return {"ControlURL": control, "WantRunning": True, "LoggedOut": False, **fields}


def _meta(control: object = CONTROL) -> dict:
    return {"features": [], "limits": {}, "control_url": control}


def _signed_in(mesh_env, status=None, prefs=None) -> None:
    mesh_env.fake_client()
    mesh_env.daemon(_status() if status is None else status, _prefs() if prefs is None else prefs)


@POSIX
def test_up_on_a_device_signed_in_to_the_network_mints_no_key(mesh_env) -> None:
    _signed_in(mesh_env)
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    mesh_env.add("GET", META, json=_meta())

    result = mesh_env.invoke("up", "--hostname", "box", "--ssh")

    assert result.exit_code == 0, result.output
    assert mesh_env.queries() == QUERIES
    # rvs-mesh up runs without a key, and keeps the control server it has.
    assert mesh_env.runs() == [
        {"arguments": ["up", f"--login-server={CONTROL}", "--hostname", "box", "--ssh"]}
    ]
    assert not mesh_env.requests("POST")
    assert not mesh_env.requests("DELETE")
    assert f"signed in to Mesh network corp ({NETWORK_REF}) already" in result.stderr
    assert "Pass --force-reauth to register it again." in result.stderr
    assert "one-use registration key" not in result.stderr


@POSIX
def test_up_without_network_picks_the_network_the_device_is_signed_in_to(mesh_env) -> None:
    # Two networks and no terminal: the one this device is signed in to is the default.
    _signed_in(mesh_env)
    other = network("lab", ref=OTHER_NETWORK_REF)
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([other, network()]))
    mesh_env.add("GET", META, json=_meta())

    result = mesh_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert mesh_env.runs() == [{"arguments": ["up", f"--login-server={CONTROL}"]}]
    assert f"signed in to Mesh network corp ({NETWORK_REF}) already" in result.stderr
    assert not mesh_env.requests("POST")


@POSIX
def test_up_without_network_still_asks_when_the_device_is_in_none_of_them(mesh_env) -> None:
    _signed_in(mesh_env, status=_status(domain="elsewhere.mesh.example"))
    other = network("lab", ref=OTHER_NETWORK_REF)
    mesh_env.add("GET", NETWORKS, params={"limit": 100}, json=page([other, network()]))

    result = mesh_env.invoke("up")

    assert result.exit_code == 2
    assert "Several Mesh networks match" in result.stderr
    assert not mesh_env.requests("POST")
    assert mesh_env.runs() == []


@POSIX
@pytest.mark.parametrize("state", ["Running", "Starting", "Stopped"])
def test_up_reads_the_network_of_a_reference_to_compare_it(mesh_env, state) -> None:
    _signed_in(mesh_env, status=_status(state))
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("GET", META, json=_meta())

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert mesh_env.runs() == [{"arguments": ["up", f"--login-server={CONTROL}"]}]
    assert not mesh_env.requests("POST")


@POSIX
def test_up_keeps_the_control_server_as_the_device_holds_it(mesh_env) -> None:
    # Another spelling of the same origin: rvs-mesh up must not see a new server.
    _signed_in(mesh_env, prefs=_prefs("HTTPS://Control.Mesh.Example/"))
    mesh_env.add("GET", NETWORK, json=network(dns_domain=DOMAIN.upper() + "."))
    mesh_env.add("GET", META, json=_meta())

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert mesh_env.runs() == [
        {"arguments": ["up", "--login-server=HTTPS://Control.Mesh.Example/"]}
    ]


@POSIX
@pytest.mark.parametrize(
    "given",
    [["--login-server", CONTROL], [f"--login-server={CONTROL}"], ["-login-server", CONTROL]],
)
def test_up_compares_a_login_server_of_ones_own_without_asking_mesh(mesh_env, given) -> None:
    _signed_in(mesh_env)
    mesh_env.add("GET", NETWORK, json=network())

    result = mesh_env.invoke("up", "--network", NETWORK_REF, *given)

    assert result.exit_code == 0, result.output
    assert mesh_env.runs() == [{"arguments": ["up", *given]}]
    assert not mesh_env.requests("GET", META)
    assert not mesh_env.requests("POST")


@POSIX
def test_a_signed_in_up_that_fails_ends_like_rvs_mesh_with_nothing_to_revoke(mesh_env) -> None:
    _signed_in(mesh_env)
    mesh_env.monkeypatch.setenv("FAKE_MESH_EXIT", "4")
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("GET", META, json=_meta())

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 4
    assert not mesh_env.requests("POST")
    assert not mesh_env.requests("DELETE")


def _assert_minted(mesh_env, result, *, queries=QUERIES) -> None:
    """``up`` minted a key and gave it to rvs-mesh up, as for a device not signed in."""
    assert result.exit_code == 0, result.output
    assert mesh_env.queries() == queries
    assert len(mesh_env.requests("POST", MINT)) == 1
    (run,) = mesh_env.runs()
    assert run["key"] == SECRET
    assert "with a one-use registration key" in result.stderr
    assert "already" not in result.stderr


@POSIX
@pytest.mark.parametrize("state", ["NeedsLogin", "NoState", "NeedsMachineAuth", "Unknown", 3])
def test_up_mints_a_key_for_a_device_that_needs_a_login(mesh_env, state) -> None:
    _signed_in(mesh_env, status=_status(state))
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    # The state alone decides: no network or control server lookup.
    _assert_minted(mesh_env, result, queries=QUERIES[:1])
    assert not mesh_env.requests("GET")


@POSIX
@pytest.mark.parametrize(
    "status",
    [
        pytest.param(_status(HaveNodeKey=False), id="no-node-key"),
        pytest.param(_status(Self={"Expired": True}), id="expired"),
        pytest.param(_status(Self={"KeyExpiry": "2001-01-01T00:00:00Z"}), id="key-expired"),
        pytest.param(_status(Self={"KeyExpiry": "soon"}), id="unreadable-expiry"),
        pytest.param(_status(Self={"KeyExpiry": "2999-01-01T00:00:00"}), id="expiry-without-zone"),
        pytest.param(_status(Self={"KeyExpiry": 7}), id="odd-expiry"),
        pytest.param(_status(CurrentTailnet=None), id="no-network"),
        pytest.param(_status(CurrentTailnet={"Name": ""}), id="empty-network"),
    ],
)
def test_up_mints_a_key_when_the_status_shows_no_usable_sign_in(mesh_env, status) -> None:
    _signed_in(mesh_env, status=status)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result, queries=QUERIES[:1])


@POSIX
@pytest.mark.parametrize(
    "status",
    [
        pytest.param("", id="empty"),
        pytest.param("not json", id="not-json"),
        pytest.param([], id="not-an-object"),
        pytest.param({}, id="no-fields"),
        pytest.param({k: v for k, v in _status().items() if k != "HaveNodeKey"}, id="no-node-key"),
        pytest.param({k: v for k, v in _status().items() if k != "Self"}, id="no-self"),
    ],
)
def test_up_mints_a_key_when_the_status_cannot_tell(mesh_env, status) -> None:
    _signed_in(mesh_env, status=status)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result, queries=QUERIES[:1])


@POSIX
@pytest.mark.parametrize(
    "prefs",
    [
        pytest.param(_prefs(LoggedOut=True), id="logged-out"),
        pytest.param({"ControlURL": CONTROL}, id="no-logged-out"),
        pytest.param(_prefs(""), id="empty-control"),
        pytest.param(_prefs(None), id="no-control"),
        pytest.param("[]", id="not-an-object"),
    ],
)
def test_up_mints_a_key_when_the_preferences_show_no_usable_sign_in(mesh_env, prefs) -> None:
    _signed_in(mesh_env, prefs=prefs)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result)
    assert not mesh_env.requests("GET", META)


@POSIX
def test_up_mints_a_key_when_the_preferences_cannot_be_read(mesh_env) -> None:
    mesh_env.fake_client()
    mesh_env.daemon(_status(), None)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result)


@POSIX
def test_up_on_a_device_in_another_network_stops_before_minting(mesh_env) -> None:
    # rvs-mesh up would keep that sign-in and leave a new key unused.
    _signed_in(mesh_env, status=_status(domain="lab-3456789a.mesh.example"))
    mesh_env.add("GET", NETWORK, json=network())

    result = mesh_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 2
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "MeshSignedInElsewhere"
    assert "lab-3456789a.mesh.example" in envelope["message"]
    assert envelope["hint"] == f"Pass --force-reauth to move it to corp ({NETWORK_REF})."
    assert not mesh_env.requests("POST")
    assert not mesh_env.requests("GET", META)
    assert mesh_env.runs() == []


@POSIX
def test_up_mints_a_key_for_a_network_without_a_dns_domain(mesh_env) -> None:
    _signed_in(mesh_env)
    answer = network()
    del answer["dns_domain"]
    mesh_env.add("GET", NETWORK, json=answer)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result)


@POSIX
def test_up_mints_a_key_for_another_control_server(mesh_env) -> None:
    _signed_in(mesh_env, prefs=_prefs("https://elsewhere.example"))
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("GET", META, json=_meta())
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result)
    assert mesh_env.runs()[0]["arguments"][2:] == [f"--login-server={CONTROL}"]


@POSIX
def test_up_mints_a_key_for_a_login_server_of_ones_own_that_differs(mesh_env) -> None:
    _signed_in(mesh_env)
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF, "--login-server=https://mine")

    _assert_minted(mesh_env, result)
    assert not mesh_env.requests("GET", META)
    assert mesh_env.runs()[0]["arguments"][2:] == ["--login-server=https://mine"]


@POSIX
@pytest.mark.parametrize(
    "meta",
    [
        pytest.param({"status": 404, "json": error("NotFound", "Not found.")}, id="not-found"),
        pytest.param({"json": _meta("https://x/path")}, id="odd-control"),
        pytest.param({"json": _meta(None)}, id="no-control"),
        pytest.param({"json": ["https://control.mesh.example"]}, id="not-an-object"),
    ],
)
def test_up_mints_a_key_when_mesh_does_not_name_its_control_server(mesh_env, meta) -> None:
    _signed_in(mesh_env)
    mesh_env.add("GET", NETWORK, json=network())
    mesh_env.add("GET", META, **meta)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(mesh_env, result)


@POSIX
@pytest.mark.parametrize(
    "arguments",
    [["--force-reauth"], ["-force-reauth"], ["--force-reauth=true"], ["--ephemeral"]],
)
def test_up_always_mints_a_key_when_asked_to_register_again(mesh_env, arguments) -> None:
    _signed_in(mesh_env)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = mesh_env.invoke("up", "--network", NETWORK_REF, *arguments)

    # Without asking the Mesh service anything.
    _assert_minted(mesh_env, result, queries=[])
    assert not mesh_env.requests("GET")


@POSIX
def test_up_without_its_service_mints_a_key_as_before(mesh_env) -> None:
    # rvs-mesh status fails while rvs-meshd is not running: rvs-mesh up says so
    # itself, and the key it was given is revoked.
    mesh_env.fake_client(exit_code=1)
    mesh_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    mesh_env.add("DELETE", MINTED_KEY, status=204)

    result = mesh_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert mesh_env.queries() == QUERIES[:1]
    assert len(mesh_env.requests("POST", MINT)) == 1
    assert len(mesh_env.requests("DELETE", MINTED_KEY)) == 1


@pytest.mark.parametrize(
    ("arguments", "forced"),
    [
        ([], False),
        (["--force-reauth"], True),
        (["-force-reauth"], True),
        (["--force-reauth=1"], True),
        (["--force-reauth=false"], False),
        (["--force-reauth=0"], False),
        (["--force-reauth", "--force-reauth=f"], False),
        (["--force-reauth=false", "--force-reauth"], True),
        (["--", "--force-reauth"], False),
        (["--force-reauthx"], False),
    ],
)
def test_force_reauth_is_read_as_rvs_mesh_reads_it(arguments, forced) -> None:
    assert client_program.forces_reauth(["--ssh", *arguments]) is forced


@pytest.mark.parametrize(
    ("arguments", "server"),
    [
        ([], None),
        (["--login-server", "https://a"], "https://a"),
        (["--login-server=https://a"], "https://a"),
        (["-login-server", "https://a", "--login-server=https://b"], "https://b"),
        (["--login-server"], None),
        (["--", "--login-server=https://a"], None),
    ],
)
def test_a_login_server_of_ones_own_is_read(arguments, server) -> None:
    assert client_program.given_login_server(["--ssh", *arguments]) == server


def test_a_query_that_cannot_start_reads_as_no_sign_in(tmp_path) -> None:
    assert client_program.current_sign_in(str(tmp_path / "missing")) is None


def test_a_query_that_hangs_reads_as_no_sign_in(monkeypatch) -> None:
    def hang(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("rvs-mesh", 15)

    monkeypatch.setattr(client_program.subprocess, "run", hang)

    assert client_program.current_sign_in("rvs-mesh") is None


def test_a_key_expiry_is_compared_with_now(monkeypatch) -> None:
    answers = {
        client_program.STATUS_QUERY: _status(Self={"KeyExpiry": "2027-01-01T00:00:00+07:00"}),
        client_program.PREFS_QUERY: _prefs(),
    }
    monkeypatch.setattr(client_program, "_query", lambda _program, query: answers[query])

    before = datetime(2026, 12, 31, 16, 59, tzinfo=UTC)
    after = datetime(2026, 12, 31, 17, 0, tzinfo=UTC)
    assert client_program.current_sign_in("rvs-mesh", now=before) == client_program.SignIn(
        domain=DOMAIN, control_url=CONTROL
    )
    assert client_program.current_sign_in("rvs-mesh", now=after) is None


def test_a_key_that_never_expires_stays_usable(monkeypatch) -> None:
    # A tagged device's key has no expiry: the status leaves KeyExpiry out.
    answers = {
        client_program.STATUS_QUERY: _status(Self={"ID": "n1", "DNSName": f"ci.{DOMAIN}."}),
        client_program.PREFS_QUERY: _prefs(),
    }
    monkeypatch.setattr(client_program, "_query", lambda _program, query: answers[query])

    assert client_program.current_sign_in("rvs-mesh") == client_program.SignIn(
        domain=DOMAIN, control_url=CONTROL
    )


# ── Forwarded commands ───────────────────────────────────────────────────────


@POSIX
@pytest.mark.parametrize("command", FORWARDED)
def test_forwarded_commands_pass_every_argument_unchanged(mesh_env, command) -> None:
    mesh_env.fake_client(exit_code=3)

    result = mesh_env.invoke(command, "--json", "--help", "peer-1", "--", "-x")

    assert result.exit_code == 3
    assert mesh_env.runs() == [{"arguments": [command, "--json", "--help", "peer-1", "--", "-x"]}]
    # No sign-in is needed to run the client.
    assert not mesh_env.requests()


def test_forwarded_commands_need_rvs_mesh(mesh_env) -> None:
    mesh_env.no_client()

    result = mesh_env.invoke("status")

    assert result.exit_code == 1
    assert "rvs-mesh is not installed" in result.stderr


def test_the_key_file_is_private_and_goes_away(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    import tempfile

    monkeypatch.setattr(tempfile, "tempdir", None)
    with client_program.key_file(SECRET) as path:
        assert path.read_text(encoding="utf-8") == SECRET
        if os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
            assert path.parent.stat().st_mode & 0o777 == 0o700
    assert not path.exists()
    assert list(tmp_path.iterdir()) == []


# ── As a real process: exit status and signals ──────────────────────────────

FAKE_RVS_MESH = """\
import os, signal, sys
mode = os.environ["FAKE_MODE"]
if mode == "exit":
    sys.exit(int(os.environ["FAKE_CODE"]))
if mode == "signal":
    os.kill(os.getpid(), signal.SIGTERM)
"""


@pytest.fixture
def process_env(tmp_path: Path) -> dict[str, str]:
    tools = tmp_path / "bin"
    tools.mkdir()
    program = tools / "rvs-mesh"
    program.write_text(f"#!{sys.executable}\n{FAKE_RVS_MESH}", encoding="utf-8")
    program.chmod(0o755)
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("RVS_", "COV_", "COVERAGE_"))
    }
    env["PATH"] = f"{tools}{os.pathsep}{env.get('PATH', '')}"
    env[identity.HOME_ENVIRONMENT] = str(tmp_path / "home")
    env["PYTHONPATH"] = str(ROOT)
    return env


def _rvs(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "rvs.entrypoint", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@POSIX
@pytest.mark.parametrize("code", [0, 1, 4, 127])
def test_rvs_mesh_exit_status_passes_through(process_env, code) -> None:
    result = _rvs(
        "mesh", "status", env={**process_env, "FAKE_MODE": "exit", "FAKE_CODE": str(code)}
    )

    assert result.returncode == code


@POSIX
def test_rvs_mesh_killed_by_a_signal_ends_rvs_the_same_way(process_env) -> None:
    result = _rvs("mesh", "netcheck", env={**process_env, "FAKE_MODE": "signal"})

    assert result.returncode == -signal.SIGTERM

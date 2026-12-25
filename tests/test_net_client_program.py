"""`rvs net up` and the commands that run `rvs-net`, with a fake `rvs-net`."""

import json
import os
import signal
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from net_support import (
    NETWORK_REF,
    ORG_REF,
    OTHER_NETWORK_REF,
    SECRET,
    error,
    network,
    page,
)
from rvs import identity
from rvs.net import client_program
from rvs.net.commands import command_names, split_up_arguments


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs and signals")
ROOT = Path(__file__).resolve().parents[1]
NETWORKS = "/v0/net/networks"
MINT = f"{NETWORKS}/{NETWORK_REF}/registration-keys/mint"
MINTED_KEY = f"{NETWORKS}/{NETWORK_REF}/registration-keys/nk_k2m3n4p5"
FORWARDED = ["down", "switch", "status", "ping", "netcheck", "ip", "logout"]


CONTROL = "https://control.net.example"


def _minted(**fields) -> dict:
    return {"key": {"ref": "nk_k2m3n4p5", "kind": "minted"}, "secret": SECRET, **fields}


# ── Arguments ────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("arguments", "own", "rest"),
    [
        ([], [], []),
        (["--hostname", "box", "--shields-up"], [], ["--hostname", "box", "--shields-up"]),
        (
            ["--shields-up", "--network", "corp", "--hostname=box", "--ephemeral"],
            ["--network", "corp", "--ephemeral"],
            ["--shields-up", "--hostname=box"],
        ),
        (["--network=corp", "--profile", "work"], ["--network=corp", "--profile", "work"], []),
        (["--account", "org:acme", "--qr"], ["--account", "org:acme"], ["--qr"]),
        (["--help"], ["--help"], []),
        (["--shields-up", "--", "--network", "x"], [], ["--shields-up", "--", "--network", "x"]),
        # A value left out reaches the option parser, which refuses it.
        (["--network"], ["--network"], []),
    ],
)
def test_up_splits_its_own_options_from_rvs_net_up(arguments, own, rest) -> None:
    assert split_up_arguments(arguments) == (own, rest)


@pytest.mark.parametrize(
    "arguments",
    [["--auth-key", "x"], ["--auth-key=file:/k"], ["-auth-key=x"], ["--authkey", "x"]],
)
def test_a_key_of_ones_own_is_noticed(arguments) -> None:
    assert client_program.passes_a_key(["--shields-up", *arguments])
    assert not client_program.passes_a_key(["--shields-up", "--", *arguments])


@pytest.mark.parametrize(
    "arguments",
    [["--login-server", "https://x"], ["--login-server=https://x"], ["-login-server=x"]],
)
def test_a_login_server_of_ones_own_is_noticed(arguments) -> None:
    assert client_program.passes_a_login_server(["--shields-up", *arguments])
    assert not client_program.passes_a_login_server(["--shields-up", "--", *arguments])
    assert not client_program.passes_a_login_server(["--shields-up"])


def test_the_group_lists_every_command(net_env) -> None:
    result = net_env.invoke("--help")

    assert result.exit_code == 0
    for name in command_names():
        assert f" {name} " in result.stdout


# ── rvs net up ──────────────────────────────────────────────────────────────


@POSIX
def test_up_runs_rvs_net_up_with_a_minted_key_in_a_private_file(net_env) -> None:
    net_env.fake_client()
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--hostname", "box", "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", MINT) == {"ephemeral": False}
    (run,) = net_env.runs()
    key_argument = f"--auth-key=file:{run['key_file']}"
    assert run["arguments"] == [
        "up",
        key_argument,
        f"--login-server={CONTROL}",
        "--hostname",
        "box",
        "--shields-up",
    ]
    assert run["key"] == SECRET
    assert run["key_mode"] == 0o600
    # Removed once rvs-net ended; the key never reached a command line or rvs's output.
    assert not Path(run["key_file"]).exists()
    assert not Path(run["key_file"]).parent.exists()
    assert SECRET not in " ".join(run["arguments"])
    assert SECRET not in result.output
    assert f"Joining private network corp ({NETWORK_REF})" in result.stderr
    # The key joined the device: nothing to revoke.
    assert not net_env.requests("DELETE")


@POSIX
def test_up_takes_a_network_reference_without_a_lookup(net_env) -> None:
    net_env.fake_client()
    mint = f"{NETWORKS}/{OTHER_NETWORK_REF}/registration-keys/mint"
    net_env.add("POST", mint, status=201, json=_minted())

    result = net_env.invoke("up", "--network", OTHER_NETWORK_REF, "--ephemeral")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", mint) == {"ephemeral": True}
    assert not net_env.requests("GET")
    assert net_env.runs()[0]["arguments"][2:] == []


@POSIX
def test_up_keeps_a_login_server_of_ones_own(net_env) -> None:
    net_env.fake_client()
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--login-server", "https://mine")

    assert result.exit_code == 0, result.output
    assert net_env.runs()[0]["arguments"][2:] == ["--login-server", "https://mine"]


@POSIX
@pytest.mark.parametrize("value", ["javascript:alert(1)", "https://x/path", "", 7])
def test_up_refuses_an_odd_control_server(net_env, value) -> None:
    net_env.fake_client()
    net_env.add("POST", MINT, status=201, json=_minted(control_url=value))
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert not net_env.runs()
    # rvs-net up never ran, so the minted key is revoked.
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1


@POSIX
def test_up_ends_with_rvs_net_status_and_still_removes_the_key(net_env) -> None:
    net_env.fake_client(exit_code=5)
    net_env.add("POST", MINT, status=201, json=_minted())
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 5
    (run,) = net_env.runs()
    assert not Path(run["key_file"]).exists()
    # A failed rvs-net up revokes the one-use key it was given.
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1
    assert "could not be revoked" not in result.stderr


@POSIX
def test_a_failed_revoke_is_only_noted(net_env) -> None:
    net_env.fake_client(exit_code=5)
    net_env.add("POST", MINT, status=201, json=_minted())
    net_env.add(
        "DELETE",
        MINTED_KEY,
        status=403,
        json=error("AdminRequired", "Only a Network Admin of this network can make this change."),
    )

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # rvs-net's status stays the command's, with one short note about the key.
    assert result.exit_code == 5
    assert "The one-use registration key nk_k2m3n4p5 could not be revoked" in result.stderr
    assert "Network Admin" not in result.stderr


@POSIX
def test_up_interrupted_by_a_signal_revokes_the_key(net_env, monkeypatch) -> None:
    from rvs import subprocesses

    net_env.fake_client()
    net_env.add("POST", MINT, status=201, json=_minted())
    net_env.add("DELETE", MINTED_KEY, status=204)
    monkeypatch.setattr(
        client_program,
        "spawn_and_wait",
        lambda *_args: subprocesses.ChildStatus(signal=signal.SIGINT),
    )

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 128 + signal.SIGINT
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1


@pytest.mark.parametrize(
    ("platform", "expected"),
    [
        ("linux", "sudo systemctl enable --now rvs-netd"),
        ("win32", "Run its installer, which needs an administrator"),
        ("darwin", "sudo installer -pkg FILE.pkg -target /"),
    ],
)
def test_a_missing_client_hint_fits_the_operating_system(platform, expected, monkeypatch) -> None:
    from rvs.net import install_trust

    for name, empty in (
        ("OPENPGP_FINGERPRINTS", frozenset()),
        ("APK_KEY_SHA256", frozenset()),
        ("RELEASE_ROOT_KEYS", ""),
    ):
        monkeypatch.setattr(install_trust, name, empty)

    hint = client_program.install_hint(platform)

    assert expected in hint
    # Until this build pins the Private Networks keys, `net install` cannot work anywhere.
    assert "net install" not in hint


def test_a_missing_client_points_to_the_installer_once_its_keys_are_pinned(monkeypatch) -> None:
    from rvs.net import install_plan, install_trust

    def hint(distribution: str, *tools: str, machine: str = "x86_64") -> str:
        system = install_plan.System(
            kernel="linux",
            machine=machine,
            os_release={"ID": distribution},
            tools=frozenset(tools),
        )
        monkeypatch.setattr(install_plan, "detect_system", lambda: system)
        return client_program.install_hint("linux")

    installer = f"`{identity.COMMAND} net install`"
    debian, arch = ("debian", "apt-get", "dpkg-query"), ("arch", "pacman", "pacman-key")
    monkeypatch.setattr(install_trust, "OPENPGP_FINGERPRINTS", frozenset({"A" * 40}))
    monkeypatch.setattr(install_trust, "APK_KEY_SHA256", frozenset())
    monkeypatch.setattr(install_trust, "RELEASE_ROOT_KEYS", "")

    assert installer in hint(*debian)
    assert "net install" not in client_program.install_hint("win32")
    # An Arch install and one from the archive also need the release root keys.
    assert installer not in hint(*arch)
    assert installer not in hint("gentoo")
    monkeypatch.setattr(install_trust, "RELEASE_ROOT_KEYS", "pinned")
    assert installer in hint(*arch)
    assert installer in hint("gentoo")
    assert installer not in hint("alpine", "apk")
    assert installer not in hint("gentoo", machine="riscv64")


def test_up_without_rvs_net_mints_nothing(net_env) -> None:
    net_env.no_client()

    result = net_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "NetClientNotFound"
    # The hint for this operating system.
    assert envelope["hint"] == client_program.install_hint()
    assert not net_env.requests()


def test_up_refuses_a_key_of_ones_own(net_env) -> None:
    net_env.fake_client()

    result = net_env.invoke("up", "--auth-key=tskey-own")

    assert result.exit_code == 2
    assert "rvs-net up --auth-key" in result.stderr
    assert not net_env.requests()
    assert not net_env.runs()


@POSIX
def test_up_without_beta_access_starts_nothing(net_env) -> None:
    net_env.fake_client()
    net_env.add(
        "POST",
        MINT,
        status=403,
        json=error(
            "PrivateNetworksBetaAccessRequired",
            "Private Networks is not turned on for this account. Contact support@ravenstash.com.",
            {"capability": "net.beta_access", "reason": "net_beta_access_required"},
        ),
    )

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "Private Networks is not turned on for this account" in result.stderr
    assert not net_env.runs()


def test_up_help_is_rvs_help(net_env) -> None:
    result = net_env.invoke("up", "--help")

    assert result.exit_code == 0
    assert "one-use registration key" in result.stdout
    assert not net_env.requests()


# ── rvs net up on a device that is signed in already ───────────────────────

META = "/v0/net/meta"
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
DOMAIN = network()["dns_domain"]
QUERIES = [list(client_program.STATUS_QUERY), list(client_program.PREFS_QUERY)]


def _status(state: str = "Running", domain: str = DOMAIN, **fields) -> dict:
    """``rvs-net status --json --peers=false`` of a device signed in to *domain*."""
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
    """``rvs-net debug prefs`` of a device signed in to *control*."""
    return {"ControlURL": control, "WantRunning": True, "LoggedOut": False, **fields}


def _meta(control: object = CONTROL) -> dict:
    return {"features": [], "limits": {}, "control_url": control}


def _signed_in(net_env, status=None, prefs=None) -> None:
    net_env.fake_client()
    net_env.daemon(_status() if status is None else status, _prefs() if prefs is None else prefs)


@POSIX
def test_up_on_a_device_that_is_signed_in_stays_in_its_network(net_env) -> None:
    # No network or account named: the device's own network, whichever account it is in.
    _signed_in(net_env)

    result = net_env.invoke("up", "--hostname", "box", "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.queries() == QUERIES
    # rvs-net up runs without a key, and keeps the control server it has.
    assert net_env.runs() == [
        {"arguments": ["up", f"--login-server={CONTROL}", "--hostname", "box", "--shields-up"]}
    ]
    assert not net_env.requests()
    assert f"signed in to private network {DOMAIN} already" in result.stderr
    assert "--force-reauth" in result.stderr
    assert "--account" in result.stderr
    assert "one-use registration key" not in result.stderr


@POSIX
@pytest.mark.parametrize(
    ("state", "runs", "said"),
    [
        ("Running", [], f"connected to private network {DOMAIN} already"),
        ("Stopped", [{"arguments": ["up"]}], f"signed in to private network {DOMAIN} already"),
    ],
)
def test_a_bare_up_in_the_network_of_the_device_changes_no_setting(
    net_env, state, runs, said
) -> None:
    _signed_in(net_env, status=_status(state))

    result = net_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert net_env.runs() == runs
    assert not net_env.requests()
    assert said in result.stderr


@POSIX
def test_up_for_an_account_picks_the_network_the_device_is_signed_in_to(net_env) -> None:
    # Two networks and no terminal: the one this device is signed in to is the default.
    _signed_in(net_env)
    other = network("lab", ref=OTHER_NETWORK_REF)
    net_env.add(
        "GET",
        NETWORKS,
        params={"account_ref": ORG_REF, "limit": 100},
        json=page([other, network()]),
    )
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--account", ORG_REF)

    assert result.exit_code == 0, result.output
    assert f"connected to private network corp ({NETWORK_REF}) already" in result.stderr
    assert "Pass --force-reauth to register it again." in result.stderr
    # Connected, and no option asks for a change: nothing to do.
    assert net_env.runs() == []
    assert not net_env.requests("POST")


@POSIX
def test_up_for_an_account_asks_when_the_device_is_in_none_of_its_networks(net_env) -> None:
    _signed_in(net_env, status=_status(domain="elsewhere.net.example"))
    other = network("lab", ref=OTHER_NETWORK_REF)
    net_env.add(
        "GET",
        NETWORKS,
        params={"account_ref": ORG_REF, "limit": 100},
        json=page([other, network()]),
    )

    result = net_env.invoke("up", "--account", ORG_REF)

    assert result.exit_code == 2
    assert "Several networks match" in result.stderr
    assert not net_env.requests("POST")
    assert net_env.runs() == []


@POSIX
@pytest.mark.parametrize("state", ["Starting", "Stopped"])
def test_up_brings_a_device_up_again_with_the_settings_it_has(net_env, state) -> None:
    # rvs-net up refuses any option, --login-server included, that leaves out a
    # setting other than the default: only a bare one keeps them all.
    settings = {"RouteAll": True, "Hostname": "box", "ExitNodeIP": "100.64.0.9", "RunSSH": True}
    _signed_in(net_env, status=_status(state), prefs=_prefs(**settings))
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [{"arguments": ["up"]}]
    assert f"signed in to private network corp ({NETWORK_REF}) already" in result.stderr
    assert not net_env.requests("POST")


@POSIX
def test_up_with_an_option_shows_which_settings_rvs_net_wants_repeated(net_env) -> None:
    _signed_in(net_env, prefs=_prefs(RouteAll=True))
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    # No key is involved: the command that rvs-net shows works as it is.
    assert result.exit_code == 1
    assert net_env.runs() == [{"arguments": ["up", f"--login-server={CONTROL}", "--shields-up"]}]
    assert "If rvs-net showed a command" not in result.stderr
    assert not net_env.requests("POST")


@POSIX
def test_up_signs_an_expired_device_in_again_with_the_settings_it_has(net_env) -> None:
    net_env.fake_client(keeps_settings=True)
    net_env.daemon(_status("NeedsLogin"), _prefs(RouteAll=True))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # Only how to sign in, so that rvs-net keeps the settings.
    _assert_minted(net_env, result, queries=QUERIES[:1])
    assert net_env.runs()[0]["arguments"][2:] == [f"--login-server={CONTROL}"]


@POSIX
def test_a_client_that_wants_every_setting_repeated_is_explained(net_env) -> None:
    # Up to 0.1.6, rvs-net up shows a command with the key file, which is gone by then.
    net_env.fake_client()
    net_env.daemon(_status("NeedsLogin"), _prefs(RouteAll=True))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    net_env.add("DELETE", MINTED_KEY, status=204)

    refused = net_env.invoke("up", "--network", NETWORK_REF)

    assert refused.exit_code == 1
    assert "its registration key is gone" in refused.stderr
    assert "with the options that command lists, such as --accept-routes" in refused.stderr
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1

    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    repeated = net_env.invoke("up", "--network", NETWORK_REF, "--accept-routes")

    assert repeated.exit_code == 0, repeated.output
    assert "registration key is gone" not in repeated.stderr


@POSIX
def test_up_keeps_the_control_server_as_the_device_holds_it(net_env) -> None:
    # Another spelling of the same origin: rvs-net up must not see a new server.
    _signed_in(net_env, prefs=_prefs("HTTPS://Control.Net.Example/"))
    net_env.add("GET", NETWORK, json=network(dns_domain=DOMAIN.upper() + "."))
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [
        {"arguments": ["up", "--login-server=HTTPS://Control.Net.Example/", "--shields-up"]}
    ]


@POSIX
@pytest.mark.parametrize(
    "given",
    [["--login-server", CONTROL], [f"--login-server={CONTROL}"], ["-login-server", CONTROL]],
)
def test_up_compares_a_login_server_of_ones_own_without_asking_net(net_env, given) -> None:
    _signed_in(net_env)
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("up", "--network", NETWORK_REF, *given)

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [{"arguments": ["up", *given]}]
    assert not net_env.requests("GET", META)
    assert not net_env.requests("POST")


@POSIX
def test_up_reads_a_login_server_given_by_name(net_env) -> None:
    _signed_in(net_env)
    listed = f"Server      URL                          Login\nproduction  {CONTROL}  ada*\n"
    net_env.daemon(_status(), _prefs(), listed)
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("up", "--network", NETWORK_REF, "--login-server", "production")

    assert result.exit_code == 0, result.output
    assert net_env.queries() == [*QUERIES, ["server", "list"]]
    assert "one-use registration key" not in result.stderr
    assert not net_env.requests("POST")


@POSIX
def test_a_login_server_by_an_unknown_name_is_left_to_rvs_net(net_env) -> None:
    net_env.fake_client()
    program = client_program.client_program()
    net_env.daemon(servers="Server  URL  Login\n")
    assert client_program.server_url(program, "lab") is None
    # The list cannot be read, as with a client that has no server names.
    net_env.daemon()
    assert client_program.server_url(program, "lab") is None


@POSIX
def test_a_signed_in_up_that_fails_ends_like_rvs_net_with_nothing_to_revoke(net_env) -> None:
    _signed_in(net_env, status=_status("Stopped"))
    net_env.monkeypatch.setenv("FAKE_NET_EXIT", "4")
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 4
    assert not net_env.requests("POST")
    assert not net_env.requests("DELETE")


def _assert_minted(net_env, result, *, queries=QUERIES) -> None:
    """``up`` minted a key and gave it to rvs-net up, as for a device not signed in."""
    assert result.exit_code == 0, result.output
    assert net_env.queries() == queries
    assert len(net_env.requests("POST", MINT)) == 1
    (run,) = net_env.runs()
    assert run["key"] == SECRET
    assert "with a one-use registration key" in result.stderr
    assert "already" not in result.stderr


@POSIX
@pytest.mark.parametrize("state", ["NeedsLogin", "NoState", "NeedsMachineAuth", "Unknown", 3])
def test_up_mints_a_key_for_a_device_that_needs_a_login(net_env, state) -> None:
    _signed_in(net_env, status=_status(state))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # The state alone decides: no network or control server lookup.
    _assert_minted(net_env, result, queries=QUERIES[:1])
    assert not net_env.requests("GET")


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
def test_up_mints_a_key_when_the_status_shows_no_usable_sign_in(net_env, status) -> None:
    _signed_in(net_env, status=status)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result, queries=QUERIES[:1])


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
def test_up_mints_a_key_when_the_status_cannot_tell(net_env, status) -> None:
    _signed_in(net_env, status=status)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result, queries=QUERIES[:1])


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
def test_up_mints_a_key_when_the_preferences_show_no_usable_sign_in(net_env, prefs) -> None:
    _signed_in(net_env, prefs=prefs)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)
    assert not net_env.requests("GET", META)


@POSIX
def test_up_mints_a_key_when_the_preferences_cannot_be_read(net_env) -> None:
    net_env.fake_client()
    net_env.daemon(_status(), None)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)


# ── From one network to another ──────────────────────────────────────────────

LAB_DOMAIN = "lab-3456789a.net.example"
SIGN_IN_QUERIES = [*QUERIES, list(client_program.SIGN_INS_QUERY)]


def _sign_in(ref: str, domain: str, control: str = CONTROL) -> dict:
    """A sign-in as the client's service lists it."""
    return {
        "ID": ref,
        "Name": "ada",
        "ControlURL": control,
        "NetworkProfile": {"DomainName": domain, "MagicDNSName": domain, "DisplayName": domain},
    }


IN_LAB = _sign_in("1a2b", LAB_DOMAIN)
IN_CORP = _sign_in("3c4d", DOMAIN)


def _in_lab(net_env, *, compares: bool = False) -> None:
    """A device that uses its sign-in to the network lab, and is asked for corp.

    With *compares*, it has a sign-in to corp, whose control server is compared.
    """
    _signed_in(net_env, status=_status(domain=LAB_DOMAIN))
    net_env.add("GET", NETWORK, json=network())
    if compares:
        net_env.add("GET", META, json=_meta())


@POSIX
def test_up_switches_to_the_sign_in_the_device_has_in_the_network(net_env) -> None:
    _in_lab(net_env, compares=True)
    net_env.sign_ins(IN_LAB, IN_CORP, current="1a2b", status_there=_status("Stopped"))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [
        {"arguments": ["switch", "3c4d"]},
        {"arguments": ["up", f"--login-server={CONTROL}", "--shields-up"]},
    ]
    assert not net_env.requests("POST")
    assert (
        f"This device leaves the private network {LAB_DOMAIN} for corp ({NETWORK_REF})."
        in result.stderr
    )


@POSIX
@pytest.mark.parametrize(
    ("state", "after"),
    [("Running", []), ("Stopped", [{"arguments": ["up"]}])],
)
def test_a_switch_without_options_keeps_the_settings_the_device_has_there(
    net_env, state, after
) -> None:
    _in_lab(net_env, compares=True)
    net_env.sign_ins(IN_LAB, IN_CORP, current="1a2b", status_there=_status(state))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    # rvs-net up on a connected device would be refused for its control server.
    assert net_env.runs() == [{"arguments": ["switch", "3c4d"]}, *after]


@POSIX
def test_up_mints_a_key_when_the_sign_in_it_switched_to_needs_one(net_env) -> None:
    _in_lab(net_env, compares=True)
    net_env.sign_ins(IN_LAB, IN_CORP, current="1a2b", status_there=_status("NeedsLogin"))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    switched, joined = net_env.runs()
    assert switched["arguments"] == ["switch", "3c4d"]
    assert joined["arguments"][0] == "up"
    assert joined["key"] == SECRET


@POSIX
def test_up_adds_a_sign_in_to_a_network_the_device_is_not_in(net_env) -> None:
    # rvs-net up would keep the device in lab, and leave the new key unused.
    _in_lab(net_env)
    net_env.sign_ins(IN_LAB, current="1a2b")
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.queries() == SIGN_IN_QUERIES
    (run,) = net_env.runs()
    assert run["arguments"] == [
        "login",
        f"--auth-key=file:{run['key_file']}",
        f"--login-server={CONTROL}",
        "--shields-up",
    ]
    assert run["key"] == SECRET
    assert not Path(run["key_file"]).exists()
    assert not net_env.requests("DELETE")


@POSIX
@pytest.mark.parametrize(
    ("other", "compares"),
    [
        pytest.param([], False, id="unknown"),
        pytest.param(
            [IN_LAB, _sign_in("5e6f", DOMAIN, "https://elsewhere.example")], True, id="server"
        ),
        pytest.param([IN_LAB, {"ID": "5e6f", "ControlURL": CONTROL}], False, id="incomplete"),
    ],
)
def test_up_never_switches_to_a_sign_in_it_cannot_match(net_env, other, compares) -> None:
    _in_lab(net_env, compares=compares)
    net_env.sign_ins(*other, current="1a2b")
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert [run["arguments"][0] for run in net_env.runs()] == ["login"]


@POSIX
def test_a_failed_sign_in_takes_the_device_back_and_revokes_the_key(net_env) -> None:
    _in_lab(net_env)
    net_env.sign_ins(IN_LAB, current="1a2b", status_there=_status(domain=LAB_DOMAIN))
    net_env.monkeypatch.setenv("FAKE_NET_EXIT", "6")
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # The status of rvs-net login stays the command's.
    assert result.exit_code == 6
    assert net_env.runs()[1:] == [{"arguments": ["switch", "1a2b"]}]
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1


@POSIX
def test_up_stops_when_the_device_did_not_switch(net_env) -> None:
    _in_lab(net_env, compares=True)
    net_env.sign_ins(IN_LAB, IN_CORP, current="1a2b", switches=False)

    result = net_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "NetSwitchFailed"
    assert envelope["hint"] == f"Run `rvs-net switch {DOMAIN}` to see why."
    # It neither brings the wrong network up nor mints a key for it.
    assert [run["arguments"][0] for run in net_env.runs()] == ["switch"]
    assert not net_env.requests("POST")


@POSIX
@pytest.mark.parametrize(
    ("arguments", "passed", "ephemeral"),
    [
        (["--ephemeral"], [], True),
        (["--force-reauth", "--reset", "--shields-up"], ["--shields-up"], False),
    ],
)
def test_a_new_key_in_another_network_adds_a_sign_in(net_env, arguments, passed, ephemeral) -> None:
    _in_lab(net_env)
    net_env.sign_ins(IN_LAB, IN_CORP, current="1a2b")
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, *arguments)

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", MINT) == {"ephemeral": ephemeral}
    (run,) = net_env.runs()
    assert run["arguments"][0] == "login"
    # rvs-net login has neither --force-reauth nor --reset.
    assert run["arguments"][2:] == [f"--login-server={CONTROL}", *passed]


def test_login_takes_what_follows_a_double_dash_unchanged() -> None:
    assert client_program.login_arguments(["--reset=true", "--shields-up", "--", "--reset"]) == [
        "--shields-up",
        "--",
        "--reset",
    ]


# ── The first network of an account ──────────────────────────────────────────


def _created(**fields) -> dict:
    return network("main", **fields)


@POSIX
def test_up_creates_the_personal_network_with_the_first_device(net_env) -> None:
    net_env.fake_client()
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))
    net_env.add("POST", NETWORKS, status=201, json=_created())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", NETWORKS) == {"name": "main"}
    assert net_env.runs()[0]["key"] == SECRET
    assert "Turned on Private Networks for the account." in result.stdout + result.stderr


@POSIX
def test_a_device_in_a_network_never_creates_one_unasked(net_env) -> None:
    # Its account may have no network of its own: the device stays where it is.
    _signed_in(net_env, status=_status("Stopped", domain=LAB_DOMAIN))

    result = net_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert not net_env.requests()


@POSIX
def test_an_organization_admin_confirms_the_first_network(net_env) -> None:
    net_env.fake_client()
    net_env.interactive()
    params = {"account_ref": ORG_REF, "limit": 100}
    net_env.add("GET", NETWORKS, params=params, json=page([]))
    net_env.add("GET", NETWORKS, params=params, json=page([]))
    net_env.add("POST", NETWORKS, params={"account_ref": ORG_REF}, status=201, json=_created())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    refused = net_env.invoke("up", "--account", ORG_REF, input="n\n")

    assert refused.exit_code == 1
    assert "Turn on Private Networks for every member?" in refused.stderr
    assert not net_env.requests("POST")

    accepted = net_env.invoke("up", "--account", ORG_REF, input="y\n")

    assert accepted.exit_code == 0, accepted.output
    assert net_env.write_json("POST", NETWORKS) == {"name": "main"}
    assert net_env.runs()[0]["key"] == SECRET


@POSIX
def test_an_organization_gets_no_network_without_a_terminal(net_env) -> None:
    net_env.fake_client()
    net_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))

    result = net_env.invoke("up", "--account", ORG_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "NotFound"
    assert f"`{identity.COMMAND} net create`" in envelope["hint"]
    assert not net_env.requests("POST")
    assert net_env.runs() == []


@POSIX
def test_two_first_devices_share_one_network(net_env) -> None:
    net_env.fake_client()
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([_created()]))
    net_env.add(
        "POST", NETWORKS, status=409, json=error("NameConflict", "The name is already used.")
    )
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert net_env.runs()[0]["key"] == SECRET


@POSIX
def test_a_member_is_told_who_turns_private_networks_on(net_env) -> None:
    net_env.fake_client()
    net_env.interactive()
    net_env.add("GET", NETWORKS, params={"account_ref": ORG_REF, "limit": 100}, json=page([]))
    net_env.add(
        "POST",
        NETWORKS,
        params={"account_ref": ORG_REF},
        status=403,
        json=error("AdminRequired", "Only an account administrator can create a network."),
    )

    result = net_env.invoke("up", "--account", ORG_REF, input="y\n")

    assert result.exit_code == 1
    assert "only its admins can create it" in result.stderr
    assert "Ask one of them" in result.stderr
    assert net_env.runs() == []


# ── A new key for the same device ────────────────────────────────────────────


@POSIX
def test_up_mints_a_key_for_a_network_without_a_dns_domain(net_env) -> None:
    _signed_in(net_env)
    answer = network()
    del answer["dns_domain"]
    net_env.add("GET", NETWORK, json=answer)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)


@POSIX
def test_up_mints_a_key_for_another_control_server(net_env) -> None:
    # Down: rvs-net up changes the server of a connected device only with --force-reauth.
    _signed_in(net_env, status=_status("Stopped"), prefs=_prefs("https://elsewhere.example"))
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][2:] == [f"--login-server={CONTROL}"]


@POSIX
def test_up_mints_a_key_for_a_login_server_of_ones_own_that_differs(net_env) -> None:
    _signed_in(net_env, status=_status("Stopped"))
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--login-server=https://mine")

    _assert_minted(net_env, result)
    assert not net_env.requests("GET", META)
    assert net_env.runs()[0]["arguments"][2:] == ["--login-server=https://mine"]


@POSIX
@pytest.mark.parametrize(
    "meta",
    [
        pytest.param({"status": 404, "json": error("NotFound", "Not found.")}, id="not-found"),
        pytest.param({"json": _meta("https://x/path")}, id="odd-control"),
        pytest.param({"json": _meta(None)}, id="no-control"),
        pytest.param({"json": ["https://control.net.example"]}, id="not-an-object"),
    ],
)
def test_up_mints_a_key_when_net_does_not_name_its_control_server(net_env, meta) -> None:
    _signed_in(net_env)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, **meta)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)


@POSIX
@pytest.mark.parametrize(
    "arguments",
    [["--force-reauth"], ["-force-reauth"], ["--force-reauth=true"]],
)
def test_up_always_mints_a_key_when_asked_to_register_again(net_env, arguments) -> None:
    _signed_in(net_env)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, *arguments)

    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][0] == "up"


@POSIX
def test_up_mints_a_key_to_register_a_signed_in_device_as_ephemeral(net_env) -> None:
    _signed_in(net_env)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--ephemeral")

    _assert_minted(net_env, result)
    assert net_env.write_json("POST", MINT) == {"ephemeral": True}


@POSIX
def test_up_without_its_service_mints_a_key_as_before(net_env) -> None:
    # rvs-net status fails while rvs-netd is not running: rvs-net up says so
    # itself, and the key it was given is revoked.
    net_env.fake_client(exit_code=1)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert net_env.queries() == QUERIES[:1]
    assert len(net_env.requests("POST", MINT)) == 1
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1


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
def test_force_reauth_is_read_as_rvs_net_reads_it(arguments, forced) -> None:
    assert client_program.forces_reauth(["--shields-up", *arguments]) is forced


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
    assert client_program.given_login_server(["--shields-up", *arguments]) == server


def test_a_query_that_cannot_start_reads_as_no_sign_in(tmp_path) -> None:
    assert client_program.current_sign_in(str(tmp_path / "missing")) is None


def test_a_query_that_hangs_reads_as_no_sign_in(monkeypatch) -> None:
    def hang(*_args, **_kwargs):
        raise subprocess.TimeoutExpired("rvs-net", 15)

    monkeypatch.setattr(client_program.subprocess, "run", hang)

    assert client_program.current_sign_in("rvs-net") is None


def test_a_key_expiry_is_compared_with_now(monkeypatch) -> None:
    answers = {
        client_program.STATUS_QUERY: _status(Self={"KeyExpiry": "2027-01-01T00:00:00+07:00"}),
        client_program.PREFS_QUERY: _prefs(),
    }
    monkeypatch.setattr(client_program, "_query", lambda _program, query: answers[query])

    before = datetime(2026, 12, 31, 16, 59, tzinfo=UTC)
    after = datetime(2026, 12, 31, 17, 0, tzinfo=UTC)
    assert client_program.current_sign_in("rvs-net", now=before) == client_program.SignIn(
        domain=DOMAIN, control_url=CONTROL, connected=True
    )
    assert client_program.current_sign_in("rvs-net", now=after) is None


def test_a_key_that_never_expires_stays_usable(monkeypatch) -> None:
    # A tagged device's key has no expiry: the status leaves KeyExpiry out.
    answers = {
        client_program.STATUS_QUERY: _status(Self={"ID": "n1", "DNSName": f"ci.{DOMAIN}."}),
        client_program.PREFS_QUERY: _prefs(),
    }
    monkeypatch.setattr(client_program, "_query", lambda _program, query: answers[query])

    assert client_program.current_sign_in("rvs-net") == client_program.SignIn(
        domain=DOMAIN, control_url=CONTROL, connected=True
    )


# ── Forwarded commands ───────────────────────────────────────────────────────


@POSIX
@pytest.mark.parametrize("command", FORWARDED)
def test_forwarded_commands_pass_every_argument_unchanged(net_env, command) -> None:
    net_env.fake_client(exit_code=3)

    result = net_env.invoke(command, "--json", "--help", "peer-1", "--", "-x")

    assert result.exit_code == 3
    assert net_env.runs() == [{"arguments": [command, "--json", "--help", "peer-1", "--", "-x"]}]
    # No sign-in is needed to run the client.
    assert not net_env.requests()


def test_forwarded_commands_need_rvs_net(net_env) -> None:
    net_env.no_client()

    result = net_env.invoke("status")

    assert result.exit_code == 1
    assert "rvs-net is not installed" in result.stderr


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

FAKE_RVS_NET = """\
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
    program = tools / "rvs-net"
    program.write_text(f"#!{sys.executable}\n{FAKE_RVS_NET}", encoding="utf-8")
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
def test_rvs_net_exit_status_passes_through(process_env, code) -> None:
    result = _rvs("net", "status", env={**process_env, "FAKE_MODE": "exit", "FAKE_CODE": str(code)})

    assert result.returncode == code


@POSIX
def test_rvs_net_killed_by_a_signal_ends_rvs_the_same_way(process_env) -> None:
    result = _rvs("net", "netcheck", env={**process_env, "FAKE_MODE": "signal"})

    assert result.returncode == -signal.SIGTERM

"""`rvs net up` and the commands that run `rvs-net`, with a fake `rvs-net`."""

import json
import os
import signal
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import httpx2
import pytest
from net_support import (
    API_URL,
    CONTROL,
    NETWORK_REF,
    ORG_REF,
    OTHER_NETWORK_REF,
    SECRET,
    client_sign_in,
    client_status,
    error,
    network,
    page,
)
from net_support import CORP_DOMAIN as DOMAIN
from rvs import identity
from rvs.net import client_program, sign_in
from rvs.net.commands import command_names
from rvs.net.sign_in import SignIn, State
from rvs.net.up import split_up_arguments


POSIX = pytest.mark.skipif(os.name == "nt", reason="POSIX programs and signals")
ROOT = Path(__file__).resolve().parents[1]
NETWORKS = "/v0/net/networks"
MINT = f"{NETWORKS}/{NETWORK_REF}/registration-keys/mint"
MINTED_KEY = f"{NETWORKS}/{NETWORK_REF}/registration-keys/nk_k2m3n4p5"
WORKLOAD = "wk_23456789"
FORWARDED = ["down", "switch", "status", "ping", "netcheck", "ip", "serve", "cert", "logout"]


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
        (
            ["--tag", "ci", "--keep", "--advertise-tags=tag:x", "--tag=db"],
            ["--tag", "ci", "--keep", "--tag=db"],
            ["--advertise-tags=tag:x"],
        ),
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
def test_a_revoke_that_does_not_reach_the_api_is_sent_again(net_env) -> None:
    net_env.fake_client(exit_code=5)
    net_env.monkeypatch.setattr("rvs.client.time.sleep", lambda _seconds: None)
    net_env.add("POST", MINT, status=201, json=_minted())
    net_env.code.mock.add_exception(httpx2.ConnectError("offline"), method="DELETE")
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 5
    assert "could not be revoked" not in result.stderr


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
        ("linux", "sudo rvs-net set --operator=$USER"),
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
LAB_DOMAIN = "lab-3456789a.net.example"
IN_LAB = client_sign_in("1a2b", LAB_DOMAIN)
IN_CORP = client_sign_in("3c4d", DOMAIN)
NETWORK = f"{NETWORKS}/{NETWORK_REF}"
QUERIES = [list(sign_in.STATUS_QUERY), list(sign_in.CURRENT_QUERY)]


def _meta(control: object = CONTROL) -> dict:
    return {"features": [], "limits": {}, "control_url": control}


@POSIX
def test_up_on_a_device_that_is_signed_in_stays_in_its_network(net_env) -> None:
    # No network or account named: the device's own network, whichever account it is in.
    net_env.signed_in()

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
    ("status", "runs", "said"),
    [
        (client_status(), [], f"connected to private network {DOMAIN} already"),
        # Down, and not in touch with its control server since the service started.
        (
            client_status("Stopped", None),
            [{"arguments": ["up"]}],
            f"signed in to private network {DOMAIN} already",
        ),
        (
            client_status("NeedsMachineAuth"),
            [{"arguments": ["up"]}],
            f"registered in private network {DOMAIN} and connects once a Network Admin approves it",
        ),
    ],
    ids=["connected", "down", "unapproved"],
)
def test_a_bare_up_in_the_network_of_the_device_changes_no_setting(
    net_env, status, runs, said
) -> None:
    net_env.signed_in(status)

    result = net_env.invoke("up")

    assert result.exit_code == 0, result.output
    assert net_env.runs() == runs
    assert not net_env.requests()
    assert said in result.stderr


# Each needs a new key while no option names a network.
NEW_KEY = pytest.mark.parametrize(
    ("status", "arguments"),
    [
        (client_status(), ["--force-reauth"]),
        (client_status(), ["--ephemeral"]),
        (client_status("NeedsLogin"), []),
        (client_status(LoginRefused=True), []),
    ],
    ids=["force-reauth", "ephemeral", "expired", "refused"],
)


@POSIX
@NEW_KEY
def test_a_new_key_is_for_the_network_the_device_is_in(net_env, status, arguments) -> None:
    net_env.signed_in(status)
    other = network("lab", ref=OTHER_NETWORK_REF, dns_domain=LAB_DOMAIN)
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([other, network()]))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", *arguments)

    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][0] == "up"


@POSIX
@NEW_KEY
@pytest.mark.parametrize("networks", [[network()], []], ids=["another", "none"])
def test_a_new_key_never_takes_the_device_to_another_network_unasked(
    net_env, status, arguments, networks
) -> None:
    # The network of the device belongs to another account than the acting one.
    net_env.signed_in({**status, "CurrentTailnet": {"Name": LAB_DOMAIN}})
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page(networks))

    result = net_env.invoke("up", *arguments, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert f"in the private network {LAB_DOMAIN}" in envelope["message"]
    assert "--account" in envelope["hint"]
    assert "--network" in envelope["hint"]
    # Nothing was created, neither a key nor the first network of the account.
    assert not net_env.requests("POST")
    assert net_env.runs() == []


@POSIX
def test_a_network_the_client_forgot_the_name_of_has_to_be_named(net_env) -> None:
    # As after a registration key that failed, with a client up to 0.1.8.
    net_env.signed_in(client_status("NoState", None))
    net_env.client(sign_ins=[client_sign_in("3c4d", "")])

    unnamed = net_env.invoke("up")

    assert unnamed.exit_code == 1
    assert "Pass --network NETWORK" in unnamed.stderr
    assert not net_env.requests()

    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    named = net_env.invoke("up", "--network", NETWORK_REF)

    assert named.exit_code == 0, named.output
    assert [run["arguments"][0] for run in net_env.runs()] == ["login"]


@POSIX
def test_up_for_an_account_picks_the_network_the_device_is_signed_in_to(net_env) -> None:
    # Two networks and no terminal: the one this device is signed in to is the default.
    net_env.signed_in()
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
    net_env.signed_in(client_status(domain="elsewhere.net.example"))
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
    net_env.signed_in(client_status(state), **settings)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [{"arguments": ["up"]}]
    assert f"signed in to private network corp ({NETWORK_REF}) already" in result.stderr
    assert not net_env.requests("POST")


@POSIX
def test_a_new_device_that_waits_for_approval_stays_registered(net_env) -> None:
    # rvs-net up waits for the approval; stopped before it, it fails.
    net_env.fake_client(exit_code=1)
    net_env.client(joins=IN_CORP, status_there=client_status("NeedsMachineAuth"))
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "connects once a Network Admin approves it" in result.stderr
    assert "registration key is gone" not in result.stderr


@POSIX
def test_up_with_an_option_shows_which_settings_rvs_net_wants_repeated(net_env) -> None:
    net_env.signed_in(RouteAll=True)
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
    net_env.signed_in(client_status("NeedsLogin"), RouteAll=True)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # Only how to sign in, so that rvs-net keeps the settings.
    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][2:] == [f"--login-server={CONTROL}"]


@POSIX
def test_a_client_that_wants_every_setting_repeated_is_explained(net_env) -> None:
    # rvs-net up shows a command with the key file, which is gone by then.
    net_env.signed_in(client_status("NeedsLogin"), RouteAll=True)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    net_env.add("DELETE", MINTED_KEY, status=204)

    refused = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    assert refused.exit_code == 1
    assert "its registration key is gone" in refused.stderr
    assert "with the options that command lists, such as --accept-routes" in refused.stderr
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1

    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    repeated = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up", "--accept-routes")

    assert repeated.exit_code == 0, repeated.output
    assert "registration key is gone" not in repeated.stderr


@POSIX
def test_up_keeps_the_control_server_as_the_device_holds_it(net_env) -> None:
    # Another spelling of the same origin: rvs-net up must not see a new server.
    net_env.signed_in(control="HTTPS://Control.Net.Example/")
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
    net_env.signed_in()
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("up", "--network", NETWORK_REF, *given)

    assert result.exit_code == 0, result.output
    assert net_env.runs() == [{"arguments": ["up", *given]}]
    assert not net_env.requests("GET", META)
    assert not net_env.requests("POST")


@POSIX
def test_up_reads_a_login_server_given_by_name(net_env) -> None:
    net_env.signed_in()
    net_env.client(servers=f"Server      URL  Login\nproduction  {CONTROL}  ada*\n")
    net_env.add("GET", NETWORK, json=network())

    result = net_env.invoke("up", "--network", NETWORK_REF, "--login-server", "production")

    assert result.exit_code == 0, result.output
    assert net_env.queries() == [*QUERIES, ["server", "list"]]
    assert "one-use registration key" not in result.stderr
    assert not net_env.requests("POST")


@POSIX
def test_a_signed_in_up_that_fails_ends_like_rvs_net_with_nothing_to_revoke(net_env) -> None:
    net_env.signed_in(client_status("Stopped"))
    net_env.client(exit=4)
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 4
    assert "with a new key" not in result.stderr
    assert not net_env.requests("POST")
    assert not net_env.requests("DELETE")


@POSIX
def test_a_key_refused_only_now_says_to_run_the_command_again(net_env, monkeypatch) -> None:
    # The command before was interrupted while the server did not answer.
    net_env.signed_in(client_status("NoState"))
    net_env.client(exit=1)
    here = SignIn("3c4d", DOMAIN, CONTROL, State.READY)
    states = iter([here, replace(here, state=State.NEEDS_KEY)])
    monkeypatch.setattr(sign_in, "current", lambda _program: next(states))

    result = net_env.invoke("up")

    assert result.exit_code == 1
    assert [run["arguments"] for run in net_env.runs()] == [["up"]]
    assert "Run `rvs net up` again: it signs this device in with a new key." in result.stderr


def _assert_minted(net_env, result, *, queries=QUERIES) -> None:
    """``up`` minted a key and gave it to rvs-net up, as for a device not signed in."""
    assert result.exit_code == 0, result.output
    assert net_env.queries() == queries
    assert len(net_env.requests("POST", MINT)) == 1
    (run,) = net_env.runs()
    assert run["key"] == SECRET
    assert "with a one-use registration key" in result.stderr
    assert "already" not in result.stderr


# ── Joining with tags ───────────────────────────────────────────────────────


KEYS = f"{NETWORKS}/{NETWORK_REF}/registration-keys"


def _as(net_env, credential: str) -> None:
    """Sign in with a stored token, or with the identity of a CI job or pod."""
    name, value = {"token": ("RVS_TOKEN", "rvs_oat_x"), "workload": ("RVS_WORKLOAD", WORKLOAD)}[
        credential
    ]
    net_env.monkeypatch.setenv(name, value)


def _tagged_key(**key) -> dict:
    return {
        "key": {"ref": "nk_k2m3n4p5", "kind": "admin", "ephemeral": True, **key},
        "secret": SECRET,
        "control_url": CONTROL,
    }


@POSIX
@pytest.mark.parametrize("credential", ["workload", "token"])
def test_a_workload_joins_with_its_only_tag(net_env, credential) -> None:
    net_env.fake_client()
    _as(net_env, credential)
    enroll = network(role="enroll", enroll_tags=["tag:ci"])
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([enroll]))
    net_env.add("POST", KEYS, status=201, json=_tagged_key())

    result = net_env.invoke("up", "--hostname", "job-7")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", KEYS) == {
        "tags": ["tag:ci"],
        "ephemeral": True,
        "pre_approved": True,
        "reusable": False,
        "expires_in_days": 1,
    }
    (run,) = net_env.runs()
    assert run["key"] == SECRET
    assert run["arguments"][2:] == [f"--login-server={CONTROL}", "--hostname", "job-7"]
    assert f"Joining private network corp ({NETWORK_REF}) as tag:ci" in result.stderr
    assert SECRET not in result.output
    assert not net_env.requests("POST", MINT)


@POSIX
def test_a_workload_with_several_tags_chooses(net_env) -> None:
    net_env.fake_client()
    _as(net_env, "workload")
    # An administrator's role does not make the device of a workload a person's.
    item = network(role="admin", enroll_tags=["tag:ci", "tag:db"])
    net_env.add("GET", f"{NETWORKS}/{NETWORK_REF}", json=item)
    net_env.add("POST", KEYS, status=201, json=_tagged_key())

    asked = net_env.invoke("up", "--network", NETWORK_REF)

    assert asked.exit_code == 2
    assert "tag:ci" in asked.stderr
    assert "tag:db" in asked.stderr
    assert "--tag" in asked.stderr
    assert not net_env.runs()
    assert not net_env.requests("POST")

    net_env.add("GET", f"{NETWORKS}/{NETWORK_REF}", json=item)
    chosen = net_env.invoke("up", "--network", NETWORK_REF, "--tag", "db", "--tag=tag:db")

    assert chosen.exit_code == 0, chosen.output
    assert net_env.write_json("POST", KEYS)["tags"] == ["tag:db"]


@POSIX
@pytest.mark.parametrize("kept", [True, False])
def test_a_workload_asks_to_keep_its_device(net_env, kept) -> None:
    net_env.fake_client()
    _as(net_env, "workload")
    enroll = network(role="enroll", enroll_tags=["tag:k8s"])
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([enroll]))
    # The network keeps a pod's device and never a CI job's.
    net_env.add("POST", KEYS, status=201, json=_tagged_key(ephemeral=not kept))

    result = net_env.invoke("up", "--keep")

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", KEYS)["ephemeral"] is False
    assert ("The device of a CI job is never kept" in result.stderr) is not kept


@POSIX
def test_a_person_tags_a_server_that_stays(net_env) -> None:
    net_env.fake_client()
    net_env.add("GET", f"{NETWORKS}/{NETWORK_REF}", json=network(enroll_tags=[]))
    net_env.add("POST", KEYS, status=201, json=_tagged_key(ephemeral=False))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--tag", "server")

    assert result.exit_code == 0, result.output
    body = net_env.write_json("POST", KEYS)
    assert (body["tags"], body["ephemeral"]) == (["tag:server"], False)
    assert "never kept" not in result.stderr


@POSIX
def test_a_tagged_join_that_fails_revokes_its_key(net_env) -> None:
    net_env.fake_client(exit_code=5)
    net_env.add("GET", f"{NETWORKS}/{NETWORK_REF}", json=network())
    net_env.add("POST", KEYS, status=201, json=_tagged_key())
    net_env.add("DELETE", MINTED_KEY, status=204)

    result = net_env.invoke("up", "--network", NETWORK_REF, "--tag", "ci")

    assert result.exit_code == 5
    assert len(net_env.requests("DELETE", MINTED_KEY)) == 1


@POSIX
def test_a_tag_registers_a_signed_in_device_again(net_env) -> None:
    net_env.signed_in()
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([network()]))
    net_env.add("POST", KEYS, status=201, json=_tagged_key())

    result = net_env.invoke("up", "--tag", "ci")

    assert result.exit_code == 0, result.output
    (run,) = net_env.runs()
    assert run["key"] == SECRET


@POSIX
def test_a_workload_without_a_network_creates_none(net_env) -> None:
    net_env.fake_client()
    _as(net_env, "workload")
    net_env.add("GET", NETWORKS, params={"limit": 100}, json=page([]))

    result = net_env.invoke("up")

    assert result.exit_code == 1
    assert "This workload may not join a private network." in result.stderr
    assert "Read + Publish" in result.stderr
    assert not net_env.requests("POST")
    assert not net_env.runs()


# ── From one network to another ──────────────────────────────────────────────


def _in_lab(net_env, *others, state="Running", there="Running", compares=False) -> None:
    """A device in the network lab that is asked for corp, with *others* as other sign-ins.

    *there* is its state once it moved. With *compares*, the control server of its
    sign-in to corp is compared.
    """
    net_env.signed_in(client_status(state, LAB_DOMAIN))
    net_env.sign_ins(IN_LAB, *others, current="1a2b", there=client_status(there))
    net_env.add("GET", NETWORK, json=network())
    if compares:
        net_env.add("GET", META, json=_meta())


@POSIX
def test_up_switches_to_the_sign_in_the_device_has_in_the_network(net_env) -> None:
    _in_lab(net_env, IN_CORP, there="Stopped", compares=True)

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
    _in_lab(net_env, IN_CORP, there=state, compares=True)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    # rvs-net up on a connected device would be refused for its control server.
    assert net_env.runs() == [{"arguments": ["switch", "3c4d"]}, *after]


@POSIX
def test_up_mints_a_key_when_the_sign_in_it_switched_to_needs_one(net_env) -> None:
    _in_lab(net_env, IN_CORP, there="NeedsLogin", compares=True)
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
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--shields-up")

    assert result.exit_code == 0, result.output
    assert net_env.queries() == [*QUERIES, list(sign_in.SAVED_QUERY)]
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
        pytest.param(
            client_sign_in("5e6f", DOMAIN, "https://elsewhere.example"), True, id="server"
        ),
        pytest.param({"ID": "5e6f", "ControlURL": CONTROL}, False, id="incomplete"),
    ],
)
def test_up_never_switches_to_a_sign_in_it_cannot_match(net_env, other, compares) -> None:
    _in_lab(net_env, other, compares=compares)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    assert [run["arguments"][0] for run in net_env.runs()] == ["login"]


@POSIX
@pytest.mark.parametrize(
    ("others", "there", "command"),
    [([], "NeedsLogin", "login"), ([IN_CORP], "NeedsLogin", "up")],
    ids=["new", "expired"],
)
def test_a_failed_sign_in_revokes_the_key_and_takes_the_device_back(
    net_env, others, there, command
) -> None:
    _in_lab(net_env, *others, there=there, compares=bool(others))
    net_env.client(exit=6)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))
    before_revoke: list[str] = []

    def revoke(_request) -> httpx2.Response:
        before_revoke.extend(run["arguments"][0] for run in net_env.runs())
        return httpx2.Response(204)

    net_env.code.mock.add_callback(revoke, method="DELETE", url=f"{API_URL}{MINTED_KEY}")

    result = net_env.invoke("up", "--network", NETWORK_REF)

    # The status of rvs-net stays the command's.
    assert result.exit_code == 6
    # The switch back can take long: the key goes first.
    assert before_revoke[-1] == command
    assert net_env.runs()[len(before_revoke) :] == [{"arguments": ["switch", "1a2b"]}]
    assert f"goes back to the private network {LAB_DOMAIN}" in result.stderr


@POSIX
def test_a_refused_key_takes_the_device_back_from_an_expired_sign_in(net_env) -> None:
    _in_lab(net_env, IN_CORP, there="NeedsLogin", compares=True)
    net_env.add("POST", MINT, status=403, json=error("AdminRequired", "Not allowed."))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert [run["arguments"] for run in net_env.runs()] == [["switch", "3c4d"], ["switch", "1a2b"]]


@POSIX
def test_a_stopped_wait_for_approval_takes_the_device_back(net_env) -> None:
    _in_lab(net_env, IN_CORP, there="NeedsMachineAuth", compares=True)
    net_env.client(exit=1)

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 1
    assert "connects once a Network Admin approves it" in result.stderr
    assert not net_env.requests("POST")
    assert [run["arguments"] for run in net_env.runs()] == [
        ["switch", "3c4d"],
        ["up"],
        ["switch", "1a2b"],
    ]


@POSIX
@pytest.mark.parametrize("state", ["NeedsLogin", "NeedsMachineAuth"])
@pytest.mark.parametrize("others", [[IN_CORP], []], ids=["saved", "new"])
def test_a_sign_in_that_cannot_connect_does_not_hold_the_device(net_env, state, others) -> None:
    # A key given to `rvs-net up` here would be refused: the device's node key belongs to lab.
    _in_lab(net_env, *others, state=state, compares=bool(others))
    if not others:
        net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    assert result.exit_code == 0, result.output
    (run,) = net_env.runs()
    assert run["arguments"][0] == ("switch" if others else "login")
    assert len(net_env.requests("POST", MINT)) == (0 if others else 1)


@POSIX
def test_up_stops_when_the_device_did_not_switch(net_env) -> None:
    _in_lab(net_env, IN_CORP, compares=True)
    net_env.client(switches=False)

    result = net_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == "NetSwitchFailed"
    assert envelope["hint"] == "Run `rvs-net switch 3c4d` to see why."
    # It neither brings the wrong network up nor mints a key for it.
    assert [run["arguments"] for run in net_env.runs()] == [["switch", "3c4d"], ["switch", "1a2b"]]
    assert not net_env.requests("POST")


@POSIX
@pytest.mark.parametrize(
    ("arguments", "passed", "ephemeral"),
    [
        (["--ephemeral"], [], True),
        (
            ["--force-reauth", "--accept-risk", "all"],
            ["--force-reauth", "--accept-risk", "all"],
            False,
        ),
    ],
)
def test_a_new_key_for_a_sign_in_the_device_has_keeps_its_settings(
    net_env, arguments, passed, ephemeral
) -> None:
    # rvs-net login would start with other settings: a subnet router would lose its routes.
    _in_lab(net_env, IN_CORP, compares=True)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, *arguments)

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", MINT) == {"ephemeral": ephemeral}
    switched, joined = net_env.runs()
    assert switched["arguments"] == ["switch", "3c4d"]
    assert joined["arguments"] == [
        "up",
        f"--auth-key=file:{joined['key_file']}",
        f"--login-server={CONTROL}",
        *passed,
    ]


@POSIX
@pytest.mark.parametrize(
    ("arguments", "passed", "ephemeral"),
    [
        (["--ephemeral"], [], True),
        (["--force-reauth", "--shields-up"], ["--shields-up"], False),
        (["--force-reauth", "--accept-risk", "all", "--qr"], ["--qr"], False),
    ],
)
def test_a_new_key_in_another_network_adds_a_sign_in(net_env, arguments, passed, ephemeral) -> None:
    _in_lab(net_env)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, *arguments)

    assert result.exit_code == 0, result.output
    assert net_env.write_json("POST", MINT) == {"ephemeral": ephemeral}
    (run,) = net_env.runs()
    assert run["arguments"][0] == "login"
    # rvs-net login has neither --force-reauth nor --accept-risk.
    assert run["arguments"][2:] == [f"--login-server={CONTROL}", *passed]


def test_login_takes_what_follows_a_double_dash_unchanged() -> None:
    given = ["--accept-risk=all", "--shields-up", "--", "--reset", "--json"]

    assert client_program.login_arguments(given) == ["--shields-up", "--", "--reset", "--json"]


@POSIX
@pytest.mark.parametrize("option", ["--json", "--reset"])
def test_an_option_that_login_lacks_is_refused_before_a_new_sign_in(net_env, option) -> None:
    _in_lab(net_env)

    result = net_env.invoke("up", "--network", NETWORK_REF, option)

    assert result.exit_code == 2
    assert f"takes no {option}" in result.stderr
    assert not net_env.requests("POST")
    assert net_env.runs() == []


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
    net_env.signed_in(client_status("Stopped", LAB_DOMAIN))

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
    net_env.signed_in()
    answer = network()
    del answer["dns_domain"]
    net_env.add("GET", NETWORK, json=answer)
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)


@POSIX
def test_up_mints_a_key_for_another_control_server(net_env) -> None:
    # Down: rvs-net up changes the server of a connected device only with --force-reauth.
    net_env.signed_in(client_status("Stopped"), control="https://elsewhere.example")
    net_env.add("GET", NETWORK, json=network())
    net_env.add("GET", META, json=_meta())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF)

    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][2:] == [f"--login-server={CONTROL}"]


@POSIX
def test_up_mints_a_key_for_a_login_server_of_ones_own_that_differs(net_env) -> None:
    net_env.signed_in(client_status("Stopped"))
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
    net_env.signed_in()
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
    net_env.signed_in()
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, *arguments)

    _assert_minted(net_env, result)
    assert net_env.runs()[0]["arguments"][0] == "up"


@POSIX
def test_up_mints_a_key_to_register_a_signed_in_device_as_ephemeral(net_env) -> None:
    net_env.signed_in()
    net_env.add("GET", NETWORK, json=network())
    net_env.add("POST", MINT, status=201, json=_minted(control_url=CONTROL))

    result = net_env.invoke("up", "--network", NETWORK_REF, "--ephemeral")

    _assert_minted(net_env, result)
    assert net_env.write_json("POST", MINT) == {"ephemeral": True}


@POSIX
@pytest.mark.parametrize(
    ("client", "code", "said"),
    [
        ({"running": False}, "NetServiceUnavailable", "failed to connect to rvs-netd"),
        ({"operator": False}, "NetOperatorRequired", "sudo rvs-net set --operator=$USER"),
    ],
    ids=["no-service", "not-the-operator"],
)
def test_up_stops_before_the_api_when_the_client_would_refuse(net_env, client, code, said) -> None:
    net_env.fake_client()
    net_env.client(**client)

    result = net_env.invoke("up", "--network", NETWORK_REF, root_json=True)

    assert result.exit_code == 1
    envelope = json.loads(result.stderr.strip().splitlines()[-1])
    assert envelope["code"] == code
    assert said in envelope["message"] + envelope["hint"]
    assert not net_env.requests()
    assert net_env.runs() == []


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

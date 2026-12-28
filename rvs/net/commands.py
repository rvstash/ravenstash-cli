"""The `rvs net` command group: private networks, and this device's client.

``rvs network`` is a hidden alias of the group (see :mod:`rvs.cli`).
``create``, ``list``, ``get``, ``set``, and ``delete`` manage the networks
themselves (:mod:`.network`); there is no ``network`` subgroup.
``install`` installs the Private Networks client on Linux (:mod:`.install`).
``up`` joins the device to a network, or brings it up again (:mod:`.up`).
``down``, ``switch``, ``status``, ``ping``, ``netcheck``, ``ip``, ``serve``, ``cert``, and
``logout`` run the ``rvs-net`` command of the same name with every argument
unchanged, ``--help`` included. The network commands and ``device``, ``key``,
``policy``, ``dns``, and ``route`` call the Ravenstash API (``dns status`` runs
``rvs-net dns status``).
"""

from typing import TYPE_CHECKING

import typer  # noqa: TC002 - Typer resolves command annotations at runtime.

from ..code.cli import CodeTyper
from . import client_program, device, dns, install, key, policy, route, up
from . import network as network_commands
from .client_program import ForwardCommand, forwarded
from .errors import net_command


if TYPE_CHECKING:
    from collections.abc import Callable


app = CodeTyper(
    name="net",
    help=(
        "Join this device to Ravenstash private networks, and manage networks, devices, "
        "registration keys, and access policies."
    ),
)


# The network commands come first: `rvs net create|list|get|set|delete`.
for _name, _function in network_commands.COMMANDS:
    app.command(_name)(_function)
app.command("install")(install.net_install)
app.command("up", cls=up.UpCommand)(up.net_up)


def _forwarder(command: str, summary: str) -> Callable[..., None]:
    @net_command
    def forward(ctx: typer.Context) -> None:
        client_program.run(client_program.client_program(), [command, *forwarded(ctx)])

    forward.__name__ = f"net_{command}"
    forward.__doc__ = f"{summary}\n\nRuns `rvs-net {command}` with the same arguments."
    return forward


_FORWARDED_COMMANDS = (
    ("down", "Disconnect this device from its private network; it stays registered."),
    ("switch", "Switch this device to another network it joined; --list shows them."),
    ("status", "Show this device's private network connection and its peers."),
    ("ping", "Ping a peer by name or address, over the private network."),
    ("netcheck", "Check this device's network conditions for Private Networks."),
    ("ip", "Show this device's private network addresses, or a peer's."),
    ("serve", "Show a port, folder, or text of this device to the private network."),
    ("cert", "Get an HTTPS certificate for this device's HTTPS name, as files."),
    ("logout", "Sign this device out of its private network and remove its key."),
)

for _command, _summary in _FORWARDED_COMMANDS:
    app.command(
        _command,
        cls=ForwardCommand,
        context_settings={"help_option_names": []},
        add_help_option=False,
    )(_forwarder(_command, _summary))

app.add_typer(device.app, name="device")
app.add_typer(key.app, name="key")
app.add_typer(policy.app, name="policy")
app.add_typer(dns.app, name="dns")
app.add_typer(route.app, name="route")


def command_names() -> list[str]:
    """Every command of `rvs net`, for tests and documentation checks."""
    return [
        *(name for name, _ in network_commands.COMMANDS),
        "install",
        "up",
        *(name for name, _ in _FORWARDED_COMMANDS),
        "device",
        "key",
        "policy",
        "dns",
        "route",
    ]


__all__ = ["app", "command_names"]

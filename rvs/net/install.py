"""`rvs net install`: install the Private Networks client on this Linux device.

The command stays thin, so that the other `rvs net` commands start without
loading the installer: :mod:`.installer` runs it, :mod:`.install_plan` detects the
system and plans the steps, and :mod:`.install_trust` holds the pinned keys.
"""

import typer

from ..code.cli import yes_option
from .errors import net_command


@net_command
def net_install(
    track: str = typer.Option(
        "stable", "--track", metavar="TRACK", help="Release track: stable or unstable."
    ),
    tray: bool = typer.Option(
        False, "--tray", help="Also install the desktop tray (deb, rpm, and Arch packages)."
    ),
    method: str = typer.Option(
        "auto",
        "--method",
        metavar="METHOD",
        help="auto, apt, dnf, zypper, apk, pacman, or archive (the signed release archive).",
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Show the plan; download and change nothing."
    ),
    yes: bool = yes_option("Run the plan without asking."),
) -> None:
    """Install the Private Networks client on this Linux device: rvs-net and its service, rvs-netd.

    Detects the distribution and architecture, adds the signed Private Networks package
    repository with its key (checked against the key this CLI pins), installs the
    packages, and enables and starts rvs-netd. Shows every step that runs as root
    and asks first; --yes runs them without asking, --dry-run only shows them.
    On a device with the client, only finishes what an earlier install left undone.
    Then join a network with the `net up` command.
    """
    from . import installer

    installer.install(track=track, tray=tray, method=method, dry_run=dry_run, yes=yes)


__all__ = ["net_install"]

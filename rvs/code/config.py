"""`rvs code config`: the saved ``git_protocol`` preference, as `gh config` keeps it.

The value lives in ``~/.rvs/config.toml`` as a top-level ``git_protocol`` key,
one value for every profile. It needs no sign-in.
"""

import typer

from .. import config as cfg_mod
from .. import output
from .cli import CodeTyper
from .errors import UsageError, code_command


GIT_PROTOCOL_KEY = "git_protocol"
KEYS = (GIT_PROTOCOL_KEY,)

app = CodeTyper(
    name="config",
    help="Display or change Git hosting settings (git_protocol: https or ssh).",
)


def _check_key(key: str) -> None:
    if key not in KEYS:
        raise UsageError(
            f'Unknown configuration key "{key}".',
            hint=f"Supported keys: {', '.join(KEYS)}.",
            details={"keys": list(KEYS)},
        )


@app.command("get")
@code_command
def config_get(key: str = typer.Argument(..., metavar="KEY", help="git_protocol")) -> None:
    """Print the value of a configuration key (git_protocol is https when unset)."""
    _check_key(key)
    output.value(cfg_mod.git_protocol(), key=key)


@app.command("set")
@code_command
def config_set(
    key: str = typer.Argument(..., metavar="KEY", help="git_protocol"),
    value: str = typer.Argument(..., metavar="VALUE", help="https or ssh"),
) -> None:
    """Update a configuration key: `rvs code config set git_protocol ssh`."""
    _check_key(key)
    if value not in cfg_mod.GIT_PROTOCOLS:
        raise UsageError(
            f'Failed to set "{key}" to "{value}": valid values are '
            + ", ".join(f"'{item}'" for item in cfg_mod.GIT_PROTOCOLS)
            + ".",
            details={"values": list(cfg_mod.GIT_PROTOCOLS)},
        )
    cfg_mod.set_git_protocol(value)
    if output.is_json():
        output.value(value, key=key)


@app.command("list")
@code_command
def config_list() -> None:
    """Print every configuration key and its value."""
    protocol = cfg_mod.git_protocol()
    if output.is_json():
        output.value(protocol, key=GIT_PROTOCOL_KEY)
        return
    output.console.print(f"{GIT_PROTOCOL_KEY}={protocol}", markup=False, highlight=False)

"""Whether the settings of a run reach the tool.

Most tools get the address of the target in variables. When the program on PATH is a script
that starts the tool in a container, the variables stay outside: the tool then reads its
public registry, without an error and without the rules of the target. So the launcher first
asks the tool for the address that it would use.
"""

import subprocess
from typing import TYPE_CHECKING

from .. import output
from ..publishing import stdin_is_terminal


if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from .adapter import AddressQuestion


_TIMEOUT_SECONDS = 60


def require_settings_arrive(
    tool: str,
    question: AddressQuestion,
    env: Mapping[str, str],
    target: str,
    directory: Path | None,
) -> None:
    """Stop when *tool* answers *question* with another address than that of *target*."""
    try:
        completed = subprocess.run(
            question.command,
            # `docker run -it` needs the terminal. Input from elsewhere is for the command itself.
            stdin=None if stdin_is_terminal() else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=_TIMEOUT_SECONDS,
            env={**env, **question.env},
            cwd=directory,
        )
    except OSError:
        return  # The run itself fails in the same way, and says why.
    except subprocess.TimeoutExpired:
        completed = None
    if completed is None or completed.returncode != 0:
        output.warn(
            f"{tool} did not say which address it would use, so `rvs` cannot tell whether it "
            f"reads from {target}."
        )
        return
    # A tool may write the name of a host in lower case and leave out the standard port.
    if _comparable(question.address) in _comparable(completed.stdout):
        return
    output.fatal(
        f"{tool} does not get the settings of this run, so it would not use {target}. This "
        f"happens when `{question.command[0]}` is a script that starts {tool} in a container. "
        f"Install {tool} on this computer, or let the script hand on its environment variables "
        "and the temporary folder."
    )


def _comparable(text: str) -> str:
    return text.lower().replace(":443/", "/").rstrip("/ \r\n")

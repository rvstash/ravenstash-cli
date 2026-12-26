"""Shell completion of option values that rvs knows without asking the server."""

import re
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Callable, Sequence


# A name that is one word in every shell. A shell puts a completion on the command line as it
# is, so `$(…)` in the name of a file of a stranger's repository would run.
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._+-]*", re.ASCII)


def words(values: Sequence[str]) -> Callable[[str], list[str]]:
    """Complete one of *values*."""

    def complete(incomplete: str) -> list[str]:
        return [value for value in values if value.startswith(incomplete)]

    return complete


def workflow_files(incomplete: str) -> list[str]:
    """Complete the workflow files of the current checkout."""
    from .workflow_files import checkout_files

    return [
        name
        for name in checkout_files()
        if name.startswith(incomplete) and _PLAIN_NAME.fullmatch(name)
    ]

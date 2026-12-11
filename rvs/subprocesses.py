"""Safe environment construction for child processes launched by RVS."""

import os
from typing import TYPE_CHECKING

from .auth.control import CHILD_EXCLUDED_VARIABLES


if TYPE_CHECKING:
    from collections.abc import Mapping


def child_environment(updates: Mapping[str, str] | None = None) -> dict[str, str]:
    """Copy the process environment without anything that can authenticate as rvs.

    The access token, the CI provider's OIDC token, and GitHub's token-request
    variables are removed, so install scripts, tests, and `npm exec` cannot sign
    in through rvs. Wrapped tools receive only their short-lived registry token.
    """
    env = dict(os.environ)
    for variable in CHILD_EXCLUDED_VARIABLES:
        env.pop(variable, None)
    if updates:
        env.update(updates)
    return env


__all__ = ["child_environment"]

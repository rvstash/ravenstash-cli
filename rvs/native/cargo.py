"""Cargo adapter: the command exists, but nothing gives Cargo a target yet."""

from typing import NoReturn

from .. import output
from .adapter import NativeAdapter


class Cargo(NativeAdapter):
    name = "cargo"
    kind = "cargo"

    def command_prefix(self) -> NoReturn:
        # The launcher asks for this first, so nothing has run and no credential exists.
        output.fatal("`rvs cargo` does not work yet in this build of rvs.")

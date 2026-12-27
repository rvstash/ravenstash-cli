"""Composer adapter: the command exists, but nothing gives Composer a target yet."""

from typing import NoReturn

from .. import output
from .adapter import NativeAdapter


class Composer(NativeAdapter):
    name = "composer"
    kind = "composer"

    def command_prefix(self) -> NoReturn:
        # The launcher asks for this first, so nothing has run and no credential exists.
        output.fatal("`rvs composer` does not work yet in this build of rvs.")

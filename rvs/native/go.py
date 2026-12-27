"""Go adapter: the command exists, but nothing gives `go` a target yet."""

from typing import NoReturn

from .. import output
from .adapter import NativeAdapter


class Go(NativeAdapter):
    name = "go"
    kind = "go"

    def command_prefix(self) -> NoReturn:
        # The launcher asks for this first, so nothing has run and no credential exists.
        output.fatal("`rvs go` does not work yet in this build of rvs.")

""".NET adapter: the command exists, but nothing gives `dotnet` a target yet."""

from typing import NoReturn

from .. import output
from .adapter import NativeAdapter


class Dotnet(NativeAdapter):
    name = "dotnet"
    kind = "nuget"

    def command_prefix(self) -> NoReturn:
        # The launcher asks for this first, so nothing has run and no credential exists.
        output.fatal("`rvs dotnet` does not work yet in this build of rvs.")

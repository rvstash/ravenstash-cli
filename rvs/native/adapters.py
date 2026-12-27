"""The registry of wrapped native package managers."""

from typing import TYPE_CHECKING, Literal

from .cargo import Cargo
from .composer import Composer
from .dotnet import Dotnet
from .go import Go
from .maven import Maven
from .npm import Npm
from .pnpm import Pnpm
from .pypi import Build, Pip, Twine, Uv


if TYPE_CHECKING:
    from .adapter import NativeAdapter


NativeTool = Literal[
    "pip", "uv", "twine", "python", "npm", "pnpm", "mvn", "cargo", "dotnet", "go", "composer"
]

ADAPTERS: dict[NativeTool, NativeAdapter] = {
    "pip": Pip(),
    "uv": Uv(),
    "twine": Twine(),
    "python": Build(),
    "npm": Npm(),
    "pnpm": Pnpm(),
    "mvn": Maven(),
    "cargo": Cargo(),
    "dotnet": Dotnet(),
    "go": Go(),
    "composer": Composer(),
}


def adapter_for(tool: NativeTool, python: str | None = None) -> NativeAdapter:
    """Return *tool*'s adapter; *python* is the interpreter `rvs pip --rvs-python` names.

    Only `rvs pip` has that option, so *python* is set only for pip.
    """
    return Pip(interpreter=python) if python is not None else ADAPTERS[tool]

"""The registry of wrapped native package managers."""

from typing import TYPE_CHECKING, Literal

from .maven import Maven
from .npm import Npm
from .pnpm import Pnpm
from .pypi import Build, Pip, Twine, Uv


if TYPE_CHECKING:
    from .adapter import NativeAdapter


NativeTool = Literal["pip", "uv", "twine", "python", "npm", "pnpm", "mvn"]

ADAPTERS: dict[NativeTool, NativeAdapter] = {
    "pip": Pip(),
    "uv": Uv(),
    "twine": Twine(),
    "python": Build(),
    "npm": Npm(),
    "pnpm": Pnpm(),
    "mvn": Maven(),
}


def adapter_for(tool: NativeTool, python: str | None = None) -> NativeAdapter:
    """Return *tool*'s adapter; *python* is the interpreter `rvs pip --rvs-python` names."""
    if python is None:
        return ADAPTERS[tool]
    if tool != "pip":
        raise ValueError(f"rvs {tool} does not take --rvs-python")
    return Pip(interpreter=python)

"""Values shared by the audit readers, the request, and the report."""

from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal


if TYPE_CHECKING:
    from collections.abc import Hashable, Iterable, Mapping
    from pathlib import Path


AuditFormat = Literal["npm", "pypi", "cargo", "nuget", "go", "composer"]
AUDIT_FORMATS: tuple[AuditFormat, ...] = ("npm", "pypi", "cargo", "nuget", "go", "composer")


class ReaderError(ValueError):
    """An input exists but cannot be audited; the message says what to do."""


@dataclass
class Package:
    """One pinned or installed package version found in an input."""

    name: str
    version: str
    direct: bool = False
    dev: bool = False
    optional: bool = False
    # Needed by dev and by optional dependencies: left out only when both are omitted.
    dev_optional: bool = False

    def omitted(self, kinds: frozenset[str]) -> bool:
        """Whether ``--omit`` with these kinds leaves this package out."""
        return (
            ("dev" in kinds and self.dev)
            or ("optional" in kinds and self.optional)
            or (self.dev_optional and {"dev", "optional"} <= kinds)
        )


@dataclass(frozen=True)
class Skipped:
    """A dependency that is listed but not sent, with the reason."""

    name: str
    detail: str


@dataclass
class ReadResult:
    """What one reader found in one input."""

    # The input as the user sees it: a path, or a description of an environment.
    source: str
    packages: list[Package] = field(default_factory=list)
    # Git, path, URL, and editable dependencies: never sent.
    not_from_registry: list[Skipped] = field(default_factory=list)
    # Dependencies without a pinned version, such as `requests>=2` in requirements.txt.
    not_pinned: list[Skipped] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    # The folder of the project it was read in; an SBOM belongs to none.
    folder: Path | None = None


def classify_scopes[Node: Hashable](
    nodes: Iterable[Node],
    edges: Mapping[Node, Iterable[Node]],
    *,
    prod_roots: Iterable[Node],
    optional_roots: Iterable[Node] = (),
    dev_roots: Iterable[Node] = (),
) -> dict[Node, tuple[bool, bool]]:
    """Return ``(dev, optional)`` for every node of a dependency graph.

    A node reachable from a production root is neither; one reachable only from
    optional roots is optional; one reachable only from development roots is
    dev. Nodes no root reaches keep both flags false: without a reachable root
    the reader cannot tell, and an audit must not hide them under ``--omit dev``.
    """

    def reach(roots: Iterable[Node]) -> set[Node]:
        seen: set[Node] = set()
        queue = deque(roots)
        while queue:
            node = queue.popleft()
            if node in seen:
                continue
            seen.add(node)
            queue.extend(edges.get(node, ()))
        return seen

    prod = reach(prod_roots)
    optional = reach(optional_roots) - prod
    dev = reach(dev_roots) - prod - optional
    return {node: (node in dev, node in optional) for node in nodes}

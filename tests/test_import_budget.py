"""The import cost of `rvs` and of the `rvs secrets run` path.

`python -X importtime` lists every module a start imports. The test counts
them, which, unlike wall time, does not depend on the runner's speed, and
checks that the modules only some commands need are loaded inside those
commands.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


BUDGET = json.loads(
    (Path(__file__).parent / "fixtures" / "import-budget.json").read_text(encoding="utf-8")
)


def imported(statement: str) -> list[str]:
    """The modules *statement* imports in a fresh interpreter, in import order."""
    environment = {
        name: value for name, value in os.environ.items() if not name.startswith("PYTHON")
    }
    result = subprocess.run(
        [sys.executable, "-X", "importtime", "-c", statement],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    )
    modules: list[str] = []
    for line in result.stderr.splitlines():
        parts = line.removeprefix("import time:").split("|")
        if not line.startswith("import time:") or len(parts) != 3:
            continue
        if parts[1].strip().isdigit():  # the header line holds column names
            modules.append(parts[2].strip())
    return modules


@pytest.mark.parametrize("name", list(BUDGET["imports"]))
def test_imports_stay_within_the_budget(name: str) -> None:
    entry = BUDGET["imports"][name]
    modules = imported(entry["statement"])
    limit = int(entry["modules"] * (1 + BUDGET["tolerance"]))

    assert modules, "python -X importtime printed nothing"
    assert len(modules) <= limit, (
        f"`{name}` imports {len(modules)} modules; the budget is {entry['modules']} "
        f"(+{BUDGET['tolerance']:.0%} = {limit}). Import the new dependency inside the "
        "command that needs it, or raise the budget in tests/fixtures/import-budget.json."
    )
    loaded = sorted(set(BUDGET["deferred"]) & set(modules))
    assert loaded == [], f"`{name}` imports {loaded} at start; load them where they are used"

"""`rvs ci check`: ask Ravenstash whether workflow files are valid, before a commit.

The files of the working copy travel as they are, each together with the
workflows of the same checkout it calls, so that inputs and secrets passed to
them are checked too. Nothing is stored and nothing runs.

A checkout can come from anybody, so neither a call nor a link in it makes
rvs send another file, such as ``.env`` or ``.git/config``.
"""

import functools
import json
from pathlib import Path
from typing import Any

import typer

from .. import output
from ..code import fields, gitlocal
from ..code.cli import account_option, profile_option, repo_option
from ..code.discussion import print_line
from ..identity import COMMAND
from . import context as ci_context
from .completion import workflow_files as complete_files
from .context import WORKFLOW_FOLDERS, CiContext
from .errors import CodeError, UsageError, ci_command, problem_line
from .fields import CHECK_FIELDS
from .workflow_files import SUFFIXES, workflow_files, workflow_folder


# What one request may hold, less than the API's 1 MiB for the JSON around the files.
MAX_REQUEST_BYTES = 1_000_000
MAX_REQUEST_FILES = 100


def _checkout() -> Path:
    root = gitlocal.checkout_root()
    if root is None:
        raise UsageError(f"Not in a Git checkout; {COMMAND} ci check reads the files of one.")
    return root.resolve()


def _selected(root: Path, arguments: list[str]) -> list[str]:
    """The paths to check, from the root of the checkout."""
    if not arguments:
        found = workflow_files(root)
        if not found:
            raise CodeError(
                f"No workflow files in {' or '.join(WORKFLOW_FOLDERS)}.", code="NoWorkflowFiles"
            )
        return [path.relative_to(root).as_posix() for path in found]
    folder = workflow_folder(root)
    paths: dict[str, None] = {}
    for argument in arguments:
        path = Path(argument)
        if not path.is_file() and path.name == argument and folder is not None:
            # A bare file name names a workflow, as elsewhere in `rvs ci`.
            path = folder / argument
        if path.is_symlink():
            raise UsageError(f"{argument} is a link, which CI does not follow.")
        if not path.is_file():
            raise UsageError(f"{argument} is not a file.")
        if path.suffix not in SUFFIXES:
            raise UsageError(f"{argument} is not a {' or '.join(SUFFIXES)} file.")
        try:
            found = path.resolve().relative_to(root)
        except ValueError:
            raise UsageError(f"{argument} is outside of this checkout.") from None
        if found.parent.as_posix() not in WORKFLOW_FOLDERS:
            # The answer for any other file would be "valid", whatever it holds.
            raise UsageError(
                f"{argument} is not directly in {' or '.join(WORKFLOW_FOLDERS)}, "
                "where CI reads workflow files."
            )
        paths[found.as_posix()] = None
    return list(paths)


def _too_large(path: str) -> CodeError:
    return CodeError(
        f"{path} is too large to check, with the workflows it calls.", code="FileTooLarge"
    )


def _read(root: Path, path: str) -> str:
    try:
        if (root / path).stat().st_size > MAX_REQUEST_BYTES:
            raise _too_large(path)
        return (root / path).read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise CodeError(f"{path} is not UTF-8 text.", code="InvalidWorkflow") from None
    except OSError as exc:
        raise CodeError(f"Could not read {path} ({exc.strerror}).", code="ReadFailed") from None


@functools.cache
def _called(content: str) -> tuple[str, ...]:
    """The files that *content* calls (``uses: ./...`` of a job), also those that do not exist."""
    import yaml

    try:
        # Only strings, lists, and mappings: a value of another type may be written wrongly.
        document = yaml.load(content, Loader=yaml.BaseLoader)
    except yaml.YAMLError, ValueError, RecursionError:
        # Ravenstash says what is wrong with the file, with line and column.
        return ()
    jobs = document.get("jobs") if isinstance(document, dict) else None
    found: list[str] = []
    for job in jobs.values() if isinstance(jobs, dict) else ():
        uses = job.get("uses") if isinstance(job, dict) else None
        if not isinstance(uses, str) or not uses.startswith("./"):
            continue
        path = uses.removeprefix("./")
        folder, _, name = path.rpartition("/")
        # Ravenstash refuses a call of any other file.
        if folder in WORKFLOW_FOLDERS and name.endswith(SUFFIXES):
            found.append(path)
    return tuple(dict.fromkeys(found))


def _is_here(root: Path, path: str) -> bool:
    """Whether *path* is a file of the checkout, and reached without a link."""
    target = root / path
    return target.is_file() and target.resolve() == target


def _with_called(root: Path, path: str, known: dict[str, str]) -> list[str]:
    """*path* and every workflow it calls, directly or not; *known* keeps the contents."""
    found = [path]
    for current in found:
        if current not in known:
            known[current] = _read(root, current)
        found += [
            name for name in _called(known[current]) if name not in found and _is_here(root, name)
        ]
    return found


def _missing_calls(root: Path, path: str, contents: dict[str, str]) -> dict[str, dict[str, Any]]:
    """An error for each file that *path* calls, directly or not, and the checkout does not have.

    Ravenstash reads such a file from the default branch, where it may still be.
    """
    return {
        name: {
            "code": "called_workflow_missing",
            "message": f"It calls {name}, which is not a file of this checkout.",
            "path": current,
        }
        for current in _with_called(root, path, contents)
        for name in _called(contents[current])
        if not _is_here(root, name)
    }


def _size(path: str, content: str) -> int:
    return len(json.dumps({"path": path, "content": content}).encode()) + 2


def _requests(root: Path, paths: list[str]) -> tuple[list[list[str]], dict[str, str]]:
    """Which files travel together: a file never without those it calls."""
    contents: dict[str, str] = {}
    batches: list[list[str]] = []
    current: dict[str, None] = {}
    size = 0
    for path in paths:
        group = _with_called(root, path, contents)
        needed = sum(_size(name, contents[name]) for name in group if name not in current)
        too_many = len(current | dict.fromkeys(group)) > MAX_REQUEST_FILES
        if current and (too_many or size + needed > MAX_REQUEST_BYTES):
            batches.append(list(current))
            current, size = {}, 0
            needed = sum(_size(name, contents[name]) for name in group)
        if needed > MAX_REQUEST_BYTES:
            raise _too_large(path)
        current |= dict.fromkeys(group)
        size += needed
    batches.append(list(current))
    return batches, contents


def check_files(ci: CiContext, root: Path, paths: list[str]) -> list[dict[str, Any]]:
    """The result of each of *paths*, in their order."""
    batches, contents = _requests(root, paths)
    results: dict[str, dict[str, Any]] = {}
    for batch in batches:
        files = [{"path": path, "content": contents[path]} for path in batch]
        answer = ci.client.post(ci.path("check"), json={"files": files}, idempotent=True).json()
        for item in answer.get("items") or []:
            results.setdefault(str(item.get("path")), item)
    missing = [path for path in paths if path not in results]
    if missing:
        raise ValueError(f"no result for {missing[0]}")
    for path in paths:
        errors = results[path].get("errors") or []
        said = "\n".join(str(problem.get("message")) for problem in errors)
        more = [
            problem
            for name, problem in _missing_calls(root, path, contents).items()
            if name not in said
        ]
        if more:
            results[path] |= {"errors": [*errors, *more], "valid": False}
    return [results[path] for path in paths]


@ci_command
def check(
    files: list[str] | None = typer.Argument(
        None,
        metavar="[FILE]...",
        help="Workflow files. Default: every workflow file of the checkout.",
        autocompletion=complete_files,
    ),
    json_fields: str | None = fields.json_option(),
    repo: str | None = repo_option(),
    account: str | None = account_option(),
    profile: str | None = profile_option(),
) -> None:
    """Check workflow files of the working copy, before you commit them.

    Each error is printed as PATH:LINE:COLUMN: MESSAGE. Exits with status 1
    when a file is not valid.
    """
    selection = fields.selection(json_fields, CHECK_FIELDS)
    root = _checkout()
    paths = _selected(root, files or [])
    ci = ci_context.select(repo, account, profile)
    results = check_files(ci, root, paths)
    if selection.active:
        selection.emit_list(results)
    else:
        for item in results:
            for problem in item.get("errors") or []:
                print_line(problem_line(problem, path=item.get("path")))
            for problem in item.get("notes") or []:
                print_line(f"note: {problem_line(problem, path=item.get('path'))}")
    invalid = sum(not item.get("valid") for item in results)
    count = f"{len(results)} workflow file{'' if len(results) == 1 else 's'}"
    if invalid:
        if not selection.active:
            output.error(f"{invalid} of {count} {'is' if invalid == 1 else 'are'} not valid.")
        raise typer.Exit(1)
    if not selection.active:
        output.success(f"{count} checked: valid")

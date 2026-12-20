"""The git side of `rvs code pr`: remotes, the push check, commit text, and checkout.

rvs pushes no commits. `pr create` reads the remote-tracking branches git
already has, as gh does, and stops with the `git push` command to run when the
branch is not on a Ravenstash Git remote or the remote lacks some of its
commits. The one push rvs makes is `git push REMOTE --delete BRANCH` for
`pr close --delete-branch`, which the API cannot do yet.
Remotes are matched to Git repositories by their configured URL (before any
``url.*.insteadOf`` rewrite) and by the URL git uses.
"""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .. import output
from ..identity import COMMAND
from . import diffs, gitlocal
from .errors import CodeError, UsageError
from .selectors import RepoSelector, remote_selectors, stable_path


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from .meta import GitHosts


BRANCH_NOT_PUSHED = "BranchNotPushed"


@dataclass(frozen=True)
class CodeRemote:
    name: str
    url: str
    selector: RepoSelector


def code_remotes(hosts: GitHosts, cwd: str | Path | None = None) -> list[CodeRemote]:
    """The checkout's remotes on a Ravenstash Git host, ``origin`` first."""
    found = [
        CodeRemote(remote.name, remote.fetch_url, selector)
        for remote, selector in remote_selectors(gitlocal.remotes(cwd) or [], hosts)
    ]
    found.sort(key=lambda remote: remote.name != "origin")
    return found


def names_repository(selector: RepoSelector, repository: dict[str, Any]) -> bool:
    """Whether a remote's selector names *repository* (by path or stable reference)."""
    realm = repository.get("namespace", {}).get("realm")
    if selector.realm is not None and realm is not None and selector.realm != realm:
        return False
    path = selector.path.casefold()
    full = f"{repository['namespace']['name']}/{repository['name']}".casefold()
    return path in {full, stable_path(repository).casefold()}


def remote_for(
    repository: dict[str, Any],
    remotes: list[CodeRemote],
    *,
    preferred: str | None = None,
) -> CodeRemote | None:
    """The remote of *repository*: *preferred* when it matches, else ``origin``, else the first."""
    matching = [remote for remote in remotes if names_repository(remote.selector, repository)]
    for remote in matching:
        if remote.name == preferred:
            return remote
    return matching[0] if matching else None


def ref_oid(ref: str, cwd: str | Path | None = None) -> str | None:
    return gitlocal.resolve_commit(ref, cwd)


def is_ancestor(ancestor: str, descendant: str, cwd: str | Path | None = None) -> bool:
    completed = gitlocal.run_git(
        ["merge-base", "--is-ancestor", ancestor, descendant], cwd=cwd, check=False
    )
    return completed.returncode == 0


def branch_exists(branch: str, cwd: str | Path | None = None) -> bool:
    return ref_oid(f"refs/heads/{branch}", cwd) is not None


# ── pr create: the pushed head ───────────────────────────────────────────────


@dataclass(frozen=True)
class PushedHead:
    remote: CodeRemote
    branch: str


def _push_first(remote: str, message: str) -> CodeError:
    command = f"git push -u {remote} HEAD"
    return CodeError(
        f"{message}; push first: `{command}`",
        code=BRANCH_NOT_PUSHED,
        hint=f"{COMMAND} never pushes. Push the branch, then run this command again.",
        details={"push_command": command},
    )


def pushed_head(
    branch: str,
    remotes: list[CodeRemote],
    *,
    preferred: str | None = None,
    cwd: str | Path | None = None,
) -> PushedHead:
    """Find where *branch* is pushed: its upstream, else a Code remote's same-named branch.

    The remote-tracking branch must hold every commit of ``HEAD``; otherwise,
    or when there is none, raise ``BranchNotPushed`` with the push command.
    """
    head = gitlocal.head_commit(cwd)
    if head is None:
        raise UsageError("This checkout has no commits yet.")
    by_name = {remote.name: remote for remote in remotes}
    upstream = gitlocal.branch_upstream(branch, cwd)
    if upstream is not None and upstream[0] in by_name:
        candidates = [(by_name[upstream[0]], upstream[1])]
    else:
        ordered = sorted(remotes, key=lambda remote: (remote.name != preferred, remote.name))
        candidates = [(remote, branch) for remote in ordered]
    behind: tuple[CodeRemote, str] | None = None
    for remote, remote_branch in candidates:
        oid = ref_oid(f"refs/remotes/{remote.name}/{remote_branch}", cwd)
        if oid is None:
            continue
        if oid == head or is_ancestor(head, oid, cwd):
            return PushedHead(remote, remote_branch)
        behind = behind or (remote, remote_branch)
    if behind is not None:
        remote, remote_branch = behind
        raise _push_first(
            remote.name,
            f"{remote.name}/{remote_branch} lacks commits of the current branch {branch}",
        )
    if not remotes:
        raise _push_first(
            "origin", f"This checkout has no remote on a Ravenstash Git host for {branch}"
        )
    target = candidates[0][0].name
    raise _push_first(target, f"The current branch {branch} is not pushed to {target}")


# ── pr create --fill ─────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Commit:
    subject: str
    body: str


def base_commit(base: str, remotes: list[CodeRemote], cwd: str | Path | None = None) -> str | None:
    """The base branch as git knows it: a Code remote's copy, else the local branch."""
    for remote in remotes:
        oid = ref_oid(f"refs/remotes/{remote.name}/{base}", cwd)
        if oid is not None:
            return oid
    return ref_oid(f"refs/heads/{base}", cwd)


def commits_since(base_oid: str, tip: str = "HEAD", cwd: str | Path | None = None) -> list[Commit]:
    """The commits of *tip* that *base_oid* lacks, oldest first."""
    listing = gitlocal.run_git(
        ["log", "--reverse", "--format=%s%x1f%b%x1e", f"{base_oid}..{tip}", "--"], cwd=cwd
    ).stdout
    commits: list[Commit] = []
    for record in listing.split("\x1e"):
        record = record.strip("\n")
        if not record:
            continue
        subject, _, body = record.partition("\x1f")
        commits.append(Commit(subject.strip(), body.strip()))
    return commits


def humanize(branch: str) -> str:
    """gh's default title for several commits: the branch name with ``-`` and ``_`` as spaces."""
    return branch.replace("-", " ").replace("_", " ")


def fill_text(
    commits: list[Commit], branch: str, *, first: bool = False, verbose: bool = False
) -> tuple[str, str]:
    """gh's ``--fill`` title and body: one commit's subject and body, or a list of subjects."""
    if not commits:
        return humanize(branch), ""
    if first or (len(commits) == 1 and not verbose):
        return commits[0].subject, commits[0].body
    title = commits[0].subject if len(commits) == 1 else humanize(branch)
    if verbose:
        body = "\n\n".join(f"**{commit.subject}**\n\n{commit.body}".rstrip() for commit in commits)
    else:
        body = "\n".join(f"- {commit.subject}" for commit in commits)
    return title, body


# ── pr checkout ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class CheckoutPlan:
    """Where the head comes from and the local branch it goes to."""

    source: str  # a remote name or a URL
    ref: str  # the ref fetched from it: refs/heads/<head> or refs/pull/<n>/head
    branch: str
    remote_branch: str | None  # set when *source* is a remote with a tracking ref
    merge_ref: str


def checkout(
    plan: CheckoutPlan,
    *,
    detach: bool,
    force: bool,
    submodules: bool,
    worktree: str | None = None,
    cwd: str | Path | None = None,
) -> None:
    """Fetch the head and switch to it; a failing git ends rvs with git's own status.

    With *worktree*, the head is checked out in a new worktree at that path and
    the current one is left as it is.
    """
    if worktree is not None:
        _checkout_worktree(
            plan, worktree, detach=detach, force=force, submodules=submodules, cwd=cwd
        )
        return
    run = gitlocal.run_git_or_exit
    if plan.remote_branch is not None:
        tracking = f"refs/remotes/{plan.source}/{plan.remote_branch}"
        run(["fetch", plan.source, f"+{plan.ref}:{tracking}"], cwd=cwd)
        if detach:
            run(["checkout", "--detach", tracking], cwd=cwd)
        elif branch_exists(plan.branch, cwd):
            run(["checkout", plan.branch], cwd=cwd)
            run(
                ["reset", "--hard", tracking] if force else ["merge", "--ff-only", tracking],
                cwd=cwd,
            )
        else:
            run(["checkout", "-b", plan.branch, "--no-track", tracking], cwd=cwd)
            gitlocal.run_git(["config", f"branch.{plan.branch}.remote", plan.source], cwd=cwd)
            gitlocal.run_git(["config", f"branch.{plan.branch}.merge", plan.merge_ref], cwd=cwd)
    else:
        current = gitlocal.current_branch(cwd)
        if detach or current == plan.branch:
            run(["fetch", plan.source, plan.ref], cwd=cwd)
            if detach:
                run(["checkout", "--detach", "FETCH_HEAD"], cwd=cwd)
            else:
                run(
                    ["reset", "--hard", "FETCH_HEAD"]
                    if force
                    else ["merge", "--ff-only", "FETCH_HEAD"],
                    cwd=cwd,
                )
        else:
            prefix = "+" if force else ""
            run(["fetch", plan.source, f"{prefix}{plan.ref}:refs/heads/{plan.branch}"], cwd=cwd)
            run(["checkout", plan.branch], cwd=cwd)
        if not detach:
            gitlocal.run_git(["config", f"branch.{plan.branch}.remote", plan.source], cwd=cwd)
            gitlocal.run_git(["config", f"branch.{plan.branch}.merge", plan.merge_ref], cwd=cwd)
    if submodules:
        run(["submodule", "sync", "--recursive"], cwd=cwd)
        run(["submodule", "update", "--init", "--recursive"], cwd=cwd)


def _checkout_worktree(
    plan: CheckoutPlan,
    path: str,
    *,
    detach: bool,
    force: bool,
    submodules: bool,
    cwd: str | Path | None = None,
) -> None:
    """gh's ``--worktree``: the local branch is set to the head without a checkout, then
    ``git worktree add`` checks it out at *path*."""
    run = gitlocal.run_git_or_exit
    prefix = "+" if force else ""
    if plan.remote_branch is not None:
        start = f"refs/remotes/{plan.source}/{plan.remote_branch}"
        run(["fetch", plan.source, f"+{plan.ref}:{start}"], cwd=cwd)
    elif detach:
        run(["fetch", plan.source, plan.ref], cwd=cwd)
        start = "FETCH_HEAD"
    else:
        # Only a fast-forward without --force; git refuses a branch checked out elsewhere.
        run(["fetch", plan.source, f"{prefix}{plan.ref}:refs/heads/{plan.branch}"], cwd=cwd)
        start = f"refs/heads/{plan.branch}"
    if detach:
        run(["worktree", "add", "--detach", path, start], cwd=cwd)
    else:
        if plan.remote_branch is not None:
            # The same rule for an existing branch: fast-forward, or reset with --force.
            run(["fetch", ".", f"{prefix}{start}:refs/heads/{plan.branch}"], cwd=cwd)
        run(["worktree", "add", path, plan.branch], cwd=cwd)
        gitlocal.run_git(["config", f"branch.{plan.branch}.remote", plan.source], cwd=cwd)
        gitlocal.run_git(["config", f"branch.{plan.branch}.merge", plan.merge_ref], cwd=cwd)
    if submodules:
        run(["submodule", "sync", "--recursive"], cwd=path)
        run(["submodule", "update", "--init", "--recursive"], cwd=path)


# ── pr diff ──────────────────────────────────────────────────────────────────


def has_commit(oid: str, cwd: str | Path | None = None) -> bool:
    completed = gitlocal.run_git(["cat-file", "-e", f"{oid}^{{commit}}"], cwd=cwd, check=False)
    return completed.returncode == 0


def local_diff(
    base_oid: str,
    head_oid: str,
    *,
    name_only: bool,
    patch: bool,
    color: str,
    exclude: Sequence[str] = (),
    cwd: str | Path | None = None,
) -> str:
    """The pull request's changes from local commits, as git prints them.

    Files matching an *exclude* pattern (see :func:`diffs.excluded`) are left
    out, a renamed file when either of its paths matches, wherever in the
    checkout rvs runs.
    """
    if patch:
        args = ["format-patch", "--stdout", f"--color={color}", f"{base_oid}..{head_oid}"]
    elif name_only:
        args = ["diff", "--name-only", base_oid, head_oid]
    else:
        args = ["diff", f"--color={color}", base_oid, head_oid]
    if exclude:
        left_out = [
            path
            for paths in _changed_paths(base_oid, head_oid, cwd=cwd)
            if any(diffs.path_excluded(path, exclude) for path in paths)
            for path in paths
        ]
        if left_out:
            # Pathspecs are relative to the working directory unless they say :(top).
            args += ["--", ":(top)", *(f":(top,exclude,literal){path}" for path in left_out)]
    return gitlocal.run_git(args, cwd=cwd).stdout


def _changed_paths(
    base_oid: str, head_oid: str, *, cwd: str | Path | None = None
) -> list[tuple[str, ...]]:
    """The paths of each changed file, from the top of the tree: a rename or copy has two."""
    words = gitlocal.run_git(
        ["diff", "--name-status", "-z", base_oid, head_oid], cwd=cwd
    ).stdout.split("\0")
    changed: list[tuple[str, ...]] = []
    index = 0
    while index < len(words) and words[index]:
        count = 2 if words[index][:1] in {"R", "C"} else 1
        changed.append(tuple(words[index + 1 : index + 1 + count]))
        index += 1 + count
    return changed


# ── pr merge --delete-branch ─────────────────────────────────────────────────


def delete_local_branch(
    branch: str,
    head_oid: str,
    base: str,
    remote: str | None,
    cwd: str | Path | None = None,
) -> str | None:
    """Delete the merged head branch locally, switching to *base* first if it is checked out.

    A local branch with commits the pull request lacks is kept. Returns the
    branch switched to, or ``None``.
    """
    tip = ref_oid(f"refs/heads/{branch}", cwd)
    if tip is None:
        return None
    if tip != head_oid and not is_ancestor(tip, head_oid, cwd):
        output.warn(f"Kept local branch {branch}: it has commits the pull request lacks.")
        return None
    switched: str | None = None
    if gitlocal.current_branch(cwd) == branch:
        if branch_exists(base, cwd):
            gitlocal.run_git(["checkout", "--quiet", base], cwd=cwd)
        elif remote is not None and ref_oid(f"refs/remotes/{remote}/{base}", cwd) is not None:
            gitlocal.run_git(
                ["checkout", "--quiet", "-b", base, "--track", f"{remote}/{base}"], cwd=cwd
            )
        else:
            output.warn(f"Kept local branch {branch}: there is no local {base} to switch to.")
            return None
        switched = base
    gitlocal.run_git(["branch", "-D", branch], cwd=cwd)
    return switched


# ── pr close --delete-branch ─────────────────────────────────────────────────


def delete_closed_head(branch: str, head_oid: str, cwd: str | Path | None = None) -> bool:
    """Delete a closed pull request's local head branch; whether it was deleted.

    It is kept when it is checked out, or when it has commits the pull
    request lacks (or git cannot tell), and a warning says so.
    """
    tip = ref_oid(f"refs/heads/{branch}", cwd)
    if tip is None:
        return False
    if gitlocal.current_branch(cwd) == branch:
        output.warn(f"Kept local branch {branch}: it is checked out.")
        return False
    if tip != head_oid and not (head_oid and is_ancestor(tip, head_oid, cwd)):
        output.warn(f"Kept local branch {branch}: it has commits the pull request lacks.")
        return False
    gitlocal.run_git(["branch", "-D", branch], cwd=cwd)
    return True


def delete_remote_branch(
    destination: str, branch: str, cwd: str | Path | None = None
) -> str | None:
    """Run ``git push DESTINATION --delete BRANCH``; git's error text when it fails, else ``None``.

    git signs in as for any push, through the credential helper it is set up with.
    """
    completed = gitlocal.run_git(
        ["push", "--quiet", destination, "--delete", f"refs/heads/{branch}"], cwd=cwd, check=False
    )
    if completed.returncode == 0:
        return None
    lines = [line.strip() for line in completed.stderr.splitlines() if line.strip()]
    # The server's own words (a branch rule, a missing sign-in) say most; else git's last line.
    said = [line.removeprefix("remote:").strip() for line in lines if line.startswith("remote:")]
    said = [line for line in said if line]
    if said:
        return " ".join(said)
    return lines[-1] if lines else f"git push ended with status {completed.returncode}"

"""gh flags that `rvs code` refuses on purpose, each with its reason and what to do instead.

A script written for gh may pass a flag that rvs has no counterpart for. Click
would answer a bare "No such option"; :class:`~rvs.code.cli.CodeCommand` looks
the flag up here first and refuses it as a usage error (exit 2) that says why
and what to use. Keys are command paths under `rvs code` (``("repo", "fork")``)
or at the top level (``("gpg-key", "add")``, ``("ci", "run", "list")``), as gh names them.
"""

from typing import NamedTuple

from ..identity import COMMAND


class Refusal(NamedTuple):
    reason: str
    hint: str | None = None


_TEMPLATE = Refusal(f"{COMMAND} has no Go templates", "Format the --json output with --jq.")
_ATTACH = Refusal(
    "attaching files from the command line is not supported",
    "Attach images and videos in the browser.",
)
_PROJECTS = Refusal("Code has no projects")
_TYPES = Refusal("Code has no issue types", "Use labels.")
_DEPENDENCIES = Refusal("Code has no issue dependencies", "Mention the other issue in a comment.")
_SUB_ISSUES = Refusal("Code has no sub-issues", "Mention the other issue in a comment.")
_RECOVER = Refusal(
    f"{COMMAND} keeps nothing from a failed create", "Run the command again with your text."
)
_APP = Refusal("Code has no GitHub Apps", "Filter by the app's handle with --author.")
_WIKI = Refusal("Code has no wikis", "Keep documentation in the Git repository.")
_DISCUSSIONS = Refusal("Code has no Discussions")
_TEMPLATE_REPOSITORIES = Refusal("Code has no template repositories")
_SECURITY = Refusal("Code has no security features to switch per Git repository")
_VERIFY_TAG = Refusal(
    f"{COMMAND} does not check the tag before the release",
    "Check it with `git ls-remote --tags <remote> TAG`.",
)
_CI_APP = Refusal("CI has one kind of secret and variable, those that jobs get", "Drop --app.")
_CI_USER = Refusal("CI has no secrets of a person", "Use --repo, --env, or --org.")
_HOST = Refusal("one git_protocol applies to every profile and Git host", "Drop --host.")

_SEARCH_PULLS = Refusal(
    "Code has no search syntax yet",
    "Filter with --state, --base, --head, --author, --assignee, --label, and --draft.",
)
_SEARCH_ISSUES = Refusal(
    "Code has no search syntax yet",
    "Filter with --state, --label, --assignee, --author, --mention, and --milestone.",
)

REFUSED: dict[tuple[str, ...], dict[str, Refusal]] = {
    # The gh flags rvs refuses on purpose.
    ("api",): {
        "--allow-escape-sequences": Refusal(
            f"in a terminal, {COMMAND} replaces control characters in the response",
            "Send the output to a file or a pipe to get it exactly as received.",
        ),
        "--cache": Refusal(f"{COMMAND} keeps no response cache", "Drop --cache."),
        "--hostname": Refusal("the profile names the Ravenstash API", "Use --profile."),
        "--preview": Refusal("the Ravenstash API has no previews", "Drop --preview."),
        "--silent": Refusal(
            f"{COMMAND} always prints the response body", "Send the output to the null device."
        ),
        "--slurp": Refusal(
            "--paginate prints each page as it comes", "Combine the pages with `jq -s`."
        ),
        "--template": _TEMPLATE,
        "--verbose": Refusal(
            f"{COMMAND} never prints the request, which carries your credential",
            "Use --include for the status line and the response headers.",
        ),
    },
    ("browse",): {
        "--actions": Refusal(
            "Code has no Actions",
            f"Open a CI run with `{COMMAND} ci run view --web`, or the checks of a pull request "
            f"with `{COMMAND} code pr checks --web`.",
        ),
        "--projects": _PROJECTS,
        "--wiki": _WIKI,
    },
    ("ci", "cache", "list"): {"--template": _TEMPLATE},
    ("ci", "run", "list"): {"--template": _TEMPLATE},
    ("ci", "run", "view"): {"--template": _TEMPLATE},
    ("ci", "secret", "delete"): {"--app": _CI_APP, "--user": _CI_USER},
    ("ci", "secret", "list"): {"--app": _CI_APP, "--template": _TEMPLATE, "--user": _CI_USER},
    ("ci", "secret", "set"): {
        "--app": _CI_APP,
        "--no-store": Refusal(
            f"{COMMAND} has no encrypted form of a value to print", "Drop --no-store."
        ),
        "--user": _CI_USER,
    },
    ("ci", "variable", "get"): {"--template": _TEMPLATE},
    ("ci", "variable", "list"): {"--template": _TEMPLATE},
    ("ci", "workflow", "list"): {"--template": _TEMPLATE},
    ("config", "get"): {"--host": _HOST},
    ("config", "set"): {"--host": _HOST},
    ("config", "list"): {"--host": _HOST},
    ("auth", "setup-git"): {
        "--force": Refusal(
            f"{COMMAND} configures only the Git hosts the profile knows",
            "Drop --force; --host takes one of them.",
        )
    },
    ("gpg-key", "add"): {
        "--title": Refusal(
            "Ravenstash names a GPG key by its key ID and emails, and keeps no title",
            "Drop --title.",
        )
    },
    ("repo", "fork"): {
        "--default-branch-only": Refusal(
            "a Code fork copies every branch",
            "Delete the branches you do not need after forking "
            "(`git push <fork remote> --delete BRANCH`).",
        )
    },
    # Features Code does not have.
    ("issue", "close"): {
        "--duplicate-of": Refusal(
            "Code does not close an issue as a duplicate",
            'Close it with --reason "not planned" and a comment naming the other issue.',
        )
    },
    ("issue", "comment"): {"--attach": _ATTACH},
    ("issue", "create"): {
        "--attach": _ATTACH,
        "--blocked-by": _DEPENDENCIES,
        "--blocking": _DEPENDENCIES,
        "--parent": _SUB_ISSUES,
        "--project": _PROJECTS,
        "--recover": _RECOVER,
        "--type": _TYPES,
    },
    ("issue", "edit"): {
        "--attach": _ATTACH,
        "--add-blocked-by": _DEPENDENCIES,
        "--add-blocking": _DEPENDENCIES,
        "--remove-blocked-by": _DEPENDENCIES,
        "--remove-blocking": _DEPENDENCIES,
        "--add-project": _PROJECTS,
        "--remove-project": _PROJECTS,
        "--add-sub-issue": _SUB_ISSUES,
        "--remove-sub-issue": _SUB_ISSUES,
        "--parent": _SUB_ISSUES,
        "--remove-parent": _SUB_ISSUES,
        "--type": _TYPES,
        "--remove-type": _TYPES,
    },
    ("issue", "list"): {
        "--app": _APP,
        "--search": _SEARCH_ISSUES,
        "--template": _TEMPLATE,
        "--type": _TYPES,
    },
    ("issue", "status"): {"--template": _TEMPLATE},
    ("issue", "view"): {"--template": _TEMPLATE},
    ("label", "list"): {"--template": _TEMPLATE},
    ("pr", "checks"): {"--template": _TEMPLATE},
    ("pr", "comment"): {"--attach": _ATTACH},
    ("pr", "create"): {"--attach": _ATTACH, "--project": _PROJECTS, "--recover": _RECOVER},
    ("pr", "edit"): {
        "--attach": _ATTACH,
        "--add-project": _PROJECTS,
        "--remove-project": _PROJECTS,
    },
    ("pr", "list"): {"--app": _APP, "--search": _SEARCH_PULLS, "--template": _TEMPLATE},
    ("pr", "merge"): {
        "--author-email": Refusal(
            "the merge commit's author email cannot be chosen",
            "Merge in a checkout and push to choose it.",
        )
    },
    ("pr", "review"): {"--attach": _ATTACH},
    ("pr", "status"): {"--template": _TEMPLATE},
    ("pr", "view"): {"--template": _TEMPLATE},
    ("release", "create"): {
        "--discussion-category": _DISCUSSIONS,
        "--fail-on-no-commits": Refusal(
            f"{COMMAND} does not check for new commits since the last release",
            "Check with `git log <last tag>..` first.",
        ),
        "--notes-from-tag": Refusal(
            "release notes do not come from the tag's message",
            "Pass the message with --notes or --notes-file.",
        ),
        "--verify-tag": _VERIFY_TAG,
    },
    ("release", "delete"): {
        "--cleanup-tag": Refusal(
            "Code keeps the tag when a release is deleted",
            "Delete the tag with `git push <remote> --delete TAG`.",
        )
    },
    ("release", "edit"): {"--discussion-category": _DISCUSSIONS, "--verify-tag": _VERIFY_TAG},
    ("release", "list"): {"--template": _TEMPLATE},
    ("release", "view"): {"--template": _TEMPLATE},
    ("repo", "create"): {
        "--disable-wiki": _WIKI,
        "--hash-algorithm": Refusal("Code keeps Git repositories in SHA-1 object format only"),
        "--include-all-branches": _TEMPLATE_REPOSITORIES,
        "--internal": Refusal(
            "Code has no internal visibility", "New Git repositories are private."
        ),
        "--team": Refusal(
            "a Team is not granted access at creation",
            "Grant the Team access in the Git repository's settings.",
        ),
        "--template": _TEMPLATE_REPOSITORIES,
    },
    ("repo", "deploy-key", "list"): {"--template": _TEMPLATE},
    ("repo", "edit"): {
        "--allow-forking": Refusal("Code has no forking switch per Git repository"),
        "--allow-update-branch": Refusal(
            "Code has no update-branch switch",
            f"Anyone who can push updates a branch with `{COMMAND} code pr update-branch`.",
        ),
        "--delete-branch-on-merge": Refusal(
            "Code does not delete head branches on merge by itself",
            f"Pass --delete-branch to `{COMMAND} code pr merge`.",
        ),
        "--enable-advanced-security": _SECURITY,
        "--enable-auto-merge": Refusal(
            "auto-merge needs no switch in Code", f"Use `{COMMAND} code pr merge --auto`."
        ),
        "--enable-discussions": _DISCUSSIONS,
        "--enable-projects": _PROJECTS,
        "--enable-secret-scanning": _SECURITY,
        "--enable-secret-scanning-push-protection": _SECURITY,
        "--enable-wiki": _WIKI,
        "--squash-merge-commit-message": Refusal(
            "Code has no default squash commit message setting",
            f"Pass --subject and --body to `{COMMAND} code pr merge --squash`.",
        ),
        "--template": _TEMPLATE_REPOSITORIES,
    },
    ("repo", "list"): {
        "--language": Refusal("Code does not detect a Git repository's language"),
        "--template": _TEMPLATE,
    },
    ("repo", "view"): {"--template": _TEMPLATE},
}

# gh's letters for the refused flags that have one. Not "-h" of --host: it is --help here.
_LETTERS = {
    "--actions": "-a",
    "--app": "-a",
    "--author-email": "-A",
    "--language": "-l",
    "--preview": "-p",
    "--project": "-p",
    "--projects": "-p",
    "--search": "-S",
    "--team": "-t",
    "--template": "-t",
    "--title": "-t",
    "--user": "-u",
    "--wiki": "-w",
}
_LETTERS_OF: dict[tuple[str, ...], dict[str, str]] = {
    ("repo", "create"): {**_LETTERS, "--template": "-p"}
}

# Hidden aliases of commands, by the name they stand for.
_ALIASES = {"ls": "list", "new": "create", "co": "checkout"}


def command_key(command_path: str) -> tuple[str, ...]:
    """The key of a Click command path: without the program and a leading ``code``."""
    words = command_path.split()[1:]
    if words[:1] == ["code"]:
        words = words[1:]
    if words:
        words[-1] = _ALIASES.get(words[-1], words[-1])
    return tuple(words)


def refusal(command_path: str, option: str) -> Refusal | None:
    """Why the gh flag *option*, long or its letter, is refused on this command, if it is."""
    name = option.split("=", 1)[0]
    key = command_key(command_path)
    letters = _LETTERS_OF.get(key, _LETTERS)
    for flag, refused in REFUSED.get(key, {}).items():
        if name in (flag, letters.get(flag)):
            return refused
    return None

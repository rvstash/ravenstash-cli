# Insiders command reference

Commands that exist only on the `insiders` branch. Each section moves into the
main [command reference](../command-reference.md) when its product reaches
`main`.

| Command | What it does |
| --- | --- |
| `rvs auth setup-git` | Configures git to get Git tokens from `rvs` for Ravenstash Git hosts; see [Git over HTTPS](#rvs-auth-setup-git). |
| `rvs auth login --setup-git` | Signs in, then runs `rvs auth setup-git` without asking; `--no-setup-git` never asks. See [The question after a sign-in](#the-question-after-a-sign-in). |
| `RVS_AUTH=kubernetes` | Signs in as a workload with a Kubernetes pod's service-account token; see [Kubernetes workload sign-in](#kubernetes-workload-sign-in). |

## Git hosting

`rvs code` works with Ravenstash Git repositories using `gh`'s nouns, verbs, options, and `--json` field names. Cloning, fetching, and pushing stay plain `git`; [Git over HTTPS, SSH keys, and GPG keys](#git-over-https-ssh-keys-and-gpg-keys) covers signing in. Git hosting is in private beta: for an account without access, commands stop with `CodeBetaAccessRequired`, the server's message, and a link to request access.

People are named by their handle, and `@me` names you.

### Choosing the Git repository

`-R`/`--repo` (or the `REPOSITORY` argument) takes `NAMESPACE/REPO`, `internal:NAMESPACE/REPO` or `global:NAMESPACE/REPO`, the Git repository's `cr_...` reference or its stable `in/cr_...` (internal) or `gn/cr_...` (global) form, or a clone URL on a Ravenstash Git host, with or without `.git`: `https://git.rvsta.sh/NAMESPACE/REPO`, `git@git.rvsta.sh:NAMESPACE/REPO`, or the same on `git.ravenstash.com`. Without one, the command uses the current checkout's remote on a Ravenstash Git host, read from the remote's configured URL (before any `insteadOf` rewrite): `origin`, else the only one. With several and no `origin`, it asks in a terminal and otherwise stops with `AmbiguousRepository` (exit status 2).

The server looks up `NAMESPACE/REPO` as the SSH server does: first in the internal namespaces of the account chosen with `--account`, `rvs account switch`, or `RVS_ACCOUNT_REF`, and otherwise of every account you belong to. When none of those accounts has (or had) an internal namespace of that name, it looks among global names, where a name is unique, so `rvs code repo view alice/project` finds a global Git repository you can read, as `gh` does. A name that is one of your internal namespaces never reaches a global Git repository: a missing internal one is not found, and `global:NAMESPACE/REPO` names the global one. When several match, the error lists each one's stable address; pass one of them. `internal:NAMESPACE/REPO` looks only at internal namespaces, the same way. `global:NAMESPACE/REPO` looks only at global namespaces, in every account: a global name is unique, so `--account` does not apply to it. A Git repository's former name keeps working after a rename, with a note naming the new one. The `cr_...` reference names one Git repository whatever its account, namespace, and realm, and keeps naming it after a rename or a transfer. A reference to another account's Git repository works too and says so on standard error.

Every command that takes `-R` also takes `--account` and `--profile NAME`, which picks another `rvs` profile for one command (no short form: `gh` uses `-p` for other options).

The Git hosts are read from the server when you sign in and on every refresh; before that, `rvs` uses `git.rvsta.sh` and `git.ravenstash.com`.

### Clone URLs and `git_protocol`

`repo clone`, and the clone lines that `repo view` and `repo create` print, use HTTPS unless `rvs code config set git_protocol ssh` was run. `--https` or `--ssh` on the command wins over the setting; passing both is an error. The setting is one value for every profile, kept as `git_protocol` in `~/.rvs/config.toml`. Over HTTPS, when Git is not set up to sign in to the Git host with `rvs`, `repo clone` says so and still runs `git`, since public Git repositories clone without signing in.

### Confirmations

`repo delete`, `repo rename`, and `repo archive` ask you to type the Git repository's `NAMESPACE/REPO` in a terminal. `repo unarchive`, `label delete`, `release delete`, `release delete-asset`, `webhook delete`, and `--delete-last` of `issue comment` and `pr comment` ask yes or no. Without a terminal, or with root `--json`, they need `--yes`; without it they stop with `ConfirmationRequired` and exit status 1, as `gh` does, and change nothing.

### Output and exit status

Listing and view commands take `--json FIELDS`, a comma-separated list of `gh`'s field names, such as `--json name,url,isPrivate`. A bare `--json` lists the fields; an unknown field is refused. Times are in UTC with whole seconds, as in `gh`, so jq's `fromdate` reads them. Root `rvs --json` prints whole objects. Without `--json`, a listing is a table with a header in a terminal. In a pipe or a file it is one line for each item, as in `gh`: cells separated by tabs, no header, nothing cut, and times in full. `-q/--jq EXPRESSION` filters that JSON with a jq expression, as in `gh`: it needs `--json FIELDS` or root `--json`, and prints each result on its own line, a string without quotes, `null` as an empty line, and an array or object as JSON (indented in a terminal, on one line otherwise). An invalid expression is a usage error (exit status 2); one that fails on the data ends with `JqFailed` (exit status 1). `gh`'s `--template` (Go templates) is not offered; use `--jq`. A `gh` flag that `rvs code` has no counterpart for, such as `--search`, `--project`, `--wiki`, or `--template`, is refused with the reason and what to use instead (`UsageInvalid`, exit status 2, with the flag in `details.option`), never a bare unknown option. Usage errors share their wording, such as `Invalid value "VALUE" for --OPTION: use ...`, `Pass either --A or --B, not both.`, and `Without a terminal, pass ...`. Errors print `Error:` with a hint on standard error, or with root `--json` one object: `{"level": "error", "message", "code"}`, plus `hint` when there is one, and `http_status` and `details` for answers from the server. A name that is taken has the code `NameConflict`, and a limit that is reached `LimitReached`, with its `name`, the `limit`, and how many are `used` in `details`. Usage errors have the code `UsageInvalid`; for one that the command line itself causes, such as an unknown option or a missing argument, the message ends with the next step, such as ``Run `rvs code repo view --help` for usage.``

| Status | Meaning |
| --- | --- |
| 0 | Success. A group without a command, such as `rvs code repo`, prints its help, as `gh` does. |
| 1 | The command failed, including server refusals, a failed import, `ImportStillRunning` after `--wait` timed out, `JqFailed`, and `ConfirmationRequired`: a confirmation without a terminal and without `--yes`. |
| 2 | Usage error (`UsageInvalid`): an unknown or refused `gh` option or an unknown field, an invalid value, conflicting options, a bare `--json`, `--jq` without `--json` or with an invalid expression, or missing input without a terminal; and `AmbiguousRepository`. |
| 8 | `pr checks` while a check is pending, as `gh` does. |
| git's status | `repo clone`, `repo fork --clone`, and `pr checkout` end with `git`'s exit status when `git` fails. |

### PowerShell

Quote a comma-separated `--json` list, and the `--` before git options, so that PowerShell passes them unchanged:

```powershell
rvs code repo list --json 'name,url'
rvs code repo clone acme/widget '--' --depth 1
$env:SOURCE_TOKEN | rvs code repo create acme/widget --import-from https://github.com/acme/widget.git --source-token-stdin
```

The same in Bash or zsh:

```bash
rvs code repo list --json name,url
rvs code repo clone acme/widget -- --depth 1
printf '%s' "$SOURCE_TOKEN" | rvs code repo create acme/widget --import-from https://github.com/acme/widget.git --source-token-stdin
```

The source token is read only from standard input, never from an option or the environment.

### Git repositories (`rvs code repo`)

| Command | What it does |
| --- | --- |
| `rvs code repo create [NAMESPACE/]NAME` | Creates a Git repository. `-d`, `--add-readme`, `-g TEMPLATE`, and `-l LICENSE` fill it; `--homepage URL` sets its website and `--disable-issues` turns issues off, right after the creation; `--clone` clones it; `--source PATH [--remote NAME] [--push]` adds it as a remote of a local checkout and pushes. Without a namespace, it goes to your account's default namespace. `NAMESPACE` is looked up as in `-R`: an internal namespace of that name in your accounts wins, otherwise the global namespace of that name (an account's handle), so `rvs code repo create alice/project` creates in the global namespace `alice` when you have no internal `alice`; `internal:NAMESPACE/NAME` and `global:HANDLE/NAME` choose the realm, and `global:` looks in every account, as in `-R`. `repo list --namespace` and `repo fork --namespace` take the same forms. New Git repositories are private, so `--private` changes nothing; `--public` is refused (exit status 2) with the advice that an Admin makes a Git repository public in its settings in the browser. |
| `rvs code repo create NAME --import-from URL` | Imports an HTTPS Git URL once. `--source-username` and `--source-token-stdin` give the source's credentials; `--wait [--timeout 30m]` waits for the import and shows its phase. |
| `rvs code repo list [NAMESPACE]` | Lists Git repositories. Filters: `--archived`, `--no-archived`, `--deleted` (still restorable), `--fork`, `--source`, `--visibility`, `--topic`, and `-L` (default 30). |
| `rvs code repo view [REPOSITORY]` | Shows details, the clone URL, and the README that GitHub would show: the one at the root, else in `.github/`, else in `docs/` (`-b BRANCH` for another branch). A README larger than 1 MiB is not shown, and none is shown when the server does not offer browsing. `--web` prints the web address and opens it. |
| `rvs code repo download [REPOSITORY]` | Saves the source of the default branch, or of `-r/--ref REF` (a branch, tag, or commit), as a `tar.gz` archive (`-A zip` for a zip) under the name Code gives it, such as `widget-main.tar.gz`. `-D DIR` chooses the directory, `-O FILE` the file (`-O -` writes to standard output), and `--clobber` overwrites an existing file. Like `release download`, it writes neither into a Git folder nor through a link of a checkout. The bytes come from a signed address that works for 60 seconds without a credential, fetched without the Ravenstash credential; `rvs` prints that address only for `--json` fields that include `url` (then it downloads nothing). The fields are `commit` (`oid`), `expiresAt`, `filename`, `format`, `ref`, and `url`. |
| `rvs code repo clone REPOSITORY [DIRECTORY] [-- GIT_FLAGS]` | Runs `git clone`. A fork's parent becomes the `upstream` remote (`-u NAME` for another name; `--no-upstream` adds none). `--stable` clones by the stable `in/cr_...` path, which survives renames. |
| `rvs code repo edit [REPOSITORY]` | Changes `--description`, `--homepage`, `--default-branch`, `--add-topic`, `--remove-topic`, the allowed merge methods: `--enable-merge-commit`, `--enable-squash-merge`, `--enable-rebase-merge`, and `--enable-fast-forward` (add `=false` to forbid one), and `--enable-issues` (`=false` turns issues off). A server that cannot switch issues yet answers `FeatureNotEnabled` with the settings page's address. `--visibility` and `--accept-visibility-change-consequences` are refused (exit status 2): an Admin changes visibility in the Git repository's settings in the browser, whose address the error names. |
| `rvs code repo rename NEW-NAME` | Renames the Git repository and updates the checkout's remote that named it. |
| `rvs code repo archive [REPOSITORY]` | Makes the Git repository read-only. `rvs code repo unarchive` reverses it. |
| `rvs code repo delete [REPOSITORY]` | Deletes the Git repository; its forks are copies and stay, so `gh`'s `--accept-cascading-deletion-of-private-forks` is accepted and changes nothing. It stays restorable for a while: `rvs code repo restore in/cr_...` (`--name NAME` when the name is taken). `restore NAMESPACE/REPO` works too; when several deleted Git repositories had that name, it lists their stable paths and stops with `AmbiguousRepository` (exit status 2). |
| `rvs code repo fork [REPOSITORY]` | Forks into your default namespace (`--namespace NS`, `--fork-name NAME`). `--clone` clones the fork once copied; `--remote` adds it to the current checkout as `origin` and renames the old `origin` to `upstream` (`--remote-name` for another name). A fork copies every branch, so `--default-branch-only` is refused. |
| `rvs code repo sync [FORK]` | Fast-forwards the fork's branch (`-b BRANCH`, default branch otherwise) to its parent's on the server. `--force` discards the fork's own commits. `-s/--source` must name the fork's parent, the only Git repository it syncs from. |
| `rvs code repo deploy-key list` | Lists the deploy keys. `add KEY-FILE [-t TITLE] [-w]` adds one (`-` reads the key from stdin; `-w` lets it push); `delete KEY-ID` removes one. |
| `rvs code repo gitignore list`, `rvs code repo license list` | Lists the templates `repo create` takes. |

### Pull requests (`rvs code pr`)

`rvs code pr` follows `gh pr`: the same verbs, flags, messages, and `--json` field names wherever Ravenstash Code has the feature.

| Command | What it does |
| --- | --- |
| `rvs code pr create` | Opens a pull request from the current branch, which must already be pushed. `--web` opens the new pull request page instead; `-e/--editor` writes the title and body in your editor. |
| `rvs code pr list` | Lists pull requests, newest first: `-s open\|closed\|merged\|all`, `-B`, `-H`, `-A`, `-a/--assignee`, `-l`, `-d`, `-L`; `--web` opens the list without filters. |
| `rvs code pr view [PR]` | Shows a pull request; `--comments` adds the conversation, `--web` opens it. |
| `rvs code pr status` | Shows the current branch's pull request, yours, and those awaiting your review. |
| `rvs code pr checkout PR` | Fetches the head and checks it out on a local branch that tracks it; `--worktree PATH` checks it out in a new worktree instead. |
| `rvs code pr diff [PR]` | Prints the changes; `--name-only`, `--patch`, `--color always\|never\|auto`, `-e/--exclude PATTERN` (repeatable: a glob on a file's path from the top of the Git repository or on its name, either name of a renamed file), `--allow-escape-sequences`, `--web` (the changed files in the browser). |
| `rvs code pr review [PR]` | `--approve`, `--request-changes`, or `--comment`, with `-b/-F`. |
| `rvs code pr review view [PR] REVIEW-ID` | Shows one submitted review: who gave it, its state, the commit, its line-comment count, its text, and who dismissed it and why. With one value, it is the review ID of the current branch's pull request. |
| `rvs code pr review dismiss [PR] REVIEW-ID -m MESSAGE` | Dismisses an approval or a change request (at most 500 characters of message, shown in the timeline), so that it no longer counts toward the base branch's rules. A comment review cannot be dismissed. |
| `rvs code pr review-comment list [PR]` | Lists the line comments of a pull request and their replies, oldest first, with their place in the diff (`path:line`) and whether they are resolved, outdated, or deleted. `--all` lists those of every pull request of the Git repository; `-L` (default 30). |
| `rvs code pr review-comment view COMMENT-ID` | Shows one line comment, its side of the diff, its thread and review, and, once outdated, the line it was written on. |
| `rvs code pr review-comment reply COMMENT-ID` | Replies in the comment's thread with `-b/--body` or `-F/--body-file` (in a terminal, in the editor without them); the reply is posted at once. |
| `rvs code pr merge [PR]` | `--merge`, `--squash`, or `--rebase`; `--auto`, `--disable-auto`, `--delete-branch`, `--admin --reason`. |
| `rvs code pr checks [PR]` | Shows the checks of the head, the commit statuses that other tools set and the jobs of its [CI](#ci) runs, with their duration: exit 1 when one failed or was cancelled, 8 when one is pending. `--web` opens the pull request, which shows them. |
| `rvs code pr close PR` / `reopen PR` | Closes or reopens it, with an optional `-c` comment. `close --delete-branch` (`-d`) also deletes the head branch; see below. |
| `rvs code pr ready [PR]` | Marks a draft ready for review; `--undo` makes it a draft again. |
| `rvs code pr comment [PR]` | Adds a comment with `--body`, `--body-file`, or `--editor`; `--edit-last` edits your last comment (with `--create-if-none`, adds one when you have none) and `--delete-last` deletes it. |
| `rvs code pr edit [PR]` | Changes the title, body, base, labels, assignees, reviewers, or milestone. |
| `rvs code pr update-branch [PR]` | Merges the base into the head, or rebases the head with `--rebase`. |
| `rvs code pr revert PR` | Opens a pull request that reverts a merged one. |
| `rvs code pr lock PR` / `unlock PR` | Locks or unlocks the conversation; `-r off_topic\|resolved\|spam\|too_heated`. |

`PR` is a number (`7` or `#7`), the pull request's web address, or its head branch. Without one, a command acts on the current branch's pull request: an open one first, otherwise the newest. In a fork's checkout, the pull request from the current branch into the parent is found too.

`rvs code pr create` never pushes. It stops with exit 1 and the exact command, such as `git push -u origin HEAD`, when the current branch is not on a Ravenstash remote or that remote lacks commits of the branch. `-H/--head` names a pushed branch without a checkout: `BRANCH`, `NAMESPACE:BRANCH` for your fork in that namespace, or `NAMESPACE/REPO:BRANCH`. In a fork's checkout without `-R`, the pull request goes to the parent, with a note, unless the parent is deleted or you cannot read it. `--fill`, `--fill-first`, and `--fill-verbose` take the title and body from the commits since the base; `-T/--template` starts from a pull request template of the repository; `-l`, `-a`, `-r`, and `-m` set labels, assignees (`@me` for yourself), reviewers, and the milestone; `-d` opens a draft; `--no-maintainer-edit` keeps the base's writers from pushing to a fork's head; `--dry-run` prints the request without sending it. Without a terminal, give `--title` and `--body` (or a fill flag, or `--editor`). In a terminal, `rvs` asks for the title, opens your editor for the body (with the default template), and asks before submitting. `-e/--editor` skips the questions: the editor starts from the title and body you gave or filled, and its first line becomes the title, the rest the body. `--web` opens the Webapp's new pull request page for the base, the head, and `-T`'s template, and takes no other option.

`rvs code pr merge` needs `--merge`, `--squash`, or `--rebase` without a terminal; in a terminal it offers the methods the repository allows and asks before merging. `--match-head-commit SHA` refuses the merge if the head moved; an abbreviated ID is expanded locally or against the head. `--admin` merges without meeting the branch rules, for people allowed to bypass them, and needs `--reason` of 10 to 500 characters, shown in the timeline. When the rules are not met, the error lists what is missing. `--delete-branch` deletes the head branch on the server and the local branch when it has no other commits, switching to the base first when the branch is checked out. `--auto` merges once the requirements are met; `--disable-auto` turns that off.

`rvs code pr close --delete-branch` deletes the local head branch, unless it is checked out or has commits the pull request lacks, and then the head branch on the server with `git push REMOTE --delete BRANCH`, signed in through git's credential helper (`rvs auth setup-git`) like any push. It needs a checkout of the Git repository for that; outside one, the branch on the server is kept and the command to run is printed. A pull request from a fork keeps the fork's branch, as in `gh`. When the server refuses the deletion, the pull request stays closed and the command exits 1 with the server's message.

`rvs code pr checkout` fetches from the checkout's remote for the head repository: the base's remote, a fork's remote, or a readable fork's clone address. When the head branch was deleted or cannot be read, it fetches `refs/pull/NUMBER/head` from the base. A failing `git` command ends `rvs` with git's exit status. `-b/--branch` names the local branch, `--detach` checks out without one, `--force` resets an existing branch, and `--recurse-submodules` updates submodules. `--worktree PATH` sets the local branch to the head without touching the current checkout (a fast-forward, or a reset with `--force`) and runs `git worktree add PATH BRANCH`; with `--detach`, the worktree has no branch. `rvs code pr diff` uses local commits when the checkout has them, otherwise the pull request's files; `--patch` needs the commits locally. `--exclude` leaves out files whose path or name matches the glob. On a terminal, escape sequences in the changes are neutralized, colors excepted; `--allow-escape-sequences` prints them as they are.

Root `--json` prints whole objects; `--json FIELDS` prints the named fields with `gh`'s names, and `--json` alone lists them. A person, such as an `author` or one of the `assignees`, carries `gh`'s `login` and Ravenstash's `handle`: the same handle, except that an app or a deploy key has a `null` `handle` and the `login` `app/NAME`. `list` and `status` take the pull request fields: `activeLockReason`, `assignees`, `author`, `autoMergeRequest`, `baseRefName`, `baseRefOid`, `body`, `closed`, `closedAt`, `createdAt`, `headRefName`, `headRefOid`, `headRepository`, `headRepositoryOwner`, `isCrossRepository`, `isDraft`, `labels`, `locked`, `maintainerCanModify`, `mergeCommit`, `mergeable`, `mergedAt`, `mergedBy`, `milestone`, `number`, `reviewDecision`, `reviewRequests`, `state`, `title`, `updatedAt`, and `url`. Fields that a listing does not carry make `rvs` read each pull request. `view` adds `additions`, `changedFiles`, `comments`, `commits`, `deletions`, `files`, `latestReviews`, `mergeStateStatus`, `reviews`, and `statusCheckRollup`, read only when asked for. `checks --json` takes `bucket` (`pass`, `fail`, `pending`, `skipping`, or `cancel`, as in `gh`), `completedAt`, `description`, `isRequired`, `link`, `name`, `source`, `startedAt`, and `state`, and exits 0.

`pr review view` and `pr review dismiss` share the word `review` with `gh pr review [PR]`, which still submits a review: name the pull request of a branch called `view` or `dismiss` by its number. A review has the fields of `pr view --json reviews` (`author`, `body`, `commit`, `id`, `state`, `submittedAt`; `state` is `DISMISSED` once dismissed). A line comment has `author`, `body` (`null` once deleted), `commit` and `originalCommit` (`oid`), `createdAt`, `diffSide` (`RIGHT` for the head's version of the file, `LEFT` for the base's), `id`, `isDeleted`, `isOutdated`, `isResolved`, `lastEditedAt`, `line`, `originalLine`, `originalStartLine`, `path`, `pullRequestNumber`, `reviewId` (`null` for a reply posted on its own), `startLine`, and `threadId`.

Compared with `gh pr`: there are no projects (`--project`), team reviewers, `--search`, `--app`, or file attachments (`--attach`); those flags are refused with the reason. `pr checks --web` opens the pull request, since the checks are shown there. `pr status` shows at most 25 pull requests per section. `--admin` needs `--reason`. A check of a CI job is named `WORKFLOW / JOB`, so `checks --json` has no `event` or `workflow`, and a `CheckRun` of `statusCheckRollup` no `workflowName`. The field `source` of `checks --json` is `ci` for such a job and `status` for a commit status, which has no `completedAt`. Its `state` is `PENDING` for a job that has not ended, where `gh` says `IN_PROGRESS` or `QUEUED`, and `FAILURE` for one whose time ran out, where `gh` says `TIMED_OUT`; `bucket` is as in `gh`. `pr checks` exits 1 for a cancelled job too, since it blocks the merge. Sign-in errors exit 1, not 4.

### Issues (`rvs code issue`)

| Command | What it does |
| --- | --- |
| `rvs code issue create` | Creates an issue: `--title`, `--body` or `--body-file`, `--label`, `--assignee`, `--milestone` (by title), `--template`, `--web`, `-e/--editor`. |
| `rvs code issue list` | Lists issues: `--state open\|closed\|all`, `--label` (every label given must match), `--assignee`, `--author`, `--mention`, `--milestone` (number or title), `--no-milestone`, `--limit` (30), `--web`, `--json`. |
| `rvs code issue view NUMBER\|URL` | Shows an issue; `--comments` adds its comments, `--web` opens it. |
| `rvs code issue comment NUMBER\|URL` | Adds a comment with `--body`, `--body-file`, or `--editor`; `--edit-last` edits your last comment (with `--create-if-none`, adds one when you have none) and `--delete-last` deletes it. |
| `rvs code issue close NUMBER\|URL` | Closes an issue; `--comment` adds a closing comment, `--reason completed\|"not planned"`. |
| `rvs code issue reopen NUMBER\|URL` | Reopens an issue; `--comment` adds a comment. |
| `rvs code issue edit NUMBER\|URL...` | Changes `--title` and `--body` (one issue), `--add-label`, `--remove-label`, `--add-assignee`, `--remove-assignee`, `--milestone`, and `--remove-milestone`. |
| `rvs code issue lock NUMBER\|URL` | Locks the conversation; `--reason off_topic\|resolved\|spam\|too_heated`. |
| `rvs code issue unlock NUMBER\|URL` | Unlocks the conversation. |
| `rvs code issue status` | Lists the open issues assigned to you, mentioning you, and opened by you, at most 25 in each part. |

In a terminal, `issue create` asks for what `--title` and `--body` leave out: the title, and the body in your editor, starting from the Git repository's issue template (with several templates, it asks which one to use). Without a terminal, pass `--title` and `--body` or `--body-file`. `-e/--editor` skips the questions: the editor starts from the title and the body (or `--template`'s), and its first line becomes the title. Issue forms are filled in on the web: `rvs code issue create --web --template NAME`. An issue URL selects its Git repository without `-R`. A pull request's number is not an issue's number: use `rvs code pr` for pull requests. Ravenstash Code has no issue deletion, pinning, transfer, or projects, so `issue delete`, `pin`, `unpin`, `transfer`, and `develop` are not available, and the project, issue type, dependency, sub-issue, `--search`, and `--app` flags of `gh` are refused with the reason.

`--json` fields of an issue: `assignees`, `author`, `body`, `closed`, `closedAt`, `comments`, `createdAt`, `labels`, `milestone`, `number`, `reactionGroups`, `state`, `stateReason`, `title`, `updatedAt`, and `url`. In JSON, `issue status` prints an object with the lists `assigned`, `mentioned`, and `createdBy`.

### Labels (`rvs code label`)

| Command | What it does |
| --- | --- |
| `rvs code label list` | Lists labels: `--search` (names and descriptions), `--sort created\|name`, `--order asc\|desc`, `--limit` (30), `--web`, `--json`. |
| `rvs code label create NAME` | Creates a label; `--color` takes six hexadecimal digits (random when unset), `--description`, and `--force` updates the label when it exists. |
| `rvs code label edit NAME` | Changes `--name`, `--color`, or `--description`. |
| `rvs code label delete NAME` | Deletes a label. |
| `rvs code label clone SOURCE` | Copies the labels of another Git repository; labels that already exist are kept unless you pass `--force`. |

`--json` fields of a label: `color`, `createdAt`, `description`, `id`, `name`, and `updatedAt`.

### Releases (`rvs code release`)

| Command | What it does |
| --- | --- |
| `rvs code release create [TAG] [FILE[#LABEL]...]` | Creates a release and uploads files to it: `--title`, `--notes` or `--notes-file`, `--generate-notes` (with `--notes-start-tag`), `--draft`, `--prerelease`, `--latest` or `--latest=false`, `--target`. |
| `rvs code release list` | Lists releases, newest first: `--exclude-drafts`, `--exclude-pre-releases`, `--order asc\|desc`, `--limit` (30), `--json`. |
| `rvs code release view [TAG]` | Shows a release (default: the latest); `--web`, `--json`. |
| `rvs code release edit TAG` | Changes `--title`, `--notes`, `--notes-file`, `--prerelease`, `--latest`, `--tag`, or `--target`; `--draft=false` publishes a draft. |
| `rvs code release delete TAG` | Deletes a release and its files. Its tag, when it has one (a draft may not), stays in the Git repository. |
| `rvs code release upload TAG FILE[#LABEL]...` | Uploads files to a release; `--clobber` replaces files of the same name. |
| `rvs code release download [TAG]` | Downloads a release's files: `--pattern` (glob, repeatable), `--dir`, `--output` (`-` for standard output), `--clobber`, `--skip-existing`. Without a tag, it uses the latest release and needs `--pattern`. `-A/--archive zip\|tar.gz` downloads the source of the release's tag instead, as `repo download` does. Written to a terminal with `--output -`, a file's control characters are neutralized unless `--allow-escape-sequences`. |
| `rvs code release delete-asset TAG NAME` | Deletes one file of a release. |

In a terminal, `release create` without a tag asks for the tag, a title, and the notes: your own, generated notes as a starting point, or none. A release with files is created as a draft and published once every file is uploaded; when an upload fails, it stays a draft and `rvs` prints the commands that finish it. A tag that does not exist yet is created from `--target` when the release is published.

Uploads send each file's size and SHA-256 to Ravenstash first. The bytes then go straight to the storage service at a short-lived signed address, with only the headers that address names and no Ravenstash credential. Ravenstash checks a large file before it can be downloaded; `rvs` waits up to ten minutes for the check, and a file that is still being checked cannot be replaced or deleted until the check ends. Downloads ask Ravenstash for a signed address for each file, fetch it without the Ravenstash credential, and check the SHA-256 before the file gets its final name. A download is never written into a Git folder, nor through a link inside a checkout: a Git repository can bring a link that leads into its own hooks. `rvs` never prints signed addresses. When another change to a release comes first, the command stops and asks you to run it again.

`--json` fields of a release: `assets`, `author`, `body`, `createdAt`, `id`, `isDraft`, `isLatest`, `isPrerelease`, `name`, `publishedAt`, `tagName`, `targetCommitish`, and `url`. Each file in `assets` has `contentType`, `createdAt`, `digest` (`sha256:...`), `downloadCount`, `id`, `label`, `name`, `size`, `state`, `updatedAt`, and `url`. Not available from `gh release` (the flags are refused with the reason): `--verify-tag`, `--notes-from-tag`, `--discussion-category`, `--fail-on-no-commits`, `delete --cleanup-tag`, and the `tarballUrl`, `zipballUrl`, `uploadUrl`, and `apiUrl` fields.

### Commit statuses (`rvs code status`)

| Command | What it does |
| --- | --- |
| `rvs code status set SHA --state STATE --context NAME` | Sets the status of one context on a commit, for CI that runs outside Ravenstash. |
| `rvs code status list REF` | Lists the newest status of each context on a branch, tag, or commit; a terminal also shows the combined state. |

`--state/-s` is `pending`, `success`, `failure`, or `error`; `--target-url/-u` links to the details and `--description/-d` adds a short text. `SHA` is a full commit ID, or a ref such as `HEAD` that git resolves in the current checkout. `list` expands `HEAD` and abbreviated IDs the same way and passes branch and tag names through. Root `--json` and `--json FIELDS` print `context`, `createdAt`, `creator`, `description`, `isRequired`, `state`, and `targetUrl`. `isRequired` (`REQUIRED` in the table) marks a context that a branch rule requires; `list` shows a required context even before it has a status.

### Branches, commits, and tags (`rvs code branch`, `commit`, `tag`, `compare`)

`gh` has no such commands; these read what the web app shows. Branches and tags are created, moved, and deleted with plain git.

| Command | What it does |
| --- | --- |
| `rvs code branch list` | Lists branches by name, each with its tip commit, and marks the default branch and branches a branch rule matches. `--protected` lists only those (`--protected=false` only the others). |
| `rvs code branch view [BRANCH]` | Shows a branch (default: the default branch) and its tip commit, with its signature. A branch's former name shows the branch it became. |
| `rvs code commit list` | Lists commits, newest first, as `git log` orders them: `--ref REF` (default: the default branch) and `--path PATH` for the commits that changed a file or folder. |
| `rvs code commit view COMMIT` | Shows a commit (a commit ID or its prefix, a branch, or a tag whose name holds no `/`), its signature, the commits Ravenstash wrote it from or in its place (a rebase or squash merge), and the files it changed with their line counts; `-p/--patch` prints the unified diff instead. |
| `rvs code tag list` | Lists tags, newest first, with the commit each names, and marks protected tags. |
| `rvs code compare BASE...HEAD` | Compares two branches, tags, or commits: how `HEAD` relates to `BASE` (ahead, behind, diverged, or identical), the commits `HEAD` has since it left `BASE` (oldest first, at most 250), and the files changed; `-p/--patch` prints the unified diff. A `/` in a branch name is fine. |

List commands take `-L/--limit` (default 30). Every command takes `--json FIELDS` and `--jq`. A commit's fields follow `gh`'s commits of `pr view --json commits`: `abbreviatedOid`, `author` and `committer` (`name`, `email`, `date`), `authoredDate`, `committedDate`, `messageBody`, `messageHeadline`, `oid`, `parents`, and `signature` (`state`, `signer`, `keyFingerprint`, `format`, `reason`, `signedByRavenstash`, or `null` until Code has checked it). `commit view` adds `files` (the fields of `pr diff --json`), `isTruncated`, `rewrittenAs`, and `rewrittenFrom`. A branch has `commit`, `isDefault`, `isProtected`, and `name`; a tag `commit`, `date`, `isProtected`, `message`, `name`, `oid`, and `signature`; a comparison `aheadBy`, `baseOid`, `baseRef`, `behindBy`, `commits`, `files`, `headOid`, `headRef`, `isTruncated`, `mergeBaseOid`, `status`, and `totalCommits`. When Code stops listing changes at its size limit, the commands say so on standard error.

### Webhooks (`rvs code webhook`)

`gh` has no webhook commands; `rvs code webhook` follows its flag style. Webhooks need an `rvs auth login` session: API tokens and CI sessions cannot manage them.

| Command | What it does |
| --- | --- |
| `rvs code webhook list` | Lists webhooks with their events, state, and last delivery; `--limit`, `--json`. |
| `rvs code webhook create --url URL --events EVENTS` | Creates a webhook and sends it a ping. `--inactive` creates it paused. |
| `rvs code webhook edit ID` | Changes `--url`, `--events` (replaces them), `--active` or `--inactive`; `--secret-stdin` or `--rotate-secret` replaces the secret. |
| `rvs code webhook delete ID` | Deletes a webhook and its delivery log. |
| `rvs code webhook ping ID` | Sends a ping delivery. |
| `rvs code webhook deliveries ID` | Lists recent deliveries with their status, attempts, and response; `--limit`, `--json`. |
| `rvs code webhook redeliver ID DELIVERY-ID` | Sends a delivery again, as a new delivery. |

Events are comma-separated or repeated: `push`, `create`, `delete`, `pull_request`, `pull_request_review`, `pull_request_review_comment`, `issue_comment`, `issues`, `status`, `star`, `milestone`, `release`, `fork`, `deploy_key`, `label`, `member`, `repository`, or `*` for all of them. The payload URL must be a public `https` address.

`rvs` never takes a webhook secret from an argument or an environment variable. By default, Ravenstash generates the secret, and `create` and `edit --rotate-secret` print it once (`secret` in JSON); copy it then, because Ravenstash does not show it again. `--secret-stdin` reads your own secret from standard input, or from a hidden prompt in a terminal.

Every command takes `--namespace NAMESPACE` in place of `-R` to work on the webhooks of a namespace, which receive the events of every Git repository in it, including Git repositories created in it or moved into it later, with the same bodies; events stop once a Git repository leaves the namespace. `NAMESPACE` is a name, `internal:NAME` or `global:NAME`, or the namespace's `in_...` or `gn_...` reference. A name is looked up among the namespaces of the selected account (`--account`), else of every account, and an internal namespace of that name wins over a global name; `global:NAME` looks in every account, since a global name is unique. Only the namespace's Admins manage its webhooks; a namespace has at most 20. `deliveries` adds a `REPOSITORY` column with the `cr_...` reference of the Git repository whose event each delivery carries (none for a ping), and `repositoryRef` in JSON.

`--json` fields of a webhook: `active`, `consecutiveFailures`, `createdAt`, `disabledReason`, `events`, `id`, `lastDeliveryAt`, `lastOutcome`, `payloadVersion`, `secretSet`, `updatedAt`, `url`, and `urlHost`; `create` and `edit` add `secret`. Fields of a delivery: `action`, `attempts`, `createdAt`, `deliveredAt`, `durationMs`, `errorClass`, `event`, `id`, `kind`, `nextAttemptAt`, `redeliveryOf`, `responseStatus`, and `status`.

### Web addresses (`rvs code browse`)

| Command | What it does |
| --- | --- |
| `rvs code browse [PATH[:LINE] \| COMMIT-SHA]` | Prints the web address of the Git repository, a file or folder (`-b BRANCH`), a line, or a commit (`-c [SHA]`, default the checkout's last commit). `--blame PATH[:LINE]` gives a file's blame view, `-r/--releases` the releases, and `-s/--settings` the settings. Opens it in the browser only when stdin is a terminal and `-n` is absent. Code has no Actions, projects, or wikis, so `--actions`, `--projects`, and `--wiki` are refused. |

`--web` options print and open web addresses the same way. They stop with `InvalidResponse` when the server sends no web address, since the address is all they print; other commands leave a missing address out.

### Settings (`rvs code config`)

| Command | What it does |
| --- | --- |
| `rvs code config get\|set\|list` | Reads or sets `git_protocol` (`https` or `ssh`). The value applies to every profile and Git host, so `gh`'s `--host` is refused. |

The setting is described in [Clone URLs and `git_protocol`](#clone-urls-and-git_protocol).

### Raw API requests (`rvs code api`)

| Command | What it does |
| --- | --- |
| `rvs code api PATH` | Sends a request to the Ravenstash API, signed in as other commands are, and prints the response, as `gh api` does for GitHub. A relative `PATH` is below `/v0/code/`, such as `repositories/{repo}/pulls`; a `PATH` that starts with `/v0/` is used as it is, query string included. A `#` before the query string is refused, because nothing after it would be sent; write `%23`. |

`{repo}` in `PATH` and in `-F` values becomes the `cr_...` reference of the Git repository of `-R`, or of the current checkout. `-X/--method` sets the method (default `GET`, or `POST` with fields or `--input`). `-f/--raw-field KEY=VALUE` adds a string and `-F/--field KEY=VALUE` a typed value: `true`, `false`, `null`, and integers become JSON values, and `@FILE` (`@-` for standard input) the text of a file. `KEY[SUB]=VALUE` nests objects, `KEY[]=VALUE` appends to an array, and `KEY[]` alone is an empty array. Fields make the JSON body, or the query string of a `GET` and when `--input FILE` (`-` for standard input) gives the body. The API refuses a query parameter that the route does not have (`ValidationFailed`). `-H 'NAME: VALUE'` adds a header; it cannot replace the credential, which `rvs` never prints. `--paginate` follows a listing's `next_cursor` with its `cursor` parameter and prints each page. `-q/--jq` filters the JSON response as `--jq` does elsewhere, and `-i/--include` prints the status line and the response headers first.

The body prints exactly as received to a file or a pipe; in a terminal, JSON is indented and control characters are replaced. A status outside 200-299, a `304 Not Modified` included as with `gh api`, prints the body and then fails with the server's error code (exit status 1). Secrets routes are refused (use `rvs secrets`), and so are routes that answer with credentials (`mint-token` and the sign-in routes) and setting a secret of CI (use `rvs ci secret set`, which never takes the value from the command line). `gh api`'s `--template`, `--cache`, `--hostname` (use `--profile`), `--preview`, `--silent`, `--slurp`, `--verbose`, and `--allow-escape-sequences` are refused with the reason (exit status 2).

## Git over HTTPS, SSH keys, and GPG keys

Ravenstash Code Git repositories are cloned, fetched, and pushed with plain `git`. Over HTTPS, git gets a short-lived Git token from `rvs` for each Git repository; over SSH, it uses an SSH key added with `rvs ssh-key add`. Signed commits and tags verify with an SSH key added for signing or a GPG key added with `rvs gpg-key add`.

### `rvs auth setup-git`

| Command | What it does |
| --- | --- |
| `rvs auth setup-git` | Configures git to ask `rvs` for Git tokens for every Git host of the profile. |
| `rvs auth setup-git --host HOST` | Configures only that Git host; repeat the option for more. `--hostname` is the same option. |
| `rvs auth setup-git --unset` | Removes the entries `rvs auth setup-git` wrote, and nothing else. |
| `rvs auth setup-git --profile NAME` | Uses the Git hosts of profile `NAME` and names the profile in the helper entry. |
| `rvs auth setup-git --json` | Prints `hosts`, `web_addresses`, `helper`, `config_file`, `profile`, `unset`, and `warnings` as JSON. |

The Git hosts are those the profile's Ravenstash API lists: `git.rvsta.sh` and `git.ravenstash.com` by default. For each one, `rvs auth setup-git` writes exactly three entries in the global git configuration (`~/.gitconfig`):

```ini
[credential "https://git.rvsta.sh"]
	helper =
	helper = !'/home/ann/.local/bin/git-credential-rvs'
	useHttpPath = true
```

- The empty `helper` clears the credential helpers configured before it, such as Git Credential Manager in Git for Windows, `osxkeychain` in Apple Git, or a Linux distribution's `libsecret`, `store`, or `cache`, so they never see a Git token.
- The second `helper` runs the `git-credential-rvs` launcher installed next to the running `rvs`, without resolving symlinks, so package upgrades keep the path valid. For a profile other than the default one, it ends with `--profile NAME`. On Windows the path uses forward slashes, for example `!'C:/Users/ann/AppData/Local/Ravenstash/ravenstash-cli/bin/git-credential-rvs.exe'`.
- `useHttpPath = true` makes git name the Git repository it asks for.

Without `--host`, it writes the same three entries for each web address that the profile's Ravenstash API lists as also serving Git repositories, such as `https://app.ravenstash.com/code` (which covers `https://app.ravenstash.com/code/in`). Plain git follows such an address to the Git host, but Git LFS sends its requests to the address itself and asks git for that address's credential, so a Git repository cloned from its web address needs these entries for `git lfs` to sign in.

Running the command again replaces exactly these entries; `--unset` removes exactly them. It needs no sign-in. It refuses:

- a `--host` that is not a Git host of the profile, with the list of its Git hosts (exit 2), and `gh`'s `--force`, which would configure a host the profile does not know (exit 2);
- an `rvs` that runs from a temporary environment, such as `uvx`, `pipx run`, or a temporary directory, because git would lose the helper when that environment goes away (exit 1, `TemporaryInstallation`). Install `rvs` and run the installed one.

It warns when `git --version` is older than the oldest version the Ravenstash API supports, and when a credential helper configured after its entries, such as a `credential.helper` in a repository's `.git/config`, would also run for a Git host and could store its tokens, or clears the `rvs` helper there.

#### The question after a sign-in

In a terminal, `rvs auth login` ends with this question when git is not set up for the profile's Git hosts yet:

```text
Set up git to sign in to git.rvsta.sh and git.ravenstash.com with rvs? [Y/n]:
```

Yes runs `rvs auth setup-git` for the profile. No, or Ctrl+C, leaves git unchanged; you stay signed in either way. `rvs` does not ask:

- outside a terminal, with `--json`, or with `--no-setup-git`;
- when a credential helper is configured for one of these Git hosts by name, whether `rvs` or you wrote it;
- when you chose SSH with `rvs code config set git_protocol ssh`;
- when the Ravenstash API of the profile has no Git hosting, or git is not installed; or
- when `rvs auth setup-git` would refuse, because `rvs` runs from a temporary environment.

`rvs auth login --setup-git` sets git up without asking, also outside a terminal. If that fails, the sign-in stays and the exit status is 1.

#### Remove the setup

```bash
rvs auth setup-git --unset
```

This removes the entries that `rvs auth setup-git` wrote and leaves the rest of your git configuration as it was. Add `--profile NAME` if you set up another profile. Remove the setup before you uninstall `rvs`; otherwise git prints `git-credential-rvs: not found` for Ravenstash Git repositories and then asks for a user name and password. If `rvs` is already gone, remove the entries with git:

```bash
git config --global --remove-section credential.https://git.rvsta.sh
git config --global --remove-section credential.https://git.ravenstash.com
```

`git config --global --get-regexp '^credential\.'` lists what is left, for example an entry for `https://app.ravenstash.com/code`, which the same command removes.

Without the setup, git signs in to Ravenstash as it does to any other host:

- Over HTTPS, it asks your own credential helper, or prompts. Enter any user name, and a personal access token as the password.
- Over SSH, nothing changes: `rvs auth setup-git` never touches SSH remotes. To move a clone to SSH, add a key with `rvs ssh-key add` and run `git remote set-url origin git@git.rvsta.sh:NAMESPACE/REPO.git`.

`rvs auth logout` signs `rvs` out but keeps the git entries: git then says ``sign in with `rvs auth login` `` for Ravenstash Git repositories.

#### Use it beside `gh`

There is nothing to remove to use GitHub's `gh`. `rvs auth setup-git` writes entries for the Ravenstash Git hosts only, and `gh auth setup-git` for `github.com` only, so git asks `gh` for GitHub repositories and `rvs` for Ravenstash ones, in any order of setup. `gh` commands work with GitHub repositories, not with Ravenstash ones; `rvs code` has the matching commands.

### The `git-credential-rvs` helper

git runs `git-credential-rvs [--profile NAME] get|store|erase` itself; there is no reason to run it by hand.

- For `get` on a Git host of the profile, it asks the Ravenstash API for a Git token for the Git repository path git names, signed in as other `rvs` commands are: `RVS_TOKEN`, CI federation, or the profile's session, refreshed when needed. It answers `username`, `password`, and `password_expiry_utc`. The selected account plays no part: a Git URL names the same Git repository for everyone.
- A web address of a Git repository, below one of the web addresses the profile's Ravenstash API lists, gets a Git token the same way; Git LFS asks for one when the remote is a web address. Other addresses on that host get nothing.
- For other hosts and protocols, and for `store` and `erase`, it reads git's request and prints nothing. One exception: when the profile has not discovered its Git hosts yet and git runs the helper for that host by name, as `rvs auth setup-git` configures it, it says so and answers `quit=1`: ``Ravenstash: profile staging has no Code Git hosts yet, so it cannot sign in to HOST; run `rvs auth login --profile staging` to discover them``.
- The token goes only to git. It is never written to a file, a cache, a keyring, or the `rvs` credential store.
- When it cannot answer, it prints one line starting with `Ravenstash:` on standard error, such as ``Ravenstash: sign in with `rvs auth login` ``, `Ravenstash: Git repository not found or no access`, or, for a path that matches several Git repositories you can read, the server's message with the stable URL of each one. It then answers `quit=1`, so git neither prompts for a password nor asks another helper.

### `rvs ssh-key`

| Command | What it does |
| --- | --- |
| `rvs ssh-key add KEY-FILE` | Adds an SSH public key (a `.pub` file) to your account. `-` or no file reads standard input. |
| `rvs ssh-key add KEY-FILE --title TITLE` | Sets the title (`-t`). By default it is the key's comment, else this computer's host name. |
| `rvs ssh-key add KEY-FILE --type TYPE` | `authentication` (the default) for Git over SSH, `signing` for signed commits and tags, or `both`. |
| `rvs ssh-key list` | Lists your SSH keys (`ls` is the same command). `--json FIELDS` prints `createdAt`, `fingerprint`, `id`, `keyBits`, `keyType`, `lastUsedAt`, `title`, or `usage`. |
| `rvs ssh-key delete KEY` | Deletes a key, named by its ID (`uk_...`) or SHA-256 fingerprint. It asks for confirmation in a terminal; `--yes` (`-y`) skips it and is required without one. |
| `rvs ssh-key delete KEY --compromised` | Deletes a key that leaked: commits and tags it signed, earlier ones too, stop being verified. |

`rvs ssh-key add` refuses a private key (an OpenSSH, PEM, or PuTTY private key) before sending anything: "This is a private key; it was not sent." It prints the SHA-256 fingerprint it computed and the one Ravenstash reports, as `ssh-keygen -l` prints them.

Adding a key needs an `rvs auth login` sign-in approved in the browser within the last hour. An older one gets `RecentAuthenticationRequired`, printed as the server words it, with exit status 1; `rvs` does not start a sign-in itself. Run `rvs auth login` again, or add the key in the web app. Keys are personal: an access token in `RVS_TOKEN` or a CI job gets `CliSessionRequired`.

In PowerShell:

```powershell
rvs ssh-key add "$HOME\.ssh\id_ed25519.pub" --title "Work laptop"
Get-Content "$HOME\.ssh\id_ed25519.pub" | rvs ssh-key add -
```

### `rvs gpg-key`

| Command | What it does |
| --- | --- |
| `rvs gpg-key add KEY-FILE` | Adds an armored GPG public key to your account. `-` or no file reads standard input, for example `gpg --armor --export ann@example.com \| rvs gpg-key add -`. |
| `rvs gpg-key list` | Lists your GPG keys (`ls` is the same command). `--json FIELDS` prints `createdAt`, `emails`, `expiresAt`, `id`, `keyAlgorithm`, `keyCreatedAt`, `keyId`, `primaryFingerprint`, `revoked`, or `subkeyFingerprints`. |
| `rvs gpg-key delete KEY` | Deletes a key, named by its key ID, primary fingerprint, or ID (`gk_...`). It asks for confirmation in a terminal; `--yes` (`-y`) skips it and is required without one. |
| `rvs gpg-key delete KEY --compromised` | Deletes a key that leaked: commits and tags it signed, earlier ones too, stop being verified. |

`rvs gpg-key add` refuses a secret key block, and anything that is not an armored public key block, before sending anything. A signature verifies only when it names one of your verified emails; `add` lists the key's emails and marks those that are not verified. Unlike `gh gpg-key add`, there is no `--title`, which is refused (exit status 2): Ravenstash names a GPG key by its key ID and emails. Adding a key needs a recent sign-in, as for SSH keys.

The `gpg` pipeline above works in PowerShell too. A key file that Windows PowerShell 5.1 wrote with `>` is UTF-16; `rvs gpg-key add` and `rvs ssh-key add` read it.

## CI

`rvs ci` turns Ravenstash CI on for a Git repository, follows its runs, and manages the secrets, variables, and caches of its jobs, with `gh`'s nouns, verbs, options, and `--json` field names. CI is in private beta: an account without access gets `NotFound`, as for a Git repository that does not exist. To sign `rvs` in from another CI system, such as GitHub Actions, use [CI sign-in](../command-reference.md#ci-sign-in) and `rvs auth ci` instead.

`-R`, `--account`, `--profile`, `--json FIELDS`, and `-q/--jq` work as in [`rvs code`](#git-hosting), and so do the exit statuses. A command that acts on a run or a workflow asks which one in a terminal when none is named, among the newest runs. When its input or its output is not a terminal, as in `run view --json status | jq`, name one.

A command that changes something refuses an empty `-R`, `--account`, or `--profile` (exit status 2), so that `-R "$REPO"` with an unset variable never acts on another Git repository. A command that only reads takes an empty `-R` as not given, as `gh` does.

### Turning CI on (`rvs ci enable`, `disable`, `status`)

| Command | What it does |
| --- | --- |
| `rvs ci enable` | Shows what each workflow file of the default branch does and needs (events, labels, secrets, variables, environments, actions, errors), says which workflows will run, asks, and turns CI on. `-w FILE` (repeatable) lets only these workflows run and turns the others off; `--dry-run` stops after the report. Pushes from before start nothing. |
| `rvs ci enable` with CI on | Changes settings: `-w FILE`, `--new-workflows enabled\|ask` (`ask`: a Maintainer turns each new workflow on once), and `--fork-pull-requests` or `--no-fork-pull-requests` (in a private Git repository, only an Admin can turn them on). |
| `rvs ci disable` | Turns CI off: no event starts a run. Runs, artifacts, secrets, and variables stay. |
| `rvs ci status` | Shows whether CI is on, its settings, its workflows, the size of its caches, and the latest five runs. |

`enable` and `disable` need a Maintainer signed in with `rvs auth login`; an access token or a CI job cannot. When CI was on before, workflows that a person had turned off stay off unless `-w` names them. Without a terminal, both need `--yes`.

### Checking files (`rvs ci check`)

`rvs ci check [FILE]...` asks Ravenstash whether workflow files of the working copy are valid, before you commit them. Without a file, it takes every `.yml` and `.yaml` file of `.ravenstash/workflows/`, or of `.github/workflows/` when the first folder holds none, as CI does. The workflows of the same checkout that a file calls (`uses: ./...`) travel with it, and no other file does: links are not followed, as in CI. A called file that the checkout does not have is an error, also when the default branch still has it. A file outside of the two folders, or in a folder below them, is refused, because CI does not read it. Nothing is stored and nothing runs.

Each error is one line, `PATH:LINE:COLUMN: MESSAGE (CODE)`, and a note starts with `note:`. The exit status is 1 when a file is not valid, so the command fits a git `pre-commit` hook.

An action can name its source: `github+owner/name@v1` for github.com, `global+namespace/repo@v1` for a global namespace of Ravenstash, `internal+namespace/repo@v1` for an internal one of the account, or the stable reference of a Git repository (`gn/cr_...@v1`, `in/cr_...@v1`). A source that does not exist is an error. In `.ravenstash/workflows/`, a name without a source is an action of the Ravenstash catalog, and one that the catalog does not have is an error with the line to write instead. `check` does not ask whether an action of any other source exists: the job finds that out.

### Runs (`rvs ci run`)

A run is named by its number, which is also `github.run_id` in its jobs, or by its `wr_...` reference; a job by its number or `wj_...`. The `#18` of `CI #18 (4711)` only counts the runs of one workflow: the run is 4711.

| Command | What it does |
| --- | --- |
| `rvs ci run list` | Lists runs, newest first: `-b BRANCH`, `-c SHA`, `-e EVENT`, `-s STATUS`, `-u HANDLE`, `-w WORKFLOW`, `--created '>=2026-12-01'`, `-L` (default 20). `(outside)` marks a run of a fork, whose jobs get no secrets. In a pipe, the first two cells are the status and the conclusion, so the ID is the seventh, as in `gh`. |
| `rvs ci run view [RUN]` | Shows the state, the jobs, why a job waits or failed, annotations, notes about the workflow file, and artifacts. `-v` shows every step, `-j JOB` one job, `-a N` an earlier attempt, `-w` the page. |
| `rvs ci run view RUN --log` | Prints the log, `JOB`, `STEP`, and the line separated by tabs, and follows jobs that still run. `--log-failed` prints only failed steps, and says so when a job failed without one, such as when its time ran out. When everything ended and nothing failed, it prints nothing and exits 0, as `gh` does. A run that still runs without a failed job, or whose workflow file is not valid, has no such log, and the command exits 1. |
| `rvs ci run watch [RUN]` | Follows a run until it ends, with the logs of its jobs as they happen; every line names its job. In a repeated run, a job that did not run again shows its result, not its old log. `--compact` leaves the logs out, `-i SECONDS` sets how often the state is read (default 3). Ctrl+C stops watching, not the run. |
| `rvs ci run rerun [RUN]` | Repeats a run with the same commit; `--failed` only its failed jobs and those that need them, `-j JOB` one job and those that need it, `-d/--debug` with debug logs. |
| `rvs ci run cancel [RUN]` | Stops a run; `--force` at once, without clean-up steps. |
| `rvs ci run download [RUN]` | Downloads and unpacks artifacts, each into a folder with its name in `-D DIR`; `-n NAME` (a single one goes straight into the directory) and `-p PATTERN` choose. |
| `rvs ci run delete [RUN]` | Deletes a finished run with its logs and artifacts, or only its logs (`--logs`), after a confirmation (`--yes`). Only an Admin signed in with `rvs auth login` can; a record of the run stays. |
| `rvs ci run review [RUN]` | Opens the page where a person approves or rejects what the run waits for. Nothing can approve from the command line. |

`run view --exit-status` and `run watch --exit-status` exit with status 1 when the run ended other than `success`, `neutral`, or `skipped`. Without `--exit-status` they exit 0 whatever the result, as `gh` does. The rule differs from `gh`, where `run view` passes a cancelled run and `run watch` fails a skipped or neutral one. Sign-in errors exit 1, not 4.

`run download` checks each artifact against its size and, when its job reported one, its SHA-256. It never replaces a file. It refuses an archive whose files would leave the folder, one with folders nested far deeper than a build makes them, and one that holds a `.git` folder or would make a Git folder of another name, because the next `git` command there follows its hooks and settings. It writes through no link below the directory, and `--dir` cannot be a Git folder or lead through a link of a checkout; a link of your own outside of any checkout is fine. When it refuses an archive, nothing of it was written. Without a run, `-n` and `-p` take the newest artifact of each name in the Git repository that has not expired, but never one from a run that came from outside; name the run to get those.

In a terminal, a log keeps its colors and loses every other escape sequence; a color ends with its line, and hidden text is shown. `run watch` drops the runner's timestamps and marks; `run view --log` prints lines as they are stored. When a job writes faster than its log can be followed, both say how many lines they left out; `run view --log` prints all of them once the job has ended. A very long line can come cut while its job runs. Both say so at the end, and the log of the ended job has the whole line. When the end of a job's log has not arrived yet, both say so.

Inside a GitHub Actions job (`GITHUB_ACTIONS` is `true`), no log, name, or title that `rvs` prints as text is a command of the runner: `##[` becomes `## [`, and `::` at the start of a line `: :`. Values in `--json` output stay the same, because there `#` is written as `\u0023`; so do the objects and lists that `--jq` prints. A string that `--jq` picks is printed exactly as it is, so do not print one from somebody else to the job's log.

### Workflows (`rvs ci workflow`)

A workflow is named by its file name (`ci.yml`), its name, or its `wf_...` reference. When several have the same name, the active one is meant, and for `workflow enable` the one that is off; when more than one is left, pass the file name.

| Command | What it does |
| --- | --- |
| `rvs ci workflow list` | Lists active workflows and those that wait for a Maintainer; `-a/--all` adds disabled ones. |
| `rvs ci workflow view [WORKFLOW]` | Shows the events, the inputs of `workflow_dispatch`, and the latest runs. `-y/--yaml` prints the file (`-r REF` at a branch, tag, or commit), `-w` opens the page. |
| `rvs ci workflow run [WORKFLOW]` | Starts a workflow that has `workflow_dispatch`, at `-r REF` (default: the default branch), and prints the address of the run; as with `run rerun`, nothing else goes to standard output. Inputs: `-f NAME=VALUE`, `-F NAME=@FILE`, or a JSON object on standard input with `--json`. In a terminal without a workflow, it asks for the workflow and for each input that the file at `REF` has. |
| `rvs ci workflow enable\|disable [WORKFLOW]` | Turns a workflow on or off. A new one that waits needs a Maintainer the first time. |

### Secrets and variables (`rvs ci secret`, `rvs ci variable`)

Both work on the Git repository, on one of its environments (`-e/--env NAME`), or on an organization whose repositories share the value (`-o/--org ORGANIZATION`). Those of an organization need one of its administrators, signed in with `rvs auth login`; an access token or a CI job cannot read or change them.

| Command | What it does |
| --- | --- |
| `rvs ci secret list` | Lists secrets by name, with the time of their last use and last change. `rvs`, the web app, and the API never show a value again. |
| `rvs ci secret set NAME` | Sets a secret. The value comes from a hidden prompt, from standard input (without the line ends at its end), or from `--file FILE` (its exact bytes). `-f/--env-file FILE` sets every `NAME=VALUE` of a dotenv file; `${NAME}` in a value is stored as it is written, with a warning. The file is checked as a whole before the first secret is set. When one of them then cannot be set, the command stops and says which one it was and which were not tried, with root `--json` in `details`. `FILE` is a regular file, a link to one, or a pipe such as `<(...)`. |
| `rvs ci secret delete NAME` | Deletes a secret, after a confirmation (`--yes`). |
| `rvs ci variable list`, `get NAME`, `set NAME`, `delete NAME` | The same for values that are no secret. `set` also takes the value with `-b/--body`, and `get` prints it. |

A value on the command line is refused with `ValueOnCommandLine` and never shown, `gh`'s `--body` included:

```bash
printf '%s' "$NPM_TOKEN" | rvs ci secret set NPM_TOKEN
rvs ci secret set SIGNING_KEY --file key.pem --env production
```

Names have up to 255 letters, digits, and `_`, start with no digit or `GITHUB_`, and are stored in capitals. `RAVENSTASH_JOB_TOKEN` is refused too, for secrets and for variables: every job has its own token under this name (`${{ secrets.RAVENSTASH_JOB_TOKEN }}`, the same as `${{ secrets.GITHUB_TOKEN }}`). Other names that start with `RAVENSTASH_` are allowed. A value has at most 48 KiB. Only a variable may be empty, with `--body ''`, an empty `--file`, or `NAME=` in a dotenv file; empty standard input is refused, because a failed command in front of the pipe looks the same. With `--org`, `-v/--visibility all|private|selected` and `-r/--repos NAMESPACE/REPO` say which repositories get it, and `--no-repos-selected` lets none get it for now. A new one is `private`, and a new value of an existing one changes nothing about who gets it. An empty `--org` or `--repos` is refused.

The secrets and variables of an environment with protection rules change only in the browser: `set` and `delete` stop with `BrowserRequired` and the address of the page, before they ask for a value.

### Caches and environments (`rvs ci cache`, `rvs ci env`)

| Command | What it does |
| --- | --- |
| `rvs ci cache list` | Lists caches, the last used first: `-k PREFIX`, `-r REF` (a branch, or a full ref such as `refs/pull/3/merge`), `-S/--sort`, `-O/--order`, `-L` (default 30). |
| `rvs ci cache delete ID \| KEY` | Deletes one cache, or every cache with the whole key; `-a/--all` deletes all of them, and waits when there are more than the API deletes in a minute. With a key or `--all`, `-r REF` takes only the caches of one branch or full ref, such as those of a closed pull request (`--all -r refs/pull/3/merge`). `--all` without any cache exits 1, or 0 with `--succeed-on-no-caches`. |
| `rvs ci env list` | Lists environments, the number of their rules, and the last deployment. |
| `rvs ci env view ENVIRONMENT` | Shows its rules and its last deployment. Its rules change only in the browser: `-w` opens the page. |

Compared with `gh`:

- There are no Go templates (`--template`, use `--jq`), and no secrets of a person or for other products (`--user`, `--app`). Those flags are refused with the reason. `run list` always includes runs of disabled workflows, with or without `gh`'s `--all`. In a pipe, its time is when the run was created, not when its last attempt started.
- A `--json` conclusion is an empty text until there is one, `databaseId` is the number of a run or a job, and `ref` its reference; `workflowDatabaseId` is the `wf_...` reference of a workflow, which has no number. `numSelectedRepos` and `selectedReposURL` of `gh secret list` are not offered.
- `secret delete`, `variable delete`, and `run delete` ask first and need `--yes` without a terminal. `cache delete` asks nothing, as in `gh`.
- There is no `GH_REPO`: pass `-R` on each line, after the subcommand. Switches take no value (`--exit-status`, not `--exit-status=true`), `run view` takes `--job` or `--attempt`, not both, and `run download` without a terminal needs a run, `-n`, or `-p`.
- There is no `ruleset` command (branch rules are in the settings of the Git repository in the web app) and no `attestation` command.

## Private Networks

`rvs net` joins this device to Ravenstash private networks and manages networks, devices, registration keys, access policies, DNS, and subnet routes and exit nodes. `rvs network` is the same command group under another name. Private Networks is in private beta: neither is listed in `rvs --help`, and for an account without access, the commands that add or change something stop with `PrivateNetworksBetaAccessRequired` and the server's message. Reading, and taking access away (removing a device, expiring a device key, revoking a registration key, deleting a network), keep working.

### Installing the Private Networks client

`rvs net install [--track stable|unstable] [--tray] [--method auto|apt|dnf|zypper|apk|pacman|archive] [--dry-run] [--yes]` installs the Private Networks client, `rvs-net` and its service `rvs-netd`, on this Linux device from the Private Networks packages at `https://releases.ravenstash.com/net`. It then starts the service and ends with the next step, `rvs net up`. It needs no sign-in. On Windows and macOS it says how to install the client there and exits with status 1.

`rvs net install` reads `/etc/os-release` and the machine's architecture and uses the distribution's package manager:

- APT on Debian, Ubuntu, and Raspberry Pi OS, for amd64, arm64, and 32-bit Arm.
- dnf on Fedora, Red Hat Enterprise Linux and its rebuilds, and Amazon Linux.
- zypper on openSUSE and SLES.
- apk on Alpine.
- pacman on Arch Linux and Manjaro.

dnf, zypper, apk, and pacman are used on amd64 and arm64 only. Another distribution or architecture gets the release archive, `rvs-net_X.Y.Z_linux_ARCH.tgz`. The archive puts `rvs-netd` in `/usr/sbin`, `rvs-net` in `/usr/bin`, and its systemd units or OpenRC script in place.

`--method` chooses the method; a method that cannot work on this device stops with `NetInstallUnsupported`. `--track unstable` installs prereleases. The install makes you the operator of `rvs-netd` (`rvs-net set --operator=USER`), so `rvs net up` and the tray work without `sudo`. `--tray` also installs `rvs-net-tray`. The APK repository and the archive have no tray.

| Method | What `rvs net install` sets up |
| --- | --- |
| `apt` | The repository key in `/usr/share/keyrings/rvs-net-archive-keyring.gpg` and `/etc/apt/sources.list.d/rvs-net.list`, signed by that key; then `apt-get update` and `apt-get install --yes rvs-net`. |
| `dnf`, `zypper` | The repository key in `/etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-net`, imported with `rpm --import`. Then `/etc/yum.repos.d/rvs-net.repo` or `/etc/zypp/repos.d/rvs-net.repo`, with `gpgcheck=1`, `repo_gpgcheck=1`, and that local key as `gpgkey`; then `dnf install` or `zypper install`. |
| `apk` | The repository key in `/etc/apk/keys/rvs-net-1.rsa.pub` and the track's line in `/etc/apk/repositories`, in place of an earlier Private Networks line; then `apk add --update-cache rvs-net`. |
| `pacman` | The repository key, added with `pacman-key --add` and signed locally with `pacman-key --lsign-key`; then `pacman -U` with the package of the version named in the track's signed manifest. |
| `archive` | The archive of the version named in the track's signed manifest, checked against the manifest's size and SHA-256, and the files in it. |

The service starts with `systemctl enable --now rvs-netd`, or with `rc-update add rvs-netd default` and `rc-service rvs-netd start` under OpenRC. Without a running service manager, as in a container, `rvs net install` prints how to start `rvs-netd` instead.

`rvs` checks every key before it trusts it:

- It downloads the keys and the signed manifest without privileges, into a private temporary directory.
- It accepts an OpenPGP key only when the key and each subkey have a fingerprint that `rvs` pins.
- It accepts the Alpine key only when its SHA-256 is pinned.
- The release manifest's signature must chain to a pinned Private Networks release root key.
- The package manager then checks each package against the installed key.

The pinned keys are part of `rvs` itself: no option or environment variable adds one. Until an `rvs` release pins the Private Networks keys, `rvs net install` stops with `NetKeyNotPinned` before it downloads anything; `--dry-run` still shows the plan. A key that is not the pinned one stops the install with `NetKeyMismatch`, and a manifest or archive that does not verify stops it with `NetReleaseUnverified`. Both stop before any change.

`rvs net install` shows the exact commands it runs as root, through `sudo` when you are not root, and asks before it runs them. Without a terminal it needs `--yes`, and stops with `ConfirmationRequired` otherwise. `--dry-run` shows the plan and the next steps, with no downloads or changes. Root `rvs --json` prints the plan as one JSON object on standard output; what the steps print goes to standard error.

When the Private Networks client is already installed, `rvs net install` prints how to upgrade it with the same package manager, or with `rvs-net update` for the archive. If an earlier install stopped before it started the service or named an operator, it shows those steps and asks before it runs them, as above; an operator that is set already stays. Otherwise it changes nothing. An install from the archive that stopped partway starts over.

Other errors:

- `NetDownloadFailed`: a download failed.
- `NetInstallFailed`: a step failed. The steps before it stay done, and `rvs net install` finishes the rest when you run it again.
- `RootRequired`: you are not root and `sudo` is not installed.

`RVS_NET_PACKAGES_URL` names another `https://` address for the Private Networks packages, as it does for the client itself. The pinned keys still apply.

### Joining this device

`rvs net up` mints a short-lived, one-use registration key with your sign-in and runs `rvs-net up`, the Private Networks client's command, with it: the device joins the network and belongs to you. A device that is in a network already stays in it (see below). Otherwise `--network NETWORK` names the network; without it, `rvs net up` uses the account's only network, and among several it asks which one in a terminal, and without one stops with `AmbiguousNetwork` (exit status 2). An account without a network gets its first one, named `main`: a personal account at once, and an organization when one of its admins confirms it in a terminal, because every member can then connect devices to it. Without a terminal, an organization's admin runs `rvs net create` first. `--ephemeral` registers the device as ephemeral, so the network removes it soon after it goes offline. `--account` and `--profile` work as for the other commands. Every other argument goes to `rvs-net up` unchanged and in order, such as `--hostname NAME`, `--shields-up`, `--accept-routes`, or `--force-reauth`. `rvs net up` also passes the network's control server, as the server names it, as `--login-server URL`, unless you pass `--login-server` yourself. When `rvs-net` fails or is interrupted, `rvs net up` revokes the key it minted and ends with `rvs-net`'s status; if the key cannot be revoked, it says so in one line, and the key expires on its own within minutes.

`rvs-net up` reads the key from a file that only you can read, given as `--auth-key=file:PATH` and removed when `rvs-net` ends, also when a signal stops it. The key never appears on a command line, in the environment, or in the output of `rvs`. `rvs net up` takes no `--auth-key`; to join with a registration key of your own, run `rvs-net up --auth-key ...` directly.

#### Joining with tags, from CI and Kubernetes

With `--tag TAG`, the device belongs to its tags instead of to you, as a server does, and needs no approval. Repeat `--tag` for several tags, as `NAME` or `tag:NAME`. The network's access policy names who may apply a tag. Such a device stays in the network unless you pass `--ephemeral`.

A CI job or a pod that signs in as a workload (`RVS_WORKLOAD`, see [Kubernetes workload sign-in](#kubernetes-workload-sign-in)) joins this way without a stored key or token:

```sh
rvs net up
ssh deploy@web
rvs net logout
```

The workload needs access to enroll tagged devices in the network, and a trust rule of Read + Publish. With one tag in that access, `rvs net up` uses it unasked; with several, it stops and lists them until you pass `--tag`. An access token that may only enroll devices works the same way.

The device of a workload or of such a token is ephemeral: `rvs net logout` removes it at once, and otherwise the network removes it some time after it goes offline. `--keep` keeps the device of a pod, for a program that runs for long; a CI job's device is always ephemeral. A workload sees and manages only the devices it joined, with `rvs net device list`, `get`, `rename`, `set`, `expire`, and `remove`. The registration key works once and for ten minutes at most, and `rvs net key create` makes a workload no other kind.

Without `--network`, `--account`, and `--profile`, `rvs net up` never takes a device out of the network it is in, and creates no other network. It first reads the network and its state from `rvs-net`:

- A device that is signed in, connected or not, comes up without a new key. Without options `rvs net up` runs a bare `rvs-net up`, the one form that keeps every setting of the device, or nothing when the device is connected already. With options it runs `rvs-net up --login-server URL OPTIONS`, where `URL` is the control server exactly as the device holds it; `rvs-net up` then stops when the options leave out a setting that differs from the default, and shows the whole command.
- A device that waits for approval gets no new key either: `rvs net up` says that a Network Admin has to approve it (`rvs net device approve`), and `rvs-net up` waits for that. You can stop it and run it again later; the device stays registered.
- A device whose key expired signs in again with a new key and keeps its settings. So does one whose last registration key was refused, such as a key revoked when `rvs net up` was interrupted. `--force-reauth`, `--tag`, and `--ephemeral` always make a key, and so does a `--login-server` other than the device's. The key is for the network the device is in. When the account you act for does not have that network, `rvs net up` stops with `NotFound` before it changes anything: pass `--account` with the network's account to stay in it, or `--network` or `--account` to take the device to another one. It also asks for `--network` when the client no longer knows the name of its network, as after a key that failed with a Private Networks client up to 0.1.8.

When a new key comes with options that leave out a setting, `rvs-net up` shows a command whose key file is gone by then: run `rvs net up` with the options that command lists, such as `--accept-routes`.

A device is connected to one network at a time, and keeps its sign-in to each network it joined. When `--network`, `--account`, or `--profile` leads to the network it is in, `rvs net up` works as above, and mints a key only when that network is on another control server. When it leads to another network, `rvs net up` says so and leaves the first one. If the device has a sign-in to the other network, `rvs net up` switches to it and needs no new key unless that sign-in expired. With `--force-reauth`, `--tag`, or `--ephemeral`, it switches first too and then signs in again there, so the device keeps its settings in that network, such as the routes it advertises. Without a sign-in to the other network, it mints a key and runs `rvs-net login` with it, which adds a sign-in next to the others. `rvs-net login` takes the options of `rvs-net up` except `--json` and `--reset`, which `rvs net up` then refuses, and `--accept-risk` and `--force-reauth`, which it leaves out. The new sign-in keeps the settings of the device, such as `--shields-up` and `--accept-routes`, unless an option says otherwise; with a Private Networks client up to 0.1.8, it starts with the default settings, so pass the ones you need. When signing in fails or is interrupted, also while the device waits for approval, `rvs net up` revokes the key and the device goes back to the network it was in. `rvs net switch NETWORK` changes networks without a sign-in to Ravenstash, and `rvs net switch --list` shows the networks this device joined. `NetSwitchFailed` says that the device stayed in its network.

`rvs net up` needs the Private Networks client: `rvs-net` and its service, `rvs-netd`. When `rvs-net` is not in an absolute `PATH` directory, it stops with `NetClientNotFound` before minting anything, with a hint for the operating system. While Private Networks is in private beta, Ravenstash support gives you the client. On Linux, install its package with your package manager, start the service with `sudo systemctl enable --now rvs-netd`, and let your user manage it with `sudo rvs-net set --operator=$USER`; once an `rvs` release pins the Private Networks keys, [`rvs net install`](#installing-the-private-networks-client) does this. On Windows, run its installer, which needs an administrator, adds `rvs-net` to `PATH`, and starts the service; then open a new terminal. On macOS, install its package with `sudo installer -pkg FILE.pkg -target /`, which installs `rvs-net` and starts the service. The Windows and macOS installers are not signed yet, so Windows warns about an unknown publisher and macOS does not open the package from Finder when a browser downloaded it.

`rvs net up` also stops before it creates anything when `rvs-net` cannot do its part: with `NetServiceUnavailable` and the client's own message when `rvs-netd` does not answer, and with `NetOperatorRequired` when your user may not manage it.

| Command | What it does |
| --- | --- |
| `rvs net up [--network NETWORK] [--account ACCOUNT] [--profile PROFILE] [--tag TAG]... [--ephemeral\|--keep] [OPTIONS]` | Joins this device to a network with a one-use registration key, as yours or with tags, then runs `rvs-net up OPTIONS`; a device signed in already comes up without a new key. Takes the device to another network only with `--network`, `--account`, or `--profile`. |
| `rvs net down` | Disconnects this device from its network; it stays registered. |
| `rvs net switch NETWORK` | Takes this device to another network it joined, by its DNS domain, or its ID in `rvs net switch --list`. |
| `rvs net status` | Shows this device's connection and its peers. |
| `rvs net ping PEER` | Pings a peer by name or address, over the private network. |
| `rvs net netcheck` | Checks this device's network conditions for Private Networks. |
| `rvs net ip [PEER]` | Shows this device's addresses in its private network, or a peer's. |
| `rvs net serve PORT` | Shows a program that listens on this device's `PORT` to the network, over HTTPS; also a folder, a text, or a TCP port. `--bg` keeps it after a restart, `status` shows what is served, and `reset` stops all of it. |
| `rvs net cert NAME` | Gets an HTTPS certificate for this device's HTTPS name, as files for a program of yours. |
| `rvs net logout` | Signs this device out of its network and removes its key. |

`down`, `switch`, `status`, `ping`, `netcheck`, `ip`, `serve`, `cert`, and `logout` run the `rvs-net` command of the same name with every argument unchanged, `--help` and `--json` included, and need no sign-in. As with the [package-tool commands](../command-reference.md#package-tool-commands), `rvs-net` stays in the terminal's job, signals reach it once, and `rvs` ends with its exit status or dies from the signal that stopped it.

### Networks, devices, and registration keys

| Command | What it does |
| --- | --- |
| `rvs net list` | Lists the account's networks that you have a role in. |
| `rvs net get [NETWORK]` | Shows a network: its account, your role and the role of every member, its DNS domain, its settings, and its address ranges. |
| `rvs net create [NAME]` | Creates a network in the account, named `main` without `NAME`. `--device-approval` or `--no-device-approval`, `--key-expiry-days DAYS` (1 to 365), `--member-role user\|admin\|none` (the role of every member of the organization), and `--ipv4-pool CIDR` (repeatable) set its settings. |
| `rvs net set [NETWORK]` | Changes `--name`, `--device-approval` or `--no-device-approval`, `--key-expiry-days`, `--member-role`, or `--ipv4-pool`. |
| `rvs net delete NETWORK` | Deletes the network with its devices and registration keys. |
| `rvs net device list` | Lists the network's devices with their owner or tags, OS, address, status, and key expiry. |
| `rvs net device get DEVICE` | Shows a device: its DNS name, its HTTPS name, its subnet routes and exit node with who approved them, the exit node it uses, its peer relay, whether its SSH server is on, and the names it asked HTTPS certificates for. |
| `rvs net device rename DEVICE NEW-NAME` | Renames a device in the network. With `--https`, changes its HTTPS name instead, the public name in its certificates: what the device serves over HTTPS then stops until `rvs net serve` runs on it again, so the command asks first (`--yes` skips the question). |
| `rvs net device set DEVICE` | Changes whether every name below the device's, such as `app.DEVICE`, leads to it too: `--subdomains` or `--no-subdomains`. |
| `rvs net device approve DEVICE` | Approves a device that waits for a Network Admin. |
| `rvs net device expire DEVICE` | Expires the device's key now: it disconnects until it signs in again. |
| `rvs net device remove DEVICE` | Removes a device from the network. |
| `rvs net key list` | Lists the network's registration keys, used and revoked ones included. |
| `rvs net key create` | Creates a registration key: `--reusable`, `--ephemeral`, `--pre-approved`, `--tag TAG` (repeatable; `NAME` or `tag:NAME`), `--expires-in-days DAYS` (1 to 90, default 1), and `-d TEXT`. |
| `rvs net key revoke KEY` | Revokes a registration key; the devices it registered stay. A revoked key stays in `key list` as `revoked` until Private Networks deletes it, 90 days after it stopped working; revoking it again changes nothing. |
| `rvs net policy get` | Prints the network's access policy on standard output alone, and its version, who saved it, and why on standard error; `--version N` prints a saved version, `-o FILE` writes it to a file, also with `--json`. |
| `rvs net policy test FILE` | Checks a policy file against the network without saving it: grammar, names, and the file's `tests` and `sshTests`. |
| `rvs net policy apply FILE` | Shows which device pairs gain or lose access, asks, and saves the file as the next policy version; `-m TEXT` says why, `--dry-run` saves nothing. It says so when the server compared only a part of the devices of a large network. |

A network belongs to an account, and most accounts have one; an account has at most 3. Each has its own devices, addresses, access policy, and DNS domain, and no network reaches another. In an organization, every member can connect devices to a network, unless `--member-role none` keeps it to the organization's admins and the Teams with a role in it.

`NETWORK` is a network's name or its `nw_...` ID. Names are looked up in the account chosen with `--account`, `rvs account switch`, or `RVS_ACCOUNT_REF`, else in the default account of the sign-in; a personal access token, organization automation token, or CI workload acts for its own account. The account goes to the server as the `account_ref` query parameter, never in a request body. An account the sign-in or token cannot act for answers `NotFound`, as a network that does not exist does; `rvs net` then names the account and says to check `--account` and `RVS_ACCOUNT_REF`. The device and key commands take `--network`; without it they use the account's only network, and among several ask as `rvs net up` does. `DEVICE` is a device's name, `nd_...` ID, or IPv4 or IPv6 address in the network, and `KEY` is a registration key's `nk_...` ID; `nw_...`, `nd_...`, and `nk_...` IDs take 8 to 12 characters. Network Admins see and manage every device and the registration keys; other people see and manage their own devices. A device's status is `online` while it is connected and has reported to Private Networks recently, and `offline` otherwise; `LAST SEEN` is `now` for an online device. The listings read every page of the server's answer.

`rvs net key create` prints the new key's secret once, on standard output alone, and its properties on standard error, so `KEY=$(rvs net key create --tag ci)` keeps only the secret. Ravenstash keeps only a digest of it. Standard error also shows the command that joins a Linux device with it, `sudo rvs-net up --auth-key=file:KEY_FILE --login-server=URL`, with the network's control server as the server names it. A tagged key's devices belong to their tags, not to you, and their keys do not expire. Private Networks revokes a key with the sign-in or token that created it: `rvs auth logout`, revoking or rotating the token, or saving its access again in the web app revokes every registration key it created, the ones `rvs net up` minted included; devices that joined with them stay. A key created in the web app stays until it expires or is revoked. A key without `--tag` registers devices that belong to the person who created it, so it, like `rvs net up`'s minted key, needs a person's sign-in or personal access token; with an organization automation token or a CI workload, Private Networks refuses it with `PersonRequired`, whose hint says to create a key with `--tag`.

A token whose access lets it enroll devices in a network, without the Admin role, has the role `enroll` there in `rvs net list`. It creates keys only with `--tag`, each tag one that its access names or one that such a tag owns in the network's `tagOwners`, and a personal access token's person must also be a Network Admin or own each tag. Its keys expire no later than the token. Without `--tag`, Private Networks refuses the key with `AdminRequired` (`PersonRequired` for an organization automation token or a CI workload), and the hint says to pass `--tag`; a tag it may not apply answers `TagNotOwned`. The token reads the network and lists and revokes only the keys it created; its devices, policy, and DNS settings answer `NotFound`.

Every change, `rvs net up`'s minted key included, sends an idempotency key: new for each run of a command, and the same in every retry of its request. `rvs` retries a change after a connection error, a rate limit, a change with the same key that is still running (`ServiceBusy`), or an answer that its outcome is unknown (`OutcomeUnknown`), and Private Networks then answers the first result again instead of making the change twice. Private Networks never keeps a registration key's secret, so a replayed key comes back without it: `rvs` revokes that key and creates another under a new idempotency key. A change refused with `IdempotencyConflict` changed nothing; run the command again. Deleting needs no key.

### Access policy

A network's access policy says which devices reach which, on which protocols and ports. It is one HuJSON document (JSON with comments and trailing commas) in the policy grammar of Tailscale: `grants`, `acls`, `groups`, `tagOwners`, `hosts`, `autoApprovers`, `nodeAttrs`, `ssh`, `tests`, and `sshTests`, at most 512 KiB. Every network starts with version 1: members reach their own devices, Network Admins reach every device, and tagged devices reach nothing until a rule grants them. Only Network Admins read and change the policy. Private Networks keeps a network's newest 100 saved versions, and always the one in force; `rvs net policy get --version N` for an older one stops with `NotFound`.

People and Teams are named the Ravenstash way: `user:HANDLE` is a person by their handle, `group:TEAM` an organization Team, `group:NAMESPACE/TEAM` a Team of that namespace, and `autogroup:member`, `autogroup:admin`, `autogroup:self`, and `autogroup:tagged` work as their names say. A Team renamed later keeps its place in the policy; a Team that is deleted grants nothing, and the policy must drop it before the next version can be saved. `tagOwners` decides who may apply the tags it lists: a tagged registration key can be created, and used, only by an owner of each of those tags; a tag it does not list may be applied by Network Admins. A token's enroll access adds the tags it names, and the tags they own, to what the token may apply, and a personal access token never more than its person may.

`rvs net policy test FILE` and `apply FILE` read the file, or standard input for `-`. `test` ends with exit status 1 and `PolicyInvalid` when the policy is not valid, after naming each problem with its line and column and each failed test. `apply` saves only a valid policy whose tests hold, and only when no other version was saved since its preview; otherwise it stops with `PolicyInvalid` or `RevisionConflict` and saves nothing. Applying the text in force saves no new version.

### DNS

Private Networks names each device `DEVICE.LABEL.<network domain>`: `DEVICE` is the device's name in the network (its host name's first label, with `-1`, `-2` when taken; `rvs net device rename` changes it) and `LABEL` is the network's DNS label, two random words such as `amber-falcon`. Devices also reach each other by `DEVICE` alone, through the search domain `LABEL.<network domain>`. A Network Admin may change the label once, to a free label from `rvs net dns labels`.

| Command | What it does |
| --- | --- |
| `rvs net dns get` | Shows the network's Private Networks DNS settings: on or off, the label, global resolvers, split DNS routes, search domains, extra records, and HTTPS certificates. |
| `rvs net dns set` | Reads them, then changes them (Network Admins): `--enable` or `--disable`, `--override-local-dns` or `--no-override-local-dns`, `--resolver ADDRESS`, `--route DOMAIN=RESOLVER[,RESOLVER]`, `--search-domain DOMAIN`, `--record NAME=ADDRESS` or `--record NAME=DEVICE` (each repeatable), the matching `--clear-resolvers`, `--clear-routes`, `--clear-search-domains`, and `--clear-records`, `--label LABEL`, and `--https` or `--no-https`. |
| `rvs net dns labels` | Lists free labels for the network's one label change (Network Admins). |
| `rvs net dns status` | Shows this device's DNS as the Private Networks client applies it; runs `rvs-net dns status` with the same arguments, such as `--all` or `--json`, and needs no sign-in. |

`get`, `set`, and `labels` take `--network`, `--account`, `--profile`, and `--json`, as the device commands do. Each list option of `set` replaces the network's whole list, and options you leave out keep their values. A resolver is an IP address, `IP:PORT`, `[IPv6]:PORT`, or a DNS-over-HTTPS URL whose host is an IP address, such as `https://9.9.9.9/dns-query`; it may be a device of the network, at its Private Networks address. With `--override-local-dns`, devices send every name Private Networks does not answer to the global resolvers; without it, the global resolvers are only fallbacks and devices keep their own. A split DNS route sends the names under its domain to its resolvers. `--record db=100.112.0.9` adds the record `db.LABEL.<network domain>`: an A record for an IPv4 address, AAAA for IPv6. `--record wiki=homeserver` makes `wiki` follow that device, named by its name or `nd_...` ID: the record always has the device's IPv4 address, also after a rename. When the device is removed, the name leads nowhere until you set the record again. `--disable` turns Private Networks DNS off: devices then get no names, search domain, resolvers, routes, or records from Private Networks, and the settings are kept for when it is turned on again. `set` sends the `revision` of the settings it read, so a change someone else made in between is never overwritten: Private Networks refuses it with `RevisionConflict`, and running the command again applies it to the new settings. Refusals keep Private Networks' codes: `ValidationFailed` names the refused field and rule, `NameConflict` a label or record name already in use, `DnsLabelAlreadyChanged` a second label change, and `RevisionConflict` a change made meanwhile.

`rvs net dns set --https` lets the devices of the network get an HTTPS certificate, so that browsers trust what they serve with `rvs net serve`. **Names become public:** every HTTPS certificate is listed in public logs, for good. So a certificate is not for the device's own name, but for its HTTPS name, `HTTPS-NAME.LABEL.<network domain>`: two random words, given to each device when certificates are turned on or when it joins later. The list shows this name and the network's label, and no address and not the device's own name. `rvs net device rename DEVICE NEW-NAME --https` changes it; `rvs net device get` shows it. `rvs net serve` uses this name with an `rvs-net` later than 0.1.9. Other devices of the network find the device by its HTTPS name once it asked for a certificate. A device asks for its certificate the first time it serves something over HTTPS, or with `rvs net cert`, and its key never leaves the device. `--no-https` turns this off: what `rvs net serve` shows over HTTPS in the network stops at once. Certificates are not taken back: programs that use certificate files go on until the certificate ends, after four months at the latest, and cannot renew it, and the names stay in the logs. HTTPS certificates need Private Networks DNS, so `--disable` has the same effect while they are on, until `--enable`. The label is part of every certificate's name, so `--label` also stops what is served over HTTPS. Each of the four says so and asks a Network Admin first; `--yes` skips the question, and without a terminal they need it (`ConfirmationRequired`). When the server does not offer them yet, the command stops with `FeatureNotEnabled` or `HttpsCertificatesUnavailable` and changes nothing.

`rvs net cert` writes files that nobody renews: run it again before the certificate ends. What `rvs net serve` serves is renewed by itself. After a device's HTTPS name or the network's label changes, run `rvs net serve` again on each device that serves something. Serving opens nothing by itself: the network's access policy decides who reaches the port.

### Subnet routes and exit nodes

A device can route to the networks behind it, such as a home LAN or a VPC, and can send other devices' internet traffic as an exit node. The device advertises them with the Private Networks client: `rvs-net set --advertise-routes=10.1.0.0/24,192.168.1.0/24` or `--advertise-exit-node`, or the same options of `rvs net up`. A route carries traffic only while the device advertises it and it is approved, by a Network Admin or by the access policy's `autoApprovers`; the policy decides which devices may use it (`autogroup:internet` for exit nodes). When several devices advertise one route, one serves it and the others stand by to take over.

| Command | What it does |
| --- | --- |
| `rvs net route list` | Lists the network's subnet routes, then its exit nodes: each with its device, whether the device advertises it, whether it is approved, whether it serves traffic now, and who approved it. It reads every page of the server's answer. |
| `rvs net route approve DEVICE [ROUTE]... [--exit-node]` | Approves subnet routes of a device, and with `--exit-node` the device as an exit node (Network Admins). |
| `rvs net route revoke DEVICE [ROUTE]... [--exit-node]` | Revokes them (Network Admins). |

The commands take `--network`, `--account`, `--profile`, and `--json`, as the device commands do. Network Admins see the routes of every device; other people see those of their own devices. A `ROUTE` is a CIDR prefix without host bits, such as `10.1.0.0/24` or `fd00:1::/64`; `--exit-node` stands for both exit routes, `0.0.0.0/0` and `::/0`, which `approve` and `revoke` do not take as a `ROUTE`. `approve` and `revoke` need a `ROUTE` or `--exit-node`, and print the device's routes afterwards. Approving an approved route or revoking one that is not approved changes nothing. A route may be approved before the device advertises it, and stays approved when the device stops advertising it. Revoking a route that the device still advertises keeps the policy's `autoApprovers` from approving it again until the device stops advertising it; `list` shows it as `revoked`.

`list` shows who approved each route: `person`, `automation` (an organization automation token or a CI workload), `policy vN` (the `autoApprovers` of policy version N), or `Ravenstash support`, after a person's name when Private Networks knows it, such as `ada (person)`; Ravenstash support approvals never name the operator. `rvs net device get` shows the approver the same way and names the exit node the device uses, `NAME (nd_...)`, also when you cannot see that device. `SERVING` is `yes` for the device that carries a route's traffic now, `standby` for another online device that advertises the same approved route, and `no` otherwise, `no (offline)` when only the device being offline stops it. An exit node serves while its device is online. Refusals keep Private Networks' codes: `RouteNotAllowed` for a route that overlaps the network's own addresses, `LimitReached` with the name `routes_per_device`, and `ValidationFailed` for a value that is not a route.

`rvs net delete` asks you to type the network's name in a terminal, and `device expire`, `device remove`, `key revoke`, and `policy apply` ask yes or no. Without a terminal, or with JSON output, they need `--yes`; without it they stop with `ConfirmationRequired` and exit status 1 and change nothing.

Every command of these groups takes `--json`, which prints the server's objects unchanged: one object, or a list for a listing (`key create` prints the key with its secret, `key revoke` the key as revoked, `policy test` and `policy apply --dry-run` the server's check, `route list` the list of exit nodes and subnet routes, each with its `kind`, and `route approve` and `revoke` the device). Root `rvs --json` does the same. A network names its `account` (`ref`, `handle`, `type`); a device's `owner`, a policy version's `author`, and a route approval's `by` are one person object, with `type` (`user`, `credential`, `operator`, `system`, `coordinator`, or `policy`), `principal_id`, `handle`, and `display_label`; a device's key expiry is `key_expires_at`, null for a tagged device. `rvs net create` and `rvs net set` send the settings they change in one `settings` object, the shape a network answers. Objects may gain fields and values; `rvs` ignores the ones it does not know. Errors use the envelope and exit statuses of [Git hosting](#output-and-exit-status), with Private Networks' codes, such as `PrivateNetworksBetaAccessRequired` (whose hint names the reason when it is neither a missing invitation nor access turned off, such as a hold on the whole account), `AdminRequired` (a change only a Network Admin may make), `LimitReached` (with `name`, `limit`, and `used` in `details`), `ValidationFailed` (also for an unknown query parameter), `NameConflict`, `DnsLabelAlreadyChanged`, `RevisionConflict` (with `current_revision`, or `current_version` for a policy, in `details`), `RouteNotAllowed`, `PolicyInvalid`, `TagNotOwned`, `PersonRequired`, `IdempotencyConflict`, `ServiceBusy`, `NotFound`, `AmbiguousNetwork`, `AmbiguousDevice`, `NetSwitchFailed`, and `NetClientNotFound`. `PrivateNetworksUnavailable`, `PlatformUnavailable`, and any other 502, 503, or 504 answer, after `rvs` has retried, say to try again in a few minutes. `ServiceUnavailable` with the reason `platform_projection_pending` says that the account is still being set up for Private Networks. Codes and reasons are open sets: an unknown one keeps the server's message.

## Secrets

`rvs secrets` keeps the values of a project's environments in folders. A new project has the environments `dev`, `staging`, and `prod`; `prod` is protected, so nobody uses its values until access is given in the browser. Secrets management is in private beta: for an account without access, commands stop with `SecretsBetaAccessRequired` and exit status 1: "Secrets management is not turned on for ACCOUNT. Contact support@ravenstash.com."

### Choosing the project and environment

`--project` takes a reference (`sp_...`), `NAMESPACE/NAME`, or `NAME`, and needs `--env`, which takes an environment slug such as `dev` or a reference (`se_...`). `--path` names a folder, such as `/api`; commands that read several folders take it more than once, up to 20. Without `--path`, a command uses the linked folder, else `/`.

There is no default environment. Without `--project`, a command uses the nearest `rvs.toml` with a `[secrets]` table, looking in the working directory and its parents up to the directory that holds `.git`, and stops with `SelectionRequired` (exit status 2) when there is none. `--env` on a linked command keeps the linked project and changes the environment.

`--account` takes a typed handle (`user:USERNAME` or `org:HANDLE`) or a bare handle, and `RVS_ACCOUNT_REF` is used next. Otherwise a session uses the account recorded when the link was trusted, else the one chosen with `rvs account switch`, and a token or CI workload acts for its own account. `--profile NAME` (`-p`) picks another profile.

### The `rvs.toml` link

`rvs secrets init` writes the `[secrets]` table: the project, environment, and folder as references, with their names for display. It holds no host, profile, account, token, or value, so it is safe to commit. `rvs` refuses a link file that is a symbolic link, larger than 64 KiB, or writable by other users.

A link is used only once you trust that exact file on this computer. Trust is kept in `trusted-links.toml` in the `rvs` home, by the file's path and SHA-256, so any change to the file needs trusting it again. `init --project P --env E` trusts the file it writes. For a link someone else wrote, `init --trust` shows what it selects and asks; signed in with `rvs auth login`, any command in a terminal does the same. A token or CI workload session never trusts such a file: pass `--project` and `--env`, or set `RVS_SECRETS_TRUST_LINK=1` for the job to use the link without the check. A link never selects a protected environment; pass `--env` for one. `init --clear` deletes a link file that holds only the `[secrets]` table and forgets its trust.

`rvs secrets status` shows the credential, the link and its trust, and what commands select there. It exits 0 when the credential works, else 1.

The account goes to the server only as the `account_ref` query parameter. A project in an account the sign-in or token cannot act for answers `NotFound`, as a project that does not exist does; the message then says to pass `--account` or run `rvs account switch` (as a member of that account), or, for `RVS_TOKEN` and CI workloads, which act for one account only, to drop an `--account` or `RVS_ACCOUNT_REF` that names another one.

### Confirmations

`delete`, `rollback`, `import`, `change revert`, and `folder delete` send the change set as a preview, stop on problems, show what they will change, and ask in a terminal; then they apply exactly the previewed change set, and they are refused if the environment changed in between. `set` asks only when the name matches a stored one in another case. `init` asks before it replaces an `rvs.toml`, and `export` and `example-env` before they replace a file. Without a terminal, or with root `--json`, they need `--yes`; otherwise they stop with `ConfirmationRequired`, or `KeyCaseConflict` for `set`.

### Output and exit status

Results go to standard output and messages to standard error. With root `rvs --json`, results are one JSON object, and errors are one object on standard error: `{"level": "error", "message", "code"}`, plus `details`, and for answers from the server `http_status` and `request_id`. Only `get --plain` and `export` write values, and `run` passes them to the program; root `--json` results, messages, and errors never hold one.

The results of writes list their items with an `outcome` in the past tense, as the server names it: `created`, `updated`, `unchanged`, `renamed`, `deleted`, `restored`, `rolled_back`, `folder_created`, `folder_renamed`, `folder_deleted`, `include_added`, `include_removed`, `include_moved`, or `rejected` with its `problem`; an include change adds `include`, and a folder delete `counts`. `change list` and `change show` name the `client` that wrote a change set, such as `{"name": "rvs", "action": "import"}`. Server errors carry their public codes, such as `ValidationFailed` (which names the refused fields by location), `Forbidden`, `NotFound`, `LimitExceeded` (with the limit's maximum), `RevisionConflict`, `NameConflict`, and `ServiceUnavailable`; codes and outcomes `rvs` does not know keep the server's message.

| Status | Meaning |
| --- | --- |
| 0 | Success. A group without a command, such as `rvs secrets folder`, prints its help. |
| 1 | The command failed, including server refusals, `SecretsBetaAccessRequired`, `ConfirmationRequired`, a declined question, an untrusted link, a refused name under `run`, and an invalid import file. |
| 2 | Usage error (`UsageInvalid` unless named): an unknown option, an invalid value, `SelectionRequired`, an invalid `--path` or key, or a value on the command line. For one that the command line itself causes, such as an unknown option or a missing argument, the message ends with the next step, such as ``Run `rvs secrets get --help` for usage.`` |
| 69, 75, 78 | The credential store or CI federation could not provide a credential, as for every `rvs` command. 75 also means that nobody answered a [permission request](#protected-environments) in time (`CliPermissionRequired`); the same command works once it is allowed. |
| the program's status | `run` ends with the status of the program it started, 127 when the program is not found, and 126 when it cannot be run. |

### Protected environments

A project's administrators can mark any environment as protected, whatever its name; an environment of the `production` tier starts protected. For each one they also choose what a device signed in with `rvs auth login` can do there. `rvs secrets environment list` shows it under `COMMAND LINE`, and `rvs secrets status` for the selected environment:

| `COMMAND LINE` | What happens when a command reads or changes values |
| --- | --- |
| `asks in the browser (1 h)` | You allow it in the browser, for the time in parentheses. |
| `never asks` | The command runs, as in any other environment. |
| `blocked` | The command stops with `CliAccessBlocked` and exit status 1; use the browser. |

When a command needs your permission, `rvs` names the environment and the address on standard error, waits, and then sends the same request again:

```text
$ rvs secrets run --env platform -- terraform plan
platform is a protected environment.
Allow this device to read it: https://app.ravenstash.com/allow/K7QF-2M9D
Waiting…
Allowed until 15:32.
```

- The permission covers this device, one account, the environments named, and one kind of use, reading or changing. Later commands do not ask while it is open. A command can ask more than once, for example when it changes one environment and its templates read another. While it is open, any program that runs as you on this computer can use it too.
- When standard input is a terminal, `rvs` also opens the address in your browser, except with root `--json`, and waits until the request expires. Otherwise it waits at most 90 seconds for each request it sends and exits with status 75: "Allow it at ADDRESS, then run the same command again." The request stays open until it expires.
- A request that is denied, expires, or is ended stops the command with `CliPermissionDenied`, `CliPermissionExpired`, or `CliPermissionEnded` and exit status 1. Ctrl-C stops the wait, not the request.
- With root `--json`, the question is one JSON object on standard error, and the error object adds `permission_code`, `permission_url`, and `expires_at`. Without an answer in time its `code` is `CliPermissionRequired`.
- Under `run --watch`, the program never waits. When its secrets change after the permission ended, `rvs` shows the address, the program keeps its values, and it restarts once you allow the read.
- Tokens and CI workload sessions are never asked. In a protected environment they need a grant that names it, and tokens need an expiry (`CredentialExpiryRequired`).

### Values (`get`, `set`, `delete`, `rollback`, `history`, `list`)

| Command | What it does |
| --- | --- |
| `rvs secrets list` | Lists the folders and secrets of a folder, without reading values. Keys that included folders deliver are marked with their source; `--recursive` adds the folders below, and `--no-includes` lists the folder's own keys only. |
| `rvs secrets get KEY` | Shows a secret's details without reading its value. `--plain` prints the value exactly as stored to a file or a pipe; on a terminal it adds a newline and shows control characters as escapes, as described under `export`. `--version N` prints an earlier version as stored, its templates unexpanded, and `--no-expand` the current version of a template as written. `--plain` cannot be combined with root `--json`. |
| `rvs secrets set KEY` | Stores a new version. The value comes from a hidden prompt, `--stdin`, or `--file`, never from an argument (`ValueOnCommandLine`, exit status 2). `--template` stores a value whose `${...}` references name other secrets, `--comment` sets the comment, `--keep-value` changes only the comment, and `--create-path` creates missing folders. |
| `rvs secrets delete KEY...` | Deletes secrets from one folder in one change set. |
| `rvs secrets rollback KEY --to N` | Writes version N again as the newest version; rolling back to a deletion deletes the secret. |
| `rvs secrets history KEY` | Lists the versions of a secret, newest first, without values. |

Names are compared ignoring case. Commands that write a change set take `--message`.

Reads of values (`get --plain`, `export`, `run`) and listings (`list`, `folder list`, `include list`, `example-env`) read every page of the server's answer, all at the revision of the first page. When the secrets change between two pages, the read starts again, up to three times, then stops with `SnapshotChanged`. Listings ask only for the first line of each comment. Every change set carries an idempotency key, new for each run and the same in every retry of its request, so a retry after a lost answer, a rate limit, or a server error replays the first answer instead of writing twice; an account still being set up for Secrets management (503 `ServiceUnavailable` with the reason `platform_projection_pending`) is asked once more.

### Files (`import`, `export`, `example-env`)

`rvs secrets import FILE` (or `-` for standard input) reads a dotenv, JSON, or YAML file of up to 1 MiB and 1,000 keys into one folder, as one change set; `--format` overrides the file extension. Keys that exist need `--on-conflict skip|overwrite`, and values that hold `${` need `--references literal|template`. `--dry-run` shows the preview only. A file over these limits, or one that does not parse, is refused before anything is sent; refusals name the line or key, never the value.

`rvs secrets export` reads the selected folders (`--recursive`, `--key KEY` up to 50 times) and writes them as `--format dotenv` (default), `dotenv-export` for `sh`, `json`, `yaml`, or `kubernetes`, a `v1` Secret manifest for `kubectl apply --server-side` that needs `--resource-name` and takes `--kube-namespace`. `-o FILE` writes the file readable only by you, after checking that it can be written; with root `--json`, `-o` is required and the result describes the file. `--format github-env` runs only inside a GitHub Actions step: it masks every value in the job's log, then adds the secrets to `$GITHUB_ENV` for the later steps.

A file or a pipe receives every value exactly as stored. A terminal acts on control characters instead of showing them, and a value that holds one could set the clipboard, retitle the window, or hide or reorder text. On a terminal, `get --plain` and the `dotenv` and `dotenv-export` formats therefore show these characters as escapes: the C0 controls other than tab, line feed, and carriage return (`\x1b` for ESC), a carriage return not followed by a line feed (`\x0d`; CRLF stays a line break), DEL (`\x7f`), the C1 controls (`\u009b`), and the bidirectional embeddings, overrides, and isolates U+202A to U+202E and U+2066 to U+2069 (`\u202e`). One warning then names the values shown this way, never their content. On a terminal `json` and `yaml` show these characters as their own escapes, which read back the same values; `kubernetes` writes values in base64.

`rvs secrets example-env` writes each key as `KEY=` with the first line of its comment above it, for a `.env.example` to commit. It reads metadata only, so it needs no value access and is not audited as a read.

### Running a program (`run`)

`rvs secrets run [OPTIONS] -- PROGRAM [ARGS]` reads the selected folders once and starts the program with the secrets in its environment. No shell is involved; on Windows, a `.cmd` or `.bat` program runs in `cmd.exe`. The program does not receive `RVS_TOKEN` or the other credentials `rvs` signs in with, and a secret named `RVS_*` is never set. With [Kubernetes workload sign-in](#kubernetes-workload-sign-in), the pod's token file stays readable by a program that runs as the same user; run a program you do not trust as another user, or where the token is not mounted. A secret replaces an inherited variable of the same name unless `--preserve-env` keeps the inherited one.

Names that load code or redirect tools, such as `LD_PRELOAD`, `NODE_OPTIONS`, `PYTHONPATH`, `BASH_ENV`, and `GIT_SSH_COMMAND`, stop the command with `ProtectedVariable` unless `--allow-env NAME` admits each one. An environment too large for the system stops with `EnvironmentTooLarge` before the program starts. Signals are handled as for package tools.

`--watch` restarts the program when its secrets change. Every 10 seconds (`--watch-interval`, at least 5, or longer when the server asks) it reads the revisions of the environments the read visited, without reading values; after a change it reads the secrets again, an audited read unless the server finds nothing changed in what the last read covered, and restarts the program only when its variables differ. When the project is gone or no longer visible, the program keeps its values and `rvs` warns once. A restart sends the program SIGTERM and SIGKILL after 10 seconds; on Windows the program and the processes it started are ended at once. When a read fails, the program keeps its values. A read after a change that fails for a reason that may pass, such as the network, a rate limit, the server, a temporary sign-in failure, or a credential store that is locked or does not answer, is tried again at the next check; after any other failure, `rvs` waits for the next change. Checks that keep failing come less often, up to every 5 minutes. Ctrl-C or SIGTERM ends the watch.

### Folders, includes, and change sets

| Command | What it does |
| --- | --- |
| `rvs secrets folder list` | Lists the folders below a folder (`--recursive` for all levels). |
| `rvs secrets folder create FOLDER` | Creates a folder (`--create-path` for missing parents). |
| `rvs secrets folder rename FOLDER NAME` | Renames a folder; what it holds moves with it. A rename that a template or an include depends on is refused. |
| `rvs secrets folder delete FOLDER` | Deletes an empty folder, or with `--recursive` a folder and everything in it. |
| `rvs secrets include list` | Lists the folders a folder includes, in order. A folder delivers its own keys and, for keys it lacks, those of the folders it includes; a later include wins over an earlier one. |
| `rvs secrets include add --source-env ENV` | Includes the folder `--source-path` (default `/`) of an environment of the same project, at `--position` or last. It needs write access here and read access to the source. `remove` stops including it, and `move --to N` changes its position. |
| `rvs secrets change list` | Lists the change sets of an environment, newest first. `show CHANGE_SET` shows one with its items, without values. |
| `rvs secrets change revert CHANGE_SET` | Writes a new change set that puts the items back; it is refused when an item changed again since. |
| `rvs secrets project list` | Lists the projects you can see (`--namespace` to filter). `show` shows a project, its environments, and your access to each. |
| `rvs secrets project create NAME` | Creates a project with `dev`, `staging`, and `prod`. It needs an `rvs auth login` session. |
| `rvs secrets environment list` | Lists a project's environments, which of them are protected, how those treat the command line, and your access to each. `create SLUG` adds one (`--tier`, `--name`, `--position`); a production environment starts protected. |

## Cargo, NuGet, Go, and Composer repositories

`rvs art` works with four more package formats: `cargo`, `nuget`, `go`, and `composer`. Everything that takes `--format` takes the new names, and `rvs status` lists a format of these only when the account has a target for it.

A server names the addresses of these formats only when they are open there. For the others, `rvs` takes the address of PyPI and puts the name of the format in its place, after it has checked that npm's address follows the same rule. A profile saved by an older `rvs` keeps working, without a new sign-in.

| Command | What it does |
| --- | --- |
| `rvs go ARGS…` | Runs your `go` with the selected repository or mirror as its only module proxy. See [Go](#go). |
| `rvs cargo ARGS…` | Runs your `cargo` with the selected repository or mirror in the place of crates.io. See [Cargo](#cargo). |
| `rvs dotnet ARGS…` | Runs your `dotnet` with the selected repository or mirror as its only package source. See [.NET](#net). |
| `rvs composer ARGS…` | Runs your `composer` with the selected repository or mirror in the place of packagist.org. See [Composer](#composer). |
| `rvs art endpoint --format FORMAT` | Prints the address as the tool reads it: `sparse+https://…/` for Cargo, `…/index.json` for NuGet, and the plain address for Go and Composer. |
| `rvs art native config cargo\|dotnet\|go\|composer` | Prints how to set up the tool without the wrapper. |
| `rvs art native init cargo\|dotnet\|composer` | Pins a project to one target, in its own files. See [Pin a project](#pin-a-cargo-net-or-composer-project). |
| `rvs art package yank`, `unyank` | Also yank a Cargo version, and unlist or list a NuGet version. `--format` is needed only when the repository has several of `pypi`, `cargo`, and `nuget`; `--reason` is for `pypi` only. For Go and Composer, the command says what to publish instead: a `retract` line in `go.mod`, or `abandoned` in `composer.json`. |
| `rvs art package publish PATH --version VERSION` | Publishes a Go module or a Composer package, whose own tools cannot. |
| `rvs art audit` | Also reads Cargo, NuGet, Go, and Composer projects. See [Dependency audit](#dependency-audit-of-the-new-formats). |

`rvs art package publish` takes a directory or a ZIP file, and finds the format from `go.mod` or `composer.json`; `--format` decides when both are there. It checks the package first, then shows its name, version, target, size, and number of files, and asks; `--yes` skips the question. The upload carries the SHA-256 of the file, so repeating a command that was interrupted does no harm: a version that is already there with the same content counts as published. With `--json`, the result names the `target`, `format`, `package`, `version`, `sha256`, `size`, and `file_count`, and `result` is `published` or `already_published`.

### A tool that runs in a container

When the tool on your `PATH` is a script that starts it in a container, such as `docker run … composer "$@"`, the settings that `rvs` makes for one run stay outside unless the script hands them on. `rvs go`, `composer`, `uv`, `pnpm`, and `python -m build` therefore ask the tool for its address first, and stop when it is not the target; when the tool gives no answer, `rvs` warns and goes on. The other tools get the address as an argument or a file, and fail without the credential. To use such a script, let it hand on its environment variables and the temporary folder, or install the tool on the computer.

### Cargo

`rvs cargo` runs your `cargo` with your arguments. For that one run, the target takes the place of crates.io: `rvs` adds `--config` with a temporary file that names it, and puts the short-lived credential in the environment of that process only. `Cargo.toml` and `Cargo.lock` keep naming crates.io, so the project also builds without Ravenstash.

- For Cargo, the target is the registry `ravenstash`. Name it for each private crate, with `rvs cargo add NAME --registry ravenstash`: a build that does not know Ravenstash then never looks for that crate on crates.io. The project needs no `.cargo/config.toml` for this.
- When a `.cargo/config.toml` of the project has a registry with the address of the target, `rvs` uses the name it has there. When it has a `ravenstash` with another address, that one stays, and the target is `ravenstash-target`. Cargo makes one variable of the names `ravenstash`, `RAVENSTASH`, and any other that differs only in capitals, or in `-` and `_`, so `rvs` counts them as one name: the credential goes to no registry with another address. It looks at your `.cargo/config.toml` files and what they include, at `--config`, and at `CARGO_REGISTRIES_…_INDEX`. When two registries of yours share a variable and have different addresses, neither gets a credential, and `rvs` says so.
- The other registries of the configuration that are on your Ravenstash server get a credential of their own to read with.
- `publish`, `yank`, `info`, `search`, `owner`, and `login` always use the target, in place of a `--registry` or `--index` of yours.
- Before a publish, `rvs` shows each crate with its version, and asks. It asks before a yank too, and not before `yank --undo`. `--rvs-yes` skips both questions.
- `rvs cargo clippy` and `rvs cargo nextest` work. Cargo does not tell other programs, such as `cargo deny`, about the target; `rvs` says so. For them, write the configuration that `rvs art native config cargo` prints.
- `new`, `init`, `clean`, `fmt`, `help`, and the other commands that ask no registry need no target.
- A build runs the build scripts of its crates, and they can read the environment. So their credential has the shortest life. It is the longer one only for commands that run no code: `add`, `fetch`, `generate-lockfile`, `info`, `metadata`, `remove`, `search`, `tree`, `update`, `vendor`, and `yank`.
- `--rvs-native-config isolate` starts with an empty `CARGO_HOME`: no configuration or credential of yours, and an empty download cache. `cargo install` still puts programs in your own. Cargo also reads `.cargo/config.toml` in every directory above the project, so a project below your home directory still gets the one in `~/.cargo`; `rvs` says so.

`rvs` warns below Cargo 1.74.

### .NET

`rvs dotnet` runs your `dotnet` with your arguments. For that one run, the target takes the place of every source of your NuGet configuration, nuget.org included: `rvs` writes a temporary `nuget.config`, names it in `RestoreConfigFile`, and puts the short-lived credential in the environment of that process only. NuGet gives a credential to the source with its name, so the target gets a new name in each run, such as `ravenstash_1f0c7a2e`. Project files, lock files, and your `nuget.config` files stay as they are.

- The other settings of your files stay: the proxy, the package folders, trusted signers, and `auditSources` with their credentials. When none of your files names an audit source and nuget.org was one of your sources, nuget.org stays the source of known vulnerabilities, which only gives a list. `--rvs-native-config isolate` reads none of your files.
- `rvs` names the other sources that it leaves out. A package that only they have is not found: attach that source to the repository, or run `dotnet` itself. A `--source` of yours has no effect, and only the other settings of a `--configfile` count; for `run`, `test`, and `new`, which have neither option, both stay arguments of the program, the tests, or the template. `dnx` reads its options behind the name of the tool too: put `--` before those of the tool. `--add-source`, and `RestoreSources` or `RestoreAdditionalProjectSources` in a project, still count, and `rvs` warns about them.
- A project can name a NuGet configuration of its own in the property `RestoreConfigFile`. `restore`, `build`, `run`, `test`, `pack`, `publish`, and `msbuild` still use the target, because `rvs` adds `-p:RestoreConfigFile=…` to them. `add package`, `list package`, `format`, and other commands take no such option: they follow the project and go past the target, and `rvs` warns when it finds the property in the project file or in a `Directory.Build.props` or `.targets` above it.
- `rvs dotnet nuget push out/*.nupkg` shows the ID and version of each package, and asks. `rvs dotnet nuget delete ID VERSION` asks too, and unlists the version: new projects no longer find it, and a project that names exactly this version still gets it. `--rvs-yes` skips both questions. A package over 16 MiB needs NuGet 7.6, which is in .NET SDK 10.0.300. A push with `--symbol-source` needs `--symbol-api-key KEY` or `NUGET_SYMBOL_API_KEY`: without it, NuGet would send that server the credential of the target. Give `""` as the KEY of a server that wants none; `--symbol-api-key=` is no key for NuGet.
- `dotnet tool`, `dotnet workload`, `dotnet package search`, and `dotnet new install` get the target too. `dotnet new install` works with a repository, not with a private mirror, because it needs a search. `dotnet package update` cannot use the target, so `rvs` stops; `rvs dotnet add package NAME` takes the newest version.
- `clean`, `sln`, `nuget locals`, `add reference`, `remove package`, `tool run`, `test` of a built `.dll`, and a command with `--no-restore` or `--no-build` need no target. A new project is restored, so `new` needs one.
- Only `restore`, `new`, `add package` and the other `package` commands, `tool install`, `tool restore`, `tool update`, `workload`, and `nuget` get the longer credential. All others may run your code, which can read the environment. A restore reads the project files, and these can run code too.
- When every version of a package is withheld, NuGet prints the reason. When only the version you name is withheld, it cannot: it takes the next higher one with the warning `NU1603`, or `NU1601` while it writes a lock file. Commit `packages.lock.json`, restore with `--locked-mode`, and make both warnings errors: `<WarningsAsErrors>$(WarningsAsErrors);NU1601;NU1603</WarningsAsErrors>`.
- A package that is in the global packages folder already is used without asking the target.
- An MSBuild SDK that a project names with a version (`<Project Sdk="NAME/VERSION">`, or `msbuild-sdks` in `global.json`) comes from the sources of your own `nuget.config` files: NuGet has no way to name another file for it. One with the address of the target gets the credential.

`rvs` warns below .NET SDK 8.0.100.

### Go

`rvs go` runs your `go` with your arguments unchanged. For that one process it sets:

| Variable | Value |
| --- | --- |
| `GOPROXY` | The address of the target, alone. Go never goes on to another proxy or to a Git server, so a version that the target withholds stays withheld. |
| `GONOPROXY` | `none`. With a `GOPRIVATE` that names your modules, Go would otherwise not ask the target for them. |
| `NETRC` | A temporary file with the short-lived credential, beside the entries of your own file. |
| `GOAUTH` | Only when yours does not read that file (Go 1.24 or later): `netrc` goes in front of it. |

`GOPRIVATE`, `GONOSUMDB`, `GOSUMDB`, and `GOTOOLCHAIN` stay as you have them, and `--rvs-native-config isolate` also ignores what `go env -w` saved. A Go toolchain that a `go.mod` asks for comes from the target too: that needs the official Go source behind it.

Go looks up modules that are new to `go.sum` in a public checksum database, which does not know private ones. Name yours once, with `go env -w GONOSUMDB='corp.example/*'`. When `rvs go get`, `install`, `mod`, or `work` fails and nothing is named, `rvs` prints this command.

`version`, `env`, `fmt`, `clean`, `help`, `bug`, `telemetry`, and the parts of `go mod` and `go work` that only edit a file need no target. `run`, `test`, `generate`, and `tool` run code of modules, so their credential has the shortest life. `rvs` warns below Go 1.21.

`rvs art package publish DIRECTORY --version v1.2.3` packs the module as the `go` command does it:

- In a Git work tree, only files that Git tracks, as they are in the directory. The question says when there are uncommitted changes or untracked files.
- No symbolic links, nested modules, or vendored packages. A module below the top of its repository without a `LICENSE` gets the one from the top.
- For a clean checkout of a tag, the checksums are the ones that Go calculates from the Git server itself. After the upload, `rvs` prints the two lines that `go.sum` will have.

The version is the tag without the directory of a nested module (`v0.1.0` for `nested/v0.1.0`), and it has to fit the path: `v2.0.0` needs a path that ends in `/v2`. `PATH` may also be the ZIP file of a module, with every file below `MODULE@VERSION/`. It is sent unchanged. One from `git archive` has entries for directories, which Go does not accept: `zip -d lib.zip '*/'` removes them.

### Composer

`rvs composer` runs your `composer` with your arguments unchanged. For that one run, the target takes the place of packagist.org: `rvs` gives Composer a temporary home directory whose `config.json` names the target before your own repositories, and puts the short-lived credential in `COMPOSER_AUTH` of that process only. `composer.json` stays as it is.

- Your own `config.json`, `auth.json`, and the plugins that you installed with `composer global` still count, and the download cache is yours. Your other credentials in `COMPOSER_AUTH` stay. `--rvs-native-config isolate` uses none of these files.
- The repositories in `composer.json` come before the target, as Composer orders them, and `rvs` warns about those outside of it. `--rvs-native-config` cannot remove them.
- When `composer.json` names a Ravenstash repository or private mirror, that one is the target, without a selection. Composer sends one credential to each host, so a second repository of your Ravenstash server in the same `composer.json` cannot be read; `rvs` says so. Make it an upstream of the first one.
- `composer.lock` has the download address of every package, and Composer uses it. When it names other servers, `rvs` warns. `rvs composer update --lock` replaces the addresses with those of the target, and keeps every version.
- `rvs composer global …` works on your own global packages, with the target.
- `config`, `init`, `search`, `validate`, `dump-autoload`, `licenses`, `check-platform-reqs`, `clear-cache`, `self-update`, and `archive` of the project itself need no target. `search` asks packagist.org, because only it has a search.
- Plugins and scripts can read the environment. So the credential has the shortest life. It is the longer one only for commands that run no code: `audit`, `browse`, `depends`, `diagnose`, `fund`, `outdated`, `prohibits`, and `show`.
- A version that the target withholds is not in its list, so Composer takes the newest one that it may, without a word. When no version is left, or `composer.lock` names a withheld one, Composer prints the reason.
- Ravenstash has releases only. A `dev-main` or `2.x-dev` needs its own repository in `composer.json`.

`rvs` warns below Composer 2.2.

`rvs art package publish DIRECTORY --version 1.2.0` lets `composer archive` pack the package, so `archive.exclude` in `composer.json` and `export-ignore` in `.gitattributes` count. In a Git work tree, what Git does not track then stays out, such as `.env` and `vendor`, and the question says so. The files get the time of the commit, so a second run for the same commit gives the same archive. Without `--version`, the version comes from `composer.json`. `PATH` may also be a ZIP file with `composer.json` at its top or in its only directory. It is sent unchanged, and needs no `composer` on this computer.

### Pin a Cargo, .NET, or Composer project

`rvs art native init [cargo|dotnet|composer]` pins these projects too, by the rules of [Pin a project](../command-reference.md#pin-a-project): it shows the change, asks, writes no credential, and puts every file back when a step fails. Without a tool name, it finds a `Cargo.toml`, a project or solution of .NET, and a `composer.json` beside the uv, npm, and pnpm projects.

- **Cargo:** init writes the registry `ravenstash` and `[source.crates-io] replace-with = "ravenstash"` to `.cargo/config.toml` at the top of the workspace. `Cargo.lock` keeps naming crates.io, and does not change. Crates that it takes from another Ravenstash repository stay there; init names that repository.
- **.NET:** init makes the target the only package source in the `nuget.config` of the folder, and names nuget.org as the audit source when the file names none. It takes the place of nuget.org without a question. Any other source, also one in a `nuget.config` in a folder above, needs `--replace`. A file with `packageSourceMapping`, `packageSourceCredentials`, or `disabledPackageSources` is left alone, because these name its present sources. A `packageSourceMapping` in a folder above is switched off for the project.
- **Composer:** init puts the target first among the `repositories` of `composer.json` and switches packagist.org off. Your other repositories stay behind it, unless another registry is there in the place of packagist.org: that one needs `--replace`. An entry for packagist.org itself goes away. When there is a `composer.lock`, init runs `rvs composer update --lock`, because that file has a checksum of the repositories. It keeps the versions, installs nothing, and runs no script or plugin.

Afterwards `rvs cargo`, `rvs dotnet`, and `rvs composer` use this target in the project, ahead of your selection; `--rvs-target` still comes first. They do so for any project whose files name a Ravenstash target in this way, also when you wrote them by hand. For Cargo and .NET, a pin in a folder above the project counts too, unless a nearer file names something else. To give such a project another target, init writes a file in the project and leaves the one above as it is. Without `rvs`, the tool needs a credential of its own, as `rvs art native config` prints it.

When init only found a project of one of these formats, and the target or your account does not have the format, init pins the others and says so. Name the tools to pin to leave one out. Go has no project file that names a module proxy, so `rvs art native init go` explains what to do instead: each person selects the target once and runs `rvs go`.

### Dependency audit of the new formats

`rvs art audit` also reads these files, and the components of the four formats in an SBOM:

- **Cargo:** `Cargo.lock`, which has every crate of the workspace, also those that only an optional feature or another system needs. `Cargo.toml` says which ones are for development only (`--omit dev`); without it, none counts as one. Lockfiles that `cargo vendor` or a build put there are skipped.
- **NuGet:** `packages.lock.json`, or `packages.PROJECT.lock.json` for several projects in one folder; else `packages.config`; else `obj/project.assets.json`, where `dotnet restore` writes the versions it chose. `--env` reads only the last one. A solution has its projects in subfolders: add `--recursive`.
- **Go:** `go.mod`, with its `replace` lines. Since Go 1.17 it names every module of the build. An older one is completed with the newest versions in `go.sum`, and a note says so. In a workspace (`go.work`), `--recursive` audits each module by itself, without those in a `testdata` folder. The standard library is not audited.
- **Composer:** `composer.lock`, or `vendor/composer/installed.json` without a lockfile or with `--env`. Branches are listed and not sent.

Git dependencies and local paths are listed and not sent. Files of these formats that were only found in the folder never change the exit status while the account has no repository of the format: their packages are counted as not audited, and a file that cannot be read gives a note. For an account without the format, output and exit status are the same as without these files. `--format cargo`, or `--lockfile Cargo.lock`, asks for them.

### Audit against the pinned target

This replaces what the [main command reference](../command-reference.md#dependency-audit) says about the target of `rvs art audit`. It takes the first of these, for each format:

1. `--target`. A repository counts for every format. A mirror has one format, and the other formats go on with step 2.
2. The target that the project pins with [`rvs art native init`](../command-reference.md#pin-a-project), in the files the tool's wrapper reads: `.npmrc`, `uv.toml` or `pyproject.toml`, `.cargo/config.toml`, `nuget.config`, or `composer.json`. A pinned project needs no selection, also in CI. When your selection differs, a note says which target counts.
3. The repository or mirror selected with `rvs art select`.

Without any of them, the format fails with exit status 2: an audit never uses a default mirror. It fails too, and does not go on to the selection, when the account cannot read the pinned target.

The pin is the one of the project that is read, not of the current folder. With several paths or `--recursive`, projects with different targets get a result each. An SBOM belongs to no project, and Go has no pin, so both take `--target` or the selection.

In the `--json` output, `results` has one entry for each format and target, so a format can be there more than once. `target_source` says where the target comes from: `option`, `pin`, or `selection`. It is `null` when there is no target.

## CI sign-in additions

These rules extend [CI sign-in](../command-reference.md#ci-sign-in) of the main command reference.

In Azure DevOps, Buildkite, CircleCI, and Bitbucket Pipelines, the job requests its OIDC token and sets `RVS_OIDC_TOKEN`; `rvs` requests one itself only in GitHub Actions and in Ravenstash CI, where a job has the same variables. Without a token, the message (`OidcTokenMissing`) names the fix for the service it runs in. An Azure DevOps pipeline token always has the audience `api://AzureADTokenExchange`, so set `RVS_OIDC_AUDIENCE` to that value there. The other services' tokens use the API origin, as in GitHub Actions and GitLab CI.

| Code and `details.reason` | Meaning |
| --- | --- |
| `WorkloadAssertionInvalid`, `signing_key_unknown` | The issuer signed the token with a key that its registered key set lacks, as after a key rotation; `details.key_id` names the key. An administrator replaces the issuer's keys in the Ravenstash web app. |
| `WorkloadUnavailable`, `issuer_disabled` | The CI issuer the trust names is disabled. |

## Kubernetes workload sign-in

A pod signs in as a Ravenstash workload with its own projected service-account token, so the cluster stores no Ravenstash secret. The workload's Kubernetes trust names one registered cluster, namespace, and service account; its access ceiling and session lifetime work as for [CI sign-in](../command-reference.md#ci-sign-in), and the session works with every command a CI workload session works with, `rvs secrets` included.

| Variable | Meaning |
| --- | --- |
| `RVS_WORKLOAD` | Workload reference (`wk_...`). Not a secret. |
| `RVS_AUTH` | `kubernetes` pins Kubernetes sign-in: only the token file is used, and `RVS_TOKEN` must be unset or empty. |
| `RVS_KUBERNETES_TOKEN_FILE` | Path of the projected token. The default is `/var/run/secrets/ravenstash/token`. |

Without `RVS_AUTH`, `RVS_WORKLOAD` selects workload sign-in as in CI, and `rvs` uses the pod's token when no CI token is available (`RVS_OIDC_TOKEN`, or GitHub Actions' token request) and `RVS_KUBERNETES_TOKEN_FILE` is set or the default file can be read. `RVS_AUTH=oidc` follows the same order. Conflicts with `RVS_TOKEN` stop the command as for CI sign-in.

`rvs` reads the file when a command first needs a credential. It sends the token only when its audience is the API origin, such as `https://api.ravenstash.com`, and exchanges it for a 15-minute workload session kept in memory. Shortly before the session expires, and once per request when the API reports it expired or that the workload's access changed after the session was checked (`CredentialStale`), `rvs` exchanges again and reads the file again, because the kubelet replaces the token before it expires. A legacy secret-based token, which never expires, is refused before it is sent.

The token is never written anywhere and never printed, in messages and `--json` errors included. Programs that `rvs` starts, such as the program of `rvs secrets run`, do not get it in their environment: `RVS_KUBERNETES_TOKEN_FILE` is removed from it, and an `rvs` started by such a program does not read the token and says so. The file itself stays mounted, and a program that runs as the same user as `rvs`, the program of `rvs secrets run` included, can still read it and sign in as the workload. Mount the token only in containers that need it, and run a program you do not trust as another user that the file's mode does not let read it, or in a container where the token is not mounted.

A pod that runs a program with the secrets of an environment:

```yaml
apiVersion: v1
kind: Pod
metadata:
  name: release
  namespace: build
spec:
  serviceAccountName: release
  containers:
    - name: release
      image: registry.example.com/release:1.0
      command: ["rvs", "secrets", "run", "--project", "platform/api", "--env", "prod", "--", "./release"]
      env:
        - name: RVS_WORKLOAD
          value: wk_23456789
      volumeMounts:
        - name: ravenstash-token
          mountPath: /var/run/secrets/ravenstash
          readOnly: true
  volumes:
    - name: ravenstash-token
      projected:
        sources:
          - serviceAccountToken:
              audience: https://api.ravenstash.com
              expirationSeconds: 3600
              path: token
```

Mount the volume as a directory: a file mounted with `subPath` never receives the replaced token, and its exchanges fail once it expires.

`rvs auth status` shows the token file and reads it without sending it, so a missing, unreadable, or legacy token is reported there; `--check` and `rvs auth ci check` exchange it once. Their `assertion_source` is `kubernetes`.

When the pod cannot sign in, the command stops with the codes and exit statuses of CI sign-in, plus these, each with exit status 78:

| Code | Meaning |
| --- | --- |
| `KubernetesTokenMissing` | There is no token at the path in `details.token_file`, or this `rvs` was started by a program that `rvs` runs. |
| `KubernetesTokenUnreadable` | The file cannot be read: it is a directory, or the container's user lacks read access (the volume's `defaultMode`, or the pod's `fsGroup`). |
| `KubernetesTokenInvalid` | The file is empty or holds no token. |
| `KubernetesTokenLegacy` | The token never expires, as a legacy secret-based token; it was not sent. |

Ravenstash's refusals keep their codes, and the message says what to change:

| Code and `details.reason` | Meaning |
| --- | --- |
| `WorkloadAssertionInvalid`, `signing_key_unknown` | The cluster signed the token with a key that its registered key set lacks, as after a key rotation; `details.key_id` names the key. An administrator replaces the cluster's keys with `kubectl get --raw /openid/v1/jwks`. |
| `WorkloadAssertionInvalid`, `audience_mismatch` | The projected volume's `audience` is not the API origin. |
| `WorkloadAssertionInvalid`, `expired` | The file is no longer refreshed, as with a `subPath` mount, or a clock is wrong. |
| `WorkloadAssertionInvalid`, `not_yet_valid` | The cluster's clocks are ahead. |
| `WorkloadAssertionInvalid`, `lifetime` | The token is valid for more than 24 hours; use `expirationSeconds: 3600`. |
| `WorkloadAssertionInvalid`, `issuer_not_trusted` | No enabled trust of the workload names a cluster with the token's issuer. |
| `WorkloadAssertionInvalid`, `malformed`, `signature`, or `algorithm` | The token names no consistent service account, does not verify with the cluster's registered keys, or is not signed with RS256 or ES256. |
| `WorkloadTrustDenied` | The namespace or service account is not the trust's, or the service account was deleted and created again after the trust kept its UID. `details` has `kubernetes_namespace` and `service_account` as the token names them, and `denial_ref` finds the denial in the workload's activity. |
| `WorkloadUnavailable`, `cluster_disabled` | The cluster the trust names is disabled. |

## Claude Code hook additions

These rules extend the credential guard of `rvs integration claude-code hook`
described in the main [command reference](../command-reference.md#integrations).
Under **`PreToolUse` on the Bash tool**, the credential guard also denies:

- `git credential fill` or `git credential approve` whose input names a Git host;
- running `git-credential-rvs`, `git credential-rvs`, or `docker-credential-rvs` directly;
- commands and remote URLs that contain a Ravenstash token (`rvs_` followed by a token kind and its secret), including here-documents;
- `GIT_TRACE_REDACT` set to a false value together with `GIT_TRACE`, another `GIT_TRACE*` variable, or `GIT_CURL_VERBOSE`.
- assignments of `RVS_KUBERNETES_TOKEN_FILE`, which names the file `rvs` sends as the pod's service-account token.

- **Secrets guard, in every mode:** the hook denies `rvs secrets` commands that would put a secret value into the transcript or decide trust for the user:
  - `rvs secrets get --plain`, every `rvs secrets export`, and a value on the command line of `rvs secrets set`;
  - `rvs secrets init --trust`, reads and changes of `trusted-links.toml`, and assignments of `RVS_SECRETS_TRUST_LINK`;
  - `strace` or `ltrace` in front of `rvs`;
  - an `rvs secrets` command, or arguments of `get` and `init`, that the shell builds when it runs, such as `$COMMAND` or words added by `xargs`;
  - under `rvs secrets run`, a program that prints its environment (`env`, `printenv`, `export -p`, and the like), a one-line script (`sh -c`, `python -c`, `node -e`, ...), an interpreter that reads its script from standard input, a program that reads its environment (`/proc/*/environ`, `os.environ`, `process.env`, ...) or traces it, and a program whose name is known only when the shell runs it. Runners such as `npx`, `uv run`, and `pnpm dlx` are seen through.

  It also denies `rvs ci secret set` with a value on the command line, `gh`'s `--body` included, and `rvs code api` with a value for one of these secrets. Every other `rvs secrets` change, `rvs ci secret set` and `delete`, any other change of such a secret, or of the repositories that get it, with `rvs code api`, and `run --allow-env` ask the user to confirm, unless the plugin's `secrets_change_confirmation` option (environment variable `CLAUDE_PLUGIN_OPTION_SECRETS_CHANGE_CONFIRMATION`) is `off`. Commands that only read metadata, such as `list` (of `rvs ci secret` too), `get` without `--plain`, `history`, `status`, and `example-env`, pass, and so does `run` with a plain program.
- **Git sign-in advice, in every mode:** when a `git` command names an HTTPS address on a Git host and git would not run `git-credential-rvs` for it there, the hook adds context asking the agent to have the user run `rvs auth setup-git`. It reads only the local git configuration, from the agent's working directory. Plain `git` commands are otherwise left alone.
- **Cargo, .NET, Go, and Composer:** the hook treats `cargo`, `dotnet`, `go`, and `composer` commands that fetch packages as it treats `npm install`, but only for a format in use: one that an account of the profile has a target for, or whose addresses the server names. For anyone else these commands are left alone. Offline and vendored commands (`--offline`, `--no-restore`, `-mod=vendor`, `GOPROXY=off`) are always left alone. `php composer.phar` and `./composer.phar` get advice only, because `rvs composer` runs the Composer on `PATH`. The credential guard covers the four wrappers as it does `rvs npm`.

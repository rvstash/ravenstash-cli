"""Claude Code hook adapter: `rvs integration claude-code hook`.

Claude Code sends one hook event as JSON on stdin. For ``PreToolUse`` on the
Bash tool the adapter prints a decision that reroutes package installs
through `rvs` and applies the credential guard; for ``SessionStart`` it
reports the local session state. No output means no decision.

Commands of `rvs secrets` and `rvs ci secret` that print or copy secret values,
or have one on the command line, are denied with the credential guard; those
that change stored secrets, trust, or what a program may load are asked about
unless the ``secrets_change_confirmation`` option is ``off``. The adapter never grants permission: it never prints
``permissionDecision: "allow"``. It makes no network call and reads no
credential; the session probe reads only metadata and store state, and the
`rvs auth setup-git` advice only the local git configuration.
"""

import json
import os
import sys
from typing import IO, TYPE_CHECKING, Any

from ..identity import COMMAND
from . import detect, guard


if TYPE_CHECKING:
    from collections.abc import Collection, Mapping, Sequence

    from .shell import Command


MODE_VARIABLE = "CLAUDE_PLUGIN_OPTION_ARTIFACTS_INSTALL_ROUTING"
MODES = ("redirect", "rewrite", "advise", "off")
DEFAULT_MODE = "redirect"
CONFIRMATION_VARIABLE = "CLAUDE_PLUGIN_OPTION_SECRETS_CHANGE_CONFIRMATION"
CONFIRMATIONS = ("ask", "off")
DEFAULT_CONFIRMATION = "ask"

_DESTINATION = "the user's Ravenstash mirror or selected repository"
_AFTER = (
    "If rvs then reports a problem (not signed in, a locked credential store, or a blocked or "
    "held-back package), tell the user. Do not install another way, such as another index, a "
    "direct URL, or `--index-url`."
)
_NPX_NO_FETCH = (
    "To run a tool that is already installed in the project without fetching anything, "
    "`npx --no TOOL` is left alone."
)
_UNCERTAIN = (
    "Ravenstash: this command may install packages in a way the Ravenstash hook cannot read "
    "({why}). If it installs {packages} packages, run the install directly with the "
    "matching rvs wrapper ({wrappers}) instead."
)
_GUARD = (
    "Ravenstash credential guard: this command was blocked because {what}. Do not look for "
    "another way to run it. If it is needed, ask the user to run it in their own terminal."
)
_CONFIRM = (
    "Ravenstash: {commands} {verb} stored secrets, trust or what a program may load; confirm "
    "before {pronoun} {runs}."
)
_SECRETS_RUN_CI = (
    "In CI, run `{command}` as its own step: `rvs secrets run` removes Ravenstash credentials "
    "from the child."
)


def mode(environ: Mapping[str, str], stderr: IO[str]) -> str:
    value = environ.get(MODE_VARIABLE, "").strip().lower()
    if not value:
        return DEFAULT_MODE
    if value in MODES:
        return value
    stderr.write(
        f"Ravenstash: unknown artifacts_install_routing value {value!r}; using 'advise'. "
        f"Use one of: {', '.join(MODES)}.\n"
    )
    return "advise"


def confirmation(environ: Mapping[str, str], stderr: IO[str]) -> str:
    """The ``secrets_change_confirmation`` option: ``ask`` (the default) or ``off``."""
    value = environ.get(CONFIRMATION_VARIABLE, "").strip().lower()
    if not value:
        return DEFAULT_CONFIRMATION
    if value in CONFIRMATIONS:
        return value
    stderr.write(
        f"Ravenstash: unknown secrets_change_confirmation value {value!r}; using 'ask'. "
        f"Use one of: {', '.join(CONFIRMATIONS)}.\n"
    )
    return DEFAULT_CONFIRMATION


def _confirm_reason(found: list[guard.Confirmation]) -> str:
    commands = list(dict.fromkeys(f"`rvs {item.group} {item.what}`" for item in found))
    several = len(commands) > 1
    return _CONFIRM.format(
        commands=", ".join(commands),
        verb="change" if several else "changes",
        pronoun="they" if several else "it",
        runs="run" if several else "runs",
    )


def _pre_tool_use(decision: dict[str, Any]) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}


def _deny(reason: str) -> dict[str, Any]:
    return _pre_tool_use({"permissionDecision": "deny", "permissionDecisionReason": reason})


def _context(lines: list[str]) -> dict[str, Any]:
    return _pre_tool_use({"additionalContext": "\n".join(lines)})


def _redirect_lines(invocations: list[detect.Invocation]) -> list[str]:
    if len(invocations) == 1:
        found = invocations[0]
        lines = [
            f"Ravenstash: instead of `{found.original}`, run `{found.suggestion}` so packages "
            f"are fetched through {_DESTINATION}."
        ]
        if found.tool == "npx":
            lines.append(_NPX_NO_FETCH)
    else:
        lines = [
            "Ravenstash: rerun this command with its package-manager parts run through rvs, so "
            f"packages are fetched through {_DESTINATION}:"
        ]
        lines += [
            f"- instead of `{found.original}`, run `{found.suggestion}`" for found in invocations
        ]
    inner = dict.fromkeys(
        found.under_secrets_run for found in invocations if found.under_secrets_run
    )
    lines += [_SECRETS_RUN_CI.format(command=command) for command in inner if command]
    return lines


def _formats(command: str) -> frozenset[str]:
    """Return the optional formats in use, when *command* names one of their tools."""
    from .format_tools import has_keyword

    if not has_keyword(command):
        return frozenset()
    from .session import formats_in_use

    return formats_in_use()


def _uncertain_line(why: str, formats: Collection[str]) -> str:
    packages = ["PyPI", "npm", "Maven"]
    wrappers = ["pip", "uv", "npm", "pnpm", "mvn"]
    if formats:
        from .format_tools import COMMANDS, LABELS

        packages += [label for kind, label in LABELS.items() if kind in formats]
        wrappers += [name for kind, name in COMMANDS.items() if kind in formats]
    return _UNCERTAIN.format(
        why=why,
        packages=f"{', '.join(packages[:-1])}, or {packages[-1]}",
        wrappers=", ".join(f"`rvs {name}`" for name in wrappers),
    )


def _advice_lines(
    analysis: detect.Analysis, *, redirects_as_advice: bool, formats: Collection[str]
) -> list[str]:
    lines: list[str] = []
    for found in analysis.invocations:
        if found.action == "advise":
            lines.append(f"Ravenstash: {found.note}")
        elif redirects_as_advice:
            lines.append(
                f"Ravenstash: `{found.original}` does not go through {_DESTINATION}. "
                f"Prefer `{found.suggestion}`."
            )
    if analysis.parse_error is not None and analysis.uncertain:
        why = f"the hook could not parse it: {analysis.parse_error}"
        lines.append(_uncertain_line(why, formats))
    elif analysis.uncertain:
        lines.append(_uncertain_line("shell indirection or a script", formats))
    return lines


def pre_tool_use(
    payload: Mapping[str, Any], environ: Mapping[str, str], stderr: IO[str]
) -> dict[str, Any] | None:
    if payload.get("tool_name") != "Bash":
        return None
    tool_input = payload.get("tool_input")
    if not isinstance(tool_input, dict):
        return None
    command = tool_input.get("command")
    if not isinstance(command, str) or not command.strip():
        return None
    routing = mode(environ, stderr)
    cwd = payload.get("cwd")
    formats = _formats(command)
    analysis = detect.analyze(command.strip(), cwd if isinstance(cwd, str) else None, formats)
    redirects = [found for found in analysis.invocations if found.action == "redirect"]

    violations = guard.check(analysis.commands, command)
    if violations:
        reasons = sorted({violation.what for violation in violations})
        lines = [_GUARD.format(what="; ".join(reasons))]
        if routing in {"redirect", "rewrite"} and redirects:
            lines += _redirect_lines(redirects)
        return _deny("\n".join(lines))

    # Changes to stored secrets are asked about in every routing mode.
    asks = guard.confirmations(analysis.commands)
    if asks and confirmation(environ, stderr) == "ask":
        return _pre_tool_use(
            {"permissionDecision": "ask", "permissionDecisionReason": _confirm_reason(asks)}
        )

    # Not about installs, so every routing mode gives it.
    git_lines = setup_git_lines(analysis.commands, command, cwd if isinstance(cwd, str) else None)
    if routing == "off":
        return _context(git_lines) if git_lines else None
    if routing == "advise":
        lines = _advice_lines(analysis, redirects_as_advice=True, formats=formats) + git_lines
        return _context(lines) if lines else None

    if routing == "rewrite" and len(redirects) == 1 and len(analysis.invocations) == 1:
        found = redirects[0]
        if analysis.simple and found.exact and found.suggestion is not None:
            return _pre_tool_use(
                {
                    "permissionDecision": "ask",
                    "permissionDecisionReason": (
                        f"Ravenstash rewrote `{found.original}` to `{found.suggestion}` so "
                        "packages are fetched through your Ravenstash mirror or selected "
                        "repository."
                    ),
                    "updatedInput": {**tool_input, "command": found.suggestion},
                }
            )

    if redirects:
        lines = _redirect_lines(redirects)
        lines += _advice_lines(analysis, redirects_as_advice=False, formats=formats)
        lines.append(_AFTER)
        return _deny("\n".join([*lines, *git_lines]))
    lines = _advice_lines(analysis, redirects_as_advice=False, formats=formats) + git_lines
    return _context(lines) if lines else None


# ── Git hosts ─────────────────────────────────────────────────────────────────

_SETUP_GIT = (
    "Ravenstash: git is not set up to sign in to {hosts}, so it will fail to authenticate "
    f"over HTTPS. Ask the user to run `{COMMAND} auth setup-git` once (it needs no sign-in), "
    "then rerun the git command. Never put a token in a remote URL."
)


def setup_git_lines(commands: Sequence[Command], text: str, cwd: str | None) -> list[str]:
    """Advise `rvs auth setup-git` when a git command names a Git host git cannot sign in to.

    Reads only the local git configuration, from *cwd* when it is a directory.
    """
    if "://" not in text or not any(guard.git_subcommand(command) for command in commands):
        return []
    from ..code import credential_config
    from ..code.hostconfig import display_hosts, known_git_host_origins

    named = [
        origin
        for origin in guard.named_git_hosts(text, known_git_host_origins())
        if origin.lower() in text.lower()
    ]
    if not named:
        return []
    entries = credential_config.helper_entries(
        cwd if cwd is not None and os.path.isdir(cwd) else None
    )
    if entries is None:
        return []
    missing = [
        origin
        for origin in named
        if not credential_config.rvs_helper_active(
            credential_config.effective_helpers(entries, origin)
        )
    ]
    if not missing:
        return []
    return [_SETUP_GIT.format(hosts=display_hosts(missing))]


# ── session start ─────────────────────────────────────────────────────────────

_STATE_GUIDANCE = {
    "ready": "rvs can use it for installs.",
    "signed_out": (
        "rvs is not signed in. Before the first package install through rvs, tell the user once "
        "and offer to run `rvs auth login`; it prints an approval URL to show the user, who "
        "approves in their browser."
    ),
    "store_locked": (
        "The {store} credential store is locked. Before the first package install through rvs, "
        "tell the user once and ask them to unlock it in their own terminal or desktop (for the "
        "rvs vault: `rvs auth storage unlock`), then retry. Never ask for or type a passphrase."
    ),
    "store_unreachable": (
        "rvs cannot reach the {store} credential store from this session, often because of the "
        "Bash sandbox. Before the first package install, tell the user once; "
        "`rvs auth storage doctor` names the fix."
    ),
    "store_read_only": (
        "The {store} credential store or the rvs configuration directory is read-only here, "
        "often because of the Bash sandbox, so the session cannot refresh. Before the first "
        "package install, tell the user once; `rvs auth storage doctor` names the fix."
    ),
    "token_env": "RVS_TOKEN is set in this environment, so rvs uses it instead of the session.",
    "ci_federation": (
        "RVS_WORKLOAD is set in this environment, so rvs signs in with CI federation instead of "
        "the session."
    ),
    "unknown": "rvs could not tell without a credential command; the first rvs command reports "
    "any problem.",
}

_ROUTING_GUIDANCE = {
    "redirect": (
        "The Ravenstash plugin routes package installs run with the Bash tool through rvs. Use "
        "`rvs pip`, `rvs uv`, `rvs python -m build`, `rvs npm`, `rvs pnpm`, and `rvs mvn` "
        "instead of the bare tools; for npx use `rvs npm exec -- <package>`, for uvx use "
        "`rvs uv tool run <package>`. Never use another index, a direct URL, or `--index-url` "
        "to get around a Ravenstash block or age hold; tell the user instead."
    ),
    "advise": (
        "The Ravenstash plugin recommends running package installs through rvs (`rvs pip`, "
        "`rvs uv`, `rvs npm`, `rvs pnpm`, `rvs mvn`) so they go through the user's Ravenstash "
        "mirror or selected repository."
    ),
}
_ROUTING_GUIDANCE["rewrite"] = _ROUTING_GUIDANCE["redirect"]


def session_context(
    state: str,
    profile: str | None,
    store: str | None,
    routing: str,
    formats: Collection[str] = (),
) -> str:
    guidance = _STATE_GUIDANCE.get(state, _STATE_GUIDANCE["unknown"])
    subject = f"profile '{profile}'" if profile else "the selected profile"
    lines = [
        f"Ravenstash CLI session for {subject}: {state}. "
        + guidance.format(store=store or "selected")
    ]
    if routing in _ROUTING_GUIDANCE:
        lines.append(_ROUTING_GUIDANCE[routing])
        if formats:
            from .format_tools import COMMANDS

            names = [f"`rvs {name}`" for kind, name in COMMANDS.items() if kind in formats]
            lines.append(f"The same holds for {', '.join(names)}.")
    return "\n".join(lines)


def session_start(environ: Mapping[str, str], stderr: IO[str]) -> dict[str, Any]:
    from .session import formats_in_use, probe

    found = probe()
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": session_context(
                found.state, found.profile, found.store, mode(environ, stderr), formats_in_use()
            ),
        }
    }


# ── entry point ───────────────────────────────────────────────────────────────


def handle(
    payload: Mapping[str, Any], environ: Mapping[str, str], stderr: IO[str]
) -> dict[str, Any] | None:
    event = payload.get("hook_event_name")
    if event == "PreToolUse":
        return pre_tool_use(payload, environ, stderr)
    if event == "SessionStart":
        return session_start(environ, stderr)
    return None


def main(
    stdin: IO[str] | None = None,
    stdout: IO[str] | None = None,
    stderr: IO[str] | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    source: IO[str] = sys.stdin if stdin is None else stdin
    out: IO[str] = sys.stdout if stdout is None else stdout
    err: IO[str] = sys.stderr if stderr is None else stderr
    try:
        payload = json.loads(source.read() or "null")
    except ValueError, RecursionError:
        return 0
    if not isinstance(payload, dict):
        return 0
    try:
        result = handle(payload, os.environ if environ is None else environ, err)
    except Exception as exc:
        # Claude Code shows a non-zero exit other than 2 as a non-blocking error.
        err.write(f"Ravenstash hook error: {type(exc).__name__}: {exc}\n")
        return 1
    if result is not None:
        out.write(json.dumps(result) + "\n")
    return 0

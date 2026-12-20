"""What a `rvs secrets` command knows and works on, shared by every command.

It wires the selection rules to the API: flags, then a trusted ``rvs.toml``
link, then the acting account, then a client. Questions go to standard error;
results never pass through here.
"""

from typing import TYPE_CHECKING, Any

import typer

from ..identity import COMMAND
from .errors import LINKED_ENVIRONMENT_RESTRICTED, NOT_FOUND, ErrorContext, SecretsError


if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

    from .api import Credential, SecretsApi
    from .link import Link
    from .selection import Selection


def can_prompt() -> bool:
    """Whether a person can type an answer: standard input and standard error are terminals."""
    import sys

    from .writers import is_terminal

    return is_terminal(sys.stdin) and is_terminal(sys.stderr)


def interactive() -> bool:
    """Whether a person can answer a question: :func:`can_prompt`, and output is not JSON."""
    from .. import output

    return can_prompt() and not output.is_json()


def ask(question: str) -> bool:
    """Ask on standard error; every line but the last is shown before the question."""
    from ..publishing import clean_display

    lines = question.split("\n")
    for line in lines[:-1]:
        typer.echo(clean_display(line), err=True)
    try:
        return typer.confirm(clean_display(lines[-1]), default=False, err=True)
    except typer.Abort:
        return False


def confirm(question: str, *, yes: bool) -> None:
    """Stop unless the question is answered yes.

    ``--yes`` answers it. Without a terminal, or with root ``--json``, the
    command stops with ``ConfirmationRequired`` instead of guessing; a declined
    question stops with "Cancelled." and exit status 1.
    """
    from .errors import CANCELLED, CONFIRMATION_REQUIRED

    if yes:
        return
    if not interactive():
        last = question.split("\n")[-1].rstrip("?")
        raise SecretsError(f"{last} needs confirmation. Pass --yes.", code=CONFIRMATION_REQUIRED)
    if not ask(question):
        raise SecretsError("Cancelled.", code=CANCELLED)


# ── resolve answers ───────────────────────────────────────────────────────────


def obj(value: object) -> dict[str, Any]:
    """Return *value* when it is a JSON object, else an empty one."""
    return value if isinstance(value, dict) else {}


def _first_text(item: dict[str, Any], *fields: str) -> str | None:
    for field in fields:
        value = item.get(field)
        if isinstance(value, str) and value:
            return value
    return None


def account_handle(account: dict[str, Any]) -> str | None:
    """A project's account as the server names it: ``handle``, else the older ``name``."""
    return _first_text(account, "handle", "name")


def account_type(account: dict[str, Any]) -> str | None:
    """A project's account type: ``type``, else the older ``kind``."""
    return _first_text(account, "type", "kind")


def project_label(resolved: dict) -> str:
    """``NAMESPACE/NAME`` of a resolved project, as the server names it now."""
    project = obj(resolved.get("project"))
    namespace = obj(project.get("namespace"))
    name = project.get("name")
    namespace_name = namespace.get("name")
    if isinstance(name, str) and isinstance(namespace_name, str):
        return f"{namespace_name}/{name}"
    return str(name or project.get("ref") or "the project")


def owner_ref(resolved: dict) -> str | None:
    """The account that owns a resolved project, recorded with a trust entry."""
    ref = obj(obj(resolved.get("project")).get("account")).get("ref")
    return ref if isinstance(ref, str) and ref else None


def learn(context: ErrorContext, resolved: dict) -> None:
    """Remember the server's names for messages."""
    project = obj(resolved.get("project"))
    account = obj(project.get("account"))
    namespace = obj(project.get("namespace"))
    handle = account_handle(account)
    if handle is not None:
        context.account = handle
    if isinstance(project.get("name"), str):
        context.project = project["name"]
    if isinstance(namespace.get("name"), str):
        context.namespace = namespace["name"]


def find_environment(resolved: dict, selector: str) -> dict | None:
    """Return the ``resolve`` entry whose environment has this slug or reference."""
    entries = resolved.get("environments")
    for entry in entries if isinstance(entries, list) else []:
        environment = obj(entry.get("environment") if isinstance(entry, dict) else None)
        if selector in {environment.get("ref"), environment.get("slug")}:
            return entry
    return None


def environment_of(entry: dict) -> dict[str, Any]:
    return obj(entry.get("environment"))


def missing_environment(selector: str, resolved: dict) -> SecretsError:
    return SecretsError(
        f"{project_label(resolved)} has no environment {selector}. "
        f"Run {COMMAND} secrets environment list to see its environments.",
        code=NOT_FOUND,
    )


def link_summary(link_directory: Path, resolved: dict, entry: dict, path: str) -> str:
    """Describe what a link selects as the server resolves it, never from its caches."""
    from ..output import plain

    project = obj(resolved.get("project"))
    account = obj(project.get("account"))
    environment = environment_of(entry)
    account_line = f"{account_handle(account) or 'unknown'} ({account.get('ref') or '?'})"
    environment_line = (
        f"{environment.get('slug')} ({environment.get('tier')}, {environment.get('ref')})"
    )
    lines = [
        f"rvs.toml in {link_directory} selects:",
        f"  Account:     {account_line}",
        f"  Project:     {project_label(resolved)} ({project.get('ref')})",
        f"  Environment: {environment_line}",
        f"  Path:        {path}",
    ]
    return "\n".join(plain(line) for line in lines)


def note_renamed_caches(link: Link, resolved: dict, entry: dict) -> None:
    """Say once when the link's display names no longer match the server's."""
    from .. import output

    slug = environment_of(entry).get("slug")
    if (link.project_name is not None and link.project_name != project_label(resolved)) or (
        link.environment_slug is not None and link.environment_slug != slug
    ):
        output.note(
            f"The names in rvs.toml differ from the current ones; run {COMMAND} secrets init "
            "to refresh them."
        )


def linked_entry(context: ErrorContext, link: Link, resolved: dict) -> dict:
    """Return the linked environment's entry; a link never selects a restricted one."""
    from .errors import linked_environment_restricted

    entry = find_environment(resolved, link.environment)
    if entry is None:
        raise missing_environment(link.environment, resolved)
    environment = environment_of(entry)
    context.environment = environment.get("slug") or link.environment
    if environment.get("restricted"):
        raise SecretsError(
            linked_environment_restricted(str(context.environment)),
            code=LINKED_ENVIRONMENT_RESTRICTED,
        )
    return entry


class ProjectNames:
    """A project's ``resolve`` answer, requested at most once and only when needed.

    Messages about templates and includes name environments by slug, and the
    API names them by reference, so the answer maps one to the other.
    """

    def __init__(self, api: SecretsApi, project: str) -> None:
        self.api = api
        self.project = project
        self._answer: dict[str, Any] | None = None

    def answer(self) -> dict[str, Any]:
        """The ``resolve`` answer; a refusal is raised."""
        if self._answer is None:
            self._answer = self.api.resolve(self.project)
        return self._answer

    def environment(self, ref: str) -> dict[str, Any]:
        """Environment *ref* as ``resolve`` describes it; empty when it cannot be learned."""
        import httpx2 as httpx

        from ..client import ApiError

        try:
            answer = self.answer()
        except ApiError, SecretsError, httpx.TransportError:
            return {}
        entry = find_environment(answer, ref)
        return environment_of(entry) if entry is not None else {}

    def slug(self, ref: str) -> str | None:
        """The slug of environment *ref*, or ``None`` when it cannot be learned."""
        slug = self.environment(ref).get("slug")
        return slug if isinstance(slug, str) and slug else None

    def label(self, ref: object) -> str:
        """The slug of environment *ref*, else the reference itself."""
        if not isinstance(ref, str) or not ref:
            return "?"
        return self.slug(ref) or ref

    def composition_enabled(self) -> bool:
        """Whether the server accepts templates and includes: ``composition`` in ``/meta``."""
        from .api import COMPOSITION_FEATURE

        return COMPOSITION_FEATURE in self.api.features()


def project_names(context: ErrorContext, api: SecretsApi, selection: Selection) -> ProjectNames:
    """The selected project's names, which the error copy uses too."""
    names = ProjectNames(api, selection.project)
    context.environment_slug = names.slug
    return names


def require_composition(names: ProjectNames) -> None:
    """Stop with ``CompositionNotEnabled`` before sending a template or an include change."""
    from .errors import composition_not_enabled

    if not names.composition_enabled():
        raise composition_not_enabled()


# ── connecting ────────────────────────────────────────────────────────────────


def connect(
    context: ErrorContext,
    credential: Credential,
    *,
    account: str | None,
    account_ref: str | None,
    trust_entry: Any = None,
) -> SecretsApi:
    """Return a client for the acting account (see :func:`selection.acting_account`)."""
    from .api import SecretsApi
    from .selection import acting_account

    acting = acting_account(
        credential, account=account, account_ref=account_ref, trust_entry=trust_entry
    )
    if acting.name:
        context.account = acting.name
    context.account_ref = acting.ref
    return SecretsApi.for_profile(credential.profile, account_ref=acting.ref)


def open_selection(
    context: ErrorContext,
    *,
    profile: str | None,
    project: str | None,
    environment: str | None,
    paths: Sequence[str] = (),
    account: str | None = None,
    account_ref: str | None = None,
) -> tuple[Selection, SecretsApi, Credential]:
    """Select what a command works on and connect for it.

    ``--project`` (with ``--env``) wins; otherwise the nearest ``rvs.toml``
    link is used once trusted. On a terminal, a person signed in with a
    device session is asked to trust an unknown link after the server resolved
    it; a token or CI workload session is never asked and never records trust.
    """
    from . import link as link_mod
    from . import trust
    from .api import current_credential
    from .selection import require_selection

    credential = current_credential(profile)
    context.credential_source = credential.source
    can_ask = interactive()

    def describe(link: Link) -> tuple[str, str | None]:
        api = connect(context, credential, account=account, account_ref=account_ref)
        resolved = api.resolve(link.project)
        learn(context, resolved)
        entry = linked_entry(context, link, resolved)
        note_renamed_caches(link, resolved, entry)
        return link_summary(link.directory, resolved, entry, link.path), owner_ref(resolved)

    def require_trust(link: Link) -> tuple[str, Any]:
        return trust.require_trust(
            link,
            interactive=can_ask,
            can_record=not credential.automation,
            describe=lambda: describe(link),
            confirm=ask,
            profile=credential.profile,
        )

    selection = require_selection(
        project=project,
        environment=environment,
        paths=paths,
        discover=link_mod.discover,
        require_trust=require_trust,
    )
    context.project = context.project or selection.project
    context.environment = context.environment or selection.environment
    context.path = selection.paths[0]
    api = connect(
        context,
        credential,
        account=account,
        account_ref=account_ref,
        trust_entry=selection.trust_entry,
    )
    project_names(context, api, selection)
    return selection, api, credential

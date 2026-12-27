"""Setup recipes of `rvs art native config` for Cargo, .NET, Go, and Composer.

Each function adds the snippets of one tool. *read* and *push* are the addresses that
`rvs art endpoint` prints; *push* is None when the recipe only reads. *flags* are the
shell-quoted options that name the target for another `rvs art` command.
"""

import json
import shlex
from typing import TYPE_CHECKING, Protocol
from urllib.parse import urlsplit
from xml.sax.saxutils import quoteattr


if TYPE_CHECKING:
    from collections.abc import Callable


class AddSnippet(Protocol):
    def __call__(self, category: str, text: str, filename: str | None = None) -> None: ...


type Recipe = Callable[[AddSnippet, str, str | None, str], None]


def cargo(add: AddSnippet, read: str, push: str | None, flags: str) -> None:
    del flags
    add(
        "config",
        f"""[registries.ravenstash]
index = {json.dumps(read)}
credential-provider = "cargo:token"

# Sends public crates through Ravenstash too.
[source.crates-io]
replace-with = "ravenstash"
""",
        ".cargo/config.toml",
    )
    add(
        "environment",
        'export CARGO_REGISTRIES_RAVENSTASH_TOKEN="Bearer $RVS_NATIVE_TOKEN"',
    )
    add(
        "command",
        "# A private crate always names its registry; a public one names none:\n"
        "cargo add PRIVATE_CRATE --registry ravenstash\ncargo add PUBLIC_CRATE\ncargo build"
        # Cargo reads the publish address from the registry itself.
        + ("\ncargo publish --registry ravenstash" if push else ""),
    )


def dotnet(add: AddSnippet, read: str, push: str | None, flags: str) -> None:
    del flags
    add(
        "config",
        f"""<?xml version="1.0" encoding="utf-8"?>
<configuration>
  <packageSources>
    <clear />
    <add key="ravenstash" value={quoteattr(read)} />
  </packageSources>
  <packageSourceCredentials>
    <ravenstash>
      <add key="Username" value="__token__" />
      <add key="ClearTextPassword" value="%RVS_NATIVE_TOKEN%" />
    </ravenstash>
  </packageSourceCredentials>
  <auditSources>
    <clear />
    <add key="nuget.org" value="https://api.nuget.org/v3/index.json" />
  </auditSources>
</configuration>
""",
        "nuget.config",
    )
    add(
        "command",
        "# Keep <clear />: without it, NuGet also asks the sources of the user and the machine.\n"
        "dotnet restore\ndotnet add package PACKAGE",
    )
    if push:
        add(
            "command",
            "# From NuGet 7.6 on, NUGET_API_KEY can replace --api-key and keeps the token "
            "out of the process list.\n"
            f"dotnet nuget push PACKAGE.nupkg --source {shlex.quote(push)} "
            '--api-key "$RVS_NATIVE_TOKEN"',
        )


def go(add: AddSnippet, read: str, push: str | None, flags: str) -> None:
    # go compares the entry with the host and its port.
    machine = urlsplit(read).netloc
    add(
        "environment",
        f"""# go reads NETRC; this creates a private temporary credential file.
RVS_NETRC=$(mktemp)
chmod 600 "$RVS_NETRC"
printf 'machine {machine} login __token__ password %s\\n' "$RVS_NATIVE_TOKEN" > "$RVS_NETRC"
export NETRC="$RVS_NETRC"
export GOPROXY={shlex.quote(read)}
# Your private module paths, so that go does not send their names to sum.golang.org.
# GOPRIVATE instead would make go skip this address, unless GONOPROXY is `none`.
export GONOSUMDB='corp.example/*'""",
    )
    add(
        "command",
        "go get MODULE@VERSION\n# Remove the temporary credential file after use:\n"
        'rm -- "$RVS_NETRC"\nunset NETRC RVS_NATIVE_TOKEN',
    )
    if push:
        _package_publish(
            add, "go", "a directory with go.mod, or a module ZIP file", "v1.0.0", flags
        )


def composer(add: AddSnippet, read: str, push: str | None, flags: str) -> None:
    repositories = {
        "repositories": [{"type": "composer", "url": read}, {"packagist.org": False}],
    }
    add("config", json.dumps(repositories, indent=4) + "\n", "composer.json")
    machine = json.dumps(urlsplit(read).netloc)
    add(
        "environment",
        'export COMPOSER_AUTH="$(printf '
        f'\'{{"http-basic":{{{machine}:{{"username":"__token__","password":"%s"}}}}}}\' '
        '"$RVS_NATIVE_TOKEN")"',
    )
    add(
        "command",
        "composer require VENDOR/PACKAGE\n"
        "# Once in a project that already has a composer.lock: the lock file still names the "
        "old download addresses.\ncomposer update --lock",
    )
    if push:
        _package_publish(
            add, "composer", "a directory with composer.json, or a ZIP file", "1.2.0", flags
        )


def _package_publish(add: AddSnippet, kind: str, path: str, version: str, flags: str) -> None:
    """Add the publish command of a format whose own tool has none."""
    add(
        "command",
        f"# PATH is {path}.\nrvs art package publish PATH --version {version} "
        f"--format {kind} {flags}",
    )


RECIPES: dict[str, Recipe] = {"cargo": cargo, "dotnet": dotnet, "go": go, "composer": composer}

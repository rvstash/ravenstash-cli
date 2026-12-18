# Ravenstash CLI

`rvs` lets you sign in to Ravenstash, choose a personal account or organization, and use private package repositories from the command line.

It works with repositories for PyPI, npm, Maven, and OCI content, including container images and Helm charts. It can also run pip, uv, Twine, npm, pnpm, Maven, Docker, Helm, and ORAS with temporary Ravenstash access, so credentials do not need to be saved in project files.

## Install

On Linux and macOS:

```bash
curl -fsSL https://ravenstash.com/install.sh | bash
rvs --version
```

Outside Debian and Ubuntu, the installer puts `rvs` in `~/.local/bin`. When that directory is not on your `PATH`, it adds it in your shell's startup file (`~/.zprofile` for zsh on macOS, `~/.zshrc` or `~/.bashrc` on Linux) inside a marked `Ravenstash CLI installer` block. Open a new terminal before running `rvs`, or run the `export` command the installer prints last. Set `RVS_INSTALL_NO_MODIFY_PATH=1` to leave startup files unchanged.

On Windows, in PowerShell:

```powershell
irm https://ravenstash.com/install.ps1 | iex
rvs --version
```

Every installation also provides `ravenstash`, a full-name alias that accepts the same commands as `rvs`.

Release artifacts are built for Linux amd64/arm64 (glibc and musl), macOS Intel and Apple Silicon, Windows x64/ARM64, and Nix. The [platform compatibility policy](docs/linux-compatibility.md) gives the support status of each installation path, and the [CLI overview](https://docs.ravenstash.com/cli/overview/) covers supported systems and upgrades.

## Get started

Sign in, choose an account, and choose a repository:

```bash
rvs auth login
rvs account list
rvs account switch
rvs art select platform/packages
```

Use the interactive picker, or pass a typed Ravenstash account handle directly: `rvs account switch user:USERNAME` or `rvs account switch org:HANDLE`. Account handles are always displayed with these prefixes so they cannot be confused with namespace names. A bare handle is also accepted and is matched without regard to letter case.

Then run the package tool you already use:

```bash
rvs pip install internal-sdk
rvs uv sync
rvs npm ci
rvs mvn verify
```

`platform/packages` means the `packages` repository in the `platform` namespace. Run `rvs art repo list` to see the repositories available to the selected account, and `rvs status` or `rvs art status` to see what `rvs` acts on. `rvs art usage` shows the account's artifact reads and storage against its plan limits.

## One selection per format

`rvs art select` remembers a repository or mirror separately for each format: pypi, npm, maven, and oci. Without `--format`, it selects the target for every format the target has, and formats it lacks keep their current selection. With `--format`, it selects only the formats you name:

```bash
rvs art select platform/packages               # every format of the repository
rvs art select platform/packages --format pypi  # PyPI only
rvs art select platform/packages -f pypi,npm    # several formats
rvs art clear --format npm                      # forget the npm selection
rvs art clear                                   # forget every selection
```

The formats are recorded when you select: if the repository gains a format later, select it again to use it for that format.

## Pin a project

A selection belongs to you. To make every install of a uv, npm, or pnpm project come from the same repository or mirror, for everyone and in CI, pin the project once and commit the files it changes:

```bash
rvs art native init
```

`init` writes the registry in the tool's own project configuration (a default index for uv, `registry=` in `.npmrc` for npm and pnpm), moves the lockfile to it, and shows every change before asking to write it. It never writes a token. Without a terminal, pass `--yes` with `--target` or a saved selection; CI jobs need no init, because the pin is committed. Inside a pinned project, `rvs uv`, `rvs npm`, and `rvs pnpm` use the pin before your selection; `--rvs-target` still wins for one command.

## Private mirrors

A private mirror gives your account a read-only view of a public or custom package source. A personal account comes with a private mirror of each Ravenstash-provided source, so with nothing selected for a format, `rvs pip`, `rvs uv`, `rvs npm`, `rvs pnpm`, and `rvs mvn` install from the default mirror of that format right away:

```bash
rvs auth login
rvs pip install requests
```

`rvs` prints which mirror it uses on standard error. This automatic default applies only to a personal account signed in with `rvs auth login`, only to installs and other reads, and only to pypi, npm, and maven. Organization accounts, CI jobs (CI federation or `RVS_TOKEN`), and publishing always use an explicit selection or `--rvs-target`. Choose a mirror explicitly, or another Ravenstash-provided source, with:

```bash
rvs art select mirror:pypiorg
```

If you deleted a mirror, `rvs` does not recreate it; `rvs art mirror create --format pypi --select` adds it again. Select a private repository again at any time:

```bash
rvs art select platform/packages
```

## Publish safely

Publishing commands show the account, repository, and files before asking for confirmation:

```bash
rvs twine upload dist/*
rvs npm publish
rvs mvn deploy
```

In a protected automation job, use `--rvs-yes` with these wrapped tools. Deletion commands under `rvs art`, such as `rvs art package delete-version`, take `--yes` instead.

## Use in CI

A CI job signs in in one of two ways. Either way, commands act for one account, so the job needs no sign-in or account selection; a saved or shell account selection does not apply, and `RVS_ACCOUNT_REF`, if set, must name the same account.

### CI federation (recommended)

With CI federation the job stores no Ravenstash secret. Create a *workload* in the Ravenstash web app with a trust rule for your repository, then name it in `RVS_WORKLOAD`. `rvs` exchanges the CI provider's short-lived OIDC token for a 15-minute workload session, kept in memory, whenever a command needs one. Ravenstash accepts the token only when a trust rule matches the job, and the session can do no more than the trust's access ceiling allows. CI federation needs `rvs` 0.22.0 or later.

GitHub Actions, with the `rvstash/setup-ravenstash` action pinned to a full commit SHA:

```yaml
jobs:
  build:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
      id-token: write
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
      - uses: rvstash/setup-ravenstash@FULL_COMMIT_SHA # v0.3.1
        with:
          version: "0.23.1"
          auth: oidc
          workload: wk_7d2mq4xp
      - run: rvs uv sync --rvs-target platform/packages
```

GitLab CI on GitLab.com, with the [`ravenstash/setup-ravenstash`](https://gitlab.com/ravenstash/setup-ravenstash) CI/CD component. Its `.rvs` job template installs the CLI, declares an `id_tokens:` block named `RVS_OIDC_TOKEN` for the API origin, and runs `rvs auth ci check` before the script:

```yaml
include:
  - component: $CI_SERVER_FQDN/ravenstash/setup-ravenstash/setup@0.1.0
    inputs:
      version: "0.23.1"
      auth: oidc
      workload: wk_7d2mq4xp

build:
  extends: .rvs
  script:
    - rvs uv sync --rvs-target platform/packages
```

`rvs auth ci check` exchanges once and shows the account, trust, and access ceiling, or why the job was refused, including a denial reference to look up in the workload's activity. With `--json`, a refusal is one JSON object on standard error with the error code, such as `WorkloadTrustDenied`, and `details.denial_ref`. `RVS_OIDC_TOKEN` and GitHub's token-request variables are never passed to the tools `rvs` runs, but any step of a job with `id-token: write` can request a token: give a publishing trust only to a job that runs no project or dependency code.

### Access token

Store a personal access token or an organization automation token as a masked CI secret and expose it as `RVS_TOKEN`:

```bash
rvs pip install internal-sdk --rvs-target platform/packages
rvs twine upload dist/* --rvs-target platform/packages --rvs-yes
```

Code a job runs, such as build backends, install scripts, and tests, can read every secret the job receives. Build and test with a token that has **Reader** permission, and publish from a separate job that runs no project code, with a **Publisher** token scoped to the target repository and kept in a protected environment.

The [command reference](docs/command-reference.md#ci-sign-in) lists the variables, how `rvs` chooses between them, and the error codes and exit codes of CI sign-in failures.

## Inspect packages

Package commands use the repository chosen with `rvs art select` unless you pass `--target NAMESPACE/REPOSITORY`:

```bash
rvs art package list
rvs art package show internal-sdk
rvs art package show internal-sdk --version 1.2.0
rvs art package tag list @acme/widgets
rvs art package tag set @acme/widgets beta 2.0.0-beta.1
```

Add `--format pypi`, `npm`, or `maven` only when the repository has more than one of these formats. `package show` lists the newest 50 versions; use `--limit N` or `--all-versions` for more. `package tag` manages npm distribution tags; unlike OCI tags, a package tag moves when you set it to another version.

Renaming or deleting a repository, changing its package sources, changing a private mirror's package-age policy, deleting a private mirror, and deleting a whole package are done in the Ravenstash web app.

## Audit dependencies

`rvs art audit` checks the exact npm and PyPI versions a project uses against the repository or mirror selected for each format, and `rvs npm audit` runs npm's own audit through the npm wrapper's target:

```bash
rvs art select platform/packages
rvs art audit
rvs art audit --fail-on high
rvs npm audit
```

`rvs art audit` reads lockfiles (`package-lock.json`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `poetry.lock`, `pylock.toml`, pinned `requirements.txt`), an installed environment, or a CycloneDX SBOM (`--sbom`), and sends only package names and versions. It exits 1 for findings and 2 when a format could not be audited. See the [command reference](docs/command-reference.md#dependency-audit).

## Repositories and formats

Options that take several formats accept comma-separated values, repeated flags, or both:

```bash
rvs art repo create packages --format pypi,npm,maven,oci
rvs art token mint --target platform/packages -f pypi -f oci
```

Whitespace is trimmed and duplicates are removed. Empty or unknown formats fail before any change is made. Commands that need one format still accept only one.

## OCI content

OCI is one repository format that holds container images and Helm charts. Use `rvs docker`, `rvs helm`, or `rvs oras` to transfer content; ORAS needs no Ravenstash format flag. There is no container mirror: these commands always use the private repository selected for oci (`rvs art select NAMESPACE/REPOSITORY`) or `--rvs-target`. Wrapper credentials and logouts stay in temporary configuration, including separate ORAS copy source and destination configs.

Inspect and tag content without launching a native tool:

```bash
rvs art oci list --content-type helm_chart --target platform/packages
rvs art oci manifest list charts/api
rvs art oci manifest show charts/api@sha256:YOUR_DIGEST
rvs art oci tag list charts/api
rvs art oci tag list charts/api --digest sha256:YOUR_DIGEST
rvs art oci tag create charts/api@sha256:YOUR_DIGEST stable
```

These OCI lists return one page: they accept `--limit` and `--cursor`, and root `--json` returns the page with its `next_cursor`. Other listings, such as `rvs art repo list` and `rvs art package list`, read every page. Manifest listings show each manifest's newest tags and its tag count; `tag list --digest` lists every tag of one manifest. `tag create` points a new tag at a manifest and never moves a tag that already points at another manifest.

## Package evidence

Stage or attach package evidence without changing native publishing:

```bash
rvs art evidence stage dist/demo-1.0.0-py3-none-any.whl \
  --target platform/packages --format pypi \
  --package demo --version 1.0.0 --scope artifact \
  --evidence cyclonedx=bom.cdx.json --analysis-context observed

rvs art evidence status pe_EXAMPLE --wait
rvs art evidence sbom af_EXAMPLE --analysis-context observed -o demo.cdx.json
```

Staging does not publish the package; use the normal native client afterward. Release scope freezes every explicitly supplied digest and never includes future files. `--profile`/`-p` selects the profile, so evidence uses the separate `--analysis-context` option for its analysis context.

## Native setup and manual tokens

Print instructions without changing files or creating credentials:

```bash
rvs art native config pip
rvs art native config oras
# Prints both read and publish endpoints when the target is a repository.
rvs art endpoint --format npm
rvs art reference backend:latest --format oci
```

For tools that `rvs` does not wrap, `rvs art token mint --format oci --access publish` creates one temporary credential that can push both container images and Helm charts to the selected repository. The printed templates keep that credential in a separate, temporary OCI configuration. If you log in with a native tool instead, remember that its credential store may be shared, so a later logout can affect other tools.

## Updates

`rvs update` previews the latest update in the rolling `v0` channel, and `--apply` installs it through APT, the signed portable updater, or the package manager that installed `rvs`. `rvs update --to 0.MINOR` selects the latest stable patch in that minor line for one update, without pinning future updates to it. To test a signed prerelease on an APT or portable installation, run `rvs update --candidate X.Y.ZrcN`, then add `--apply` after reviewing it.

## Verify a release

Every release is built and published by this repository's [release workflow](.github/workflows/release.yml). Its GitHub release carries a checksum inventory, `ravenstash-cli-v<version>-checksums.txt`, that lists the SHA-256 digest of every archive, package, and installer, together with two signatures of that inventory:

- `…-checksums.txt.asc`, an OpenPGP signature by the Ravenstash CLI release key ([public key](packaging/repository/keys/ravenstash-cli.asc), fingerprint `3B7C 20FC 370D 1A7C 813D F3A2 E967 9F95 1AD8 BAA0`); and
- `…-checksums.sigstore.json`, a Sigstore bundle issued to the release workflow.

What each installation path checks before it installs anything:

| Path | Verification |
| --- | --- |
| `install.sh` on Debian and Ubuntu | Pins the release key by fingerprint and installs from the signed APT repository. |
| `install.sh` elsewhere on Linux | Verifies the OpenPGP signature of the checksum inventory with GnuPG, then the archive's SHA-256 digest. |
| `install.sh` on macOS | Verifies the same OpenPGP signature with the system OpenSSL against a copy of the release key embedded in the installer, so GnuPG is not needed, then the archive's SHA-256 digest. |
| `install.ps1` on Windows | Verifies the archive's SHA-256 digest against the release's checksum inventory, downloaded over HTTPS. It does not verify a signature. |
| `rvs update` | Verifies the signed release-channel manifest. A portable update also verifies the OpenPGP signature of the checksum inventory and the archive's digest; an APT update installs from the signed APT repository. |

To verify a download yourself:

```bash
gpg --import packaging/repository/keys/ravenstash-cli.asc
gpg --verify ravenstash-cli-v<version>-checksums.txt.asc ravenstash-cli-v<version>-checksums.txt
sha256sum --check --ignore-missing ravenstash-cli-v<version>-checksums.txt

cosign verify-blob \
  --bundle ravenstash-cli-v<version>-checksums.sigstore.json \
  --certificate-identity https://github.com/rvstash/ravenstash-cli/.github/workflows/release.yml@refs/heads/main \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  ravenstash-cli-v<version>-checksums.txt
```

## Profiles and runtimes

Profiles let one computer remember separate Ravenstash sign-ins or settings:

```bash
rvs auth login --profile work
rvs profile use work
rvs status
```

The CLI can also install and select Python, Node.js, and Java versions:

```bash
rvs runtime install python 3.14
rvs runtime use python 3.14
rvs runtime list
```

## Documentation

- [Quickstart](docs/quickstart.md)
- [Command reference](docs/command-reference.md)
- [Platform compatibility policy](docs/linux-compatibility.md)
- [Changelog](CHANGELOG.md)
- [Security policy](SECURITY.md)
- [Support](SUPPORT.md)
- [Public Ravenstash documentation](https://docs.ravenstash.com/cli/overview/)

## Contributing

Changes go through a short-lived branch and a pull request to `main`. See [CONTRIBUTING.md](CONTRIBUTING.md) for the branch and landing rules, the checks, and the release lifecycle, and [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md) for community expectations.

Run the repository checks from this directory:

```bash
.venv/bin/coverage run -m pytest
.venv/bin/coverage report
.venv/bin/ruff format --check rvs tests packaging/repository packaging/scripts
.venv/bin/ruff check rvs tests packaging/repository packaging/scripts
.venv/bin/pyright
```

## License

The Ravenstash CLI is licensed under the [Apache License 2.0](LICENSE).

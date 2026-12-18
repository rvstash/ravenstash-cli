# `rvs` command reference

Run `rvs COMMAND --help` for every option accepted by an installed version.

## Sign-in and profiles

| Command | What it does |
| --- | --- |
| `rvs auth login` | Signs in through a browser. |
| `rvs auth logout` | Signs out of the selected profile. |
| `rvs auth logout --all` | Signs out of every local profile. |
| `rvs auth status` | Shows whether local sign-in information is available; with CI federation, how the job signs in. |
| `rvs auth status --check` | With CI federation, also exchanges the job's OIDC token once and shows the account, trust, and access ceiling. |
| `rvs auth whoami` | Shows the signed-in Ravenstash user, automation token, or CI workload. |
| `rvs auth ci check` | Exchanges a CI job's OIDC token once and shows the account, workload, trust, provider, access ceiling, and authorization expiry. |
| `rvs auth setup-git` | Configures git to get Git tokens from `rvs` for Ravenstash Git hosts; see [Git over HTTPS](#rvs-auth-setup-git). |
| `rvs auth storage doctor` | Shows where the profile's session is kept, what this machine offers, and each store's trade-off. |
| `rvs auth storage set STORE` | Moves the profile's session to `keyring`, `file`, or `vault` without signing in again. |
| `rvs auth storage set STORE --default` | Sets the store for future logins of new profiles (`auto`, `keyring`, `file`, or `vault`). |
| `rvs auth storage unlock` | Unlocks the rvs vault in a terminal. |
| `rvs profile list` | Lists local profiles. |
| `rvs profile current` | Shows the selected profile. |
| `rvs profile use NAME` | Selects a profile. |
| `rvs profile rename OLD NEW` | Renames a profile. |
| `rvs profile delete NAME` | Deletes a local profile. |

### Where the session is kept

Each profile keeps its session in one store, chosen when you sign in:

- **keyring**: macOS Keychain, Windows Credential Manager, or a Linux Secret Service such as GNOME Keyring or KWallet. `rvs auth login` uses it whenever one exists.
- **file**: an obfuscated file only your user can read, `~/.rvs/credentials.json` with its key in `~/.rvs/credentials.key`. `rvs auth login` uses it only where no keyring exists, such as WSL, servers, containers, and SSH sessions without a desktop session. This is obfuscation, not encryption: anything running as your user can read it. It is not used on Windows.
- **vault**: the rvs vault, protected by its own passphrase. It must be unlocked after each reboot or 8 idle hours, and while it is locked, commands that need the session stop, including those started by an AI agent. It is never chosen automatically.

`rvs auth login --credential-store STORE` chooses explicitly. `RVS_CREDENTIAL_STORE` chooses a store only for a profile that has none yet; for a profile that already has one, naming another is an error. A locked, unreachable, or read-only store is never replaced by another one. In a terminal, a locked store asks to be unlocked; otherwise the command stops, prints the fix, and exits with status 69. `rvs auth status` shows the profile's `Session state`: `ready`, `signed_out`, `store_locked`, `store_unreachable`, `store_read_only`, `token_env`, or `ci_federation`, also as `session_state` with `--json`.

If your Linux keyring is locked, unlock it (log in to your desktop session) before starting an agent; agents never unlock a store. Claude Code's sandbox cannot reach the macOS Keychain, or the Linux Secret Service unless Unix sockets are allowed: exclude `rvs` from the sandbox or use the file store.

`rvs auth logout`, `rvs profile delete`, and `rvs profile rename` also end the profile's device session on the Ravenstash server. If the server cannot be reached, local credentials are still removed and `rvs` warns that the session stays valid on the server until it expires. A saved profile keeps the Ravenstash API it was created for, and its stored sign-in is only ever sent to the API that issued it; to use another API, sign in with a new profile.

When a package tool must connect without an `rvs` wrapper, run `rvs art token mint --target NAMESPACE/REPOSITORY`. The `--access` and `--duration` flags default to read and four hours. Select formats explicitly when the target enables more than one.

### CI sign-in

A CI job signs in without a person in one of two ways:

- **CI federation** (recommended; `rvs` 0.22.0 or later): the job names a Ravenstash *workload* in `RVS_WORKLOAD`, and `rvs` exchanges the CI provider's OIDC identity token for a workload session that lasts 15 minutes. No long-lived Ravenstash secret is stored in CI. The workload's trust rules, managed in the Ravenstash web app, decide which repositories, branches, tags, and environments may sign in, and its access ceiling limits what the session can do.
- **Access token**: a personal access token or organization automation token, stored as a CI secret and exposed as `RVS_TOKEN`.

0.22.0 is the first release with CI federation; earlier releases ignore `RVS_WORKLOAD`.

| Variable | Meaning |
| --- | --- |
| `RVS_WORKLOAD` | Workload reference (`wk_...`). Setting it selects CI federation. Not a secret. |
| `RVS_AUTH` | Optional: `token` or `oidc` pins the sign-in method. Any other non-empty value is an error. |
| `RVS_OIDC_TOKEN` | The provider's OIDC token, for GitLab's `id_tokens:` block or any provider that hands the job a token. It is a short-lived credential; keep it masked. |
| `RVS_OIDC_AUDIENCE` | Audience to request. The default is the profile's API origin, for example `https://api.ravenstash.com`. |
| `RVS_API_URL` | Ravenstash API of a profile that is not saved yet, such as on a fresh CI runner. |

`rvs` chooses the credential when a command first needs one, and stops on a conflict. Commands that need none, such as `--version` and local profile commands, still work.

| `RVS_AUTH` | `RVS_TOKEN` | `RVS_WORKLOAD` | Result |
| --- | --- | --- | --- |
| unset | set | unset | Access token |
| unset | unset | set | CI federation |
| unset | set | set | Error: both are set (an empty `RVS_TOKEN`, such as an undefined CI secret, is named as such) |
| unset | unset | unset | Stored login session |
| `token` | set | unset | Access token |
| `token` | unset or empty | any | Error: `RVS_TOKEN` is empty |
| `token` | set | set | Error: remove `RVS_WORKLOAD` |
| `oidc` | unset or empty | set | CI federation |
| `oidc` | non-empty | any | Error: remove `RVS_TOKEN` |
| `oidc` | unset or empty | unset | Error: `RVS_WORKLOAD` is required |

An empty `RVS_TOKEN` counts as unset only with `RVS_AUTH=oidc`; otherwise it is a token that fails validation. CI federation never falls back to `RVS_TOKEN` or a stored login, and a stored login is never used while `RVS_AUTH` is set.

`rvs` gets the OIDC token from `RVS_OIDC_TOKEN` when it is set. Otherwise, in GitHub Actions, it requests one for the audience from `ACTIONS_ID_TOKEN_REQUEST_URL` with `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, which GitHub sets only for jobs with `permissions: id-token: write` (never for pull requests from forks), and requests a fresh one for every exchange. Without either, the command stops before any network call and says what the job needs: the `id-token: write` permission in GitHub Actions, an `id_tokens:` block named `RVS_OIDC_TOKEN` in GitLab CI, or `RVS_OIDC_TOKEN` elsewhere. `rvs` does not verify the token; Ravenstash does. Tools that `rvs` runs never receive `RVS_TOKEN`, `RVS_OIDC_TOKEN` or GitHub's token-request variables, so an `rvs` command started by such a tool, for example from an npm script under `rvs npm run`, cannot sign in and says so; run it as its own CI step.

The exchange happens once per `rvs` process, when a command first needs the credential, and its session is used for that profile's API only. When the API reports the session expired (`401 WorkloadSessionExpired`), `rvs` exchanges again once and repeats the call. The session, the OIDC token, and the registry addresses the exchange returns stay in the process's memory: nothing is written to the profile, a credential store, a file, or the environment. The session acts for the workload's account only, as an access token does; there is no device refresh, no default mirror, and no account switch. `rvs auth login`, `rvs auth logout`, and `rvs account switch` refuse to run while `RVS_WORKLOAD` selects CI federation.

`rvs auth status` shows the workload, how the OIDC token is obtained (requested from GitHub Actions, or `RVS_OIDC_TOKEN`), and the audience without exchanging; `--check` adds the exchange's account, trust, provider, access ceiling, and authorization expiry. `rvs auth storage doctor --check` shows the same rows. Neither ever prints the OIDC token or the session.

`rvs auth ci check` performs one exchange. With `--json` (or root `--json`) it prints one object on stdout:

```json
{"account": {"ref": "ac_...", "kind": "organization", "handle": "acme"},
 "workload": {"ref": "wk_...", "name": "release", "scenario": "organization_workload"},
 "trust": {"ref": "ft_...", "provider": "github_actions", "access_ceiling": "read_publish"},
 "expires_at": "2026-12-11T10:15:00+00:00", "authorization_expires_at": "2026-12-11T16:00:00+00:00",
 "audience": "https://api.ravenstash.com", "assertion_source": "github_actions",
 "api_url": "https://api.ravenstash.com"}
```

`assertion_source` is `github_actions` or `RVS_OIDC_TOKEN`. Registry tokens minted with the session never outlive `authorization_expires_at`.

When CI federation cannot sign in, the command stops with a message on stderr. With `--json` the message is one JSON object on stderr with `level`, `message`, `code`, `http_status` (for an API answer), `details`, `request_id` when Ravenstash sent one, and `retryable`:

| Code | Meaning | Exit status |
| --- | --- | --- |
| `FederationConfigInvalid` | The variables conflict, or `RVS_WORKLOAD` or `RVS_AUTH` is malformed. | 78 |
| `OidcTokenMissing` | The job has no OIDC token; the message names the fix for GitHub Actions or GitLab CI. | 78 |
| `OidcTokenRequestFailed` | GitHub Actions refused the token request, or `ACTIONS_ID_TOKEN_REQUEST_URL` is not an https URL (78), or failed after two retries (75). | 78 or 75 |
| `OidcAudienceMismatch` | The OIDC token's audience is not the API's, so `rvs` did not send it. `details` has `expected_audience` and `received_audience`; fix `RVS_OIDC_AUDIENCE`, the GitLab `id_tokens:` `aud:`, or the API URL. | 78 |
| `WorkloadAssertionInvalid` | Ravenstash refused the OIDC token; `details.reason` says why, such as `expired` or `audience_mismatch`. For `audience_mismatch`, `details` also has `expected_audience` and `received_audience`. | 78 |
| `WorkloadTrustDenied` | No trust rule of the workload matches the job. `details.denial_ref` (`dn_...`) finds the denial in the workload's activity in the web app. | 78 |
| `WorkloadNotFound`, `WorkloadUnavailable` | The workload does not exist at this API, or is disabled, revoked, or deleted. | 78 |
| `ValidationFailed` | Ravenstash refused the request's shape. | 78 |
| `WorkloadIssuerUnavailable`, `WorkloadExchangeDisabled`, `RateLimited` | Temporary; retry the job. A `Retry-After` of up to 30 seconds is waited for first; a longer one is reported in `details.retry_after`. | 75 |
| `WorkloadExchangeUnreachable`, `WorkloadExchangeInvalidResponse` | The API could not be reached, or answered unexpectedly. | 75 |

Any other error from the Ravenstash API keeps its code: a `5xx` answer, such as `503 CentralUnavailable`, exits with 75, and any other with 1. Status 78 means the job's configuration or the workload's trust must change, and 75 that a retry may succeed. Status 69 stays reserved for credential-store states.

## Accounts and the current repository

| Command | What it does |
| --- | --- |
| `rvs account list` | Lists personal accounts and organizations you can use. |
| `rvs account switch` | Interactively chooses a personal account or organization. |
| `rvs account switch user:USERNAME` | Chooses a personal account directly by username. |
| `rvs account switch org:HANDLE` | Chooses an organization directly by its public handle. |
| `rvs art select NAMESPACE/REPOSITORY` | Chooses a private repository for every format it has. |
| `rvs art select NAMESPACE/REPOSITORY --format FORMAT` | Chooses it only for the named formats. |
| `rvs art status` | Shows the account and, for each format, the repository or mirror that commands use. |
| `rvs art clear` | Clears every format's choice without signing out. |
| `rvs art clear --format FORMAT` | Clears only the named formats' choices. |
| `rvs status` | Shows the profile, who is signed in, the account, each format's target, and the API. |
| `rvs art usage` | Shows the account's artifact reads and storage against its plan limits. |

`rvs status` and `rvs art status` only read: they never select, switch, or save anything. A choice made by `RVS_PROFILE`, `RVS_ACCOUNT_REF`, a shell session, or a command option is shown next to its value. Each format's line shows its selected repository or mirror, the default mirror used automatically (see below), or `not selected`. With root `--json`, `rvs status` nests the targets under `targets`: `targets.artifacts_by_format` has one entry per format with its `target`, `type`, and `source` (`selected`, `default_mirror`, or `none`), and `targets.artifacts` keeps the earlier single-target shape, filled only when one target is selected for every selected format. `rvs art status --json` returns the same per-format entries under `formats`.

With a personal access token or organization automation token in `RVS_TOKEN`, or a CI workload in `RVS_WORKLOAD`, commands act for the one account that owns the token or workload, so a CI job needs no account selection. A saved or shell selection does not apply while either is set, and `RVS_ACCOUNT_REF`, if set, must name the same account.

`rvs art select` keeps one choice per format: pypi, npm, maven, and oci. Without `--format` it selects the target for every format the target has; a mirror has exactly one format. With `--format` or `-f` (repeated or comma-separated) it selects only those formats, and each must be enabled on the target. Formats the target lacks, or that you did not name, keep their current choice. The formats are recorded when you select, so select a repository again after it gains a format. `rvs pip` uses the pypi choice, `rvs npm` the npm choice, and so on. Running a wrapper never changes a selection.

When nothing is selected for pypi, npm, or maven, a personal account signed in with `rvs auth login` reads from its default Ravenstash-provided mirror of that format: Ravenstash creates these mirrors for every personal account. `rvs` prints the mirror it uses on standard error and saves nothing. This automatic default applies only to installs and other reads through the native wrappers. It never applies to publishing or deletion, to organization accounts, to commands authenticated with `RVS_TOKEN` or CI federation, to OCI content, or to commands that print addresses, setup templates, or tokens (`rvs art endpoint`, `rvs art native config`, `rvs art token mint`), which always use a selected or explicit target. A deleted mirror is not recreated; `rvs art mirror create --format FORMAT --select` adds it again.

Account resources are always displayed as `user:USERNAME` or `org:HANDLE` so they remain distinct from unprefixed namespace names. A bare account handle is also accepted as a selector.

Use `--account user:USERNAME`, `--account org:HANDLE`, or `--target TARGET` on an `rvs art` command when you want a different choice for only that command. A repository target can be name-based (`NAMESPACE/REPOSITORY`) or ID-based (`in/ar_...`).

## Repositories

| Command | What it does |
| --- | --- |
| `rvs art repo list` | Lists repositories and your access to each: Reader, Publisher, Maintainer, or Admin. |
| `rvs art repo create NAME --format FORMAT` | Creates a repository for one or more package formats. |
| `rvs art repo create NAME --format FORMAT --select` | Creates the repository and selects it for those formats. |
| `rvs art repo show TARGET` | Shows repository details. |

Supported formats are `pypi`, `npm`, `maven`, and `oci`. Container images and Helm charts are content types within OCI. Use commas or repeat `--format` to enable more than one format.

## Package sources

| Command | What it does |
| --- | --- |
| `rvs art repo upstream list REPOSITORY FORMAT` | Lists the package sources used by a repository, addressed by position. |

The repository's own packages are always checked first and have no stored position. Configured upstream positions are `1` through `4`, and gaps are retained.

## Private mirrors

| Command | What it does |
| --- | --- |
| `rvs art mirror list` | Lists private mirrors and their `rc_...` remote-cache permanent IDs. |
| `rvs art mirror create SOURCE` | Adds a Ravenstash-provided mirror, or reports the one the account already has. |
| `rvs art mirror create --format FORMAT` | Adds the default mirror for a package format. |
| `rvs art mirror show REMOTE_CACHE_ID` | Shows a private mirror through its owning remote-cache permanent ID. |
| `rvs art select mirror:SOURCE` | Chooses a Ravenstash-provided mirror for its format. |
| `rvs art select custom-mirror:NAME` | Chooses a custom mirror for its format. |

Add `--select` to `mirror create` to choose the mirror for its format at once. The earlier `rvs art mirror select SOURCE` is deprecated: it still works and prints the `rvs art select` command to use instead.

## Browser-only operations

Renaming or deleting a repository, changing a repository's package sources, changing a private mirror's package-age policy, deleting a private mirror, and deleting a whole package are managed in the Ravenstash web app only. `rvs` can list and show these resources, delete single package versions and OCI content, yank or deprecate versions, and change package tags. Restoring deleted content from the repository trash is also done in the web app.

## Packages

| Command | What it does |
| --- | --- |
| `rvs art package list` | Lists packages. |
| `rvs art package show PACKAGE` | Shows a package summary and its newest 50 versions. |
| `rvs art package show PACKAGE --limit N` | Shows the newest `N` (1–100) versions. |
| `rvs art package show PACKAGE --all-versions` | Shows every version. |
| `rvs art package show PACKAGE --version VERSION` | Shows one version with its files and their digests. |
| `rvs art package yank PACKAGE VERSION` | Yanks a PyPI version, optionally with `--reason`. |
| `rvs art package unyank PACKAGE VERSION` | Makes a yanked PyPI version selectable again. |
| `rvs art package deprecate PACKAGE VERSION --message TEXT` | Adds an npm deprecation warning. |
| `rvs art package undeprecate PACKAGE VERSION` | Clears an npm deprecation warning. |
| `rvs art package delete-version PACKAGE VERSION` | Moves one version to the repository trash. |
| `rvs art package tag list PACKAGE` | Lists the package's tags (npm dist-tags) as installs in the repository resolve them, with the source of each tag. |
| `rvs art package tag set PACKAGE TAG VERSION` | Creates one of the repository's own tags or moves it to `VERSION`. |
| `rvs art package tag delete PACKAGE TAG` | Deletes one of the repository's own tags at once; the version stays. |

Package commands act on the repository chosen with `rvs art select` unless you pass `--target NAMESPACE/REPOSITORY` (or `in/ar_...`). With `--format`, the repository selected for that format is used; without it, the pypi, npm, and maven formats selected with a repository must all use the same repository. `--format` is needed only when that repository has more than one of pypi, npm, and maven; yank and unyank always use pypi, and deprecate and undeprecate always use npm.

Versions are listed newest first. When more versions exist than are shown, `package show` says so on stderr. With root `--json`, `package show` prints one document with the `package` summary, the listed `versions`, and `versions_next_cursor`, which is null once every version is listed; `--version` prints one document with the version's metadata, its `file_count`, and every one of its `files`, each carrying a `digests` object keyed by algorithm (such as `sha256`, `sha512`, `md5`, or `blake2b_256`).

Yanking is a PyPI resolver control. npm deprecation is warning metadata and does not prevent installation. Maven has no corresponding lifecycle operation.

## Package tags

Package tags are npm's distribution tags, such as `latest`, `next`, or `beta`: `npm install PACKAGE@beta` installs the version the `beta` tag points at, and `npm install PACKAGE` installs the one `latest` points at. Only npm packages have tags; the `tag` commands refuse other formats.

`package show` prints the package's tags, and every version row shows the tags that point at it. A tag always resolves to a version that can be installed from the repository. While the version a tag is set to cannot be installed there (for example, it is in the trash or still being checked), `latest` falls back to the best installable version and other tags are hidden. `tag list` marks those tags as `fallback` or `hidden` and shows the version they are set to under `Stored`; they apply again as soon as that version is installable.

A repository stores and manages its own tags. When an upstream (an attached repository or a remote cache) supplies the package, or some of its versions, the tags that upstream defines apply to installs too. `tag list` and `package show` include them, also for a package the repository has no version of. In `tag list`, `Source` says where each tag's version comes from (`this repository`, `upstream repository`, or `remote cache`, with the upstream's position as `rvs art repo upstream list` shows it) and `Read-only` marks the tags an upstream defines; they have no stored version or revision. The repository's own `latest` that falls back to a version an upstream supplies is shown as `fallback` with that upstream as its source; it stays the repository's tag. With root `--json`, each item carries these fields as Ravenstash reports them.

A read-only tag can only be changed in its source: `tag set` and `tag delete` refuse it, and `tag set` also refuses a version that comes from an upstream, because a repository's tags point only at its own versions. A tag of the repository takes precedence over an upstream's tag of the same name; deleting it lets the upstream's tag apply.

`tag set` moves an existing tag. `tag list` shows each tag's revision; pass it as `--expect-revision N` to `tag set` or `tag delete` so the change applies only if nobody changed the tag since. Moving `latest` and deleting any tag ask for confirmation unless you pass `--yes`. `latest` cannot be deleted while the package has versions; move it instead. The exception is a package whose versions partly come from an upstream: there the repository's own `latest` can be deleted, and installs then resolve the upstream's `latest`. Changing tags needs publish access.

### Package tags and OCI tags

Package tags and OCI tags are different things. A package tag is a movable pointer to a release, and `tag set` moves it. An OCI tag names an image or chart manifest and never moves: `rvs art oci tag create` refuses a tag that already points at another manifest, so delete it first to repoint the name.

## Deleting content

Deleting a package version or an OCI manifest moves it to the repository trash. It stops being installable within seconds and disappears from listings. You can restore it in the web app until the trash retention period ends; then it is permanently deleted. Until then, the same version, file, or manifest digest cannot be published again (other versions can), and a publish of it is refused with a message that names the permanent-deletion date.

| Command | What it does |
| --- | --- |
| `rvs art package delete-version PACKAGE VERSION` | Moves one version to the trash. |
| `rvs art oci manifest delete PATH@sha256:DIGEST` | Moves a manifest, with its referrers, to the trash. Its tags stop resolving until it is restored. |
| `rvs art oci tag delete PATH:TAG` | Deletes a tag at once; tags are not trashed and the manifest stays. |
| `rvs npm unpublish PACKAGE@VERSION` | Moves one npm version to the trash. |
| `rvs npm unpublish PACKAGE --force` | Moves the package's only remaining version to the trash. |
| `rvs oras manifest delete REFERENCE` | Moves a manifest to the trash through ORAS. |

The `rvs art` commands ask for confirmation unless you pass `--yes`. `rvs oras manifest delete` keeps ORAS's own confirmation, which `--force` skips. `rvs npm unpublish` does not ask: npm has no confirmation prompt for unpublish and only requires `--force` to unpublish a whole package. A manifest that an image index in the same path references cannot be deleted alone; delete the index instead.

Deleting needs delete authority, which publish authority never includes. `rvs npm unpublish` and `rvs oras manifest delete` request it for their temporary credential; a token minted with `rvs art token mint` needs `--access admin`. npm sends the same whole-package request for `npm unpublish PACKAGE --force` and for unpublishing a package's last remaining version. It succeeds only while the package has exactly one version left, which it moves to the trash. With more versions it is refused with `405` ("Delete whole packages in the web app."): delete single versions with `npm unpublish PACKAGE@VERSION` or `rvs art package delete-version`, and whole packages in the web app.

## Listings and limits

Listings such as `repo list`, `mirror list`, `package list`, and `account list` read every page from Ravenstash. Commands that take `--limit` and `--cursor`, such as `rvs art oci list` and `rvs art evidence list`, return exactly one page and print the cursor for the next page; with root `--json` they return the page unchanged with its `next_cursor`.

`rvs art oci manifest list PATH` shows each manifest's newest tags and its total tag count. `rvs art oci tag list PATH --digest sha256:DIGEST` lists every tag that points at one manifest.

When Ravenstash asks `rvs` to slow down or is briefly unavailable, read commands wait for the time the server asks for (up to 30 seconds) and retry a limited number of times. Values `rvs` does not yet recognize, such as a new format, status, or account type, are shown as Ravenstash reports them.

## Plan usage and limits

`rvs art usage` shows the selected account's artifact reads this period, against the monthly allowance when the plan has one and whether that allowance is a hard limit, the date reads reset (UTC), and the total storage used. Sizes use decimal units: 1 GB is 1,000,000,000 bytes. When Ravenstash reports it, the total is also split into private packages and images and remote cache. Where the plan counts the remote cache toward storage, the total is shown against the storage limit. Where it does not, the private packages and images line shows the storage the limit measures against that limit, and the remote cache line says it is not counted. When a limit is reached, the output names it and adds the link to the account's billing settings. Personal accounts and organization owners and administrators can read usage; other organization members get an error. Use `--account` for another account and `--profile/-p` for another profile. With root `--json`, `rvs --json art usage` returns the summary as Ravenstash reports it under `values`, with `account`, `storage` (`used_bytes` and `limit_reached`, which cover what counts toward the limit, `limit_bytes`, and, from servers that report them, `private_bytes`, `remote_cache_bytes`, and `remote_cache_counted`; the total shown in text is `private_bytes` plus `remote_cache_bytes`), `artifact_reads` (`available`, `used`, `allowance`, `hard_limit`, `limit_reached`, `period_start_at`, `reset_at`), and `billing_url`. A limit or allowance is null when the plan has none; `artifact_reads.available` is false when the read count cannot be reported right now.

When the account's plan refuses a command, for example because the monthly read allowance is used, storage is full, or a feature is not included, `rvs` prints Ravenstash's explanation followed by the error code, as in `Error: This account has used its monthly artifact read allowance. ... (ArtifactReadLimitExceeded)`. With root `--json`, every API error on standard error also carries `http_status`, `code`, and `details` (such as `capability`, `reason`, `reset_at`, `limit_bytes`, and `billing_url`).

## Dependency audit

| Command | What it does |
| --- | --- |
| `rvs art audit` | Audits the npm and PyPI dependencies of the project in the current folder. |
| `rvs art audit PATH ...` | Audits the projects in the named folders; a file is read as a lockfile. |
| `rvs art audit --recursive` | Also audits the lockfiles in subfolders. |
| `rvs art audit --sbom FILE` | Audits the npm and PyPI components of a CycloneDX JSON SBOM. |
| `rvs art audit --fail-on high` | Exits 1 only for findings rated high or critical. |

`rvs art audit` reads the exact versions a project uses and asks Ravenstash, for each version, which source of the target serves it, which known advisories and malware reports apply to it, and the repository's decision. Only package names, versions, and whether each one is a direct dependency leave your machine; lockfile addresses, index URLs, and credentials are never sent. The audit never resolves a version range and never runs package code.

Each format is audited against the repository or mirror selected for it with `rvs art select`. `--target` with a repository uses it for every format. A mirror has one format, so `--target` with a mirror applies to that format and the other formats keep their selections. Unlike the native wrappers, `rvs art audit` never falls back to a default mirror: a format without a selection is reported as an error naming `rvs art select` and the repositories with that format. A mirror is a valid target; mirrors apply no repository policy, so their findings are informational unless the mirror withholds a version, for example a cache block or known malware, which is reported as blocked. Mirror findings still count toward `--fail-on`. Use `--account` and `--profile/-p` as on other `rvs art` commands.

In each folder, `rvs` reads, in this order:

- **npm:** `npm-shrinkwrap.json` or `package-lock.json` (lockfile versions 2 and 3; version 1 must be regenerated with npm 7 or later), `pnpm-lock.yaml` (lockfile versions 6 and 9), or `yarn.lock` (Yarn 1 and Yarn Berry). Without a lockfile it reads `node_modules`: npm's `node_modules/.package-lock.json`, otherwise each installed `package.json`. A pnpm `node_modules` is read through its lockfile, and a Yarn Plug'n'Play project only through `yarn.lock`. A `package-lock.json` beside a `pnpm-lock.yaml` or `yarn.lock` is ambiguous: name the lockfile the project uses with `--lockfile PATH`.
- **PyPI:** `uv.lock`, `poetry.lock`, or `pylock.toml`; then `requirements.txt`, whose `==` pins are audited (other requirements are listed as not audited, a line that is not a readable requirement is named by its line number and never printed, `-r` includes are followed, and `-c` constraint files and index options are ignored). Without either it reads the installed environment named by `--python` (`--python` is ignored, with a note, when a lockfile is audited; add `--env`) (a virtual environment folder or an interpreter), the active `VIRTUAL_ENV` for a Python project, or `.venv` in the folder, from the packages' `*.dist-info` and `*.egg-info` metadata. `rvs` never uses a system Python on its own; an interpreter named with `--python` outside a virtual environment is run once with `-I -S` only to print where its packages are installed.

`--lockfile PATH` (repeatable) reads that file instead of discovering its format; other files ending in `.txt` or `.in` are read as pip requirements files, and a file of any other name stops the run with exit 2. `--env` reads the installed packages even when a lockfile exists; the active `VIRTUAL_ENV` is read only for a Python project or with `--format pypi`. `--format npm` or `--format pypi` limits the run. `--recursive` also reads lockfiles in subfolders and skips `node_modules`, virtual environments, hidden folders such as `.git`, and similar folders. A folder with nothing to audit exits 2 and names the lockfiles found in its subfolders. A subfolder's `requirements.txt` without `==` pins is listed as not audited.

An npm alias is audited under the real package name, and npm names keep their case. Workspace members are skipped. Dependencies from Git, a URL, a local path, or an editable install are listed as not from a registry and not sent. `--omit dev` (and `--omit optional`) leaves out the dependencies a lockfile marks as development (or optional) dependencies, as `npm audit --omit=dev` does; a dependency npm marks `devOptional` is left out only with both. Each name and version is sent once. A CycloneDX SBOM (`--sbom`) replaces folder discovery; its components of other types, such as Maven, and of a format `--format` leaves out are counted as not audited and never fail the run; an SBOM without npm or PyPI components exits 2.

Standard error shows one line per format with the input, the target, and the package count. Standard output groups findings by format and package with the version, the source that serves it, the severity, the advisory IDs (marked `KEV` when listed as known exploited), the fixed versions, and the decision. Findings that an allow rule or release of the repository accepted are marked `allowed` and never fail the run; a version that the repository policy lets install still fails the run on its other findings. Each format's summary counts the packages the target does not serve, the packages not from a registry, those not checked yet or not checked by the account's plan, and the packages that come from custom sources, to which public advisories are not applied. `rvs` warns when most packages of a format are not served by its target, which usually means the target is not the one the project installs from, and when the advisory data is more than 24 hours old. With root `--json`, `rvs --json art audit` prints one result per format under `values.results`, with the target, the advisory revision and sync time, every package as Ravenstash reports it with its `dev` and `optional` flags, the packages not sent, and a summary; `values.exit_code` repeats the exit status.

The exit status follows `npm audit` and `pip-audit`: 0 when no finding fails the run, 1 when a finding that is not allowed does, and 2 when at least one format could not be audited, including when sign-in, `--account`, or `--target` stops the audit before it runs; 2 takes precedence over 1. A request that Ravenstash answers as busy or briefly unavailable is sent again up to twice. Without `--fail-on`, every finding that is not allowed fails the run. `--fail-on critical`, `high`, `moderate`, or `low` sets the lowest severity that fails it (a `medium` or unrated finding counts as `moderate`), `--fail-on blocked` fails only on versions the repository blocks, and `--fail-on none` only reports.

## Package-tool commands

`rvs` can run these tools with temporary Ravenstash access:

```bash
rvs pip PIP_ARGUMENTS...
rvs uv UV_ARGUMENTS...
rvs twine TWINE_ARGUMENTS...
rvs python -m build BUILD_ARGUMENTS...
rvs npm NPM_ARGUMENTS...
rvs pnpm PNPM_ARGUMENTS...
rvs mvn MAVEN_ARGUMENTS...
rvs docker DOCKER_ARGUMENTS...
rvs helm HELM_ARGUMENTS...
rvs oras ORAS_ARGUMENTS...
```

The commands accept `--rvs-profile`, `--rvs-account`, and `--rvs-target` where applicable. Advanced integrations may pass a typed `--rvs-account-ref`. Publishing commands also accept `--rvs-yes` for protected automation.

Each run gets its own native credential, which `rvs` passes to the tool through its environment and temporary files, never through project files. The tool never receives the credential `rvs` itself signs in with: `RVS_TOKEN`, `RVS_OIDC_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, and `ACTIONS_ID_TOKEN_REQUEST_URL` are removed from its environment, so install scripts, tests, and `npm exec` cannot sign in to Ravenstash through `rvs`. This protects only the wrapped tool: other steps of the same CI job run outside `rvs`, and in GitHub Actions any step of a job with `id-token: write` can request an OIDC token. The workload's trust rules and access ceiling are the boundary; give publishing rights only to a job that runs no project or dependency code. `npm publish --provenance` and `pnpm publish --provenance` are therefore not supported through `rvs`: they need the GitHub token-request variables, and Ravenstash npm repositories accept one package file per publish, without a provenance bundle. It lasts four hours, except for commands that run code: `rvs uv run`, `rvs uv tool run`, `rvs npm exec` (or `npm x`), `rvs npm init PACKAGE` (or `npm create`), `rvs pnpm dlx`, `rvs pnpm create`, `rvs pnpm exec`, and the script commands `run`, `test`, `start`, `restart`, and `stop` of `rvs npm` and `rvs pnpm` get a 15-minute credential. The program they start, such as tests, a script, or a downloaded tool, keeps the credential in its environment for the whole run. A run that lasts longer than 15 minutes and then tries to download again, for example a test that installs a package, gets a 401 from Ravenstash. The first download must also finish within those 15 minutes, so for a large environment run the install first (`rvs uv sync`, `rvs npm ci`) and then the command. Install-time scripts, such as npm lifecycle scripts and Python source builds, also see the read credential while an install runs; any code a package tool runs during an install has the access that install has.

Each wrapper uses the target selected for its format: pypi for `pip`, `uv`, `twine`, and `python`; npm for `npm` and `pnpm`; maven for `mvn`; and oci for `docker`, `helm`, and `oras`. Without a selection, reads by a personal account signed in with `rvs auth login` use the default mirror of the format, as described under [Accounts and the current repository](#accounts-and-the-current-repository). Container images and Helm charts have no mirror, so `rvs docker`, `rvs helm`, and `rvs oras` always need a private repository with the oci format.

These are native-tool passthroughs rather than a second package-management API. For example, use `rvs pip install PACKAGE`, `rvs twine upload dist/*`, `rvs npm publish`, or `rvs mvn deploy`. Publishing commands ask for confirmation unless `--rvs-yes` is supplied.

Each wrapper runs the `rvs`-managed runtime when one is selected for pip, Python, or npm, and otherwise the first tool of that name in an absolute `PATH` directory. As in PowerShell, `rvs` never runs a tool from the current directory, also on Windows, where `cmd.exe` looks there first, and it skips empty and relative `PATH` entries. `rvs update` finds `brew`, `winget`, and `nix` the same way.

Package tools such as pip and Maven often hide the reason Ravenstash gives for a refusal. When a wrapped tool exits with an error, `rvs` therefore reads the usage of the account that owns the target once, with a 2.5-second timeout, and prints one line on standard error if a plan limit explains the failure: the read allowance for any command, and the storage limit for publishing commands. The line says when reads resume and gives the billing link. Nothing is printed when no limit is reached or usage cannot be read in time, for example offline, with an expired session, or as an organization member who cannot read usage. The check runs in CI as well as in a terminal, and the tool's exit status is always kept. `rvs docker`, `rvs helm`, and `rvs oras` show the registry's own message instead.

The tool runs in the same terminal job as `rvs`, and `rvs` waits for it. In a terminal, Ctrl-C, Ctrl-\\, and a hangup reach the tool once, from the terminal, and the tool decides how to stop. Without a terminal, as in CI, a container, or a background job, `rvs` forwards SIGINT, SIGQUIT, and SIGHUP to the tool. It always forwards SIGTERM, SIGUSR1, and SIGUSR2, and a signal that the caller ignores, for example SIGHUP under `nohup`, stays ignored for the tool. The tool's exit status is kept. When the tool dies from a signal, `rvs` dies from the same signal, so a shell reports the same status and Ctrl-C stops a shell loop; a signal that writes a core file, such as SIGSEGV, gives exit status 128 plus the signal number instead. As PID 1 in a container, `rvs` forwards `docker stop` to the tool and reaps orphaned processes. Tools receive the environment of `rvs` without `RVS_TOKEN`, and in the Debian package and portable Linux archives with the caller's `LD_LIBRARY_PATH`.

A `--help` after the tool's first argument is the tool's: `rvs uv run pytest --help` shows pytest's help, and `rvs uv --help` shows the wrapper's. A `--` separator after the tool's arguments reaches the tool where you put it, and `rvs` reads its own `--rvs-*` options only before it. Everything after it is passed unchanged, so `rvs uv run pytest -- -k foo` passes `-- -k foo` to pytest as `uv run` does. A `--` right after the wrapper's options, as in `rvs uv --rvs-target NAME -- pip install x`, only ends them. For example, `rvs npm exec -- eslint --fix` runs `npm exec --registry ADDRESS -- eslint --fix`, so `--fix` goes to eslint, not npm.

`rvs pip` runs the first `pip` on `PATH`. To install into a particular environment, name its interpreter with `--rvs-python`: `rvs pip --rvs-python .venv/bin/python install requests` runs `.venv/bin/python -m pip install requests`. The value is a path, relative to the current directory, or a command such as `python3` that `rvs` looks up on `PATH` as a shell would. It only chooses which pip runs; the target, credential, and source warnings are the same as without it, and the warnings read the pip configuration file of that interpreter's environment (`pip.conf`, or `pip.ini` on Windows) instead of the active virtual environment's. On Windows a path without `.exe` also works.

`rvs python` runs only `python -m build` (pypa/build). Its arguments are passed unchanged; the build requirements that pip, or uv with `--installer uv`, installs come from the selected repository with read-only access. `rvs` uses the active virtual environment's Python when one is set. `--no-isolation` installs nothing, so it runs without a selected repository. Other Python commands are refused because `rvs` does not pass access to arbitrary Python code.

`rvs npm dist-tag ls` reads tags from the repository's install address with read-only access. `rvs npm dist-tag add` and `rvs npm dist-tag rm` change them through the publish address with publish access, so there is no `--registry` to pass. Pointing `latest` at another version (including `dist-tag add PACKAGE@VERSION` without a tag, which npm treats as `latest`, and `dist-tag add PACKAGE` without a version, which npm sends as `*`) and removing any tag ask for confirmation unless `--rvs-yes` is supplied. A run that cannot answer, such as CI, stops without the change unless it passes `--rvs-yes`. Tags that an upstream defines are read-only: `dist-tag rm` of such a tag and `dist-tag add` of a version that comes from an upstream are refused with `409` and a message that says so.

`rvs npm audit` and `rvs npm audit fix` ask the same audit service as `rvs art audit`, through npm's own audit request, and use the wrapper's target: the npm selection or, for a personal account signed in with `rvs auth login`, the default npm mirror. `rvs art audit` instead always needs a selection or `--target`. npm's report leaves out findings the repository allows and versions that could not be checked; `rvs art audit` shows both. `npm audit signatures` is not supported through Ravenstash.

`rvs pnpm` treats pnpm's commands like their npm equivalents, including `pnpm -r publish` and `--filter` before the command. pnpm 9 and 10 read `npm_config_*` settings and pass `publish`, `dist-tag`, `deprecate`, and `unpublish` to the npm CLI, while pnpm 11 and later read `pnpm_config_*` settings and implement those commands themselves, so `rvs` sets the registry and credential in both forms and adds the credential to a temporary copy of your npm user config file. These settings take precedence over a project `.npmrc` and `pnpm-workspace.yaml`, so `rvs pnpm` adds no `--registry` argument that could land among the arguments `pnpm run` or `pnpm exec` pass on. A `--registry` you pass is removed, as with `rvs npm`. pnpm 11 and later always move `latest` with `dist-tag add PACKAGE@VERSION` unless the command names another tag, so `rvs` asks before it even with `--tag`. pnpm 11 and later also skip versions published less than a day ago when resolving a range (their `minimumReleaseAge` setting), so a version you just published installs by exact version or after setting `minimumReleaseAge`. When `package.json` pins another pnpm version in `packageManager`, pnpm downloads that version from the selected repository, which works only when the repository has an npm upstream that provides pnpm; `rvs` warns before running.

Yarn, Bun, Gradle, and sbt can use Ravenstash package addresses, but there are no `rvs yarn`, `rvs bun`, `rvs gradle`, or `rvs sbt` commands.

Use `rvs art reference --format oci` to print the readable repository-qualified Ravenstash address for an image or chart. ORAS does not take a Ravenstash content-type or format flag; the manifest determines the content type.

## Git hosting

`rvs code` works with Ravenstash Git repositories using `gh`'s nouns, verbs, options, and `--json` field names. Cloning, fetching, and pushing stay plain `git`; [Git over HTTPS, SSH keys, and GPG keys](#git-over-https-ssh-keys-and-gpg-keys) covers signing in. Git hosting is in private beta: for an account without access, commands stop with `CodeBetaAccessRequired`, the server's message, and a link to request access.

People are named by their handle, and `@me` names you.

### Choosing the Git repository

`-R`/`--repo` (or the `REPOSITORY` argument) takes `NAMESPACE/REPO`, a stable `in/cr_...` (internal) or `gn/cr_...` (global) reference, or a clone URL on a Ravenstash Git host, with or without `.git`: `https://git.rvsta.sh/NAMESPACE/REPO`, `git@git.rvsta.sh:NAMESPACE/REPO`, or the same on `git.ravenstash.com`. Without one, the command uses the current checkout's remote on a Ravenstash Git host, read from the remote's configured URL (before any `insteadOf` rewrite): `origin`, else the only one. With several and no `origin`, it asks in a terminal and otherwise stops with `AmbiguousRepository` (exit status 2).

`NAMESPACE/REPO` is looked up in the account chosen with `--account`, `rvs account switch`, or `RVS_ACCOUNT_REF`, and otherwise in every account you belong to. When several match, the error lists each one's stable address; pass one of them. A Git repository's former name keeps working after a rename, with a note naming the new one. A stable reference to another account's Git repository works too and says so on standard error.

Every command that takes `-R` also takes `--account` and `--profile NAME`, which picks another `rvs` profile for one command (no short form: `gh` uses `-p` for other options).

The Git hosts are read from the server when you sign in and on every refresh; before that, `rvs` uses `git.rvsta.sh` and `git.ravenstash.com`.

### Clone URLs and `git_protocol`

`repo clone`, and the clone lines that `repo view` and `repo create` print, use HTTPS unless `rvs code config set git_protocol ssh` was run. `--https` or `--ssh` on the command wins over the setting; passing both is an error. The setting is one value for every profile, kept as `git_protocol` in `~/.rvs/config.toml`. Over HTTPS, when Git is not set up to sign in to the Git host with `rvs`, `repo clone` says so and still runs `git`, since public Git repositories clone without signing in.

### Confirmations

`repo delete`, `repo rename`, and `repo archive` ask you to type the Git repository's `NAMESPACE/REPO` in a terminal. `repo unarchive`, `label delete`, `release delete`, `release delete-asset`, `webhook delete`, and `--delete-last` of `issue comment` and `pr comment` ask yes or no. Without a terminal, or with root `--json`, they need `--yes`; without it they stop with `ConfirmationRequired` and exit status 1, as `gh` does, and change nothing.

### Output and exit status

Listing and view commands take `--json FIELDS`, a comma-separated list of `gh`'s field names, such as `--json name,url,isPrivate`. A bare `--json` lists the fields; an unknown field is refused. Root `rvs --json` prints whole objects. Usage errors share their wording, such as `Invalid value "VALUE" for --OPTION: use ...`, `Pass either --A or --B, not both.`, and `Without a terminal, pass ...`. Errors print `Error:` with a hint on standard error, or with root `--json` one object: `{"level": "error", "message", "code"}`, plus `hint` when there is one, and `http_status` and `details` for answers from the server. Usage errors have the code `UsageInvalid`; for one that the command line itself causes, such as an unknown option or a missing argument, the message ends with the next step, such as ``Run `rvs code repo view --help` for usage.``

| Status | Meaning |
| --- | --- |
| 0 | Success. A group without a command, such as `rvs code repo`, prints its help, as `gh` does. |
| 1 | The command failed, including server refusals, a failed import, `ImportStillRunning` after `--wait` timed out, and `ConfirmationRequired`: a confirmation without a terminal and without `--yes`. |
| 2 | Usage error (`UsageInvalid`): an unknown option or field, an invalid value, conflicting options, a bare `--json`, or missing input without a terminal; and `AmbiguousRepository`. |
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
| `rvs code repo create [NAMESPACE/]NAME` | Creates a Git repository. `-d`, `--add-readme`, `-g TEMPLATE`, and `-l LICENSE` fill it; `--clone` clones it; `--source PATH [--remote NAME] [--push]` adds it as a remote of a local checkout and pushes. Without a namespace, it goes to your account's default namespace. |
| `rvs code repo create NAME --import-from URL` | Imports an HTTPS Git URL once. `--source-username` and `--source-token-stdin` give the source's credentials; `--wait [--timeout 30m]` waits for the import and shows its phase. |
| `rvs code repo list [NAMESPACE]` | Lists Git repositories. Filters: `--archived`, `--no-archived`, `--deleted` (still restorable), `--fork`, `--source`, `--visibility`, `--topic`, and `-L` (default 30). |
| `rvs code repo view [REPOSITORY]` | Shows details, the clone URL, and the README (`-b BRANCH` for another branch). `--web` prints the web address and opens it. |
| `rvs code repo clone REPOSITORY [DIRECTORY] [-- GIT_FLAGS]` | Runs `git clone`. A fork's parent becomes the `upstream` remote (`-u NAME` for another name). `--stable` clones by the stable `in/cr_...` path, which survives renames. |
| `rvs code repo edit [REPOSITORY]` | Changes `--description`, `--homepage`, `--default-branch`, `--add-topic`, `--remove-topic`, and the allowed merge methods: `--enable-merge-commit`, `--enable-squash-merge`, `--enable-rebase-merge`, and `--enable-fast-forward` (add `=false` to forbid one). |
| `rvs code repo rename NEW-NAME` | Renames the Git repository and updates the checkout's remote that named it. |
| `rvs code repo archive [REPOSITORY]` | Makes the Git repository read-only. `rvs code repo unarchive` reverses it. |
| `rvs code repo delete [REPOSITORY]` | Deletes the Git repository. It stays restorable for a while: `rvs code repo restore in/cr_...` (`--name NAME` when the name is taken). `restore NAMESPACE/REPO` works too; when several deleted Git repositories had that name, it lists their stable paths and stops with `AmbiguousRepository` (exit status 2). |
| `rvs code repo fork [REPOSITORY]` | Forks into your default namespace (`--namespace NS`, `--fork-name NAME`). `--clone` clones the fork once copied; `--remote` adds it to the current checkout as `origin` and renames the old `origin` to `upstream` (`--remote-name` for another name). |
| `rvs code repo sync [FORK]` | Fast-forwards the fork's branch (`-b BRANCH`, default branch otherwise) to its parent's on the server. `--force` discards the fork's own commits. |
| `rvs code repo deploy-key list` | Lists the deploy keys. `add KEY-FILE [-t TITLE] [-w]` adds one (`-` reads the key from stdin; `-w` lets it push); `delete KEY-ID` removes one. |
| `rvs code repo gitignore list`, `rvs code repo license list` | Lists the templates `repo create` takes. |

### Pull requests (`rvs code pr`)

`rvs code pr` follows `gh pr`: the same verbs, flags, messages, and `--json` field names wherever Ravenstash Code has the feature.

| Command | What it does |
| --- | --- |
| `rvs code pr create` | Opens a pull request from the current branch, which must already be pushed. |
| `rvs code pr list` | Lists pull requests, newest first: `-s open\|closed\|merged\|all`, `-B`, `-H`, `-A`, `-l`, `-d`, `-L`. |
| `rvs code pr view [PR]` | Shows a pull request; `--comments` adds the conversation, `--web` opens it. |
| `rvs code pr status` | Shows the current branch's pull request, yours, and those awaiting your review. |
| `rvs code pr checkout PR` | Fetches the head and checks it out on a local branch that tracks it. |
| `rvs code pr diff [PR]` | Prints the changes; `--name-only`, `--patch`, `--color always\|never\|auto`. |
| `rvs code pr review [PR]` | `--approve`, `--request-changes`, or `--comment`, with `-b/-F`. |
| `rvs code pr merge [PR]` | `--merge`, `--squash`, or `--rebase`; `--auto`, `--disable-auto`, `--delete-branch`, `--admin --reason`. |
| `rvs code pr checks [PR]` | Shows the commit statuses of the head: exit 1 when one fails, 8 when one is pending. |
| `rvs code pr close PR` / `reopen PR` | Closes or reopens it, with an optional `-c` comment. |
| `rvs code pr ready [PR]` | Marks a draft ready for review; `--undo` makes it a draft again. |
| `rvs code pr comment [PR]` | Adds a comment with `--body`, `--body-file`, or `--editor`; `--edit-last` edits your last comment and `--delete-last` deletes it. |
| `rvs code pr edit [PR]` | Changes the title, body, base, labels, assignees, reviewers, or milestone. |
| `rvs code pr update-branch [PR]` | Merges the base into the head, or rebases the head with `--rebase`. |
| `rvs code pr revert PR` | Opens a pull request that reverts a merged one. |
| `rvs code pr lock PR` / `unlock PR` | Locks or unlocks the conversation; `-r off_topic\|resolved\|spam\|too_heated`. |

`PR` is a number (`7` or `#7`), the pull request's web address, or its head branch. Without one, a command acts on the current branch's pull request: an open one first, otherwise the newest. In a fork's checkout, the pull request from the current branch into the parent is found too.

`rvs code pr create` never pushes. It stops with exit 1 and the exact command, such as `git push -u origin HEAD`, when the current branch is not on a Ravenstash remote or that remote lacks commits of the branch. `-H/--head` names a pushed branch without a checkout: `BRANCH`, `NAMESPACE:BRANCH` for your fork in that namespace, or `NAMESPACE/REPO:BRANCH`. In a fork's checkout without `-R`, the pull request goes to the parent, with a note. `--fill`, `--fill-first`, and `--fill-verbose` take the title and body from the commits since the base; `-T/--template` starts from a pull request template of the repository; `-l`, `-a`, `-r`, and `-m` set labels, assignees (`@me` for yourself), reviewers, and the milestone; `-d` opens a draft; `--no-maintainer-edit` keeps the base's writers from pushing to a fork's head; `--dry-run` prints the request without sending it. Without a terminal, give `--title` and `--body` (or a fill flag). In a terminal, `rvs` asks for the title, opens your editor for the body (with the default template), and asks before submitting.

`rvs code pr merge` needs `--merge`, `--squash`, or `--rebase` without a terminal; in a terminal it offers the methods the repository allows and asks before merging. `--match-head-commit SHA` refuses the merge if the head moved; an abbreviated ID is expanded locally or against the head. `--admin` merges without meeting the branch rules, for people allowed to bypass them, and needs `--reason` of 10 to 500 characters, shown in the timeline. When the rules are not met, the error lists what is missing. `--delete-branch` deletes the head branch on the server and the local branch when it has no other commits, switching to the base first when the branch is checked out. `--auto` merges once the requirements are met; `--disable-auto` turns that off.

`rvs code pr checkout` fetches from the checkout's remote for the head repository: the base's remote, a fork's remote, or a readable fork's clone address. When the head branch was deleted or cannot be read, it fetches `refs/pull/NUMBER/head` from the base. A failing `git` command ends `rvs` with git's exit status. `-b/--branch` names the local branch, `--detach` checks out without one, `--force` resets an existing branch, and `--recurse-submodules` updates submodules. `rvs code pr diff` uses local commits when the checkout has them, otherwise the pull request's files; `--patch` needs the commits locally.

Root `--json` prints whole objects; `--json FIELDS` prints the named fields with `gh`'s names, and `--json` alone lists them. `list` and `status` take the pull request fields: `activeLockReason`, `assignees`, `author`, `autoMergeRequest`, `baseRefName`, `baseRefOid`, `body`, `closed`, `closedAt`, `createdAt`, `headRefName`, `headRefOid`, `headRepository`, `headRepositoryOwner`, `isCrossRepository`, `isDraft`, `labels`, `locked`, `maintainerCanModify`, `mergeCommit`, `mergeable`, `mergedAt`, `mergedBy`, `milestone`, `number`, `reviewDecision`, `reviewRequests`, `state`, `title`, `updatedAt`, and `url`. Fields that a listing does not carry make `rvs` read each pull request. `view` adds `additions`, `changedFiles`, `comments`, `commits`, `deletions`, `files`, `latestReviews`, `mergeStateStatus`, `reviews`, and `statusCheckRollup`, read only when asked for. `checks --json` takes `bucket`, `description`, `isRequired`, `link`, `name`, `startedAt`, and `state`, and exits 0.

Compared with `gh pr`: there are no projects (`--project`), team reviewers, `pr list --assignee`, `--search`, or `--app`, no `pr close --delete-branch`, and no `--web` for `create`, `list`, `diff`, or `checks`. `pr status` shows at most 25 pull requests per section. `--admin` needs `--reason`. `checks` reports commit statuses, so `--json` has no `completedAt`, `event`, or `workflow`. Sign-in errors exit 1, not 4.

### Issues (`rvs code issue`)

| Command | What it does |
| --- | --- |
| `rvs code issue create` | Creates an issue: `--title`, `--body` or `--body-file`, `--label`, `--assignee`, `--milestone` (by title), `--template`, `--web`. |
| `rvs code issue list` | Lists issues: `--state open\|closed\|all`, `--label` (every label given must match), `--assignee`, `--author`, `--mention`, `--milestone` (number or title), `--no-milestone`, `--limit` (30), `--web`, `--json`. |
| `rvs code issue view NUMBER\|URL` | Shows an issue; `--comments` adds its comments, `--web` opens it. |
| `rvs code issue comment NUMBER\|URL` | Adds a comment with `--body`, `--body-file`, or `--editor`; `--edit-last` edits your last comment and `--delete-last` deletes it. |
| `rvs code issue close NUMBER\|URL` | Closes an issue; `--comment` adds a closing comment, `--reason completed\|"not planned"`. |
| `rvs code issue reopen NUMBER\|URL` | Reopens an issue; `--comment` adds a comment. |
| `rvs code issue edit NUMBER\|URL...` | Changes `--title` and `--body` (one issue), `--add-label`, `--remove-label`, `--add-assignee`, `--remove-assignee`, `--milestone`, and `--remove-milestone`. |
| `rvs code issue lock NUMBER\|URL` | Locks the conversation; `--reason off_topic\|resolved\|spam\|too_heated`. |
| `rvs code issue unlock NUMBER\|URL` | Unlocks the conversation. |
| `rvs code issue status` | Lists the open issues assigned to you, mentioning you, and opened by you. |

In a terminal, `issue create` asks for what `--title` and `--body` leave out: the title, and the body in your editor, starting from the Git repository's issue template (with several templates, it asks which one to use). Without a terminal, pass `--title` and `--body` or `--body-file`. Issue forms are filled in on the web: `rvs code issue create --web --template NAME`. An issue URL selects its Git repository without `-R`. A pull request's number is not an issue's number: use `rvs code pr` for pull requests. Ravenstash Code has no issue deletion, pinning, transfer, or projects, so `issue delete`, `pin`, `unpin`, `transfer`, `develop`, and the project flags of `gh` are not available; neither are `issue list --search` and `--app`.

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
| `rvs code release download [TAG]` | Downloads a release's files: `--pattern` (glob, repeatable), `--dir`, `--output` (`-` for standard output), `--clobber`, `--skip-existing`. Without a tag, it uses the latest release and needs `--pattern`. |
| `rvs code release delete-asset TAG NAME` | Deletes one file of a release. |

In a terminal, `release create` without a tag asks for the tag, a title, and the notes: your own, generated notes as a starting point, or none. A release with files is created as a draft and published once every file is uploaded; when an upload fails, it stays a draft and `rvs` prints the commands that finish it. A tag that does not exist yet is created from `--target` when the release is published.

Uploads send each file's size and SHA-256 to Ravenstash first. The bytes then go straight to the storage service at a short-lived signed address, with only the headers that address names and no Ravenstash credential. Ravenstash checks a large file before it can be downloaded; `rvs` waits up to ten minutes for the check, and a file that is still being checked cannot be replaced or deleted until the check ends. Downloads ask Ravenstash for a signed address for each file, fetch it without the Ravenstash credential, and check the SHA-256 before the file gets its final name. `rvs` never prints signed addresses. When another change to a release comes first, the command stops and asks you to run it again.

`--json` fields of a release: `assets`, `author`, `body`, `createdAt`, `id`, `isDraft`, `isLatest`, `isPrerelease`, `name`, `publishedAt`, `tagName`, `targetCommitish`, and `url`. Each file in `assets` has `contentType`, `createdAt`, `digest` (`sha256:...`), `downloadCount`, `id`, `label`, `name`, `size`, `state`, `updatedAt`, and `url`. Not available from `gh release`: `--verify-tag`, `--notes-from-tag`, `--discussion-category`, `delete --cleanup-tag`, `download --archive`, and the `tarballUrl`, `zipballUrl`, `uploadUrl`, and `apiUrl` fields.

### Commit statuses (`rvs code status`)

| Command | What it does |
| --- | --- |
| `rvs code status set SHA --state STATE --context NAME` | Sets the status of one context on a commit, for CI that runs outside Ravenstash. |
| `rvs code status list REF` | Lists the newest status of each context on a branch, tag, or commit, with the combined state. |

`--state/-s` is `pending`, `success`, `failure`, or `error`; `--target-url/-u` links to the details and `--description/-d` adds a short text. `SHA` is a full commit ID, or a ref such as `HEAD` that git resolves in the current checkout. `list` expands `HEAD` and abbreviated IDs the same way and passes branch and tag names through. Root `--json` and `--json FIELDS` print `context`, `createdAt`, `creator`, `description`, `isRequired`, `state`, and `targetUrl`. `isRequired` (`REQUIRED` in the table) marks a context that a branch rule requires; `list` shows a required context even before it has a status.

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

Events are comma-separated or repeated: `push`, `create`, `delete`, `pull_request`, `pull_request_review`, `pull_request_review_comment`, `issue_comment`, `issues`, `status`, `bird`, `milestone`, `release`, `fork`, `deploy_key`, or `*` for all of them. The payload URL must be a public `https` address.

`rvs` never takes a webhook secret from an argument or an environment variable. By default, Ravenstash generates the secret, and `create` and `edit --rotate-secret` print it once (`secret` in JSON); copy it then, because Ravenstash does not show it again. `--secret-stdin` reads your own secret from standard input, or from a hidden prompt in a terminal.

`--json` fields of a webhook: `active`, `consecutiveFailures`, `createdAt`, `disabledReason`, `events`, `id`, `lastDeliveryAt`, `lastOutcome`, `payloadVersion`, `secretSet`, `updatedAt`, `url`, and `urlHost`; `create` and `edit` add `secret`. Fields of a delivery: `action`, `attempts`, `createdAt`, `deliveredAt`, `durationMs`, `errorClass`, `event`, `id`, `kind`, `nextAttemptAt`, `redeliveryOf`, `responseStatus`, and `status`.

### Web addresses (`rvs code browse`)

| Command | What it does |
| --- | --- |
| `rvs code browse [PATH[:LINE] \| COMMIT-SHA]` | Prints the web address of the Git repository, a file or folder (`-b BRANCH`), a line, or a commit (`-c [SHA]`, default the checkout's last commit). Opens it in the browser only when stdin is a terminal and `-n` is absent. |

`--web` options print and open web addresses the same way. They stop with `InvalidResponse` when the server sends no web address, since the address is all they print; other commands leave a missing address out.

### Settings (`rvs code config`)

| Command | What it does |
| --- | --- |
| `rvs code config get\|set\|list` | Reads or sets `git_protocol` (`https` or `ssh`). |

The setting is described in [Clone URLs and `git_protocol`](#clone-urls-and-git_protocol).

## Git over HTTPS, SSH keys, and GPG keys

Ravenstash Code Git repositories are cloned, fetched, and pushed with plain `git`. Over HTTPS, git gets a short-lived Git token from `rvs` for each Git repository; over SSH, it uses an SSH key added with `rvs ssh-key add`. Signed commits and tags verify with an SSH key added for signing or a GPG key added with `rvs gpg-key add`.

### `rvs auth setup-git`

| Command | What it does |
| --- | --- |
| `rvs auth setup-git` | Configures git to ask `rvs` for Git tokens for every Git host of the profile. |
| `rvs auth setup-git --host HOST` | Configures only that Git host; repeat the option for more. `--hostname` is the same option. |
| `rvs auth setup-git --unset` | Removes the entries `rvs auth setup-git` wrote, and nothing else. |
| `rvs auth setup-git --profile NAME` | Uses the Git hosts of profile `NAME` and names the profile in the helper entry. |
| `rvs auth setup-git --json` | Prints `hosts`, `helper`, `config_file`, `profile`, `unset`, and `warnings` as JSON. |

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

Running the command again replaces exactly these entries; `--unset` removes exactly them. It needs no sign-in. It refuses:

- a `--host` that is not a Git host of the profile, with the list of its Git hosts (exit 2);
- an `rvs` that runs from a temporary environment, such as `uvx`, `pipx run`, or a temporary directory, because git would lose the helper when that environment goes away (exit 1, `TemporaryInstallation`). Install `rvs` and run the installed one.

It warns when `git --version` is older than the oldest version the Ravenstash API supports, and when a credential helper configured after its entries, such as a `credential.helper` in a repository's `.git/config`, would also run for a Git host and could store its tokens, or clears the `rvs` helper there.

### The `git-credential-rvs` helper

git runs `git-credential-rvs [--profile NAME] get|store|erase` itself; there is no reason to run it by hand.

- For `get` on a Git host of the profile, it asks the Ravenstash API for a Git token for the Git repository path git names, signed in as other `rvs` commands are: `RVS_TOKEN`, CI federation, or the profile's session, refreshed when needed. It answers `username`, `password`, and `password_expiry_utc`. The selected account plays no part: a Git URL names the same Git repository for everyone.
- For other hosts and protocols, and for `store` and `erase`, it reads git's request and prints nothing.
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

`rvs gpg-key add` refuses a secret key block, and anything that is not an armored public key block, before sending anything. A signature verifies only when it names one of your verified emails; `add` lists the key's emails and marks those that are not verified. Unlike `gh gpg-key add`, there is no `--title`: Ravenstash names a GPG key by its key ID and emails. Adding a key needs a recent sign-in, as for SSH keys.

The `gpg` pipeline above works in PowerShell too. A key file that Windows PowerShell 5.1 wrote with `>` is UTF-16; `rvs gpg-key add` and `rvs ssh-key add` read it.

## Device networks (Mesh)

`rvs mesh` joins this device to Ravenstash Mesh networks and manages networks, devices, registration keys, access policies, DNS, and subnet routes and exit nodes. Mesh is in private beta: `rvs mesh` is not listed in `rvs --help`, and for an account without access, the commands that add or change something stop with `MeshBetaAccessRequired` and the server's message. Reading, and taking access away (removing a device, expiring a device key, revoking a registration key, deleting a network), keep working.

### Installing the Mesh client

`rvs mesh install [--track stable|unstable] [--tray] [--method auto|apt|dnf|zypper|apk|pacman|archive] [--dry-run] [--yes]` installs the Mesh client, `rvs-mesh` and its service `rvs-meshd`, on this Linux device from the Mesh packages at `https://releases.ravenstash.com/mesh`. It then starts the service and ends with the next step, `rvs mesh up`. It needs no sign-in. On Windows and macOS it says that the installer is not available there yet and exits with status 1.

`rvs mesh install` reads `/etc/os-release` and the machine's architecture and uses the distribution's package manager:

- APT on Debian, Ubuntu, and Raspberry Pi OS, for amd64, arm64, and 32-bit Arm.
- dnf on Fedora, Red Hat Enterprise Linux and its rebuilds, and Amazon Linux.
- zypper on openSUSE and SLES.
- apk on Alpine.
- pacman on Arch Linux and Manjaro.

dnf, zypper, apk, and pacman are used on amd64 and arm64 only. Another distribution or architecture gets the release archive, `rvs-mesh_X.Y.Z_linux_ARCH.tgz`. The archive puts `rvs-meshd` in `/usr/sbin`, `rvs-mesh` in `/usr/bin`, and its systemd units or OpenRC script in place.

`--method` chooses the method; a method that cannot work on this device stops with `MeshInstallUnsupported`. `--track unstable` installs prereleases. `--tray` also installs `rvs-mesh-tray` and makes you the operator of `rvs-meshd` (`rvs-mesh set --operator=USER`), so the tray can control it. The APK repository and the archive have no tray.

| Method | What `rvs mesh install` sets up |
| --- | --- |
| `apt` | The repository key in `/usr/share/keyrings/rvs-mesh-archive-keyring.gpg` and `/etc/apt/sources.list.d/rvs-mesh.list`, signed by that key; then `apt-get update` and `apt-get install --yes rvs-mesh`. |
| `dnf`, `zypper` | The repository key in `/etc/pki/rpm-gpg/RPM-GPG-KEY-rvs-mesh`, imported with `rpm --import`. Then `/etc/yum.repos.d/rvs-mesh.repo` or `/etc/zypp/repos.d/rvs-mesh.repo`, with `gpgcheck=1`, `repo_gpgcheck=1`, and that local key as `gpgkey`; then `dnf install` or `zypper install`. |
| `apk` | The repository key in `/etc/apk/keys/rvs-mesh-1.rsa.pub` and the track's line in `/etc/apk/repositories`, in place of an earlier Mesh line; then `apk add --update-cache rvs-mesh`. |
| `pacman` | The repository key, added with `pacman-key --add` and signed locally with `pacman-key --lsign-key`; then `pacman -U` with the package of the version named in the track's signed manifest. |
| `archive` | The archive of the version named in the track's signed manifest, checked against the manifest's size and SHA-256, and the files in it. |

The service starts with `systemctl enable --now rvs-meshd`, or with `rc-update add rvs-meshd default` and `rc-service rvs-meshd start` under OpenRC. Without a running service manager, as in a container, `rvs mesh install` prints how to start `rvs-meshd` instead.

`rvs` checks every key before it trusts it:

- It downloads the keys and the signed manifest without privileges, into a private temporary directory.
- It accepts an OpenPGP key only when the key and each subkey have a fingerprint that `rvs` pins.
- It accepts the Alpine key only when its SHA-256 is pinned.
- The release manifest's signature must chain to a pinned Mesh release root key.
- The package manager then checks each package against the installed key.

The pinned keys are part of `rvs` itself: no option or environment variable adds one. Until an `rvs` release pins the Mesh keys, `rvs mesh install` stops with `MeshKeyNotPinned` before it downloads anything; `--dry-run` still shows the plan. A key that is not the pinned one stops the install with `MeshKeyMismatch`, and a manifest or archive that does not verify stops it with `MeshReleaseUnverified`. Both stop before any change.

`rvs mesh install` shows the exact commands it runs as root, through `sudo` when you are not root, and asks before it runs them. Without a terminal it needs `--yes`, and stops with `ConfirmationRequired` otherwise. `--dry-run` shows the plan and the next steps, with no downloads or changes. Root `rvs --json` prints the plan as one JSON object.

When the Mesh client is already installed, `rvs mesh install` changes nothing. It prints how to upgrade the client with the same package manager, or with `rvs-mesh update` for the archive.

Other errors:

- `MeshDownloadFailed`: a download failed.
- `MeshInstallFailed`: a step failed. The steps before it stay done.
- `RootRequired`: you are not root and `sudo` is not installed.

`RVS_MESH_PACKAGES_URL` names another `https://` address for the Mesh packages, as it does for the Mesh client. The pinned keys still apply.

### Joining this device

`rvs mesh up` mints a short-lived, one-use registration key with your sign-in and runs `rvs-mesh up`, the Mesh client's command, with it: the device joins the network and belongs to you. `--network NETWORK` names the network; without it, `rvs mesh up` uses the account's only network, asks which one in a terminal when there are several, and otherwise stops with `AmbiguousNetwork` (exit status 2). `--ephemeral` registers the device as ephemeral, so the network removes it soon after it goes offline. `--account` and `--profile` work as for the other commands. Every other argument goes to `rvs-mesh up` unchanged and in order, such as `--hostname NAME`, `--ssh`, `--accept-routes`, or `--force-reauth`. `rvs mesh up` also passes the network's control server, as the server names it, as `--login-server URL`, unless you pass `--login-server` yourself.

`rvs-mesh up` reads the key from a file that only you can read, given as `--auth-key=file:PATH` and removed when `rvs-mesh` ends, also when a signal stops it. The key never appears on a command line, in the environment, or in the output of `rvs`. `rvs mesh up` takes no `--auth-key`; to join with a registration key of your own, run `rvs-mesh up --auth-key ...` directly. A device that is already signed in keeps its network, and `rvs-mesh up` ignores the new key unless `--force-reauth` is given; to change only a setting, run `rvs-mesh up` or `rvs-mesh set` without `rvs`.

`rvs mesh up` needs the Mesh client: `rvs-mesh` and its service, `rvs-meshd`. When `rvs-mesh` is not in an absolute `PATH` directory, it stops with `MeshClientNotFound` before minting anything. On Linux, [`rvs mesh install`](#installing-the-mesh-client) installs the client.

| Command | What it does |
| --- | --- |
| `rvs mesh up [--network NETWORK] [--ephemeral] [OPTIONS]` | Joins this device to a network with a one-use registration key, then runs `rvs-mesh up OPTIONS`. |
| `rvs mesh down` | Disconnects this device from its network; it stays registered. |
| `rvs mesh status` | Shows this device's connection and its peers. |
| `rvs mesh ping PEER` | Pings a peer by name or address, over Mesh. |
| `rvs mesh netcheck` | Checks this device's network conditions for Mesh. |
| `rvs mesh ip [PEER]` | Shows this device's Mesh addresses, or a peer's. |
| `rvs mesh logout` | Signs this device out of its network and removes its key. |

`down`, `status`, `ping`, `netcheck`, `ip`, and `logout` run the `rvs-mesh` command of the same name with every argument unchanged, `--help` and `--json` included, and need no sign-in. As with the [package-tool commands](#package-tool-commands), `rvs-mesh` stays in the terminal's job, signals reach it once, and `rvs` ends with its exit status or dies from the signal that stopped it.

### Networks, devices, and registration keys

| Command | What it does |
| --- | --- |
| `rvs mesh network list` | Lists the account's networks that you have a role in. |
| `rvs mesh network get [NETWORK]` | Shows a network: its namespace, your role, its DNS domain, its settings, and its address ranges. |
| `rvs mesh network create NAME` | Creates a network in the account's default namespace, or `--namespace NAMESPACE`. `--device-approval` or `--no-device-approval`, `--key-expiry-days DAYS`, and `--ipv4-pool CIDR` (repeatable) set its settings. |
| `rvs mesh network set [NETWORK]` | Changes `--name`, `--device-approval` or `--no-device-approval`, `--key-expiry-days`, or `--ipv4-pool`. |
| `rvs mesh network delete NETWORK` | Deletes the network with its devices and registration keys. |
| `rvs mesh device list` | Lists the network's devices with their owner or tags, OS, address, status, and key expiry. |
| `rvs mesh device get DEVICE` | Shows a device: its DNS name, its subnet routes and exit node with who approved them, the exit node it uses, and its peer relay. |
| `rvs mesh device rename DEVICE NEW-NAME` | Renames a device in the network. |
| `rvs mesh device approve DEVICE` | Approves a device that waits for a Mesh Admin. |
| `rvs mesh device expire DEVICE` | Expires the device's key now: it disconnects until it signs in again. |
| `rvs mesh device remove DEVICE` | Removes a device from the network. |
| `rvs mesh key list` | Lists the network's registration keys, used and revoked ones included. |
| `rvs mesh key create` | Creates a registration key: `--reusable`, `--ephemeral`, `--pre-approved`, `--tag TAG` (repeatable; `NAME` or `tag:NAME`), `--expires-in-days DAYS` (default 1), and `-d TEXT`. |
| `rvs mesh key revoke KEY` | Revokes a registration key; the devices it registered stay. |
| `rvs mesh policy get` | Prints the network's access policy on standard output alone; `--version N` prints a saved version, `-o FILE` writes it to a file. |
| `rvs mesh policy test FILE` | Checks a policy file against the network without saving it: grammar, names, and the file's `tests` and `sshTests`. |
| `rvs mesh policy apply FILE` | Shows which device pairs gain or lose access, asks, and saves the file as the next policy version; `-m TEXT` says why, `--dry-run` saves nothing. |

`NETWORK` is a network's name or its `mn_...` ID. Names are looked up in the account chosen with `--account`, `rvs account switch`, or `RVS_ACCOUNT_REF`, else in the default account of the sign-in; a personal access token, organization automation token, or CI workload acts for its own account. The device and key commands take `--network`; without it they use the account's only network, as `rvs mesh up` does. `DEVICE` is a device's name, `md_...` ID, or Mesh IPv4 or IPv6 address, and `KEY` is a registration key's `mk_...` ID. Mesh Admins see and manage every device and the registration keys; other people see and manage their own devices. A device's status is `online` while it is connected and has reported to Mesh recently, and `offline` otherwise; `LAST SEEN` is `now` for an online device. The listings read every page of the server's answer.

`rvs mesh key create` prints the new key's secret once, on standard output alone, and its properties on standard error, so `KEY=$(rvs mesh key create --tag ci)` keeps only the secret. Ravenstash keeps only a digest of it. A tagged key's devices belong to their tags, not to you, and their keys do not expire.

### Access policy

A network's access policy says which devices reach which, on which protocols and ports. It is one HuJSON document (JSON with comments and trailing commas) in the policy grammar of Tailscale: `grants`, `acls`, `groups`, `tagOwners`, `hosts`, `autoApprovers`, `nodeAttrs`, `ssh`, `tests`, and `sshTests`, at most 512 KiB. Every network starts with version 1: members reach their own devices, Mesh Admins reach every device, and tagged devices reach nothing until a rule grants them. Only Mesh Admins read and change the policy, and Mesh keeps every saved version.

People and Teams are named the Ravenstash way: `user:HANDLE` is a person by their handle, `group:TEAM` an organization Team, `group:NAMESPACE/TEAM` a Team of the network's namespace, and `autogroup:member`, `autogroup:admin`, `autogroup:self`, and `autogroup:tagged` work as their names say. A Team renamed later keeps its place in the policy; a Team that is deleted grants nothing, and the policy must drop it before the next version can be saved. `tagOwners` decides who may apply the tags it lists: a tagged registration key can be created, and used, only by an owner of each of those tags; a tag it does not list may be applied by Mesh Admins.

`rvs mesh policy test FILE` and `apply FILE` read the file, or standard input for `-`. `test` ends with exit status 1 and `PolicyInvalid` when the policy is not valid, after naming each problem with its line and column and each failed test. `apply` saves only a valid policy whose tests hold, and only when no other version was saved since its preview; otherwise it stops with `PolicyInvalid` or `PolicyVersionConflict` and saves nothing. Applying the text in force saves no new version.

### DNS

Mesh names each device `DEVICE.LABEL.<Mesh domain>`: `DEVICE` is the device's name in the network (its host name's first label, with `-1`, `-2` when taken; `rvs mesh device rename` changes it) and `LABEL` is the network's DNS label, two random words such as `amber-falcon`. Devices also reach each other by `DEVICE` alone, through the search domain `LABEL.<Mesh domain>`. A Mesh Admin may change the label once, to a free label from `rvs mesh dns labels`.

| Command | What it does |
| --- | --- |
| `rvs mesh dns get` | Shows the network's Mesh DNS settings: on or off, the label, global resolvers, split DNS routes, search domains, and extra records. |
| `rvs mesh dns set` | Reads them, then changes them (Mesh Admins): `--enable` or `--disable`, `--override-local-dns` or `--no-override-local-dns`, `--resolver ADDRESS`, `--route DOMAIN=RESOLVER[,RESOLVER]`, `--search-domain DOMAIN`, `--record NAME=ADDRESS` (each repeatable), the matching `--clear-resolvers`, `--clear-routes`, `--clear-search-domains`, and `--clear-records`, and `--label LABEL`. |
| `rvs mesh dns labels` | Lists free labels for the network's one label change (Mesh Admins). |
| `rvs mesh dns status` | Shows this device's DNS as the Mesh client applies it; runs `rvs-mesh dns status` with the same arguments, such as `--all` or `--json`, and needs no sign-in. |

`get`, `set`, and `labels` take `--network`, `--account`, `--profile`, and `--json`, as the device commands do. Each list option of `set` replaces the network's whole list, and options you leave out keep their values. A resolver is an IP address, `IP:PORT`, `[IPv6]:PORT`, or a DNS-over-HTTPS URL whose host is an IP address, such as `https://9.9.9.9/dns-query`; it may be a device of the network, at its Mesh address. With `--override-local-dns`, devices send every name Mesh does not answer to the global resolvers; without it, the global resolvers are only fallbacks and devices keep their own. A split DNS route sends the names under its domain to its resolvers. `--record db=100.64.0.9` adds the record `db.LABEL.<Mesh domain>`: an A record for an IPv4 address, AAAA for IPv6. `--disable` turns Mesh DNS off: devices then get no names, search domain, resolvers, routes, or records from Mesh, and the settings are kept for when it is turned on again. `set` sends the version of the settings it read, so a change someone else made in between is never overwritten: Mesh refuses it with `DnsVersionConflict`, and running the command again applies it to the new settings. Refusals keep Mesh's codes: `ValidationError` names the refused field and rule, `NameConflict` a label or record name already in use, `DnsLabelAlreadyChanged` a second label change, and `DnsVersionConflict` a change made meanwhile.

### Subnet routes and exit nodes

A device can route to the networks behind it, such as a home LAN or a VPC, and can send other devices' internet traffic as an exit node. The device advertises them with the Mesh client: `rvs-mesh set --advertise-routes=10.1.0.0/24,192.168.1.0/24` or `--advertise-exit-node`, or the same options of `rvs mesh up`. A route carries traffic only while the device advertises it and it is approved, by a Mesh Admin or by the access policy's `autoApprovers`; the policy decides which devices may use it (`autogroup:internet` for exit nodes). When several devices advertise one route, one serves it and the others stand by to take over.

| Command | What it does |
| --- | --- |
| `rvs mesh route list` | Lists the network's subnet routes, then its exit nodes: each with its device, whether the device advertises it, whether it is approved, whether it serves traffic now, and who approved it. It reads every page of the server's answer. |
| `rvs mesh route approve DEVICE [ROUTE]... [--exit-node]` | Approves subnet routes of a device, and with `--exit-node` the device as an exit node (Mesh Admins). |
| `rvs mesh route revoke DEVICE [ROUTE]... [--exit-node]` | Revokes them (Mesh Admins). |

The commands take `--network`, `--account`, `--profile`, and `--json`, as the device commands do. Mesh Admins see the routes of every device; other people see those of their own devices. A `ROUTE` is a CIDR prefix without host bits, such as `10.1.0.0/24` or `fd00:1::/64`; `--exit-node` stands for both exit routes, `0.0.0.0/0` and `::/0`, which `approve` and `revoke` do not take as a `ROUTE`. `approve` and `revoke` need a `ROUTE` or `--exit-node`, and print the device's routes afterwards. Approving an approved route or revoking one that is not approved changes nothing. A route may be approved before the device advertises it, and stays approved when the device stops advertising it. Revoking a route that the device still advertises keeps the policy's `autoApprovers` from approving it again until the device stops advertising it; `list` shows it as `revoked`.

`list` shows who approved each route: `person`, `automation` (an organization automation token or a CI workload), `policy vN` (the `autoApprovers` of policy version N), or `Ravenstash support`, after a person's name when Mesh knows it, such as `ada (person)`; Ravenstash support approvals never name the operator. `rvs mesh device get` shows the approver the same way and names the exit node the device uses, `NAME (md_...)`, also when you cannot see that device. `SERVING` is `yes` for the device that carries a route's traffic now, `standby` for another online device that advertises the same approved route, and `no` otherwise, `no (offline)` when only the device being offline stops it. An exit node serves while its device is online. Refusals keep Mesh's codes: `RouteNotAllowed` for a route that overlaps the network's own Mesh addresses, `LimitExceeded` with the limit `routes_per_device`, and `ValidationError` for a value that is not a route.

`network delete` asks you to type the network's name in a terminal, and `device expire`, `device remove`, `key revoke`, and `policy apply` ask yes or no. Without a terminal, or with JSON output, they need `--yes`; without it they stop with `ConfirmationRequired` and exit status 1 and change nothing.

Every command of these groups takes `--json`, which prints the server's objects unchanged: one object, or a list for a listing (`key create` prints the key with its secret, `policy test` and `policy apply --dry-run` the server's check, `route list` the list of exit nodes and subnet routes, each with its `kind`, and `route approve` and `revoke` the device). Root `rvs --json` does the same. Errors use the envelope and exit statuses of [Git hosting](#output-and-exit-status), with Mesh's codes, such as `MeshBetaAccessRequired`, `AdminRequired` (a change only a Mesh Admin may make), `LimitExceeded` (with `limit` and `maximum` in `details`), `ValidationError`, `NameConflict`, `DnsLabelAlreadyChanged`, `DnsVersionConflict`, `RouteNotAllowed`, `PolicyInvalid`, `PolicyVersionConflict`, `TagNotOwned`, `NotFound`, `AmbiguousNetwork`, `AmbiguousDevice`, and `MeshClientNotFound`.

## Secrets

`rvs secrets` keeps the values of a project's environments in folders. A new project has the environments `dev`, `staging`, and `prod`; `prod` is restricted, so nobody uses its values until access is given in the browser. Secrets management is in private beta: for an account without access, commands stop with `SecretsBetaAccessRequired` and exit status 1: "Secrets management is not turned on for ACCOUNT. Contact support@ravenstash.com."

### Choosing the project and environment

`--project` takes a reference (`sp_...`), `NAMESPACE/NAME`, or `NAME`, and needs `--env`, which takes an environment slug such as `dev` or a reference (`se_...`). `--path` names a folder, such as `/api`; commands that read several folders take it more than once, up to 20. Without `--path`, a command uses the linked folder, else `/`.

There is no default environment. Without `--project`, a command uses the nearest `rvs.toml` with a `[secrets]` table, looking in the working directory and its parents up to the directory that holds `.git`, and stops with `SelectionRequired` (exit status 2) when there is none. `--env` on a linked command keeps the linked project and changes the environment.

`--account` takes a typed handle (`user:USERNAME` or `org:HANDLE`) or a bare handle, and `RVS_ACCOUNT_REF` is used next. Otherwise a session uses the account recorded when the link was trusted, else the one chosen with `rvs account switch`, and a token or CI workload acts for its own account. `--profile NAME` (`-p`) picks another profile.

### The `rvs.toml` link

`rvs secrets init` writes the `[secrets]` table: the project, environment, and folder as references, with their names for display. It holds no host, profile, account, token, or value, so it is safe to commit. `rvs` refuses a link file that is a symbolic link, larger than 64 KiB, or writable by other users.

A link is used only once you trust that exact file on this computer. Trust is kept in `trusted-links.toml` in the `rvs` home, by the file's path and SHA-256, so any change to the file needs trusting it again. `init --project P --env E` trusts the file it writes. For a link someone else wrote, `init --trust` shows what it selects and asks; signed in with `rvs auth login`, any command in a terminal does the same. A token or CI workload session never trusts such a file: pass `--project` and `--env`, or set `RVS_SECRETS_TRUST_LINK=1` for the job to use the link without the check. A link never selects a restricted environment; pass `--env` for one. `init --clear` deletes a link file that holds only the `[secrets]` table and forgets its trust.

`rvs secrets status` shows the credential, the link and its trust, and what commands select there. It exits 0 when the credential works, else 1.

### Confirmations

`delete`, `rollback`, `import`, `change revert`, and `folder delete` send the change set as a preview, stop on problems, show what they will change, and ask in a terminal; then they apply exactly the previewed change set, and they are refused if the environment changed in between. `set` asks only when the name matches a stored one in another case. `init` asks before it replaces an `rvs.toml`, and `export` and `example-env` before they replace a file. Without a terminal, or with root `--json`, they need `--yes`; otherwise they stop with `ConfirmationRequired`, or `KeyCaseConflict` for `set`.

### Output and exit status

Results go to standard output and messages to standard error. With root `rvs --json`, results are one JSON object, and errors are one object on standard error: `{"level": "error", "message", "code"}`, plus `details`, and for answers from the server `http_status` and `request_id`. Only `get --plain` and `export` write values, and `run` passes them to the program; root `--json` results, messages, and errors never hold one.

| Status | Meaning |
| --- | --- |
| 0 | Success. A group without a command, such as `rvs secrets folder`, prints its help. |
| 1 | The command failed, including server refusals, `SecretsBetaAccessRequired`, `ConfirmationRequired`, a declined question, an untrusted link, a refused name under `run`, and an invalid import file. |
| 2 | Usage error (`UsageInvalid` unless named): an unknown option, an invalid value, `SelectionRequired`, an invalid `--path` or key, or a value on the command line. For one that the command line itself causes, such as an unknown option or a missing argument, the message ends with the next step, such as ``Run `rvs secrets get --help` for usage.`` |
| 69, 75, 78 | The credential store or CI federation could not provide a credential, as for every `rvs` command. |
| the program's status | `run` ends with the status of the program it started, 127 when the program is not found, and 126 when it cannot be run. |

### Values (`get`, `set`, `delete`, `rollback`, `history`, `list`)

| Command | What it does |
| --- | --- |
| `rvs secrets list` | Lists the folders and secrets of a folder, without reading values. Keys that included folders deliver are marked with their source; `--recursive` adds the folders below, and `--no-includes` lists the folder's own keys only. |
| `rvs secrets get KEY` | Shows a secret's details without reading its value. `--plain` prints the value exactly as stored to a file or a pipe; on a terminal it adds a newline and shows control characters as escapes, as described under `export`. `--version N` prints an earlier version, and `--no-expand` a template as written. `--plain` cannot be combined with root `--json`. |
| `rvs secrets set KEY` | Stores a new version. The value comes from a hidden prompt, `--stdin`, or `--file`, never from an argument (`ValueOnCommandLine`, exit status 2). `--template` stores a value whose `${...}` references name other secrets, `--comment` sets the comment, `--keep-value` changes only the comment, and `--create-path` creates missing folders. |
| `rvs secrets delete KEY...` | Deletes secrets from one folder in one change set. |
| `rvs secrets rollback KEY --to N` | Writes version N again as the newest version; rolling back to a deletion deletes the secret. |
| `rvs secrets history KEY` | Lists the versions of a secret, newest first, without values. |

Names are compared ignoring case. Commands that write a change set take `--message`.

### Files (`import`, `export`, `example-env`)

`rvs secrets import FILE` (or `-` for standard input) reads a dotenv, JSON, or YAML file of up to 1 MiB and 1,000 keys into one folder, as one change set; `--format` overrides the file extension. Keys that exist need `--on-conflict skip|overwrite`, and values that hold `${` need `--references literal|template`. `--dry-run` shows the preview only. A file over these limits, or one that does not parse, is refused before anything is sent; refusals name the line or key, never the value.

`rvs secrets export` reads the selected folders (`--recursive`, `--key KEY` up to 50 times) and writes them as `--format dotenv` (default), `dotenv-export` for `sh`, `json`, `yaml`, or `kubernetes`, a `v1` Secret manifest for `kubectl apply --server-side` that needs `--resource-name` and takes `--kube-namespace`. `-o FILE` writes the file readable only by you, after checking that it can be written; with root `--json`, `-o` is required and the result describes the file. `--format github-env` runs only inside a GitHub Actions step: it masks every value in the job's log, then adds the secrets to `$GITHUB_ENV` for the later steps.

A file or a pipe receives every value exactly as stored. A terminal acts on control characters instead of showing them, and a value that holds one could set the clipboard, retitle the window, or hide or reorder text. On a terminal, `get --plain` and the `dotenv` and `dotenv-export` formats therefore show these characters as escapes: the C0 controls other than tab, line feed, and carriage return (`\x1b` for ESC), a carriage return not followed by a line feed (`\x0d`; CRLF stays a line break), DEL (`\x7f`), the C1 controls (`\u009b`), and the bidirectional embeddings, overrides, and isolates U+202A to U+202E and U+2066 to U+2069 (`\u202e`). One warning then names the values shown this way, never their content. On a terminal `json` and `yaml` show these characters as their own escapes, which read back the same values; `kubernetes` writes values in base64.

`rvs secrets example-env` writes each key as `KEY=` with the first line of its comment above it, for a `.env.example` to commit. It reads metadata only, so it needs no value access and is not audited as a read.

### Running a program (`run`)

`rvs secrets run [OPTIONS] -- PROGRAM [ARGS]` reads the selected folders once and starts the program with the secrets in its environment. No shell is involved; on Windows, a `.cmd` or `.bat` program runs in `cmd.exe`. The program does not receive `RVS_TOKEN` or the other credentials `rvs` signs in with, and a secret named `RVS_*` is never set. A secret replaces an inherited variable of the same name unless `--preserve-env` keeps the inherited one.

Names that load code or redirect tools, such as `LD_PRELOAD`, `NODE_OPTIONS`, `PYTHONPATH`, `BASH_ENV`, and `GIT_SSH_COMMAND`, stop the command with `ProtectedVariable` unless `--allow-env NAME` admits each one. An environment too large for the system stops with `EnvironmentTooLarge` before the program starts. Signals are handled as for package tools.

`--watch` restarts the program when its secrets change. Every 10 seconds (`--watch-interval`, at least 5) it reads the revisions of the environments the read visited, without reading values; after a change it reads the secrets again, an audited read, and restarts the program only when its variables differ. A restart sends the program SIGTERM and SIGKILL after 10 seconds; on Windows the program and the processes it started are ended at once. When a read fails, the program keeps its values, and checks that keep failing come less often, up to every 5 minutes. Ctrl-C or SIGTERM ends the watch.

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
| `rvs secrets environment list` | Lists a project's environments and your access to each. `create SLUG` adds one (`--tier`, `--name`, `--position`); a production environment starts restricted. |

## Integrations

`rvs integration` holds adapters that other tools call. It is hidden from `rvs --help`; `rvs integration --help` lists the adapters.

`rvs integration claude-code hook` is the hook command of the Ravenstash plugin for Claude Code. It reads one Claude Code hook event as JSON on stdin and prints the decision as JSON on stdout, or nothing when it has no decision. It exits 0, including for empty or invalid input; an internal error exits 1 with a message on stderr, which Claude Code shows without blocking the command. It never exits 2. It makes no network call, reads no credential, and stores or sends no command text.

- **`PreToolUse` on the Bash tool:** the command text is split into its simple commands. These include command lists, pipelines, subshells, groups, `if`, `while`, `for`, and `case` bodies, function bodies, substitutions, `sh -c` strings, and `eval` of literal text. Each package install is paired with its `rvs` form. Recognized forms include tool paths, prefixes such as `env`, `sudo`, `time`, and `xargs`, npm and pnpm aliases, global options before the subcommand, and launchers:
  - `pip install|download|wheel|lock`, `python -m pip`, and `<venv>/bin/pip` become `rvs pip`. An interpreter, a versioned `pipX.Y`, or a venv pip is passed as `--rvs-python`. For a pip path, the hook names the interpreter beside it.
  - `uv add|remove|sync|lock|build`, `uv venv --seed`, `uv pip install|sync|compile`, `uv tool install|upgrade`, `uv run`, `uv tool run`, and `uvx` become `rvs uv`.
  - `npm install` and its aliases, `npm ci`, `npm update`, `npm dedupe`, `npm audit fix`, `npm exec`, `npm init PACKAGE` and `npm create`, and `npx` become `rvs npm`. `npx X` becomes `rvs npm exec -- X`.
  - `pnpm install|add|update|dedupe`, `pnpm create`, `pnpm dlx`, and `pnpx` become `rvs pnpm`.
  - `python -m build` and `pyproject-build` become `rvs python -m build`.
  - `mvn` with a goal becomes `rvs mvn`.

  Commands that reach no index are left alone: `--offline`, `--no-index`, `uv run --no-sync`, `uv build --no-build-isolation`, `python -m build --no-isolation`, `npx --no`, `pnpm exec`, and a `--help` or `-h` of a command that runs no program.

  Tools without a wrapper only get advice, never a denial. These are Yarn, Bun, Poetry, pipx, Gradle, the Maven wrapper `./mvnw`, and a pip install of a direct archive URL. A command the splitter cannot parse, or an install keyword hidden behind shell indirection, also gets only advice.
- **Modes:** the environment variable `CLAUDE_PLUGIN_OPTION_ARTIFACTS_INSTALL_ROUTING` holds the plugin's `artifacts_install_routing` option.
  - `redirect` (default): deny the command, giving the `rvs` form to run instead.
  - `rewrite`: replace a single simple install command with its `rvs` form and always ask the user. Anything else falls back to `redirect`, including a command with a prefix such as `sudo` or `time`, a tool path, an interpreter option that the `rvs` form drops, or a venv pip whose interpreter the hook could not find.
  - `advise`: only add the `rvs` form as context.
  - `off`: do nothing.

  An unknown value acts as `advise`, with a warning on stderr. The hook never returns an `allow` decision.
- **Credential guard, in every mode:** the hook denies commands that would put a Ravenstash credential into the transcript or change how it is stored, and tells the agent to ask the user:
  - `rvs art token mint`;
  - `rvs auth storage set|setup|change-passphrase`;
  - `rvs auth login --credential-store`;
  - assignments of `RVS_TOKEN`, `RVS_CREDENTIAL_STORE`, `RVS_HOME`, `RVS_AUTH`, `RVS_WORKLOAD`, `RVS_OIDC_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_URL`, or `ACTIONS_ID_TOKEN_REQUEST_TOKEN`;
  - reads of the credential files in `~/.rvs` (or `RVS_HOME`), and commands that copy or search the whole directory;
  - reads of the value of `RVS_TOKEN`, `RVS_OIDC_TOKEN`, or `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, such as `echo $RVS_TOKEN` (checking whether it is set is allowed);
  - wrapper runs that print their environment or netrc file;
  - reads of the session from pass, the Secret Service, or the macOS Keychain;
  - `git credential fill` or `git credential approve` whose input names a Git host;
  - running `git-credential-rvs`, `git credential-rvs`, or `docker-credential-rvs` directly;
  - commands and remote URLs that contain a Ravenstash token (`rvs_` followed by a token kind and its secret), including here-documents;
  - `GIT_TRACE_REDACT` set to a false value together with `GIT_TRACE`, another `GIT_TRACE*` variable, or `GIT_CURL_VERBOSE`.
- **Secrets guard, in every mode:** the hook denies `rvs secrets` commands that would put a secret value into the transcript or decide trust for the user:
  - `rvs secrets get --plain`, every `rvs secrets export`, and a value on the command line of `rvs secrets set`;
  - `rvs secrets init --trust`, reads and changes of `trusted-links.toml`, and assignments of `RVS_SECRETS_TRUST_LINK`;
  - `strace` or `ltrace` in front of `rvs`;
  - an `rvs secrets` command, or arguments of `get` and `init`, that the shell builds when it runs, such as `$COMMAND` or words added by `xargs`;
  - under `rvs secrets run`, a program that prints its environment (`env`, `printenv`, `export -p`, and the like), a one-line script (`sh -c`, `python -c`, `node -e`, ...), an interpreter that reads its script from standard input, a program that reads its environment (`/proc/*/environ`, `os.environ`, `process.env`, ...) or traces it, and a program whose name is known only when the shell runs it. Runners such as `npx`, `uv run`, and `pnpm dlx` are seen through.

  Every other `rvs secrets` change, and `run --allow-env`, asks the user to confirm, unless the plugin's `secrets_change_confirmation` option (environment variable `CLAUDE_PLUGIN_OPTION_SECRETS_CHANGE_CONFIRMATION`) is `off`. Commands that only read metadata, such as `list`, `get` without `--plain`, `history`, `status`, and `example-env`, pass, and so does `run` with a plain program.
- **Git sign-in advice, in every mode:** when a `git` command names an HTTPS address on a Git host and git would not run `git-credential-rvs` for it there, the hook adds context asking the agent to have the user run `rvs auth setup-git`. It reads only the local git configuration, from the agent's working directory. Plain `git` commands are otherwise left alone.
- **`SessionStart`:** reports the selected profile's local session state (`ready`, `signed_out`, `store_locked`, `store_unreachable`, `store_read_only`, `token_env`, `ci_federation`, or `unknown`) as context, with the action to take. It reads only profile metadata and store state, never a secret, and never starts an unlock.

## Local runtimes and CLI updates

| Command | What it does |
| --- | --- |
| `rvs runtime install RUNTIME VERSION` | Installs Python, Node.js, or Java. |
| `rvs runtime uninstall RUNTIME VERSION` | Removes an installed runtime. |
| `rvs runtime list` | Lists installed runtimes. |
| `rvs runtime which RUNTIME` | Shows an installed runtime's program path. |
| `rvs runtime use RUNTIME VERSION` | Chooses a runtime for the current project. |
| `rvs runtime setup-shell` | Makes installed runtimes available in future shells. |
| `rvs runtime doctor` | Checks the runtime setup. |
| `rvs update` | Checks for a CLI update. |
| `rvs update --apply` | Installs the latest update in the rolling `v0` channel. |
| `rvs update --to 0.MINOR --apply` | Installs the latest stable patch in one minor line without creating a pin. |
| `rvs update --candidate X.Y.ZrcN` | Verifies and previews a signed GitHub release candidate. |
| `rvs update --candidate X.Y.ZrcN --apply` | Installs the verified candidate package. |

See the [public CLI documentation](https://docs.ravenstash.com/cli/overview/) for task-focused guides and examples.

## Native addresses and setup

`rvs art endpoint --format FORMAT` prints labeled read and publish addresses for repositories, or only the read address for a mirror. Add `--access read` or `--access publish` to print one raw address for scripts. For OCI the address is the login host; other formats return the complete native URL. `rvs art reference [PATH[:TAG]|PATH@DIGEST] --format oci` prints a name-based repository-qualified reference without adding a tag. Both commands use read-only discovery and work with leaf `--target/-t`, `--account`, and `--profile/-p` options.

`rvs art native config TOOL` prints setup snippets and commands for `pip`, `uv`, `twine`, `npm`, `mvn` (`maven` also accepted), `docker`, `helm`, or `oras`. It does not mint credentials, execute tools, write files, select a target, or create mirrors. Pip always reads and Twine always publishes; both reject `--access`. Other tools default to read + publish for repositories and read for mirrors; `--access read` reduces the instructions. Explicit mirror publication is rejected. ORAS uses the single enabled OCI format; `--format`, when needed, accepts `oci`.

Mint separately with `rvs art token mint --format oci --access publish`. In CI, this is how a job feeds tools `rvs` does not wrap, such as `docker/login-action`, BuildKit secret mounts, or Gradle; with CI federation it mints with the workload session. The printed token is a secret: mask it in the CI log. Repeat `--format/-f` or use comma-separated values; `--all-formats` snapshots every enabled format on the exact repository. The selected target is used by default. Mirrors have one format and read access. Lifetimes are 15 minutes through 12 hours, default four hours, shortened by source expiry. `admin` adds native deletion.

Use root `--json` for one structured result. Plain endpoint/reference/token output is one value; plain template output is a labelled document. Native wrappers keep the native tool's output. Diagnostics go to stderr for these capture-friendly commands.

Custom mirror creation is available in the web app. Existing custom mirrors remain available to CLI listing, showing, and selection; age changes, deletion, and upstream attachment are managed in the web app.

When Ravenstash deprecates an API that the installed `rvs` uses, commands keep working and print one warning on stderr with the date the API stops working. After that date, commands stop with a message to update `rvs` and exit status 1. Stdout, JSON output, and native tool output are not changed by the warning. Run `rvs update` to check for a newer release.

`rvs update --to 0.MINOR` previews the latest stable patch in that minor line without changing the active installation or its rolling `v0` channel. Add `--apply` to install. A later plain `rvs update` resumes at the newest `v0` release. APT installations check the signed `v0` release channel, so a new release is reported even before the local APT package list is refreshed; `--apply` then refreshes only the Ravenstash APT source and installs that exact version through APT. If APT cannot install the selected version or release candidate, `rvs` reinstalls the previously installed version and reports the failure. Portable Linux, Alpine/musl, macOS, and Windows installations download, authenticate, stage, health-check, and atomically activate the matching native bundle. Nix, Homebrew, and WinGet installations delegate replacement to their package manager. Homebrew and WinGet upgrade their rolling major package. Because their catalogs cannot reliably select an older minor from that package, an exact-minor request fails before mutation and offers the signed portable path. Homebrew and WinGet detection is ready for their generated manifests, but those paths become generally available only when the manifests are accepted into their external catalogs. Because supported Nix installs use immutable version-tag flake references, the Nix path replaces the `ravenstash-cli` profile element with the exact selected tag and restores the installed tag if replacement fails. Ctrl-C while a package manager installs the update reaches the package manager, and `rvs` waits for it to stop; an interrupted install counts as a failed one, so the previous version is restored before `rvs` exits. `rvs update --candidate X.Y.ZrcN` verifies a signed GitHub prerelease for APT or portable installation; add `--apply` to install it. `--candidate` and `--to` are mutually exclusive. `--yes/-y` requires `--apply`.

Multi-format options accept comma-separated values, repeated flags, or both:

```bash
rvs art repo create packages --format pypi,npm,maven,oci
rvs art token mint --target platform/packages -f pypi -f oci
```

Whitespace is trimmed and duplicates are removed. Empty or unknown formats fail before any mutation. Commands requiring one format still accept only one.

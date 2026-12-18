# Changelog

All notable user-facing changes to the Ravenstash CLI are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

The CLI and the Ravenstash API are pre-1.0: commands, options, and output can change between 0.x releases, always with a note here. Stay on the latest release; every release from 0.15.0 on can update itself to the latest one.

## [Unreleased]

### Added

- `rvs code`, a Git hosting command group in a new "Git hosting" section of `rvs --help`, follows `gh`'s nouns, verbs, options, messages, and `--json` field names. Git hosting is in private beta: accounts without access get `CodeBetaAccessRequired` with a link to request it. Every command that acts on a Git repository takes `-R` with `NAMESPACE/REPO`, a stable `in/cr_...` or `gn/cr_...` reference, or a clone URL, and otherwise uses the current checkout's remote; `--account` and `--profile` choose where to look. `--json FIELDS` selects fields, a bare `--json` lists them, and root `--json` prints whole objects. A group without a command, such as `rvs code repo`, prints its help and exits 0. Usage errors, such as an unknown option, an invalid value, conflicting options, or missing input without a terminal, exit with status 2 and the code `UsageInvalid`, also as JSON under root `--json`, and errors carry a `hint` when there is one. A confirmation without a terminal needs `--yes`; without it, the command stops with `ConfirmationRequired` and exit status 1, as `gh` does.
- `rvs code repo create|list|view|clone|edit|rename|archive|unarchive|delete|restore|fork|sync`, `rvs code repo deploy-key list|add|delete`, and `rvs code repo gitignore|license list`. `repo create --import-from URL` imports a Git repository once, reading the source token only from standard input (`--source-token-stdin`); `--wait` follows the import. `repo clone` runs `git clone` and adds a fork's parent as `upstream`. `repo delete`, `rename`, and `archive` ask you to type the name in a terminal and need `--yes` without one.
- `rvs code pr` with `gh pr`'s verbs: `create`, `list`, `view`, `status`, `checkout`, `diff`, `review`, `merge`, `checks`, `close`, `reopen`, `ready`, `comment` (`--edit-last`, `--delete-last`), `edit`, `update-branch`, `revert`, `lock`, and `unlock`. `create` never pushes: it stops with the `git push` command to run when the branch is not pushed, and in a fork it opens the pull request in the parent. `merge --admin` needs `--reason`, and `checks` exits 8 while a check is pending, as `gh` does.
- `rvs code issue` with `gh issue`'s verbs: `create` (from the repository's issue templates in a terminal, or `--web`), `list` with state, label, assignee, author, mention, and milestone filters, `view`, `comment` (`--edit-last`, `--delete-last`), `close` (`--reason`), `reopen`, `edit`, `lock`, `unlock`, and `status`.
- `rvs code label list|create|edit|delete|clone`, as `gh label` does; `clone` copies the labels of another Git repository.
- `rvs code release create|list|view|edit|delete|upload|download|delete-asset`, as `gh release` does, with `--generate-notes`, drafts, prereleases, and files. `edit --draft=false` publishes a draft, and `--prerelease` and `--latest` take `=false` too. File bytes go straight to and from the storage service through short-lived signed addresses, without the Ravenstash credential, and downloads are checked against their SHA-256.
- `rvs code status set SHA --state STATE --context NAME` reports a commit status from CI that runs outside Ravenstash, and `rvs code status list REF` shows the newest status of each context with the combined state.
- `rvs code webhook list|create|edit|delete|ping|deliveries|redeliver`. Ravenstash generates the secret and `rvs` prints it once; `--secret-stdin` reads your own secret from standard input, never from an argument.
- `rvs code browse [PATH[:LINE] | COMMIT-SHA]` prints the web address of a Git repository, file, line, branch, or commit and opens it in the browser only from a terminal and without `-n`. `rvs code config get|set|list git_protocol` chooses HTTPS or SSH clone URLs for every profile; `--https` and `--ssh` override it for one command.
- `rvs auth setup-git` configures git to sign in to Ravenstash Code Git hosts over HTTPS. For each Git host of the profile, it writes three entries in the global git configuration: an empty credential helper, which keeps helpers configured earlier away from Git tokens, the `git-credential-rvs` launcher installed next to `rvs`, and `useHttpPath = true`. A rerun replaces exactly these entries and `--unset` removes them. `--host` limits it to some Git hosts, `--profile` names another profile, and `--json` prints the result. It needs no sign-in, refuses an `rvs` that runs from `uvx`, `pipx run`, or a temporary directory, and warns about an old git or a credential helper that would also run.
- `git-credential-rvs` ships next to `rvs` and `docker-credential-rvs` in every package. git runs it to get a short-lived Git token for the exact Git repository it fetches or pushes, signed in as other `rvs` commands are. The token is never written to disk. Other hosts, `store`, and `erase` are ignored without output, and every failure prints one `Ravenstash:` line and stops git from prompting.
- `rvs ssh-key add|list|delete` manages the SSH keys you use for Git over SSH and for signing, as `gh ssh-key` does. `add` refuses private keys before sending anything, titles a key with its comment or the host name, takes `--type authentication|signing|both`, and prints the local and server SHA-256 fingerprints. `delete` takes the key's ID or fingerprint, confirms in a terminal (`--yes` otherwise), and `--compromised` stops what the key signed from verifying.
- `rvs gpg-key add|list|delete` manages the GPG keys you sign commits and tags with, as `gh gpg-key` does. `add` refuses secret keys before sending anything, and `delete` takes the key ID, the primary fingerprint, or the `gk_...` ID.
- `rvs auth login` and every session refresh read the server's Git hosts and features and keep them in the profile.
- `rvs mesh`, for Ravenstash Mesh device networks (private beta, not listed in `rvs --help`). `rvs mesh up` mints a short-lived, one-use registration key with your sign-in and runs `rvs-mesh up` with it and every other option unchanged; `rvs-mesh` reads the key from a file only you can read, removed when it ends, never from its command line. `rvs mesh down|status|ping|netcheck|ip|logout` run `rvs-mesh` with the same arguments and end with its exit status. `rvs mesh network list|get|create|set|delete`, `rvs mesh device list|get|rename|approve|expire|remove`, and `rvs mesh key list|create|revoke` manage networks, devices, and registration keys, and `rvs mesh policy get|test|apply` reads, checks, and saves a network's access policy (`apply` shows which device pairs gain or lose access and asks first), all with `--json`. `rvs mesh dns get|set|labels` show and change a network's Mesh DNS settings: Mesh DNS on or off, global resolvers with or without overriding each device's own, split DNS routes, extra search domains, extra A and AAAA records, and the network's one label change; `set` never overwrites a change someone made meanwhile (`DnsVersionConflict`). `rvs mesh dns status` runs `rvs-mesh dns status`. `rvs mesh route list` shows a network's subnet routes and exit nodes: who advertises them, whether they are approved and by whom, and which device serves each route; `rvs mesh route approve|revoke DEVICE [ROUTE]... [--exit-node]` approve and revoke one device's routes for Mesh Admins, and `rvs mesh device get` shows a device's DNS name, routes, exit node, the exit node it uses, and peer relay. Device status is `online` only for a device that reported recently. `rvs mesh up` passes the network's control server to `rvs-mesh up` as `--login-server` unless you give one. Accounts without access get `MeshBetaAccessRequired`.
- `rvs mesh install` installs the Mesh client, `rvs-mesh` and its service `rvs-meshd`, on Linux with the distribution's package manager (APT, dnf, zypper, apk, or pacman) or from the release archive, starts the service, and ends with `rvs mesh up` as the next step. `--track unstable` installs prereleases, `--tray` adds the tray, `--method` chooses the method, and `--dry-run` shows the plan without downloads or changes. It shows the exact commands it runs as root, through `sudo` when you are not root, and asks first; without a terminal it needs `--yes`. Every repository key and the signed release manifest are checked against keys pinned in `rvs` before anything is installed, and no option or environment variable adds a key; until a release pins the Mesh keys, it stops with `MeshKeyNotPinned`. An installed client is left alone, with its upgrade command. Windows and macOS are not supported yet. `rvs mesh up` points to `rvs mesh install` when the Mesh client is missing.
- The Claude Code hook denies `git credential fill` and `approve` for a Git host, direct `git-credential-rvs` and `docker-credential-rvs` calls, commands and remote URLs that contain a Ravenstash token, and turning off `GIT_TRACE_REDACT` while git traces. When a `git` command names a Git host that git cannot sign in to, it suggests `rvs auth setup-git`.
- `rvs secrets`, a secrets management command group in a new "Secrets management" section of `rvs --help`, keeps the values of a project's environments in folders. Secrets management is in private beta: for an account without access, commands stop with `SecretsBetaAccessRequired` and exit status 1: "Secrets management is not turned on for ACCOUNT. Contact support@ravenstash.com." A command works on the project and environment given with `--project` and `--env`, or on those of the nearest `rvs.toml` link that you trusted on this computer; `--path` names a folder, and `--account` and `--profile` choose where to look. A group without a command, such as `rvs secrets folder`, prints its help and exits 0. Usage errors exit with status 2 and the code `UsageInvalid`. Root `--json` prints results and errors as JSON, and no JSON output holds a value.
- `rvs secrets init` links a directory to a project, environment, and folder in `rvs.toml`, which holds references only and is safe to commit. A link is used only once you trust that exact file on this computer: `init` trusts the file it writes, `init --trust` or a question in a terminal trusts one someone else wrote, and any change to the file needs trusting it again. In CI, `RVS_SECRETS_TRUST_LINK=1` skips the check. `init --clear` deletes the link, and `rvs secrets status` shows the credential, the link, and what commands select.
- `rvs secrets get KEY` shows a secret's details without reading its value, and `--plain` prints the value exactly as stored (`--version N` for an earlier one). On a terminal, the control characters of a value other than tab and line breaks are shown as escapes such as `\x1b`, with one warning that names the value, because a terminal acts on them: these include a carriage return without a line feed (`\x0d`) and the bidirectional controls that reorder text (`\u202e`). Redirect the output to get the exact bytes. `rvs secrets list`, `history`, and `example-env` read metadata only; `example-env` writes the keys with empty values, as a `.env.example` to commit.
- `rvs secrets set KEY` reads the value from a hidden prompt, `--stdin`, or `--file`, never from the command line, and `--template` stores a value that references other secrets as `${...}`. `delete`, `rollback`, `import`, `change revert`, and `folder delete` show what they will change, ask in a terminal (`--yes` otherwise), and then apply exactly that change; `set` asks only when the name matches a stored one in another case. `import` reads a dotenv, JSON, or YAML file of up to 1 MiB; existing keys need `--on-conflict skip|overwrite`.
- `rvs secrets export` writes dotenv, `dotenv-export`, JSON, YAML, or a Kubernetes Secret manifest, to standard output or with `-o FILE` to a file only you can read, and `--format github-env` adds the secrets to the later steps of a GitHub Actions job and masks each value in its log. `--key KEY` exports chosen secrets. On a terminal, `export` shows control characters as `get --plain` does; a file or a pipe receives the exact bytes.
- `rvs secrets run -- PROGRAM` starts a program with the secrets in its environment, without the credentials `rvs` signs in with, and ends with the program's exit status (127 or 126 when it cannot start). Names that load code or redirect tools, such as `NODE_OPTIONS` and `LD_PRELOAD`, are refused unless `--allow-env NAME` admits them. `--watch` checks revisions, not values, every 10 seconds (`--watch-interval`) and restarts the program when its secrets change.
- `rvs secrets folder list|create|rename|delete`, `rvs secrets include list|add|remove|move` (a folder also delivers the keys of the folders it includes), `rvs secrets change list|show|revert`, `rvs secrets project list|show|create`, and `rvs secrets environment list|create`.
- The Claude Code hook denies `rvs secrets get --plain`, `rvs secrets export`, a secret value on the command line, `rvs secrets init --trust`, the trusted-link store and `RVS_SECRETS_TRUST_LINK`, tracing `rvs`, and programs under `rvs secrets run` that print or read their environment. It asks before every other `rvs secrets` change and before `run --allow-env`, unless the plugin's `secrets_change_confirmation` option is `off`.

### Changed

- A command imports only its own command group, so `rvs --help`, shell completion, and every command start faster.
- The API requests of one command share one connection: `rvs` no longer opens a new TCP and TLS connection, and loads the certificate store again, for each request.
- `rvs art` refuses a Git repository reference (`in/cr_...`, `gn/cr_...`, or `cr_...`) as a target and points to `rvs code`.

## [0.23.1] - 2026-12-16

Detailed release notes: [Ravenstash CLI 0.23.1](docs/releases/0.23.1.md).

### Fixed

- After `install.sh` installs `rvs` in `~/.local/bin`, a new terminal finds it. On a new Mac that directory is not on `PATH`, so `rvs` was "command not found" after a successful installation, and the installer only printed "add ~/.local/bin to PATH". It now adds the directory to the startup file of your login shell, once, in a marked block: `~/.zprofile` for zsh and `~/.bash_profile` for bash on macOS, `~/.zshrc` or `~/.bashrc` on Linux, a `conf.d` file for fish, and `~/.profile` otherwise. Its last lines, after the banner, give the one `export` command that makes `rvs` work in the terminal that ran the installer; when the directory is already on `PATH`, it says nothing about `PATH`. Set `RVS_INSTALL_NO_MODIFY_PATH=1` to keep the previous behavior. System installations and the APT package are unchanged.

## [0.23.0] - 2026-12-16

Detailed release notes: [Ravenstash CLI 0.23.0](docs/releases/0.23.0.md).

### Added

- `rvs art audit [PATH ...]` audits a project's npm and PyPI dependencies against the repository or mirror selected for each format. It reads `package-lock.json`, `npm-shrinkwrap.json`, `pnpm-lock.yaml`, `yarn.lock`, `uv.lock`, `poetry.lock`, `pylock.toml`, pinned `requirements.txt` files, installed `node_modules` and Python environments, or a CycloneDX SBOM (`--sbom`), and sends only package names and versions. Options: `--target` (a mirror target applies to its own format), `--format`, `--lockfile`, `--env`, `--python`, `--recursive`, `--omit dev|optional`, and `--fail-on critical|high|moderate|low|blocked|none`. It exits 1 for findings and 2 when a format could not be audited or setup stops the audit; root `--json` returns one result per format.
- `rvs npm audit` and `npm audit fix` work against Ravenstash npm addresses. The check runs on the Ravenstash side, so every `rvs` release and plain `npm` configured for Ravenstash get it.

### Fixed

- `install.sh` installs `rvs` on a Mac without GnuPG or Homebrew. It used to stop with "GnuPG is required to authenticate rvs releases" on a clean macOS installation. On macOS it now checks the same OpenPGP signature of the release checksum inventory with the system OpenSSL and a copy of the release key embedded in the installer, and it accepts only the signature format that releases use. Linux is unchanged. ([#96](https://github.com/rvstash/ravenstash-cli/issues/96))

## [0.22.0] - 2026-12-13

### Added

- CI federation: a CI job signs in without a stored Ravenstash secret. Set `RVS_WORKLOAD` to a workload reference (`wk_...`) and `rvs` exchanges the job's OIDC token, from `RVS_OIDC_TOKEN` or the GitHub Actions token request, for a 15-minute workload session held only in memory. It is exchanged when a command first needs it and again once when it expires. `RVS_OIDC_AUDIENCE` overrides the requested audience, which defaults to the API origin. `rvs` sends the token only to an API whose audience the token names; any other token stops with `OidcAudienceMismatch` before it leaves the job. This is the first release with CI federation.
- `RVS_AUTH=token` or `RVS_AUTH=oidc` pins how a job signs in. Conflicting variables, such as both `RVS_TOKEN` and `RVS_WORKLOAD`, stop the first command that needs a credential with exit status 78; temporary CI sign-in failures exit with 75.
- `rvs auth ci check` exchanges once and shows the account, workload, trust, provider, access ceiling, and authorization expiry, or the reason the job was refused, such as a trust denial with its `denial_ref`. `--json` prints the result on standard output and an error as JSON on standard error, with the Ravenstash API's error code, such as `WorkloadTrustDenied`, and its `details`.
- `rvs auth status --check` and `rvs auth storage doctor --check` show the same exchange result. `rvs auth status` reports the new session state `ci_federation` with the workload, how the OIDC token is obtained, and the audience, without exchanging.
- `rvs auth whoami` shows a CI workload as the actor, with its trust, provider, and access ceiling. Personal workloads are labelled "personal CI workload".

### Changed

- Wrapped tools no longer receive `RVS_OIDC_TOKEN`, `ACTIONS_ID_TOKEN_REQUEST_TOKEN`, or `ACTIONS_ID_TOKEN_REQUEST_URL`, in addition to `RVS_TOKEN`, so they cannot sign in through `rvs`. `npm publish --provenance` through `rvs` is not supported.
- `rvs auth login`, `rvs auth logout`, and `rvs account switch` refuse to run while `RVS_WORKLOAD` selects CI federation.
- The Claude Code hook also guards `RVS_AUTH`, `RVS_WORKLOAD`, `RVS_OIDC_TOKEN`, and GitHub's token-request variables, and reports the `ci_federation` session state.

### Fixed

- Ctrl-C during `rvs pip`, `uv`, `twine`, `python`, `npm`, `pnpm`, or `mvn` lets the tool finish its own cleanup and exit. `rvs` used to kill it a quarter of a second after the key press.
- When a wrapped tool dies from a signal, `rvs` dies from the same signal, so the shell reports what it would report without `rvs`. The native wrappers used to exit with 256 minus the signal number, and `rvs docker`, `helm`, and `oras` with 128 plus it. A signal that writes a core file gives 128 plus the signal number.
- After Ctrl-C, `rvs` dies from SIGINT instead of exiting with status 130, also when the key is pressed before a tool starts, so a shell loop or script stops as it does for other commands. On Windows it exits with `STATUS_CONTROL_C_EXIT` (`0xC000013A`), as console programs interrupted by Ctrl-C do.
- `rvs pip`, `uv`, `twine`, `python`, `npm`, `pnpm`, and `mvn` forward SIGTERM, SIGUSR1, and SIGUSR2 to the tool and wait for it. A SIGTERM used to end `rvs` and leave the tool running, and as PID 1 in a container `rvs` ignored `docker stop`. As PID 1, every wrapper now also reaps orphaned processes while the tool runs.
- `rvs docker`, `helm`, and `oras` deliver Ctrl-C and a terminal hangup to the tool once. The terminal already sends them to the tool, and `rvs` used to forward a second one. Without a terminal, as in CI or a background job, `rvs` forwards SIGINT, SIGQUIT, and SIGHUP; a SIGHUP or SIGINT that the caller ignores, for example under `nohup`, stays ignored for the tool.
- Ctrl-C during `rvs update --apply` lets APT, Homebrew, WinGet, or Nix stop on its own, then restores the previous version as after any failed install, and `rvs` dies from SIGINT. `rvs` used to kill the package manager a quarter of a second after the key press and skip the restore, so an interrupted Homebrew, WinGet, or Nix series change could leave no `rvs` installed.
- Root `--json` output and messages keep `:name:` sequences such as `:ok:` as text instead of turning them into emoji.
- In the Debian package and the portable Linux archives, tools started by `rvs` receive the caller's `LD_LIBRARY_PATH`, or none when the caller set none, instead of one that starts with the libraries bundled with `rvs`. This also covers the version check `rvs` runs before some tools, `pass`, `ldd`, and the package managers `rvs update` runs; the version check no longer receives `RVS_TOKEN` either.
- Package-tool commands such as `rvs npm` and `rvs pip`, `rvs update`, and `rvs runtime doctor` look up tools only in absolute `PATH` directories. On Windows, `rvs` used to run a tool of that name from the current directory first, which PowerShell never does; elsewhere, an empty or relative `PATH` entry could also select one.

Detailed release notes: [Ravenstash CLI 0.22.0](docs/releases/0.22.0.md).

## [0.21.0] - 2026-12-08

### Added

- `rvs art repo create --select` selects the new repository for the formats it was created with, as `rvs art mirror create --select` does for a mirror.

### Changed

- The README, quickstart, and command reference select mirrors with `rvs art select mirror:SOURCE` (or `custom-mirror:NAME`), the same command used for repositories.

### Deprecated

- `rvs art mirror select` is hidden from help and prints the equivalent `rvs art select mirror:SOURCE` (or `custom-mirror:NAME`) command on standard error. It still selects the mirror and will be removed in a later release.

### Fixed

- `rvs art repo create --account` creates the repository in the named account; the option was accepted but the acting account was used.

Detailed release notes: [Ravenstash CLI 0.21.0](docs/releases/0.21.0.md).

## [0.20.0] - 2026-12-06

### Added

- `rvs art usage` shows the account's artifact reads this period against its monthly allowance, when reads reset, and its total storage, in decimal units. When Ravenstash reports it, the total is split into private packages and images and remote cache. The storage limit is shown on the total when the plan counts the remote cache, and on the private packages and images line when it does not, with the remote cache marked as not counted. When a limit is reached it adds the billing link. `rvs --json art usage` returns the summary.
- When `rvs pip`, `uv`, `twine`, `python`, `npm`, `pnpm`, or `mvn` fails, `rvs` checks once, waiting at most 2.5 seconds, whether the target account has used its read allowance (or, for publishing, filled its storage) and then prints one line on standard error with the reset date and billing link. The tool's exit status never changes.

### Changed

- Updated the bundled httpx2 to 2.18.0, cryptography to 51.0.1, and idna to 3.21. On Linux, HTTPS connections that use the system certificate store now apply the same strict X.509 checks as Python's default TLS context, which `SSL_CERT_FILE` and `SSL_CERT_DIR` already used. A proxy or private certificate authority that issues certificates without the extensions those checks require will be refused. Following a redirect to a different origin no longer forwards a `Proxy-Authorization` header.
- A refusal by the account's plan prints Ravenstash's explanation followed by its code, such as `(ArtifactReadLimitExceeded)`, instead of `HTTP 403 Code: message`. An error whose message only repeats its code no longer prints the code twice. With root `--json`, API errors also carry `http_status`, `code`, and `details`.

### Fixed

- `rvs runtime install node` works on Windows, macOS, and Linux systems without GnuPG. It used to stop with "Node.js installation requires gpgv" on a clean Windows or macOS machine. `rvs` now checks the signature of the Node.js release's `SHASUMS256.txt` itself, against the same pinned Node.js release keyring, and accepts the same releases `gpgv` did. Like `gpgv`, it trusts a key or subkey of that keyring only when its self-signatures, subkey bindings, and signing-subkey back-signatures verify. When the check fails, the error now says why, for example when a release was signed by a key outside the pinned keyring.

Detailed release notes: [Ravenstash CLI 0.20.0](docs/releases/0.20.0.md).

## [0.19.0] - 2026-12-03

### Added

- `rvs integration claude-code hook`, the hook command of the Ravenstash plugin for Claude Code. It reads a Claude Code hook event on stdin. For package installs in the Bash tool, it gives the matching `rvs` command (`pip`, `uv`, `npm`, `pnpm`, `python -m build`, `mvn`, and their launchers such as `npx` and `uvx`). It denies commands that would print a Ravenstash credential or change how it is stored. At session start it reports the local session state. It makes no network call and reads no credential. `rvs integration` is hidden from `rvs --help`; see `rvs integration --help`.
- `rvs pip --rvs-python PYTHON` runs `PYTHON -m pip` instead of the first `pip` on `PATH`, so an install lands in the environment of the interpreter you name. `PYTHON` is a path, such as `.venv/bin/python`, or a command on `PATH`, such as `python3`. Everything else works as in `rvs pip`.

### Changed

- Commands that run code get a 15-minute credential instead of a four-hour one, because the program they start keeps it in its environment for the whole run: `rvs uv run`, `rvs uv tool run`, `rvs npm exec` (and `npm x`), `rvs npm init PACKAGE` (and `npm create`), `rvs pnpm dlx`, `rvs pnpm create`, `rvs pnpm exec`, and the `run`, `test`, `start`, `restart`, and `stop` script commands of `rvs npm` and `rvs pnpm`. A run that lasts longer than 15 minutes and then tries to download again gets a 401 from Ravenstash. Installs and every other command keep four hours.

### Fixed

- A `--` separator now reaches the native tool where you put it in `rvs pip`, `uv`, `twine`, `python`, `npm`, `pnpm`, and `mvn` (not yet in `rvs docker`, `helm`, or `oras`), as in `rvs uv run pytest -- -k foo`. A `--` right after the wrapper's options still only ends them. `rvs npm exec -- eslint --fix` used to run `npm exec eslint --fix`, so npm read `--fix` as its own option. The wrapper adds its options before the `--` and leaves everything after it alone, including `--rvs-*` options and the program's own `--registry` or `--index-url`.
- A `--help` after the tool's first argument now reaches the tool: `rvs uv run pytest --help` used to show the help of `rvs uv` instead of pytest's.
- `rvs uv` asks for publishing access only for `uv publish`. A package or program named `publish`, as in `rvs uv add publish` or `rvs uv run -- twine publish`, used to make the command ask for a publishing confirmation and publishing access.

Detailed release notes: [Ravenstash CLI 0.19.0](docs/releases/0.19.0.md).

## [0.18.0] - 2026-12-03

### Added

- `rvs auth status` and its `--json` output show the profile's session state: `ready`, `signed_out`, `store_locked`, `store_unreachable`, `store_read_only`, or `token_env`. A command stopped by its credential store prints the state and the fix and exits with status 69; with `--json`, the error includes `session_state` and `credential_store`.
- `rvs auth storage set keyring|file|vault` moves the current profile's session (or the one named with `--profile`) to another store without signing in again.

### Changed

- **`rvs auth storage set STORE` now moves the current profile's session.** It used to set the store for future logins, which is now `rvs auth storage set STORE --default`. Update scripts that relied on the old meaning.
- `rvs auth login` keeps the session in the OS keyring whenever one exists, and otherwise in an obfuscated file only your user can read (`~/.rvs/credentials.json`, with its key in `~/.rvs/credentials.key`), with no prompt. It no longer offers to set up the rvs vault or asks you to type `STORE PLAINTEXT`. The vault stays available with `--credential-store vault` or `rvs auth storage set vault`.
- A locked, unreachable, or read-only credential store is never replaced by another store, during a refresh or any other command. A locked Linux keyring stops a login without a terminal on the desktop instead of falling back to the file. When `~/.rvs` cannot be written, as in some sandboxes, `rvs` keeps using a valid access token and then stops with `store_read_only` instead of failing.
- `RVS_CREDENTIAL_STORE` chooses a store only for a profile that has none yet; naming another store for a profile that has one is an error. `plaintext` is accepted as another name for `file`.
- Secret Service calls on Linux are limited to 3 seconds, and no command prompts without a terminal.
- `rvs auth storage doctor` shows the profile's store and session state, the store a new login would choose, and each store's trade-off.
- `rvs auth login --duration` help and `rvs auth status` describe the session as ending after that long without use.
- The first command of this release upgrades local credential storage. Each profile keeps its store, including the vault; profiles that followed the global default are pinned to the store their session is in first. A global default of `vault` or `pass` becomes `auto`, and `plaintext` becomes `file`, with a one-line notice; this only affects future logins of new profiles. `credentials.plaintext.json` is converted to the credential file and removed after a verified read; on Windows, its sessions move to Credential Manager. Vault and pass profiles get a one-time notice. The upgrade is recorded in `~/.rvs/credential-storage-version`. Earlier releases cannot use a session in the credential file: before going back to one, move that session with `rvs auth storage set keyring` (or `vault`), or remove its profile with `rvs profile delete NAME`.
- Updated the bundled httpx2 to 2.17.0 and cryptography to 51.0.0. No command, option, or output changes.

### Deprecated

- The `pass` store: existing sessions keep working, and `rvs auth status` and `rvs auth storage doctor` recommend moving them with `rvs auth storage set`. A later release moves them automatically.
- `rvs auth storage setup` and `--allow-insecure-storage`, which are no longer needed. In this release, `rvs auth storage setup --store STORE` still prepares the store and makes it the default for new logins, and `--allow-insecure-storage` is accepted and ignored.

### Fixed

- On macOS, a command without a terminal no longer waits forever when the Keychain asks whether a newly updated `rvs` may use its entries: it stops with `store_locked` and says to run `rvs auth status` in a terminal and choose Always Allow. In a terminal, `rvs` says what the dialog is for. macOS asks after every update because `rvs` builds are not signed yet.
- From a terminal on the desktop, a locked Linux keyring shows its unlock dialog once per command. If the dialog fails or is dismissed, the command stops with `store_locked` instead of reporting an unreachable keyring and an error from cleaning up its store check.
- `rvs auth login` stopped by a locked or unreachable keyring exits with status 69 and reports `session_state` with `--json`, like any other command a store stops.
- A locked rvs vault or Linux keyring no longer gives the unlock instruction twice.
- `rvs profile rename` removes the old profile's session from the store it was in; the renamed profile keeps that store for its next login.
- Two profiles refreshing at the same time can no longer lose a rotated sign-in in the credential file, which used to make the server end that session.
- The native bundles include the license files of the bundled packaging and typing_extensions libraries, like those of every other bundled library.

Detailed release notes: [Ravenstash CLI 0.18.0](docs/releases/0.18.0.md).

## [0.17.0] - 2026-11-25

### Added

- A personal account signed in with `rvs auth login` installs public packages right away: when nothing is selected for pypi, npm, or maven, reads through `rvs pip`, `rvs uv`, `rvs python -m build`, `rvs npm`, `rvs pnpm`, and `rvs mvn` use the account's default Ravenstash-provided mirror of that format, and `rvs` names it on standard error. It never applies to publishing or deletion, organization accounts, `RVS_TOKEN` automation, OCI content, or the address, setup, and token commands, and a deleted mirror is never recreated.
- `rvs art clear --format FORMAT` clears the selection of the named formats only.

### Changed

- `rvs art select` keeps one repository or mirror per format. Without `--format` it selects the target for every format the target has; `--format`, repeated or comma-separated, selects only the named formats. Formats the target lacks keep their selection, so selecting a mirror no longer replaces the repository used for other formats. `rvs art mirror select` and `rvs art mirror create --select` select the mirror for its one format.
- `rvs art status` and `rvs status` show one line per format: its selection, the default mirror used automatically, or `not selected`. With `--json`, `rvs art status` adds a `formats` object and `rvs status` adds `targets.artifacts_by_format`, each with one `target`, `type`, and `source` entry per format. The earlier single-target fields remain and are filled only when one target is selected for every selected format.
- `rvs art mirror create` reports the account's existing mirror of a source instead of failing, and `--format` uses the source Ravenstash marks as the default for that format.
- `rvs docker`, `rvs helm`, and `rvs oras` explain how to choose a private repository with the oci format when none is selected.
- The configuration file moves to schema 2 the first time this release reads it, and the original is kept as `config.toml.schema-1.bak`. A selection with a format keeps that format; a repository selection without one is kept for every format, as before, until you select the repository again. Earlier releases refuse the upgraded file; restore the backup to use one.

### Fixed

- The command reference no longer claims that `rvs art select --format` stored the format: before this release it only checked that the format was enabled.

Detailed release notes: [Ravenstash CLI 0.17.0](docs/releases/0.17.0.md).

## [0.16.1] - 2026-11-24

### Changed

- macOS 15 is now the oldest supported macOS on Apple Silicon, as it already was on Intel. GitHub no longer provides macOS 14 runners, so releases can no longer be certified on it. The installer and `rvs update` do not check the macOS version, and existing macOS 14 installations are not blocked.
- Updated the bundled httpx2 to 2.16.2, Typer to 0.28.0, Click to 8.5.1, PyYAML to 6.0.4, and packaging to 26.4, and refreshed the libraries they depend on. No command, option, or output changes.

### Removed

- The Nix flake no longer provides a package for Intel Macs (`x86_64-darwin`). Nixpkgs 26.05 is the last Nixpkgs release for Intel Macs, and Nix 2.36 is no longer released for them. On an Intel Mac, install the signed portable archive with `install.sh`. An existing Nix installation on an Intel Mac keeps its current release: `rvs update --apply` cannot install a newer one there and restores the installed release.

### Fixed

- The Linux and macOS installer retries a download up to three times when the connection drops or is reset, instead of failing the installation on the first network error. HTTP errors such as a missing release still fail at once.

Detailed release notes: [Ravenstash CLI 0.16.1](docs/releases/0.16.1.md).

## [0.16.0] - 2026-10-17

### Added

- `rvs python -m build` runs pypa/build with temporary read access, so build requirements come from the selected repository. Pair it with `rvs twine upload dist/*`. Other Python commands are refused.
- `rvs pnpm` runs pnpm with temporary access to a Ravenstash npm repository, like `rvs npm`: installs read from the repository, and `publish` (including `pnpm -r publish`), `dist-tag`, `deprecate`, and `unpublish` use its publish address after the same confirmations. It works with pnpm 9 through 12, whose configuration channels differ, and the repository it selects takes precedence over a project `.npmrc` or `pnpm-workspace.yaml`. `rvs` warns when `package.json` pins another pnpm version, which pnpm would download from the selected repository, and when a pnpm lockfile or workspace setting names other sources. `rvs art native config pnpm` prints a manual setup.

### Fixed

- Old-client version checks run outside the project directory, so a `packageManager` pin no longer makes pnpm download another version just to report its own.

Detailed release notes: [Ravenstash CLI 0.16.0](docs/releases/0.16.0.md).

## [0.15.1] - 2026-10-12

### Changed

- Updated the bundled libraries: Click 8.5.0, Typer 0.27.3, httpx2 2.13.1, cryptography 50.0.2, and idna 3.20. No command, option, or output changes.

Detailed release notes: [Ravenstash CLI 0.15.1](docs/releases/0.15.1.md).

## [0.15.0] - 2026-10-11

### Added

- First public release of the Ravenstash CLI. `rvs`, also installed under its full name `ravenstash`, signs in to Ravenstash, selects a personal or organization account, and works with private repositories for PyPI, npm, Maven, and OCI content (container images and Helm charts).
- Sign-in with the browser device flow, named profiles, and tokens for automation through `RVS_TOKEN`. Secrets stay in the operating system keyring or an encrypted vault; `~/.rvs/config.toml` holds only non-secret profile data.
- Repository and private-mirror management: list, create, select, inspect package sources, and print native addresses and setup snippets for each package tool.
- Package management: list packages, versions, and files; yank and deprecate versions; manage package tags and npm dist-tags; delete versions and OCI content into the repository trash; manage OCI paths, manifests, and tags.
- Package-tool commands that run pip, uv, Twine, npm, Maven, Docker, Helm, and ORAS with short-lived Ravenstash access, so no credential is written to a project file. Publishing commands show the account, repository, and files before asking for confirmation.
- Short-lived access tokens for native tools with `rvs art token mint`, and a Docker credential helper, `docker-credential-rvs`.
- Package security evidence: upload SBOMs and dependency lock evidence for a package version, and download analysis reports.
- Local Python, Node.js, and Java runtimes with `rvs runtime`.
- Signed releases for Linux amd64 and arm64 (Debian packages, glibc and musl portable archives), macOS Intel and Apple Silicon, Windows x64 and ARM64, and Nix. `rvs update` verifies the signed release channel and installs the latest release in the rolling `v0` channel; `rvs update --to 0.MINOR` installs the latest patch of one minor line without pinning it.
- A configuration written by a pre-release version of `rvs` is not migrated: `rvs` leaves it untouched and asks you to run `rvs profile delete --all` and sign in again.

Detailed release notes: [Ravenstash CLI 0.15.0](docs/releases/0.15.0.md).

[Unreleased]: https://github.com/rvstash/ravenstash-cli/compare/v0.23.1...HEAD
[0.23.1]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.23.1
[0.23.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.23.0
[0.22.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.22.0
[0.21.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.21.0
[0.20.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.20.0
[0.19.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.19.0
[0.18.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.18.0
[0.17.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.17.0
[0.16.1]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.16.1
[0.16.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.16.0
[0.15.1]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.15.1
[0.15.0]: https://github.com/rvstash/ravenstash-cli/releases/tag/v0.15.0

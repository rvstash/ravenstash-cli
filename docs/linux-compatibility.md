# Platform compatibility policy

Ravenstash treats platform support as an installation, runtime, credential-storage, update, and native-client contract. Binary support is gated on native artifacts for the following targets:

| Operating system | Architectures | Artifact and install path |
| --- | --- | --- |
| Linux with glibc 2.28+ | amd64, arm64 | signed APT package and portable archive |
| Linux with musl, including Alpine | amd64, arm64 | signed portable archive |
| macOS 15+ | Intel, Apple Silicon | checksummed portable archive; `install.sh` |
| Windows 11 | x64, ARM64 | checksummed ZIP; `install.ps1` |
| NixOS and Nix on Linux | x86_64, aarch64 | flake package |
| Nix on macOS | Apple Silicon | flake package; Intel Macs use the portable archive |
| WSL2 | x86_64, aarch64 | matching Linux path |

Path-aware CI tests source on native Linux, macOS, and Windows runners and builds one Ubuntu 20.04 baseline package when runtime or packaging inputs change. Nix checks run only when Nix or dependency inputs change. The scheduled or manual platform-certification workflow builds the frozen bundle on native Linux, macOS, and Windows runners for both architectures and on Alpine musl, and exercises real managed-runtime downloads there. One release workflow builds isolated native artifacts from one exact source commit, assembles one collision-free checksum inventory, creates keyless Sigstore provenance for that complete inventory, and publishes those same bytes without rebuilding them. Maintainers can also build selected targets from an exact commit as an unsigned, seven-day Actions artifact without publishing.

Passing compatibility CI establishes that the source and release bundles run on the target hosts. Public support begins only when the exact release artifacts also pass integrity, installation, and clean-system certification. This prevents an evaluated Nix output, a smoke-test bundle, or inherited Linux coverage from being presented as a certified release for Nix, macOS, Windows, or WSL.

The glibc artifacts are built on Ubuntu 20.04. Each glibc build installs the Debian package on a clean Ubuntu 20.04 image and runs it, and smoke-tests the portable archive in the build environment, including unpacking it the way `rvs update` does. A stable release also installs the published package from the public APT repository on Ubuntu 20.04 for amd64 and arm64. The repository's workflows exercise no other glibc distribution. Debian packages are published for both amd64 and arm64 in the same signed channel.

`RVS_GITHUB_TOKEN` is optional and can raise GitHub API limits for installer downloads. It is passed in an HTTP authorization header and is never placed in a child process argument.

## Credential storage

`rvs auth login` keeps each profile's session in one store and saves the choice in the profile. Without `--credential-store`, it uses the OS keyring when one exists and an obfuscated credential file only where none exists.

- macOS uses Keychain and Windows uses Credential Manager through Python Keyring.
- Linux desktops use Secret Service providers such as GNOME Keyring or KWallet. Every Secret Service call has a 3-second limit; the first one that runs out disables the keyring for the rest of the command, which then stops with `store_unreachable`. WSL never probes the Secret Service automatically.
- A Linux keyring that exists but is locked is never treated as missing. In a terminal of a desktop session (with `DISPLAY` or `WAYLAND_DISPLAY`), its own unlock dialog may appear; otherwise, including over SSH, `rvs` stops and asks you to unlock it, and never falls back to the file. Checking whether the keyring is locked never creates or unlocks a keyring.
- Without any keyring (no D-Bus session: WSL, servers, containers, SSH sessions without a desktop session), the session goes to `~/.rvs/credentials.json`, encrypted with a random key kept next to it in `~/.rvs/credentials.key`. Both are readable only by your user, so this is obfuscation rather than protection. Every write holds a file lock, so parallel commands never lose a rotated sign-in.
- The rvs vault is an opt-in, passphrase-protected store whose in-memory agent uses a protected Unix socket. It is not offered on Windows.
- `pass` is deprecated. Existing sessions keep working until they are moved with `rvs auth storage set`.
- `RVS_TOKEN` works without a credential store for CI and other headless use.
- No command prompts without a terminal, and `rvs` refreshes a session only when its store can keep the new token.

Platform certification runs `rvs auth storage doctor` against the real credential store on macOS and Windows runners and against an unlocked GNOME Keyring Secret Service session on Linux. It also certifies the automatic choice on every runner (keyring on macOS, Windows, and an unlocked Linux desktop session; the file without a session bus), that a locked Secret Service stops a login without a terminal instead of using the file, and the credential file under concurrent writers. Unit tests own store selection, moves between stores, refresh locking, vault behavior, and the upgrade from earlier releases, but do not replace that host-level certification.

## Managed runtimes and native clients

Python runtime installation selects python-build-standalone assets for Linux glibc, Linux musl, macOS, and Windows on both architectures. Java selects the corresponding Temurin build. Node.js supports the official Linux glibc, macOS, and Windows archives. `rvs` checks the release's signed `SHASUMS256.txt` against a pinned copy of the Node.js release keyring itself, so no GnuPG installation is needed. On every musl system, including Alpine on amd64 and arm64, install Node.js through the system package manager or another version manager; `rvs` resolves it from `PATH`.

Native pip, uv, twine, `python -m build`, npm, pnpm, Maven, Docker, Helm, and ORAS wrappers inherit terminal I/O and use temporary credentials. Windows uses native executable suffixes and command shims. If Windows policy prevents directory symlinks, the Docker context and plugin metadata are copied into the temporary overlay instead.

The wrappers favor broad compatibility and do not reject a native client because it is old. `rvs` warns below these advisory versions, then continues the command: pip 23.0, uv 0.4.30, Twine 4.0.2, npm 10.0, pnpm 10.0, Maven 3.9.0, Docker 25.0.2, Helm 3.8.0, and ORAS 1.1.0. Version detection is best-effort; an unavailable, failed, timed-out, or unparseable probe does not block execution. The advisory levels identify clients that predate relevant protocol controls, maintained upstream lines, or security fixes.

## Update boundaries

Pre-1 releases share one rolling `v0` channel across APT, portable, Homebrew, WinGet, and Nix installations. Plain `rvs update` advances to the newest stable `v0` release. `rvs update --to 0.MINOR` is a one-shot selector for the latest stable patch in that minor line; it does not create a persistent pin. Portable Linux, Alpine/musl, macOS, and Windows installations authenticate the signed channel manifest and release checksum inventory before staging the native bundle. POSIX activation switches one version pointer atomically. Windows uses a detached helper after the running executable exits. Nix, Homebrew, and WinGet remain package-manager-owned, so `rvs` delegates replacement instead of writing into their stores. Homebrew and WinGet use one major-channel package and reject exact-minor selection without mutating package state; the portable path supports it. Their manifests are generated release artifacts; these package-manager paths are not generally available until the manifests are published in the external catalogs. The supported macOS and Windows installers therefore remain portable. For tag-pinned Nix installs, `rvs` replaces only the `ravenstash-cli` profile element with the selected immutable release tag and attempts to restore the prior tag if installation fails.

## Additional platforms

FreeBSD, OpenBSD, NetBSD, Linux armv7, and Linux RISC-V remain source-compatible evaluation targets rather than supported binary promises. Promoting one requires a native, repeatable builder, secure credential-store behavior, signed installation and updates, and the same packaged native-client certification. PyInstaller does not test those BSD targets upstream, so a successful one-off build is insufficient.

Review this matrix at least quarterly and before changing the Python, PyInstaller, cryptography, or keyring baselines. A target becomes supported only after its release artifact and clean-system certification pass. Apple notarization and Windows Authenticode are deferred; their absence must remain explicit in installation and compatibility documentation.

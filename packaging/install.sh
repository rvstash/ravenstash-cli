#!/usr/bin/env bash
set -euo pipefail

# The caller's PATH decides whether the installed commands need a PATH entry.
readonly caller_path="${PATH:-}"
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin:${PATH:-}"

# This script runs standalone, so it embeds the release identity that
# packaging/identity.env defines; the test suite keeps the two in agreement.
readonly repository_url="https://releases.ravenstash.com/ravenstash/apt"
readonly github_repository="rvstash/ravenstash-cli"
readonly github_release_url="https://github.com/${github_repository}/releases/download"
readonly package_name="ravenstash-cli"
readonly asset_stem="ravenstash-cli"
readonly release_version="0.24.0"
readonly compatibility_channel="v0"
readonly keyring_name="ravenstash-cli.gpg"
readonly signing_key_url="${repository_url}/${keyring_name}"
readonly signing_key_fingerprint="3B7C20FC370D1A7C813DF3A2E9679F951AD8BAA0"
# macOS ships no GnuPG, so there the installer checks the same release
# signatures with the system OpenSSL and this RSA form of the pinned key, which
# the test suite keeps equal to the key with the fingerprint above.
readonly signing_key_rsa_bytes="512"
readonly signing_key_pem="-----BEGIN PUBLIC KEY-----
MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMIICCgKCAgEA2j+qF7rmW0/c7NP0GzAh
4ri7UcoVs/10+C+lpc1JNwTM8TLWu4XWbQGIcN8XrEd7uy+QAdjOJ76v+VR5YOdc
WausQ+99rpp19872PdDjIqSduJAOK6PMSoCqrkWOzdZz7wSri+l04xwFI02ajDcC
oSu+mVNoXpf7rkXfsnABuEbFjxH5Xv2QsD/w/cgH1Yc9FE2MeyaoLqzwzRqBKtrx
KVOQ5nqZo5iw8hcbGJBz27p1j2dfoNQzKxGyM/5ECEsmrrIid6kmJYAQ4WJ44a0f
SQhdaQ04fq18XTndIRzMdrNrIOOhH/s/IvXTFxETLOiQ8svMm37v2bcssJFNpq9V
HKYemqXsci3zhdxF4xWw6YUR5cCEuI8EJH0hEhXItD2n3U0YKJyS4Oxj8iSD0ARO
EwY67BpvXgVIvSnRsE3S9y67bkejMWOsdeJWeXVdEHYpDv+A3MPAZ7w01VqhzJcy
C/w1h72TNteChLL1qFHr6kmQH58ad2waukCFtqzFKdHVgMUc/6bG+bNbh9VQ9nH0
sQF1TsLAKTGJkKnxQpOaTpr3Ub7QYULfbpjxorhWOUNTlbGncAvEYuKDcBX1N7qd
SdWDmESzzRPs1pu1q9j16QH8uD7HIqt9PP7rOQk0KfhaAFQAtBQcxbDnFUx86Uh7
+sASxY4sstk/FJLtyAfYKWUCAwEAAQ==
-----END PUBLIC KEY-----"
readonly keyring_path="/etc/apt/keyrings/${keyring_name}"
readonly source_path="/etc/apt/sources.list.d/ravenstash-cli.list"
readonly receipt_name="ravenstash-cli-install.json"
machine_architecture="$(uname -m)"
readonly machine_architecture
case "$machine_architecture" in
  x86_64 | amd64) readonly package_architecture="amd64" ;;
  aarch64 | arm64) readonly package_architecture="arm64" ;;
  *) readonly package_architecture="unsupported" ;;
esac
readonly expected_source="deb [arch=${package_architecture} signed-by=${keyring_path}] ${repository_url} ${compatibility_channel} main"
readonly repair="${RVS_INSTALL_REPAIR:-0}"
readonly portable_installer_api="1"
readonly install_method="${RVS_INSTALL_METHOD:-auto}"
readonly selected_release_version="${RVS_INSTALL_VERSION:-${release_version}}"
# Exposed for CI setup tooling, which authenticates the installer before reading
# this compatibility contract.
: "$portable_installer_api"

say() {
  printf 'rvs installer: %s\n' "$*"
}

print_success_banner() {
  if [[ "${RVS_INSTALL_NO_BANNER:-0}" == "1" ]]; then
    return
  fi

  cat <<'RAVENSTASH_BANNER'

  █████████████████████████▄▄▄
  █████████████████████████████▄▄
  ████████████████████████████████▄
  █████████████████████████████████▄
  ██████████████████████████████████▄
  ███████▀▀▀▀▀      ▀▀███████████████▄
  ████████▀      ▄▄▄▄   ▀▀▀███████████
  ██████▀         ▀▀         ▀████████
  ████▀                  ▄▄▄▄▄▄███████
  ███▀               ▄███████████████▀
  ██▀               ████████████████▀
  ▀▀               ▄███████████████▀
                   ▀█████████████▀
                    ██████████▀▀
                     █████████
                      ▀████████▄
                       ▀████████▄
                        ▀████████▄
                          █████████
                           ▀▀███████
                                ▀▀▀██▄

              RAVENSTASH
       CLI installed successfully
RAVENSTASH_BANNER
}

fail() {
  printf 'rvs installer: error: %s\n' "$*" >&2
  exit 1
}

case "$install_method" in
  auto | portable) ;;
  *) fail "RVS_INSTALL_METHOD must be auto or portable" ;;
esac
if [[ -n "${RVS_INSTALL_VERSION:-}" ]]; then
  [[ "$install_method" == "portable" ]] \
    || fail "RVS_INSTALL_VERSION requires RVS_INSTALL_METHOD=portable"
  [[ "$selected_release_version" =~ ^([0-9]+)\.([0-9]+)\.([0-9]+)(rc[1-9][0-9]*)?$ ]] \
    || fail "RVS_INSTALL_VERSION must be a stable or release-candidate version"
  # 0.15.0 is the first published release; no earlier version has assets.
  (( BASH_REMATCH[1] > 0 || BASH_REMATCH[2] >= 15 )) \
    || fail "RVS_INSTALL_VERSION must be 0.15.0 or later; 0.15.0 is the first published release"
fi

has_os_family() {
  local candidate="$1"
  [[ " ${ID:-} ${ID_LIKE:-} " == *" ${candidate} "* ]]
}

as_root() {
  if [[ "${EUID}" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    fail "this installation step needs root; run as root or install sudo"
  fi
}

verify_signing_key() {
  local key="$1"
  local actual_fingerprint
  actual_fingerprint="$(
    gpg --batch --with-colons --import-options show-only --import "$key" 2>/dev/null \
      | awk -F: '$1 == "fpr" { print $10; exit }'
  )"
  if [[ "$actual_fingerprint" != "$signing_key_fingerprint" ]]; then
    fail "the downloaded signing key has an unexpected fingerprint"
  fi
}

# Verifies a detached OpenPGP signature with OpenSSL alone, for systems without
# GnuPG. It accepts only what the release workflow writes: one v4 signature
# packet over a binary document, made by an RSA key with SHA-512. That signature
# signs the document followed by the packet's hashed fields and the v4 trailer
# (RFC 9580, section 5.2.4), and its value is the PKCS #1 v1.5 signature that
# `openssl dgst -verify` checks once it is left-padded to the key's size. As
# with gpgv, the pinned key is the trust decision and key expiry is not checked.
verify_signature_with_openssl() {
  local openssl="$1"
  local public_key="$2"
  local key_bytes="$3"
  local document="$4"
  local armored="$5"
  local work="$6"
  local -a octets
  local count ctb tag header length offset hashed_length unhashed_offset
  local mpi_offset bits signature_length trailer shift

  mkdir -p "$work" || return 1
  # Keep the base64 body: drop the armor headers, the checksum, and the end line.
  LC_ALL=C tr -d '\r' <"$armored" | LC_ALL=C awk '
    state == 0 && $0 == "-----BEGIN PGP SIGNATURE-----" { state = 1; next }
    state == 1 && $0 ~ /^[ \t]*$/ { state = 2; next }
    state == 1 { next }
    state == 2 && $0 == "-----END PGP SIGNATURE-----" { state = 3; exit }
    state == 2 && /^=/ { next }
    state == 2 { print }
    END { if (state != 3) exit 1 }
  ' >"${work}/signature.b64" || return 1
  "$openssl" base64 -d -in "${work}/signature.b64" -out "${work}/signature.pgp" 2>/dev/null \
    || return 1
  read -r -a octets <<<"$(od -A n -v -t u1 "${work}/signature.pgp" | tr -s ' \n' '  ')" \
    || true
  count="${#octets[@]}"
  (( count >= 12 )) || return 1

  ctb="${octets[0]}"
  (( ctb & 0x80 )) || return 1
  if (( ctb & 0x40 )); then
    tag=$(( ctb & 0x3f ))
    length="${octets[1]}"
    if (( length < 192 )); then
      header=2
    elif (( length < 224 )); then
      header=3
      length=$(( (length - 192) * 256 + octets[2] + 192 ))
    elif (( length == 255 )); then
      header=6
      length=$(( octets[2] << 24 | octets[3] << 16 | octets[4] << 8 | octets[5] ))
    else
      return 1
    fi
  else
    tag=$(( ctb >> 2 & 0x0f ))
    case $(( ctb & 3 )) in
      0) header=2; length="${octets[1]}" ;;
      1) header=3; length=$(( octets[1] << 8 | octets[2] )) ;;
      2) header=5; length=$(( octets[1] << 24 | octets[2] << 16 | octets[3] << 8 | octets[4] )) ;;
      *) return 1 ;;
    esac
  fi
  # Exactly one packet: a signature, version 4, binary document, RSA, SHA-512.
  (( tag == 2 && length >= 10 && header + length == count )) || return 1
  offset="$header"
  (( octets[offset] == 4 && octets[offset + 1] == 0 )) || return 1
  (( octets[offset + 2] == 1 && octets[offset + 3] == 10 )) || return 1
  hashed_length=$(( 6 + (octets[offset + 4] << 8 | octets[offset + 5]) ))
  unhashed_offset=$(( offset + hashed_length ))
  (( unhashed_offset + 2 <= count )) || return 1
  # Skip the unhashed fields and the two-octet digest prefix.
  mpi_offset=$(( unhashed_offset + 2 + (octets[unhashed_offset] << 8 | octets[unhashed_offset + 1]) + 2 ))
  (( mpi_offset + 2 <= count )) || return 1
  bits=$(( octets[mpi_offset] << 8 | octets[mpi_offset + 1] ))
  signature_length=$(( (bits + 7) / 8 ))
  (( signature_length > 0 && signature_length <= key_bytes )) || return 1
  (( mpi_offset + 2 + signature_length == count )) || return 1

  dd if="${work}/signature.pgp" of="${work}/signed-fields" bs=1 \
    skip="$offset" count="$hashed_length" 2>/dev/null || return 1
  trailer='\0004\0377'
  for shift in 24 16 8 0; do
    trailer="${trailer}\\0$(printf '%03o' $(( hashed_length >> shift & 255 )))"
  done
  printf '%b' "$trailer" >"${work}/trailer" || return 1
  : >"${work}/signature.raw"
  if (( signature_length < key_bytes )); then
    dd if=/dev/zero of="${work}/signature.raw" bs=1 \
      count=$(( key_bytes - signature_length )) 2>/dev/null || return 1
  fi
  dd if="${work}/signature.pgp" bs=1 skip=$(( mpi_offset + 2 )) \
    count="$signature_length" 2>/dev/null >>"${work}/signature.raw" || return 1

  cat "$document" "${work}/signed-fields" "${work}/trailer" \
    | "$openssl" dgst -sha512 -verify "$public_key" -signature "${work}/signature.raw" \
      >/dev/null 2>&1
}

# The startup file of the user's login shell, after Homebrew's split: macOS
# terminals start login shells, which read ~/.zprofile or ~/.bash_profile, and
# Linux terminals start interactive shells, which read ~/.zshrc or ~/.bashrc.
shell_startup_file() {
  local shell_name="${SHELL:-}"
  shell_name="${shell_name##*/}"
  case "$(uname -s):${shell_name}" in
    Darwin:zsh) printf '%s\n' "${ZDOTDIR:-${HOME}}/.zprofile" ;;
    Darwin:bash) printf '%s\n' "${HOME}/.bash_profile" ;;
    *:zsh) printf '%s\n' "${ZDOTDIR:-${HOME}}/.zshrc" ;;
    *:bash) printf '%s\n' "${HOME}/.bashrc" ;;
    *:fish) printf '%s\n' "${XDG_CONFIG_HOME:-${HOME}/.config}/fish/conf.d/${package_name}.fish" ;;
    *) printf '%s\n' "${HOME}/.profile" ;;
  esac
}

# The bin directory for a double-quoted shell word, with $HOME kept symbolic so
# that the entry follows the account.
path_directory_expression() {
  local directory="$1"
  local home_prefix=""
  if [[ -n "${HOME:-}" && "$directory" == "${HOME}/"* ]]; then
    home_prefix="\$HOME/"
    directory="${directory#"${HOME}/"}"
  fi
  directory="$(printf '%s' "$directory" | LC_ALL=C sed 's/[\\"$`]/\\&/g')"
  printf '%s%s\n' "$home_prefix" "$directory"
}

# Adds the bin directory to PATH in the login shell's startup file, once, in a
# marked block. Prints "added FILE", or "present FILE" when the block exists. The Windows installer likewise adds its
# directory to the user PATH. Fails without changing anything when the file
# cannot be written, for example a read-only file a dotfile manager links.
add_bin_directory_to_path() {
  local bin_directory="$1"
  local startup_file directory begin_marker end_marker
  startup_file="$(shell_startup_file)"
  begin_marker="# >>> Ravenstash CLI installer >>>"
  end_marker="# <<< Ravenstash CLI installer <<<"
  if [[ -f "$startup_file" ]] && grep -Fqx "$begin_marker" "$startup_file"; then
    printf 'present %s\n' "$startup_file"
    return 0
  fi

  directory="$(path_directory_expression "$bin_directory")"

  local block
  if [[ "$startup_file" == *.fish ]]; then
    block="contains -- \"${directory}\" \$PATH; or set -gx PATH \"${directory}\" \$PATH"
  else
    block="case \":\${PATH}:\" in *\":${directory}:\"*) ;; *) export PATH=\"${directory}:\${PATH}\" ;; esac"
  fi
  # Separate the block from earlier content by one blank line.
  local separator=""
  if [[ -s "$startup_file" ]]; then
    separator=$'\n'
    [[ -z "$(tail -c 1 "$startup_file")" ]] || separator=$'\n\n'
  fi
  mkdir -p "$(dirname "$startup_file")" 2>/dev/null || return 1
  printf '%s%s\n%s\n%s\n' "$separator" "$begin_marker" "$block" "$end_marker" \
    2>/dev/null >>"$startup_file" || return 1
  printf 'added %s\n' "$startup_file"
}

# curl's --retry covers timeouts and transient HTTP statuses but not a reset or
# dropped connection, and --retry-all-errors is newer than the curl some
# supported systems ship, so connection failures are retried here. Exit status
# 22 is an HTTP error that curl has already retried when it was transient.
download() {
  local attempt status
  for attempt in 1 2 3; do
    status=0
    curl --proto '=https' --proto-redir '=https' --tlsv1.2 -fsSL --retry 2 "$@" || status=$?
    if (( status == 0 || status == 22 || attempt == 3 )); then
      return "$status"
    fi
    printf 'rvs installer: download interrupted (curl exit %s); retrying\n' "$status" >&2
    sleep "$((attempt * 2))"
  done
}

download_release_asset() {
  local release_url="$1"
  local asset_name="$2"
  local destination="$3"
  if [[ -z "${RVS_GITHUB_TOKEN:-}" ]]; then
    download "${release_url}/${asset_name}" -o "$destination"
    return
  fi
  local release_api release_json asset_api auth_header
  auth_header="${destination}.github-auth"
  release_json="${destination}.release.json"
  (umask 077; printf 'Authorization: Bearer %s\n' "$RVS_GITHUB_TOKEN" > "$auth_header")
  release_api="https://api.github.com/repos/${github_repository}/releases/tags/v${selected_release_version}"
  download \
    -H "@${auth_header}" \
    -H 'Accept: application/vnd.github+json' \
    "$release_api" -o "$release_json"
  asset_api="$(
    awk -v expected="\"name\": \"${asset_name}\"" '
      /"url": "https:\/\/api.github.com\/repos\/.*\/releases\/assets\// {
        url=$2; gsub(/[",]/, "", url)
      }
      index($0, expected) { print url; exit }
    ' "$release_json"
  )"
  rm -f -- "$release_json"
  [[ "$asset_api" == "https://api.github.com/repos/${github_repository}/releases/assets/"* ]] \
    || fail "release v${selected_release_version} does not contain ${asset_name}"
  download \
    -H "@${auth_header}" \
    -H 'Accept: application/octet-stream' \
    "$asset_api" -o "$destination"
  rm -f -- "$auth_header"
}

install_apt_package() {
  local temporary_directory="$1"
  local temporary_key="${temporary_directory}/${keyring_name}"

  for command in apt-get awk curl dpkg install mktemp tee; do
    command -v "$command" >/dev/null 2>&1 || fail "required command not found: ${command}"
  done
  if [[ "$(dpkg --print-architecture)" != "$package_architecture" ]] \
    || [[ "$package_architecture" == "unsupported" ]]; then
    fail "the Ravenstash APT repository does not support architecture ${machine_architecture}"
  fi
  if ! command -v gpg >/dev/null 2>&1; then
    say "installing signing-key verification tools"
    as_root apt-get update -qq
    as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ca-certificates gnupg
  fi

  say "downloading and verifying the Ravenstash APT signing key"
  download "$signing_key_url" -o "$temporary_key"
  verify_signing_key "$temporary_key"

  if [[ -e "$keyring_path" ]]; then
    local existing_fingerprint
    existing_fingerprint="$(
      gpg --batch --with-colons --import-options show-only --import "$keyring_path" 2>/dev/null \
        | awk -F: '$1 == "fpr" { print $10; exit }'
    )"
    if [[ "$existing_fingerprint" != "$signing_key_fingerprint" && "$repair" != "1" ]]; then
      fail "an unexpected Ravenstash keyring already exists; inspect it, then rerun with RVS_INSTALL_REPAIR=1 to replace it"
    fi
  fi
  if [[ -e "$source_path" ]]; then
    local existing_source
    existing_source="$(<"$source_path")"
    if [[ "$existing_source" != "$expected_source" && "$repair" != "1" ]]; then
      fail "a conflicting Ravenstash APT source exists; inspect it, then rerun with RVS_INSTALL_REPAIR=1 to replace it"
    fi
  fi

  as_root install -d -m 0755 /etc/apt/keyrings
  as_root install -m 0644 "$temporary_key" "$keyring_path"
  printf '%s\n' "$expected_source" | as_root tee "$source_path" >/dev/null

  say "installing rvs with APT"
  as_root apt-get update -qq
  as_root env DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "$package_name"

  local installed_version
  installed_version="$(dpkg-query -W -f='${Version}' "$package_name")"
  say "installed rvs ${installed_version} on compatibility channel ${compatibility_channel}"
}

require_portable_tools() {
  if command -v gpg >/dev/null 2>&1 \
    && { command -v sha256sum >/dev/null 2>&1 || command -v shasum >/dev/null 2>&1; } \
    && command -v tar >/dev/null 2>&1; then
    return
  fi
  say "installing portable archive verification tools"
  if command -v apk >/dev/null 2>&1; then
    as_root apk add --no-cache ca-certificates coreutils gnupg tar
  elif command -v dnf >/dev/null 2>&1; then
    local rpm_packages=(ca-certificates gzip tar)
    command -v sha256sum >/dev/null 2>&1 || rpm_packages+=(coreutils)
    if ! command -v gpg >/dev/null 2>&1; then
      rpm_packages+=(gnupg2)
    fi
    as_root dnf install -y "${rpm_packages[@]}"
  elif command -v yum >/dev/null 2>&1; then
    local yum_packages=(ca-certificates gzip tar)
    command -v sha256sum >/dev/null 2>&1 || yum_packages+=(coreutils)
    if ! command -v gpg >/dev/null 2>&1; then
      yum_packages+=(gnupg2)
    fi
    as_root yum install -y "${yum_packages[@]}"
  elif command -v zypper >/dev/null 2>&1; then
    local suse_packages=(ca-certificates gzip tar)
    command -v sha256sum >/dev/null 2>&1 || suse_packages+=(coreutils)
    if ! command -v gpg >/dev/null 2>&1; then
      suse_packages+=(gpg2)
    fi
    as_root zypper --non-interactive install "${suse_packages[@]}"
  elif command -v pacman >/dev/null 2>&1; then
    as_root pacman --sync --needed --noconfirm ca-certificates coreutils gnupg gzip tar
  else
    fail "gpg, sha256sum, and tar are required; install GnuPG, coreutils, and tar, then rerun"
  fi
  command -v gpg >/dev/null 2>&1 || fail "GnuPG installation completed but gpg is unavailable"
}

verify_archive_checksum() {
  local expected_line="$1"
  local directory="$2"
  if command -v sha256sum >/dev/null 2>&1; then
    printf '%s\n' "$expected_line" | (cd "$directory" && sha256sum --check --strict - >/dev/null)
  else
    local expected filename actual
    expected="${expected_line%% *}"
    filename="${expected_line##* }"
    actual="$(shasum -a 256 "${directory}/${filename}" | awk '{print $1}')"
    [[ "$actual" == "$expected" ]]
  fi
}

portable_architecture() {
  case "$machine_architecture" in
    x86_64 | amd64) printf 'amd64\n' ;;
    aarch64 | arm64) printf 'arm64\n' ;;
    *) fail "unsupported CPU architecture: ${machine_architecture}" ;;
  esac
}

require_glibc_228() {
  local libc_version ldd_output
  if ! libc_version="$(getconf GNU_LIBC_VERSION 2>/dev/null)"; then
    ldd_output="$(ldd --version 2>&1 || true)"
    if grep -qi musl <<<"$ldd_output"; then
      fail "the glibc rvs build cannot run on musl; use the Linux musl archive"
    fi
    fail "could not identify a supported glibc runtime"
  fi
  libc_version="${libc_version#glibc }"
  local major="${libc_version%%.*}"
  local remainder="${libc_version#*.}"
  local minor="${remainder%%.*}"
  if [[ ! "$major" =~ ^[0-9]+$ || ! "$minor" =~ ^[0-9]+$ ]] \
    || (( major < 2 || (major == 2 && minor < 28) )); then
    fail "the portable rvs build requires glibc 2.28 or newer (found ${libc_version})"
  fi
}

install_portable_archive() {
  local temporary_directory="$1"
  local architecture ldd_output
  architecture="$(portable_architecture)"
  local system_name
  case "$(uname -s)" in
    Linux)
      if getconf GNU_LIBC_VERSION >/dev/null 2>&1; then
        require_glibc_228
        system_name="linux"
      else
        ldd_output="$(ldd --version 2>&1 || true)"
        grep -qi musl <<<"$ldd_output" \
          || fail "could not identify a supported Linux libc"
        system_name="linux-musl"
      fi
      ;;
    Darwin) system_name="macos" ;;
    *) fail "this installer supports Linux and macOS; use install.ps1 on Windows" ;;
  esac
  local required_commands
  if [[ "$system_name" == "macos" ]]; then
    # Only tools that every macOS installation includes.
    required_commands=(awk curl dd install mktemp od shasum tar /usr/bin/openssl)
  else
    require_portable_tools
    required_commands=(awk curl gpg install mktemp tar)
  fi
  for command in "${required_commands[@]}"; do
    command -v "$command" >/dev/null 2>&1 || fail "required command not found: ${command}"
  done

  local archive_prefix="${asset_stem}-v${selected_release_version}-${system_name}-${architecture}"
  local archive_name="${archive_prefix}.tar.gz"
  local checksums_name="${asset_stem}-v${selected_release_version}-checksums.txt"
  local signature_name="${checksums_name}.asc"
  local release_url="${github_release_url}/v${selected_release_version}"
  local temporary_key="${temporary_directory}/${keyring_name}"

  say "downloading the signed portable rvs ${selected_release_version} archive"
  download_release_asset "$release_url" "$archive_name" "${temporary_directory}/${archive_name}"
  download_release_asset "$release_url" "$checksums_name" "${temporary_directory}/${checksums_name}"
  download_release_asset "$release_url" "$signature_name" "${temporary_directory}/${signature_name}"
  if [[ "$system_name" == "macos" ]]; then
    printf '%s\n' "$signing_key_pem" >"${temporary_directory}/signing-key.pem"
    verify_signature_with_openssl /usr/bin/openssl \
      "${temporary_directory}/signing-key.pem" "$signing_key_rsa_bytes" \
      "${temporary_directory}/${checksums_name}" \
      "${temporary_directory}/${signature_name}" \
      "${temporary_directory}/openssl-verification" \
      || fail "the portable release checksum signature is invalid"
  else
    download "$signing_key_url" -o "$temporary_key"
    verify_signing_key "$temporary_key"
    local temporary_gnupg="${temporary_directory}/gnupg"
    install -d -m 0700 "$temporary_gnupg"
    gpg --homedir "$temporary_gnupg" --batch --import "$temporary_key" >/dev/null 2>&1 \
      || fail "the Ravenstash signing key could not be imported"
    gpg --homedir "$temporary_gnupg" --batch --verify \
      "${temporary_directory}/${signature_name}" \
      "${temporary_directory}/${checksums_name}" >/dev/null 2>&1 \
      || fail "the portable release checksum signature is invalid"
  fi

  local expected_checksum
  expected_checksum="$(
    awk -v filename="$archive_name" '$2 == filename { print; found = 1 } END { if (!found) exit 1 }' \
      "${temporary_directory}/${checksums_name}"
  )" || fail "the signed checksum inventory does not contain ${archive_name}"
  verify_archive_checksum "$expected_checksum" "$temporary_directory" \
    || fail "the portable archive checksum is invalid"

  local install_root bin_directory install_directory
  case "${RVS_INSTALL_SCOPE:-user}" in
    user)
      [[ -n "${HOME:-}" ]] || fail "HOME must be set for a user installation"
      install_root="${RVS_INSTALL_ROOT:-${HOME}/.local/share/ravenstash-cli}"
      bin_directory="${RVS_INSTALL_BIN_DIR:-${HOME}/.local/bin}"
      ;;
    system)
      install_root="${RVS_INSTALL_ROOT:-/opt/ravenstash-cli}"
      bin_directory="${RVS_INSTALL_BIN_DIR:-/usr/local/bin}"
      ;;
    *) fail "RVS_INSTALL_SCOPE must be user or system" ;;
  esac
  install_directory="${install_root}/${selected_release_version}"
  [[ "$install_root" == /* && "$install_root" != "/" ]] \
    || fail "RVS_INSTALL_ROOT must be an absolute directory other than /"
  [[ "$bin_directory" == /* && "$bin_directory" != "/" ]] \
    || fail "RVS_INSTALL_BIN_DIR must be an absolute directory other than /"
  if [[ -e "$install_directory" && "$repair" != "1" ]]; then
    fail "${install_directory} already exists; rerun with RVS_INSTALL_REPAIR=1 to replace it"
  fi

  local extracted="${temporary_directory}/extracted"
  mkdir -p "$extracted"
  while IFS= read -r member; do
    case "$member" in
      "$archive_prefix" | "$archive_prefix"/*) ;;
      *) fail "the portable archive contains a path outside its release directory" ;;
    esac
    case "/${member}/" in
      */../* | */./*) fail "the portable archive contains an unsafe path" ;;
    esac
  done < <(tar -tzf "${temporary_directory}/${archive_name}")
  tar -xzf "${temporary_directory}/${archive_name}" -C "$extracted"
  local archive_root="${extracted}/${archive_prefix}"
  local launcher
  for launcher in rvs ravenstash docker-credential-rvs git-credential-rvs; do
    # Releases from before Git hosting have no git-credential-rvs; they install without it.
    if [[ "$launcher" == git-credential-rvs && ! -e "${archive_root}/${launcher}" && ! -L "${archive_root}/${launcher}" ]]; then
      continue
    fi
    [[ -f "${archive_root}/${launcher}" && ! -L "${archive_root}/${launcher}" && -x "${archive_root}/${launcher}" ]] \
      || fail "the portable archive is missing its ${launcher} launcher"
  done

  "${archive_root}/rvs" _record-install \
    --output "${archive_root}/${receipt_name}" \
    --scope "${RVS_INSTALL_SCOPE:-user}" \
    --version "$selected_release_version" \
    --channel "$compatibility_channel" \
    --target "${system_name}-${architecture}" \
    --install-root "$install_root" \
    --bin-directory "$bin_directory"

  local command_name command_path
  for command_name in rvs ravenstash docker-credential-rvs git-credential-rvs; do
    command_path="${bin_directory}/${command_name}"
    if [[ -e "$command_path" && ! -L "$command_path" ]]; then
      fail "${command_path} exists and is not an installer-owned symlink"
    fi
  done

  if [[ "${RVS_INSTALL_SCOPE:-user}" == "system" ]]; then
    as_root install -d -m 0755 "$install_root" "$bin_directory"
    if [[ -e "${install_root}/current" && ! -L "${install_root}/current" ]]; then
      fail "${install_root}/current exists and is not an installer-owned symlink"
    fi
    if [[ -e "$install_directory" ]]; then
      as_root rm -rf -- "$install_directory"
    fi
    as_root mv "$archive_root" "$install_directory"
    as_root ln -sfn "$selected_release_version" "${install_root}/current"
    as_root ln -sfn "${install_root}/current/rvs" "${bin_directory}/rvs"
    as_root ln -sfn "${install_root}/current/ravenstash" "${bin_directory}/ravenstash"
    as_root ln -sfn "${install_root}/current/docker-credential-rvs" "${bin_directory}/docker-credential-rvs"
    as_root ln -sfn "${install_root}/current/git-credential-rvs" "${bin_directory}/git-credential-rvs"
    # Without git-credential-rvs in the release, its link would point at nothing.
    [[ -e "${install_directory}/git-credential-rvs" ]] || as_root rm -f -- "${bin_directory}/git-credential-rvs"
  else
    install -d -m 0755 "$install_root" "$bin_directory"
    if [[ -e "${install_root}/current" && ! -L "${install_root}/current" ]]; then
      fail "${install_root}/current exists and is not an installer-owned symlink"
    fi
    if [[ -e "$install_directory" ]]; then
      rm -rf -- "$install_directory"
    fi
    mv "$archive_root" "$install_directory"
    ln -sfn "$selected_release_version" "${install_root}/current"
    ln -sfn "${install_root}/current/rvs" "${bin_directory}/rvs"
    ln -sfn "${install_root}/current/ravenstash" "${bin_directory}/ravenstash"
    ln -sfn "${install_root}/current/docker-credential-rvs" "${bin_directory}/docker-credential-rvs"
    ln -sfn "${install_root}/current/git-credential-rvs" "${bin_directory}/git-credential-rvs"
    [[ -e "${install_directory}/git-credential-rvs" ]] || rm -f -- "${bin_directory}/git-credential-rvs"
  fi
  "${bin_directory}/rvs" --version >/dev/null
  say "installed rvs ${selected_release_version} in ${install_directory}"
  # The final instructions report whether this terminal can run rvs yet.
  if [[ ":${caller_path}:" != *":${bin_directory}:"* ]]; then
    path_export="export PATH=\"$(path_directory_expression "$bin_directory"):\$PATH\""
    local path_change=""
    if [[ "${RVS_INSTALL_SCOPE:-user}" == "user" && "${RVS_INSTALL_NO_MODIFY_PATH:-0}" != "1" ]]; then
      path_change="$(add_bin_directory_to_path "$bin_directory")" || path_change=""
    fi
    case "$path_change" in
      added\ *) path_note="added ${bin_directory} to PATH in ${path_change#added }" ;;
      present\ *) path_note="" ;;
      *) path_note="add ${bin_directory} to PATH in your shell's startup file" ;;
    esac
  fi
}

case "$(uname -s)" in
  Linux | Darwin) ;;
  *) fail "this installer supports Linux and macOS; use install.ps1 on Windows" ;;
esac
if [[ "$(uname -s)" == "Linux" && -r /etc/os-release ]]; then
  # shellcheck disable=SC1091
  source /etc/os-release
fi
if [[ "${ID:-}" == "nixos" ]]; then
  fail "install rvs on NixOS with: nix profile install github:${github_repository}/v${release_version}"
fi

temporary_directory="$(mktemp -d)"
trap 'rm -rf -- "$temporary_directory"' EXIT
# Set by a portable installation whose bin directory is not on the caller's PATH.
path_export=""
path_note=""

if [[ "$install_method" == "auto" ]] \
  && [[ "$(uname -s)" == "Linux" ]] \
  && command -v apt-get >/dev/null 2>&1 \
  && command -v dpkg >/dev/null 2>&1 \
  && { [[ -e /etc/debian_version ]] || has_os_family debian || has_os_family ubuntu; }; then
  install_apt_package "$temporary_directory"
else
  install_portable_archive "$temporary_directory"
fi

print_success_banner
if [[ -n "$path_export" ]]; then
  # A process cannot change its parent shell's PATH: say how to start using rvs
  # in this terminal, after the banner so that it is the last thing shown.
  printf '\n'
  [[ -z "$path_note" ]] || say "$path_note"
  say "to use rvs in this terminal, first run:"
  printf '\n  %s\n\n' "$path_export"
  if [[ "${RVS_INSTALL_NO_HINTS:-0}" != "1" ]]; then
    say "then: rvs auth login"
  fi
elif [[ "${RVS_INSTALL_NO_HINTS:-0}" != "1" ]]; then
  say "next: rvs auth login"
fi

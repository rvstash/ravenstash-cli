#!/usr/bin/env bash
# Install an insiders build of the Ravenstash CLI as rvs-insiders on Linux or macOS.
#
# Insiders builds are GitHub Actions artifacts of the insiders-build workflow,
# not releases, so this script needs an authenticated GitHub CLI (`gh auth
# login`). It installs the newest successful build, or the run given as the
# first argument, beside any stable rvs and never over it:
#
#   install-insiders.sh [RUN_ID]
#
# Before anything is installed, the script checks that:
# - the run is a successful insiders-build run of a commit on main;
# - the archive matches the build's SHA-256 inventory; and
# - the archive's build-provenance attestation was signed by insiders-build.yml
#   running on refs/heads/main of this repository (needs gh 2.68 or later).
set -euo pipefail

readonly repository="rvstash/ravenstash-cli"
readonly workflow_path=".github/workflows/insiders-build.yml"
readonly asset_stem="ravenstash-cli-insiders"
readonly command_name="rvs-insiders"
readonly install_root="${RVS_INSIDERS_INSTALL_ROOT:-${HOME}/.local/share/${asset_stem}}"
readonly bin_directory="${RVS_INSIDERS_INSTALL_BIN_DIR:-${HOME}/.local/bin}"
# Present in an install root this script created; it never writes to another.
readonly root_marker=".rvs-insiders-install-root"
readonly version_pattern='^[0-9]+\.[0-9]+\.[0-9]+\.dev[1-9][0-9]*\+g[0-9a-f]{8}$'

fail() {
  printf 'error: %s\n' "$*" >&2
  exit 1
}

command -v gh >/dev/null 2>&1 || fail "the GitHub CLI is required: https://cli.github.com"
command -v tar >/dev/null 2>&1 || fail "tar is required"
[[ "$install_root" == /* && "$install_root" != "/" ]] \
  || fail "RVS_INSIDERS_INSTALL_ROOT must be an absolute directory other than /"
[[ "$bin_directory" == /* && "$bin_directory" != "/" ]] \
  || fail "RVS_INSIDERS_INSTALL_BIN_DIR must be an absolute directory other than /"

case "$(uname -s)" in
  Linux)
    ldd_output="$(ldd --version 2>&1 || true)"
    if grep -qi musl <<<"$ldd_output"; then
      fail "insiders builds need glibc; musl Linux is not supported"
    fi
    system="linux"
    ;;
  Darwin) system="macos" ;;
  *) fail "unsupported operating system: $(uname -s); use install-insiders.ps1 on Windows" ;;
esac
case "$(uname -m)" in
  x86_64 | amd64) architecture="amd64" ;;
  aarch64 | arm64) architecture="arm64" ;;
  *) fail "unsupported architecture: $(uname -m)" ;;
esac
readonly platform="${system}-${architecture}"

sha256_check() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -c -
  else
    shasum -a 256 -c -
  fi
}

run_id="${1:-}"
if [[ -z "$run_id" ]]; then
  run_id="$(
    gh api "repos/${repository}/actions/workflows/insiders-build.yml/runs?branch=main&status=success&per_page=1" \
      --jq '.workflow_runs[0].id // empty'
  )"
  [[ -n "$run_id" ]] || fail "no successful insiders build was found"
fi
[[ "$run_id" =~ ^[0-9]+$ ]] || fail "RUN_ID must be a GitHub Actions run number"

run="$(
  gh api "repos/${repository}/actions/runs/${run_id}" \
    --jq '[.path, .head_branch, .event, .conclusion, .head_sha] | join(" ")'
)"
read -r run_path run_branch run_event run_conclusion run_sha <<<"$run"
[[ "$run_path $run_branch $run_event $run_conclusion" == "${workflow_path} main workflow_dispatch success" ]] \
  || fail "run ${run_id} is not a successful insiders build on main (${run})"
# A tag can also be named main: the workflow commit itself must be on main.
[[ "$run_sha" =~ ^[0-9a-f]{40}$ ]] || fail "run ${run_id} has no workflow commit"
on_main="$(gh api "repos/${repository}/compare/refs/heads/main...${run_sha}" --jq '.status')"
[[ "$on_main" == "identical" || "$on_main" == "behind" ]] \
  || fail "run ${run_id} ran workflow commit ${run_sha}, which is not on main"

work="$(mktemp -d)"
staging=""
cleanup() {
  rm -rf -- "$work"
  if [[ -n "$staging" ]]; then
    rm -rf -- "$staging"
  fi
}
trap cleanup EXIT
printf 'Downloading insiders build run %s for %s\n' "$run_id" "$platform"
gh run download "$run_id" --repo "$repository" --pattern "${asset_stem}-build-*" --dir "$work"

shopt -s nullglob
archives=("$work"/*/"${asset_stem}-v"*"-${platform}.tar.gz")
shopt -u nullglob
(( ${#archives[@]} == 1 )) || fail "run ${run_id} has no single ${platform} archive"
archive="${archives[0]}"
build_directory="$(dirname "$archive")"
archive_name="$(basename "$archive")"
version="${archive_name#"${asset_stem}-v"}"
version="${version%"-${platform}.tar.gz"}"
[[ "$version" =~ $version_pattern ]] \
  || fail "unexpected archive name: ${archive_name}"

(
  cd "$build_directory"
  line="$(awk -v name="$archive_name" '$2 == name' "${asset_stem}-v${version}-checksums.txt")"
  [[ -n "$line" ]] && printf '%s\n' "$line" | sha256_check >/dev/null
) || fail "SHA-256 mismatch for ${archive_name}"

attestation_help="$(gh attestation verify --help 2>&1 || true)"
[[ "$attestation_help" == *--source-ref* ]] \
  || fail "verifying an insiders build needs GitHub CLI 2.68 or later: https://cli.github.com"
gh attestation verify "$archive" \
  --repo "$repository" \
  --cert-identity "https://github.com/${repository}/${workflow_path}@refs/heads/main" \
  --source-ref refs/heads/main \
  --deny-self-hosted-runners \
  >/dev/null \
  || fail "the build-provenance attestation of ${archive_name} did not verify"
printf 'Verified the build provenance of %s\n' "$archive_name"

# Only ever write into an empty directory or one this script created.
if [[ -d "$install_root" && ! -e "${install_root}/${root_marker}" ]] \
  && [[ -n "$(ls -A "$install_root")" ]]; then
  fail "${install_root} was not created by this script; choose another RVS_INSIDERS_INSTALL_ROOT"
fi
mkdir -p "$install_root" "$bin_directory"
touch "${install_root}/${root_marker}"
staging="$(mktemp -d "${install_root}/.staging-XXXXXX")"
tar -xzf "$archive" -C "$staging"
archive_root="${staging}/${asset_stem}-v${version}-${platform}"
[[ -x "${archive_root}/${command_name}" ]] || fail "the archive has no ${command_name} launcher"

# Check every command link before changing anything.
names=()
for executable in "$archive_root"/*rvs-insiders; do
  name="$(basename "$executable")"
  # A link could run another program, such as a stable rvs, under this name.
  [[ -L "$executable" ]] && fail "the archive's ${name} is a link"
  [[ -f "$executable" && -x "$executable" ]] || continue
  link="${bin_directory}/${name}"
  if [[ -e "$link" || -L "$link" ]] \
    && [[ "$(readlink "$link" 2>/dev/null)" != "${install_root}/current/${name}" ]]; then
    fail "${link} exists and was not installed by this script; inspect it and remove it"
  fi
  names+=("$name")
done

destination="${install_root}/${version}"
rm -rf -- "$destination"
mv -- "$archive_root" "$destination"

previous="$(readlink "${install_root}/current" 2>/dev/null || true)"
ln -sfn "$version" "${install_root}/current.new"
mv -fT "${install_root}/current.new" "${install_root}/current" 2>/dev/null \
  || { rm -f -- "${install_root}/current"; mv -f "${install_root}/current.new" "${install_root}/current"; }
for name in "${names[@]}"; do
  ln -sfn "${install_root}/current/${name}" "${bin_directory}/${name}"
done

# Keep the new build and the one it replaced, so a bad build can be rolled back.
# Reinstalling the current build replaces nothing, so it removes nothing.
for installed in "$install_root"/*; do
  [[ "$previous" == "$version" ]] && break
  name="$(basename "$installed")"
  [[ -d "$installed" && ! -L "$installed" && "$name" =~ $version_pattern ]] || continue
  [[ "$name" == "$version" || "$name" == "$previous" ]] && continue
  rm -rf -- "$installed"
done

"${bin_directory}/${command_name}" --version
case ":${PATH}:" in
  *":${bin_directory}:"*) ;;
  *) printf 'Add %s to your PATH to run %s.\n' "$bin_directory" "$command_name" ;;
esac
printf 'Then run: %s auth login\n' "$command_name"

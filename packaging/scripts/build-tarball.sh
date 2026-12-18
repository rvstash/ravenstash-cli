#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

require_cmd tar

VERSION="${RAVENSTASH_CLI_VERSION:-$(rvs_version)}"
ARCH="${RAVENSTASH_CLI_ARCH:-$(rvs_arch)}"
if [[ "$ARCH" == "unsupported" ]]; then
  echo "error: unsupported architecture $(uname -m)" >&2
  exit 1
fi

if [[ ! -x "$FROZEN_BUNDLE/$RAVENSTASH_CLI_COMMAND" ]]; then
  packaging/scripts/build-pyinstaller.sh
fi

ARCHIVE_ROOT="${RAVENSTASH_CLI_ASSET_STEM}-v${VERSION}-linux-${ARCH}"
STAGING="build/release/${ARCHIVE_ROOT}"
rm -rf "$STAGING"
mkdir -p "$STAGING"
cp -a "$FROZEN_BUNDLE/." "$STAGING/"
# `rvs update` refuses archives with link members, so every command alias ships
# as a regular copy of the launcher, like the other portable archives.
for alias in "${RAVENSTASH_CLI_ALIASES[@]}"; do
  rm -f -- "$STAGING/$alias"
  install -m 0755 "$STAGING/$RAVENSTASH_CLI_COMMAND" "$STAGING/$alias"
done
cp README.md "$STAGING/README.md"
cp LICENSE "$STAGING/LICENSE"
cp NOTICE "$STAGING/NOTICE"

ARCHIVE="dist/release/${ARCHIVE_ROOT}.tar.gz"
mkdir -p dist/release
tar \
  --sort=name \
  --mtime="@${SOURCE_DATE_EPOCH:-0}" \
  --owner=0 \
  --group=0 \
  --numeric-owner \
  -C build/release \
  -czf "$ARCHIVE" \
  "$ARCHIVE_ROOT"

members="$(tar -tvzf "$ARCHIVE")"
if grep -q '^[^d-]' <<<"$members"; then
  echo "error: ${ARCHIVE} contains members that are not regular files or directories:" >&2
  grep '^[^d-]' <<<"$members" >&2
  rm -f -- "$ARCHIVE"
  exit 1
fi

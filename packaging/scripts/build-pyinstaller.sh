#!/usr/bin/env bash
set -euo pipefail

source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/common.sh"

PYINSTALLER_BIN="${PYINSTALLER:-pyinstaller}"
if ! command -v "$PYINSTALLER_BIN" >/dev/null 2>&1; then
  if [[ -x .venv/bin/pyinstaller ]]; then
    PYINSTALLER_BIN=".venv/bin/pyinstaller"
  else
    echo "error: required command 'pyinstaller' was not found on PATH or at .venv/bin/pyinstaller" >&2
    exit 127
  fi
fi

mkdir -p build/pyinstaller dist/pyinstaller
SOURCE_DATE_EPOCH="${SOURCE_DATE_EPOCH:-0}" PYTHONHASHSEED=1 "$PYINSTALLER_BIN" \
  --clean \
  --noconfirm \
  --distpath dist/pyinstaller \
  --workpath build/pyinstaller \
  packaging/pyinstaller/rvs.spec

for alias in "${RAVENSTASH_CLI_ALIASES[@]}"; do
  ln -sfn "$RAVENSTASH_CLI_COMMAND" "$FROZEN_BUNDLE/$alias"
done
"$FROZEN_BUNDLE/$RAVENSTASH_CLI_COMMAND" --version
"$FROZEN_BUNDLE/$RAVENSTASH_CLI_COMMAND" --help >/dev/null
for alias in "${RAVENSTASH_CLI_ALIASES[@]}"; do
  test -x "$FROZEN_BUNDLE/$alias"
  # Credential helpers speak their own protocol; every other alias is the CLI.
  if [[ "$alias" != *-credential-* ]]; then
    "$FROZEN_BUNDLE/$alias" --version
  fi
done

if ! find "$FROZEN_BUNDLE" -maxdepth 2 -type f -name 'libpython3.14.so*' \
  -print -quit | grep -q .; then
  echo "error: frozen launcher does not identify a Python 3.14 runtime" >&2
  exit 1
fi

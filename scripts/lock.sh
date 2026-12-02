#!/usr/bin/env bash
# Regenerate the hash-locked requirements/*.lock files, deliberately.
#
# Dependencies move ONLY when this script is run and the result is committed
# (never at build time). Versions are the newest releases that are at least
# LOCK_MIN_AGE_DAYS old (default 14), so a freshly published release cannot
# enter the lock before it has had time to settle. Compiler: uv (tested with
# uv 0.13.1), universal resolution for Python 3.12.
#
set -euo pipefail

cd "$(dirname "$0")/.."

UV="${UV:-uv}"
if ! command -v "$UV" >/dev/null 2>&1; then
  echo "uv not found (set UV=/path/to/uv or install uv); refusing to continue" >&2
  exit 1
fi

CUTOFF="${LOCK_EXCLUDE_NEWER:-$(date -d "${LOCK_MIN_AGE_DAYS:-14} days ago" +%F)}"

compile() {
  local out="$1"
  shift
  "$UV" pip compile --universal --python-version 3.12 --generate-hashes \
    --exclude-newer "$CUTOFF" \
    "$@" -o "$out"
}

compile requirements/build.lock requirements/build.in
compile requirements/runtime.lock pyproject.toml
compile requirements/dev.lock pyproject.toml --extra dev
echo "locks regenerated (exclude-newer $CUTOFF): requirements/{build,runtime,dev}.lock"

#!/usr/bin/env bash
# Install dependencies ONLY from a hash-locked requirements file.
#
#   scripts/install-locked.sh <pip> <dev|runtime>
#
# Step 1: the build backend and pip itself, hash-locked (requirements/build.lock),
#         so nothing below fetches an unlocked setuptools or wheel.
# Step 2: pip install --require-hashes -r requirements/<kind>.lock
#         (both locked steps use --force-reinstall, so re-running over an existing
#         venv re-verifies every package against its hash)
# Step 3 (dev): the project itself, editable, with --no-deps and
#         --no-build-isolation (it builds with the locked backend).
set -euo pipefail

cd "$(dirname "$0")/.."

PIP="${1:?usage: install-locked.sh <pip> <dev|runtime>}"
KIND="${2:?usage: install-locked.sh <pip> <dev|runtime>}"

case "$KIND" in
  dev | runtime) ;;
  *)
    echo "unknown kind: $KIND" >&2
    exit 2
    ;;
esac

"$PIP" install --require-hashes --force-reinstall -r requirements/build.lock
"$PIP" install --require-hashes --force-reinstall -r "requirements/${KIND}.lock"

if [ "$KIND" = "dev" ]; then
  "$PIP" install --no-deps --no-build-isolation -e .
fi

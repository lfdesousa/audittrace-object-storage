#!/usr/bin/env bash
# Install dependencies ONLY from a hash-locked requirements file.
#
#   scripts/install-locked.sh <pip> <dev|runtime>
#
# Step 1: pip install --require-hashes -r requirements/<kind>.lock
# Step 2 (dev): the project itself, editable, with --no-deps.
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

"$PIP" install --require-hashes -r "requirements/${KIND}.lock"

if [ "$KIND" = "dev" ]; then
  "$PIP" install --no-deps -e .
fi

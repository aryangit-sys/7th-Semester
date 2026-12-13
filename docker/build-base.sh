#!/usr/bin/env bash
#
# docker/build-base.sh - build the chalkbox base image.
# Run from the repo root (so the build context is the project):
#   ./docker/build-base.sh
#
# Every pack spins its containers FROM chalkbox-base, so this must exist
# before `chalkbox start` will work. Re-run it whenever you change
# Dockerfile.base (e.g. to add a tool a new pack needs).

set -euo pipefail

cd "$(dirname "$0")/.."   # repo root

echo "==> Building chalkbox-base"
docker build -f docker/Dockerfile.base -t chalkbox-base .

echo "==> Done:"
docker images chalkbox-base

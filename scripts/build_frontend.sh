#!/usr/bin/env bash
# Build the frontend and vendor the result into the Python package.
#
# Why this exists: the wheel previously shipped with an empty `web/` directory,
# so `omicsflow serve` ran API-only and the UI was only reachable by running
# `npm run dev` in a checkout. That makes "install and use" untrue for anyone
# who is not a developer.
#
# Run from the repository root:
#   bash scripts/build_frontend.sh
#
# Requires Node >= 18 and npm. The build output is copied to
# src/omicsflow/web/ where setuptools picks it up as package data.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
FRONTEND="$ROOT/frontend"
DEST="$ROOT/src/omicsflow/web"

command -v node >/dev/null 2>&1 || { echo "error: node is required (>=18)" >&2; exit 2; }
command -v npm  >/dev/null 2>&1 || { echo "error: npm is required" >&2; exit 2; }

NODE_MAJOR="$(node -p 'process.versions.node.split(".")[0]')"
if [ "$NODE_MAJOR" -lt 18 ]; then
  echo "error: Node $NODE_MAJOR found, need >= 18" >&2
  exit 2
fi

echo "==> installing frontend dependencies"
cd "$FRONTEND"
if [ -f package-lock.json ]; then
  npm ci --no-audit --no-fund
else
  npm install --no-audit --no-fund
fi

echo "==> building"
npm run build

echo "==> vendoring into the package"
rm -rf "$DEST"
mkdir -p "$DEST"
cp -R "$FRONTEND/dist/." "$DEST/"

# A build that silently produced nothing would leave `serve` quietly API-only
# again, which is the exact failure this script exists to prevent.
if [ ! -f "$DEST/index.html" ]; then
  echo "error: build produced no index.html in $DEST" >&2
  exit 1
fi

ASSETS="$(find "$DEST/assets" -type f 2>/dev/null | wc -l | tr -d ' ')"
if [ "${ASSETS:-0}" -lt 1 ]; then
  echo "error: build produced no asset files" >&2
  exit 1
fi

echo
echo "frontend vendored: $ASSETS asset file(s), $(du -sh "$DEST" | cut -f1) total"
echo "next: python -m build --wheel"

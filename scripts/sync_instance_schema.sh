#!/usr/bin/env bash
# Re-vendor the instance schema into this repo.
#
# The control plane applies this schema to every new tenant database, but it builds
# from its own repo and cannot reach the instance app repo at build time — so the
# schema is vendored at provisioning/instance_schema.sql. A stale copy means new
# tenants get an old schema, which is exactly the class of failure behind Bug #239.
#
# Usage:  scripts/sync_instance_schema.sh [path/to/instance-repo]
# Default assumes the sibling layout: <root>/project (instance) + <root>/control-plane
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
instance_repo="${1:-$here/../project}"
src="$instance_repo/../scripts/schema.sql"
dest="$here/provisioning/instance_schema.sql"

[ -f "$src" ] || { echo "ERROR: source schema not found: $src" >&2; exit 1; }

commit="$(cd "$instance_repo" && git rev-parse --short HEAD)"
hash16="$(sha256sum "$src" | cut -c1-16)"
today="$(date -u +%Y-%m-%d)"

{
  echo "-- VENDORED COPY — DO NOT EDIT HERE."
  echo "--"
  echo "-- Source of truth: scripts/schema.sql in the INSTANCE APP repo"
  echo "--   github.com/mrskwiw/content-jumpstart-backend @ $commit"
  echo "--   sha256(first16): $hash16   vendored: $today"
  echo "--"
  echo "-- Vendored because the control plane must apply this schema to each new tenant"
  echo "-- database, but it builds from its own repo and cannot reach the instance repo"
  echo "-- at build time. Re-sync with scripts/sync_instance_schema.sh whenever the"
  echo "-- instance schema changes — stale copy => new tenants get an old schema."
  echo "--"
  cat "$src"
} > "$dest"

echo "vendored $src -> $dest"
echo "  instance commit: $commit"
echo "  sha256(first16): $hash16"

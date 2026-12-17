#!/bin/sh
# Build an immutable Pinot Noir source resource from a Git work tree.
set -eu

SOURCE=$(readlink -f "${1:-../pinot-noir}")
OUTPUT=$(readlink -f "${2:-pinot-noir.tar.gz}")

if ! git -C "$SOURCE" diff --quiet --ignore-submodules --; then
    echo "error: $SOURCE has unstaged changes; commit or stash them first" >&2
    exit 1
fi
if ! git -C "$SOURCE" diff --cached --quiet --ignore-submodules --; then
    echo "error: $SOURCE has staged changes; commit or stash them first" >&2
    exit 1
fi

REVISION=$(git -C "$SOURCE" rev-parse HEAD)
git -C "$SOURCE" archive --format=tar.gz --output="$OUTPUT" "$REVISION"
printf 'Built %s from %s\n' "$OUTPUT" "$REVISION"

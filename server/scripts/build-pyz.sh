#!/bin/sh
# Build dist/progon-server.pyz (a zipapp of the progon_server package, stdlib only).
# Install it as <root>/bin/progon-server.pyz: the root is the parent of bin/.
set -eu

here=$(cd "$(dirname "$0")/.." && pwd)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT

mkdir -p "$here/dist"
# In a git checkout only tracked files go into the pyz (an untracked file never does); elsewhere the whole package.
if git -C "$here" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    (cd "$here" && git ls-files -z -- progon_server | xargs -0 sh -c '
        for f; do [ -e "$f" ] || continue; mkdir -p "$0/${f%/*}"; cp "$f" "$0/$f"; done' "$stage")
else
    cp -R "$here/progon_server" "$stage/progon_server"
fi
find "$stage" -name '__pycache__' -type d -prune -exec rm -rf {} +
find "$stage" -name '*.pyc' -delete

# The server's `hello` names the build: the short commit ("-dirty" when this directory has changes) and the UTC date.
commit=$(git -C "$here" rev-parse --short=7 HEAD 2>/dev/null || echo unknown)
if [ "$commit" != unknown ] && [ -n "$(git -C "$here" status --porcelain -- . 2>/dev/null)" ]; then commit=$commit-dirty; fi
printf 'BUILD = "%s"\nBUILT = "%s"\n' "$commit" "$(date -u +%Y-%m-%d)" > "$stage/progon_server/_build.py"

python3 -m zipapp "$stage" \
    --main "progon_server.cli:run" \
    --python "/usr/bin/env python3" \
    --output "$here/dist/progon-server.pyz"
echo "$here/dist/progon-server.pyz"

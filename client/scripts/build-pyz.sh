#!/bin/sh
# Build dist/progon.pyz: the progon package as one zipapp (python3 -m zipapp), entry scripts/pyz-main.py (it installs
# the archive's image, then exits with progon.cli.main's status).
# Usage: scripts/build-pyz.sh [OUTPUT]   (from anywhere; default <checkout>/dist/progon.pyz)
set -eu

# CDPATH unset: with it, cd may go elsewhere and print the path into $checkout.
checkout=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
output=${1:-$checkout/dist/progon.pyz}
stage=$(mktemp -d)
tmp=
# A signal ends the build (the EXIT trap removes the stage and this build's own temporary output); a trap that only
# cleaned up would let it go on.
trap 'rm -rf "$stage"; if [ -n "$tmp" ]; then rm -f "$tmp"; fi' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# In a git checkout only tracked files go into the pyz (an untracked file never does); elsewhere the whole package.
if git -C "$checkout" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
    (cd "$checkout" && git ls-files -z -- progon | xargs -0 sh -c '
        for f; do [ -e "$f" ] || continue; mkdir -p "$0/${f%/*}"; cp "$f" "$0/$f"; done' "$stage")
else
    cp -R "$checkout/progon" "$stage/progon"
fi
find "$stage" -name __pycache__ -type d -prune -exec rm -rf {} +
find "$stage" -name '*.pyc' -type f -exec rm -f {} +
# `progon version` names the build: the short commit ("-dirty" when this directory has changes) and the UTC date.
commit=$(git -C "$checkout" rev-parse --short=7 HEAD 2>/dev/null || echo unknown)
if [ "$commit" != unknown ] && [ -n "$(git -C "$checkout" status --porcelain -- . 2>/dev/null)" ]; then commit=$commit-dirty; fi
printf 'BUILD = "%s"\nBUILT = "%s"\n' "$commit" "$(date -u +%Y-%m-%d)" > "$stage/progon/_build.py"
# `progon help <topic>` reads these as progon/docs/ (progon/help.py); docs/ stays the only copy.
mkdir "$stage/progon/docs"
for doc in agent-runbook.md project-setup.md profiles.md configuration.md adapters.md; do
    cp "$checkout/docs/$doc" "$stage/progon/docs/$doc"
done
# The entry: progon runs from an image of the archive read at its start (progon/pyzimage.py), and main()'s return
# value is the exit code (zipapp's own -m entry drops it).
cp "$checkout/scripts/pyz-main.py" "$stage/__main__.py"

# A file of this build's own next to the output: a rename publishes it whole, after it ran.
mkdir -p "$(dirname -- "$output")"
tmp=$(mktemp "$(dirname -- "$output")/.progon.pyz.XXXXXX")
python3 -m zipapp "$stage" -p '/usr/bin/env python3' -o "$tmp"
chmod 755 "$tmp"
python3 "$tmp" version >/dev/null
mv -f -- "$tmp" "$output"
tmp=
python3 "$output" version

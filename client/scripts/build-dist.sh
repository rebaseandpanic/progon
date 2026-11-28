#!/bin/sh
# Build the progon client as a Python package: a wheel and an sdist for PyPI.
# Usage: scripts/build-dist.sh [OUTDIR]   (default <checkout>/dist/pypi; needs `python3 -m pip install build`)
# Same content as the pyz (scripts/build-pyz.sh): tracked files of progon/, the help topics as progon/docs/,
# and the build stamp progon/_build.py.
set -eu

# CDPATH unset: with it, cd may go elsewhere and print the path into $checkout.
checkout=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd -P)
outdir=${1:-$checkout/dist/pypi}
stage=$(mktemp -d)
built=
# A signal ends the build (the EXIT trap removes the stage and this build's own output directory); a trap that only
# cleaned up would let it go on.
trap 'rm -rf "$stage"; if [ -n "$built" ]; then rm -rf "$built"; fi' EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

(cd "$checkout" && git ls-files -z -- progon | xargs -0 sh -c '
    for f; do [ -e "$f" ] || continue; mkdir -p "$0/${f%/*}"; cp "$f" "$0/$f"; done' "$stage")
commit=$(git -C "$checkout" rev-parse --short=7 HEAD)
if [ -n "$(git -C "$checkout" status --porcelain -- . 2>/dev/null)" ]; then commit=$commit-dirty; fi
printf 'BUILD = "%s"\nBUILT = "%s"\n' "$commit" "$(date -u +%Y-%m-%d)" > "$stage/progon/_build.py"
mkdir "$stage/progon/docs"
for doc in agent-runbook.md project-setup.md profiles.md configuration.md adapters.md; do
    cp "$checkout/docs/$doc" "$stage/progon/docs/$doc"
done
cp "$checkout/pyproject.toml" "$stage/pyproject.toml"
cp "$checkout/../README.md" "$stage/README.md"
cp "$checkout/../LICENSE" "$stage/LICENSE"

# Built into a directory of this build's own inside OUTDIR; the files move into OUTDIR (renames) once all are made.
mkdir -p "$outdir"
built=$(mktemp -d "$outdir/.build.XXXXXX")
python3 -m build --sdist --wheel --outdir "$built" "$stage"
for f in "$built"/*; do mv -f -- "$f" "$outdir/"; done

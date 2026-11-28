#!/bin/sh
# Build the progon client as a Python package: a wheel and an sdist for PyPI.
# Usage: scripts/build-dist.sh [OUTDIR]   (default <checkout>/dist/pypi; needs `python3 -m pip install build`)
# Same content as the pyz (scripts/build-pyz.sh): tracked files of progon/, the help topics as progon/docs/,
# and the build stamp progon/_build.py.
set -eu

checkout=$(cd "$(dirname "$0")/.." && pwd)
outdir=${1:-$checkout/dist/pypi}
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT INT TERM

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

mkdir -p "$outdir"
python3 -m build --sdist --wheel --outdir "$outdir" "$stage"

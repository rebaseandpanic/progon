#!/bin/sh
# The run's tree as the VM built it from many small contents: all 600 files of data/many are there, none empty.
set -u
cd "$(dirname "$0")/.." || exit 1
n=$(find data/many -type f -size +0 | wc -l)
test "$n" -eq 600 || { echo "data/many has $n non-empty files, not 600"; exit 1; }
exit 0

#!/bin/sh
# The run's tree as the VM built it: every file the scenario has at this step is there, with its content.
set -u
cd "$(dirname "$0")/.." || exit 1
test -f data/beta.txt || { echo "data/beta.txt is missing"; exit 1; }
test "$(cat data/beta.txt)" = "beta" || { echo "data/beta.txt has another content"; exit 1; }
test -s data/unique.bin || { echo "data/unique.bin is missing or empty"; exit 1; }
exit 0

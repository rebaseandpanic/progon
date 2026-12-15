#!/bin/sh
# The run's tree as the VM built it from many small contents: data/many holds exactly f00000.bin .. f00599.bin, each
# of 256 bytes, and nothing else.
set -u
cd "$(dirname "$0")/.." || exit 1
i=0
while [ "$i" -lt 600 ]; do
  name=$(printf 'data/many/f%05d.bin' "$i")
  test -f "$name" || { echo "$name is missing" >&2; exit 1; }
  i=$((i + 1))
done
all=$(find data/many -type f) || { echo "data/many cannot be listed" >&2; exit 1; }
sized=$(find data/many -type f -size 256c) || { echo "data/many cannot be listed" >&2; exit 1; }
n=$(printf '%s\n' "$all" | grep -c .)
m=$(printf '%s\n' "$sized" | grep -c .)
test "$n" -eq 600 || { echo "data/many has $n files, not 600" >&2; exit 1; }
test "$m" -eq 600 || { echo "data/many has $m files of 256 bytes, not 600" >&2; exit 1; }
exit 0

#!/bin/sh
# The run's tree as the VM built it from many small contents: data/many holds exactly f00000.bin .. f00599.bin, each
# a regular file (not a link) of 256 bytes, and nothing else.
set -u
cd "$(dirname "$0")/.." || exit 1
i=0
while [ "$i" -lt 600 ]; do
  name=$(printf 'data/many/f%05d.bin' "$i")
  if [ -L "$name" ] || [ ! -f "$name" ]; then
    echo "$name is not a regular file" >&2
    exit 1
  fi
  i=$((i + 1))
done
# every entry below data/many, the folder itself included (a name with a newline only adds lines)
entries=$(find data/many -print) || { echo "data/many cannot be listed" >&2; exit 1; }
sized=$(find data/many -type f -size 256c -print) || { echo "data/many cannot be listed" >&2; exit 1; }
n=$(printf '%s\n' "$entries" | grep -c .)
m=$(printf '%s\n' "$sized" | grep -c .)
test "$n" -eq 601 || { echo "data/many has $((n - 1)) entries, not 600" >&2; exit 1; }
test "$m" -eq 600 || { echo "data/many has $m files of 256 bytes, not 600" >&2; exit 1; }
exit 0

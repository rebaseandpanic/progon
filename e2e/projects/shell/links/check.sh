#!/bin/sh
# Links of the source tree in the run: each is a link with its own text, and reading through it gives the content of
# what it names inside the tree (the values below are those of links/data, fixed here, not read from the tree).
cd "$(dirname "$0")" || exit 1
n=0
point() {  # point NAME EXPECTED ACTUAL
  n=$((n + 1))
  if [ "$2" = "$3" ]; then echo "ok $n - $1"; else echo "not ok $n - $1"; echo "# expected '$2', got '$3'"; fi
}
echo "1..6"
for link in file-link dir-link chain; do
  if [ -L "$link" ]; then kind=link; else kind=not-a-link; fi
  point "$link is a link" link "$kind"
done
point "file-link reads the file" e2e-link-file "$(cat file-link)"
point "dir-link reads into the directory" e2e-link-file "$(cat dir-link/value.txt)"
point "chain reads through dir-link" e2e-link-chain "$(cat chain)"

#!/bin/sh
# The image of .progon/images/chain-child, FROM progon.local/chain-parent: the file of each folder is in it.
set -u
failed=0
for file in parent.txt child.txt; do
  if [ ! -s "/opt/e2e/chain/$file" ]; then
    echo "missing /opt/e2e/chain/$file"
    failed=1
  fi
done
exit "$failed"

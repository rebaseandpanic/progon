#!/bin/sh
# The image of .progon/images/chain-child, FROM progon.local/chain-parent: the file of each folder is in it with the
# text the row's step left in its folder, which the step's kind names (E2E_PARENT_TEXT, E2E_CHILD_TEXT in
# e2e/.progon/image-build-chain.toml): an image that kept a folder's earlier text was not built from the step's tree.
set -u
failed=0

# expect <file> <variable name> <its value>: /opt/e2e/chain/<file> holds exactly that text
expect() {
  if [ -z "$3" ]; then
    echo "$2 is not set: the kind names no text for $1"
    failed=1
    return
  fi
  got=$(cat "/opt/e2e/chain/$1" 2>&1) || { echo "missing /opt/e2e/chain/$1: $got"; failed=1; return; }
  if [ "$got" != "$3" ]; then
    echo "/opt/e2e/chain/$1: expected '$3', got '$got'"
    failed=1
  fi
}

expect parent.txt E2E_PARENT_TEXT "${E2E_PARENT_TEXT-}"
expect child.txt E2E_CHILD_TEXT "${E2E_CHILD_TEXT-}"
exit "$failed"

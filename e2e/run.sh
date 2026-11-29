#!/bin/sh
# The acceptance set (e2e/README.md): every project of e2e/, or the named ones, through progon on the VMs, compared
# with its expectations. Usage: e2e/run.sh [--each-vm] [--parallel N] [name...]   (names: the files of e2e/expect/
# without .toml; --each-vm: the whole set on each configured VM alone, one after the other; --parallel N: at most N
# rows going at once, 12 by default)
# The VMs and their root come from progon's configuration as for any run; PROGON_VM_ROOT=<root> points the set at
# another root (a staging one). Exit 0 all rows match, 1 a mismatch, 2 the set cannot run.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec python3 -I "$here/../client/scripts/e2e_check.py" "$@"

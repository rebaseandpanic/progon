#!/bin/sh
# The acceptance set (e2e/README.md): every project of e2e/, or the named ones, through progon on the VMs, compared
# with its expectations. Usage: e2e/run.sh [--each-vm] [--parallel N] [name...]   (names: the files of e2e/expect/
# without .toml; --each-vm: the whole set on each configured VM alone, one after the other; --parallel N: at most N
# runs at once, 12 by default, at least 2 for a pair)
#        e2e/run.sh --group   (three independent rows in a single `progon --group` command)
#        e2e/run.sh --also-root ROOT2 'project kind [args]'   (one row whose image key is new, run again from the
# second root ROOT2 of the same VM once the first run is building its image: one build, one wait, one image id)
#        e2e/run.sh --top-root ROOT 'project kind [args]'   (one row waiting for quota on ROOT, a dedicated root of
# every VM held in drain by the mode: its wait seen in each VM's status and by progon top, then withdrawn once granted;
# exit 2 also when the drain is not known to be lifted, with the procedure on stderr)
# The VMs and their root come from progon's configuration as for any run; PROGON_VM_ROOT=<root> points the set at
# another root (a staging one). It prints progress now and then, the rows that do not match and the count; the whole
# table, the runs, a JUnit XML and the summaries are in e2e/.work/. Exit 0 all rows match, 1 a mismatch, 2 the set
# cannot run.
set -eu
here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)
exec python3 -I "$here/../client/scripts/e2e_check.py" "$@"

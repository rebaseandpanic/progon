# A build that fails on purpose: a long step first, so that a second run of the key arrives while it builds, then a
# step that prints more lines than a summary shows of a build and exits 3. Before its last line it prints
# `attempt-token <uuid>`, a value of its own on every attempt at the key (the key stays the same), which tells the
# attempt a run saw from another attempt's same failure. Its token and its last line are computed by the shell, so
# only the step's output has them, never the step's command.
FROM busybox
RUN sleep 120
RUN i=1; while [ "$i" -le 30 ]; do echo "e2e-failing-step line $i"; i=$((i + 1)); done; \
    echo attempt-token $(cat /proc/sys/kernel/random/uuid); \
    echo "e2e-failing-step $((40 + 2))"; exit 3

# A build that fails on purpose: a long step first, so that a second run of the key arrives while it builds, then a
# step that prints more lines than a summary shows of a build and exits 3. Its last line is computed by the shell, so
# only the step's output has it, never the step's command.
FROM busybox
RUN sleep 120
RUN i=1; while [ "$i" -le 30 ]; do echo "e2e-failing-step line $i"; i=$((i + 1)); done; \
    echo "e2e-failing-step $((40 + 2))"; exit 3

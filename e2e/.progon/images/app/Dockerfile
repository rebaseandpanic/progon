# syntax=docker/dockerfile:1
# The final folder: two stages FROM the neighbour folder, COPY --from by index and by stage name (each its own file
# and content), from an external image without a tag and with one, a mount of an external image, COPY --chmod and a
# heredoc RUN.
FROM progon.local/base AS seed
RUN echo by-index > /by-index.txt && echo by-stage-name > /by-stage-name.txt

FROM progon.local/base
COPY --from=0 /by-index.txt /opt/e2e/from-index.txt
COPY --from=seed /by-stage-name.txt /opt/e2e/from-stage.txt
COPY --from=busybox /bin/busybox /opt/e2e/busybox
COPY --from=alpine:3.20 /etc/alpine-release /opt/e2e/alpine-release
RUN --mount=from=alpine:3.20,target=/mnt/alpine cp /mnt/alpine/etc/os-release /opt/e2e/alpine-os-release
COPY --chmod=0640 hello.txt /opt/e2e/hello.txt
RUN <<EOF
set -e
test -f /opt/e2e/onbuild.txt
echo app > /opt/e2e/app.txt
EOF

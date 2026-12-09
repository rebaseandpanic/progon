# syntax=docker/dockerfile:1
# The final folder: two stages FROM the neighbour folder, the second named like an external image (`alpine`);
# COPY --from by index and by that stage name (each its own file and content), from the external busybox:musl (its
# busybox is static, so it runs in this Debian image; the default busybox is glibc's, linked to a newer glibc than
# Debian 12 has) and from the external alpine:3.20, a mount of that external image, COPY --chmod and a heredoc RUN.
FROM progon.local/base AS seed
RUN echo by-index > /by-index.txt

FROM progon.local/base AS alpine
RUN echo by-stage-name > /by-stage-name.txt

FROM progon.local/base
COPY --from=0 /by-index.txt /opt/e2e/from-index.txt
COPY --from=alpine /by-stage-name.txt /opt/e2e/from-stage.txt
COPY --from=busybox:musl /bin/busybox /opt/e2e/busybox
COPY --from=alpine:3.20 /etc/alpine-release /opt/e2e/alpine-release
RUN --mount=from=alpine:3.20,target=/mnt/alpine cp /mnt/alpine/etc/os-release /opt/e2e/alpine-os-release
COPY --chmod=0444 hello.txt /opt/e2e/hello.txt
RUN <<EOF
set -e
test -f /opt/e2e/onbuild.txt
echo app > /opt/e2e/app.txt
EOF

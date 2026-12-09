FROM alpine AS base
ONBUILD COPY --from=busybox:1.36.1 /bin/busybox /b
onbuild run echo hi
FROM base

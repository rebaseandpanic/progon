FROM alpine AS a
FROM busybox
COPY --from=a /x /y \

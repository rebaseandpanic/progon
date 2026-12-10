FROM alpine AS a
RUN --network=none ["sh", "-c", "cat <<EOF"]
FROM busybox
COPY --from=a /x /y

FROM alpine:3.20 AS base
ONBUILD RUN <<EOF
FROM nginx
COPY --from=redis /a /b
EOF
RUN ["sh", "-c", "cat <<EOF"]
FROM base
COPY --from=busybox /x /y

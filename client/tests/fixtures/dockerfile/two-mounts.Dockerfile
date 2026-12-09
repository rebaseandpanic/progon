FROM alpine AS tools
FROM debian:12
RUN --mount=type=bind,from=tools,target=/t --mount=type=bind,target=/c,from=busybox:1.36 true

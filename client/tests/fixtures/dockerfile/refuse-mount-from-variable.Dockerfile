ARG CACHE=busybox
FROM alpine
RUN --mount=type=bind,from=${CACHE},target=/c true

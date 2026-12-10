FROM alpine
RUN --mount=type=cache,target=/c --mount=type=tmpfs,target=/t --security=insecure true

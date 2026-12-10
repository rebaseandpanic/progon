FROM alpine
RUN --mount="type=bind,target=/b,from=busybox:1.36" true

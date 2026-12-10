FROM alpine
COPY --from=${MISSING:-busybox} /y /y

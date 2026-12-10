FROM alpine:3.20 AS a
# a comment
FROM busybox:1.36\
  AS b
COPY \
  --from=nginx:1.27 /x \
  /y
COPY --from=a /x /y

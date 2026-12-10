FROM alpine:3.20 AS a
RUN <<EOF
FROM nginx
COPY --from=redis /a /b
EOF
FROM busybox
COPY \
  # a comment inside the continuation
  --from=a /x /y
RUN echo \

  done
COPY <<-NOTE /note
	FROM postgres
	NOTE

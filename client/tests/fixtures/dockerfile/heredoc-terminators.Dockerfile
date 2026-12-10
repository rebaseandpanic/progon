FROM alpine AS a
RUN <<EOF
	EOF
  EOF
EOF
COPY <<-NOTE /n
  NOTE
	NOTE
FROM busybox
COPY --from=a /x /y

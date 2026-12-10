FROM alpine AS base
ONBUILD RUN ["sh", "-c", "cat <<EOF"]
ONBUILD RUN cat <<EOF
FROM nginx
EOF
FROM base

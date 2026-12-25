FROM alpine AS base
ONBUILD RUN ["sh", "-c", "cat <<EOF"]
ONBUILD RUN cat <<EOF
FROM nginx
EOF
ONBUILD RUN echo "<<NO_HEREDOC"
ONBUILD COPY <<NOTE.end /note
note
NOTE.end
FROM base

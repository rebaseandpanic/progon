# syntax=docker/dockerfile:1
# The base of the chain: an external base named through an ARG with its default, a cache mount, a heredoc file with
# its mode and an ONBUILD trigger every image built FROM it runs.
ARG DEBIAN_TAG=bookworm-slim
FROM debian:${DEBIAN_TAG}
RUN --mount=type=cache,target=/var/cache/e2e \
    mkdir -p /opt/e2e && date +%s > /var/cache/e2e/last && cp /var/cache/e2e/last /opt/e2e/cache.txt \
    && echo base > /opt/e2e/base.txt
COPY --chmod=0755 <<'EOF' /usr/local/bin/e2e-base
#!/bin/sh
echo "e2e-base ok"
EOF
ONBUILD RUN echo onbuild > /opt/e2e/onbuild.txt

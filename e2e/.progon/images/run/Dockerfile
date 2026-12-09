# syntax=docker/dockerfile:1
# An image whose start settings must not apply to a run: an ENTRYPOINT that never runs its arguments and a
# HEALTHCHECK, each leaving a trace if it ran; a VOLUME outside /work with a file of the image and one at a path the
# repository has (vol/). A tool in a directory only the profile's PATH names. glibc, for the broker's Docker CLI.
FROM debian:bookworm-slim
COPY --from=progon.local/seed /opt/e2e/seed /opt/e2e/seed
COPY --chmod=0755 <<'EOF' /usr/local/bin/e2e-entrypoint
#!/bin/sh
date > /tmp/e2e-entrypoint-ran
EOF
COPY --chmod=0755 <<'EOF' /opt/e2e-profile/bin/e2e-profile-tool
#!/bin/sh
echo "e2e-profile-tool ok"
EOF
RUN mkdir -p /data && echo "from the image" > /data/image.txt && chmod 0644 /data/image.txt
VOLUME /data
VOLUME /work/repo/vol
HEALTHCHECK --interval=1s --timeout=5s --retries=1 CMD date >> /tmp/e2e-healthcheck-ran
ENTRYPOINT ["/usr/local/bin/e2e-entrypoint"]

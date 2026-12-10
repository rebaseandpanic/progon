# An image with progon's runner utilities but neither git nor patch, one of which a baseline needs.
FROM debian:bookworm-slim
COPY --from=progon.local/minimal /opt/e2e/minimal /opt/e2e/minimal
RUN rm -f /usr/bin/git /usr/bin/patch && ! command -v git && ! command -v patch

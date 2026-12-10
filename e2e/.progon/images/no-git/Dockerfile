# An image with progon's runner utilities, chmod and env, but without git, which --since needs.
FROM debian:bookworm-slim
COPY --from=progon.local/minimal /opt/e2e/minimal /opt/e2e/minimal
RUN rm -f /usr/bin/git && ! command -v git && command -v chmod && command -v env

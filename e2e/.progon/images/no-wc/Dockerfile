# An image without one utility of progon's runner, wc.
FROM debian:bookworm-slim
COPY --from=progon.local/minimal /opt/e2e/minimal /opt/e2e/minimal
RUN rm -f /usr/bin/wc && ! command -v wc

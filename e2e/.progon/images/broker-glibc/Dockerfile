# A glibc image without a docker CLI of its own: with broker = true the broker's CLI runs in it.
FROM debian:bookworm-slim
COPY --from=progon.local/seed /opt/e2e/seed /opt/e2e/seed
RUN ! command -v docker

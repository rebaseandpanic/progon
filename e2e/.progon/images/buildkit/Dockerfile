# A glibc image for a kind with buildkit = true: `docker buildx` is the VM's, through the broker's tools.
# buildx in the run fetches the registry's token itself and verifies it with the run image's CA certificates,
# which debian:bookworm-slim does not ship.
FROM debian:bookworm-slim
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates && rm -rf /var/lib/apt/lists/*
COPY --from=progon.local/seed /opt/e2e/seed /opt/e2e/seed

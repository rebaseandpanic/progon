# A musl image (Alpine) with a docker CLI of its own at /usr/local/bin/docker: with broker = true the VM's glibc CLI
# cannot run in it, and this one is used.
FROM docker:cli
COPY --from=progon.local/seed /opt/e2e/seed /opt/e2e/seed
RUN test -e /lib/ld-musl-x86_64.so.1 && test -x /usr/local/bin/docker
RUN mv /usr/local/bin/docker /usr/local/bin/docker-image
COPY --chmod=0755 docker /usr/local/bin/docker

# The image of a kind with network = "none": its build has the network and downloads a package file into the image.
FROM python:slim
COPY --from=progon.local/seed /opt/e2e/seed /opt/e2e/seed
RUN apt-get update && mkdir -p /opt/e2e/downloaded && cd /opt/e2e/downloaded && apt-get download hello \
    && chmod 0644 hello_*.deb && rm -rf /var/lib/apt/lists/*

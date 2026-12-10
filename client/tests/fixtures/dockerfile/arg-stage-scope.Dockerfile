ARG REPO=alpine
FROM ${REPO} AS one
ARG REPO=busybox
FROM ${REPO}

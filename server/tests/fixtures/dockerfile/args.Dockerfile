ARG BASE=debian
ARG TAG=bookworm-slim
ARG UNUSED
FROM ${BASE}:${TAG} AS one
ARG BASE
COPY --from=${BASE}:12 /x /x
COPY --from=${MISSING:-busybox} /y /y
FROM $BASE

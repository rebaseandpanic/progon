ARG BASE=debian
FROM alpine
ARG BASE
COPY --from=${BASE}:12 /x /x

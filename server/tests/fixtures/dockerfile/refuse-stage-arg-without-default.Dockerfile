FROM alpine
ARG IMG
COPY --from=$IMG /a /a

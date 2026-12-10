FROM scratch AS empty
FROM scratch
COPY --from=empty / /

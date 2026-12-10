FROM alpine
COPY --from="busybox:1.36" /a /b

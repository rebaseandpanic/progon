FROM --platform=linux/amd64 golang:1.22 AS build
FROM alpine
FROM busybox
COPY --from=build /a /b
COPY --from=alpine /c /d

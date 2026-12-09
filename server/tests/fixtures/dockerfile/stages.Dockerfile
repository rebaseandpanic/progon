FROM golang:1.22 AS build
RUN go build ./...
FROM alpine AS alpine
COPY --from=0 /a /a
COPY --from=build /b /b
COPY --from=nginx /c /c
FROM alpine
COPY --from=ALPINE /d /d
COPY --from=later /e /e
FROM busybox AS later

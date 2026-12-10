# syntax=docker/dockerfile:1.7
# escape=`
FROM mcr.microsoft.com/dotnet/sdk:8.0 `
  AS build
COPY --from=docker.io/library/busybox@sha256:3fbc632167424a6d997e74f52b878d7cc478225cffac6bc977eedfe51c7f4e79 /bin/busybox /b
RUN dir C:\ `
  && echo done

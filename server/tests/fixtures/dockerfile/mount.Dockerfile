FROM ubuntu:24.04 AS base
FROM base
RUN --mount=type=bind,from=base,target=/b --mount=type=cache,target=/c,from=registry.example.com:5000/team/cache:v1 true

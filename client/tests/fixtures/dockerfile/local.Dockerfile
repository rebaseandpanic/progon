FROM progon.local/base AS b
COPY --from=progon.local/tools /t /t
RUN --mount=from=progon.local/cache,target=/c true

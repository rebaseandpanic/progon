FROM alpine
COPY \
  --from=progon.local/base:1 /a /b

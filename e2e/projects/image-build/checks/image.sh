#!/bin/sh
# What the image of .progon/images/app (FROM progon.local/base) must hold: each file one Dockerfile feature made.
set -u
for name in base.txt onbuild.txt cache.txt from-index.txt from-stage.txt busybox alpine-release alpine-os-release \
            hello.txt app.txt; do
  if [ ! -e "/opt/e2e/$name" ]; then
    echo "missing /opt/e2e/$name"
    exit 1
  fi
done
if [ "$(stat -c %a /opt/e2e/hello.txt)" != 640 ]; then
  echo "COPY --chmod=0640 gave $(stat -c %a /opt/e2e/hello.txt)"
  exit 1
fi
e2e-base

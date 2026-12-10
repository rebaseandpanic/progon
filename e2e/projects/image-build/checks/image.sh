#!/bin/sh
# What the image of .progon/images/app (FROM progon.local/base) must hold: each file one Dockerfile feature made,
# with the content that feature gives it.
set -u
failed=0

# expect <file> <content>: the file under /opt/e2e holds exactly that line
expect() {
  got=$(cat "/opt/e2e/$1" 2>/dev/null) || { echo "missing /opt/e2e/$1"; failed=1; return; }
  if [ "$got" != "$2" ]; then
    echo "/opt/e2e/$1: expected '$2', got '$got'"
    failed=1
  fi
}

# matches <file> <grep -E pattern>: the file holds a line of that form (a moving tag's file: alpine:3.20)
matches() {
  if ! grep -Eq "$2" "$1" 2>/dev/null; then
    echo "$1: no line matching $2"
    failed=1
  fi
}

expect base.txt base
expect onbuild.txt onbuild
expect app.txt app
# COPY --from=0 takes stage 0 (`seed`), COPY --from=alpine the stage named `alpine`, not the external image alpine
expect from-index.txt by-index
expect from-stage.txt by-stage-name
expect hello.txt "hello from the image folder app"
matches /opt/e2e/cache.txt '^[0-9]+$'
# COPY --from=alpine:3.20 and RUN --mount=from=alpine:3.20 take the external image, not the stage named `alpine`
matches /opt/e2e/alpine-release '^3\.20\.[0-9]+$'
matches /opt/e2e/alpine-os-release '^VERSION_ID=3\.20\.[0-9]+$'
# base's FROM debian:${DEBIAN_TAG} with the ARG's default, bookworm-slim: Debian 12
matches /etc/debian_version '^12\.'
if [ "$(/opt/e2e/busybox echo busybox-ok 2>&1)" != busybox-ok ]; then
  echo "/opt/e2e/busybox (COPY --from=busybox:musl) does not run"
  failed=1
fi
# a mode the folder's file (0644) does not have, readable by the run's uid
if [ "$(stat -c %a /opt/e2e/hello.txt)" != 444 ]; then
  echo "COPY --chmod=0444 gave $(stat -c %a /opt/e2e/hello.txt)"
  failed=1
fi
if [ "$(e2e-base)" != "e2e-base ok" ]; then
  echo "e2e-base (COPY --chmod=0755 of a heredoc) gave '$(e2e-base 2>&1)'"
  failed=1
fi
exit "$failed"

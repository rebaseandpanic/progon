#!/bin/sh
# A musl image with a docker CLI of its own (.progon/images/broker-musl, FROM docker:cli, /usr/local/bin/docker),
# broker = true: the VM's glibc CLI cannot run here, so `docker` in the test is the image's own client, and an
# operation through the broker works with it. The image's wrapper marks the actual `docker run` on stderr.
# The grant sees only the images it pulled, so busybox is pulled in a separate step.
set -u
echo "1..2"
client="docker run uses the image's own client"
name="a container started through the broker with the image's client prints to the test"
errors=$(mktemp) || exit 1
if ! pulled=$(docker pull busybox:latest 2>&1); then
  echo "not ok 1 - $client"
  echo "not ok 2 - $name"
  echo "# docker pull busybox:latest failed:"
  printf '%s\n' "$pulled" | sed 's/^/# /'
  exit 0
fi
got=$(docker run --rm busybox:latest echo e2e-musl-container 2>"$errors")
status=$?
if grep -Fxq 'e2e-musl: image docker CLI' "$errors"; then
  echo "ok 1 - $client"
else
  echo "not ok 1 - $client"
  sed 's/^/# /' "$errors"
fi
if [ "$status" -eq 0 ] && [ "$got" = e2e-musl-container ]; then
  echo "ok 2 - $name"
else
  echo "not ok 2 - $name"
  echo "# docker run exited $status, its stdout:"
  printf '%s\n' "$got" | sed 's/^/# /'
  echo "# its stderr:"
  sed 's/^/# /' "$errors"
fi

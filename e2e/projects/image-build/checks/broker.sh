#!/bin/sh
# A glibc image without a docker of its own (.progon/images/broker-glibc), broker = true: the broker's Docker CLI runs
# in it and starts a container through the broker, whose output the test reads. The grant sees only the images it
# pulled, so busybox is pulled first, a step of its own: a `docker run` that pulls by itself writes the pull to stderr.
# The container's stdout and exit code are compared; stderr is only shown.
set -u
echo "1..2"
docker=$(command -v docker)
case $docker in
  /work/.progon-tools/*) echo "ok 1 - docker is the broker's CLI" ;;
  *) echo "not ok 1 - docker is the broker's CLI"; echo "# docker is '$docker'" ;;
esac
name="a container started through the broker prints to the test"
errors=$(mktemp)
if ! pulled=$(docker pull busybox:latest 2>&1); then
  echo "not ok 2 - $name"
  echo "# docker pull busybox:latest failed:"
  printf '%s\n' "$pulled" | sed 's/^/# /'
  exit 0
fi
got=$(docker run --rm busybox:latest echo e2e-glibc-container 2>"$errors")
status=$?
if [ "$status" -eq 0 ] && [ "$got" = e2e-glibc-container ]; then
  echo "ok 2 - $name"
else
  echo "not ok 2 - $name"
  echo "# docker run exited $status, its stdout:"
  printf '%s\n' "$got" | sed 's/^/# /'
  echo "# its stderr:"
  sed 's/^/# /' "$errors"
fi

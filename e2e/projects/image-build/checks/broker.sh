#!/bin/sh
# A glibc image without a docker of its own (.progon/images/broker-glibc), broker = true: the broker's Docker CLI runs
# in it and starts a container through the broker, whose output the test reads.
set -u
echo "1..2"
docker=$(command -v docker)
case $docker in
  /work/.progon-tools/*) echo "ok 1 - docker is the broker's CLI" ;;
  *) echo "not ok 1 - docker is the broker's CLI"; echo "# docker is '$docker'" ;;
esac
got=$(docker run --rm busybox:latest echo e2e-glibc-container 2>&1)
if [ "$got" = e2e-glibc-container ]; then
  echo "ok 2 - a container started through the broker prints to the test"
else
  echo "not ok 2 - a container started through the broker prints to the test"
  printf '%s\n' "$got" | sed 's/^/# /'
fi

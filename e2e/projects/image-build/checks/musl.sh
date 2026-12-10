#!/bin/sh
# A musl image with a docker CLI of its own (.progon/images/broker-musl, FROM docker:cli, /usr/local/bin/docker),
# broker = true: the VM's glibc CLI cannot run here, so `docker` in the test is the image's own client, and an
# operation through the broker works with it. The grant sees only the images it pulled, so busybox is pulled first, a
# step of its own: a `docker run` that pulls by itself writes the pull to stderr. The container's stdout and exit
# code are compared; stderr is only shown.
set -u
echo "1..2"
mine=$(/usr/local/bin/docker --version 2>&1)
got=$(docker --version 2>&1)
if [ "$got" = "$mine" ]; then
  echo "ok 1 - docker is the image's own client ($mine)"
else
  echo "not ok 1 - docker is the image's own client"
  echo "# docker --version: $got"
  echo "# /usr/local/bin/docker --version: $mine"
fi
name="a container started through the broker with the image's client prints to the test"
errors=$(mktemp)
if ! pulled=$(docker pull busybox:latest 2>&1); then
  echo "not ok 2 - $name"
  echo "# docker pull busybox:latest failed:"
  printf '%s\n' "$pulled" | sed 's/^/# /'
  exit 0
fi
got=$(docker run --rm busybox:latest echo e2e-musl-container 2>"$errors")
status=$?
if [ "$status" -eq 0 ] && [ "$got" = e2e-musl-container ]; then
  echo "ok 2 - $name"
else
  echo "not ok 2 - $name"
  echo "# docker run exited $status, its stdout:"
  printf '%s\n' "$got" | sed 's/^/# /'
  echo "# its stderr:"
  sed 's/^/# /' "$errors"
fi

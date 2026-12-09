#!/bin/sh
# A musl image with a docker CLI of its own (.progon/images/broker-musl, FROM docker:cli, /usr/local/bin/docker),
# broker = true: the VM's glibc CLI cannot run here, so `docker` in the test is the image's own client, and an
# operation through the broker works with it.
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
got=$(docker run --rm busybox:latest echo e2e-musl-container 2>&1)
if [ "$got" = e2e-musl-container ]; then
  echo "ok 2 - a container started through the broker with the image's client prints to the test"
else
  echo "not ok 2 - a container started through the broker with the image's client prints to the test"
  printf '%s\n' "$got" | sed 's/^/# /'
fi

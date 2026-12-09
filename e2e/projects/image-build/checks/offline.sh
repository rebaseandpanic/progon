#!/bin/sh
# network = "none" in a kind whose image is built from .progon/images/offline: the build had the network (its RUN step
# downloaded a package file into the image), the run has none (a connection out fails).
set -u
echo "1..2"
found=$(ls /opt/e2e/downloaded/hello_*.deb 2>&1)
if [ -s "$found" ]; then
  echo "ok 1 - the file the build downloaded is in the image"
else
  echo "not ok 1 - the file the build downloaded is in the image"
  echo "# $found"
fi
if out=$(python3 -c 'import socket; socket.create_connection(("1.1.1.1", 53), timeout=10); print("connected")' 2>&1)
then
  echo "not ok 2 - the run has no network"
  echo "# a connection to 1.1.1.1:53 succeeded: $out"
else
  echo "ok 2 - the run has no network"
fi

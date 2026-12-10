#!/bin/sh
# network = "none" in a kind whose image is built from .progon/images/offline: the build had the network (its RUN step
# downloaded a package file into the image), the run has none: its network namespace has the loopback interface and
# no other, and a connection out fails.
set -u
echo "1..3"
found=$(ls /opt/e2e/downloaded/hello_*.deb 2>&1)
if [ -s "$found" ]; then
  echo "ok 1 - the file the build downloaded is in the image"
else
  echo "not ok 1 - the file the build downloaded is in the image"
  echo "# $found"
fi
interfaces=$(ls /sys/class/net 2>&1)
if [ "$interfaces" = lo ]; then
  echo "ok 2 - the run's only network interface is the loopback"
else
  echo "not ok 2 - the run's only network interface is the loopback"
  printf '%s\n' "$interfaces" | sed 's/^/# \/sys\/class\/net: /'
fi
if out=$(python3 -c 'import socket; socket.create_connection(("1.1.1.1", 53), timeout=10); print("connected")' 2>&1)
then
  echo "not ok 3 - a connection out fails"
  echo "# a connection to 1.1.1.1:53 succeeded: $out"
else
  echo "ok 3 - a connection out fails"
fi

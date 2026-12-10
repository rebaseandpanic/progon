#!/bin/sh
# The image of .progon/images/minimal (busybox and nothing else): progon's runner and this test run in it.
set -u
if [ ! -d /opt/e2e/minimal ]; then
  echo "missing /opt/e2e/minimal: not the image of .progon/images/minimal"
  exit 1
fi

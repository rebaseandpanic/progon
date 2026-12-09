#!/bin/sh
# The image of .progon/images/roots, the one folder of the two-roots row: its files are in it.
set -u
if [ ! -f /opt/e2e/roots/Dockerfile ]; then
  echo "missing /opt/e2e/roots/Dockerfile: not the image of .progon/images/roots"
  exit 1
fi

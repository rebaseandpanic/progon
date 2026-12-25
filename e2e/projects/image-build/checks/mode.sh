#!/bin/sh
# The file key.txt of .progon/images/mode has mode 0600 in the scenario tree (git keeps 0644): the image built from the
# folder has it with that mode.
set -u
got=$(stat -c %a /opt/e2e/key.txt 2>&1)
if [ "$got" != 600 ]; then
  echo "/opt/e2e/key.txt has mode '$got', not 600"
  exit 1
fi
if [ -e /opt/e2e/ignored.txt ]; then
  echo "Dockerfile.dockerignore should exclude /opt/e2e/ignored.txt"
  exit 1
fi
if [ "$(cat /opt/e2e/extra)" != "extra source" ] || [ "$(cat /opt/e2e/literal)" != "<<literal" ]; then
  echo "unexpected contents in the files from the Dockerfile syntax checks"
  exit 1
fi

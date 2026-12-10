#!/bin/sh
# A kind without image_build runs in the `image` of [defaults] (debian:bookworm-slim), never in an image built from
# .progon/images: nothing of those folders is there.
set -u
failed=0
if [ -e /opt/e2e ]; then
  echo "/opt/e2e is there: the run is in an image built from .progon/images, not in the image of [defaults]"
  failed=1
fi
if ! grep -Eq '^12\.' /etc/debian_version 2>/dev/null; then
  echo "/etc/debian_version is not Debian 12's: not debian:bookworm-slim, the image of [defaults]"
  failed=1
fi
exit "$failed"

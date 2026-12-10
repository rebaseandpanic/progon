#!/bin/sh
# The test of kinds whose image must not build or start (a failed build, an image without sh or a utility): it runs
# only when that image did, and then fails.
echo "the image of this kind was expected to fail at stage image, yet its test ran"
exit 1

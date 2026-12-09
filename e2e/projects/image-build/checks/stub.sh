#!/bin/sh
# A fixture beside a runner whose image is built from .progon/images/fixture: the test asks the fixture e2e-stub (a
# busybox httpd, e2e/.progon/image-build-run.toml) by its name and gets its answer.
set -u
got=$(wget -q -O - http://e2e-stub:8080/ 2>&1)
if [ "$got" != e2e-fixture-answer ]; then
  echo "the fixture e2e-stub answered '$got', not e2e-fixture-answer"
  exit 1
fi

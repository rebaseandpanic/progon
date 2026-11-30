#!/bin/sh
# A test that wrote its JUnit report, then asks the broker for what it refuses (the run container's networks are
# the server's): with broker_refusal = "fail" the run is stopped while the script still runs. The report must be
# in the results all the same: one passed test case.
set -u
mkdir -p stopped/reports
cat > stopped/reports/before.xml <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<testsuite name="stopped" tests="1" failures="0" errors="0" skipped="0">
  <testcase classname="stopped" name="written_before_the_refusal" time="0.1"/>
</testsuite>
XML
echo "e2e-stopped: the report is written; asking the broker for what it refuses"
docker network connect bridge "$(hostname)" || echo "e2e-stopped: refused, as the server refuses it"
sleep 300

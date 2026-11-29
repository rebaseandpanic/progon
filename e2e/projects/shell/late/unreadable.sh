#!/bin/sh
# Writes a JUnit report with one passing test, then makes it unreadable: the tests passed, the collection must fail.
mkdir -p reports
cat > reports/junit.xml <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<testsuites><testsuite name="late" tests="1"><testcase classname="late" name="test_passes" time="0"/></testsuite></testsuites>
XML
chmod 000 reports/junit.xml

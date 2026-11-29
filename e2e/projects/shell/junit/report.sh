#!/bin/sh
# Writes the JUnit report a test tool would (one passed, one failed on purpose at calc/test_calc.py:12, one skipped)
# and exits 1, as the tool would with a failed test.
mkdir -p reports
cat > reports/junit.xml <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<testsuites>
  <testsuite name="calc" tests="3" failures="1" skipped="1">
    <testcase classname="calc.test_calc" name="test_adds" file="calc/test_calc.py" line="4" time="0.001"/>
    <testcase classname="calc.test_calc" name="test_subtracts" file="calc/test_calc.py" line="12" time="0.001">
      <failure message="expected 1, got 2" type="AssertionError">calc/test_calc.py:12: expected 1, got 2</failure>
    </testcase>
    <testcase classname="calc.test_calc" name="test_divides" file="calc/test_calc.py" line="15" time="0">
      <skipped message="not today"/>
    </testcase>
  </testsuite>
</testsuites>
XML
exit 1

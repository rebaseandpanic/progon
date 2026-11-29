#!/bin/sh
# Three TAP points: one passes, one fails on purpose with a diagnostic, one is skipped.
echo "1..3"
echo "ok 1 - adds"
echo "not ok 2 - subtracts"
echo "# expected 1, got 2"
echo "ok 3 - divides # SKIP not today"

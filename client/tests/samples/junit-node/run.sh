# Runs the tests with the Node test runner: spec on the console, JUnit to reports/junit.xml.
set -e
node --version
mkdir -p reports
node --test --test-reporter=spec --test-reporter-destination=stdout --test-reporter=junit --test-reporter-destination=reports/junit.xml

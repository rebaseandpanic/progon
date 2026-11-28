# Runs the tests with cargo-nextest (profile ci, one retry); the report is target/nextest/ci/junit.xml.
set -e
mkdir -p .tools
curl -LsSf https://get.nexte.st/latest/linux | tar zxf - -C .tools
./.tools/cargo-nextest nextest --version
./.tools/cargo-nextest nextest run --profile ci --retries 1

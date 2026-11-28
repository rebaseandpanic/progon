# Builds with CMake (from pip) and runs CTest; the report is reports/junit.xml.
set -e
python3 -m pip install --user --quiet --disable-pip-version-check cmake==3.31.6
PATH="$HOME/.local/bin:$PATH"
ctest --version
cmake -S . -B build
cmake --build build
mkdir -p reports
ctest --test-dir build --output-junit "$PWD/reports/junit.xml"

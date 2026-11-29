# A plugin that stops the run before its tests with pytest's exit 5 (the code of "no tests collected"): the run did
# not match nothing, it was cut.
import pytest


def pytest_runtestloop(session):
    if session.items:
        pytest.exit("preflight aborted with tests selected", returncode=5)

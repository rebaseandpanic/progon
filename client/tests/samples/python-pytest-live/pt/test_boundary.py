"""Lines of pytest -v where a `]` stands right before a status word that is not the test's status."""

import pytest
from bracket_shared import Shared


# In the parameter: `test_param[[e] XPASS (f)] SKIPPED (not today)`.
@pytest.mark.parametrize("value", [pytest.param("[e] XPASS (f)", marks=pytest.mark.skip(reason="not today"))])
def test_param(value):
    pass


# Brackets of a parameter that do not pair, with a status word after one.
@pytest.mark.parametrize("value", ["a] FAILED b", "c] d", "[e PASSED f"])
def test_unpaired(value):
    assert value != "c] d"


# In a reason that -vv wraps right after the status word.
@pytest.mark.skip(reason="fixture [db] FAILED to_start_because_its_container_never_came_up_in_time")
@pytest.mark.parametrize("value", ["a"])
def test_reason(value):
    pass


# In the path of the file the tests are defined in, which -vv shows: ` <- pt/[support]/bracket_shared.py`.
class TestInherited(Shared):
    pass


# In the short test summary, after the tests: `FAILED pt/test_boundary.py::test_says - AssertionError: [db] FAILED`.
def test_says():
    assert False, "[db] FAILED"

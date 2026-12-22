import pytest


# Parameter ids that look like the end of a line of unittest's verbose output.
@pytest.mark.parametrize("text", ["a ... skipped b", "c ... ok"])
def test_dots(text):
    assert text != "c ... ok"

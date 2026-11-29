import pytest


def test_passes():
    assert 1 + 1 == 2


def test_fails():
    value = 2 + 2
    assert value == 5, "e2e-add"


@pytest.mark.skip(reason="not today")
def test_skipped():
    pass


class TestGroup:
    def test_in_class(self):
        assert "a" in "abc"

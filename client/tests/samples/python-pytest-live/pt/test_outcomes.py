"""A test may have a line for its body and another for the teardown of its fixture. The JUnit report has one test for
both, except a body that failed followed by a teardown that failed: two."""

import pytest


@pytest.fixture
def skips_after():
    yield
    pytest.skip("nothing to clean")


@pytest.fixture
def breaks_after():
    yield
    raise RuntimeError("the fixture cannot stop")


@pytest.fixture
def broken():
    raise RuntimeError("the fixture cannot start")


def test_passes():
    pass


def test_passes_then_skips(skips_after):
    pass


def test_passes_then_breaks(breaks_after):
    pass


def test_skips_then_skips(skips_after):
    pytest.skip("not today")


def test_skips_then_breaks(breaks_after):
    pytest.skip("not today")


@pytest.mark.xfail(reason="known bug")
def test_xfails_then_breaks(breaks_after):
    assert False


def test_fails_then_skips(skips_after):
    assert False


def test_fails_then_breaks(breaks_after):
    assert False


def test_setup_and_teardown_break(breaks_after, broken):
    pass

import pytest
from shared import Shared


@pytest.fixture
def broken():
    raise RuntimeError("the fixture cannot start")


# Parameter ids with spaces: one of them makes the line longer than the terminal, so pytest puts the progress
# after a single space.
@pytest.mark.parametrize("hosts", [
    "10.0.0.1 192.0.2.7 198.51.100.23 203.0.113.42 10.20.30.40 172.16.0.1 -192.0.2.7",
    "10.0.0.2 10.0.0.3",
])
def test_addresses(hosts):
    assert hosts.startswith("10.")


# An IPv6 address puts `::` inside the id.
@pytest.mark.parametrize("hosts", ["fe80::1 2001:db8::5", "::1 127.0.0.1"])
def test_ipv6(hosts):
    assert "::" not in hosts.split()[0]


# A newline in a string parameter: pytest shows it as a literal `\n`, next to `[` and `]`.
@pytest.mark.parametrize("block", ["[Section]\nKey = 1", "[Section]\nOther = 2"])
def test_block(block):
    assert "Key" in block


# Status words inside the id.
@pytest.mark.parametrize("word", ["was PASSED before", "x FAILED y", "a SKIPPED (b)", "c XFAIL d ERROR"])
def test_words(word):
    assert word != "was PASSED before"


# Its line in the short test summary ends with a status word.
def test_says():
    assert False, "PASSED"


@pytest.mark.parametrize("value", [
    pytest.param("one two", marks=pytest.mark.skip(reason="skip: the upstream FAILED")),
    pytest.param("three four", marks=pytest.mark.xfail(reason="known PASSED bug")),
    pytest.param("five six", marks=pytest.mark.xfail(reason="fixed already")),
    pytest.param("e XPASS (f)", marks=pytest.mark.skip(reason="not today")),
])
def test_marked(value):
    assert value == "five six"


@pytest.mark.parametrize("value", ["a b"])
def test_with_broken_fixture(value, broken):
    pass


# With -vv pytest writes the whole reason and wraps it, so the line of the status word does not end the reason.
@pytest.mark.skip(reason="a reason long enough that pytest -vv wraps it onto the next line, after the status word")
@pytest.mark.parametrize("value", ["seven eight"])
def test_long_reason(value):
    pass


@pytest.fixture
def breaks_on_teardown():
    yield
    raise RuntimeError("the fixture cannot stop")


# The test passes, then its fixture fails: pytest shows PASSED and then ERROR for it.
@pytest.mark.parametrize("value", ["c d"])
def test_teardown_fails(value, breaks_on_teardown):
    pass


# Defined in another file: with -vv pytest shows ` <- pt/shared.py` after its id.
class TestInherited(Shared):
    pass


class TestGroup:
    @pytest.mark.parametrize("pair", ["left right"])
    def test_in_class(self, pair):
        assert " " in pair

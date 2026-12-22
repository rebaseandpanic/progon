import pytest


class Shared:
    def test_shared(self):
        assert False, "from the shared class"

    @pytest.mark.parametrize("value", ["a b", "c <- d"])
    def test_shared_param(self, value):
        assert value == "a b"

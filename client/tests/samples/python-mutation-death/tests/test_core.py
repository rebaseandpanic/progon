from calc.core import clamp, sign


def test_clamp():
    assert clamp(5, 0, 3) == 3
    assert clamp(-1, 0, 3) == 0
    assert clamp(2, 0, 3) == 2


def test_sign_weak():
    # Zero is never checked on purpose, so some mutants survive.
    assert sign(5) == 1
    assert sign(-5) == -1


def test_meter():
    from calc.core import Meter
    assert Meter(3).over(5)


def test_countdown():
    # A mutant that makes the loop endless ends as a timeout.
    from calc.core import countdown
    assert countdown(3) == 3


def test_cap_twice():
    from calc.core import cap_twice
    assert cap_twice(20) == 10


def test_probe():
    import os
    import signal
    from calc.core import probe
    if probe(1) != 2:
        os.kill(os.getpid(), signal.SIGSEGV)

from calc.core import Meter, clamp, countdown, sign


def test_clamp():
    assert clamp(5, 0, 3) == 3
    assert clamp(-1, 0, 3) == 0
    assert clamp(2, 0, 3) == 2


def test_sign_weak():
    # Zero is never checked on purpose, so some mutants survive.
    assert sign(5) == 1
    assert sign(-5) == -1


def test_countdown():
    # A mutant that makes the loop endless is killed by Cosmic Ray's timeout.
    assert countdown(3) == 3


def test_meter():
    assert Meter(3).over(5)

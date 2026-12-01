import os
import signal

from calc.core import Meter, armed, chunk, clamp, countdown, sign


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


def test_armed():
    # The fault of this sample: the one mutant of armed() (True -> False) kills its own test process with SIGKILL,
    # which Cosmic Ray alone would count as a killed mutant.
    if not armed():
        os.kill(os.getpid(), signal.SIGKILL)


def test_chunk():
    # With E2E_OOM set (the cosmic-ray-oom row, a small memory_mib), a mutant of chunk() that returns more than 1
    # makes the test process hold a GiB per unit over 1: the kernel kills it for memory.
    if os.environ.get("E2E_OOM"):
        held = b"x" * (max(chunk() - 1, 0) * 1024 ** 3)
        assert len(held) >= 0
    assert chunk() == 1

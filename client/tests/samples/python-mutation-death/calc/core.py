def clamp(v, lo, hi):
    if v < lo:
        return lo
    if v > hi:
        return hi
    return v


def sign(v):
    if v > 0:
        return 1
    if v < 0:
        return -1
    return 0


class Meter:
    def __init__(self, limit):
        self.limit = limit

    def over(self, value):
        return value > self.limit


# A comment right above a function: mutmut's diff of it starts here.
def scale(v, factor):
    def times(x):
        return x * factor

    return times(v)


def countdown(n):
    steps = 0
    while n > 0:
        n -= 1
        steps += 1
    return steps


def cap_twice(v):
    if v > 10:
        v = 10
    v = v + 1
    if v > 10:
        v = 10
    return v


from typing import overload  # noqa: E402 - beside the functions it is for


@overload
def twice(v: int) -> int: ...


@overload
def twice(v: str) -> str: ...


def twice(v):
    return v + v


# The fault of this sample: every mutant of probe makes test_probe end its own test process with SIGSEGV.
def probe(n):
    return n + 1

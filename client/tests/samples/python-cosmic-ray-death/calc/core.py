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


def countdown(n):
    steps = 0
    while n > 0:
        n -= 1
        steps += 1
    return steps


class Meter:
    def __init__(self, limit):
        self.limit = limit

    def over(self, value):
        return value > self.limit


def armed():
    return True


def chunk():
    return 1

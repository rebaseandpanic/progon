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

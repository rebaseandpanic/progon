"""The sign of a number: sign-fix.patch is its fix of the negative case."""


def sign(value):
    if value > 0:
        return 1
    if value < 0:
        return -1
    return 0

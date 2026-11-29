<?php

use Sample\Calc;

// An expectation helper of the tests: a failure in it is placed here, not at the test that called it.
function expectHalf(int $value, int $expected): void
{
    expect(Calc::half($value))->toBe($expected);
}

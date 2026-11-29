<?php

declare(strict_types=1);

namespace Sample\Tests\Support;

use Sample\Calc;

// An assertion helper of the tests: a failure in it is placed here, not at the test that called it.
trait AssertsHalves
{
    public function assertHalfOf(int $value, int $expected): void
    {
        $this->assertSame($expected, Calc::half($value));
    }
}

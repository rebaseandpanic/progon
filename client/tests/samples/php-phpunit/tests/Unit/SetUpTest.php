<?php

declare(strict_types=1);

namespace Sample\Tests\Unit;

use PHPUnit\Framework\TestCase;
use Sample\Calc;

final class SetUpTest extends TestCase
{
    protected function setUp(): void
    {
        Calc::half(-1);
    }

    public function testNeverRuns(): void
    {
        $this->assertTrue(true);
    }
}

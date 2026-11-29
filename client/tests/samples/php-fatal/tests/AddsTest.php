<?php

declare(strict_types=1);

namespace Sample\Tests;

use PHPUnit\Framework\TestCase;
use Sample\Calc;

// Runs before FatalTest (files in name order): its result is in the console when PHP stops.
final class AddsTest extends TestCase
{
    public function testAdds(): void
    {
        $this->assertSame(5, Calc::add(2, 3));
    }
}

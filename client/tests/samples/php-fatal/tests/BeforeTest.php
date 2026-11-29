<?php

declare(strict_types=1);

namespace Sample\Tests;

use PHPUnit\Framework\TestCase;

// Runs before FatalTest: a failure (line 14) and a skip, in the console when PHP stops.
final class BeforeTest extends TestCase
{
    public function testFails(): void
    {
        $this->assertSame(1, 2);
    }

    public function testSkips(): void
    {
        $this->markTestSkipped('skipped before the fatal error');
    }
}

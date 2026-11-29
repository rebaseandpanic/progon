<?php

declare(strict_types=1);

namespace Broken\Tests;

use PHPUnit\Framework\TestCase;

final class BrokenTest extends TestCase
{
    public function testNeverRuns(): void
    {
        $this->assertSame(1, 1)
    }
}

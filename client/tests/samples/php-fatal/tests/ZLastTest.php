<?php

declare(strict_types=1);

namespace Sample\Tests;

use PHPUnit\Framework\TestCase;

// Runs after FatalTest: PHP never gets here.
final class ZLastTest extends TestCase
{
    public function testNeverRuns(): void
    {
        $this->assertTrue(true);
    }
}

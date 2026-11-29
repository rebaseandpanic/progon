<?php

declare(strict_types=1);

namespace Sample\Tests\Unit;

use PHPUnit\Framework\TestCase;

// setUpBeforeClass() skips the whole class: its test is skipped with that reason.
final class SkippedClassTest extends TestCase
{
    public static function setUpBeforeClass(): void
    {
        self::markTestSkipped('class not ready');
    }

    public function testWaits(): void
    {
        $this->assertTrue(true);
    }
}

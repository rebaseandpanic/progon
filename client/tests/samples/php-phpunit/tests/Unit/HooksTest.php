<?php

declare(strict_types=1);

namespace Sample\Tests\Unit;

use PHPUnit\Framework\TestCase;
use Sample\Calc;

// setUpBeforeClass() throws (line 14): the class's tests never run; PHPUnit counts the error.
final class HooksTest extends TestCase
{
    public static function setUpBeforeClass(): void
    {
        Calc::half(-3);
    }

    public function testNeverRunsEither(): void
    {
        $this->assertTrue(true);
    }
}

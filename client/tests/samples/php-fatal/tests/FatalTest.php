<?php

declare(strict_types=1);

namespace Sample\Tests;

use PHPUnit\Framework\TestCase;

// Declares Sample\Calc a second time: a PHP fatal error at line 15 stops PHP (and the JUnit report) in this test.
final class FatalTest extends TestCase
{
    public function testDeclaresTheClassTwice(): void
    {
        class_exists(\Sample\Calc::class);
        require __DIR__ . '/../src/Calc.php';
        $this->assertTrue(true);
    }
}

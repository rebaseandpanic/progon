<?php

declare(strict_types=1);

namespace Sample\Tests\Other;

use PHPUnit\Framework\TestCase;

final class WordsTest extends TestCase
{
    public function testShort(): void
    {
        $this->assertTrue(strlen('ab') < 4);
    }

    public function testLong(): void
    {
        $this->assertGreaterThan(3, strlen('abcdef'));
    }
}

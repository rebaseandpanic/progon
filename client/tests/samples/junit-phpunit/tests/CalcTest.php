<?php

declare(strict_types=1);

namespace Sample\Tests;

require_once __DIR__ . '/../src/Calc.php';

use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\TestCase;
use Sample\Calc;

final class CalcTest extends TestCase
{
    public function testAdds(): void
    {
        $this->assertSame(3, Calc::add(1, 2));
    }

    public function testAddFails(): void
    {
        $this->assertSame(4, Calc::add(1, 2), 'one plus two');
    }

    public function testDividesByZero(): void
    {
        Calc::divide(1, 0);
    }

    public function testSkipped(): void
    {
        $this->markTestSkipped('not today');
    }

    public function testIncomplete(): void
    {
        $this->markTestIncomplete('later');
    }

    #[DataProvider('values')]
    public function testPositive(int $value): void
    {
        $this->assertGreaterThan(1, $value);
    }

    public static function values(): array
    {
        return ['one' => [1], 'two' => [2]];
    }
}

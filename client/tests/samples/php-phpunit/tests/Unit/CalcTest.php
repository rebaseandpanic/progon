<?php

declare(strict_types=1);

namespace Sample\Tests\Unit;

use PHPUnit\Framework\Attributes\DataProvider;
use PHPUnit\Framework\Attributes\Group;
use PHPUnit\Framework\TestCase;
use Sample\Calc;

final class CalcTest extends TestCase
{
    public function testAdds(): void
    {
        $this->assertSame(5, Calc::add(2, 3));
    }

    public function testAddsWrong(): void
    {
        $this->assertSame(5, Calc::add(2, 2));
    }

    public function testHalfOfANegativeThrows(): void
    {
        Calc::half(-2);
    }

    public function testSkipped(): void
    {
        $this->markTestSkipped('not today');
    }

    public function testIncomplete(): void
    {
        $this->markTestIncomplete('half written');
    }

    public function testWithoutAssertion(): void
    {
        Calc::add(1, 1);
    }

    public function testDeprecated(): void
    {
        $this->assertSame(3, Calc::old(3));
    }

    #[DataProvider('halves')]
    public function testHalves(int $value, int $expected): void
    {
        $this->assertSame($expected, Calc::half($value));
    }

    public static function halves(): array
    {
        return ['four' => [4, 2], 'five' => [5, 3], 'six' => [6, 3]];
    }

    #[Group('slow')]
    public function testSlowGroup(): void
    {
        $this->assertSame(0, Calc::add(0, 0));
    }

    #[DataProvider('doubles')]
    public function testDoubles(int $value, int $expected): void
    {
        if ($value === 3) {
            $this->markTestSkipped('three is skipped');
        }
        $this->assertSame($expected, $value * 2);
    }

    public static function doubles(): array
    {
        return [[1, 2], [2, 5], [3, 6]];
    }

    public function testWarns(): void
    {
        $this->assertSame(1, Calc::loud(1));
    }

    public function testNotices(): void
    {
        $this->assertSame(1, Calc::chatty(1));
    }
}

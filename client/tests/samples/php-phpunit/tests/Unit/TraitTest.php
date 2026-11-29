<?php

declare(strict_types=1);

namespace Sample\Tests\Unit;

use PHPUnit\Framework\TestCase;
use Sample\Tests\Support\AssertsHalves;

final class TraitTest extends TestCase
{
    use AssertsHalves;

    public function testHalfInATrait(): void
    {
        $this->assertHalfOf(8, 5);
    }
}

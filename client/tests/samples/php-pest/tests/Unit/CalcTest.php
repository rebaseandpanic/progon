<?php

use Sample\Calc;

test('adds', function () {
    expect(Calc::add(2, 3))->toBe(5);
});

it('adds wrong', function () {
    expect(Calc::add(2, 2))->toBe(5);
});

it('throws on a negative half', function () {
    Calc::half(-2);
});

test('skipped', function () {
    expect(true)->toBeTrue();
})->skip('not today');

test('todo')->todo();

it('halves', function (int $value, int $expected) {
    expect(Calc::half($value))->toBe($expected);
})->with(['four' => [4, 2], 'five' => [5, 3], 'six' => [6, 3]]);

test('slow group', function () {
    expect(Calc::add(0, 0))->toBe(0);
})->group('slow');

it('doubles', function (int $value, int $expected) {
    if ($value === 3) {
        $this->markTestSkipped('three is skipped');
    }
    expect($value * 2)->toBe($expected);
})->with([[1, 2], [2, 5], [3, 6]]);

test('half through a helper', function () {
    expectHalf(8, 5);
});

<?php

test('a short word', function () {
    expect(strlen('ab'))->toBeLessThan(4);
});

it('knows a long word', function () {
    expect(strlen('abcdef'))->toBeLessThan(4);
});

test('has_cache')->skip('cache unavailable');

test('🔑 key')->skip('no key');

test('no assertion', function () {
});

test('later', function () {
    $this->markTestIncomplete('not yet');
});

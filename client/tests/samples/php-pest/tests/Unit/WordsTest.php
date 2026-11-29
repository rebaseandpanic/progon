<?php

test('a short word', function () {
    expect(strlen('ab'))->toBeLessThan(4);
});

it('knows a long word', function () {
    expect(strlen('abcdef'))->toBeLessThan(4);
});

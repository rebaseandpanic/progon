const assert = require('node:assert');
const { describe, test } = require('node:test');

const add = (a, b) => a + b;

test('adds', () => {
  assert.strictEqual(add(1, 2), 3);
});

test('add fails', () => {
  assert.strictEqual(add(1, 2), 4, 'one plus two');
});

test('throws', () => {
  throw new TypeError('not a number');
});

test('skipped', { skip: 'not today' }, () => {});

test('todo', { todo: 'later' }, () => {
  assert.fail('not written yet');
});

describe('outer', () => {
  test('inner passes', () => {
    assert.strictEqual(add(1, 1), 2);
  });
});

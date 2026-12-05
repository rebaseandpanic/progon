// Failed subtests and the test they are one failure of, known by its identity, not its name:
// two top-level tests named "twice", each with a failing subtest "step" (e2e-twice-1, e2e-twice-2): two failures;
// a test named "a > b" and test "b" of describe "a", each with a failing subtest "c" (e2e-named, e2e-nested): two;
// order's subtest pay has a failing subtest card (e2e-card) and throws itself (e2e-pay), its subtest bill fails
// (e2e-bill): one failure of order.
import assert from "node:assert";
import { describe, test } from "node:test";

test("twice", async (t) => {
  await t.test("step", () => {
    assert.equal(1, 2, "e2e-twice-1");
  });
});

test("twice", async (t) => {
  await t.test("step", () => {
    assert.equal(1, 2, "e2e-twice-2");
  });
});

test("a > b", async (t) => {
  await t.test("c", () => {
    assert.equal(1, 2, "e2e-named");
  });
});

describe("a", () => {
  test("b", async (t) => {
    await t.test("c", () => {
      assert.equal(1, 2, "e2e-nested");
    });
  });
});

test("order", async (t) => {
  await t.test("pay", async (t2) => {
    await t2.test("card", () => {
      assert.equal(1, 2, "e2e-card");
    });
    throw new Error("e2e-pay");
  });
  await t.test("bill", () => {
    assert.equal(1, 2, "e2e-bill");
  });
});

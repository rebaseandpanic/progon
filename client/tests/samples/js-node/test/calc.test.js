// The Node test runner sample: each test's outcome is its design (client/tests/test_js_adapter.py reads the runs).
import { after, beforeEach, describe, test } from "node:test";
import assert from "node:assert/strict";
import { later } from "../lib/helper.js";

test("adds", () => {
  assert.equal(1 + 2, 3);
});

test("add fails", () => {
  assert.equal(1 + 2, 4, "e2e-add");
});

test("throws", () => {
  throw new TypeError("e2e-throw");
});

test("skipped", { skip: "not today" }, () => {});

// a todo test runs; its outcome does not fail the run
test("todo passes", { todo: "later" }, () => {
  assert.ok(true);
});

test("todo fails", { todo: "later too" }, () => {
  assert.equal(1, 2, "e2e-todo");
});

describe("outer", () => {
  test("inner passes", () => {
    assert.ok(true);
  });

  test("inner fails", () => {
    assert.equal("a", "b", "e2e-inner");
  });

  test("inner skipped", { skip: "not now" }, () => {});
});

describe("hooked", () => {
  beforeEach(() => {
    throw new Error("e2e-hook");
  });

  test("first", () => {});

  test("second", () => {});
});

describe("closing", () => {
  after(() => {
    throw new Error("e2e-after");
  });

  test("runs", () => {});
});

test("checkout", async (t) => {
  await t.test("pays", () => {
    assert.equal(1, 2, "e2e-pays");
  });
  await t.test("ships", () => {});
  await t.test("bills", () => {
    assert.equal(3, 4, "e2e-bills");
  });
});

// fails where the test's own file is in no frame of the stack: in lib/helper.js
test("helper fails", () => later());

// long enough to watch the run's live status
test("slow", async () => {
  await new Promise((resolve) => setTimeout(resolve, 15000));
});

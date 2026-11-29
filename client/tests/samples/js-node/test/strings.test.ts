import { test } from "node:test";
import assert from "node:assert/strict";

// TypeScript, run by Node's own type stripping.
function shout(text: string): string {
  return text.toUpperCase();
}

test("shouts", () => {
  assert.equal(shout("hi"), "HI");
});

test("shout fails", () => {
  const got: string = shout("hi");
  assert.equal(got, "hi", "e2e-ts");
});

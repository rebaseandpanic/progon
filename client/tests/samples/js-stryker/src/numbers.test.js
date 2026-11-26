import { expect, test } from "vitest";
import { clamp, sign } from "./numbers.js";

test("clamp", () => {
  expect(clamp(5, 0, 3)).toBe(3);
  expect(clamp(-1, 0, 3)).toBe(0);
  expect(clamp(2, 0, 3)).toBe(2);
});

// Zero is never checked on purpose, so some mutants survive.
test("sign", () => {
  expect(sign(5)).toBe(1);
  expect(sign(-5)).toBe(-1);
});

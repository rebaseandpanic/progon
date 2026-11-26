import { expect, test } from "vitest";

test("throws", () => {
  JSON.parse("{not json");
});

test("passes", () => {
  expect([1, 2]).toHaveLength(2);
});

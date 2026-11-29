import { describe, expect, it } from "vitest";

const add = (a, b) => a + b;

describe("add", () => {
  it("adds", () => {
    expect(add(1, 2)).toBe(3);
  });

  it("is wrong on purpose", () => {
    expect(add(2, 2), "e2e-add").toBe(5);
  });

  it.skip("is skipped", () => {});
});

import { describe, test } from "node:test";

describe("outer", () => {
  describe("middle", () => {
    test("inner", () => {});
  });
});

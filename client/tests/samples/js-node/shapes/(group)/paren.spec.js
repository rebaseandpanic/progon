import { test } from "node:test";

test("fails in group", () => {
  throw new Error("e2e-paren");
});

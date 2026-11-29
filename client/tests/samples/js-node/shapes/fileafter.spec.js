import { after, test } from "node:test";

test("adds", () => {});
after(() => {
  throw new Error("e2e-after");
});

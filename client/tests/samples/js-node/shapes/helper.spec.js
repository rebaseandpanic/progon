import { test } from "node:test";
import register from "./register.js";

test("parent", async (t) => {
  await register(t);
});

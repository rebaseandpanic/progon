// A test file that cannot be loaded: a syntax error on line 3.
import { test } from "node:test";
const x = ;
test("never runs", () => {});

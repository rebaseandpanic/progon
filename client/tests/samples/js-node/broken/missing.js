// A test file that cannot be loaded: the module it imports does not exist.
import "./no-such-module-e2e-missing.js";
import { test } from "node:test";

test("never runs", () => {});

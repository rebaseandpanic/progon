import { describe } from "node:test";

describe("empty", () => {});
describe("emptyfail", () => {
  throw new Error("e2e-emptyfail");
});

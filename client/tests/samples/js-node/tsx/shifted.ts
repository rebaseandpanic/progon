// TypeScript that Node cannot only strip (an enum): run through the project's loader (--import tsx), whose output
// has more lines than this file; the failure's place is this file's line.
import { test } from "node:test";
import assert from "node:assert/strict";

enum Color {
  Red = "red",
  Green = "green",
  Blue = "blue",
}

interface Named {
  name: string;
}

test("enum passes", () => {
  assert.equal(Color.Red, "red");
});

test("enum fails", () => {
  const named: Named = { name: Color.Green };
  assert.equal(named.name, Color.Blue, "e2e-tsx");
});

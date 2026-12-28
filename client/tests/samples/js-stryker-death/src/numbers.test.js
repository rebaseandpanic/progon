import { existsSync, readFileSync, writeFileSync } from "node:fs";
import { expect, test } from "vitest";
import { clamp, probe, sign } from "./numbers.js";

// With E2E_SLOW_AFTER=N set (the stryker-js-death mutationslow row), every test after the first N sleeps: from then
// on each mutant runs into StrykerJS's own timeout, so the run outlives its --timeout after a few mutants were
// measured, whatever order StrykerJS takes them in. Its dry run counts too. Each test has a timeout of its own above
// StrykerJS's (30 s in its config): Vitest's default of 5 s would end the sleep first.
const TEST_TIMEOUT_MS = 600 * 1000;

async function gate() {
  const delay = Number(process.env.E2E_BUDGET_DELAY_MS);
  if (delay) {
    await new Promise(resolve => setTimeout(resolve, delay));
  }
  const after = Number(process.env.E2E_SLOW_AFTER);
  if (!after) {
    return;
  }
  const counter = "/tmp/e2e-stryker-js-tests";
  const seen = existsSync(counter) ? Number(readFileSync(counter, "utf8")) : 0;
  writeFileSync(counter, String(seen + 1));
  if (seen >= after) {
    await new Promise(resolve => setTimeout(resolve, 3600 * 1000));
  }
}

test("clamp", async () => {
  await gate();
  expect(clamp(5, 0, 3)).toBe(3);
  expect(clamp(-1, 0, 3)).toBe(0);
  expect(clamp(2, 0, 3)).toBe(2);
}, TEST_TIMEOUT_MS);

// Zero is never checked on purpose, so some mutants survive.
test("sign", async () => {
  await gate();
  expect(sign(5)).toBe(1);
  expect(sign(-5)).toBe(-1);
}, TEST_TIMEOUT_MS);

test("probe", async () => {
  await gate();
  if (probe(1) !== 2) {
    process.kill(process.pid, "SIGKILL");
  }
  expect(probe(1)).toBe(2);
}, TEST_TIMEOUT_MS);
